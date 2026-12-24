"""The owner's answers to form questions and their approvals, arriving from Telegram.

Answers are reused by default (saved to answers.yaml `learned` under the question's wording); a tap on
[Only this job] keeps an answer for its job alone. Typed answers to textareas are always per job.
When a job's last question is answered it goes back to `ready_auto` and an apply run is started.
"""
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from optapply.apply.fieldq import FieldQuestion, FieldQuestionStore
from optapply.apply.actions import (answer_field, approval_buttons, decide_approval, fill_tag,  # noqa: F401
                                    keep_for_job_only)
from optapply.apply.resolve import choice_limit, show_choices
from optapply.notify import Approval, FieldPick, FieldReply, FieldScope, Notifier
from optapply.tracker import JobStore

log = logging.getLogger(__name__)

CLOSED = "This question is closed"


NO_MATCH = "That reply doesn't match an open question."


class Review:
    def __init__(self, fieldqs: FieldQuestionStore, jobs: JobStore, notifier: Notifier, answers_path: Path,
                 launch_apply: Callable[[], bool], trace: Callable[[str], None] | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.fieldqs, self.jobs, self.notifier, self.answers_path = fieldqs, jobs, notifier, answers_path
        self.launch_apply, self.trace, self.now = launch_apply, trace, now

    def _trace(self, line: str) -> None:
        if self.trace:
            self.trace(line)

    def handle(self, update) -> None:
        """Act on one update. Never raises: the listen loop must keep running."""
        try:
            if isinstance(update, FieldPick):
                self._pick(update)
            elif isinstance(update, FieldReply):
                self._reply(update)
            elif isinstance(update, FieldScope):
                self._scope(update)
            elif isinstance(update, Approval):
                self._approval(update)
        except Exception as e:  # noqa: BLE001
            log.exception("review update failed")
            self._trace(f"failed to handle {type(update).__name__}: {type(e).__name__}: {e}")
            try:
                self.notifier.send_text(f"Something went wrong: {type(e).__name__}")
            except Exception:  # noqa: BLE001
                pass

    def _pick(self, tap: FieldPick) -> None:
        q = self.fieldqs.get(tap.question_id)
        if q is None or q.nonce != tap.nonce or q.status != "open" or not 0 <= tap.option_index < len(q.options):
            self.notifier.ack(tap.callback_id, CLOSED)
            return
        self.notifier.ack(tap.callback_id, "Saved")
        self._record(q, q.options[tap.option_index])

    def _reply(self, reply: FieldReply) -> None:
        q = self.fieldqs.by_message(reply.reply_to)
        if q is None:
            self.notifier.send_text(NO_MATCH)
            return
        self._record(q, reply.text)

    def _record(self, q: FieldQuestion, value: str) -> None:
        r = answer_field(self.fieldqs, self.jobs, self.answers_path, q.id, value, self.launch_apply)
        if r.status == "closed":
            self.notifier.send_text(NO_MATCH)
            return
        if r.status == "bad_option":
            self.notifier.send_text("Please pick one of: " + ", ".join(q.options))
            return
        if r.status == "empty":
            self.notifier.send_text("An empty answer doesn't count — reply with your answer.")
            return
        if r.status == "too_many":
            self.notifier.send_text(f"Pick at most {choice_limit(q.label)} — reply again.")
            return
        if q.kind == "textarea":
            self.notifier.send_text(f"Saved for this job: '{q.label}'")
        else:
            self.notifier.send_text(f"Saved: '{q.label}' → {show_choices(r.value)}", [[("Only this job", f"fs:{q.id}:{q.nonce}")]])
        self._trace(f"answered question {q.id} for job #{q.job_id}")
        if r.released == "applying":
            self.notifier.send_text(f"All answers in — applying to {r.company} now.")
        elif r.released == "next_run":
            self.notifier.send_text(f"All answers in for {r.company} — it will be applied in the next run.")

    def _scope(self, tap: FieldScope) -> None:
        q = self.fieldqs.get(tap.question_id)
        if q is None or q.nonce != tap.nonce or not keep_for_job_only(self.fieldqs, self.answers_path, q.id):
            self.notifier.ack(tap.callback_id, CLOSED)
            return
        self.notifier.ack(tap.callback_id, "Kept for this job only")

    def _approval(self, tap: Approval) -> None:
        job = self.jobs.get(tap.job_id)
        if job is None or job.nonce != tap.nonce:
            self.notifier.ack(tap.callback_id, "Can't change this job")
            return
        r = decide_approval(self.jobs, job.id, tap.fill_tag, tap.approve, self.launch_apply)
        if r.status == "refused":
            self.notifier.ack(tap.callback_id, "Can't change this job")
        elif r.status == "stale":
            self.notifier.ack(tap.callback_id, "This form changed — use the newest screenshot")
        elif r.status == "skipped":
            self.notifier.ack(tap.callback_id, "Skipped")
        else:
            self.notifier.ack(tap.callback_id, "Submitting…")
            if not r.launched:
                self.notifier.send_text(f"Approved {job.company} — a run is in progress, it will be submitted next.")
    def resend_due(self) -> int:
        """Re-send form questions unanswered for 24 h (or never delivered)."""
        sent = 0
        for q in self.fieldqs.due(self.now()):
            job = self.jobs.get(q.job_id)
            if job is None or job.state != "needs_answers":
                continue
            try:
                message_id = self.notifier.send_field_question(q, job)
            except Exception as e:  # noqa: BLE001 - try again next cycle
                log.warning("could not re-send form question %s: %s", q.id, e)
                continue
            self.fieldqs.mark_sent(q.id, message_id, self.now())
            sent += 1
        return sent
