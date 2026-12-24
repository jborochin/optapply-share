"""Jobs the owner adds by hand: a pasted link or description becomes a tailored resume, and on a form optapply
can fill, a prefilled form for the owner to finish. Nothing here submits an application.

A job waits in `tailoring`, which no pipeline stage reads, while `process` (in its own process, see
`optapply add-job`) works on it. Every write there is compare-and-set from `tailoring`, so whatever the owner
does meanwhile (Skip, Done) wins.
"""
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel

from optapply import paths, skills
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.stage import the_pdf
from optapply.confirm import queue_questions
from optapply.discovery.describe import MAX_CHARS, Fetcher, ats_of, describe
from optapply.discovery.prefs import Preferences
from optapply.discovery.score import WorkAuth, profile_summary, score_job
from optapply.links import is_linkedin, is_workday, normalize
from optapply.llm import StructuredLLM
from optapply.notify import Notifier
from optapply.pipeline import tailor_into
from optapply.profile.models import MasterProfile
from optapply.questions import QuestionStore
from optapply.resume.fit import fit_one_page
from optapply.runner import FileLock, run_in_progress
from optapply.tracker import Job, JobStore

log = logging.getLogger(__name__)

NEED_INPUT = "Paste a link or a job description"
NEED_LINKEDIN_TEXT = "Paste the description too: optapply never opens LinkedIn"
NEED_WORKDAY_TEXT = "Paste the description too: Workday pages can't be read"
BAD_LINK = "That doesn't look like a web link"
RUN_BUSY = "A run is working through jobs right now. Try again when it finishes"
UNREADABLE = "couldn't read the description from the link. Paste it below"
ADDED = "added by you"

# Queued for optapply to apply to: adding the link takes the job over
QUEUED = {"ready_auto", "approved", "awaiting_approval", "needs_answers"}
NO_RESUME = {"discovered", "described", "no_description", "scored", "below_threshold", "score_failed", "filtered_out",
             "closed", "tailor_failed"}
# Where a copy found by a run can still be set aside: nothing sent, no window open
PARKABLE = {"discovered", "described", "no_description", "scored", "below_threshold", "score_failed", "tailor_failed",
            "ready_manual", "ready_auto", "awaiting_approval", "approved", "needs_answers", "apply_yourself",
            "awaiting_captcha"}
# A run works through these, writing some states without checking them first
RUN_READS = {"discovered", "described", "scored", "filtered_out"}
STALE_AFTER = timedelta(seconds=60)  # a `tailoring` job nobody holds and nothing has touched: its process died

_adding = threading.Lock()  # a double tap on the form arrives as two requests at once


class AddError(ValueError):
    """Why a job couldn't be added or tailored; the message is shown on the form."""


class PostingFacts(BaseModel):
    company: str
    title: str
    location: str


def job_lock(job_id: int) -> FileLock:
    """Held by the process working on the job."""
    return FileLock(paths.DATA / "locks" / f"add-{job_id}.lock")


def can_start(job: Job, now: datetime, last_event_at: str) -> bool:
    if job.state in NO_RESUME | QUEUED or (job.manual and job.state == "ready_manual"):
        return True
    if job.state != "tailoring" or job_lock(job.id).is_held():
        return False
    try:
        return now - datetime.fromisoformat(last_event_at) > STALE_AFTER
    except ValueError:
        return True


def _check_readable(url: str, description: str) -> None:
    if description:
        return
    if is_linkedin(url):
        raise AddError(NEED_LINKEDIN_TEXT)
    if url and is_workday(url):
        raise AddError(NEED_WORKDAY_TEXT)


def start(jobs: JobStore, job_id: int, description: str = "", *, fieldqs: FieldQuestionStore | None = None,
          run_busy: Callable[[], bool] = run_in_progress, now: datetime | None = None) -> bool:
    """Move a job to `tailoring` as the owner's own. False if it can't be (applied, skipped, being worked on)."""
    job = jobs.get(job_id)
    if job is None or not can_start(job, now or datetime.now(timezone.utc), jobs.last_event_at(job_id)):
        return False
    description = description.strip()[:MAX_CHARS]
    _check_readable(job.url, description or job.description or "")
    if (not job.manual or job.state in RUN_READS) and run_busy():
        raise AddError(RUN_BUSY)
    fields: dict = {"manual": 1, "announced": 1, "attempts": 0}
    if description and description != job.description:
        fields |= {"description": description, "out_dir": None}  # the resume was for the old text
    if not jobs.transition(job_id, job.state, "tailoring", ADDED, **fields):
        return False
    fieldqs = fieldqs or FieldQuestionStore(jobs.db_path)
    fieldqs.retire_open(job_id, set())
    _set_aside_copies(jobs, jobs.get(job_id), fieldqs)
    return True


def add(jobs: JobStore, *, link: str = "", description: str = "", company: str = "", title: str = "",
        fieldqs: FieldQuestionStore | None = None,
        run_busy: Callable[[], bool] = run_in_progress) -> tuple[Job, bool]:
    """(the job for what the owner pasted, whether to start tailoring it). A tracked one is returned, not copied,
    and becomes the owner's own unless it was already sent."""
    description = description.strip()[:MAX_CHARS]
    if not link.strip() and not description:
        raise AddError(NEED_INPUT)
    try:
        url = normalize(link)
    except ValueError:
        raise AddError(BAD_LINK) from None
    fieldqs = fieldqs or FieldQuestionStore(jobs.db_path)
    with _adding:
        if url and (found := jobs.find_by_link(url)):
            if found.state in QUEUED:
                try:
                    started = start(jobs, found.id, description, fieldqs=fieldqs, run_busy=run_busy)
                except AddError:
                    _claim(jobs, found.id, description, fieldqs)  # the run mustn't send it while the owner waits
                    raise
                return jobs.get(found.id), started
            _claim(jobs, found.id, description, fieldqs)
            return jobs.get(found.id), False
        if not url:
            for job in jobs.all_jobs():
                if job.manual and (job.description or "").strip() == description:
                    return job, False
        _check_readable(url, description)
        job = jobs.add_manual(company=company.strip(), title=title.strip(), url=url,
                              ats=ats_of(url) if url else "other", description=description or None)
        _set_aside_copies(jobs, job, fieldqs)
        return job, True


def park_copies(jobs: JobStore, job: Job) -> list[int]:
    """Set aside the run's own copies of a hand-added job that haven't been sent. Returns their ids."""
    parked = []
    for other in jobs.same_role(job.company, job.title, exclude=job.id):
        if not other.manual and other.state in PARKABLE and \
                jobs.transition(other.id, other.state, "filtered_out", f"duplicate of {job.id}"):
            parked.append(other.id)
    return parked


def _set_aside_copies(jobs: JobStore, job: Job, fieldqs: FieldQuestionStore) -> None:
    for copy_id in park_copies(jobs, job):
        fieldqs.retire_open(copy_id, set())


def _claim(jobs: JobStore, job_id: int, description: str, fieldqs: FieldQuestionStore) -> None:
    """Make a tracked job that hasn't been sent the owner's own, so no run applies to it. A queued one leaves
    the queue; any other keeps its state."""
    for _ in range(5):  # a run may move the job between the read and the write
        job = jobs.get(job_id)
        if job.state not in QUEUED | NO_RESUME | PARKABLE:
            return
        fields: dict = {"manual": 1, "announced": 1}
        if description and not job.description and job.state in NO_RESUME:
            fields["description"] = description
        if job.manual and "description" not in fields and job.state not in QUEUED:
            return
        state, reason = ("ready_manual", ADDED) if job.state in QUEUED else (job.state, job.state_reason)
        if jobs.transition(job_id, job.state, state, reason, **fields):
            fieldqs.retire_open(job_id, set())
            _set_aside_copies(jobs, jobs.get(job_id), fieldqs)
            return


@dataclass
class ManualDeps:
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
    prefill: Callable[[int], str]
    adapters: dict
    fit_fn: Callable = fit_one_page
    auth: WorkAuth = WorkAuth()  # from answers.yaml: what the scorer is told about work authorization


FACTS_SYSTEM = ("Read the job posting and report the hiring company, the job title and the location. Separate several "
                "locations with ';'. Use an empty string for anything the posting doesn't say; never guess.")


class _Gone(Exception):
    """The job left `tailoring` while it was being worked on."""


def _save(d: ManualDeps, job_id: int, **fields) -> Job:
    if not d.jobs.transition(job_id, "tailoring", "tailoring", ADDED, **fields):
        raise _Gone
    return d.jobs.get(job_id)


def _end(d: ManualDeps, job_id: int, state: str, reason: str) -> str:
    d.jobs.transition(job_id, "tailoring", state, reason[:500])
    return d.jobs.get(job_id).state


def process(d: ManualDeps, job_id: int) -> str:
    """Take a `tailoring` job as far as it goes. Returns the state it ends in."""
    job = d.jobs.get(job_id)
    if job is None:
        return "gone"
    if job.state != "tailoring":
        return job.state
    try:
        return _process(d, job)
    except _Gone:
        return d.jobs.get(job_id).state
    except Exception as e:  # noqa: BLE001 - whatever broke, the job must not stay on "Tailoring…"
        log.exception("adding job %s failed", job_id)
        why = f"{type(e).__name__}: {e}"
        if the_pdf(d.jobs.get(job_id)) is not None:
            return _end(d, job_id, "ready_manual", f"{ADDED}: {why}")
        return _end(d, job_id, "tailor_failed", why)


def _read_description(d: ManualDeps, job: Job) -> str | None:
    if not job.url or is_linkedin(job.url) or is_workday(job.url):
        return None
    try:
        return describe(job.url, d.fetcher)
    except Exception as e:  # noqa: BLE001 - blocked, gone, not a page we understand: the owner pastes it
        log.warning("could not read %s: %s", job.url, e)
        return None


def _fill_blanks(d: ManualDeps, job: Job) -> Job:
    if job.company and job.title and job.locations:
        return job
    try:
        facts = d.scorer.parse(system=FACTS_SYSTEM, user=job.description, schema=PostingFacts)
    except Exception as e:  # noqa: BLE001 - the resume doesn't depend on it
        log.warning("could not read company and title for job %s: %s", job.id, e)
        return job
    found = {"company": facts.company.strip()[:200], "title": facts.title.strip()[:200],
             "locations": [part.strip() for part in facts.location.split(";") if part.strip()]}
    blanks = {k: v for k, v in found.items() if v and not getattr(job, k)}
    return _save(d, job.id, **blanks) if blanks else job


def _process(d: ManualDeps, job: Job) -> str:
    if not job.description:
        text = _read_description(d, job)
        if not text:
            return _end(d, job.id, "tailor_failed", UNREADABLE)
        job = _save(d, job.id, description=text)
    job = _fill_blanks(d, job)
    _set_aside_copies(d.jobs, job, FieldQuestionStore(d.jobs.db_path))  # now that it may have a name
    try:  # shown to the owner; it never decides anything
        score, reason, dealbreakers = score_job(job, d.prefs, profile_summary(d.profile), d.scorer, d.auth)
        if dealbreakers:
            reason += " Dealbreakers: " + "; ".join(dealbreakers)
    except Exception as e:  # noqa: BLE001
        log.warning("could not score job %s: %s", job.id, e)
    else:
        job = _save(d, job.id, score=score, score_reason=reason)
    questions = []
    if the_pdf(job) is None:
        try:
            result, out_dir = tailor_into(d.profile, job, d.tailor_llm, skills.for_prefs(d.prefs, "tailor"),
                                          d.data_dir, d.fit_fn)
        except Exception as e:  # noqa: BLE001 - TailorError, FitError, LatexError, a usage limit or anything else
            return _end(d, job.id, "tailor_failed", f"{type(e).__name__}: {e}")
        job = _save(d, job.id, out_dir=str(out_dir))
        questions = result.questions
    try:
        queue_questions(questions, job.company, job.title, d.questions, d.notifier, d.profile, d.now)
    except Exception as e:  # noqa: BLE001 - the resume is done
        log.warning("could not queue questions for job %s: %s", job.id, e)
    if job.url and job.ats in d.adapters:
        d.prefill(job.id)
        return d.jobs.get(job.id).state
    return _end(d, job.id, "ready_manual", ADDED)
