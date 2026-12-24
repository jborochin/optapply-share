"""State-changing actions shared by every channel (Telegram, the dashboard).

Each returns what happened; the caller turns that into a Telegram reply or an HTML fragment. Rules
that must hold everywhere live here: answers are saved before a question closes, the first answer
wins, a job is released (and an apply run started) when its last question is answered, and an
approval counts only for the exact filled form it was shown with.
"""
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from optapply.apply.answers import forget, learn, wording_key
from optapply.apply.fieldq import FieldQuestion, FieldQuestionStore
from optapply.apply.resolve import CHOICE_SEP, choice_limit, job_answer_key, match_choices, match_option, show_choices
from optapply.tracker import JobStore


def fill_tag(fill: str) -> str:
    """8 hex characters identifying one filled form, carried by its Approve/Skip buttons."""
    return hashlib.sha256((fill or "").encode()).hexdigest()[:8]


def approval_buttons(job) -> list[list[tuple[str, str]]]:
    tag = fill_tag(job.fill)
    return [[("Approve & submit", f"ap:{job.id}:{job.nonce}:{tag}:y"), ("Skip", f"ap:{job.id}:{job.nonce}:{tag}:n")]]


@dataclass
class FieldResult:
    status: Literal["saved", "closed", "bad_option", "empty", "too_many"]
    value: str | None = None
    released: Literal["", "applying", "next_run"] = ""
    question: FieldQuestion | None = None
    company: str = ""


def answer_field(fieldqs: FieldQuestionStore, jobs: JobStore, answers_path: Path, qid: int, value: str,
                 launch_apply: Callable[[], bool]) -> FieldResult:
    q = fieldqs.get(qid)
    if q is None or q.status != "open":
        return FieldResult("closed", question=q)
    value = value.strip()
    if not value:
        return FieldResult("empty", question=q)
    if q.options and q.kind == "multiselect":
        hits = match_choices(value, q.options)
        if hits is None:
            return FieldResult("bad_option", question=q)
        limit = choice_limit(q.label)
        if limit is not None and len(hits) > limit:
            return FieldResult("too_many", question=q)
        value = CHOICE_SEP.join(hits)
    elif q.options:
        hit = match_option(value, q.options)
        if hit is None:
            return FieldResult("bad_option", question=q)
        value = hit
    # Save the reusable answer first: if that fails the question stays open and can be answered again.
    if q.kind != "textarea":
        learn(answers_path, q.label, q.options, value, key=q.wording)
    jobs.set_job_answer(q.job_id, job_answer_key(q.field_key, q.wording), value)
    if not fieldqs.answer(q.id, value):
        # Another tap (or channel) closed it first: its answer wins everywhere, including what the form gets.
        winner = fieldqs.get(q.id)
        if winner is not None and winner.answer is not None:
            jobs.set_job_answer(q.job_id, job_answer_key(q.field_key, q.wording), winner.answer)
            if q.kind != "textarea" and winner.scope != "job":
                learn(answers_path, q.label, q.options, winner.answer, key=q.wording)
        return FieldResult("closed", question=winner)
    result = FieldResult("saved", value=value, question=fieldqs.get(q.id))
    job = jobs.get(q.job_id)
    if job is not None:
        result.company = job.company
        if job.state == "needs_answers" and not fieldqs.open_for_job(job.id) and not jobs.hand_held(job):
            jobs.set_state(job.id, "ready_auto", "answers complete")
            result.released = "applying" if launch_apply() else "next_run"
    return result


def keep_for_job_only(fieldqs: FieldQuestionStore, answers_path: Path, qid: int) -> bool:
    """Undo the reuse of an answered question's answer; it stays this job's answer."""
    q = fieldqs.get(qid)
    if q is None or q.status != "answered":
        return False
    forget(answers_path, q.wording, q.answer or "")
    fieldqs.set_scope(q.id, "job")
    return True


@dataclass
class EditResult:
    status: Literal["saved", "stale", "refused", "bad_option", "empty", "too_many"]
    label: str = ""
    value: str = ""


def edit_fill_answer(jobs: JobStore, answers_path: Path, job_id: int, tag: str, key: str, value: str,
                     reuse: bool) -> EditResult:
    """Retype one answer of a form waiting for approval. The stored fill is what Submit types in, so the
    edit is what gets sent; it's also kept as this job's answer (and, with `reuse`, for future forms)."""
    job = jobs.get(job_id)
    if job is None or job.state != "awaiting_approval":
        return EditResult("refused")
    if tag != fill_tag(job.fill):  # the page showed an older fill
        return EditResult("stale")
    fill = json.loads(job.fill)
    v = (fill.get("values") or {}).get(key)
    if not isinstance(v, dict) or v.get("source") == "standard":
        return EditResult("refused")
    label, kind, options = v.get("label") or key, v.get("kind") or "text", v.get("options") or []
    value = value.strip()
    if not value:
        return EditResult("empty", label)
    new: str | list[str] = value
    if options and kind == "multiselect":
        hits = match_choices(value, options)
        if hits is None:
            return EditResult("bad_option", label)
        limit = choice_limit(label)
        if limit is not None and len(hits) > limit:
            return EditResult("too_many", label)
        new, value = hits, CHOICE_SEP.join(hits)
    elif options:
        hit = match_option(value, options)
        if hit is None:
            return EditResult("bad_option", label)
        new = value = hit
    fill["values"][key] = {**v, "value": new, "source": "job", "edited": True}
    if not jobs.transition(job_id, "awaiting_approval", "awaiting_approval", "you edited an answer",
                           fill=json.dumps(fill)):
        return EditResult("stale")
    wording = wording_key(label, options)
    jobs.set_job_answer(job_id, job_answer_key(key, wording), value)
    if reuse and kind != "textarea":
        learn(answers_path, label, options, value, key=wording)
    return EditResult("saved", label, show_choices(value))


@dataclass
class ApprovalResult:
    status: Literal["approved", "skipped", "stale", "refused"]
    launched: bool = False
    company: str = ""


def decide_approval(jobs: JobStore, job_id: int, tag: str, approve: bool,
                    launch_apply: Callable[[], bool]) -> ApprovalResult:
    job = jobs.get(job_id)
    if job is None or job.state != "awaiting_approval" or (approve and jobs.hand_held(job)):
        return ApprovalResult("refused")
    if tag != fill_tag(job.fill):  # shown with an older filled form of this job
        return ApprovalResult("stale", company=job.company)
    if not approve:
        jobs.set_state(job.id, "skipped", "skipped by owner")
        return ApprovalResult("skipped", company=job.company)
    jobs.set_state(job.id, "approved", "approved by owner", fill=job.fill)
    return ApprovalResult("approved", launched=launch_apply(), company=job.company)
