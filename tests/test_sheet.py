import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from optapply import sheet
from optapply.sheet import SheetClient, row_for, sync, sync_quietly
from optapply.tracker import JobStore, Listing

AT = "2026-08-31T18:00:00+00:00"


def make_job(s: JobStore, sid: str, company="Stripe", title="Software Engineer, New Grad", locs=("Toronto", "Remote"),
             url=None):
    listing = Listing(simplify_id=sid, company=company, title=title, locations=list(locs),
                      url=url or f"https://boards.example.com/jobs/{sid}")
    return s.add(listing, "greenhouse")


class FakeClient:
    """`existing` is what the sheet holds from row 3 down (columns A–M); writes are recorded as (start_row, rows)."""

    def __init__(self, links=(), fail=False, existing=None):
        self.existing = existing if existing is not None else [["Co", link] for link in links]
        self.fail, self.written = fail, []

    @property
    def appended(self):
        return [rows for _, rows in self.written]

    def rows(self):
        return self.existing

    def write(self, start_row, rows):
        if self.fail:
            raise httpx.HTTPStatusError("403", request=None, response=None)
        self.written.append((start_row, rows))


def test_row_matches_sheet_format(tmp_path):
    s = JobStore(tmp_path / "db")
    job = make_job(s, "a")
    assert row_for(job, AT) == ["Stripe", job.url, "Software Engineer, New Grad", "August 31, 2026", "", "Full-Time",
                                "", "", "Toronto; Remote", "Applied", "", "", ""]


def test_day_is_not_zero_padded(tmp_path):
    job = make_job(JobStore(tmp_path / "db"), "a")
    assert row_for(job, "2026-09-03T18:00:00+00:00")[3] == "September 3, 2026"


def test_intern_titles_are_internships(tmp_path):
    s = JobStore(tmp_path / "db")
    kinds = [row_for(make_job(s, sid, company=sid, title=t), AT)[5] for sid, t in
             [("a", "SWE Intern"), ("b", "Software Engineering Internship"), ("c", "Internal Tools Engineer")]]
    assert kinds == ["Internship", "Internship", "Full-Time"]


def test_no_locations_leaves_location_blank(tmp_path):
    job = make_job(JobStore(tmp_path / "db"), "a", locs=())
    assert row_for(job, AT)[8] == ""


def test_formula_like_cells_are_escaped(tmp_path):
    s = JobStore(tmp_path / "db")
    job = make_job(s, "a", company="+Plus", title='=HYPERLINK("x")', locs=("-Remote", "@Home"))
    row = row_for(job, AT)
    assert row[0] == "'+Plus" and row[2] == "'=HYPERLINK(\"x\")" and row[8] == "'-Remote; @Home"


def _submitted(s, *sids):
    jobs = []
    for sid in sids:
        j = make_job(s, sid, company=f"Co{sid}")
        s.set_state(j.id, "submitted")
        jobs.append(j)
    return jobs


def test_sync_appends_unlogged_jobs_in_one_call_and_logs_them(tmp_path):
    s = JobStore(tmp_path / "db")
    a, b = _submitted(s, "a", "b")
    client = FakeClient()
    rows = sync(s, client)
    assert client.appended == [rows] and [r[0] for r in rows] == ["Coa", "Cob"]
    assert sync(s, client) == [] and len(client.appended) == 1


def test_link_already_in_sheet_is_skipped_and_logged(tmp_path):
    s = JobStore(tmp_path / "db")
    (a,) = _submitted(s, "a")
    client = FakeClient(links=[a.url.replace("boards.example.com", "Boards.Example.com") + "/"])
    assert sync(s, client) == []
    assert client.appended == [] and s.unlogged_applied() == []


def test_failed_append_releases_claims(tmp_path):
    s = JobStore(tmp_path / "db")
    a, b = _submitted(s, "a", "b")
    with pytest.raises(httpx.HTTPStatusError):
        sync(s, FakeClient(fail=True))
    assert [j.id for j, _ in s.unlogged_applied()] == [a.id, b.id]


def test_claimed_job_is_not_appended_twice(tmp_path):
    s = JobStore(tmp_path / "db")
    a, b = _submitted(s, "a", "b")
    s.claim_sheet_row(a.id)  # another process is appending it
    client = FakeClient()
    assert [r[0] for r in sync(s, client)] == ["Cob"]


def test_dry_run_writes_and_claims_nothing(tmp_path):
    s = JobStore(tmp_path / "db")
    _submitted(s, "a")
    client = FakeClient()
    assert len(sync(s, client, dry_run=True)) == 1
    assert client.appended == [] and len(s.unlogged_applied()) == 1


def test_dry_run_without_client_lists_all_rows(tmp_path):
    s = JobStore(tmp_path / "db")
    _submitted(s, "a", "b")
    assert len(sync(s, None, dry_run=True)) == 2
    assert sync(s, None) == []


def _prefs(monkeypatch, sheet_id="SHEET"):
    monkeypatch.setattr(sheet, "load_preferences",
                        lambda: SimpleNamespace(google_sheet_id=sheet_id, google_sheet_tab="Sheet1"))


def test_sync_quietly_is_off_without_key(tmp_path, monkeypatch):
    s = JobStore(tmp_path / "db")
    _submitted(s, "a")
    _prefs(monkeypatch)
    assert sync_quietly(s) == 0


def test_sync_quietly_swallows_errors(tmp_path, monkeypatch, caplog):
    s = JobStore(tmp_path / "db")
    _submitted(s, "a")
    _prefs(monkeypatch)
    monkeypatch.setattr(sheet, "connect", lambda *a, **k: FakeClient(fail=True))
    with caplog.at_level(logging.WARNING):
        assert sync_quietly(s) == 0
    assert "Google Sheet" in caplog.text and len(s.unlogged_applied()) == 1


def test_sync_quietly_appends(tmp_path, monkeypatch):
    s = JobStore(tmp_path / "db")
    _submitted(s, "a", "b")
    _prefs(monkeypatch)
    client = FakeClient()
    monkeypatch.setattr(sheet, "connect", lambda *a, **k: client)
    assert sync_quietly(s) == 2


def test_client_requests():
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"values": [["A", "https://a"], [], ["B", "https://b"]]})
        return httpx.Response(200, json={"updatedRange": "Sheet1!A6:M6"})

    client = SheetClient(httpx.Client(transport=httpx.MockTransport(handler)), lambda: "TOK", "ID", "Sheet1")
    assert client.rows() == [["A", "https://a"], [], ["B", "https://b"]]
    client.write(6, [["x"] * 13])
    get, put = seen
    assert get.url.path == "/v4/spreadsheets/ID/values/Sheet1!A3:M"
    assert get.url.params["valueRenderOption"] == "FORMULA"
    assert put.method == "PUT" and put.url.path == "/v4/spreadsheets/ID/values/Sheet1!A6:M6"
    assert put.url.params["valueInputOption"] == "USER_ENTERED"
    assert json.loads(put.content) == {"values": [["x"] * 13]}
    assert all(r.headers["Authorization"] == "Bearer TOK" for r in seen)


def test_client_raises_on_error_status():
    client = SheetClient(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(403))),
                         lambda: "TOK", "ID", "Sheet1")
    with pytest.raises(httpx.HTTPStatusError):
        client.write(3, [["x"]])


def test_rows_go_after_the_last_filled_row_even_with_gaps(tmp_path):
    s = JobStore(tmp_path / "db")
    _submitted(s, "a", "b")
    client = FakeClient(existing=[["Old", "https://old/1"], [], ["Old", "https://old/2"]])  # rows 3-5, a gap at 4
    sync(s, client)
    assert [start for start, _ in client.written] == [6]


def test_claim_failure_mid_batch_releases_earlier_claims(tmp_path, monkeypatch):
    s = JobStore(tmp_path / "db")
    a, b, c = _submitted(s, "a", "b", "c")
    real = s.claim_sheet_row

    def claim(job_id):
        if job_id == c.id:
            raise RuntimeError("database is locked")
        return real(job_id)

    monkeypatch.setattr(s, "claim_sheet_row", claim)
    with pytest.raises(RuntimeError):
        sync(s, FakeClient())
    assert [j.id for j, _ in s.unlogged_applied()] == [a.id, b.id, c.id]


def test_interrupt_during_write_releases_claims(tmp_path):
    s = JobStore(tmp_path / "db")
    _submitted(s, "a")

    class Interrupted(FakeClient):
        def write(self, start_row, rows):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        sync(s, Interrupted())
    assert len(s.unlogged_applied()) == 1


def test_ashby_application_link_matches_the_posting_link(tmp_path):
    s = JobStore(tmp_path / "db")
    j = make_job(s, "a", url="https://jobs.ashbyhq.com/acme/1234-abcd/application?embed=true")
    s.set_state(j.id, "submitted")
    client = FakeClient(links=["  https://jobs.ashbyhq.com/acme/1234-abcd?utm_source=Simplify  "])
    assert sync(s, client) == [] and s.unlogged_applied() == []


def test_hyperlink_formula_link_matches(tmp_path):
    s = JobStore(tmp_path / "db")
    (a,) = _submitted(s, "a")
    client = FakeClient(links=[f'=HYPERLINK("{a.url}", "Apply")'])
    assert sync(s, client) == []


def test_query_that_names_the_job_still_tells_jobs_apart(tmp_path):
    s = JobStore(tmp_path / "db")
    j = make_job(s, "a", url="https://www.oldmissioncapital.com/careers/?gh_jid=111")
    s.set_state(j.id, "submitted")
    client = FakeClient(links=["https://www.oldmissioncapital.com/careers/?gh_jid=222"])
    assert len(sync(s, client)) == 1


def test_jobvite_link_params_are_ignored(tmp_path):
    s = JobStore(tmp_path / "db")
    j = make_job(s, "a", url="https://jobs.jobvite.com/laborie/job/oQOXAfwV")
    s.set_state(j.id, "submitted")
    client = FakeClient(links=["https://jobs.jobvite.com/laborie/job/oQOXAfwV?nl=1&nl=1&fr=false&utm_source=Simplify"])
    assert sync(s, client) == [] and s.unlogged_applied() == []


def test_written_link_is_the_posting_link(tmp_path):
    job = make_job(JobStore(tmp_path / "db"), "a",
                   url="https://jobs.ashbyhq.com/acme/1234-abcd/application?embed=true")
    assert row_for(job, AT)[1] == "https://jobs.ashbyhq.com/acme/1234-abcd"


def test_sync_quietly_waits_for_another_writer_then_gives_up(tmp_path, monkeypatch):
    s = JobStore(tmp_path / "db")
    _submitted(s, "a")
    _prefs(monkeypatch)
    client = FakeClient()
    monkeypatch.setattr(sheet, "connect", lambda *a, **k: client)
    monkeypatch.setattr(sheet, "LOCK_WAIT_SECONDS", 0.2)
    other = sheet.SheetLock()
    assert other.acquire()
    try:
        assert sync_quietly(s) == 0
    finally:
        other.release()
    assert client.written == [] and len(s.unlogged_applied()) == 1
    assert sync_quietly(s) == 1


def test_blank_link_is_never_already_in_sheet(tmp_path):
    s = JobStore(tmp_path / "db")
    listing = Listing(simplify_id="manual:x", company="Acme", title="Engineer", locations=[], url="")
    job = s.add(listing, "other")
    s.set_state(job.id, "applied", "marked by owner")
    client = FakeClient(links=["", "-"])
    assert [r[1] for r in sync(s, client)] == [""]
