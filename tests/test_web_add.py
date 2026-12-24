from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from optapply import bot, paths, sheet
from optapply.apply.fieldq import FieldQuestionStore
from optapply.discovery.prefs import Preferences
from optapply.questions import QuestionStore
from optapply.tracker import JobStore, Listing
from optapply.web.app import create_app
from tests.test_apply_stage import pdf_file
from tests.test_web import HOST, SAME

POST = {"Origin": f"https://{HOST}"}
TEXT = "Backend engineer. Java."


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "db"
    jobs, launched = JobStore(db), []
    state = {"launch": lambda i: launched.append(i) or True, "now": lambda: datetime.now(timezone.utc),
             "running": False}
    app = create_app(jobs=jobs, fieldqs=FieldQuestionStore(db), questions=QuestionStore(db),
                     answers_path=paths.ANSWERS,
                     prefs_loader=lambda: Preferences(roles=[], categories=[], exclude_title_words=[],
                                                      preferred_locations=[]),
                     launch_run=lambda: True, launch_apply=lambda: True, dashboard_url=f"https://{HOST}",
                     launch_add=lambda i: state["launch"](i), now=lambda: state["now"](),
                     is_running=lambda: state["running"])
    client = TestClient(app, base_url=f"https://{HOST}", follow_redirects=False)

    def added(state_="ready_manual", url="", ats="other", company="Initech", title="Engineer", **fields):
        j = jobs.add_manual(company=company, title=title, url=url, ats=ats, description=TEXT)
        out = tmp_path / "jobs" / str(j.id)
        pdf_file(out / "Resume.pdf")
        jobs.set_state(j.id, state_, "added by you", out_dir=str(out), **fields)
        return jobs.get(j.id)

    return client, jobs, launched, state, added


def test_roles_page_has_add_button_and_form(env):
    client, *_ = env
    assert 'href="/add"' in client.get("/jobs").text
    html = client.get("/add").text
    for part in ('name="link"', 'name="description"', 'name="company"', 'name="title"', "Tailor resume"):
        assert part in html


def test_add_form_creates_job_and_starts_it(env):
    client, jobs, launched, _, _ = env
    r = client.post("/add", data={"description": "Line one\r\nLine two"}, headers=POST)
    [job] = jobs.all_jobs()
    assert (r.status_code, r.headers["location"]) == (303, f"/job/{job.id}") and launched == [job.id]
    assert job.state == "tailoring" and job.description == "Line one\nLine two"
    html = client.get(f"/job/{job.id}").text
    assert "Tailoring" in html and f"/job/{job.id}/progress" in html and "Unknown company" in html
    assert client.post("/add", data={"description": "Line one\r\nLine two"}, headers=POST).status_code == 303
    assert launched == [job.id]


def test_add_error_keeps_typed_values(env):
    client, jobs, launched, _, _ = env
    r = client.post("/add", data={"link": "linkedin.com/jobs/view/4", "company": "Acme & Co"}, headers=POST)
    assert r.status_code == 200 and "optapply never opens LinkedIn" in r.text
    assert 'value="linkedin.com/jobs/view/4"' in r.text and 'value="Acme &amp; Co"' in r.text
    assert jobs.all_jobs() == [] and launched == []


def test_add_is_refused_while_a_run_works_on_the_tracked_job(env):
    client, jobs, launched, state, _ = env
    j = jobs.add(Listing(simplify_id="1", company="Acme", title="SWE", locations=[], url="https://x.example/1"), "other")
    jobs.set_state(j.id, "ready_auto", description=TEXT)
    state["running"] = True
    r = client.post("/add", data={"link": "https://x.example/1"}, headers=POST)
    assert "A run is working through jobs right now" in r.text and launched == []


def test_add_requires_same_origin(env):
    client, jobs, *_ = env
    assert client.post("/add", data={"description": TEXT}).status_code == 403 and jobs.all_jobs() == []


def test_progress_polls_then_refreshes(env):
    client, jobs, _, state, added = env
    j = added("tailoring")
    r = client.get(f"/job/{j.id}/progress")
    assert "every 4s" in r.text and "hx-refresh" not in r.headers
    jobs.set_state(j.id, "ready_manual", "added by you")
    r = client.get(f"/job/{j.id}/progress")
    assert r.text == "" and r.headers["hx-refresh"] == "true"


def test_dead_process_offers_retry(env):
    client, jobs, launched, state, added = env
    j = added("tailoring")
    state["now"] = lambda: datetime.now(timezone.utc) + timedelta(seconds=90)
    assert client.get(f"/job/{j.id}/progress").headers["hx-refresh"] == "true"
    html = client.get(f"/job/{j.id}").text
    assert f'action="/job/{j.id}/tailor"' in html and "/progress" not in html
    assert client.post(f"/job/{j.id}/tailor", headers=POST).status_code == 303 and launched == [j.id]


@pytest.mark.parametrize("how", ["false", "raises"])
def test_failed_launch_offers_retry(env, how):
    client, jobs, _, state, _ = env

    def launch(i):
        if how == "raises":
            raise OSError("no python")
        return False

    state["launch"] = launch
    client.post("/add", data={"description": TEXT}, headers=POST)
    [job] = jobs.all_jobs()
    assert job.state == "tailor_failed" and job.state_reason.startswith("couldn't start tailoring")
    assert f'action="/job/{job.id}/tailor"' in client.get(f"/job/{job.id}").text


def test_retry_with_pasted_text(env):
    client, jobs, launched, _, added = env
    j = added("tailor_failed", url="https://www.linkedin.com/jobs/view/2")
    r = client.post(f"/job/{j.id}/tailor", data={"description": "New text"}, headers=POST)
    assert r.status_code == 303 and launched == [j.id] and jobs.get(j.id).description == "New text"


def test_tailor_error_is_shown_on_the_job_page(env):
    client, jobs, launched, _, _ = env
    j = jobs.add(Listing(simplify_id="1", company="Acme", title="SWE", locations=[],
                         url="https://acme.wd5.myworkdayjobs.com/job/1"), "workday")
    jobs.set_state(j.id, "no_description")
    r = client.post(f"/job/{j.id}/tailor", headers=POST)
    assert r.status_code == 200 and "Workday pages can&#39;t be read" in r.text and "Acme" in r.text
    assert launched == [] and jobs.get(j.id).state == "no_description"
    assert "Tailor a resume" in client.get(f"/job/{j.id}").text
    assert client.post("/job/999/tailor", headers=POST).status_code == 404


def test_failed_job_is_listed_and_can_be_skipped(env):
    client, jobs, _, _, added = env
    failed, busy = added("tailor_failed", company="Failed Co"), added("tailoring", company="Busy Co")
    run = jobs.add(Listing(simplify_id="1", company="Runco", title="SWE", locations=[], url="https://x/1"), "other")
    jobs.set_state(run.id, "tailor_failed")
    html = client.get("/jobs").text
    assert "Failed Co" in html and "Busy Co" in html and "Runco" not in html and "Tailoring…" in html
    r = client.post(f"/job/{failed.id}/status", data={"status": "skipped", "from": "tailor_failed"}, headers=SAME)
    assert "Marked skipped" in r.text and jobs.get(failed.id).state == "skipped"


def test_prefilled_job_page_has_finish_on_pc(env):
    client, jobs, _, _, added = env
    j = added("apply_yourself", url="https://jobs.lever.co/acme/1", ats="lever", fill='{"values": {}}')
    html = client.get(f"/job/{j.id}").text
    assert "Finish on PC" in html and f'hx-post="/solve/{j.id}"' in html and "Open posting" in html
    assert "Try filling again" not in html and "Resume PDF" in html


def test_unfilled_supported_form_can_be_tried_again(env):
    client, jobs, launched, _, added = env
    j = added(url="https://jobs.lever.co/acme/1", ats="lever")
    assert "Try filling again" in client.get(f"/job/{j.id}").text
    assert client.post(f"/job/{j.id}/tailor", headers=POST).status_code == 303 and launched == [j.id]
    other = added(url="https://x.example/9", company="Other")
    assert "Try filling again" not in client.get(f"/job/{other.id}").text


def test_page_links_to_the_application_already_sent(env):
    client, jobs, _, _, added = env
    old = jobs.add(Listing(simplify_id="1", company="Initech", title="Engineer", locations=["Austin"],
                           url="https://x/1"), "other")
    jobs.set_state(old.id, "applied")
    j = added()
    assert f'href="/application/{old.id}"' in client.get(f"/job/{j.id}").text


def test_job_without_link_has_no_posting_button(env):
    client, jobs, _, _, added = env
    j = added(company="", title="")
    for path in (f"/job/{j.id}", "/"):
        html = client.get(path).text
        assert "Open posting" not in html and "Open link" not in html and 'href=""' not in html
        assert "Unknown company" in html and "Unknown role" in html
    jobs.set_state(j.id, "applied", "dashboard")
    html = client.get(f"/application/{j.id}").text
    assert 'href=""' not in html and "Posting</a>" not in html and "Unknown company" in html
    assert "Unknown company" in client.get("/applied").text and "Unknown company" in client.get("/activity").text


def test_blank_names_in_sheet_and_telegram(env):
    *_, added = env
    j = added(company="", title="")
    row = sheet.row_for(j, "2026-08-31T18:00:00+00:00")
    assert (row[0], row[1], row[2]) == ("Unknown company", "", "Unknown role")
    assert "Unknown company — Unknown role" in bot.job_line(j)
    assert bot.job_card(j).split("\n")[0].endswith("Unknown company — Unknown role")
    assert not bot.job_card(j).endswith("\n")


def test_mark_applied_moves_to_applied_page(env, monkeypatch):
    client, jobs, _, _, added = env
    monkeypatch.setattr(sheet, "sync_in_background", lambda jobs: None)
    j = added(company="Moved Co")
    r = client.post(f"/job/{j.id}/status", data={"status": "applied", "from": "ready_manual"}, headers=SAME)
    assert "Marked applied" in r.text and "Moved Co" in client.get("/applied").text
    assert "Moved Co" not in client.get("/jobs").text


def test_progress_events_stay_out_of_the_activity_feed(env):
    client, jobs, _, _, added = env
    j = added("tailoring")
    jobs.transition(j.id, "tailoring", "tailoring", "added by you", company="Quiet")
    assert client.get("/activity").text.count("Tailoring a resume") == 1
