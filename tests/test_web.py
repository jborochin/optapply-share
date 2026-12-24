import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from optapply import paths
from optapply.apply.answers import load_answers, wording_key
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.form import FormField
from optapply.apply.resolve import Gap
from optapply.apply.review import fill_tag
from optapply.discovery.prefs import Preferences
from optapply.questions import QuestionStore
from optapply.tailor.tailor import QuestionDraft
from optapply.tracker import JobStore, Listing
from optapply.web.app import create_app

HOST = "pc.tail1234.ts.net"
SAME = {"Origin": f"https://{HOST}", "HX-Request": "true"}
SPONSOR = FormField(key="q9", label="Will you require sponsorship?", kind="select", required=True, options=["Yes", "No"])


def one_page_pdf(path):
    w = PdfWriter()
    w.add_blank_page(612, 792)
    with open(path, "wb") as f:
        w.write(f)


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "db"
    jobs, fqs, qs = JobStore(db), FieldQuestionStore(db), QuestionStore(db)
    launched = {"run": 0, "apply": 0}
    ids = {}
    for i, (state, company) in enumerate([("awaiting_approval", "Self Financial"), ("needs_answers", "Garmin"),
                                          ("apply_yourself", "Affirm"), ("ready_manual", "JPMorgan"),
                                          ("submit_failed", "Kira"), ("submitted", "DMC"),
                                          ("no_description", "BigCo")], start=1):
        j = jobs.add(Listing(simplify_id=str(i), company=company, title="Software Engineer", locations=["Denver, CO"],
                             url=f"https://jobs.example/{i}"), "lever")
        out = tmp_path / "jobs" / str(i)
        out.mkdir(parents=True)
        one_page_pdf(out / "Alex_Sample_Resume.pdf")
        (out / "filled.png").write_bytes(b"\x89PNG filled")
        (out / "plan.json").write_text("{}", encoding="utf-8")
        fill = json.dumps({"signature": "s", "values": {
            "q9": {"value": "No", "source": "learned", "label": "Will you require sponsorship?"},
            "first_name": {"value": "Alex", "source": "standard", "label": "First Name"}}})
        jobs.set_state(j.id, state, "CAPTCHA on the form" if state == "apply_yourself" else "", score=80,
                       out_dir=str(out), fill=fill)
        ids[state] = j.id
    jobs.record_application(ids["submitted"], pdf=tmp_path / "jobs" / "6" / "Alex_Sample_Resume.pdf",
                            answers_json=jobs.get(ids["submitted"]).fill, filled_png="", submitted_png="", mode="live")
    fq = fqs.create(ids["needs_answers"], Gap(field=SPONSOR, reason="x", proposal="No", sensitive=True))
    tech = qs.create(QuestionDraft(entry_id="northwind", term="Kafka", bullet_id="northwind-1", rewrite="with Kafka"), "Acme", "SWE")

    def launch(kind):
        def go():
            launched[kind] += 1
            return True
        return go

    app = create_app(jobs=jobs, fieldqs=fqs, questions=qs, answers_path=paths.ANSWERS,
                     prefs_loader=lambda: Preferences(roles=[], categories=[], exclude_title_words=[],
                                                      preferred_locations=[]),
                     launch_run=launch("run"), launch_apply=launch("apply"), dashboard_url=f"https://{HOST}",
                     preview_render=lambda pdf, out: out.write_bytes(b"PNG pages of " + pdf.name.encode()))
    client = TestClient(app, base_url=f"https://{HOST}")
    return client, jobs, fqs, qs, ids, fq, tech, launched


def test_inbox_lists_every_kind_and_badge(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    html = client.get("/").text
    for text in ("Self Financial", "Garmin", "Will you require sponsorship?", "Kafka", "Affirm", "CAPTCHA on the form",
                 "JPMorgan", "Kira"):
        assert text in html
    assert "BigCo" not in html and "DMC" not in html
    assert re.search(r'class="badge"[^>]*>6<', html)


def test_answer_field_via_web_learns_and_swaps_card(env):
    client, jobs, fqs, qs, ids, fq, tech, launched = env
    r = client.post(f"/field/{fq.id}", data={"value": "No"}, headers=SAME)
    assert r.status_code == 200 and "Saved" in r.text and "Only this job" in r.text and "<html" not in r.text
    assert load_answers().learned[wording_key(SPONSOR.label, SPONSOR.options)].value == "No"
    assert jobs.get(ids["needs_answers"]).state == "ready_auto" and launched["apply"] == 1
    r = client.post(f"/field/{fq.id}/only-this-job", headers=SAME)
    assert "this job only" in r.text and wording_key(SPONSOR.label, SPONSOR.options) not in load_answers().learned


def test_bad_option_shows_inline_error(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    r = client.post(f"/field/{fq.id}", data={"value": "Maybe"}, headers=SAME)
    assert "Pick one of" in r.text and fqs.get(fq.id).status == "open"


def test_post_to_answered_question_shows_current_state(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    client.post(f"/field/{fq.id}", data={"value": "No"}, headers=SAME)
    r = client.post(f"/field/{fq.id}", data={"value": "Yes"}, headers=SAME)
    assert r.status_code == 200 and "Already answered: No" in r.text and fqs.get(fq.id).answer == "No"
    r = client.post(f"/tech/{tech.id}", data={"confirmed": "yes"}, headers=SAME)
    r = client.post(f"/tech/{tech.id}", data={"confirmed": "no"}, headers=SAME)
    assert "Already answered" in r.text and qs.get(tech.id).status == "confirmed"


def test_approve_with_fresh_tag_launches_and_stale_tag_refuses(env):
    client, jobs, fqs, qs, ids, fq, tech, launched = env
    job = jobs.get(ids["awaiting_approval"])
    page = client.get(f"/approve/{job.id}").text
    assert f"/files/{job.id}/filled.png" in page and "Will you require sponsorship?" in page and "First Name" not in page
    assert fill_tag(job.fill) in page
    r = client.post(f"/approve/{job.id}", data={"tag": "deadbeef"}, headers=SAME)
    assert "This form changed" in r.text and jobs.get(job.id).state == "awaiting_approval"
    r = client.post(f"/approve/{job.id}", data={"tag": fill_tag(job.fill)}, headers=SAME)
    assert "Submitting" in r.text and jobs.get(job.id).state == "approved" and launched["apply"] == 1


def test_skip_approval(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    job = jobs.get(ids["awaiting_approval"])
    r = client.post(f"/skip/{job.id}", data={"tag": fill_tag(job.fill)}, headers=SAME)
    assert "Skipped" in r.text and jobs.get(job.id).state == "skipped"


def test_tech_answer_via_web(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    r = client.post(f"/tech/{tech.id}", data={"confirmed": "no"}, headers=SAME)
    assert "Saved" in r.text and qs.get(tech.id).status == "declined"


def test_done_and_skip_on_manual_and_check_cards(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    assert "Marked applied" in client.post(f"/job/{ids['ready_manual']}/status", data={"status": "applied"},
                                           headers=SAME).text
    client.post(f"/job/{ids['submit_failed']}/status", data={"status": "skipped"}, headers=SAME)
    assert jobs.get(ids["ready_manual"]).state == "applied" and jobs.get(ids["submit_failed"]).state == "skipped"
    r = client.post(f"/job/{ids['no_description']}/status", data={"status": "hired"}, headers=SAME)
    assert "t change this job" in r.text and jobs.get(ids["no_description"]).state == "no_description"


def test_status_change_on_applied_tab(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    html = client.get("/applied").text
    assert "DMC" in html and "submitted" in html
    client.post(f"/job/{ids['submitted']}/status", data={"status": "interview"}, headers=SAME)
    assert jobs.get(ids["submitted"]).state == "interview"


def test_jobs_tab_has_link_only_section(env):
    client, *_ = env
    html = client.get("/jobs").text
    assert "Link only" in html and "BigCo" in html and "JPMorgan" in html


def test_job_page(env):
    client, jobs, fqs, qs, ids, *_ = env
    html = client.get(f"/job/{ids['ready_manual']}").text
    assert "JPMorgan" in html and "https://jobs.example/4" in html and f"/files/{ids['ready_manual']}/resume.pdf" in html
    assert client.get("/job/999").status_code == 404


def test_settings_shows_mode_caps_and_run_buttons(env):
    client, jobs, fqs, qs, ids, fq, tech, launched = env
    qs.set_value("last_run", json.dumps({"at": "2027-01-15T07:00:00+00:00", "ok": True, "summary": "tailored 3"}))
    html = client.get("/settings").text
    assert "dry_run" in html and "30" in html and "tailored 3" in html and "preferences.yaml" in html
    assert "started" in client.post("/run", headers=SAME).text and launched["run"] == 1
    assert "started" in client.post("/apply", headers=SAME).text and launched["apply"] == 1


def test_post_without_same_origin_is_refused(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    assert client.post(f"/field/{fq.id}", data={"value": "No"}).status_code == 403
    assert client.post(f"/field/{fq.id}", data={"value": "No"},
                       headers={"Origin": "https://evil.example", "HX-Request": "true"}).status_code == 403
    assert fqs.get(fq.id).status == "open"
    local = TestClient(client.app, base_url="http://127.0.0.1:8765")
    assert local.post(f"/field/{fq.id}", data={"value": "No"},
                      headers={"Origin": "http://127.0.0.1:8765", "HX-Request": "true"}).status_code == 200


def test_files_route_serves_only_known_names(env):
    client, jobs, fqs, qs, ids, *_ = env
    j = ids["awaiting_approval"]
    assert client.get(f"/files/{j}/filled.png").content == b"\x89PNG filled"
    assert client.get(f"/files/{j}/resume.pdf").content.startswith(b"%PDF")
    for name in ("plan.json", "..%2Fplan.json", "Alex_Sample_Resume.pdf", "submitted.png"):
        assert client.get(f"/files/{j}/{name}").status_code == 404
    assert client.get("/files/999/filled.png").status_code == 404


def test_the_resume_opens_in_the_viewer_as_an_image_of_its_pages(env):
    client, jobs, fqs, qs, ids, *_ = env
    j = ids["ready_manual"]
    assert f'data-src="/preview/{j}/resume.pdf"' in client.get("/").text
    r = client.get(f"/preview/{j}/resume.pdf")
    assert r.status_code == 200 and r.content == b"PNG pages of Alex_Sample_Resume.pdf"
    for bad in (f"/preview/{j}/filled.png", f"/preview/{j}/plan.json", f"/preview/{j}/cover_letter.pdf",
                "/preview/999/resume.pdf"):
        assert client.get(bad).status_code == 404


def test_pages_load_no_third_party_assets(env):
    client, jobs, fqs, qs, ids, *_ = env
    for path in ("/", "/jobs", "/applied", "/settings", f"/approve/{ids['awaiting_approval']}"):
        html = client.get(path).text
        assert not re.search(r'<(script|link|img)[^>]+(src|href)="https?://', html), path
        assert '/static/htmx.min.js' in html and 'manifest.webmanifest' in html


def test_application_page_shows_sent_answers_with_labels(env):
    client, jobs, fqs, qs, ids, *_ = env
    html = client.get(f"/application/{ids['submitted']}").text
    assert "Will you require sponsorship?" in html and "No" in html and "live" in html


def test_static_manifest(env):
    client, *_ = env
    m = client.get("/static/manifest.webmanifest").json()
    assert m["display"] == "standalone" and m["start_url"] == "/"


# --- final-review fixes ------------------------------------------------------------------------

def test_status_change_from_a_stale_page_changes_nothing(env):
    client, jobs, fqs, qs, ids, *_ = env
    j = ids["ready_manual"]
    jobs.set_state(j, "interview", "telegram")
    r = client.post(f"/job/{j}/status", data={"status": "applied", "from": "ready_manual"}, headers=SAME)
    assert r.status_code == 200 and "Already interview" in r.text and jobs.get(j).state == "interview"
    r = client.post(f"/job/{j}/status", data={"status": "offer", "from": "interview"}, headers=SAME)
    assert "Marked offer" in r.text and jobs.get(j).state == "offer"


def test_refused_status_shows_inline_error(env):
    client, jobs, fqs, qs, ids, *_ = env
    r = client.post(f"/job/{ids['no_description']}/status", data={"status": "hired", "from": "no_description"},
                    headers=SAME)
    assert r.status_code == 200 and "t change this job" in r.text
    r = client.post("/tech/99999", data={"confirmed": "yes"}, headers=SAME)
    assert r.status_code == 200 and "closed" in r.text


def test_unknown_host_is_refused_even_for_gets(env):
    client, *_ = env
    rebound = TestClient(client.app, base_url="http://evil.example:8765")
    assert rebound.get("/").status_code == 403
    assert rebound.post("/run", headers={"Origin": "http://evil.example:8765", "HX-Request": "true"}).status_code == 403
    assert TestClient(client.app, base_url="http://localhost:8765").get("/").status_code == 200


def test_files_are_never_cached(env):
    client, jobs, fqs, qs, ids, *_ = env
    r = client.get(f"/files/{ids['awaiting_approval']}/filled.png")
    assert r.headers["cache-control"] == "no-store"


def test_non_http_job_links_are_not_rendered(env):
    client, jobs, fqs, qs, ids, *_ = env
    import sqlite3
    db = sqlite3.connect(jobs.db_path)
    db.execute("UPDATE jobs SET url = 'javascript:alert(1)' WHERE id = ?", (ids["ready_manual"],))
    db.commit()
    db.close()
    for path in ("/", f"/job/{ids['ready_manual']}"):
        assert "javascript:" not in client.get(path).text


def test_code_card_and_post(env):
    client, jobs, fqs, qs, ids, *_ = env
    j = ids["awaiting_approval"]
    jobs.set_state(j, "awaiting_code", "verification code")
    html = client.get("/").text
    assert "ENTER CODE" in html and f'hx-post="/code/{j}"' in html
    r = client.post(f"/code/{j}", data={"code": "  ab12cd34 "}, headers=SAME)
    assert "Sending the code" in r.text and qs.get_value(f"code:{j}") == "ab12cd34"
    r = client.post(f"/code/{ids['submitted']}", data={"code": "X"}, headers=SAME)
    assert "isn" in r.text and qs.get_value(f"code:{ids['submitted']}") is None


def test_files_route_serves_the_cover_letter(env):
    client, jobs, fqs, qs, ids, *_ = env
    j = ids["awaiting_approval"]
    assert client.get(f"/files/{j}/cover_letter.pdf").status_code == 404  # none written
    out = Path(jobs.get(j).out_dir) / "cover"
    out.mkdir()
    (out / "Alex_Sample_Cover_Letter.pdf").write_bytes(b"%PDF-1.4 cover")
    assert client.get(f"/files/{j}/cover_letter.pdf").content == b"%PDF-1.4 cover"
    assert f"/files/{j}/cover_letter.pdf" in client.get(f"/approve/{j}").text


def _captcha_app(jobs, fqs, qs, launched):
    def launch_solve(job_id):
        launched.append(job_id)
        return True

    app = create_app(jobs=jobs, fieldqs=fqs, questions=qs, answers_path=paths.ANSWERS,
                     prefs_loader=lambda: Preferences(roles=[], categories=[], exclude_title_words=[],
                                                      preferred_locations=[]),
                     launch_run=lambda: True, launch_apply=lambda: True, launch_solve=launch_solve,
                     dashboard_url=f"https://{HOST}")
    return TestClient(app, base_url=f"https://{HOST}")


def test_captcha_card_shows_on_the_phone_and_opens_one_window(env):
    _, jobs, fqs, qs, ids, *_ = env
    jid = ids["submit_failed"]
    jobs.set_state(jid, "awaiting_captcha", "a captcha appeared at submit")
    launched = []
    client = _captcha_app(jobs, fqs, qs, launched)
    html = client.get("/").text
    assert "SOLVE CAPTCHA" in html and f'hx-post="/solve/{jid}"' in html and "not this device" in html
    first = client.post(f"/solve/{jid}", headers=SAME).text
    second = client.post(f"/solve/{jid}", headers=SAME).text
    assert launched == [jid] and "Opening the form" in first and "opened on your PC anymore" in second
    assert jobs.get(jid).state == "solving"
    html = client.get("/").text
    assert "in a browser window on your PC" in html and f'hx-post="/solve/{jid}"' not in html


def test_captcha_card_can_be_marked_went_through(env):
    _, jobs, fqs, qs, ids, *_ = env
    jid = ids["submit_failed"]
    jobs.set_state(jid, "awaiting_captcha", "a captcha appeared at submit")
    client = _captcha_app(jobs, fqs, qs, [])
    client.post(f"/job/{jid}/status", data={"status": "applied", "from": "awaiting_captcha"}, headers=SAME)
    assert jobs.get(jid).state == "applied"


def test_handed_over_captcha_jobs_can_be_opened_too(env):
    _, jobs, fqs, qs, ids, *_ = env
    launched = []
    client = _captcha_app(jobs, fqs, qs, launched)
    jid = ids["apply_yourself"]  # reason "CAPTCHA on the form", with a stored fill
    assert f'hx-post="/solve/{jid}"' in client.get("/").text
    client.post(f"/solve/{jid}", headers=SAME)
    assert launched == [jid] and jobs.get(jid).state == "solving"


def test_solve_refuses_jobs_without_a_captcha(env):
    _, jobs, fqs, qs, ids, *_ = env
    launched = []
    client = _captcha_app(jobs, fqs, qs, launched)
    client.post(f"/solve/{ids['ready_manual']}", headers=SAME)
    assert launched == [] and jobs.get(ids["ready_manual"]).state == "ready_manual"


def test_pick_several_question_renders_boxes_and_saves_every_tick(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    stack = FormField(key="stack", label="Which stack? (select up to 2)", kind="multiselect", required=True,
                      options=["Front-end", "Back-end", "Full-stack"], widget="checkboxes")
    q = fqs.create(ids["needs_answers"], Gap(field=stack, reason="x"))
    html = client.get("/").text
    assert 'type="checkbox" name="value" value="Back-end"' in html and "Pick up to 2" in html
    r = client.post(f"/field/{q.id}", data={"value": ["Full-stack", "Front-end", "Back-end"]}, headers=SAME)
    assert "Pick at most 2" in r.text and fqs.get(q.id).status == "open"
    r = client.post(f"/field/{q.id}", data={"value": ["Full-stack", "Front-end"]}, headers=SAME)
    assert "Front-end, Full-stack" in r.text and fqs.get(q.id).answer == "Front-end\nFull-stack"
    r = client.post(f"/field/{q.id}", data={}, headers=SAME)
    assert "Already answered: Front-end, Full-stack" in r.text


def test_empty_answer_keeps_the_question_on_screen(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    city = FormField(key="city", label="Current location", kind="text", required=True)
    q = fqs.create(ids["needs_answers"], Gap(field=city, reason="x"))
    r = client.post(f"/field/{q.id}", data={"value": "  "}, headers=SAME)
    assert "Type an answer first" in r.text and "Current location" in r.text and 'name="value"' in r.text


def test_approval_page_retypes_an_answer(env):
    from optapply.apply.actions import fill_tag
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    jid = ids["awaiting_approval"]
    html = client.get(f"/approve/{jid}").text
    assert 'data-edit="edit-1"' in html and 'name="key" value="q9"' in html and 'value="first_name"' not in html
    tag = fill_tag(jobs.get(jid).fill)
    r = client.post(f"/approve/{jid}/answer", data={"key": "q9", "tag": tag, "value": "Yes", "reuse": "1"}, headers=SAME)
    assert "Saved: Will you require sponsorship? → Yes" in r.text and "edited" in r.text
    assert "before your edits" in r.text and fill_tag(jobs.get(jid).fill) in r.text
    r = client.post(f"/approve/{jid}/answer", data={"key": "q9", "tag": tag, "value": "No"}, headers=SAME)
    assert "Reload to see the newest answers" in r.text


def test_marking_applied_on_dashboard_syncs_in_background(env, monkeypatch):
    from optapply import sheet
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    calls = []
    monkeypatch.setattr(sheet, "sync_in_background", lambda j: calls.append(j))
    client.post(f"/job/{ids['submit_failed']}/status", data={"status": "rejected"}, headers=SAME)
    assert calls == []
    client.post(f"/job/{ids['ready_manual']}/status", data={"status": "applied"}, headers=SAME)
    assert calls == [jobs]


def test_job_previews_show_the_location(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    for page in ("/", "/jobs", "/applied", f"/application/{ids['submitted']}", f"/approve/{ids['awaiting_approval']}"):
        assert "Denver, CO" in client.get(page).text, page


def test_place_counts_the_other_locations():
    from types import SimpleNamespace as NS

    from optapply.web.app import _place
    assert _place(NS(locations=["Denver, CO", "Remote", "NYC"])) == "Denver, CO +2 more"
    assert _place(NS(locations=["Denver, CO"])) == "Denver, CO"
    assert _place(NS(locations=[])) == "location n/a"


def test_resume_links_carry_the_file_path_but_only_the_desktop_app_reveals(env):
    client, jobs, fqs, qs, ids, fq, tech, _ = env
    job = jobs.get(ids["ready_manual"])
    html = client.get(f"/job/{job.id}").text
    assert str(Path(job.out_dir, "Alex_Sample_Resume.pdf").resolve()) in html and "/reveal/" not in html
    assert client.post(f"/reveal/{job.id}/resume.pdf", headers=SAME).status_code == 404


def test_desktop_app_reveals_the_exact_resume(env):
    _, jobs, fqs, qs, ids, *_ = env
    shown = []
    app = create_app(jobs=jobs, fieldqs=fqs, questions=qs, answers_path=paths.ANSWERS,
                     prefs_loader=lambda: Preferences(roles=[], categories=[], exclude_title_words=[],
                                                      preferred_locations=[]),
                     launch_run=lambda: True, launch_apply=lambda: True, dashboard_url=f"https://{HOST}",
                     desktop=True, reveal_path=shown.append)
    client = TestClient(app, base_url=f"https://{HOST}")
    job = jobs.get(ids["ready_manual"])
    assert f"/reveal/{job.id}/resume.pdf" in client.get(f"/job/{job.id}").text
    assert client.post(f"/reveal/{job.id}/resume.pdf", headers=SAME).status_code == 204
    assert shown == [Path(job.out_dir, "Alex_Sample_Resume.pdf").resolve()]
    assert client.post(f"/reveal/{job.id}/filled.png", headers=SAME).status_code == 404
    assert client.post(f"/reveal/999/resume.pdf", headers=SAME).status_code == 404
    assert client.post(f"/reveal/{job.id}/resume.pdf", headers={"Origin": "https://evil.example"}).status_code == 403


def test_expired_claude_sign_in_shows_a_banner_and_renews(env):
    client, *_ = env
    assert "Renew sign-in" not in client.get("/").text
    renewed = []
    app = create_app(jobs=env[1], fieldqs=env[2], questions=env[3], answers_path=paths.ANSWERS,
                     prefs_loader=lambda: Preferences(roles=[], categories=[], exclude_title_words=[],
                                                      preferred_locations=[]),
                     launch_run=lambda: True, launch_apply=lambda: True, dashboard_url=f"https://{HOST}",
                     claude_expired=lambda: True, renew_claude=lambda: renewed.append(1) or True)
    c = TestClient(app, base_url=f"https://{HOST}")
    assert "Renew sign-in" in c.get("/").text
    r = c.post("/claude/renew", headers={"origin": f"https://{HOST}", "hx-request": "true"})
    assert renewed == [1] and "Approve the sign-in" in r.text
