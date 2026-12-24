"""SQLite store for technology questions: one per (entry, term), ever."""
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from optapply import paths
from optapply.tailor.tailor import QuestionDraft
from optapply.terms import term_key

RESEND_AFTER = timedelta(hours=24)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tech_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id TEXT NOT NULL,
    term TEXT NOT NULL,
    term_key TEXT NOT NULL,
    bullet_id TEXT NOT NULL,
    rewrite TEXT NOT NULL,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    message_id INTEGER,
    last_sent TEXT,
    nonce TEXT NOT NULL DEFAULT '',
    UNIQUE (entry_id, term_key)
)
"""
_KV = "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
_COLUMNS = "id, entry_id, term, bullet_id, rewrite, company, title, status, message_id, last_sent, nonce"


@dataclass
class TechQuestion:
    id: int
    entry_id: str
    term: str
    bullet_id: str
    rewrite: str
    company: str
    title: str
    status: str  # open | confirmed | declined
    message_id: int | None
    last_sent: str | None  # ISO-8601 UTC
    nonce: str = ""  # random per question; a tap must carry it, so stale or forged buttons do nothing


class QuestionStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path or paths.DB)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute(_SCHEMA)
            db.execute(_KV)
            columns = {row[1] for row in db.execute("PRAGMA table_info(tech_questions)")}
            if "nonce" not in columns:  # databases created before nonces existed
                db.execute("ALTER TABLE tech_questions ADD COLUMN nonce TEXT NOT NULL DEFAULT ''")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _query(self, where: str, args: tuple = ()) -> list[TechQuestion]:
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {_COLUMNS} FROM tech_questions {where} ORDER BY id", args).fetchall()
        return [TechQuestion(*row) for row in rows]

    def create(self, draft: QuestionDraft, company: str, title: str) -> TechQuestion | None:
        with closing(self._connect()) as db, db:
            cur = db.execute(
                "INSERT OR IGNORE INTO tech_questions"
                " (entry_id, term, term_key, bullet_id, rewrite, company, title, nonce)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (draft.entry_id, draft.term, term_key(draft.term), draft.bullet_id, draft.rewrite, company, title,
                 secrets.token_hex(4)),
            )
            if cur.rowcount == 0:
                return None
            qid = cur.lastrowid
        return self.get(qid)

    def get(self, qid: int) -> TechQuestion | None:
        found = self._query("WHERE id = ?", (qid,))
        return found[0] if found else None

    def open_questions(self) -> list[TechQuestion]:
        return self._query("WHERE status = 'open'")

    def mark_sent(self, qid: int, message_id: int, now: datetime) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE tech_questions SET message_id = ?, last_sent = ? WHERE id = ?",
                       (message_id, now.isoformat(), qid))

    def close(self, qid: int, confirmed: bool) -> bool:
        with closing(self._connect()) as db, db:
            cur = db.execute("UPDATE tech_questions SET status = ? WHERE id = ? AND status = 'open'",
                             ("confirmed" if confirmed else "declined", qid))
            return cur.rowcount == 1

    def due(self, now: datetime) -> list[TechQuestion]:
        return [q for q in self.open_questions()
                if q.last_sent is None or now - datetime.fromisoformat(q.last_sent) >= RESEND_AFTER]

    def get_value(self, key: str) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_value(self, key: str, value: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, value))

    def get_offset(self) -> int | None:
        value = self.get_value("telegram_offset")
        return int(value) if value is not None else None

    def set_offset(self, offset: int) -> None:
        self.set_value("telegram_offset", str(offset))
