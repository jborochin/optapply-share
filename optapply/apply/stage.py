"""The apply stage: read each queued job's form, answer it, gate it, then fill and submit or route it.

A job enters as `ready_auto` (or `approved` after the owner tapped Approve) and leaves as one of:
submitted, awaiting_approval, needs_answers, apply_yourself, submit_failed, or stays ready_auto when a
cap defers it. `submitting` is written before the submit click, so a crash can never lead to a second
submission: a job found in `submitting` is marked `submit_failed` and left for the owner.
"""
import json
import re
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from optapply import skills
from optapply.apply.answers import load_answers
from optapply.apply.cover import cover_letter_provider
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.form import Form
from optapply.apply.gate import decide
from optapply.apply.resolve import Resolution, Resolved, resolve
from optapply.apply.review import approval_buttons
from optapply.discovery.prefs import Preferences
from optapply.llm import StructuredLLM
from optapply.notify import Notifier
from optapply.profile.models import MasterProfile
from optapply.resume.compile import page_count
from optapply.tracker import Job, JobStore

log = logging.getLogger(__name__)

MAX_READ_ATTEMPTS = 3
CAPTION_LIMIT = 1024


class Session(Protocol):
    def open(self, url: str) -> tuple[str, str]: ...

    def challenge(self) -> str | None: ...

    def run_actions(self, actions) -> None: ...

    def screenshot(self, path: Path) -> None: ...

    def submit(self, adapter) -> tuple[bool, str | None]: ...

    def close(self) -> None: ...


@dataclass
class ApplyDeps:
    jobs: JobStore
    fieldqs: FieldQuestionStore
    notifier: Notifier | None
    profile: MasterProfile
    prefs: Preferences
    answers_path: Path
    adapters: dict
    session_factory: Callable[[], Session]
    http: object
    picker: StructuredLLM
    drafter: StructuredLLM
    now: datetime
    sleep: Callable[[float], None]
    # Time-critical messages (an emailed code expires): sent even when Telegram is otherwise quiet.
    urgent: Notifier | None = None
    # Waits for the owner to supply an emailed verification code for a job; None when time runs out.
    code_wait: Callable[[int], str | None] = lambda job_id: None
    # code_wait also searches the owner's inbox (read-only Gmail), so the alert says so.
    inbox_watch: bool = False


@dataclass
class ApplyReport:
    submitted: int = 0
    awaiting: int = 0
    needs_answers: int = 0
    apply_yourself: int = 0
    deferred: int = 0
    failed: int = 0
    captcha: int = 0

    def summary(self) -> str:
        return (f"submitted {self.submitted} | awaiting approval {self.awaiting} | need answers {self.needs_answers}"
                f" | apply yourself {self.apply_yourself} | solve captcha {self.captcha} | deferred {self.deferred}"
                f" | failed {self.failed}")


class _ReadError(Exception):
    pass


def _send(d: ApplyDeps, method: str, *args) -> int | None:
    if d.notifier is None:
        return None
    try:
        return getattr(d.notifier, method)(*args)
    except Exception as e:  # noqa: BLE001 - a lost message never undoes the job's state
        log.warning("could not send %s: %s", method, e)
        return None


def _local_midnight_utc(now: datetime) -> str:
    local = now.astimezone()
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()


def the_pdf(job: Job) -> Path | None:
    """The job's single one-page resume PDF, or None."""
    if not job.out_dir or not Path(job.out_dir).is_dir():
        return None
    pdfs = sorted(Path(job.out_dir).glob("*.pdf"))
    if len(pdfs) != 1:
        return None
    try:
        return pdfs[0] if page_count(pdfs[0]) == 1 else None
    except Exception:  # noqa: BLE001 - unreadable PDF
        return None


def _answer_lines(form: Form, values: dict[str, Resolved]) -> list[str]:
    lines = []
    for f in form.fields:
        r = values.get(f.key)
        if r is None or r.source == "standard":
            continue
        value = ", ".join(r.value) if isinstance(r.value, list) else r.value
        lines.append(f"• {f.label}: {value[:300]}")
    return lines


def _header(job: Job) -> str:
    score = "" if job.score is None else f" (score {job.score})"
    return f"{job.company_label} — {job.title_label}{score}"


def _photo(d: ApplyDeps, path: Path, head: str, lines: list[str], buttons=None) -> None:
    caption = head + ("\n" + "\n".join(lines) if lines else "")
    if len(caption) <= CAPTION_LIMIT:
        _send(d, "send_photo", path, caption, buttons)
    else:
        _send(d, "send_photo", path, head, buttons)
        _send(d, "send_text", "\n".join(lines)[:4000])


def _fill_json(form: Form, res: Resolution) -> str:
    """The filled answers as shown for approval. Kind and options let the owner retype one on the dashboard.
    `missing` names the required fields left empty: the owner fills those when finishing on the PC."""
    by_key = {f.key: f for f in form.fields}

    def entry(k: str, v) -> dict:
        f = by_key.get(k)
        return {**v.model_dump(), "label": f.label if f else k, "kind": f.kind if f else "text",
                "options": f.options if f else []}
    missing = [{"key": f.key, "label": f.label} for f in form.fields if f.required and f.key not in res.values]
    return json.dumps({"signature": form.signature(), "values": {k: entry(k, v) for k, v in res.values.items()},
                       "missing": missing})


def fill_missing(fill: str | None) -> list[str]:
    """The labels of the required fields a stored fill left for the owner."""
    try:
        return [m.get("label") or m.get("key") for m in json.loads(fill or "{}").get("missing") or []]
    except (ValueError, AttributeError):
        return []


_LOCAL_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|/(?!/))[^\n]*\.[A-Za-z0-9]{1,5}$")  # a file on this PC


def _shown(value, kind: str) -> str:
    """An answer as the owner reads it: an uploaded file by its name, not its full path on this PC."""
    if isinstance(value, list):
        return ", ".join(value)
    value = str(value)
    if kind == "file" or _LOCAL_PATH.match(value):
        return Path(value).name or value
    return value


def fill_rows(fill: str) -> list[dict]:
    """The owner-facing answers of a stored fill, with what's needed to retype one: key, label, value (as
    text), kind, options, edited."""
    try:
        values = json.loads(fill).get("values") or {}
    except (ValueError, AttributeError):
        return []
    rows = []
    for key, v in values.items():
        if not isinstance(v, dict) or v.get("source") == "standard":
            continue
        value = v.get("value")
        kind = v.get("kind") or ("file" if isinstance(value, str) and _LOCAL_PATH.match(value) else "text")
        rows.append({"key": key, "label": v.get("label") or key, "kind": kind,
                     "options": v.get("options") or [], "edited": bool(v.get("edited")),
                     "value": _shown(value, kind),
                     "raw": "\n".join(value) if isinstance(value, list) else str(value)})
    return rows


def fill_answers(fill: str) -> list[tuple[str, str]]:
    """(label, value) for every non-standard answer in a stored fill; older fills show the field key."""
    try:
        values = json.loads(fill).get("values") or {}
    except (ValueError, AttributeError):
        return []
    out = []
    for key, v in values.items():
        if not isinstance(v, dict) or v.get("source") == "standard":
            continue
        value = v.get("value")
        out.append((v.get("label") or key, _shown(value, v.get("kind") or "")))
    return out


def _apply_yourself(d: ApplyDeps, job: Job, reason: str, pdf: Path | None, lines: list[str], r: ApplyReport,
                    fill: str = "") -> None:
    from optapply.bot import status_buttons

    d.jobs.set_state(job.id, "apply_yourself", reason[:500], **({"fill": fill} if fill else {}))
    r.apply_yourself += 1
    text = f"Apply yourself · {_header(job)}\nWhy: {reason}\n{job.url}"
    if lines:
        text += "\n\nPrepared answers:\n" + "\n".join(lines)
    _send(d, "send_text", text[:4000], status_buttons(d.jobs.get(job.id)))
    if pdf is not None:
        _send(d, "send_document", pdf, f"Tailored resume for {job.company}")


def record_submitted(jobs: JobStore, job: Job, *, pdf: Path | None, fill_json: str, filled: Path, mode: str,
                     at: datetime, reason: str) -> None:
    if pdf is not None:  # the record keeps the exact resume sent; without it the state alone still says submitted
        jobs.record_application(job.id, pdf=pdf, answers_json=fill_json, filled_png=str(filled), submitted_png="",
                                mode=mode, at=at.isoformat())
    jobs.set_state(job.id, "submitted", reason)


def sweep_interrupted(d: ApplyDeps) -> int:
    """A job left in `submitting` may or may not have gone through: never retry it, ask the owner."""
    stuck = d.jobs.by_state("submitting")
    for job in stuck:
        d.jobs.set_state(job.id, "submit_failed", "interrupted before confirmation")
        _send(d, "send_text", f"Submit interrupted · {_header(job)}\nPlease check whether it went through: {job.url}")
    return len(stuck)


def run_apply(d: ApplyDeps, *, only_job: int | None = None, max_jobs: int | None = None,
              _only_ids: set[int] | None = None) -> ApplyReport:
    r = ApplyReport()
    r.failed += sweep_interrupted(d)
    for job in d.jobs.by_state("awaiting_code"):  # the run that held that form open is gone
        d.jobs.set_state(job.id, "apply_yourself", "verification code wait was interrupted — apply on the site")
    for job in d.jobs.by_state("needs_answers"):  # every question answered but never released
        if not d.fieldqs.open_for_job(job.id) and not d.jobs.hand_held(job):
            d.jobs.set_state(job.id, "ready_auto", "answers complete")
    queue = d.jobs.by_state("approved", order_by_score=True) + d.jobs.by_state("ready_auto", order_by_score=True)
    queue = [j for j in queue if not d.jobs.hand_held(j)]  # the owner applies to those themselves
    if only_job is not None:
        queue = [j for j in queue if j.id == only_job]
    if _only_ids is not None:
        queue = [j for j in queue if j.id in _only_ids]
    if max_jobs is not None:
        queue = queue[:max(0, max_jobs)]
    for i, job in enumerate(queue):
        if i:
            d.sleep(d.prefs.apply_pacing_seconds)
        current = d.jobs.get(job.id)  # the owner may have changed it on Telegram since the queue was read
        if current is None or current.state not in ("approved", "ready_auto") or d.jobs.hand_held(current):
            continue
        try:
            _apply_one(d, current, r)
        except Exception as e:  # noqa: BLE001 - one job's failure must not stop the others
            log.exception("apply failed for job %s", job.id)
            after = d.jobs.get(job.id)
            if after is not None and after.state == "submitting":
                d.jobs.set_state(job.id, "submit_failed", f"{type(e).__name__}: {e}"[:500])
                r.failed += 1
                _send(d, "send_text", f"Submit failed · {_header(after)}\nPlease check whether it went through: "
                                      f"{after.url}")
    # Approvals tapped while this run was busy couldn't start their own run (the lock was held): take
    # them now, before the lock is released, so an approval never waits for some later run.
    if only_job is None:
        done = {j.id for j in queue}
        late = [j for j in d.jobs.by_state("approved", order_by_score=True)
                if j.id not in done and not d.jobs.hand_held(j)]
        if late:
            d.sleep(d.prefs.apply_pacing_seconds)
            more = run_apply(d, only_job=None, max_jobs=None, _only_ids={j.id for j in late})
            for f in ("submitted", "awaiting", "needs_answers", "apply_yourself", "deferred", "failed", "captcha"):
                setattr(r, f, getattr(r, f) + getattr(more, f))
    return r


def _apply_one(d: ApplyDeps, job: Job, r: ApplyReport) -> None:
    adapter = d.adapters.get(job.ats)
    pdf = the_pdf(job)
    if adapter is None:
        return _apply_yourself(d, job, f"no form filler for {job.ats}", pdf, [], r)
    if pdf is None:
        return _apply_yourself(d, job, "resume PDF missing or not one page", None, [], r)
    session = d.session_factory()
    try:
        try:
            html, _ = session.open(adapter.form_url(job))
            api = adapter.fetch_api(job, d.http)
            form = adapter.read_form(html, api)
            if not form.fields:
                raise _ReadError("no form fields found")
            form = Form(ats=form.ats, fields=_enrich(session, form.fields),
                        challenge=adapter.detect_challenge(html) or session.challenge())
        except Exception as e:  # noqa: BLE001 - layout changes, timeouts, closed postings
            attempts = job.attempts + 1
            if attempts >= MAX_READ_ATTEMPTS:
                return _apply_yourself(d, job, f"couldn't read the form: {type(e).__name__}: {e}"[:300], pdf, [], r)
            d.jobs.set_state(job.id, job.state, f"form read failed: {e}"[:500], attempts=attempts)
            return
        _decide_and_act(d, job, adapter, session, form, pdf, r, api)
    finally:
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass


SEARCH_THRESHOLD = 100  # a dropdown showing this many choices before typing is search-as-you-type
MAX_FILL_PASSES = 3
_KEEP_HIDDEN_WIDGETS = {"radio", "checkboxes", "buttons"}  # styled inputs are often hidden behind their labels


def _enrich(session, fields: list) -> list:
    """Live facts a saved page can't give: the choices of dropdowns that load them when opened (a long
    list means search-as-you-type), and which fields the page currently hides. Sessions without the live
    helpers (tests, older fakes) leave the fields unchanged."""
    read = getattr(session, "field_options", None)
    shown_of = getattr(session, "visible_refs", None)
    shown = shown_of([f.ref for f in fields]) if shown_of else None
    out = []
    for f in fields:
        if (shown is not None and f.ref not in shown and f.kind not in ("file", "checkbox")
                and f.widget not in _KEEP_HIDDEN_WIDGETS):
            continue  # hidden until another answer reveals it; a later pass picks it up
        if read and f.widget == "combobox" and f.kind in ("select", "multiselect") and not f.options:
            choices = read(f.ref)
            if len(choices) >= SEARCH_THRESHOLD:
                f = f.model_copy(update={"kind": "text", "widget": "search", "options": []})
            elif choices:
                f = f.model_copy(update={"options": choices})
        out.append(f)
    return out


def _fill_passes(session, adapter, form: Form, res: Resolution, api, more: Callable[[list], Resolution],
                 filled: dict) -> Form:
    """Fill what's resolved, read the page again, and repeat for fields the answers revealed (a race
    question after "Hispanic/Latino: No", a signature after a disability answer). `filled` remembers what
    was entered so nothing is entered twice. Returns the form with every field seen."""
    for n in range(MAX_FILL_PASSES):
        todo = {k: v for k, v in res.values.items() if filled.get(k) != v.value}
        if todo:
            session.run_actions(adapter.plan(form, todo))
            filled.update({k: v.value for k, v in todo.items()})
        reread = getattr(session, "page_html", None)
        if reread is None or n == MAX_FILL_PASSES - 1:
            break
        try:
            fresh = adapter.read_form(reread(), api)
        except Exception as e:  # noqa: BLE001 - the form as read so far still stands
            log.warning("re-reading the form failed: %s", e)
            break
        known = {f.key for f in form.fields}
        new = _enrich(session, [f for f in fresh.fields if f.key not in known])
        if not new:
            break
        form = Form(ats=form.ats, fields=form.fields + new, challenge=form.challenge)
        extra = more(new)
        res.values.update(extra.values)
        res.gaps += extra.gaps
        res.blockers += extra.blockers
    return form


def _decide_and_act(d, job, adapter, session, form: Form, pdf: Path, r: ApplyReport, api=None) -> None:
    cover = cover_letter_provider(d.profile, job, d.drafter, Path(job.out_dir),
                                  guidance=skills.for_prefs(d.prefs, "cover_letter"))
    draft_guidance = skills.for_prefs(d.prefs, "answers")
    answers = load_answers(d.answers_path)

    def resolve_fields(fields: list) -> Resolution:
        return resolve(Form(ats=form.ats, fields=fields), job=job, profile=d.profile, answers=answers,
                       job_answers=d.jobs.job_answers(job.id), pdf=pdf, picker=d.picker, drafter=d.drafter,
                       cover_letter=cover, draft_guidance=draft_guidance)

    stored = None
    if job.state == "approved" and job.fill:
        fill = json.loads(job.fill)
        stored = (fill.get("signature"), {k: Resolved(value=v["value"], source=v["source"])
                                          for k, v in fill["values"].items()})

    def from_stored(fields: list) -> Resolution:
        return Resolution(values={f.key: stored[1][f.key] for f in fields if f.key in stored[1]})

    def gate(form_, res_, approved_):
        return decide(form_, res_, mode=d.prefs.apply_mode, approved=approved_,
                      submitted_today=d.jobs.submissions_since(_local_midnight_utc(d.now)),
                      company_open=d.jobs.open_count(job.company), already_applied=d.jobs.has_application(job.id),
                      daily_cap=d.prefs.daily_submit_cap, company_cap=d.prefs.per_company_open_cap)

    res = from_stored(form.fields) if stored else resolve_fields(form.fields)
    # Challenges, caps and a past submission are known before anything is typed: no point filling those forms.
    # A field the agent can't fill still gets everything else filled, so the owner finishes a prefilled form.
    early = gate(form, res, stored is not None)
    field_only = early.action == "apply_yourself" and not form.challenge and not d.jobs.has_application(job.id)
    if early.action in ("apply_yourself", "deferred") and not field_only:
        return _route(d, job, form, res, early, pdf, r)

    out = Path(job.out_dir)
    filled = out / "filled.png"
    entered: dict = {}
    try:
        form = _fill_passes(session, adapter, form, res, api, from_stored if stored else resolve_fields, entered)
        approved = stored is not None and stored[0] == form.signature()
        if stored is not None and not approved:  # the form changed since it was approved: start over
            res = resolve_fields(form.fields)
            form = _fill_passes(session, adapter, form, res, api, resolve_fields, entered)
        decision = gate(form, res, approved)
        if decision.action in ("awaiting_approval", "submit"):
            session.screenshot(filled)
    except Exception as e:  # noqa: BLE001 - a missing option, a timeout: retry, then hand it to the owner
        attempts = job.attempts + 1
        why = f"{type(e).__name__}: {e}"[:300]
        if attempts >= MAX_READ_ATTEMPTS:
            return _apply_yourself(d, job, f"couldn't fill the form: {why}", pdf, _answer_lines(form, res.values), r,
                                   fill=_fill_json(form, res) if res.values else "")
        d.jobs.set_state(job.id, job.state, f"couldn't fill: {why}", attempts=attempts)
        return
    if decision.action not in ("awaiting_approval", "submit"):
        return _route(d, job, form, res, decision, pdf, r)
    lines = _answer_lines(form, res.values)
    fill_json = _fill_json(form, res)
    _finish(d, job, adapter, session, form, res, decision, pdf, r, lines, fill_json, out, filled)


def _route(d, job, form: Form, res: Resolution, decision, pdf: Path, r: ApplyReport) -> None:
    """The outcomes that don't submit now: apply yourself, deferred by a cap, or questions for the owner."""
    reason = "; ".join(decision.reasons)
    if decision.action == "apply_yourself":
        return _apply_yourself(d, job, reason, pdf, _answer_lines(form, res.values), r,
                               fill=_fill_json(form, res) if res.values else "")
    if decision.action == "deferred":
        d.jobs.set_state(job.id, job.state, reason)
        r.deferred += 1
        return
    return _ask(d, job, res, r, fill=_fill_json(form, res))


def _finish(d, job, adapter, session, form, res, decision, pdf, r, lines, fill_json, out: Path, filled: Path) -> None:
    current = d.jobs.get(job.id)  # filling takes a while: the owner may have added this job meanwhile
    if current is None or d.jobs.hand_held(current):
        return
    if decision.action == "awaiting_approval":
        d.jobs.set_state(job.id, "awaiting_approval", "", fill=fill_json, attempts=0)
        r.awaiting += 1
        return _photo(d, filled, f"Ready to submit · {_header(job)}", lines, approval_buttons(d.jobs.get(job.id)))

    # submit: persisted first, so a crash from here on can only ever end in submit_failed. Compare-and-set:
    # if the owner changed the job meanwhile (marked it applied, skipped it), nothing is submitted.
    if not d.jobs.transition(job.id, job.state, "submitting", "", fill=fill_json):
        return
    try:
        ok, challenge = session.submit(adapter)
    except Exception as e:  # noqa: BLE001
        ok, challenge = False, None
        d.jobs.set_state(job.id, "submit_failed", f"{type(e).__name__}: {e}"[:500])
        r.failed += 1
        _send(d, "send_text", f"Submit failed · {_header(job)}\n{e}\nPlease check whether it went through: {job.url}")
        return
    if ok:
        done = out / "submitted.png"
        record_submitted(d.jobs, job, pdf=pdf, fill_json=fill_json, filled=filled, mode=d.prefs.apply_mode,
                         at=d.now, reason="confirmation seen")
        r.submitted += 1
        sent = [f"• {f.label}: {res.values[f.key].value}" for f in form.fields
                if f.key in res.values and f.kind == "textarea"]
        try:
            session.screenshot(done)
        except Exception as e:  # noqa: BLE001 - recorded already; just no picture
            log.warning("no confirmation screenshot for job %s: %s", job.id, e)
            return _send(d, "send_text", "\n".join([f"Submitted · {_header(job)}", *sent])[:4000])
        return _photo(d, done, f"Submitted · {_header(job)}", sent)
    after = out / "after_submit.png"  # what the page showed instead of a confirmation (errors, a challenge)
    try:
        session.screenshot(after)
    except Exception as e:  # noqa: BLE001
        log.warning("no after-submit screenshot for job %s: %s", job.id, e)
        after = filled
    if challenge == "captcha":
        # Only a person may solve it: the job waits, filled answers kept, until the owner opens it in a
        # visible window on this PC (`optapply solve`), solves it there and submits.
        d.jobs.set_state(job.id, "awaiting_captcha", "a captcha appeared at submit: solve it in a window on your PC",
                         fill=fill_json)
        r.captcha += 1
        return _photo(d, after, f"Solve the captcha · {_header(job)}",
                      ["Open the dashboard on your PC and press \"Open on PC\": the form opens filled in a "
                       "browser window there. Solve the captcha and press Submit yourself."])
    if challenge == "verification code" and hasattr(session, "enter_code"):
        # An emailed code proves the owner's address: the owner supplies it and we finish the submission.
        d.jobs.set_state(job.id, "awaiting_code", "enter the code the site emailed you")
        notifier = d.urgent or d.notifier
        if notifier is not None:
            if d.inbox_watch:
                text = (f"optapply · {job.company} emailed you a verification code — checking your inbox for it. "
                        f"If it isn't found, enter it on the dashboard within 10 minutes.")
            else:
                text = (f"optapply · {job.company} emailed you a verification code — enter it on the "
                        f"dashboard within 10 minutes to finish this application.")
            try:
                notifier.send_text(text)
            except Exception as e:  # noqa: BLE001
                log.warning("could not send the code alert: %s", e)
        code = d.code_wait(job.id)
        if not code:
            return _apply_yourself(d, job, "verification code not entered in time", pdf, lines, r, fill=fill_json)
        if d.jobs.hand_held(d.jobs.get(job.id)):
            return _apply_yourself(d, job, "you added this job yourself: finish it on the site", pdf, lines, r,
                                   fill=fill_json)
        d.jobs.set_state(job.id, "submitting", "code entered", fill=fill_json)
        try:
            ok, challenge = session.enter_code(code)
        except Exception as e:  # noqa: BLE001
            ok, challenge = False, None
            log.warning("entering the code failed for job %s: %s", job.id, e)
        if ok:
            done = out / "submitted.png"
            d.jobs.record_application(job.id, pdf=pdf, answers_json=fill_json, filled_png=str(filled),
                                      submitted_png="", mode=d.prefs.apply_mode, at=d.now.isoformat())
            d.jobs.set_state(job.id, "submitted", "confirmation seen after code")
            r.submitted += 1
            try:
                session.screenshot(done)
                _photo(d, done, f"Submitted · {_header(job)}", [])
            except Exception as e:  # noqa: BLE001
                log.warning("no confirmation screenshot for job %s: %s", job.id, e)
            return
        after_code = out / "after_code.png"
        try:
            session.screenshot(after_code)
        except Exception as e:  # noqa: BLE001
            log.warning("no after-code screenshot for job %s: %s", job.id, e)
        d.jobs.set_state(job.id, "submit_failed", "code entered but no confirmation seen")
        r.failed += 1
        return
    if challenge:
        return _apply_yourself(d, job, f"challenge at submit: {challenge}", pdf, lines, r, fill=fill_json)
    d.jobs.set_state(job.id, "submit_failed", "no confirmation seen")
    r.failed += 1
    _send(d, "send_text", f"Submit not confirmed · {_header(job)}\nPlease check whether it went through: {job.url}")
    _send(d, "send_photo", after, f"After submit · {_header(job)}")


def _ask(d: ApplyDeps, job: Job, res: Resolution, r: ApplyReport, fill: str = "") -> None:
    """Ask the owner for each gap. The fill is kept, so the owner can instead finish the form on the PC."""
    # Questions this form no longer needs (a newer reading answers them) must not hold the job
    d.fieldqs.retire_open(job.id, keep={g.field.key for g in res.gaps})
    existing = {q.field_key: q for q in d.fieldqs.for_job(job.id)}
    to_send = []
    for gap in res.gaps:
        q = existing.get(gap.field.key)
        if q is not None and q.status == "answered":  # its answer no longer fits this form: ask again
            d.fieldqs.reask(job.id, gap.field.key)
            q = None
        if q is None:
            q = d.fieldqs.create(job.id, gap)
        if q is not None and q.message_id is None:
            to_send.append(q)
    d.jobs.set_state(job.id, "needs_answers", f"{len(res.gaps)} answers needed", attempts=0,
                     **({"fill": fill} if fill else {}))
    r.needs_answers += 1
    if to_send:
        _send(d, "send_text", f"{_header(job)} needs {len(res.gaps)} answer(s) before submitting:")
    for q in to_send:
        message_id = _send(d, "send_field_question", q, job)
        if message_id is not None:
            d.fieldqs.mark_sent(q.id, message_id, d.now)
