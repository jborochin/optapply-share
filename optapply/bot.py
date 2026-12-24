"""Telegram bot commands: browse jobs, get resumes, change status and start runs from the phone."""
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from optapply.confirm import entry_name
from optapply.notify import Button, Command, JobOpen, JobStatus, Notifier
from optapply.profile.models import load_master
from optapply.questions import QuestionStore
from optapply import sheet
from optapply.tracker import Job, JobStore

log = logging.getLogger(__name__)

LIST_LIMIT = 20
READY = {"ready_manual", "ready_auto"}
PHONE_STATUSES = ("applied", "interview", "rejected", "offer", "skipped")
CHANGEABLE_FROM = {"ready_manual", "ready_auto", "no_description", "applied", "interview", "skipped", "rejected",
                   "offer", "apply_yourself", "submitted", "submit_failed", "needs_answers", "awaiting_approval",
                   "awaiting_captcha", "solving", "tailor_failed"}
HELP = """optapply commands:
/today – what the last run found
/jobs – jobs ready to apply to, best first
/linkonly – link-only jobs (Workday etc.) to apply to yourself
/job <id> – job details, tailored resume PDF and status buttons
/status – counts, last run, open questions
/questions – re-send unanswered technology questions
/run – start a run now
/apply – apply to queued jobs now
/review – re-send form questions and filled forms waiting for approval
/mode – apply mode (dry run or live) and today's submissions"""


def _load_prefs():
    from optapply.discovery.prefs import load_preferences

    return load_preferences()


def job_line(job: Job) -> str:
    where = job.locations[0] if job.locations else "location n/a"
    score = "-" if job.score is None else job.score
    return f"#{job.id} · {score} · {job.company_label} — {job.title_label} ({where})"


def job_card(job: Job) -> str:
    lines = [f"#{job.id} {job.company_label} — {job.title_label}", "; ".join(job.locations) or "location n/a"]
    if job.score is not None:
        lines.append(f"Score {job.score}: {job.score_reason}")
    lines += [f"State: {job.state}", *([job.url] if job.url else [])]
    return "\n".join(lines)


def status_buttons(job: Job) -> list[list[Button]]:
    def b(label: str, status: str) -> Button:
        return label, f"js:{job.id}:{job.nonce}:{status}"

    return [[b("Applied", "applied"), b("Interview", "interview"), b("Rejected", "rejected")],
            [b("Offer", "offer"), b("Skip", "skipped")]]


TEXT_BUDGET = 3800  # Telegram allows 4096 characters per message; leave room for the header


def _bounded(jobs: list[Job], with_url: bool) -> tuple[list[Job], list[str]]:
    """As many jobs as fit in one message: each entry is a job line, plus its URL when asked."""
    shown, lines, size = [], [], 0
    for job in jobs:
        entry = f"{job_line(job)}\n{job.url}" if with_url else job_line(job)
        if size + len(entry) + 1 > TEXT_BUDGET:
            break
        shown.append(job)
        lines.append(entry)
        size += len(entry) + 1
    return shown, lines


def _count(shown: int, total: int) -> str:
    return f"{total}" if shown == total else f"showing {shown} of {total}"


def _open_buttons(jobs: list[Job]) -> list[list[Button]]:
    return [[(f"Open #{j.id}", f"jo:{j.id}:{j.nonce}")] for j in jobs]


def _last_run_line(raw: str | None) -> str:
    if not raw:
        return "No run recorded yet."
    run = json.loads(raw)
    at = run.get("at", "?")[:16].replace("T", " ")
    if run.get("ok"):
        return f"Last run {at} UTC: {run.get('summary', '')}"
    return f"Last run {at} UTC failed: {run.get('error', 'unknown error')}"


class Bot:
    def __init__(self, jobs: JobStore, questions: QuestionStore, notifier: Notifier, profile_loader=load_master,
                 launch_run: Callable[[], bool] | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 trace: Callable[[str], None] | None = None, launch_apply: Callable[[], bool] | None = None,
                 fieldqs=None, prefs_loader=None):
        self.jobs, self.questions, self.notifier = jobs, questions, notifier
        self.profile_loader, self.launch_run, self.now = profile_loader, launch_run, now
        self.trace, self.launch_apply, self.fieldqs = trace, launch_apply, fieldqs
        self.prefs_loader = prefs_loader or _load_prefs

    def handle(self, update: Command | JobOpen | JobStatus) -> None:
        """Answer one update. Never raises: the listen loop must keep running."""
        what = f"/{update.name}" if isinstance(update, Command) else f"button for job #{update.job_id}"
        try:
            if isinstance(update, Command):
                self._command(update)
            elif isinstance(update, JobOpen):
                self._open(update)
            elif isinstance(update, JobStatus):
                self._status(update)
            if self.trace:
                self.trace(f"replied to {what}")
        except Exception as e:  # noqa: BLE001
            log.exception("bot update failed")
            if self.trace:
                self.trace(f"failed to answer {what}: {type(e).__name__}: {e}")
            try:
                self.notifier.send_text(f"Something went wrong: {type(e).__name__}")
            except Exception:  # noqa: BLE001
                pass

    # --- commands --------------------------------------------------------------------------

    def _command(self, cmd: Command) -> None:
        handler = {
            "jobs": self._jobs, "linkonly": self._linkonly, "today": self._today, "job": self._job,
            "status": self._show_status, "questions": self._questions, "run": self._run,
            "apply": self._apply, "review": self._review, "mode": self._mode,
        }.get(cmd.name)
        if handler is None:
            self.notifier.send_text(HELP)
        else:
            handler(cmd.arg)

    def _jobs(self, _arg: str) -> None:
        total = sum(self.jobs.counts().get(s, 0) for s in READY)
        shown, lines = _bounded(self.jobs.recent(READY, LIST_LIMIT, order_by_score=True), with_url=False)
        if not shown:
            self.notifier.send_text("No jobs ready yet.")
            return
        text = f"Ready to apply ({_count(len(shown), total)}):\n" + "\n".join(lines)
        self.notifier.send_text(text, _open_buttons(shown))

    def _linkonly(self, _arg: str) -> None:
        total = self.jobs.counts().get("no_description", 0)
        jobs = self.jobs.recent({"no_description"}, LIST_LIMIT, order_by_score=False)
        shown, lines = _bounded(jobs, with_url=True)
        if not shown:
            self.notifier.send_text("No link-only jobs.")
            return
        text = f"Apply to these yourself ({_count(len(shown), total)}):\n" + "\n".join(lines)
        self.notifier.send_text(text, _open_buttons(shown))

    def _today(self, _arg: str) -> None:
        since = (self.now() - timedelta(hours=24)).isoformat()
        all_fresh = self.jobs.ready_since(since)
        fresh, fresh_lines = _bounded(all_fresh[:LIST_LIMIT], with_url=False)
        lines = [_last_run_line(self.questions.get_value("last_run"))]
        if fresh:
            lines += [f"New in the last 24 h ({_count(len(fresh), len(all_fresh))}):", *fresh_lines]
        else:
            lines.append("Nothing new in the last 24 h.")
        self.notifier.send_text("\n".join(lines), _open_buttons(fresh) or None)

    def _job(self, arg: str) -> None:
        if not arg.strip().isdigit():
            self.notifier.send_text("Usage: /job <id>")
            return
        job = self.jobs.get(int(arg.strip()))
        if job is None:
            self.notifier.send_text(f"No job #{arg.strip()}")
            return
        self._send_card(job)

    def _send_card(self, job: Job) -> None:
        self.notifier.send_text(job_card(job), status_buttons(job))
        pdfs = sorted(Path(job.out_dir).glob("*.pdf")) if job.out_dir and Path(job.out_dir).is_dir() else []
        if pdfs:
            try:
                self.notifier.send_document(pdfs[0], f"Tailored resume for {job.company}")
            except Exception as e:  # noqa: BLE001
                self.notifier.send_text(f"Couldn't send the PDF: {e}")

    def _show_status(self, _arg: str) -> None:
        counts = self.jobs.counts()
        lines = [f"{state}: {n}" for state, n in sorted(counts.items())] or ["No jobs tracked yet."]
        lines += ["", _last_run_line(self.questions.get_value("last_run")),
                  f"Open questions: {len(self.questions.open_questions())}"]
        self.notifier.send_text("\n".join(lines))

    def _questions(self, _arg: str) -> None:
        open_qs = self.questions.open_questions()
        if not open_qs:
            self.notifier.send_text("No open questions.")
            return
        profile = self.profile_loader()
        for q in open_qs:
            message_id = self.notifier.send_question(q, entry_name(profile, q.entry_id))
            self.questions.mark_sent(q.id, message_id, self.now())

    def _run(self, _arg: str) -> None:
        if self.launch_run is None:
            self.notifier.send_text("Runs can't be started from here.")
        elif self.launch_run():
            self.notifier.send_text("Run started — you'll get the digest when it finishes.")
        else:
            self.notifier.send_text("A run is already in progress.")

    def _apply(self, _arg: str) -> None:
        if self.launch_apply is None:
            self.notifier.send_text("Apply runs can't be started from here.")
        elif self.launch_apply():
            self.notifier.send_text("Apply run started.")
        else:
            self.notifier.send_text("A run is already in progress.")

    def _review(self, _arg: str) -> None:
        sent = 0
        if self.fieldqs is not None:
            for q in self.fieldqs.open_questions():
                job = self.jobs.get(q.job_id)
                if job is None or job.state != "needs_answers":
                    continue
                self.fieldqs.mark_sent(q.id, self.notifier.send_field_question(q, job), self.now())
                sent += 1
        for job in self.jobs.by_state("awaiting_approval", order_by_score=True):
            shot = Path(job.out_dir or "") / "filled.png"
            if not job.out_dir or not shot.exists():
                continue
            from optapply.apply.review import approval_buttons

            self.notifier.send_photo(shot, f"Ready to submit · {job.company} — {job.title}", approval_buttons(job))
            sent += 1
        if not sent:
            self.notifier.send_text("Nothing waiting for you.")

    def _mode(self, _arg: str) -> None:
        prefs = self.prefs_loader()
        local = self.now().astimezone()
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
        today = self.jobs.submissions_since(midnight)
        self.notifier.send_text(f"Apply mode: {prefs.apply_mode} (submitted today: {today} of "
                                f"{prefs.daily_submit_cap}). Change it in profile/preferences.yaml.")

    # --- buttons ---------------------------------------------------------------------------

    def _open(self, tap: JobOpen) -> None:
        job = self.jobs.get(tap.job_id)
        self.notifier.ack(tap.callback_id)
        if job is not None and job.nonce == tap.nonce:
            self._send_card(job)

    def _status(self, tap: JobStatus) -> None:
        job = self.jobs.get(tap.job_id)
        if job is None or job.nonce != tap.nonce or job.state not in CHANGEABLE_FROM or tap.status not in PHONE_STATUSES:
            self.notifier.ack(tap.callback_id, "Can't change this job")
            return
        self.jobs.set_state(job.id, tap.status, "telegram")
        if tap.status == "applied":
            sheet.sync_in_background(self.jobs)
        self.notifier.ack(tap.callback_id, f"Marked {tap.status}")
