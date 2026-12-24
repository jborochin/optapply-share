import pytest

from optapply import paths
from optapply.apply.execute import ActionError
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.prefill import PrefillDeps, prefill
from optapply.apply.solve import can_solve, parked
from optapply.apply.stage import fill_missing, the_pdf
from optapply.discovery.prefs import Preferences
from optapply.profile.models import load_master
from optapply.tracker import JobStore
from tests.test_apply_stage import FIELDS, NOW, SPONSOR, FakeAdapter, FakeSession, NoLLM, pdf_file


@pytest.fixture
def env(tmp_path):
    jobs, log = JobStore(tmp_path / "db"), []
    state = {"adapter": FakeAdapter(), "session": dict(), "cls": FakeSession}
    out = tmp_path / "jobs" / "1"
    pdf_file(out / "Resume.pdf")
    j = jobs.add_manual(company="Acme", title="SWE", url="https://jobs.lever.co/acme/1", ats="lever",
                        description="Build things.")
    jobs.set_state(j.id, "tailoring", out_dir=str(out))

    def deps(mode="dry_run"):
        prefs = Preferences(roles=[], categories=[], exclude_title_words=[], preferred_locations=[], apply_mode=mode)
        return PrefillDeps(jobs=jobs, adapters={"lever": state["adapter"]},
                           session_factory=lambda: state["cls"](log, **state["session"]), http=None,
                           profile=load_master(paths.MASTER), prefs=prefs, answers_path=paths.ANSWERS,
                           picker=NoLLM(), drafter=NoLLM())

    return jobs, log, state, jobs.get(j.id), deps


@pytest.mark.parametrize("mode", ["dry_run", "live"])
def test_prefill_fills_and_never_submits(env, mode):
    jobs, log, _, job, deps = env
    assert prefill(deps(mode), job.id) == "filled"
    after = jobs.get(job.id)
    assert after.state == "apply_yourself" and can_solve(after)
    assert after.state_reason == "added by you: press Finish on PC to complete and submit"
    assert ("submit",) not in log and ("shot", "filled.png") in log and log[-1] == ("close",)
    assert any(e[0] == "actions" for e in log) and not jobs.has_application(job.id)


def test_unanswerable_question_is_left_blank_not_asked(env):
    jobs, log, state, job, deps = env
    d = deps()
    state["adapter"].fields = FIELDS + [SPONSOR.model_copy(update={"label": "Pick a team", "options": ["A", "B"]})]
    d.picker = type("P", (), {"parse": lambda self, **kw: kw["schema"](option=None)})()
    assert prefill(d, job.id) == "filled"
    assert fill_missing(jobs.get(job.id).fill) == ["Pick a team"]
    assert FieldQuestionStore(jobs.db_path).open_for_job(job.id) == []


def test_captcha_types_nothing_but_keeps_answers(env):
    jobs, log, state, job, deps = env
    state["adapter"].challenge = "captcha"
    assert prefill(deps(), job.id) == "filled"
    after = jobs.get(job.id)
    assert not any(e[0] in ("actions", "shot", "submit") for e in log) and log[-1] == ("close",)
    assert "captcha" in after.state_reason and can_solve(after) and '"Alex"' in after.fill


def test_unreadable_form_keeps_the_resume(env):
    jobs, log, state, job, deps = env
    state["session"] = {"html": "boom"}
    assert prefill(deps(), job.id) == "failed"
    after = jobs.get(job.id)
    assert after.state == "ready_manual" and the_pdf(after) is not None and log[-1] == ("close",)
    assert after.state_reason == "added by you: couldn't fill the form: RuntimeError: layout changed"


def test_form_without_fields_fails(env):
    jobs, _, state, job, deps = env
    state["adapter"].fields = []
    assert prefill(deps(), job.id) == "failed" and "no form fields" in jobs.get(job.id).state_reason


def test_browser_that_will_not_start_fails(env):
    jobs, _, state, job, deps = env
    d = deps()
    d.session_factory = lambda: (_ for _ in ()).throw(RuntimeError("no chromium"))
    assert prefill(d, job.id) == "failed" and jobs.get(job.id).state == "ready_manual"


def test_failed_field_does_not_abort(env):
    jobs, log, state, job, deps = env

    class Fussy(FakeSession):
        def run_actions(self, actions):
            if any(a.ref == "#f" for a in actions):
                raise ActionError("widget")
            super().run_actions(actions)

    state["cls"] = Fussy
    assert prefill(deps(), job.id) == "filled" and jobs.get(job.id).state == "apply_yourself"


def test_job_that_left_tailoring_is_not_touched(env):
    jobs, log, _, job, deps = env
    jobs.set_state(job.id, "skipped", "skipped by owner")
    assert prefill(deps(), job.id) == "gone" and log == [] and jobs.get(job.id).state == "skipped"


def test_skip_during_prefill_wins(env):
    jobs, _, state, job, deps = env

    class Slow(FakeSession):
        def open(self, url):
            jobs.set_state(job.id, "skipped", "skipped by owner")
            return super().open(url)

    state["cls"] = Slow
    assert prefill(deps(), job.id) == "gone" and jobs.get(job.id).state == "skipped"


def test_prefilled_job_can_be_opened_by_finish_on_pc(env):
    jobs, log, state, job, deps = env
    state["adapter"].challenge = "captcha"
    prefill(deps(), job.id)
    jobs.set_state(job.id, "solving", "opening")
    assert "captcha" in parked(jobs, job.id)[1]
