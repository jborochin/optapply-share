"""SQLite store for form questions asked on Telegram: one per (job, field) until the job's form changes."""
import json
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from optapply import paths
from optapply.apply.answers import wording_key
from optapply.apply.resolve import Gap

RESEND_AFTER = timedelta(hours=24)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS field_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    field_key TEXT NOT NULL,
    label TEXT NOT NULL,
    kind TEXT NOT NULL,
    options TEXT NOT NULL DEFAULT '[]',
    proposal TEXT,
    sensitive INTEGER NOT NULL DEFAULT 0,
    wording TEXT NOT NULL,
    nonce TEXT NOT NULL,
    message_id INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    answer TEXT,
    scope TEXT NOT NULL DEFAULT 'general',
    last_sent TEXT,
    UNIQUE (job_id, field_key)
)
"""
_COLUMNS = ("id, job_id, field_key, label, kind, options, proposal, sensitive, wording, nonce, message_id, status,"
            " answer, scope, last_sent")


@dataclass
class FieldQuestion:
    id: int
    job_id: int
    field_key: str
    label: str
    kind: str
    options: list[str]
    proposal: str | None
    sensitive: bool
    wording: str
    nonce: str
    message_id: int | None
    status: str  # open | answered
    answer: str | None
    scope: str  # general | job
    last_sent: str | None


class FieldQuestionStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path or paths.DB)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _query(self, where: str, args: tuple = ()) -> list[FieldQuestion]:
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {_COLUMNS} FROM field_questions {where} ORDER BY id", args).fetchall()
        return [FieldQuestion(*r[:5], json.loads(r[5]), r[6], bool(r[7]), *r[8:]) for r in rows]

    def create(self, job_id: int, gap: Gap) -> FieldQuestion | None:
        f = gap.field
        # An option-less checkbox is asked as Yes/No buttons; its wording stays the form's own.
        options = f.options or (["Yes", "No"] if f.kind == "checkbox" else [])
        with closing(self._connect()) as db, db:
            cur = db.execute(
                "INSERT OR IGNORE INTO field_questions (job_id, field_key, label, kind, options, proposal, sensitive,"
                " wording, nonce) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, f.key, f.label, f.kind, json.dumps(options), gap.proposal, int(gap.sensitive),
                 wording_key(f.label, f.options), secrets.token_hex(4)))
            if cur.rowcount == 0:
                return None
            qid = cur.lastrowid
        return self.get(qid)

    def get(self, qid: int) -> FieldQuestion | None:
        found = self._query("WHERE id = ?", (qid,))
        return found[0] if found else None

    def by_message(self, message_id: int) -> FieldQuestion | None:
        found = self._query("WHERE message_id = ? AND status = 'open'", (message_id,))
        return found[0] if found else None

    def open_for_job(self, job_id: int) -> list[FieldQuestion]:
        return self._query("WHERE job_id = ? AND status = 'open'", (job_id,))

    def open_questions(self) -> list[FieldQuestion]:
        return self._query("WHERE status = 'open'")

    def due(self, now: datetime) -> list[FieldQuestion]:
        return [q for q in self.open_questions()
                if q.last_sent is None or now - datetime.fromisoformat(q.last_sent) >= RESEND_AFTER]

    def mark_sent(self, qid: int, message_id: int, now: datetime) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE field_questions SET message_id = ?, last_sent = ? WHERE id = ?",
                       (message_id, now.isoformat(), qid))

    def answer(self, qid: int, value: str) -> bool:
        with closing(self._connect()) as db, db:
            cur = db.execute("UPDATE field_questions SET status = 'answered', answer = ? WHERE id = ? AND status = 'open'",
                             (value, qid))
            return cur.rowcount == 1

    def set_scope(self, qid: int, scope: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE field_questions SET scope = ? WHERE id = ?", (scope, qid))

    def for_job(self, job_id: int) -> list[FieldQuestion]:
        return self._query("WHERE job_id = ?", (job_id,))

    def reask(self, job_id: int, field_key: str) -> None:
        """Drop one answered question whose answer no longer fits the form, so it can be asked again."""
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM field_questions WHERE job_id = ? AND field_key = ?", (job_id, field_key))

    def retire_open(self, job_id: int, keep: set[str]) -> int:
        """Drop a job's open questions for fields outside `keep` (answered by now some other way)."""
        drop = [q.id for q in self.open_for_job(job_id) if q.field_key not in keep]
        with closing(self._connect()) as db, db:
            db.executemany("DELETE FROM field_questions WHERE id = ?", [(i,) for i in drop])
        return len(drop)

    def reopen_job(self, job_id: int) -> None:
        """Forget a job's questions (its form changed), so the next attempt asks afresh."""
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM field_questions WHERE job_id = ?", (job_id,))
