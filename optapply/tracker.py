"""SQLite tracker for every job the pipeline sees, with a log of every state change."""
import hashlib
import json
import re
import secrets
from urllib.parse import urlsplit
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel

from optapply import paths
from optapply.links import link_key

_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        simplify_id TEXT NOT NULL UNIQUE,
        company TEXT NOT NULL,
        company_key TEXT NOT NULL,
        title TEXT NOT NULL,
        title_key TEXT NOT NULL,
        locations TEXT NOT NULL,
        url TEXT NOT NULL,
        ats TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT '',
        posted_at INTEGER NOT NULL DEFAULT 0,
        description TEXT,
        state TEXT NOT NULL,
        state_reason TEXT NOT NULL DEFAULT '',
        score INTEGER,
        score_reason TEXT NOT NULL DEFAULT '',
        out_dir TEXT,
        nonce TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        url_key TEXT NOT NULL DEFAULT '',
        announced INTEGER NOT NULL DEFAULT 0,
        manual INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS job_answers (
        job_id INTEGER NOT NULL,
        field_key TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY (job_id, field_key)
    )""",
    """CREATE TABLE IF NOT EXISTS applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL UNIQUE,
        pdf TEXT NOT NULL,
        pdf_sha256 TEXT NOT NULL,
        answers_json TEXT NOT NULL,
        filled_png TEXT NOT NULL DEFAULT '',
        submitted_png TEXT NOT NULL DEFAULT '',
        mode TEXT NOT NULL,
        submitted_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS job_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL,
        at TEXT NOT NULL,
        from_state TEXT NOT NULL,
        to_state TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT ''
    )""",
    # Jobs that have a row in the owner's Google Sheet (done = 1), or are being given one right now (done = 0,
    # a claim that lapses after SHEET_CLAIM_MINUTES so a sync that died mid-append is retried).
    """CREATE TABLE IF NOT EXISTS sheet_log (
        job_id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        done INTEGER NOT NULL DEFAULT 0
    )""",
]
_COLUMNS = ("id, simplify_id, company, title, locations, url, ats, category, posted_at, description, state, "
            "state_reason, score, score_reason, out_dir, nonce, attempts, announced, fill, manual")
_SETTABLE = {"description", "score", "score_reason", "out_dir", "attempts", "announced", "fill", "company", "title",
             "locations", "manual", "ats"}
_ADDED_COLUMNS = {"url_key": "TEXT NOT NULL DEFAULT ''", "announced": "INTEGER NOT NULL DEFAULT 0",
                  "fill": "TEXT NOT NULL DEFAULT ''", "manual": "INTEGER NOT NULL DEFAULT 0"}
# States that count toward the per-company cap on open applications.
OPEN_APPLICATION_STATES = ("submitting", "submitted", "applied", "interview")
# States in which a newly corrected URL should be fetched again.
_REFETCH_STATES = {"discovered", "no_description"}


class Listing(BaseModel):
    simplify_id: str
    company: str
    title: str
    locations: list[str]
    url: str
    category: str = ""
    posted_at: int = 0


@dataclass
class Job:
    id: int
    simplify_id: str
    company: str
    title: str
    locations: list[str]
    url: str
    ats: str
    category: str
    posted_at: int
    description: str | None
    state: str
    state_reason: str
    score: int | None
    score_reason: str
    out_dir: str | None
    nonce: str
    attempts: int
    announced: int = 0
    fill: str = ""  # JSON {signature, values} of the form as filled for approval
    manual: int = 0  # added by the owner: optapply never submits it

    # A job added by hand may not say who or what it is: stored blank (blank never matches), shown like this
    @property
    def company_label(self) -> str:
        return self.company or "Unknown company"

    @property
    def title_label(self) -> str:
        return self.title or "Unknown role"


def _company_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _title_key(s: str) -> str:
    return " ".join(s.lower().split())


def _loc_keys(locations: list[str]) -> set[str]:
    return {" ".join(loc.lower().split()) for loc in locations}


def _url_key(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.netloc.lower()}{parts.path.rstrip('/')}?{parts.query}"


def _stored(fields: dict) -> dict:
    """Fields as their columns hold them, with the keys that duplicate matching reads kept in step."""
    out = dict(fields)
    if "company" in out:
        out["company_key"] = _company_key(out["company"])
    if "title" in out:
        out["title_key"] = _title_key(out["title"])
    if "locations" in out:
        out["locations"] = json.dumps(out["locations"])
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


SHEET_CLAIM_MINUTES = 10


def _claim_cutoff() -> str:
    """Sheet claims made before this time have lapsed."""
    return (datetime.now(timezone.utc) - timedelta(minutes=SHEET_CLAIM_MINUTES)).isoformat()


class JobStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path or paths.DB)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            for statement in _SCHEMA:
                db.execute(statement)
            columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            for name, decl in _ADDED_COLUMNS.items():  # databases created by earlier versions
                if name not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {decl}")
            if "done" not in {row[1] for row in db.execute("PRAGMA table_info(sheet_log)")}:
                db.execute("ALTER TABLE sheet_log ADD COLUMN done INTEGER NOT NULL DEFAULT 0")
            for job_id, url in db.execute("SELECT id, url FROM jobs WHERE url_key = ''").fetchall():
                db.execute("UPDATE jobs SET url_key = ? WHERE id = ?", (_url_key(url), job_id))

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _query(self, sql: str, args: tuple = ()) -> list[Job]:
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {_COLUMNS} FROM jobs {sql}", args).fetchall()
        return [Job(*row[:4], json.loads(row[4]), *row[5:]) for row in rows]

    def add(self, listing: Listing, ats: str) -> Job | None:
        """Insert a new listing. Returns None if it's already tracked (after correcting its URL if needed)."""
        existing = self._query("WHERE simplify_id = ?", (listing.simplify_id,))
        if existing:
            self._correct_url(existing[0], listing.url)
            return None
        company_key, title_key = _company_key(listing.company), _title_key(listing.title)
        url_key = _url_key(listing.url)
        state, reason = "discovered", ""
        same_url = self._query("WHERE url_key = ?", (url_key,))
        if same_url:
            state, reason = "filtered_out", f"duplicate of {same_url[0].id}"
        for other in self._query("WHERE company_key = ? AND title_key = ?", (company_key, title_key)):
            if state == "discovered" and _loc_keys(other.locations) & _loc_keys(listing.locations):
                state, reason = "filtered_out", f"duplicate of {other.id}"
                break
        if mine := self._manual_match(listing.url, listing.company, listing.title):
            state, reason = "filtered_out", f"duplicate of {mine.id}"
        return self._insert(
            simplify_id=listing.simplify_id, company=listing.company, title=listing.title, locations=listing.locations,
            url=listing.url, ats=ats, category=listing.category, posted_at=listing.posted_at, state=state,
            state_reason=reason)

    def add_manual(self, *, company: str, title: str, url: str, ats: str, description: str | None) -> Job:
        """A job the owner added by hand. It counts as announced, so it is never reported as a new role."""
        return self._insert(
            simplify_id=f"manual:{secrets.token_hex(8)}", company=company, title=title, locations=[], url=url, ats=ats,
            description=description, state="tailoring", state_reason="added by you", manual=1, announced=1)

    def _insert(self, **fields) -> Job:
        now = _now()
        row = _stored(fields) | {"url_key": _url_key(fields["url"]), "nonce": secrets.token_hex(4),
                                 "created_at": now, "updated_at": now}
        with closing(self._connect()) as db, db:
            cur = db.execute(f"INSERT INTO jobs ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                             tuple(row.values()))
            job_id = cur.lastrowid
            db.execute("INSERT INTO job_events (job_id, at, from_state, to_state, reason) VALUES (?, ?, '', ?, ?)",
                       (job_id, now, row["state"], row.get("state_reason", "")))
        return self.get(job_id)

    # --- matching jobs added by hand ----------------------------------------------------------

    def _manual_match(self, url: str, company: str, title: str) -> Job | None:
        """The job added by hand with this link, or this company and title. Blank values match nothing."""
        key = link_key(url) if url.strip() else None
        names = (_company_key(company), _title_key(title))
        for job in self._query("WHERE manual = 1 ORDER BY id"):
            if key and job.url.strip() and link_key(job.url) == key:
                return job
            if all(names) and (_company_key(job.company), _title_key(job.title)) == names:
                return job
        return None

    def hand_held(self, job: Job) -> bool:
        """Added by the owner, or a copy of such a job: optapply must not apply to it."""
        return bool(job.manual) or self._manual_match(job.url, job.company, job.title) is not None

    def find_by_link(self, url: str) -> Job | None:
        if not url.strip():
            return None
        key = link_key(url)
        found = [j for j in self.all_jobs() if j.url.strip() and link_key(j.url) == key]
        found.sort(key=lambda j: (j.state_reason.startswith("duplicate of"), j.id))
        return found[0] if found else None

    def same_role(self, company: str, title: str, exclude: int | None = None) -> list[Job]:
        """Jobs with this company and title, in any location."""
        names = (_company_key(company), _title_key(title))
        if not all(names):
            return []
        found = self._query("WHERE company_key = ? AND title_key = ? ORDER BY id", names)
        return [j for j in found if j.id != exclude]

    def _correct_url(self, job: Job, url: str) -> None:
        if url == job.url or job.state not in _REFETCH_STATES:
            return
        with closing(self._connect()) as db, db:
            db.execute("UPDATE jobs SET url = ?, url_key = ? WHERE id = ?", (url, _url_key(url), job.id))
        if job.state != "discovered" or job.attempts:
            self.set_state(job.id, "discovered", "URL corrected", attempts=0)

    def unannounced(self, state: str) -> list[Job]:
        return self._query("WHERE state = ? AND announced = 0 ORDER BY score DESC, id", (state,))

    def mark_announced(self, job_ids: list[int]) -> None:
        with closing(self._connect()) as db, db:
            db.executemany("UPDATE jobs SET announced = 1 WHERE id = ?", [(i,) for i in job_ids])

    def get(self, job_id: int) -> Job | None:
        found = self._query("WHERE id = ?", (job_id,))
        return found[0] if found else None

    def by_state(self, state: str, limit: int | None = None, order_by_score: bool = False) -> list[Job]:
        order = "ORDER BY score DESC, id" if order_by_score else "ORDER BY id"
        sql = f"WHERE state = ? {order}" + (" LIMIT ?" if limit is not None else "")
        return self._query(sql, (state, limit) if limit is not None else (state,))

    def ready_since(self, since_iso: str) -> list[Job]:
        """Ready jobs that became ready at or after `since_iso` (ISO-8601 UTC), best score first."""
        return self._query(
            "WHERE state IN ('ready_manual', 'ready_auto') AND id IN (SELECT job_id FROM job_events"
            " WHERE to_state IN ('ready_manual', 'ready_auto') AND at >= ?) ORDER BY score DESC, id", (since_iso,))

    def counts(self) -> dict[str, int]:
        with closing(self._connect()) as db:
            return dict(db.execute("SELECT state, count(*) FROM jobs GROUP BY state").fetchall())

    def recent(self, states: set[str], limit: int, order_by_score: bool) -> list[Job]:
        marks = ", ".join("?" for _ in states)
        order = "ORDER BY score DESC, id DESC" if order_by_score else "ORDER BY id DESC"
        return self._query(f"WHERE state IN ({marks}) {order} LIMIT ?", (*sorted(states), limit))

    def all_jobs(self) -> list[Job]:
        return self._query("ORDER BY id")

    def set_state(self, job_id: int, state: str, reason: str = "", **fields) -> None:
        unknown = set(fields) - _SETTABLE
        if unknown:
            raise ValueError(f"cannot set {sorted(unknown)}")
        job = self.get(job_id)
        if job is None:
            raise KeyError(job_id)
        now = _now()
        fields = _stored(fields)
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with closing(self._connect()) as db, db:
            db.execute(
                f"UPDATE jobs SET state = ?, state_reason = ?, updated_at = ?{', ' if fields else ''}{assignments}"
                " WHERE id = ?",
                (state, reason, now, *fields.values(), job_id),
            )
            db.execute("INSERT INTO job_events (job_id, at, from_state, to_state, reason) VALUES (?, ?, ?, ?, ?)",
                       (job_id, now, job.state, state, reason))

    # --- applying -----------------------------------------------------------------------------

    def set_job_answer(self, job_id: int, key: str, value: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO job_answers (job_id, field_key, value) VALUES (?, ?, ?)",
                       (job_id, key, value))

    def delete_job_answer(self, job_id: int, key: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM job_answers WHERE job_id = ? AND field_key = ?", (job_id, key))

    def job_answers(self, job_id: int) -> dict[str, str]:
        with closing(self._connect()) as db:
            return dict(db.execute("SELECT field_key, value FROM job_answers WHERE job_id = ?", (job_id,)).fetchall())

    def record_application(self, job_id: int, *, pdf: Path, answers_json: str, filled_png: str, submitted_png: str,
                           mode: str, at: str | None = None) -> None:
        digest = hashlib.sha256(Path(pdf).read_bytes()).hexdigest()
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO applications (job_id, pdf, pdf_sha256, answers_json, filled_png,"
                       " submitted_png, mode, submitted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (job_id, str(pdf), digest, answers_json, filled_png, submitted_png, mode, at or _now()))

    def application(self, job_id: int) -> dict | None:
        with closing(self._connect()) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def has_application(self, job_id: int) -> bool:
        with closing(self._connect()) as db:
            return db.execute("SELECT 1 FROM applications WHERE job_id = ?", (job_id,)).fetchone() is not None

    def submissions_since(self, since_iso: str) -> int:
        with closing(self._connect()) as db:
            return db.execute("SELECT count(*) FROM applications WHERE submitted_at >= ?", (since_iso,)).fetchone()[0]

    def open_count(self, company: str) -> int:
        marks = ", ".join("?" for _ in OPEN_APPLICATION_STATES)
        with closing(self._connect()) as db:
            return db.execute(f"SELECT count(*) FROM jobs WHERE company_key = ? AND state IN ({marks})",
                              (_company_key(company), *OPEN_APPLICATION_STATES)).fetchone()[0]

    def transition(self, job_id: int, from_state: str, to_state: str, reason: str = "", **fields) -> bool:
        """Change state only if the job is still in `from_state` (compare-and-set). True if it changed."""
        unknown = set(fields) - _SETTABLE
        if unknown:
            raise ValueError(f"cannot set {sorted(unknown)}")
        now = _now()
        fields = _stored(fields)
        assignments = "".join(f", {k} = ?" for k in fields)
        with closing(self._connect()) as db, db:
            cur = db.execute(f"UPDATE jobs SET state = ?, state_reason = ?, updated_at = ?{assignments}"
                             " WHERE id = ? AND state = ?", (to_state, reason, now, *fields.values(), job_id, from_state))
            if cur.rowcount != 1:
                return False
            db.execute("INSERT INTO job_events (job_id, at, from_state, to_state, reason) VALUES (?, ?, ?, ?, ?)",
                       (job_id, now, from_state, to_state, reason))
        return True

    def last_event_at(self, job_id: int) -> str:
        with closing(self._connect()) as db:
            row = db.execute("SELECT max(at) FROM job_events WHERE job_id = ?", (job_id,)).fetchone()
        return row[0] or ""

    def recent_events(self, limit: int = 30) -> list[dict]:
        """The newest state changes across all jobs, newest first: the desktop's live activity feed."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT e.id, e.at, e.job_id, j.company, j.title, e.from_state, e.to_state, e.reason "
                              "FROM job_events e JOIN jobs j ON j.id = e.job_id ORDER BY e.id DESC LIMIT ?",
                              (limit,)).fetchall()
        keys = ("id", "at", "job_id", "company", "title", "from_state", "to_state", "reason")
        return [dict(zip(keys, row)) for row in rows]

    def added_since(self, since_iso: str) -> int:
        with closing(self._connect()) as db:
            return db.execute("SELECT count(*) FROM jobs WHERE created_at >= ?", (since_iso,)).fetchone()[0]

    def entered_since(self, states: tuple[str, ...], since_iso: str) -> int:
        """How many distinct jobs moved into one of `states` since `since_iso`."""
        marks = ", ".join("?" for _ in states)
        with closing(self._connect()) as db:
            return db.execute(f"SELECT count(DISTINCT job_id) FROM job_events WHERE at >= ? AND to_state IN ({marks})",
                              (since_iso, *states)).fetchone()[0]

    def events(self, job_id: int) -> list[tuple[str, str, str]]:
        with closing(self._connect()) as db:
            return db.execute("SELECT from_state, to_state, reason FROM job_events WHERE job_id = ? ORDER BY id",
                              (job_id,)).fetchall()

    # --- the Google Sheet log -----------------------------------------------------------------

    def unlogged_applied(self) -> list[tuple[Job, str]]:
        """Jobs ever submitted or marked applied that have no sheet row yet, each with the time it first got
        there, oldest first. A job set to skipped since then is left out."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT job_id, min(at) FROM job_events WHERE to_state IN ('submitted', 'applied')"
                              " AND job_id NOT IN (SELECT job_id FROM sheet_log WHERE done = 1 OR at >= ?)"
                              " GROUP BY job_id ORDER BY min(at)", (_claim_cutoff(),)).fetchall()
        found = []
        for job_id, at in rows:
            job = self.get(job_id)
            if job is not None and job.state != "skipped":
                found.append((job, at))
        return found

    def claim_sheet_row(self, job_id: int) -> bool:
        """Claim the job's sheet row before appending it. True only for the one caller whose claim landed; a
        lapsed claim (its sync died before finishing) can be taken again."""
        with closing(self._connect()) as db, db:
            cur = db.execute("INSERT INTO sheet_log (job_id, at, done) VALUES (?, ?, 0) ON CONFLICT (job_id)"
                             " DO UPDATE SET at = excluded.at WHERE done = 0 AND at < ?",
                             (job_id, _now(), _claim_cutoff()))
            return cur.rowcount == 1

    def finish_sheet_rows(self, job_ids: list[int]) -> None:
        """The rows are in the sheet: these jobs are never appended again."""
        with closing(self._connect()) as db, db:
            db.executemany("UPDATE sheet_log SET done = 1 WHERE job_id = ?", [(i,) for i in job_ids])

    def release_sheet_row(self, job_id: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM sheet_log WHERE job_id = ?", (job_id,))
