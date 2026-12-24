"""The owner finishes what the agent may not or could not: a parked job's form opens filled in a visible browser
window on this PC. That is a captcha at submit, a field the agent can't read or fill, or questions only the owner
can answer. Every field the agent could answer is already filled and the ones left are outlined. The owner
completes them and presses Submit; this only watches for the confirmation.

Never clicks Submit and never touches a captcha: that step stays a person's.
"""
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from optapply.apply.execute import ActionError
from optapply.apply.form import Form
from optapply.apply.resolve import Resolution, Resolved
from optapply.apply.stage import _enrich, _fill_passes, _header, record_submitted, the_pdf
from optapply.notify import Notifier
from optapply.tracker import Job, JobStore

log = logging.getLogger(__name__)

SOLVE_WAIT_SECONDS = 15 * 60
# A `solving` job whose window process died without putting it back may be reopened after this long
STALE_SOLVING = timedelta(seconds=SOLVE_WAIT_SECONDS + 5 * 60)


# The states a job can be finished from in a window on the PC (and goes back to if the window closes)
PARKED = ("awaiting_captcha", "apply_yourself", "needs_answers")


def can_solve(job: Job | None, last_event_at: str = "", now: datetime | None = None) -> bool:
    """Parked with its filled answers kept: at a captcha, handed over (a field the agent couldn't fill, a
    challenge), or waiting for answers. Never a job already submitted."""
    if job is None or not job.fill:
        return False
    if job.state in ("awaiting_captcha", "needs_answers"):
        return True
    if job.state == "apply_yourself":
        return "already submitted" not in (job.state_reason or "").lower()
    if job.state == "solving" and last_event_at and now is not None:
        try:
            return now - datetime.fromisoformat(last_event_at) > STALE_SOLVING
        except ValueError:
            return False
    return False


@dataclass
class SolveDeps:
    jobs: JobStore
    adapters: dict
    session_factory: Callable[[], object]
    http: object
    notifier: Notifier | None
    mode: str
    now: Callable[[], datetime]
    timeout_s: float = SOLVE_WAIT_SECONDS


def parked(jobs: JobStore, job_id: int) -> tuple[str, str]:
    """(state, reason) a `solving` job was opened from: where it goes back to when the window closes unsubmitted,
    and why it was parked there."""
    events = jobs.events(job_id)
    for i in range(len(events) - 1, -1, -1):
        from_state, to_state, _ = events[i]
        if to_state == "solving" and from_state in PARKED:
            why = next((r for f, t, r in reversed(events[:i]) if t == from_state), "")
            return from_state, why
    return "awaiting_captcha", ""


def parked_state(jobs: JobStore, job_id: int) -> str:
    return parked(jobs, job_id)[0]


class _Lenient:
    """The session, except an action that fails (a widget the agent can't work) is skipped and its field is
    left for the owner: in the owner's window a half-filled form beats none."""

    def __init__(self, session):
        self._session, self.failed = session, []

    def __getattr__(self, name):
        return getattr(self._session, name)

    def run_actions(self, actions) -> None:
        for a in actions:
            try:
                self._session.run_actions([a])
            except ActionError as e:
                log.warning("left for the owner: %s", e)
                self.failed.append(a.ref)


def _send(d: SolveDeps, method: str, *args) -> None:
    if d.notifier is None:
        return
    try:
        getattr(d.notifier, method)(*args)
    except Exception as e:  # noqa: BLE001 - a lost message never undoes the job's state
        log.warning("could not send %s: %s", method, e)


def solve(d: SolveDeps, job_id: int) -> str:
    """Run for a job the dashboard moved to `solving`. Returns what happened: submitted, closed, error or
    not solving. Anything but submitted puts the job back where it was parked."""
    job = d.jobs.get(job_id)
    if job is None or job.state != "solving" or not job.fill:
        return "not solving"
    adapter = d.adapters.get(job.ats)
    parked_in, parked_why = parked(d.jobs, job_id)
    captcha = parked_in == "awaiting_captcha" or "captcha" in parked_why.lower()
    back = "the window closed before a confirmation was seen. If you did submit, press Done"
    outcome, session, handed = "closed", None, False
    try:
        if adapter is None:
            raise RuntimeError(f"no form filler for {job.ats}")
        fill = json.loads(job.fill)
        stored = {k: Resolved(value=v["value"], source=v["source"]) for k, v in fill["values"].items()}

        def from_stored(fields: list) -> Resolution:
            return Resolution(values={f.key: stored[f.key] for f in fields if f.key in stored})

        session = d.session_factory()
        html, _ = session.open(adapter.form_url(job))
        api = adapter.fetch_api(job, d.http)
        form = adapter.read_form(html, api)
        lenient = _Lenient(session)
        form = Form(ats=form.ats, fields=_enrich(session, form.fields))
        form = _fill_passes(lenient, adapter, form, from_stored(form.fields), api, from_stored, {})
        changed = fill.get("signature") != form.signature()
        # What's left for the owner: required fields with no stored answer, and fields whose filling failed
        left = [f for f in form.fields if (f.required and f.key not in stored) or f.ref in lenient.failed]
        if left:
            todo = f"fill the {len(left)} outlined field{'s' if len(left) != 1 else ''}"
            todo += ", solve the captcha" if captcha else ""
        else:
            todo = "solve the captcha" if captcha else "check the form"
        d.jobs.set_state(job_id, "solving", f"window open on your PC: {todo} and press Submit"
                         + (" (the form changed since it was filled: check every field)" if changed else ""))
        handed = True
        check = [{"ref": f.ref, "label": f.label, "kind": f.kind, "widget": f.widget}
                 for f in form.fields if f.required]
        session.hand_over(adapter, [f.ref for f in left], f"optapply filled in what it could. Please {todo}, "
                                                          "then press Submit.", check=check)
        if session.wait_for_owner(adapter, d.timeout_s):
            out = Path(job.out_dir) if job.out_dir else None
            record_submitted(d.jobs, job, pdf=the_pdf(job), fill_json=job.fill,
                             filled=(out / "filled.png") if out else Path(""), mode=d.mode, at=d.now(),
                             reason="you finished and submitted it on your PC")
            outcome = "submitted"
            done = out / "submitted.png" if out else None
            try:
                if done is not None:
                    session.screenshot(done)
                    _send(d, "send_photo", done, f"Submitted · {_header(job)}", None)
            except Exception as e:  # noqa: BLE001 - recorded already; just no picture
                log.warning("no confirmation screenshot for job %s: %s", job_id, e)
                _send(d, "send_text", f"Submitted · {_header(job)}")
    except Exception as e:  # noqa: BLE001 - the job goes back to waiting; the owner can try again
        log.exception("solve failed for job %s", job_id)
        outcome = "error"
        back = f"couldn't open the form: {type(e).__name__}: {e}"[:400]
    finally:
        current = d.jobs.get(job_id)
        if current is not None and current.state == "solving":
            # Once the owner had the form they may have submitted unseen: an automatic run must never apply
            # again, so it waits for them (Done, Skip, or Finish on PC once more)
            d.jobs.set_state(job_id, "apply_yourself" if handed else parked_in, back)
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
    return outcome
