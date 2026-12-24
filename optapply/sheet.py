"""Add a row to the owner's Google Sheet for each application. Rows are only ever appended, never edited."""
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import quote

from optapply import paths
from optapply.discovery.prefs import load_preferences
from optapply.links import link_key, posting_url
from optapply.runner import FileLock
from optapply.tracker import Job, JobStore

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
API = "https://sheets.googleapis.com/v4/spreadsheets"
FIRST_ROW = 3  # row 1 is the title, row 2 the headers
LOCK_WAIT_SECONDS = 30
_INTERN = re.compile(r"\bintern(ship)?s?\b", re.IGNORECASE)
_thread_lock = threading.Lock()


class SheetLock(FileLock):
    """Held while a sync reads the sheet and writes its rows, so two writers never pick the same empty rows."""

    default_name = "sheet.lock"


def key_path() -> Path:
    """The service account's JSON key, downloaded from Google Cloud Console."""
    return paths.DATA / "google_service_account.json"


def _text(value: str) -> str:
    """Keep a cell as text: the sheet parses input, and a leading = + - @ would make it a formula."""
    return f"'{value}" if value[:1] in ("=", "+", "-", "@") else value


def _date(at_iso: str) -> str:
    d = datetime.fromisoformat(at_iso).astimezone()
    return f"{d:%B} {d.day}, {d.year}"


def row_for(job: Job, applied_at: str) -> list[str]:
    """Columns A–M of the sheet: Company, Link, Title, Date Applied, Deadline, Type, Salary, Contact, Location,
    Status, Interview Date, Notes, Tag."""
    kind = "Internship" if _INTERN.search(job.title) else "Full-Time"
    return [_text(job.company_label), posting_url(job.url), _text(job.title_label), _date(applied_at), "", kind, "", "",
            _text("; ".join(job.locations)), "Applied", "", "", ""]


class SheetClient:
    """Reads the sheet's rows and writes new ones through the Sheets REST API."""

    def __init__(self, http, token: Callable[[], str], sheet_id: str, tab: str):
        self.http, self.token, self.sheet_id, self.tab = http, token, sheet_id, tab

    def _url(self, cells: str) -> str:
        return f"{API}/{self.sheet_id}/values/{quote(f'{self.tab}!{cells}', safe='!:')}"

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token()}"}

    def rows(self) -> list[list[str]]:
        """Columns A–M from the first data row down to the last row with anything in it (empty rows are [])."""
        r = self.http.get(self._url(f"A{FIRST_ROW}:M"), headers=self._headers(),
                          params={"valueRenderOption": "FORMULA"}, timeout=20)
        r.raise_for_status()
        return [[str(c) for c in row] for row in r.json().get("values", [])]

    def write(self, start_row: int, rows: list[list[str]]) -> None:
        """Write `rows` into the (empty) rows starting at `start_row`, keeping the sheet's own formatting."""
        cells = f"A{start_row}:M{start_row + len(rows) - 1}"
        r = self.http.put(self._url(cells), headers=self._headers(), json={"values": rows},
                          params={"valueInputOption": "USER_ENTERED"}, timeout=20)
        r.raise_for_status()
        log.info("added %d row(s) to the Google Sheet at %s", len(rows), r.json().get("updatedRange", cells))

    def close(self) -> None:
        self.http.close()


def connect(sheet_id: str, tab: str, http=None) -> SheetClient | None:
    """A client for the configured sheet; None when no sheet id is set or the key file is missing."""
    key = key_path()
    if not sheet_id or not key.exists():
        return None
    import httpx
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_file(str(key), scopes=SCOPES)

    def token() -> str:
        if not creds.valid:
            creds.refresh(Request())
        return creds.token

    return SheetClient(http or httpx.Client(), token, sheet_id, tab)


def sync(jobs: JobStore, client: SheetClient | None, *, dry_run: bool = False) -> list[list[str]]:
    """Write a row for every applied job without one, below the sheet's last filled row. Returns the rows written
    (or, in a dry run, the rows that would be). A job whose link is already in the sheet is marked logged without
    a new row. Callers that write must hold the SheetLock."""
    if client is None and not dry_run:
        return []
    existing = client.rows() if client else []
    in_sheet = {link_key(row[1]) for row in existing if len(row) > 1 and row[1].strip()}
    rows, claimed = [], []
    try:
        for job, at in jobs.unlogged_applied():
            known = bool(job.url.strip()) and link_key(job.url) in in_sheet
            if dry_run:
                if not known:
                    rows.append(row_for(job, at))
            elif known:
                if jobs.claim_sheet_row(job.id):
                    jobs.finish_sheet_rows([job.id])
            elif jobs.claim_sheet_row(job.id):
                claimed.append(job.id)
                rows.append(row_for(job, at))
        if rows and not dry_run:
            client.write(FIRST_ROW + len(existing), rows)
            jobs.finish_sheet_rows(claimed)
    except BaseException:
        for job_id in claimed:
            jobs.release_sheet_row(job_id)
        raise
    return rows


def sync_quietly(jobs: JobStore) -> int:
    """sync() for the places that must never fail because of the sheet. Returns the number of rows written."""
    try:
        prefs = load_preferences()
        sheet_id, tab = getattr(prefs, "google_sheet_id", ""), getattr(prefs, "google_sheet_tab", "Sheet1")
        if not sheet_id:
            return 0
        with _thread_lock:
            lock = SheetLock()
            deadline = time.monotonic() + LOCK_WAIT_SECONDS
            while not lock.acquire():
                if time.monotonic() >= deadline:
                    log.warning("another sync is writing to the Google Sheet; rows are added next sync")
                    return 0
                time.sleep(0.1)
            client = None
            try:
                client = connect(sheet_id, tab)
                return len(sync(jobs, client))
            finally:
                if client is not None and hasattr(client, "close"):
                    client.close()
                lock.release()
    except Exception as e:  # noqa: BLE001 - the application is recorded; the row is retried next sync
        log.warning("could not add rows to the Google Sheet (retried next sync): %s: %s", type(e).__name__, e)
        return 0


def sync_in_background(jobs: JobStore) -> None:
    threading.Thread(target=sync_quietly, args=(jobs,), daemon=True, name="sheet-sync").start()
