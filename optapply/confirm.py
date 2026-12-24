"""Connect technology questions, the notifier and the owner's answers file."""
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from optapply import paths, sheet
from optapply.notify import (Approval, Command, FieldPick, FieldReply, FieldScope, JobAction, JobOpen, JobStatus,
                             Notifier)
from optapply.notify.telegram import NotifyError
from optapply.profile.answers import record_answer
from optapply.profile.models import Experience, MasterProfile
from optapply.questions import QuestionStore, TechQuestion
from optapply.tailor.tailor import QuestionDraft
from optapply.tracker import Job, JobStore

READY_STATES = {"ready_manual", "ready_auto"}

log = logging.getLogger(__name__)


def entry_name(p: MasterProfile, entry_id: str) -> str:
    try:
        entry = p.entry(entry_id)
    except KeyError:
        return entry_id
    return entry.company if isinstance(entry, Experience) else entry.name


def send_due(store: QuestionStore, notifier: Notifier | None, p: MasterProfile, now: datetime) -> int:
    """Send questions never sent, or unanswered for 24h. Failures leave them due for next time."""
    if notifier is None:
        return 0
    sent = 0
    for q in store.due(now):
        try:
            message_id = notifier.send_question(q, entry_name(p, q.entry_id))
        except NotifyError as e:
            log.warning("could not send question %s: %s", q.id, e)
            continue
        store.mark_sent(q.id, message_id, now)
        sent += 1
    return sent


def queue_questions(drafts: list[QuestionDraft], company: str, title: str, store: QuestionStore,
                    notifier: Notifier | None, p: MasterProfile, now: datetime) -> list[TechQuestion]:
    created = [q for d in drafts if (q := store.create(d, company, title)) is not None]
    send_due(store, notifier, p, now)
    return created


def _apply_job_action(action: JobAction, jobs: JobStore | None, notifier: Notifier,
                      job_report: Callable[[Job, bool], None] | None) -> None:
    job = jobs.get(action.job_id) if jobs else None
    if job is None or action.nonce != job.nonce:
        return
    text = ""
    if job.state in READY_STATES:
        new_state = "applied" if action.applied else "skipped"
        jobs.set_state(job.id, new_state, "telegram")
        if action.applied:
            sheet.sync_in_background(jobs)
        text = "Marked applied" if action.applied else "Skipped"
        if job_report:
            job_report(job, action.applied)
    try:
        notifier.ack(action.callback_id, text)
    except NotifyError as e:
        log.warning("could not acknowledge tap on job %s: %s", job.id, e)


def answer_tech(store: QuestionStore, qid: int, confirmed: bool, answers_path: Path | None = None) -> bool:
    """Record a yes/no on a technology question. True if this call closed it; the first answer wins.

    The answer is saved before the question is closed: if saving raises, the question stays open.
    """
    q = store.get(qid)
    if q is None or q.status != "open":
        return False
    record_answer(q.entry_id, q.term, confirmed, answers_path)
    if store.close(q.id, confirmed):
        return True
    # answered concurrently elsewhere: restore the first answer in the answers file
    first = store.get(q.id).status == "confirmed"
    try:
        record_answer(q.entry_id, q.term, first, answers_path)
    except Exception as e:  # noqa: BLE001
        log.warning("could not restore answer for question %s: %s", q.id, e)
    return False


def apply_answers(store: QuestionStore, notifier: Notifier, answers_path: Path | None = None,
                  timeout: int = 0, report: Callable[[TechQuestion, bool], None] | None = None,
                  jobs: JobStore | None = None, job_report: Callable[[Job, bool], None] | None = None,
                  bot=None, review=None) -> int:
    """Record the owner's taps. The first answer to a question wins; later taps change nothing.

    A tap counts only if it carries the question's nonce, so buttons from a wiped database or a forged
    message can't answer a different question. The answer is saved before the question is closed: if
    saving fails, the question stays open and is asked again later.
    """
    applied = 0
    for answer in notifier.poll(timeout=timeout):
        if isinstance(answer, JobAction):
            _apply_job_action(answer, jobs, notifier, job_report)
            continue
        if isinstance(answer, (FieldPick, FieldReply, FieldScope, Approval)):
            if review is not None:  # form questions and approvals (optapply.apply.review.Review)
                review.handle(answer)
            continue
        if isinstance(answer, (Command, JobOpen, JobStatus)):
            if bot is not None:  # phone commands and job buttons (optapply.bot.Bot)
                bot.handle(answer)
            continue
        q = store.get(answer.question_id)
        if q is None or not q.nonce or answer.nonce != q.nonce:
            continue
        try:
            closed_now = answer_tech(store, q.id, answer.confirmed, answers_path)
        except Exception as e:  # noqa: BLE001 - one bad answer must not stop the others
            log.warning("could not save answer for question %s: %s", q.id, e)
            continue
        confirmed = store.get(q.id).status == "confirmed"
        if closed_now:
            applied += 1
            if report:
                report(q, confirmed)
        try:
            notifier.mark_answered(q, confirmed, answer.callback_id)
        except NotifyError as e:
            log.warning("could not update Telegram message for question %s: %s", q.id, e)
    return applied
