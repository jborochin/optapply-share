import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pypdf import PdfWriter

from optapply.apply.adapters import Action
from optapply.apply.execute import ActionError
from optapply.apply.form import Form, FormField
from optapply.apply.solve import STALE_SOLVING, SolveDeps, can_solve, solve
from optapply.tracker import JobStore, Listing

NOW = datetime(2027, 1, 15, 18, tzinfo=timezone.utc)
FIELDS = [FormField(key="first_name", label="First Name", kind="text", required=True, ref="#f"),
          FormField(key="q9", label="Sponsorship?", kind="select", required=True, options=["Yes", "No"], ref="#q9")]


class Adapter:
    ats = "lever"
    submit_selector = "#submit"

    def form_url(self, job):
        return job.url + "/apply"

    def fetch_api(self, job, client):
        return None

    def read_form(self, html, api):
        return Form(ats="lever", fields=FIELDS)

    def plan(self, form, values):
        return [Action("fill", f.ref, str(values[f.key].value)) for f in form.fields if f.key in values]


class Window:
    def __init__(self, log, owner_submits=True, open_error=None):
        self.log, self.owner_submits, self.open_error = log, owner_submits, open_error

    def open(self, url):
        if self.open_error:
            raise self.open_error
        self.log.append(("open", url))
        return "<form></form>", url

    def run_actions(self, actions):
        if any(a.ref == "#broken" for a in actions):
            raise ActionError("fill #broken: no such widget")
        self.log.append(("actions", actions))

    def screenshot(self, path):
        Path(path).write_bytes(b"png")
        self.log.append(("shot", Path(path).name))

    def hand_over(self, adapter, left=(), note="", check=()):
        self.log.append(("hand_over",))
        self.log.append(("left", list(left), note))
        self.log.append(("check", [c["label"] for c in check]))

    def wait_for_owner(self, adapter, timeout_s):
        self.log.append(("wait", timeout_s))
        return self.owner_submits

    def submit(self, adapter):
        raise AssertionError("the agent never submits in the owner's window")

    def close(self):
        self.log.append(("close",))


def setup(tmp_path, state="solving", **window):
    jobs, log = JobStore(tmp_path / "db"), []
    j = jobs.add(Listing(simplify_id="1", company="Secureframe", title="SWE", locations=["New York, NY"],
                         url="https://jobs.ashbyhq.com/sf/1"), "lever")
    out = tmp_path / "jobs" / "1"
    out.mkdir(parents=True)
    w = PdfWriter()
    w.add_blank_page(612, 792)
    with open(out / "Alex_Sample_Resume.pdf", "wb") as f:
        w.write(f)
    fill = json.dumps({"signature": Form(ats="lever", fields=FIELDS).signature(), "values": {
        "first_name": {"value": "Alex", "source": "standard", "label": "First Name"},
        "q9": {"value": "No", "source": "learned", "label": "Sponsorship?"}}})
    jobs.set_state(j.id, state, "", out_dir=str(out), fill=fill)
    deps = SolveDeps(jobs=jobs, adapters={"lever": Adapter()}, session_factory=lambda: Window(log, **window),
                     http=None, notifier=None, mode="live", now=lambda: NOW, timeout_s=5)
    return jobs, j.id, log, deps


def test_fills_from_the_stored_answers_and_records_the_owners_submission(tmp_path):
    jobs, jid, log, deps = setup(tmp_path)
    assert solve(deps, jid) == "submitted"
    actions = [a for e in log if e[0] == "actions" for a in e[1]]
    assert Action("fill", "#f", "Alex") in actions and Action("fill", "#q9", "No") in actions
    assert ("hand_over",) in log and ("wait", 5) in log and log[-1] == ("close",)
    job = jobs.get(jid)
    assert job.state == "submitted" and jobs.has_application(jid)


def test_closing_the_window_puts_the_job_back(tmp_path):
    jobs, jid, log, deps = setup(tmp_path, owner_submits=False)
    assert solve(deps, jid) == "closed"
    job = jobs.get(jid)
    assert job.state == "apply_yourself" and "press Done" in job.state_reason and not jobs.has_application(jid)


def test_a_window_that_fails_to_open_puts_the_job_back(tmp_path):
    jobs, jid, log, deps = setup(tmp_path, open_error=RuntimeError("no display"))
    assert solve(deps, jid) == "error"
    assert jobs.get(jid).state == "awaiting_captcha" and "no display" in jobs.get(jid).state_reason


def test_only_runs_for_a_job_the_dashboard_moved_to_solving(tmp_path):
    jobs, jid, log, deps = setup(tmp_path, state="awaiting_captcha")
    assert solve(deps, jid) == "not solving" and not log


def test_which_jobs_can_be_solved(tmp_path):
    jobs, jid, _, _ = setup(tmp_path, state="awaiting_captcha")
    job = jobs.get(jid)
    assert can_solve(job)
    assert can_solve(replace(job, state="apply_yourself", state_reason="challenge at submit: captcha"))
    # Handed over for a field it couldn't fill, or waiting for answers: finished on the PC, prefilled
    assert can_solve(replace(job, state="apply_yourself", state_reason="unsupported required field: Location"))
    assert can_solve(replace(job, state="needs_answers", state_reason="2 answers needed"))
    assert not can_solve(replace(job, state="apply_yourself", state_reason="already submitted"))
    assert not can_solve(replace(job, state="ready_auto"))
    assert not can_solve(replace(job, fill=None))
    solving = replace(job, state="solving")
    assert not can_solve(solving, NOW.isoformat(), NOW)
    assert can_solve(solving, (NOW - STALE_SOLVING - timedelta(minutes=1)).isoformat(), NOW)


def test_a_job_waiting_for_answers_opens_filled_with_whats_left_outlined(tmp_path):
    jobs, jid, log, deps = setup(tmp_path, state="needs_answers")
    extra = [FormField(key="loc", label="Location", kind="unsupported", required=True, ref="#loc"),
             FormField(key="why", label="Why us?", kind="text", required=True, ref="#broken"),
             FormField(key="note", label="Anything else?", kind="text", required=False, ref="#note")]
    deps.adapters["lever"].read_form = lambda html, api: Form(ats="lever", fields=FIELDS + extra)
    fill = json.loads(jobs.get(jid).fill)
    fill["values"]["why"] = {"value": "Because", "source": "draft", "label": "Why us?"}
    jobs.set_state(jid, "needs_answers", "2 answers needed", fill=json.dumps(fill))
    jobs.transition(jid, "needs_answers", "solving", "opening the form in a window on your PC")
    deps.session_factory = lambda: Window(log, owner_submits=False)
    assert solve(deps, jid) == "closed"
    # The stored answers are entered; the one whose widget failed is skipped and left for the owner
    filled = [a for e in log if e[0] == "actions" for a in e[1]]
    assert Action("fill", "#f", "Alex") in filled and not any(a.ref == "#broken" for a in filled)
    _, left, note = next(e for e in log if e[0] == "left")
    assert left == ["#loc", "#broken"] and "2 outlined fields" in note and "captcha" not in note
    # The owner had the form: it may have gone through unseen, so no automatic run applies again
    assert jobs.get(jid).state == "apply_yourself" and "press Done" in jobs.get(jid).state_reason


def test_the_window_note_mentions_the_captcha_only_for_a_captcha(tmp_path):
    jobs, jid, log, deps = setup(tmp_path, state="awaiting_captcha")
    jobs.transition(jid, "awaiting_captcha", "solving", "opening the form in a window on your PC")
    solve(deps, jid)
    _, left, note = next(e for e in log if e[0] == "left")
    assert left == [] and "solve the captcha" in note


def test_a_window_that_fails_before_the_hand_over_goes_back_where_it_was_parked(tmp_path):
    jobs, jid, log, deps = setup(tmp_path, state="needs_answers", open_error=RuntimeError("no display"))
    jobs.transition(jid, "needs_answers", "solving", "opening the form in a window on your PC")
    assert solve(deps, jid) == "error" and jobs.get(jid).state == "needs_answers"
