from datetime import datetime, timezone
from pathlib import Path

import httpx

from optapply.discovery.describe import Fetcher
from optapply.discovery.prefs import Preferences
from optapply.apply.answers import Answers
from optapply.discovery.score import JobScore, work_authorization
from optapply.llm import LLMError
from optapply.pipeline import Deps, run_pipeline
from optapply.profile.models import load_master
from optapply.questions import QuestionStore
from optapply.resume.fit import FitResult
from optapply.resume.plan import baseline_plan
from optapply.tracker import JobStore

NOW = datetime(2027, 1, 15, tzinfo=timezone.utc)
P = load_master()
PREFS = Preferences(roles=["backend"], categories=["Software"], exclude_title_words=["senior", "intern"],
                    preferred_locations=["Denver"], score_threshold=45, max_tailor_per_run=40, lookback_days=14)


def row(i, title="Software Engineer", locs=("Denver, CO",), url=None):
    return dict(id=str(i), company_name=f"Co{i}", title=title, locations=list(locs), category="Software",
                url=url or f"https://job-boards.greenhouse.io/co{i}/jobs/{i}", date_posted=NOW.timestamp() - 3600,
                active=True, is_visible=True)


def handler(req):
    if req.url.host == "boards-api.greenhouse.io":
        jid = req.url.path.rsplit("/", 1)[-1]
        return httpx.Response(500) if jid == "7" else httpx.Response(200, json={"content": f"Job {jid} Java backend"})
    return httpx.Response(200, text="<html>no jsonld</html>")


class Scorer:
    def __init__(self, scores):
        self.scores = scores

    def parse(self, *, system, user, schema):
        s = self.scores.get(user.split("Company: ")[1].split("\n")[0], 70)
        if s == "boom":
            raise LLMError("refused")
        return JobScore(score=s, reason="r", dealbreakers=["requires 3 years"] if s == 99 else [])


class Tailor:
    def parse(self, **kw):
        return baseline_plan(P)


def deps(tmp_path, scorer):
    fetch = Fetcher(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    return Deps(jobs=JobStore(tmp_path / "db"), questions=QuestionStore(tmp_path / "db"), fetcher=fetch, scorer=scorer,
                tailor_llm=Tailor(), notifier=None, profile=P, prefs=PREFS, now=NOW, data_dir=tmp_path)


def fake_fit(p, plan, out_dir):
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    return FitResult(plan=plan, pdf=Path(out_dir) / "r.pdf", dropped=[])


def test_full_run_states(tmp_path):
    rows = [row(1), row(2, title="Senior Software Engineer"), row(3, locs=("London, UK",)), row(4),
            row(5, url="https://acme.wd5.myworkdayjobs.com/job/5"), row(6), row(7), row(8)]
    d = deps(tmp_path, Scorer({"Co4": 30, "Co6": 99, "Co8": "boom"}))
    r = run_pipeline(d, rows, fit_fn=fake_fit)
    state = {j.company: j.state for j in d.jobs.all_jobs()}
    assert state == {"Co1": "ready_auto", "Co2": "filtered_out", "Co3": "filtered_out", "Co4": "below_threshold",
                     "Co5": "no_description", "Co6": "below_threshold", "Co7": "discovered", "Co8": "described"}
    assert r.tailored == 1 and r.ready_manual == []
    assert d.jobs.get(1).score == 75  # 70 + Denver bonus
    assert (Path(d.jobs.get(1).out_dir) / "plan.json").exists()


def test_scorer_is_told_the_owners_work_authorization(tmp_path):
    systems = []

    class Recording(Scorer):
        def parse(self, *, system, user, schema):
            systems.append(system)
            return super().parse(system=system, user=user, schema=schema)

    d = deps(tmp_path, Recording({}))
    d.auth = work_authorization(Answers(sensitive={"requires_sponsorship": "Yes"}))
    run_pipeline(d, [row(1)], dry_run=True, fit_fn=fake_fit)
    assert systems and "will need visa sponsorship" in systems[0]


def test_rerun_is_idempotent_and_retries_failures(tmp_path):
    d = deps(tmp_path, Scorer({}))
    for _ in range(3):
        run_pipeline(d, [row(7)], fit_fn=fake_fit)
    [j] = d.jobs.all_jobs()
    assert j.state == "no_description" and j.attempts == 3


def test_dry_run_stops_before_tailoring(tmp_path):
    d = deps(tmp_path, Scorer({}))
    r = run_pipeline(d, [row(1)], dry_run=True, fit_fn=fake_fit)
    assert r.scored == 1 and r.tailored == 0 and d.jobs.get(1).state == "scored"


def test_tailor_failure_is_recorded(tmp_path):
    from optapply.resume.fit import FitError

    def bad_fit(*a, **k):
        raise FitError("too long")

    d = deps(tmp_path, Scorer({}))
    run_pipeline(d, [row(1), row(9, url="https://acme.wd5.myworkdayjobs.com/job/9")], fit_fn=bad_fit)
    assert {j.state for j in d.jobs.all_jobs()} == {"tailor_failed", "no_description"}


# --- Final-review fixes ---------------------------------------------------------------------

BAD_JSONLD = '<script type="application/ld+json">{"@type": "JobPosting", "description": {"oops": 1}}</script>'


def handler_with_bad_page(req):
    if "badpage" in req.url.host:
        return httpx.Response(200, text=BAD_JSONLD)
    return handler(req)


def test_unexpected_error_on_one_job_never_stops_the_run(tmp_path):
    d = deps(tmp_path, Scorer({}))
    d.fetcher = Fetcher(httpx.Client(transport=httpx.MockTransport(handler_with_bad_page)), sleep=lambda s: None)
    rows = [row(1, url="https://badpage.example.com/job/1"), row(2)]
    for _ in range(3):
        run_pipeline(d, rows, fit_fn=fake_fit)
    states = {j.company: (j.state, j.attempts) for j in d.jobs.all_jobs()}
    assert states["Co1"] == ("no_description", 3) and states["Co2"][0] == "ready_auto"


class CrashingScorer:
    def parse(self, **kw):
        raise ValueError("model returned garbage")


def test_scorer_crash_is_retried_then_parked(tmp_path):
    d = deps(tmp_path, CrashingScorer())
    for _ in range(3):
        run_pipeline(d, [row(1)], fit_fn=fake_fit)
    j = d.jobs.get(1)
    assert j.state == "score_failed" and "garbage" in j.state_reason


def test_tailor_crash_is_recorded(tmp_path):
    def exploding_fit(*a, **k):
        raise OSError("disk full")

    d = deps(tmp_path, Scorer({}))
    r = run_pipeline(d, [row(1), row(2)], fit_fn=exploding_fit)
    assert {j.state for j in d.jobs.all_jobs()} == {"tailor_failed"} and r.failed == 2


def test_max_zero_tailors_nothing(tmp_path):
    d = deps(tmp_path, Scorer({}))
    r = run_pipeline(d, [row(1)], max_tailor=0, fit_fn=fake_fit)
    assert r.tailored == 0 and d.jobs.get(1).state == "scored"


def test_closed_postings_are_reconciled(tmp_path):
    d = deps(tmp_path, Scorer({}))
    run_pipeline(d, [row(1)], dry_run=True, fit_fn=fake_fit)
    closed = {**row(1), "active": False}
    run_pipeline(d, [closed], fit_fn=fake_fit)
    j = d.jobs.get(1)
    assert j.state == "closed" and j.out_dir is None


def test_member_of_technical_staff_is_kept(tmp_path):
    d = deps(tmp_path, Scorer({}))
    d.prefs = PREFS.model_copy(update={"exclude_title_words": ["staff"],
                                       "allow_title_phrases": ["member of technical staff"]})
    run_pipeline(d, [row(1, title="Member of Technical Staff - AI"), row(2, title="Staff Software Engineer")],
                 dry_run=True, fit_fn=fake_fit)
    assert {j.title: j.state for j in d.jobs.all_jobs()} == {
        "Member of Technical Staff - AI": "scored", "Staff Software Engineer": "filtered_out"}


def test_digest_resends_unannounced_jobs(tmp_path):
    from optapply.notify.telegram import NotifyError
    from optapply.pipeline import send_new_digest

    d = deps(tmp_path, Scorer({}))
    run_pipeline(d, [row(1, url="https://acme.wd5.myworkdayjobs.com/job/1")], fit_fn=fake_fit)
    d.jobs.set_state(1, "ready_manual")  # as if tailored from a page with a description

    class Down:
        def send_digest(self, jobs, auto_count):
            raise NotifyError("offline")

    class Up:
        sent = []

        def send_digest(self, jobs, auto_count):
            self.sent.append(([j.id for j in jobs], auto_count))
            return 1

    assert send_new_digest(d.jobs, Down()) == 0
    assert send_new_digest(d.jobs, Up()) == 1 and Up.sent == [([1], 0)]
    assert send_new_digest(d.jobs, Up()) == 0  # already announced


def test_rate_limited_fetch_does_not_use_up_attempts(tmp_path):
    def limited(req):
        return httpx.Response(429)

    d = deps(tmp_path, Scorer({}))
    d.fetcher = Fetcher(httpx.Client(transport=httpx.MockTransport(limited)), sleep=lambda s: None)
    for _ in range(4):
        run_pipeline(d, [row(1, url="https://careers-acme.icims.com/jobs/1")], fit_fn=fake_fit)
    j = d.jobs.get(1)
    assert j.state == "discovered" and j.attempts == 0


def test_title_filter_is_rechecked_when_preferences_change(tmp_path):
    d = deps(tmp_path, Scorer({}))
    d.prefs = PREFS.model_copy(update={"exclude_title_words": ["staff"]})
    run_pipeline(d, [row(1, title="Member of Technical Staff")], dry_run=True, fit_fn=fake_fit)
    assert d.jobs.get(1).state == "filtered_out"
    d.prefs = PREFS.model_copy(update={"exclude_title_words": ["staff"], "allow_title_phrases": ["member of technical staff"]})
    run_pipeline(d, [row(1, title="Member of Technical Staff")], dry_run=True, fit_fn=fake_fit)
    assert d.jobs.get(1).state == "scored"


def test_workday_is_link_only(tmp_path):
    calls = []

    def recording(req):
        calls.append(str(req.url))
        return httpx.Response(429)

    d = deps(tmp_path, Scorer({}))
    d.fetcher = Fetcher(httpx.Client(transport=httpx.MockTransport(recording)), sleep=lambda s: None)
    run_pipeline(d, [row(1, url="https://acme.wd5.myworkdayjobs.com/job/1")], fit_fn=fake_fit)
    j = d.jobs.get(1)
    assert j.state == "no_description" and "link only" in j.state_reason and calls == []


# --- Subscription usage limit: stop the stage, use up no attempts ----------------------------

class LimitedScorer:
    def __init__(self, ok_calls):
        self.ok_calls, self.calls = ok_calls, 0

    def parse(self, **kw):
        from optapply.llm import LLMLimitReached

        self.calls += 1
        if self.calls > self.ok_calls:
            raise LLMLimitReached("Claude AI usage limit reached")
        return JobScore(score=70, reason="r", dealbreakers=[])


def test_usage_limit_stops_scoring_without_strikes(tmp_path):
    scorer = LimitedScorer(ok_calls=1)
    d = deps(tmp_path, scorer)
    r = run_pipeline(d, [row(1), row(2), row(3)], dry_run=True, fit_fn=fake_fit)
    assert scorer.calls == 2  # stopped at the first limit, didn't hammer the rest
    states = sorted((j.state, j.attempts) for j in d.jobs.all_jobs())
    assert states == [("described", 0), ("described", 0), ("scored", 0)]
    assert r.limit_reached


class LimitedTailor:
    def __init__(self):
        self.calls = 0

    def parse(self, **kw):
        from optapply.llm import LLMLimitReached

        self.calls += 1
        raise LLMLimitReached("Claude AI usage limit reached")


def test_usage_limit_stops_tailoring_and_leaves_jobs_scored(tmp_path):
    d = deps(tmp_path, Scorer({}))
    d.tailor_llm = LimitedTailor()
    r = run_pipeline(d, [row(1), row(2)], fit_fn=fake_fit)
    assert d.tailor_llm.calls == 1 and r.failed == 0 and r.limit_reached
    assert {j.state for j in d.jobs.all_jobs()} == {"scored"}


def test_job_claimed_by_the_owner_while_being_tailored_is_not_queued(tmp_path):
    d = deps(tmp_path, Scorer({}))

    def claiming_fit(p, plan, out_dir):
        job = d.jobs.all_jobs()[0]
        d.jobs.transition(job.id, job.state, job.state, job.state_reason, manual=1)
        return fake_fit(p, plan, out_dir)

    run_pipeline(d, [row(1)], fit_fn=claiming_fit)
    assert d.jobs.all_jobs()[0].state == "ready_manual"
