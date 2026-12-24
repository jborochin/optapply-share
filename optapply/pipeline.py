"""The daily pipeline: listings → filters → descriptions → Haiku scores → tailored resumes.

Every stage works on jobs in its input state, so re-running is safe and a failure on one job only
affects that job. Dependencies are injected so tests run without network, LLMs or LaTeX.
"""
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from optapply import skills
from optapply.confirm import queue_questions
from optapply.discovery.describe import DescribeError, Fetcher, ats_of, describe
from optapply.discovery.filters import excluded_title_word, is_us_job
from optapply.discovery.prefs import Preferences
from optapply.discovery.score import WorkAuth, profile_summary, score_job
from optapply.discovery.simplify import select
from optapply.job import JobPosting
from optapply.llm import LLMAuthExpired, LLMLimitReached, StructuredLLM
from optapply.notify import Notifier
from optapply.notify.telegram import NotifyError
from optapply.profile.models import MasterProfile
from optapply.questions import QuestionStore
from optapply.resume.compile import resume_jobname
from optapply.resume.fit import fit_one_page
from optapply.tailor.tailor import TailorResult, tailor
from optapply.tracker import Job, JobStore

log = logging.getLogger(__name__)

AUTO_ATS = {"greenhouse", "lever", "ashby"}
MAX_DESCRIBE_ATTEMPTS = 3
# Sites that refuse automated fetches (Workday answers 429 to every request): track them with a link only.
LINK_ONLY_ATS = {"workday"}
MAX_SCORE_ATTEMPTS = 3
# States a job can still leave by itself; a posting that closes while in one of them becomes `closed`.
OPEN_STATES = {"discovered", "described", "no_description", "scored", "score_failed", "ready_manual", "ready_auto",
               "tailor_failed", "needs_answers", "awaiting_approval", "approved", "apply_yourself", "awaiting_captcha"}  # awaiting_code, solving: held by a live run


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


@dataclass
class RunReport:
    discovered: int = 0
    filtered: int = 0
    described: int = 0
    no_description: int = 0
    scored: int = 0
    below: int = 0
    tailored: int = 0
    failed: int = 0
    auth_expired: bool = False  # Claude's sign-in expired and stopped scoring or tailoring early
    limit_reached: bool = False  # the Claude usage limit stopped scoring or tailoring early
    ready_manual: list[int] = field(default_factory=list)
    ready_auto: list[int] = field(default_factory=list)


@dataclass
class Deps:
    jobs: JobStore
    questions: QuestionStore
    fetcher: Fetcher
    scorer: StructuredLLM
    tailor_llm: StructuredLLM
    notifier: Notifier | None
    profile: MasterProfile
    prefs: Preferences
    now: datetime
    data_dir: Path
    auth: WorkAuth = WorkAuth()  # from answers.yaml: what the scorer is told about work authorization


def _reconcile_closed(d: Deps, raw: list[dict]) -> None:
    closed = {str(row.get("id")) for row in raw if not row.get("active") or not row.get("is_visible", True)}
    for job in d.jobs.all_jobs():
        if job.simplify_id in closed and job.state in OPEN_STATES:
            d.jobs.set_state(job.id, "closed", "posting closed")


def _discover(d: Deps, raw: list[dict], r: RunReport) -> None:
    _reconcile_closed(d, raw)
    for listing in select(raw, d.prefs, d.now.timestamp()):
        job = d.jobs.add(listing, ats_of(listing.url))
        if job is not None:
            r.discovered += 1
            r.filtered += job.state == "filtered_out"


def _recheck_title_filters(d: Deps) -> None:
    """Jobs dropped for a title word come back if the owner's preferences no longer exclude them."""
    for job in d.jobs.by_state("filtered_out"):
        if job.state_reason.startswith("title: ") and not excluded_title_word(
                job.title, d.prefs.exclude_title_words, d.prefs.allow_title_phrases):
            d.jobs.set_state(job.id, "discovered", "title filter no longer applies")


def _filter(d: Deps, r: RunReport) -> None:
    _recheck_title_filters(d)
    for job in d.jobs.by_state("discovered"):
        if not is_us_job(job.locations):
            d.jobs.set_state(job.id, "filtered_out", "non-US")
        elif word := excluded_title_word(job.title, d.prefs.exclude_title_words, d.prefs.allow_title_phrases):
            d.jobs.set_state(job.id, "filtered_out", f"title: {word}")
        else:
            continue
        r.filtered += 1


def _describe(d: Deps, r: RunReport) -> None:
    for job in d.jobs.by_state("discovered"):
        if job.ats in LINK_ONLY_ATS:
            d.jobs.set_state(job.id, "no_description", f"{job.ats}: link only (site refuses automated fetches)")
            r.no_description += 1
            continue
        try:
            text = describe(job.url, d.fetcher)
        except DescribeError as e:
            if e.rate_limited:  # the site asked us to slow down: try again next run, no strike
                d.jobs.set_state(job.id, "discovered", str(e)[:500])
                continue
            attempts = job.attempts + 1
            if attempts >= MAX_DESCRIBE_ATTEMPTS:
                d.jobs.set_state(job.id, "no_description", f"fetch failed {attempts}x: {e}", attempts=attempts)
                r.no_description += 1
            else:
                d.jobs.set_state(job.id, "discovered", f"fetch failed: {e}", attempts=attempts)
            continue
        except Exception as e:  # noqa: BLE001 - anything unexpected: count it and move on
            attempts = job.attempts + 1
            if attempts >= MAX_DESCRIBE_ATTEMPTS:
                d.jobs.set_state(job.id, "no_description", f"fetch failed {attempts}x: {e}", attempts=attempts)
                r.no_description += 1
            else:
                d.jobs.set_state(job.id, "discovered", f"fetch failed: {e}", attempts=attempts)
            continue
        if text:
            d.jobs.set_state(job.id, "described", description=text, attempts=0)
            r.described += 1
        else:
            d.jobs.set_state(job.id, "no_description", "no description on page")
            r.no_description += 1


def _score(d: Deps, r: RunReport) -> None:
    summary = profile_summary(d.profile)
    for job in d.jobs.by_state("described"):
        try:
            score, reason, dealbreakers = score_job(job, d.prefs, summary, d.scorer, d.auth)
        except LLMLimitReached as e:  # every later call would fail too: stop, no strike, next run continues
            log.warning("scoring stopped: %s", e)
            r.limit_reached, r.auth_expired = True, isinstance(e, LLMAuthExpired)
            return
        except Exception as e:  # noqa: BLE001 - refusals, API errors, garbage: retry, then park the job
            attempts = job.attempts + 1
            if attempts >= MAX_SCORE_ATTEMPTS:
                d.jobs.set_state(job.id, "score_failed", f"scoring failed {attempts}x: {e}"[:500], attempts=attempts)
            else:
                d.jobs.set_state(job.id, "described", f"scoring failed: {e}"[:500], attempts=attempts)
            log.warning("scoring job %s failed: %s", job.id, e)
            continue
        if dealbreakers:
            d.jobs.set_state(job.id, "below_threshold", "; ".join(dealbreakers), score=score, score_reason=reason)
            r.below += 1
        elif score >= d.prefs.score_threshold:
            d.jobs.set_state(job.id, "scored", score=score, score_reason=reason)
            r.scored += 1
        else:
            d.jobs.set_state(job.id, "below_threshold", f"score {score} < {d.prefs.score_threshold}",
                             score=score, score_reason=reason)
            r.below += 1


def tailor_into(profile: MasterProfile, job: Job, llm: StructuredLLM, guidance: str, data_dir: Path,
                fit_fn) -> tuple[TailorResult, Path]:
    """Tailor, compile and fit the job's resume into its folder. Returns the result and the folder."""
    out_dir = data_dir / "jobs" / f"{job.id}-{slug(job.company)}-{slug(job.title)}"
    # Clear earlier outputs so a failure never leaves a resume made for other text behind
    jobname = resume_jobname(profile)
    for name in (f"{jobname}.pdf", f"{jobname}.tex", f"{jobname}.log", f"{jobname}.aux", f"{jobname}.out", "plan.json"):
        (out_dir / name).unlink(missing_ok=True)
    posting = JobPosting(company=job.company, title=job.title, description=job.description or "",
                         location=", ".join(job.locations), url=job.url)
    result = tailor(profile, posting, llm, guidance=guidance)
    fit = fit_fn(profile, result.plan, out_dir)
    (out_dir / "plan.json").write_text(fit.plan.model_dump_json(indent=2), encoding="utf-8")
    return result, out_dir


def _tailor(d: Deps, r: RunReport, limit: int, fit_fn) -> None:
    guidance = skills.for_prefs(d.prefs, "tailor")
    for job in d.jobs.by_state("scored", limit=limit, order_by_score=True):
        try:
            result, out_dir = tailor_into(d.profile, job, d.tailor_llm, guidance, d.data_dir, fit_fn)
        except LLMLimitReached as e:  # the job stays `scored` and is tailored next run
            log.warning("tailoring stopped: %s", e)
            r.limit_reached, r.auth_expired = True, isinstance(e, LLMAuthExpired)
            return
        except Exception as e:  # noqa: BLE001 - TailorError, FitError, LatexError, LLMError or anything unexpected
            d.jobs.set_state(job.id, "tailor_failed", f"{type(e).__name__}: {e}"[:500])
            r.failed += 1
            continue
        mine = d.jobs.get(job.id).manual  # the owner may have claimed it while it was being tailored
        state = "ready_auto" if job.ats in AUTO_ATS and not mine else "ready_manual"
        d.jobs.set_state(job.id, state, out_dir=str(out_dir))
        try:
            queue_questions(result.questions, job.company, job.title, d.questions, d.notifier, d.profile, d.now)
        except Exception as e:  # noqa: BLE001 - the resume is done; a question that can't be queued is not fatal
            log.warning("could not queue questions for job %s: %s", job.id, e)
        (r.ready_auto if state == "ready_auto" else r.ready_manual).append(job.id)
        r.tailored += 1


def run_pipeline(d: Deps, raw_listings: list[dict], *, dry_run: bool = False, max_tailor: int | None = None,
                 fit_fn=fit_one_page) -> RunReport:
    r = RunReport()
    _discover(d, raw_listings, r)
    _filter(d, r)
    _describe(d, r)
    _score(d, r)
    if not dry_run:
        limit = d.prefs.max_tailor_per_run if max_tailor is None else max(0, max_tailor)
        if limit:
            _tailor(d, r, limit, fit_fn)
    return r


def send_new_digest(jobs: JobStore, notifier: Notifier | None, quiet: bool = False) -> int:
    """Announce every ready job not yet announced (so a failed send is retried next run). Returns messages sent.
    Quiet (dashboard) mode marks them announced without sending, so turning it off later doesn't flood."""
    manual, auto = jobs.unannounced("ready_manual"), jobs.unannounced("ready_auto")
    if not manual and not auto:
        return 0
    if quiet:
        jobs.mark_announced([j.id for j in manual + auto])
        return 0
    try:
        notifier.send_digest(manual, auto_count=len(auto))
    except NotifyError as e:
        log.warning("could not send digest: %s", e)
        return 0
    jobs.mark_announced([j.id for j in manual + auto])
    return 1
