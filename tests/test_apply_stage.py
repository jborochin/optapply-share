import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pypdf import PdfWriter

from optapply import paths
from optapply.apply.adapters import Action
from optapply.apply.answers import Answers, LearnedAnswer, save_answers, wording_key
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.form import Form, FormField
from optapply.apply.review import approval_buttons
from optapply.apply.stage import ApplyDeps, run_apply
from optapply.discovery.prefs import Preferences
from optapply.profile.models import load_master
from optapply.tracker import JobStore, Listing

NOW = datetime(2027, 1, 15, 18, tzinfo=timezone.utc)
FIELDS = [FormField(key="first_name", label="First Name", kind="text", required=True, ref="#f"),
          FormField(key="resume", label="Resume/CV", kind="file", required=True, ref="#r")]
SPONSOR = FormField(key="q9", label="Will you require sponsorship?", kind="select", required=True,
                    options=["Yes", "No"], ref="#q9", widget="combobox")


def pdf_file(path: Path, pages=1) -> Path:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(612, 792)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        w.write(f)
    return path


class FakeAdapter:
    ats = "lever"
    submit_selector = "#submit"

    def __init__(self, fields=None, challenge=None):
        self.fields, self.challenge = list(fields or FIELDS), challenge

    def form_url(self, job):
        return job.url + "/apply"

    def fetch_api(self, job, client):
        return None

    def read_form(self, html, api):
        if html == "boom":
            raise RuntimeError("layout changed")
        return Form(ats="lever", fields=self.fields)

    def plan(self, form, values):
        return [Action("fill", f.ref, str(values[f.key].value)) for f in form.fields if f.key in values]

    def detect_challenge(self, html):
        return self.challenge

    def confirmed(self, url, html):
        return True


class FakeSession:
    def __init__(self, log, html="<form></form>", submit=(True, None), visible=None):
        self.log, self.html, self.submit_result, self.visible = log, html, submit, visible

    def open(self, url):
        self.log.append(("open", url))
        return self.html, url

    def challenge(self):
        return self.visible

    def run_actions(self, actions):
        self.log.append(("actions", actions))

    def screenshot(self, path):
        Path(path).write_bytes(b"png")
        self.log.append(("shot", Path(path).name))

    def submit(self, adapter):
        self.log.append(("submit",))
        if isinstance(self.submit_result, Exception):
            raise self.submit_result
        return self.submit_result

    def close(self):
        self.log.append(("close",))


class FakeN:
    def __init__(self):
        self.texts, self.photos, self.docs, self.fqs = [], [], [], []

    def send_text(self, text, buttons=None):
        self.texts.append((text, buttons))
        return 1

    def send_photo(self, path, caption, buttons=None):
        self.photos.append((Path(path).name, caption, buttons))
        return 2

    def send_document(self, path, caption, buttons=None):
        self.docs.append((Path(path).name, caption))
        return 3

    def send_field_question(self, fq, job):
        self.fqs.append(fq)
        return 100 + fq.id


class NoLLM:
    def parse(self, **kw):
        raise AssertionError("no LLM call expected")


@pytest.fixture
def env(tmp_path):
    jobs = JobStore(tmp_path / "db")
    log, n = [], FakeN()
    state = {"adapter": FakeAdapter(), "session": dict()}

    def add(sid="1", company="Acme", score=80, pages=1, pdfs=1):
        j = jobs.add(Listing(simplify_id=sid, company=company, title="SWE", locations=["Denver, CO"],
                             url=f"https://jobs.lever.co/acme/{sid}"), "lever")
        out = tmp_path / "jobs" / sid
        for i in range(pdfs):
            pdf_file(out / (f"Alex_Sample_Resume{i or ''}.pdf"), pages)
        out.mkdir(parents=True, exist_ok=True)
        jobs.set_state(j.id, "ready_auto", score=score, out_dir=str(out))
        return jobs.get(j.id)

    def deps(mode="dry_run", **prefs):
        p = Preferences(roles=[], categories=[], exclude_title_words=[], preferred_locations=[], apply_mode=mode,
                        **prefs)
        return ApplyDeps(jobs=jobs, fieldqs=FieldQuestionStore(tmp_path / "db"), notifier=n,
                         profile=load_master(paths.MASTER), prefs=p, answers_path=paths.ANSWERS,
                         adapters={"lever": state["adapter"]},
                         session_factory=lambda: FakeSession(log, **state["session"]), http=None,
                         picker=NoLLM(), drafter=NoLLM(), now=NOW, sleep=lambda s: log.append(("sleep", s)))

    return jobs, log, n, state, add, deps


def test_dry_run_fills_screenshots_and_asks_approval(env):
    jobs, log, n, _, add, deps = env
    j = add()
    r = run_apply(deps())
    job = jobs.get(j.id)
    assert job.state == "awaiting_approval" and r.awaiting == 1
    assert json.loads(job.fill)["values"]["first_name"]["value"] == "Alex"
    name, caption, buttons = n.photos[0]
    assert name == "filled.png" and "Acme — SWE" in caption
    assert buttons == approval_buttons(job) and buttons[0][0][1].startswith(f"ap:{j.id}:{j.nonce}:")
    assert ("submit",) not in log and log[-1] == ("close",)


def test_live_submits_and_records(env):
    jobs, log, n, _, add, deps = env
    j = add()
    r = run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == "submitted" and r.submitted == 1 and jobs.has_application(j.id)
    states = [to for _, to, _ in jobs.events(j.id)]
    assert states[-2:] == ["submitting", "submitted"]
    assert n.photos[-1][0] == "submitted.png" and n.photos[-1][1].startswith("Submitted")


def test_approved_job_submits_with_stored_values_in_dry_run(env):
    jobs, log, n, _, add, deps = env
    j = add()
    run_apply(deps())
    stored = json.loads(jobs.get(j.id).fill)
    stored["values"]["first_name"]["value"] = "Approved Name"
    jobs.set_state(j.id, "approved", fill=json.dumps(stored))
    run_apply(deps())
    assert jobs.get(j.id).state == "submitted"
    fills = [a for step in log if step[0] == "actions" for a in step[1]]
    assert Action("fill", "#f", "Approved Name") in fills


def test_changed_form_after_approval_needs_new_approval(env):
    jobs, log, n, state, add, deps = env
    j = add()
    run_apply(deps())
    jobs.set_state(j.id, "approved", fill=jobs.get(j.id).fill)
    state["adapter"].fields = FIELDS + [FormField(key="extra", label="Pronouns", kind="text", required=False)]
    run_apply(deps())
    assert jobs.get(j.id).state == "awaiting_approval" and ("submit",) not in log and len(n.photos) == 2


def test_gaps_become_field_questions(env):
    jobs, log, n, state, add, deps = env
    # Worded around the stored fact ("without"): only the owner confirms it
    state["adapter"].fields = FIELDS + [SPONSOR.model_copy(update={"label": "Can you work in the US without sponsorship?"})]
    j = add()
    d = deps()
    d.picker = type("P", (), {"parse": lambda self, **kw: __import__("optapply.apply.resolve", fromlist=["x"]).OptionPick(option="No")})()
    r = run_apply(d)
    assert jobs.get(j.id).state == "needs_answers" and r.needs_answers == 1
    assert [q.field_key for q in n.fqs] == ["q9"] and n.fqs[0].proposal == "No"
    assert d.fieldqs.open_for_job(j.id)[0].message_id == 100 + n.fqs[0].id
    jobs.set_state(j.id, "ready_auto")
    run_apply(d)
    assert len(n.fqs) == 1  # already asked and sent: not asked again


def test_learned_wording_lets_job_through(env):
    jobs, log, n, state, add, deps = env
    state["adapter"].fields = FIELDS + [SPONSOR]
    save_answers(Answers(learned={wording_key(SPONSOR.label, SPONSOR.options):
                                  LearnedAnswer(label=SPONSOR.label, options=SPONSOR.options, value="No")}),
                 paths.ANSWERS)
    j = add()
    run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == "submitted"


def test_interrupted_submit_is_never_retried(env):
    jobs, log, n, _, add, deps = env
    j = add()
    jobs.set_state(j.id, "submitting")
    run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == "submit_failed" and ("open", f"{j.url}/apply") not in log
    assert "check whether it went through" in n.texts[-1][0]


def test_unconfirmed_submit_is_submit_failed(env):
    jobs, log, n, state, add, deps = env
    state["session"] = {"submit": (False, None)}
    j = add()
    run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == "submit_failed" and not jobs.has_application(j.id)
    assert "check whether it went through" in n.texts[-1][0]


def test_crash_during_submit_is_submit_failed(env):
    jobs, log, n, state, add, deps = env
    state["session"] = {"submit": RuntimeError("browser died")}
    j = add()
    run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == "submit_failed" and log[-1] == ("close",)


def test_captcha_at_submit_parks_the_job_with_its_fill(env):
    jobs, log, n, state, add, deps = env
    state["session"] = {"submit": (False, "captcha")}
    j = add()
    r = run_apply(deps(mode="live"))
    job = jobs.get(j.id)
    assert job.state == "awaiting_captcha" and r.captcha == 1 and "solve captcha 1" in r.summary()
    assert json.loads(job.fill)["values"]["first_name"]["value"] == "Alex"
    assert ("shot", "after_submit.png") in log
    assert n.photos[-1][0] == "after_submit.png" and n.photos[-1][1].startswith("Solve the captcha")


def test_parked_captcha_jobs_are_not_swept_or_retried(env):
    jobs, log, n, state, add, deps = env
    j = add()
    jobs.set_state(j.id, "awaiting_captcha", "a captcha appeared at submit")
    run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == "awaiting_captcha" and ("open", f"{j.url}/apply") not in log


def test_blocked_at_submit_still_goes_to_apply_yourself(env):
    jobs, log, n, state, add, deps = env
    state["session"] = {"submit": (False, "blocked")}
    j = add()
    run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == "apply_yourself"


def test_visible_challenge_before_filling_goes_to_apply_yourself(env):
    jobs, log, n, state, add, deps = env
    state["session"] = {"visible": "captcha"}
    j = add()
    run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == "apply_yourself" and not any(s[0] == "actions" for s in log)


@pytest.mark.parametrize("pages,pdfs", [(2, 1), (1, 2), (1, 0)])
def test_bad_pdf_goes_to_apply_yourself(env, pages, pdfs):
    jobs, log, n, _, add, deps = env
    j = add(pages=pages, pdfs=pdfs)
    run_apply(deps(mode="live"))
    job = jobs.get(j.id)
    assert job.state == "apply_yourself" and "resume PDF" in job.state_reason
    assert not any(s[0] == "open" for s in log) and not n.docs  # nothing opened, no PDF sent


def test_caps_defer_and_count_company(env):
    jobs, log, n, _, add, deps = env
    a, b = add("1", "Further", 90), add("2", "Further", 80)
    run_apply(deps(mode="live", per_company_open_cap=1))
    assert jobs.get(a.id).state == "submitted" and jobs.get(b.id).state == "ready_auto"
    assert "open applications" in jobs.get(b.id).state_reason
    c = add("3", "Other", 70)
    run_apply(deps(mode="live", daily_submit_cap=1))
    assert jobs.get(c.id).state == "ready_auto" and "daily cap" in jobs.get(c.id).state_reason


def test_read_errors_retry_then_apply_yourself(env):
    jobs, log, n, state, add, deps = env
    state["session"] = {"html": "boom"}
    j = add()
    for _ in range(2):
        run_apply(deps())
        assert jobs.get(j.id).state == "ready_auto"
    run_apply(deps())
    job = jobs.get(j.id)
    assert job.state == "apply_yourself" and "couldn't read the form" in job.state_reason


def test_pacing_between_jobs_only(env):
    jobs, log, n, _, add, deps = env
    add("1", "A"), add("2", "B")
    run_apply(deps())
    assert [s for s in log if s[0] == "sleep"] == [("sleep", 20)]


def test_only_job_and_max(env):
    jobs, log, n, _, add, deps = env
    a, b = add("1", "A", 90), add("2", "B", 80)
    run_apply(deps(), only_job=b.id)
    assert jobs.get(a.id).state == "ready_auto" and jobs.get(b.id).state == "awaiting_approval"
    run_apply(deps(), max_jobs=0)
    assert jobs.get(a.id).state == "ready_auto"


# --- final-review fixes ------------------------------------------------------------------------

def test_job_changed_by_owner_mid_run_is_not_submitted(env):
    jobs, log, n, state, add, deps = env
    a, b = add("1", "A", 90), add("2", "B", 80)
    real_sleep = []

    def owner_marks_b_applied(s):
        real_sleep.append(s)
        jobs.set_state(b.id, "applied", "telegram")

    d = deps(mode="live")
    d.sleep = owner_marks_b_applied
    run_apply(d)
    assert jobs.get(a.id).state == "submitted" and jobs.get(b.id).state == "applied"
    assert not jobs.has_application(b.id)


def test_submitting_is_a_compare_and_set(env):
    jobs, log, n, state, add, deps = env
    j = add()
    assert jobs.transition(j.id, "ready_auto", "submitting") and not jobs.transition(j.id, "ready_auto", "submitting")


def test_fill_errors_retry_then_apply_yourself(env):
    from optapply.apply.execute import ActionError

    jobs, log, n, state, add, deps = env
    j = add()

    class Broken(FakeSession):
        def run_actions(self, actions):
            raise ActionError("no option 'No'")

    d = deps(mode="live")
    d.session_factory = lambda: Broken(log)
    for _ in range(2):
        run_apply(d)
        assert jobs.get(j.id).state == "ready_auto" and "couldn't fill" in jobs.get(j.id).state_reason
    run_apply(d)
    job = jobs.get(j.id)
    assert job.state == "apply_yourself" and "couldn't fill the form" in job.state_reason
    assert any("Apply yourself" in t for t, _ in n.texts)


def test_screenshot_failure_after_confirmation_still_records(env):
    jobs, log, n, state, add, deps = env
    j = add()

    class ShotFails(FakeSession):
        def screenshot(self, path):
            if Path(path).name == "submitted.png":
                raise RuntimeError("page gone")
            super().screenshot(path)

    d = deps(mode="live")
    d.session_factory = lambda: ShotFails(log)
    run_apply(d)
    assert jobs.get(j.id).state == "submitted" and jobs.has_application(j.id)
    assert any(t.startswith("Submitted") for t, _ in n.texts)


def test_needs_answers_without_open_questions_is_promoted(env):
    jobs, log, n, state, add, deps = env
    j = add()
    jobs.set_state(j.id, "needs_answers")
    run_apply(deps())
    assert jobs.get(j.id).state == "awaiting_approval"


# --- dashboard: labels and prepared answers ----------------------------------------------------

def test_fill_stores_labels(env):
    jobs, log, n, state, add, deps = env
    j = add()
    run_apply(deps())
    assert json.loads(jobs.get(j.id).fill)["values"]["first_name"]["label"] == "First Name"


def test_apply_yourself_keeps_prepared_answers(env):
    from optapply.apply.stage import fill_answers

    jobs, log, n, state, add, deps = env
    state["adapter"].challenge = "verification code"
    state["adapter"].fields = FIELDS + [FormField(key="city", label="Current location", kind="text", required=False)]
    save_answers(Answers(learned={wording_key("Current location", []):
                                  LearnedAnswer(label="Current location", value="Cedar Falls, IA")}), paths.ANSWERS)
    j = add()
    run_apply(deps(mode="live"))
    job = jobs.get(j.id)
    assert job.state == "apply_yourself" and fill_answers(job.fill) == [("Current location", "Cedar Falls, IA")]


def test_fill_answers_helper():
    from optapply.apply.stage import fill_answers

    old = json.dumps({"signature": "x", "values": {"q9": {"value": "No", "source": "learned"},
                                                   "first_name": {"value": "Alex", "source": "standard"}}})
    assert fill_answers(old) == [("q9", "No")]
    assert fill_answers("") == [] and fill_answers("{not json") == []


def test_unconfirmed_submit_keeps_and_sends_an_after_screenshot(env):
    jobs, log, n, state, add, deps = env
    state["session"] = {"submit": (False, None)}
    j = add()
    run_apply(deps(mode="live"))
    assert ("shot", "after_submit.png") in log
    assert any(name == "after_submit.png" for name, _, _ in n.photos)


def test_jobs_approved_during_a_run_are_submitted_before_it_ends(env):
    jobs, log, n, state, add, deps = env
    a, b = add("1", "A", 90), add("2", "B", 80)
    run_apply(deps())  # dry run: both filled and waiting for approval
    assert jobs.get(a.id).state == jobs.get(b.id).state == "awaiting_approval"
    jobs.set_state(a.id, "approved", fill=jobs.get(a.id).fill)

    class OwnerApprovesBMidRun(FakeSession):
        def open(self, url):
            if url.endswith("/1/apply") and jobs.get(b.id).state == "awaiting_approval":
                jobs.set_state(b.id, "approved", fill=jobs.get(b.id).fill)  # tapped while A is being submitted
            return super().open(url)

    d = deps()
    d.session_factory = lambda: OwnerApprovesBMidRun(log)
    r = run_apply(d)
    assert jobs.get(a.id).state == "submitted" and jobs.get(b.id).state == "submitted" and r.submitted == 2


def test_challenge_at_submit_keeps_an_after_screenshot(env):
    jobs, log, n, state, add, deps = env
    state["session"] = {"submit": (False, "verification code")}
    add()
    run_apply(deps(mode="live"))
    assert ("shot", "after_submit.png") in log


# --- verification codes ------------------------------------------------------------------------

class CodeSession(FakeSession):
    def __init__(self, log, after_code=(True, None)):
        super().__init__(log, submit=(False, "verification code"))
        self.after_code = after_code

    def enter_code(self, code):
        self.log.append(("code", code))
        return self.after_code


def test_verification_code_is_waited_for_and_entered(env):
    jobs, log, n, state, add, deps = env
    j = add()
    urgent, asked = [], []
    d = deps(mode="live")
    d.session_factory = lambda: CodeSession(log)
    d.urgent = type("U", (), {"send_text": lambda self, t, b=None: urgent.append(t) or 1})()

    def code_wait(job_id):
        asked.append(jobs.get(job_id).state)
        return "AB12CD34"

    d.code_wait = code_wait
    r = run_apply(d)
    assert asked == ["awaiting_code"] and ("code", "AB12CD34") in log
    assert jobs.get(j.id).state == "submitted" and r.submitted == 1 and jobs.has_application(j.id)
    assert "code" in urgent[0] and "Acme" in urgent[0]


def test_no_code_in_time_goes_to_apply_yourself(env):
    jobs, log, n, state, add, deps = env
    j = add()
    d = deps(mode="live")
    d.session_factory = lambda: CodeSession(log)
    d.code_wait = lambda job_id: None
    run_apply(d)
    job = jobs.get(j.id)
    assert job.state == "apply_yourself" and "code" in job.state_reason and not any(s[0] == "code" for s in log)


def test_rejected_code_is_submit_failed_with_screenshot(env):
    jobs, log, n, state, add, deps = env
    j = add()
    d = deps(mode="live")
    d.session_factory = lambda: CodeSession(log, after_code=(False, None))
    d.code_wait = lambda job_id: "WRONG123"
    run_apply(d)
    assert jobs.get(j.id).state == "submit_failed" and ("shot", "after_code.png") in log


def test_stale_code_wait_is_released_at_the_next_run(env):
    jobs, log, n, state, add, deps = env
    j = add()
    jobs.set_state(j.id, "awaiting_code", "enter the code the site emailed you")
    run_apply(deps(mode="live"))
    job = jobs.get(j.id)
    assert job.state == "apply_yourself" and "code" in job.state_reason


# --- Live options, hidden fields, forms that grow while filled ---------------------------------

from optapply.apply.stage import _enrich  # noqa: E402

STYLE = FormField(key="style", label="Preferred work style", kind="select", required=True, ref="#style",
                  widget="combobox")  # its choices only appear when opened
OFFICE = FormField(key="office", label="Which office?", kind="text", required=True, ref="#office")


class GrowingAdapter(FakeAdapter):
    """The office question appears once a work style is chosen."""

    def read_form(self, html, api):
        return Form(ats="lever", fields=FIELDS + [STYLE] + ([OFFICE] if html == "styled" else []))


class LiveSession(FakeSession):
    def __init__(self, log, hidden=(), options=None):
        super().__init__(log)
        self.styled, self.hidden, self.options = False, set(hidden), options or {"#style": ["Remote", "Onsite"]}

    def run_actions(self, actions):
        super().run_actions(actions)
        self.styled = self.styled or any(a.ref == "#style" for a in actions)

    def page_html(self):
        return "styled" if self.styled else "<form></form>"

    def field_options(self, ref):
        self.log.append(("options", ref))
        return self.options.get(ref, [])

    def visible_refs(self, refs):
        return {r for r in refs if r not in self.hidden}


def learn(*pairs):
    learned = {wording_key(f.label, opts): LearnedAnswer(label=f.label, options=opts, value=v) for f, opts, v in pairs}
    save_answers(Answers(learned=learned), paths.ANSWERS)


@pytest.fixture
def live_env(env):
    jobs, log, n, state, add, deps = env
    state["adapter"] = GrowingAdapter()

    def make(mode="live", **session):
        d = deps(mode=mode)
        d.adapters = {"lever": state["adapter"]}
        d.session_factory = lambda: LiveSession(log, **session)
        return d

    return jobs, log, n, add, make


def filled_refs(log):
    return [a.ref for step in log if step[0] == "actions" for a in step[1]]


def test_a_field_that_appears_after_filling_is_filled_too(live_env):
    jobs, log, n, add, make = live_env
    learn((STYLE, ["Remote", "Onsite"], "Onsite"), (OFFICE, [], "Denver"))
    j = add()
    r = run_apply(make())
    assert jobs.get(j.id).state == "submitted" and r.submitted == 1
    assert ("options", "#style") in log
    refs = filled_refs(log)
    assert refs.count("#style") == 1 and refs.count("#f") == 1 and "#office" in refs  # nothing filled twice
    assert json.loads(jobs.get(j.id).fill)["values"]["office"]["value"] == "Denver"


def test_a_new_field_without_an_answer_becomes_a_question(live_env):
    jobs, log, n, add, make = live_env
    learn((STYLE, ["Remote", "Onsite"], "Onsite"))
    j = add()
    r = run_apply(make())
    assert jobs.get(j.id).state == "needs_answers" and r.needs_answers == 1
    assert [q.field_key for q in n.fqs] == ["office"] and ("submit",) not in log


def test_approval_survives_a_form_that_grows_while_filled(live_env):
    jobs, log, n, add, make = live_env
    learn((STYLE, ["Remote", "Onsite"], "Onsite"), (OFFICE, [], "Denver"))
    j = add()
    run_apply(make(mode="dry_run"))
    assert jobs.get(j.id).state == "awaiting_approval"
    jobs.set_state(j.id, "approved", fill=jobs.get(j.id).fill)
    run_apply(make(mode="dry_run"))
    assert jobs.get(j.id).state == "submitted"


def test_enrich_reads_choices_turns_long_lists_into_search_and_drops_hidden_fields(log=None):
    log = []
    school = FormField(key="school", label="School", kind="select", required=True, ref="#school", widget="combobox")
    sig = FormField(key="sig", label="Name", kind="text", required=False, ref="#sig")
    radio = FormField(key="race", label="Race", kind="select", required=False, ref="#race", widget="radio",
                      options=["A", "B"])
    resume = FormField(key="resume", label="Resume", kind="file", required=True, ref="#r")
    session = LiveSession(log, hidden={"#sig", "#race", "#r"},
                          options={"#style": ["Remote", "Onsite"], "#school": [f"S{i}" for i in range(100)]})
    out = {f.key: f for f in _enrich(session, [STYLE, school, sig, radio, resume])}
    assert out["style"].options == ["Remote", "Onsite"]
    assert out["school"].kind == "text" and out["school"].widget == "search" and out["school"].options == []
    assert "sig" not in out and "race" in out and "resume" in out  # radios and files are often hidden on purpose


def test_enrich_without_live_helpers_changes_nothing():
    assert _enrich(FakeSession([]), [STYLE]) == [STYLE]


def test_code_alert_says_the_inbox_is_being_checked(env):
    jobs, log, n, state, add, deps = env
    add()
    urgent = []
    d = deps(mode="live")
    d.session_factory = lambda: CodeSession(log)
    d.urgent = type("U", (), {"send_text": lambda self, t, b=None: urgent.append(t) or 1})()
    d.code_wait = lambda job_id: "AB12CD34"
    d.inbox_watch = True
    run_apply(d)
    assert "inbox" in urgent[0] and "Acme" in urgent[0]


def test_uploaded_files_show_by_name_and_cannot_be_retyped():
    import json
    from optapply.apply.stage import fill_answers, fill_rows
    fill = json.dumps({"values": {
        "t": {"value": r"C:\Users\me\OneDrive\optapply\profile\transcript.pdf", "source": "standard", "label": "Resume"},
        "q": {"value": r"C:\Users\me\OneDrive\optapply\profile\transcript.pdf", "source": "job", "label": "Transcript"},
        "c": {"value": "Cedar Falls, IA", "source": "sensitive", "label": "City"}}})
    assert fill_answers(fill) == [("Transcript", "transcript.pdf"), ("City", "Cedar Falls, IA")]
    rows = {r["key"]: r for r in fill_rows(fill)}
    assert rows["q"]["kind"] == "file" and rows["q"]["value"] == "transcript.pdf" and rows["c"]["kind"] == "text"


def test_a_field_it_cant_fill_still_gets_the_rest_filled_for_the_owner(env):
    jobs, log, n, state, add, deps = env
    state["adapter"].fields = FIELDS + [FormField(key="loc", label="Where to?", kind="unsupported", required=True, ref="#loc")]
    j = add()
    run_apply(deps())
    job = jobs.get(j.id)
    assert job.state == "apply_yourself" and "unsupported required field" in job.state_reason
    assert any(e[0] == "actions" and e[1] for e in log)  # everything else was typed in
    fill = json.loads(job.fill)
    assert fill["missing"] == [{"key": "loc", "label": "Where to?"}] and fill["values"]


def test_questions_a_new_reading_answers_stop_holding_the_job(env):
    jobs, log, n, state, add, deps = env
    inverted = SPONSOR.model_copy(update={"label": "Can you work in the US without sponsorship?"})
    state["adapter"].fields = FIELDS + [inverted]
    j = add()
    d = deps()
    d.picker = type("P", (), {"parse": lambda self, **kw: __import__("optapply.apply.resolve", fromlist=["x"]).OptionPick(option="No")})()
    run_apply(d)
    assert jobs.get(j.id).state == "needs_answers" and json.loads(jobs.get(j.id).fill)["missing"]
    from optapply.apply.resolve import Gap
    d.fieldqs.create(j.id, Gap(field=FormField(key="old", label="Attach", kind="file", required=True), reason="no answer"))
    jobs.set_state(j.id, "ready_auto")
    run_apply(d)  # the form no longer has "old": its question is dropped, the real gap stays
    assert [q.field_key for q in d.fieldqs.open_for_job(j.id)] == ["q9"]


@pytest.mark.parametrize("state", ["ready_auto", "approved", "needs_answers"])
def test_live_run_never_opens_a_hand_added_job(env, state):
    jobs, log, n, _, add, deps = env
    j = add()
    jobs.set_state(j.id, state, manual=1)
    run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == state and not any(e[0] in ("open", "submit") for e in log)


def test_live_run_never_opens_a_copy_of_a_hand_added_job(env):
    jobs, log, n, _, add, deps = env
    jobs.add_manual(company="Acme", title="SWE", url="", ats="other", description="d")
    j = add()  # filtered as a duplicate, then forced back into the queue
    jobs.set_state(j.id, "ready_auto")
    run_apply(deps(mode="live"))
    assert jobs.get(j.id).state == "ready_auto" and not any(e[0] in ("open", "submit") for e in log)


def test_hand_added_jobs_do_not_use_up_the_run_limit(env):
    jobs, log, n, _, add, deps = env
    mine, other = add("1", score=99), add("2", company="Beta")
    jobs.set_state(mine.id, "ready_auto", manual=1)
    run_apply(deps(mode="live"), max_jobs=1)
    assert jobs.get(other.id).state == "submitted"


def _add_mid_fill(monkeypatch, jobs):
    """The owner adds the same role by hand while the run is filling its own copy. Nothing parks the copy."""
    original = FakeSession.run_actions

    def run_actions(self, actions):
        original(self, actions)
        if not any(j.manual for j in jobs.all_jobs()):
            jobs.add_manual(company="Acme", title="SWE", url="", ats="other", description="d")

    monkeypatch.setattr(FakeSession, "run_actions", run_actions)


@pytest.mark.parametrize("mode", ["live", "dry_run"])
def test_job_added_while_its_copy_is_being_filled_is_not_sent(env, monkeypatch, mode):
    jobs, log, n, _, add, deps = env
    j = add()
    _add_mid_fill(monkeypatch, jobs)
    run_apply(deps(mode=mode))
    assert ("submit",) not in log and jobs.get(j.id).state == "ready_auto" and n.photos == []


def test_job_added_during_the_code_wait_is_not_finished(env):
    jobs, log, n, _, add, deps = env
    j = add()
    d = deps(mode="live")
    d.session_factory = lambda: CodeSession(log)

    def code_wait(job_id):
        jobs.add_manual(company="Acme", title="SWE", url="", ats="other", description="d")
        return "AB12CD34"

    d.code_wait = code_wait
    run_apply(d)
    job = jobs.get(j.id)
    assert not any(e[0] == "code" for e in log) and not jobs.has_application(j.id)
    assert job.state == "apply_yourself" and "added this job" in job.state_reason
