from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from optapply import manual, paths
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.form import FormField
from optapply.apply.resolve import Gap
from optapply.apply.stage import the_pdf
from optapply.discovery.describe import MAX_CHARS, Fetcher
from optapply.discovery.prefs import Preferences
from optapply.discovery.score import JobScore
from optapply.llm import LLMLimitReached
from optapply.manual import AddError, ManualDeps, PostingFacts, add, can_start, job_lock, process, start
from optapply.profile.models import load_master
from optapply.questions import QuestionStore
from optapply.resume.compile import resume_jobname
from optapply.resume.fit import FitResult
from optapply.resume.plan import baseline_plan
from optapply.tailor.tailor import TailorError
from optapply.tracker import JobStore, Listing
from tests.test_apply_stage import pdf_file

NOW = datetime(2027, 1, 15, tzinfo=timezone.utc)
P = load_master()
PREFS = Preferences(roles=["backend"], categories=["Software"], exclude_title_words=[], preferred_locations=[],
                    score_threshold=45)
LEVER = "https://jobs.lever.co/acme/1"
TEXT = "Backend engineer at Initech in Austin. Java."
FREE = dict(run_busy=lambda: False)


class Scorer:
    def __init__(self):
        self.fail = None
        self.facts = PostingFacts(company="Initech", title="Backend Engineer", location="Austin, TX; Remote")

    def parse(self, *, system, user, schema):
        if schema is PostingFacts:
            return self.facts
        if self.fail:
            raise self.fail
        return JobScore(score=30, reason="meh", dealbreakers=["requires 3 years"])


class Tailor:
    def __init__(self):
        self.fail, self.calls = None, 0

    def parse(self, **kw):
        self.calls += 1
        if self.fail:
            raise self.fail
        return baseline_plan(P)


def fake_fit(p, plan, out_dir):
    return FitResult(plan=plan, pdf=pdf_file(Path(out_dir) / f"{resume_jobname(p)}.pdf"), dropped=[])


class NoFetch:
    def get(self, url):
        raise AssertionError(f"must not fetch {url}")


@pytest.fixture
def env(tmp_path):
    jobs = JobStore(tmp_path / "db")
    prefilled, pages = [], {}

    def handler(req):
        return pages.get(req.url.host, httpx.Response(500))

    def prefill(job_id):
        prefilled.append(job_id)
        jobs.transition(job_id, "tailoring", "apply_yourself", "added by you: filled", fill="{}")
        return "filled"

    d = ManualDeps(jobs=jobs, questions=QuestionStore(tmp_path / "db"),
                   fetcher=Fetcher(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None),
                   scorer=Scorer(), tailor_llm=Tailor(), notifier=None, profile=P, prefs=PREFS, now=NOW,
                   data_dir=tmp_path, prefill=prefill, adapters={"lever": object()}, fit_fn=fake_fit)
    return d, jobs, prefilled, pages


def listing(jobs, sid="1", url=LEVER, company="Initech", title="Backend Engineer", state="ready_auto", **fields):
    j = jobs.add(Listing(simplify_id=sid, company=company, title=title, locations=[f"City {sid}"], url=url), "lever")
    jobs.set_state(j.id, state, **fields)
    return jobs.get(j.id)


def test_description_only_ends_ready_manual_with_resume(env):
    d, jobs, prefilled, _ = env
    job, go = add(jobs, description=TEXT, **FREE)
    assert go and job.state == "tailoring"
    assert process(d, job.id) == "ready_manual"
    after = jobs.get(job.id)
    assert (after.company, after.title, after.locations) == ("Initech", "Backend Engineer", ["Austin, TX", "Remote"])
    assert after.score == 30 and "requires 3 years" in after.score_reason and after.state_reason == "added by you"
    assert the_pdf(after) is not None and (Path(after.out_dir) / "plan.json").exists() and prefilled == []


def test_supported_link_goes_to_prefill(env):
    d, jobs, prefilled, _ = env
    job, _ = add(jobs, link=LEVER, description=TEXT, **FREE)
    assert job.ats == "lever" and process(d, job.id) == "apply_yourself" and prefilled == [job.id]


def test_typed_company_and_title_win_over_extracted(env):
    d, jobs, _, _ = env
    job, _ = add(jobs, description=TEXT, company="  My Co ", title="My Title", **FREE)
    process(d, job.id)
    assert (jobs.get(job.id).company, jobs.get(job.id).title) == ("My Co", "My Title")


def test_unknown_facts_stay_blank(env):
    d, jobs, _, _ = env
    d.scorer.facts = PostingFacts(company="", title="", location="")
    job, _ = add(jobs, description=TEXT, **FREE)
    assert process(d, job.id) == "ready_manual"
    assert (jobs.get(job.id).company, jobs.get(job.id).title, jobs.get(job.id).locations) == ("", "", [])


@pytest.mark.parametrize("link,message", [
    ("linkedin.com/jobs/view/5", "Paste the description too: optapply never opens LinkedIn"),
    ("https://acme.wd5.myworkdayjobs.com/job/5", "Paste the description too: Workday pages can't be read"),
])
def test_unreadable_site_without_description_is_refused(env, link, message):
    _, jobs, _, _ = env
    with pytest.raises(AddError) as e:
        add(jobs, link=link, **FREE)
    assert str(e.value) == message and jobs.all_jobs() == []


def test_linkedin_with_description_never_fetches(env):
    d, jobs, prefilled, _ = env
    d.fetcher = NoFetch()
    job, _ = add(jobs, link="linkedin.com/jobs/view/5?trk=x", description=TEXT, **FREE)
    assert job.url == "https://www.linkedin.com/jobs/view/5"
    assert process(d, job.id) == "ready_manual" and prefilled == []


def test_blank_inputs_refused_and_long_description_truncated(env):
    _, jobs, _, _ = env
    for kwargs, message in [({"link": "  ", "description": " \n "}, "Paste a link or a job description"),
                            ({"link": "not a link", "description": TEXT}, "That doesn't look like a web link")]:
        with pytest.raises(AddError) as e:
            add(jobs, **kwargs, **FREE)
        assert str(e.value) == message
    job, _ = add(jobs, description="x" * (MAX_CHARS + 5), **FREE)
    assert len(job.description) == MAX_CHARS


def test_submitting_twice_makes_one_job(env):
    _, jobs, _, _ = env
    a, _ = add(jobs, link=LEVER, **FREE)
    b, go = add(jobs, link=LEVER + "?utm_source=x", **FREE)
    assert a.id == b.id and not go
    c, _ = add(jobs, description=TEXT, **FREE)
    e, go = add(jobs, description=f"  {TEXT}\n", **FREE)
    assert c.id == e.id and not go and len(jobs.all_jobs()) == 2


def test_tracked_job_gains_a_pasted_description(env):
    _, jobs, _, _ = env
    old = listing(jobs, state="no_description")
    job, go = add(jobs, link=LEVER, description=TEXT, **FREE)
    assert (job.id, job.state, go, job.description) == (old.id, "no_description", False, TEXT)


@pytest.mark.parametrize("state", ["ready_auto", "approved", "awaiting_approval", "needs_answers"])
def test_queued_auto_job_is_taken_over(env, state):
    d, jobs, _, _ = env
    old = listing(jobs, state=state, description=TEXT, out_dir=str(d.data_dir / "old"))
    pdf_file(d.data_dir / "old" / "r.pdf")
    job, go = add(jobs, link=LEVER, **FREE)
    assert (job.id, job.state, job.manual, job.announced, go) == (old.id, "tailoring", 1, 1, True)
    process(d, job.id)
    assert d.tailor_llm.calls == 0  # the resume it already had


def test_applied_job_is_left_alone(env):
    _, jobs, _, _ = env
    old = listing(jobs, state="applied")
    job, go = add(jobs, link=LEVER, description=TEXT, **FREE)
    assert (job.id, job.state, job.manual, go) == (old.id, "applied", 0, False)
    assert not start(jobs, old.id, TEXT, **FREE)


def test_copies_are_parked_but_submitted_ones_are_not(env):
    d, jobs, _, _ = env
    queued = listing(jobs, "a", url="https://x/a")
    done = listing(jobs, "b", url="https://x/b", state="submitted")
    asked = listing(jobs, "c", url="https://x/c", state="needs_answers")
    fieldqs = FieldQuestionStore(jobs.db_path)
    fieldqs.create(asked.id, Gap(field=FormField(key="k", label="City", kind="text", required=True), reason="x"))
    job, _ = add(jobs, link="linkedin.com/jobs/view/9", description=TEXT, **FREE)
    process(d, job.id)
    for copy in (queued, asked):
        assert (jobs.get(copy.id).state, jobs.get(copy.id).state_reason) == ("filtered_out", f"duplicate of {job.id}")
    assert jobs.get(done.id).state == "submitted" and fieldqs.open_for_job(asked.id) == []


def test_takeover_is_refused_while_a_run_is_working(env):
    _, jobs, _, _ = env
    old = listing(jobs)
    with pytest.raises(AddError) as e:
        add(jobs, link=LEVER, run_busy=lambda: True)
    assert str(e.value) == "A run is working through jobs right now. Try again when it finishes"
    assert (jobs.get(old.id).state, jobs.get(old.id).manual) == ("ready_manual", 1)  # claimed all the same
    fresh, go = add(jobs, description=TEXT, run_busy=lambda: True)  # a new job is no risk
    assert go


def test_takeover_closes_open_form_questions(env):
    _, jobs, _, _ = env
    old = listing(jobs, state="needs_answers", description=TEXT)
    fieldqs = FieldQuestionStore(jobs.db_path)
    fieldqs.create(old.id, Gap(field=FormField(key="k", label="City", kind="text", required=True), reason="x"))
    assert start(jobs, old.id, fieldqs=fieldqs, **FREE) and fieldqs.open_for_job(old.id) == []


def test_failed_retailor_leaves_no_old_resume(env):
    d, jobs, _, _ = env
    job, _ = add(jobs, description=TEXT, **FREE)
    process(d, job.id)
    old_pdf = the_pdf(jobs.get(job.id))
    d.tailor_llm.fail = TailorError("no")
    assert start(jobs, job.id, "A different description", **FREE)
    assert process(d, job.id) == "tailor_failed"
    assert the_pdf(jobs.get(job.id)) is None and not old_pdf.exists()


def test_try_filling_again_keeps_the_resume(env):
    d, jobs, prefilled, _ = env
    job, _ = add(jobs, link=LEVER, description=TEXT, **FREE)
    d.prefill = lambda i: jobs.transition(i, "tailoring", "ready_manual", "added by you: couldn't fill") and "failed"
    process(d, job.id)
    assert start(jobs, job.id, **FREE) and process(d, job.id) == "ready_manual" and d.tailor_llm.calls == 1


def test_scoring_failure_never_blocks(env):
    d, jobs, _, _ = env
    d.scorer.fail = RuntimeError("refused")
    job, _ = add(jobs, description=TEXT, **FREE)
    assert process(d, job.id) == "ready_manual" and jobs.get(job.id).score is None


@pytest.mark.parametrize("error", [TailorError("x"), LLMLimitReached("limit"), RuntimeError("boom")])
def test_tailor_errors_end_tailor_failed(env, error):
    d, jobs, _, _ = env
    d.tailor_llm.fail = error
    job, _ = add(jobs, description=TEXT, **FREE)
    assert process(d, job.id) == "tailor_failed"
    assert jobs.get(job.id).state_reason == f"{type(error).__name__}: {error}"


def test_unreadable_link_ends_tailor_failed_then_retry_with_text_works(env):
    d, jobs, _, _ = env
    job, _ = add(jobs, link="https://careers.example.com/1", **FREE)
    assert process(d, job.id) == "tailor_failed"
    assert jobs.get(job.id).state_reason == "couldn't read the description from the link. Paste it below"
    assert start(jobs, job.id, TEXT, **FREE) and process(d, job.id) == "ready_manual"


def test_readable_link_supplies_the_description(env):
    d, jobs, _, pages = env
    pages["careers.example.com"] = httpx.Response(200, text='<script type="application/ld+json">'
                                                  '{"@type":"JobPosting","description":"Write Java"}</script>')
    job, _ = add(jobs, link="https://careers.example.com/1", **FREE)
    assert process(d, job.id) == "ready_manual" and jobs.get(job.id).description == "Write Java"


def test_skip_during_tailoring_wins(env):
    d, jobs, prefilled, _ = env
    job, _ = add(jobs, link=LEVER, description=TEXT, **FREE)

    def slow(p, plan, out_dir):
        jobs.set_state(job.id, "skipped", "skipped by owner")
        return fake_fit(p, plan, out_dir)

    d.fit_fn = slow
    assert process(d, job.id) == "skipped" and prefilled == []


@pytest.mark.parametrize("pdf", [False, True])
def test_unexpected_error_never_leaves_a_job_tailoring(env, pdf):
    d, jobs, _, _ = env
    job, _ = add(jobs, link=LEVER, description=TEXT, **FREE)

    def broken(job_id):
        raise OSError("disk")

    if pdf:
        d.prefill = broken
    else:
        d.data_dir = None  # nowhere to put the resume
        d.jobs.same_role = lambda *a, **k: broken(0)
    assert process(d, job.id) == ("ready_manual" if pdf else "tailor_failed")


def test_stale_tailoring_can_restart_but_a_locked_one_cannot(env):
    _, jobs, _, _ = env
    job, _ = add(jobs, description=TEXT, **FREE)
    last = jobs.last_event_at(job.id)
    later = datetime.now(timezone.utc) + timedelta(seconds=90)
    assert not can_start(job, datetime.now(timezone.utc), last) and can_start(job, later, last)
    assert not start(jobs, job.id, **FREE)
    lock = job_lock(job.id)
    assert lock.path == paths.DATA / "locks" / f"add-{job.id}.lock" and lock.acquire()
    try:
        assert not can_start(job, later, last)
    finally:
        lock.release()


def _asked(jobs, job_id):
    fieldqs = FieldQuestionStore(jobs.db_path)
    fieldqs.create(job_id, Gap(field=FormField(key="k", label="City", kind="text", required=True), reason="x"))
    return fieldqs


def test_copies_are_parked_as_soon_as_a_named_job_is_added(env):
    _, jobs, _, _ = env
    queued = listing(jobs, "a", url="https://x/a")
    asked = listing(jobs, "c", url="https://x/c", state="needs_answers")
    fieldqs = _asked(jobs, asked.id)
    job, _ = add(jobs, link="linkedin.com/jobs/view/9", description=TEXT, company="Initech", title="Backend Engineer",
                 fieldqs=fieldqs, run_busy=lambda: True)
    for copy in (queued, asked):  # before the add-job process has even started
        assert (jobs.get(copy.id).state, jobs.get(copy.id).state_reason) == ("filtered_out", f"duplicate of {job.id}")
    assert fieldqs.open_for_job(asked.id) == []


def test_copies_are_parked_as_soon_as_a_tracked_job_is_taken_over(env):
    _, jobs, _, _ = env
    mine = listing(jobs, "a", description=TEXT)
    other = listing(jobs, "b", url="https://x/b")
    assert start(jobs, mine.id, **FREE)
    assert jobs.get(other.id).state == "filtered_out"


@pytest.mark.parametrize("state", ["discovered", "described", "scored", "apply_yourself", "ready_manual"])
def test_pasting_a_tracked_unsent_job_makes_it_the_owners(env, state):
    _, jobs, _, _ = env
    old = listing(jobs, state=state)
    other = listing(jobs, "b", url="https://x/b")
    job, go = add(jobs, link=LEVER, description=TEXT, run_busy=lambda: True)
    assert (job.id, job.state, job.manual, job.announced, go) == (old.id, state, 1, 1, False)
    assert jobs.hand_held(job) and jobs.get(other.id).state == "filtered_out"


def test_queued_job_pasted_during_a_run_cannot_be_sent_by_it(env):
    _, jobs, _, _ = env
    old = listing(jobs, state="needs_answers", description=TEXT)
    fieldqs = _asked(jobs, old.id)
    with pytest.raises(AddError):
        add(jobs, link=LEVER, fieldqs=fieldqs, run_busy=lambda: True)
    job = jobs.get(old.id)
    assert (job.state, job.manual) == ("ready_manual", 1) and fieldqs.open_for_job(old.id) == []


def test_claim_survives_a_run_moving_the_job_meanwhile(env, monkeypatch):
    _, jobs, _, _ = env
    old = listing(jobs, state="scored")
    real, moved = jobs.transition, []

    def transition(job_id, *args, **fields):
        if not moved:
            moved.append(jobs.set_state(job_id, "ready_auto"))
        return real(job_id, *args, **fields)

    monkeypatch.setattr(jobs, "transition", transition)
    job, _ = add(jobs, link=LEVER, **FREE)
    assert job.manual == 1 and job.state != "ready_auto"


@pytest.mark.parametrize("state", ["discovered", "described", "scored"])
def test_claimed_job_a_run_may_be_working_on_waits_for_it(env, state):
    _, jobs, _, _ = env
    old = listing(jobs, state=state, description=TEXT, manual=1)
    with pytest.raises(AddError) as e:
        start(jobs, old.id, run_busy=lambda: True)
    assert str(e.value) == manual.RUN_BUSY and jobs.get(old.id).state == state
