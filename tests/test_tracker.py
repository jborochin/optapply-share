import sqlite3
from contextlib import closing

from optapply.tracker import JobStore, Listing


def L(sid, company="Acme", title="Software Engineer", locs=("Denver, CO",)):
    return Listing(simplify_id=sid, company=company, title=title, locations=list(locs), url=f"https://x/{sid}")


def test_add_once_per_simplify_id(tmp_path):
    s = JobStore(tmp_path / "db")
    j = s.add(L("a"), "greenhouse")
    assert j.state == "discovered" and len(j.nonce) == 8 and j.ats == "greenhouse"
    assert s.add(L("a"), "greenhouse") is None


def test_repost_is_duplicate(tmp_path):
    s = JobStore(tmp_path / "db")
    first = s.add(L("a"), "greenhouse")
    again = s.add(L("b", company="ACME", title="Software  Engineer", locs=("Denver, CO", "Remote")), "greenhouse")
    assert again.state == "filtered_out" and again.state_reason == f"duplicate of {first.id}"
    assert s.add(L("c", locs=("Austin, TX",)), "greenhouse").state == "discovered"


def test_state_changes_are_logged_and_ordered(tmp_path):
    s = JobStore(tmp_path / "db")
    a, b = s.add(L("a"), "lever"), s.add(L("b", title="Backend Engineer"), "lever")
    s.set_state(a.id, "scored", score=50, score_reason="ok")
    s.set_state(b.id, "scored", score=80, score_reason="great")
    assert [j.id for j in s.by_state("scored", order_by_score=True)] == [b.id, a.id]
    assert s.events(a.id)[-1] == ("discovered", "scored", "")
    assert s.get(a.id).score == 50


def test_same_url_is_duplicate(tmp_path):
    s = JobStore(tmp_path / "db")
    first = s.add(Listing(simplify_id="a", company="Acme", title="SWE", locations=["Austin, TX"], url="https://x/job?id=1"), "other")
    dup = s.add(Listing(simplify_id="b", company="Acme Inc", title="Software Engineer", locations=["Remote"], url="https://x/job?id=1"), "other")
    other = s.add(Listing(simplify_id="c", company="Acme", title="SWE II", locations=["Remote"], url="https://x/job?id=2"), "other")
    assert dup.state == "filtered_out" and dup.state_reason == f"duplicate of {first.id}" and other.state == "discovered"


def test_corrected_url_reopens_a_job_without_description(tmp_path):
    s = JobStore(tmp_path / "db")
    j = s.add(Listing(simplify_id="a", company="Acme", title="SWE", locations=["Austin, TX"], url="https://x/job"), "other")
    s.set_state(j.id, "no_description", "landing page", attempts=3)
    assert s.add(Listing(simplify_id="a", company="Acme", title="SWE", locations=["Austin, TX"], url="https://x/job?id=1"), "other") is None
    j = s.get(j.id)
    assert j.url == "https://x/job?id=1" and j.state == "discovered" and j.attempts == 0


def test_queries_for_the_bot(tmp_path):
    s = JobStore(tmp_path / "db")
    a, b, c = s.add(L("a"), "lever"), s.add(L("b", title="Backend"), "workday"), s.add(L("c", title="ML"), "lever")
    s.set_state(a.id, "ready_manual", score=70)
    s.set_state(c.id, "ready_auto", score=90)
    s.set_state(b.id, "no_description", "workday: link only")
    assert [j.id for j in s.ready_since("2000-01-01")] == [c.id, a.id]
    assert s.ready_since("2999-01-01") == []
    assert s.counts() == {"ready_manual": 1, "ready_auto": 1, "no_description": 1}
    assert [j.id for j in s.recent({"ready_manual", "ready_auto"}, 1, order_by_score=True)] == [c.id]


def test_job_answers_roundtrip(tmp_path):
    s = JobStore(tmp_path / "db")
    j = s.add(L("1"), "lever")
    s.set_job_answer(j.id, "q1", "Yes")
    s.set_job_answer(j.id, "q1", "No")
    assert s.job_answers(j.id) == {"q1": "No"} and s.job_answers(999) == {}


def test_open_count_by_company_key(tmp_path):
    s = JobStore(tmp_path / "db")
    a, b, c = s.add(L("1", "Further"), "greenhouse"), s.add(L("2", "further", "SWE II"), "greenhouse"), \
        s.add(L("3", "FURTHER", "Data Engineer"), "greenhouse")
    s.set_state(a.id, "submitted")
    s.set_state(b.id, "interview")
    s.set_state(c.id, "rejected")
    assert s.open_count("Further") == 2 and s.open_count("Other") == 0


def test_applications_and_submissions_since(tmp_path):
    s = JobStore(tmp_path / "db")
    j = s.add(L("1"), "lever")
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4 x")
    assert not s.has_application(j.id) and s.submissions_since("2000-01-01T00:00:00+00:00") == 0
    s.record_application(j.id, pdf=pdf, answers_json="{}", filled_png="f.png", submitted_png="s.png", mode="live")
    assert s.has_application(j.id) and s.submissions_since("2000-01-01T00:00:00+00:00") == 1
    assert s.submissions_since("2999-01-01T00:00:00+00:00") == 0


def test_fill_settable(tmp_path):
    s = JobStore(tmp_path / "db")
    j = s.add(L("1"), "lever")
    s.set_state(j.id, "awaiting_approval", fill='{"signature": "x", "values": {}}')
    assert s.get(j.id).fill == '{"signature": "x", "values": {}}'


def test_old_db_gets_fill_column(tmp_path):
    import sqlite3
    db = tmp_path / "db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, simplify_id TEXT NOT NULL UNIQUE,"
                " company TEXT NOT NULL, company_key TEXT NOT NULL, title TEXT NOT NULL, title_key TEXT NOT NULL,"
                " locations TEXT NOT NULL, url TEXT NOT NULL, ats TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',"
                " posted_at INTEGER NOT NULL DEFAULT 0, description TEXT, state TEXT NOT NULL,"
                " state_reason TEXT NOT NULL DEFAULT '', score INTEGER, score_reason TEXT NOT NULL DEFAULT '',"
                " out_dir TEXT, nonce TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,"
                " updated_at TEXT NOT NULL)")
    con.commit()
    con.close()
    s = JobStore(db)
    j = s.add(L("1"), "lever")
    assert s.get(j.id).fill == ""


def _first_at(s, job_id, state):
    import sqlite3
    with sqlite3.connect(s.db_path) as db:
        return db.execute("SELECT min(at) FROM job_events WHERE job_id = ? AND to_state = ?", (job_id, state)).fetchone()[0]


def test_submitted_and_marked_jobs_are_listed_oldest_first(tmp_path):
    s = JobStore(tmp_path / "db")
    a, b, c = (s.add(L(x, company=f"Co{x}"), "greenhouse") for x in "abc")
    s.set_state(a.id, "submitted")
    s.set_state(b.id, "applied")
    s.set_state(c.id, "ready_manual")
    listed = s.unlogged_applied()
    assert [j.id for j, _ in listed] == [a.id, b.id]
    assert listed[0][1] == _first_at(s, a.id, "submitted") and listed[1][1] == _first_at(s, b.id, "applied")


def test_first_event_time_is_used(tmp_path):
    s = JobStore(tmp_path / "db")
    a = s.add(L("a"), "greenhouse")
    s.set_state(a.id, "submitted")
    s.set_state(a.id, "interview")
    s.set_state(a.id, "applied")
    assert s.unlogged_applied()[0][1] == _first_at(s, a.id, "submitted")


def test_skipped_job_is_not_listed(tmp_path):
    s = JobStore(tmp_path / "db")
    a = s.add(L("a"), "greenhouse")
    s.set_state(a.id, "applied")
    s.set_state(a.id, "skipped")
    assert s.unlogged_applied() == []


def test_claim_is_won_once(tmp_path):
    s = JobStore(tmp_path / "db")
    a = s.add(L("a"), "greenhouse")
    s.set_state(a.id, "submitted")
    assert s.claim_sheet_row(a.id) is True
    assert s.claim_sheet_row(a.id) is False
    assert a.id not in [j.id for j, _ in s.unlogged_applied()]


def test_release_makes_job_listed_again(tmp_path):
    s = JobStore(tmp_path / "db")
    a = s.add(L("a"), "greenhouse")
    s.set_state(a.id, "submitted")
    s.claim_sheet_row(a.id)
    s.release_sheet_row(a.id)
    assert [j.id for j, _ in s.unlogged_applied()] == [a.id]


def _age_claims(s, minutes):
    import sqlite3
    from datetime import datetime, timedelta, timezone
    old = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    with sqlite3.connect(s.db_path) as db:
        db.execute("UPDATE sheet_log SET at = ?", (old,))


def test_fresh_pending_claim_is_not_listed(tmp_path):
    s = JobStore(tmp_path / "db")
    a = s.add(L("a"), "greenhouse")
    s.set_state(a.id, "submitted")
    s.claim_sheet_row(a.id)
    _age_claims(s, 5)
    assert s.unlogged_applied() == [] and s.claim_sheet_row(a.id) is False


def test_stale_claim_is_listed_and_can_be_taken_again(tmp_path):
    s = JobStore(tmp_path / "db")
    a = s.add(L("a"), "greenhouse")
    s.set_state(a.id, "submitted")
    s.claim_sheet_row(a.id)  # the process holding it died before appending
    _age_claims(s, 11)
    assert [j.id for j, _ in s.unlogged_applied()] == [a.id]
    assert s.claim_sheet_row(a.id) is True and s.claim_sheet_row(a.id) is False


def test_finished_claim_is_never_listed_again(tmp_path):
    s = JobStore(tmp_path / "db")
    a = s.add(L("a"), "greenhouse")
    s.set_state(a.id, "submitted")
    s.claim_sheet_row(a.id)
    s.finish_sheet_rows([a.id])
    _age_claims(s, 60)
    assert s.unlogged_applied() == [] and s.claim_sheet_row(a.id) is False


def test_old_sheet_log_gets_done_column(tmp_path):
    import sqlite3
    with sqlite3.connect(tmp_path / "db") as db:
        db.execute("CREATE TABLE sheet_log (job_id INTEGER PRIMARY KEY, at TEXT NOT NULL)")
    s = JobStore(tmp_path / "db")
    a = s.add(L("a"), "greenhouse")
    s.set_state(a.id, "submitted")
    assert s.claim_sheet_row(a.id) is True
    s.finish_sheet_rows([a.id])


def manual(s, company="Acme, Inc", title="Software Engineer", url="https://jobs.lever.co/acme/1"):
    return s.add_manual(company=company, title=title, url=url, ats="lever", description="Build things.")


def test_add_manual_starts_tailoring(tmp_path):
    s = JobStore(tmp_path / "db")
    j = manual(s)
    assert (j.state, j.state_reason, j.manual, j.announced) == ("tailoring", "added by you", 1, 1)
    assert j.simplify_id.startswith("manual:") and j.locations == [] and j.description == "Build things."


def test_two_manual_jobs_without_links_are_not_duplicates(tmp_path):
    s = JobStore(tmp_path / "db")
    a, b = manual(s, "", "", ""), manual(s, "", "", "")
    assert a.state == b.state == "tailoring" and s.find_by_link("") is None
    assert s.same_role("", "") == [] and s.hand_held(a)


def test_find_by_link_ignores_tracking_and_prefers_the_original(tmp_path):
    s = JobStore(tmp_path / "db")
    first = s.add(L("a"), "other")
    dup = s.add(Listing(simplify_id="b", company="Z", title="Z", locations=[], url="https://x/a"), "other")
    assert dup.state == "filtered_out" and s.find_by_link("https://x/a?utm_source=q").id == first.id
    assert s.find_by_link("https://x/zzz") is None


def test_same_role_ignores_location_and_exclusion(tmp_path):
    s = JobStore(tmp_path / "db")
    a, b = s.add(L("a"), "lever"), s.add(L("b", locs=("Austin, TX",)), "lever")
    assert [j.id for j in s.same_role("ACME", "software  engineer")] == [a.id, b.id]
    assert [j.id for j in s.same_role("Acme", "Software Engineer", exclude=a.id)] == [b.id]


def test_later_listing_matching_a_manual_job_is_filtered(tmp_path):
    s = JobStore(tmp_path / "db")
    m = manual(s, url="https://www.linkedin.com/jobs/view/1")
    j = s.add(Listing(simplify_id="l", company="acme inc", title="software  engineer", locations=["Austin, TX"],
                      url="https://jobs.lever.co/acme/1"), "lever")
    assert j.state == "filtered_out" and j.state_reason == f"duplicate of {m.id}"


def test_later_listing_with_manual_link_plus_tracking_is_filtered(tmp_path):
    s = JobStore(tmp_path / "db")
    m = manual(s, "", "")
    j = s.add(Listing(simplify_id="l", company="Other", title="Other", locations=[],
                      url="https://jobs.lever.co/acme/1?utm_source=x"), "lever")
    assert j.state == "filtered_out" and j.state_reason == f"duplicate of {m.id}"


def test_listing_with_other_title_is_not_filtered(tmp_path):
    s = JobStore(tmp_path / "db")
    manual(s)
    j = s.add(Listing(simplify_id="l", company="Acme Inc", title="Data Engineer", locations=[],
                      url="https://jobs.lever.co/acme/2"), "lever")
    assert j.state == "discovered" and not s.hand_held(j)


def test_filled_in_company_and_title_are_matched_on(tmp_path):
    s = JobStore(tmp_path / "db")
    m = manual(s, "", "", "")
    s.set_state(m.id, "tailoring", company="Beta", title="SRE", locations=["Remote"])
    assert s.get(m.id).locations == ["Remote"] and [j.id for j in s.same_role("beta", "sre")] == [m.id]
    assert s.transition(m.id, "tailoring", "ready_manual", title="Site Engineer", manual=1, ats="ashby")
    assert [j.id for j in s.same_role("Beta", "site engineer")] == [m.id] and s.get(m.id).ats == "ashby"


def test_old_database_gains_manual_column(tmp_path):
    s = JobStore(tmp_path / "db")
    s.add(L("a"), "lever")
    with closing(sqlite3.connect(tmp_path / "db")) as db, db:
        db.execute("ALTER TABLE jobs DROP COLUMN manual")
    assert [j.manual for j in JobStore(tmp_path / "db").all_jobs()] == [0]
