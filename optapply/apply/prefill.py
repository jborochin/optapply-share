"""Fill what optapply can of a form for a job the owner added by hand, then leave it for them to finish
(`optapply solve`). Nothing here can submit: no gate, no click on Submit, and no questions for the owner, since
answering the last one would release a job to the apply stage.
"""
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from optapply import skills
from optapply.apply.answers import load_answers
from optapply.apply.cover import cover_letter_provider
from optapply.apply.form import Form
from optapply.apply.resolve import Resolution, resolve
from optapply.apply.solve import _Lenient
from optapply.apply.stage import _enrich, _fill_json, _fill_passes, the_pdf
from optapply.discovery.prefs import Preferences
from optapply.llm import StructuredLLM
from optapply.profile.models import MasterProfile
from optapply.tracker import Job, JobStore

log = logging.getLogger(__name__)


@dataclass
class PrefillDeps:
    jobs: JobStore
    adapters: dict
    session_factory: Callable[[], object]
    http: object
    profile: MasterProfile
    prefs: Preferences
    answers_path: Path
    picker: StructuredLLM
    drafter: StructuredLLM


def prefill(d: PrefillDeps, job_id: int) -> str:
    """For a `tailoring` job with a resume and a form filler. "filled": it waits in `apply_yourself` with its
    answers; "failed": it is `ready_manual` with the reason; "gone": it left `tailoring` meanwhile."""
    job = d.jobs.get(job_id)
    if job is None or job.state != "tailoring":
        return "gone"
    session = None
    try:
        pdf = the_pdf(job)
        if pdf is None:
            raise RuntimeError("resume PDF missing or not one page")
        adapter = d.adapters[job.ats]
        session = d.session_factory()
        fill, reason = _fill(d, job, adapter, session, pdf)
        changed = d.jobs.transition(job_id, "tailoring", "apply_yourself", reason, fill=fill)
        return "filled" if changed else "gone"
    except Exception as e:  # noqa: BLE001 - a layout change, a closed posting: the resume is still the owner's
        log.warning("could not prefill job %s: %s", job_id, e)
        why = f"added by you: couldn't fill the form: {type(e).__name__}: {e}"[:500]
        return "failed" if d.jobs.transition(job_id, "tailoring", "ready_manual", why) else "gone"
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass


def _fill(d: PrefillDeps, job: Job, adapter, session, pdf: Path) -> tuple[str, str]:
    """(stored fill, state reason) for the job's form."""
    html, _ = session.open(adapter.form_url(job))
    api = adapter.fetch_api(job, d.http)
    form = adapter.read_form(html, api)
    if not form.fields:
        raise RuntimeError("no form fields found")
    challenge = adapter.detect_challenge(html) or session.challenge()
    cover = cover_letter_provider(d.profile, job, d.drafter, Path(job.out_dir),
                                  guidance=skills.for_prefs(d.prefs, "cover_letter"))
    guidance = skills.for_prefs(d.prefs, "answers")
    answers = load_answers(d.answers_path)

    def resolve_fields(fields: list) -> Resolution:
        return resolve(Form(ats=form.ats, fields=fields), job=job, profile=d.profile, answers=answers,
                       job_answers=d.jobs.job_answers(job.id), pdf=pdf, picker=d.picker, drafter=d.drafter,
                       cover_letter=cover, draft_guidance=guidance)

    if challenge:  # only a person deals with that: type nothing, keep the answers for their window
        return (_fill_json(form, resolve_fields(form.fields)),
                f"added by you: captcha or bot check on the form ({challenge}). Press Finish on PC")
    form = Form(ats=form.ats, fields=_enrich(session, form.fields))
    res = resolve_fields(form.fields)
    form = _fill_passes(_Lenient(session), adapter, form, res, api, resolve_fields, {})
    session.screenshot(Path(job.out_dir) / "filled.png")
    return _fill_json(form, res), "added by you: press Finish on PC to complete and submit"
