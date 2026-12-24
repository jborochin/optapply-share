"""optapply command line."""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import typer

from optapply import paths, sheet, skills
from optapply.confirm import apply_answers, entry_name, queue_questions, send_due
from optapply.job import JobPosting
from optapply.notify import Notifier
from optapply.notify.telegram import NotifyError, TelegramNotifier, find_chats
from optapply.discovery.describe import Fetcher
from optapply.discovery.prefs import load_preferences
from optapply.discovery.score import WorkAuth, make_scorer_llm, work_authorization
from optapply.apply.answers import AnswersFileError, load_answers
from optapply.discovery.simplify import fetch_listings
from optapply.pipeline import Deps, run_pipeline, send_new_digest, slug
from optapply.bot import Bot
from optapply.runner import (ListenLock, RunLock, launch_add, launch_apply, launch_run, launch_scout, launch_solve,
                             run_in_progress)
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.review import Review
from optapply.tracker import JobStore
from optapply.questions import QuestionStore
from optapply.llm import DEFAULT_MODEL, LLMError, auth_expired, renew_login, StructuredLLM, make_structured_llm
from optapply.profile.models import load_master, profile_problems
from optapply.resume.compile import LatexError, resume_jobname
from optapply.resume.fit import FitError, fit_one_page
from optapply.resume.plan import baseline_plan
from optapply.tailor.tailor import TailorError, tailor as run_tailor

app = typer.Typer(no_args_is_help=True, help="Tailor resumes and apply to jobs.")
log = logging.getLogger(__name__)


def _load_dotenv(path: Path = paths.ROOT / ".env") -> None:
    """Read KEY=VALUE lines from .env without overriding variables already set."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def make_llm(model: str, effort: str) -> StructuredLLM:
    _load_dotenv()
    return make_structured_llm(model, effort)


def make_notifier() -> Notifier | None:
    _load_dotenv()
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return None
    return TelegramNotifier(token, int(chat), offsets=make_store())


def make_store() -> QuestionStore:
    return QuestionStore(paths.DB)


def make_jobs() -> JobStore:
    return JobStore(paths.DB)


def make_fetcher() -> Fetcher:
    import httpx

    from optapply.links import refuse_linkedin

    return Fetcher(httpx.Client(event_hooks={"request": [refuse_linkedin]}))


def make_scorer() -> StructuredLLM:
    _load_dotenv()
    return make_scorer_llm()


def make_work_auth() -> WorkAuth:
    """What answers.yaml says about work authorization. A broken file only costs the scorer that context: the
    apply stage reports it where it matters."""
    try:
        return work_authorization(load_answers(paths.ANSWERS))
    except AnswersFileError as e:
        log.warning("scoring without work authorization: %s", e)
        return WorkAuth()


def fetch_raw_listings(url: str) -> list[dict]:
    import httpx

    with httpx.Client() as client:
        return fetch_listings(client, url)


def _now() -> datetime:
    return datetime.now(timezone.utc)


CODE_WAIT_SECONDS = 600
# The site sends the code right after the submit click, shortly before the wait starts.
CODE_SENT_MARGIN = timedelta(minutes=2)


def make_inbox():
    """Read-only Gmail access once `optapply gmail-login` has run; None otherwise."""
    from optapply import mail

    return mail.connect()


def wait_for_code(job_id: int, timeout_s: float = CODE_WAIT_SECONDS, poll_s: float = 3, sleep=time.sleep,
                  inbox=None, mail_every_s: float = 12) -> str | None:
    """Wait for an emailed verification code: found in the owner's inbox, or pasted on the dashboard (kv)."""
    store, key = make_store(), f"code:{job_id}"
    job = make_jobs().get(job_id) if inbox is not None else None
    since = _now() - CODE_SENT_MARGIN
    waited, next_mail, mail_failed = 0.0, 0.0, False
    while waited < timeout_s:
        code = store.get_value(key)
        if code:
            store.set_value(key, "")  # used once
            return code
        if job is not None and waited >= next_mail:
            next_mail = waited + mail_every_s
            try:
                if code := inbox.find_code(job.company, since):
                    return code
            except Exception as e:  # noqa: BLE001 - the dashboard still works without the inbox
                if not mail_failed:
                    log.warning("could not check Gmail for the code: %s", e)
                mail_failed = True
        sleep(poll_s)
        waited += poll_s
    return None


def apply_stage(notifier: Notifier | None, jobs: JobStore, only_job: int | None = None,
                max_jobs: int | None = None, urgent: Notifier | None = None):
    """Run the apply stage with the real browser (started only if a job needs it)."""
    import httpx

    from optapply.apply.adapters import ADAPTERS
    from optapply.apply.browser import BrowserPool
    from optapply.apply.stage import ApplyDeps, run_apply

    pool = BrowserPool()
    try:
        inbox = make_inbox()
    except Exception as e:  # noqa: BLE001 - a broken token only loses the inbox check
        log.warning("Gmail is not available, codes must be entered on the dashboard: %s", e)
        inbox = None
    try:
        with httpx.Client(timeout=20) as http:
            deps = ApplyDeps(jobs=jobs, fieldqs=FieldQuestionStore(paths.DB), notifier=notifier, profile=load_master(),
                             prefs=load_preferences(), answers_path=paths.ANSWERS, adapters=ADAPTERS,
                             session_factory=pool.new_session, http=http, picker=make_scorer(),
                             drafter=make_llm(DEFAULT_MODEL, "high"), now=_now(), sleep=time.sleep,
                             urgent=urgent or notifier, inbox_watch=inbox is not None,
                             code_wait=lambda job_id: wait_for_code(job_id, inbox=inbox))
            return run_apply(deps, only_job=only_job, max_jobs=max_jobs)
    finally:
        pool.close()


def make_review(notifier: Notifier) -> Review:
    return Review(FieldQuestionStore(paths.DB), make_jobs(), notifier, paths.ANSWERS, launch_apply=launch_apply,
                  trace=getattr(notifier, "trace", None))


def _drain_answers(store: QuestionStore, notifier: Notifier, timeout: int = 0) -> bool:
    """Record pending taps. Returns False when Telegram couldn't be reached."""
    p = load_master()

    def report(q, confirmed):
        typer.echo(f"recorded: {q.term} at {entry_name(p, q.entry_id)} = {'yes' if confirmed else 'no'}")

    def job_report(job, applied):
        typer.echo(f"job {job.id} ({job.company} — {job.title}): {'applied' if applied else 'skipped'}")

    try:
        apply_answers(store, notifier, timeout=timeout, report=report, jobs=make_jobs(), job_report=job_report,
                      bot=Bot(make_jobs(), store, notifier, launch_run=launch_run,
                              trace=getattr(notifier, "trace", None), launch_apply=launch_apply,
                              fieldqs=FieldQuestionStore(paths.DB)),
                      review=make_review(notifier))
    except NotifyError as e:
        typer.echo(f"warning: could not reach Telegram: {e}", err=True)
        return False
    return True


def _trace_line(line: str) -> None:
    typer.echo(f"{datetime.now():%H:%M:%S} {line}")


def dashboard_url() -> str | None:
    """Set DASHBOARD_URL in .env to switch Telegram to quiet mode (one alert per run, the rest on the dashboard)."""
    _load_dotenv()
    return os.environ.get("DASHBOARD_URL") or None


def needs_you() -> int:
    from optapply.web.inbox import needs_you_count

    return needs_you_count(make_jobs(), FieldQuestionStore(paths.DB), make_store())


def quiet_alert(notifier: Notifier | None, count: int, url: str, failed: str = "", submitted: int = 0) -> bool:
    """The one Telegram message per run in quiet mode: sent only if something waits, something was
    submitted today, or the run failed. `failed` is the full failure line's text after "Run failed: "
    unless it already names what failed (e.g. "Apply failed: …")."""
    if notifier is None or (count <= 0 and not failed and submitted <= 0):
        return False
    lines = []
    if count > 0:
        lines.append(f"{count} thing needs you" if count == 1 else f"{count} things need you")
    if submitted > 0:
        lines.append(f"Submitted today: {submitted}")
    if failed:
        lines.append(failed if failed.startswith("Apply failed:") else f"Run failed: {failed}")
    try:
        notifier.send_text("optapply · " + "\n".join(lines) + f"\n{url}")
    except NotifyError as e:
        typer.echo(f"warning: could not send the alert: {e}", err=True)
        return False
    return True


def submitted_today() -> int:
    from optapply.apply.stage import _local_midnight_utc

    return make_jobs().submissions_since(_local_midnight_utc(_now()))


def _counts() -> tuple[int, int]:
    try:
        return needs_you(), submitted_today()
    except Exception as e:  # noqa: BLE001 - the alert must not hide the run's own result
        typer.echo(f"warning: could not count waiting items: {e}", err=True)
        return 0, 0


def _finish_quiet(notifier, url: str, failed: str, before: tuple[int, int] | None = None) -> None:
    """End-of-run alert. With `before` (a background apply run started from the dashboard or a tap),
    stay silent unless the run failed or something new is waiting or was submitted."""
    count, submitted = _counts()
    if before is not None and not failed and count <= before[0] and submitted <= before[1]:
        return
    quiet_alert(notifier, count, url, failed, submitted=submitted)


BACKOFF_START, BACKOFF_MAX = 5, 300


def _listen_loop(store: QuestionStore, notifier: Notifier, once: bool, sleep=time.sleep,
                 max_cycles: int | None = None) -> None:
    """Long-poll for taps and re-send due questions; back off while Telegram is unreachable."""
    backoff, cycles = BACKOFF_START, 0
    while max_cycles is None or cycles < max_cycles:
        cycles += 1
        try:
            ok = _drain_answers(store, notifier, timeout=0 if once else 30)
            if ok and not dashboard_url():  # with the dashboard, questions wait there instead
                send_due(store, notifier, load_master(), _now())
                make_review(notifier).resend_due()
        except Exception as e:  # noqa: BLE001 - a locked DB or a half-edited profile must not end the listener
            typer.echo(f"warning: listen cycle failed: {type(e).__name__}: {e}", err=True)
            ok = False
        if ok:
            backoff = BACKOFF_START
        elif not once:
            sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)
        if once:
            return


@app.command("check-profile")
def check_profile(profile: Path = typer.Option(paths.MASTER, help="Path to master.yaml")):
    """Validate the master profile."""
    p = load_master(profile)
    problems = profile_problems(p)
    if problems:
        for s in problems:
            typer.echo(f"problem: {s}")
        raise typer.Exit(1)
    bullets = sum(len(e.bullets) for e in p.entries())
    typer.echo(f"profile OK: {len(p.experience)} experiences, {len(p.projects)} projects, {bullets} bullets")


@app.command("render-baseline")
def render_baseline(out: Path = typer.Option(paths.DATA / "baseline", help="Output folder")):
    """Render the untailored resume (matches profile/resume_source.tex)."""
    p = load_master()
    try:
        result = fit_one_page(p, baseline_plan(p), out)
    except (FitError, LatexError) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    typer.echo(str(result.pdf))


@app.command()
def tailor(
    job_file: Path = typer.Argument(..., exists=True, help="Text file with the job description"),
    company: str = typer.Option(...),
    title: str = typer.Option(...),
    out: Path | None = typer.Option(None, help="Output folder (default data/manual/<company>-<title>)"),
    model: str = typer.Option(DEFAULT_MODEL),
    effort: str = typer.Option("high"),
):
    """Tailor the resume to one job posting."""
    notifier, store = make_notifier(), make_store()
    poll_here = notifier is not None and not ListenLock().is_held()  # the listener polls when it's running
    if poll_here:
        _drain_answers(store, notifier)  # pick up taps first so this resume uses them
    p = load_master()
    job = JobPosting(company=company, title=title, description=job_file.read_text(encoding="utf-8"))
    out = out or paths.DATA / "manual" / f"{slug(company)}-{slug(title)}"
    # Clear outputs from an earlier run so a failure never leaves a resume for a different job behind.
    jobname = resume_jobname(p)
    for name in (f"{jobname}.pdf", f"{jobname}.tex", f"{jobname}.log", f"{jobname}.aux", f"{jobname}.out", "plan.json"):
        (out / name).unlink(missing_ok=True)
    try:
        result = run_tailor(p, job, make_llm(model, effort), guidance=skills.for_prefs(load_preferences(), "tailor"))
        fit = fit_one_page(p, result.plan, out)
    except (TailorError, FitError, LatexError, LLMError) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    (out / "plan.json").write_text(fit.plan.model_dump_json(indent=2), encoding="utf-8")
    typer.echo(f"pdf: {fit.pdf}")
    typer.echo(f"attempts: {result.attempts}")
    for v in result.stripped:
        typer.echo(f"reverted rewrite {v.bullet_id}: {v.code} ({v.detail})")
    if fit.dropped:
        typer.echo(f"dropped to fit one page: {', '.join(fit.dropped)}")
    asked = queue_questions(result.questions, company, title, store, notifier, p, _now())
    label = "asked" if notifier else "asked (Telegram not configured, see 'optapply questions')"
    for q in asked:
        typer.echo(f"{label}: {q.term} at {entry_name(p, q.entry_id)} (question {q.id})")
    if poll_here:
        _drain_answers(store, notifier)  # end-of-run drain: record taps and acknowledge them to Telegram


@app.command()
def questions():
    """List technology questions still waiting for an answer."""
    p, open_qs = load_master(), make_store().open_questions()
    if not open_qs:
        typer.echo("no open questions")
    for q in open_qs:
        typer.echo(f"{q.id}  {q.term} at {entry_name(p, q.entry_id)}  — {q.company} / {q.title}")


@app.command()
def listen(once: bool = typer.Option(False, "--once", help="Check once and exit")):
    """Wait for Yes/No taps on Telegram and record them (Ctrl+C to stop)."""
    notifier = make_notifier()
    if notifier is None:
        typer.echo("Telegram not configured: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
        raise typer.Exit(1)
    lock = ListenLock()
    if not lock.acquire():
        typer.echo("another 'optapply listen' is already running")
        return
    notifier.trace = _trace_line
    typer.echo("listening for Telegram messages (Ctrl+C to stop)")
    try:
        _listen_loop(make_store(), notifier, once)
    except KeyboardInterrupt:
        pass
    finally:
        lock.release()


@app.command("telegram-setup")
def telegram_setup():
    """Find your chat id after you send your bot any message."""
    _load_dotenv()
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        typer.echo("set TELEGRAM_BOT_TOKEN in .env first (create a bot with @BotFather)")
        raise typer.Exit(1)
    try:
        chats = find_chats(token)
    except NotifyError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    if not chats:
        typer.echo("no messages yet: send your bot any message, then run this again")
    for chat_id, name in chats:
        typer.echo(f"TELEGRAM_CHAT_ID={chat_id}   ({name})")


@app.command("gmail-login")
def gmail_login():
    """Allow read-only Gmail access so emailed verification codes are found automatically."""
    from optapply import mail

    secret = mail.client_secret_path()
    if not secret.exists():
        typer.echo(f"save your Google OAuth client (Desktop app) as {secret} first — see the README")
        raise typer.Exit(1)
    typer.echo(f"saved read-only Gmail access to {mail.login()}")


@app.command("sheet-sync")
def sheet_sync(dry_run: bool = typer.Option(False, "--dry-run", help="Print the rows without adding them")):
    """Add a row to the Google Sheet for every application that doesn't have one yet."""
    prefs = load_preferences()
    try:
        client = sheet.connect(prefs.google_sheet_id, prefs.google_sheet_tab)
        if client is None and not dry_run:
            typer.echo("Google Sheet not set up; see the README")
            raise typer.Exit(1)
        lock = sheet.SheetLock()
        if not dry_run and not lock.acquire():
            typer.echo("another sync is writing to the Google Sheet; try again in a moment")
            raise typer.Exit(1)
        try:
            rows = sheet.sync(make_jobs(), client, dry_run=dry_run)
        finally:
            if client is not None:
                client.close()
            if lock.acquired:
                lock.release()
    except typer.Exit:
        raise
    except Exception as e:  # noqa: BLE001 - say what went wrong; nothing was half-written
        typer.echo(f"error: {type(e).__name__}: {e}", err=True)
        raise typer.Exit(1)
    for row in rows:
        typer.echo("	".join(row))
    typer.echo(f"{'would append' if dry_run else 'appended'} {len(rows)} row(s)")


MARKABLE = ("applied", "skipped", "interview", "rejected", "offer")


@app.command()
def run(
    dry_run: bool = typer.Option(False, "--dry-run", help="Score but don't tailor"),
    max_tailor: int | None = typer.Option(None, "--max", min=0, help="Tailor at most this many jobs"),
    notify_done: bool = typer.Option(False, "--notify-done", help="Send a Telegram message when the run ends"),
):
    """Find new postings, score them, tailor resumes for matches, and send the Telegram digest."""
    lock = RunLock()
    if not lock.acquire():
        typer.echo("another run is in progress")
        return
    try:
        _run(dry_run, max_tailor, notify_done)
    finally:
        lock.release()


def _run(dry_run: bool, max_tailor: int | None, notify_done: bool) -> None:
    (paths.DATA / "logs").mkdir(parents=True, exist_ok=True)
    notifier, store, jobs = make_notifier(), make_store(), make_jobs()
    # When the listener is running it is the only Telegram poller; the run just sends messages.
    poll_here = notifier is not None and not ListenLock().is_held()
    url = dashboard_url()
    send_to = None if url else notifier  # quiet mode: nothing per question or job, one alert at the end
    apply_error = ""
    started = _now()
    outcome = {"at": started.isoformat(), "ok": False, "summary": "", "error": ""}
    try:
        if poll_here:
            _drain_answers(store, notifier)
        prefs = load_preferences()
        try:
            raw = fetch_raw_listings(prefs.listings_url)
        except Exception as e:  # noqa: BLE001 - any download/parse failure ends this run cleanly
            raise RuntimeError(f"could not download listings: {e}") from e
        deps = Deps(jobs=jobs, questions=store, fetcher=make_fetcher(), scorer=make_scorer(),
                    tailor_llm=make_llm(DEFAULT_MODEL, "high"), notifier=send_to, profile=load_master(),
                    prefs=prefs, now=started, data_dir=paths.DATA, auth=make_work_auth())
        r = run_pipeline(deps, raw, dry_run=dry_run, max_tailor=max_tailor, fit_fn=fit_one_page)
        outcome["summary"] = (f"discovered {r.discovered} | filtered {r.filtered} | described {r.described} | "
                              f"no description {r.no_description} | scored {r.scored} | below {r.below} | "
                              f"tailored {r.tailored} | failed {r.failed}")
        if r.auth_expired:
            outcome["summary"] += " | stopped early: Claude sign-in expired (renew it in the app, then run again)"
        elif r.limit_reached:
            outcome["summary"] += " | stopped early: Claude usage limit reached (the rest continue next run)"
        if not dry_run:
            try:
                outcome["summary"] += " | " + apply_stage(send_to, jobs, urgent=notifier).summary()
            except Exception as e:  # noqa: BLE001 - resumes are done; applying is retried next run
                apply_error = f"Apply failed: {type(e).__name__}: {e}"[:300]
                outcome["summary"] += " | " + apply_error
        outcome["ok"] = True
        typer.echo(outcome["summary"])
        if url:
            send_new_digest(jobs, None, quiet=True)
        elif notifier and not send_new_digest(jobs, notifier) and (jobs.unannounced("ready_manual")
                                                                    or jobs.unannounced("ready_auto")):
            typer.echo("warning: could not send the digest; it will be retried next run", err=True)
    except Exception as e:  # noqa: BLE001 - record any failure so /status and /today can report it
        outcome["error"] = f"{type(e).__name__}: {e}"[:500]
        typer.echo(f"error: {outcome['error']}", err=True)
    finally:
        sheet.sync_quietly(jobs)
        store.set_value("last_run", json.dumps(outcome))
        if url:
            _finish_quiet(notifier, url, outcome["error"] or apply_error)
        if notifier:
            if notify_done and not url:
                text = f"Run finished: {outcome['summary']}" if outcome["ok"] else f"Run failed: {outcome['error']}"
                try:
                    notifier.send_text(text)
                except NotifyError as e:
                    typer.echo(f"warning: could not send the run result: {e}", err=True)
            if poll_here:
                _drain_answers(store, notifier)
    if not outcome["ok"]:
        raise typer.Exit(1)


@app.command()
def solve(job_id: int):
    """Open a parked job's form, filled, in a visible browser window: fill the outlined fields the agent couldn't
    (or solve the captcha) and press Submit yourself. The dashboard's "Open on PC" button runs this."""
    import httpx

    from optapply.apply.adapters import ADAPTERS
    from optapply.apply.browser import BrowserPool
    from optapply.apply.solve import SolveDeps, parked_state
    from optapply.apply.solve import solve as solve_job

    url = dashboard_url()
    jobs = make_jobs()
    pool = BrowserPool(headless=False)
    try:
        with httpx.Client(timeout=20) as http:
            outcome = solve_job(SolveDeps(jobs=jobs, adapters=ADAPTERS, session_factory=pool.new_session,
                                          http=http, notifier=None if url else make_notifier(),
                                          mode=load_preferences().apply_mode, now=_now), job_id)
    except Exception as e:  # noqa: BLE001 - failed before solve() could put the job back: do it here
        jobs.transition(job_id, "solving", parked_state(jobs, job_id),
                        f"couldn't open the window: {type(e).__name__}: {e}"[:400])
        raise
    finally:
        pool.close()
        sheet.sync_quietly(jobs)
    typer.echo(f"{_now().isoformat()} job {job_id}: {outcome}")


@app.command("add-job")
def add_job(job_id: int):
    """Tailor the resume for a job added by hand and, on a form optapply can fill, prefill it. Never submits.
    The dashboard's "Add job" form runs this."""
    from optapply.manual import job_lock

    lock = job_lock(job_id)
    if not lock.acquire():
        typer.echo(f"job {job_id} is already being worked on")
        return
    jobs = make_jobs()
    try:
        outcome = _process_added(jobs, job_id)
    except Exception as e:  # noqa: BLE001 - failed before the job was worked on: offer the retry
        jobs.transition(job_id, "tailoring", "tailor_failed", f"{type(e).__name__}: {e}"[:500])
        raise
    finally:
        lock.release()
    typer.echo(f"{_now().isoformat()} job {job_id}: {outcome}")


def _process_added(jobs: JobStore, job_id: int) -> str:
    import httpx

    from optapply.apply.adapters import ADAPTERS
    from optapply.apply.browser import BrowserPool
    from optapply.apply.prefill import PrefillDeps, prefill
    from optapply.links import refuse_linkedin
    from optapply.manual import ManualDeps, process

    quiet = dashboard_url()
    profile, prefs = load_master(), load_preferences()
    scorer, writer = make_scorer(), make_llm(DEFAULT_MODEL, "high")
    pool = BrowserPool()  # headless: a window opens only when the owner presses Finish on PC
    try:
        with httpx.Client(timeout=20, event_hooks={"request": [refuse_linkedin]}) as http:
            filling = PrefillDeps(jobs=jobs, adapters=ADAPTERS, session_factory=pool.new_session, http=http,
                                  profile=profile, prefs=prefs, answers_path=paths.ANSWERS, picker=scorer,
                                  drafter=writer)
            deps = ManualDeps(jobs=jobs, questions=make_store(), fetcher=make_fetcher(), scorer=scorer,
                              tailor_llm=writer, notifier=None if quiet else make_notifier(), profile=profile,
                              prefs=prefs, now=_now(), data_dir=paths.DATA,
                              prefill=lambda i: prefill(filling, i), adapters=ADAPTERS, fit_fn=fit_one_page,
                              auth=make_work_auth())
            return process(deps, job_id)
    finally:
        pool.close()


@app.command("apply")
def apply_cmd(
    job: int | None = typer.Option(None, "--job", help="Only this job id"),
    max_jobs: int | None = typer.Option(None, "--max", min=0, help="Apply to at most this many jobs"),
    notify_done: bool = typer.Option(False, "--notify-done", help="Send a Telegram message when it ends"),
):
    """Fill (and in live mode submit) applications for queued Greenhouse, Lever and Ashby jobs."""
    lock = RunLock()
    if not lock.acquire():
        typer.echo("another run is in progress")
        return
    notifier, store, jobs = make_notifier(), make_store(), make_jobs()
    poll_here = notifier is not None and not ListenLock().is_held()
    url = dashboard_url()
    before = _counts() if url else None
    outcome = {"at": _now().isoformat(), "ok": False, "summary": "", "error": ""}
    try:
        if poll_here:
            _drain_answers(store, notifier)
        outcome["summary"] = apply_stage(None if url else notifier, jobs, only_job=job, max_jobs=max_jobs,
                                         urgent=notifier).summary()
        outcome["ok"] = True
        typer.echo(outcome["summary"])
    except Exception as e:  # noqa: BLE001 - record it for /status
        outcome["error"] = f"{type(e).__name__}: {e}"[:500]
        typer.echo(f"error: {outcome['error']}", err=True)
    finally:
        sheet.sync_quietly(jobs)
        store.set_value("last_apply", json.dumps(outcome))
        if url:
            _finish_quiet(notifier, url, outcome["error"], before=before)
        elif notifier and notify_done:
            text = (f"Apply run finished: {outcome['summary']}" if outcome["ok"]
                    else f"Apply run failed: {outcome['error']}")
            try:
                notifier.send_text(text)
            except NotifyError as e:
                typer.echo(f"warning: could not send the apply result: {e}", err=True)
        if poll_here:
            _drain_answers(store, notifier)
        lock.release()
    if not outcome["ok"]:
        raise typer.Exit(1)


@app.command("setup-browser")
def setup_browser():
    """Download the Chromium browser used to fill application forms (once)."""
    import subprocess
    import sys

    result = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"])
    typer.echo("browser ready" if result.returncode == 0 else f"playwright install failed ({result.returncode})")
    if result.returncode:
        raise typer.Exit(result.returncode)


@app.command("jobs")
def list_jobs(
    state: str | None = typer.Option(None, help="Only jobs in this state"),
    limit: int = typer.Option(50, help="How many to show"),
):
    """List tracked jobs, newest first."""
    store = make_jobs()
    found = store.by_state(state) if state else store.all_jobs()
    for job in list(reversed(found))[:limit]:
        where = job.locations[0] if job.locations else ""
        score = "-" if job.score is None else job.score
        typer.echo(f"{job.id:>4}  {job.state:<15} {score:>3}  {job.company} — {job.title}  ({where})")
    if not found:
        typer.echo("no jobs yet: run 'optapply run'")


@app.command()
def mark(job_id: int, status: str):
    """Update a job by hand: applied, skipped, interview, rejected or offer."""
    if status not in MARKABLE:
        typer.echo(f"status must be one of: {', '.join(MARKABLE)}")
        raise typer.Exit(2)
    store = make_jobs()
    job = store.get(job_id)
    if job is None:
        typer.echo(f"no job {job_id}")
        raise typer.Exit(1)
    store.set_state(job_id, status, "manual")
    typer.echo(f"job {job_id}: {job.state} → {status}")
    if status == "applied":
        sheet.sync_quietly(store)


def _venv_cli() -> str:
    """The installed command, run directly: `uv run` may reinstall first, which fails on OneDrive or while the
    desktop app holds its files."""
    return str(Path(".venv") / "Scripts" / "optapply.exe")


@app.command()
def schedule():
    """Print the Windows command that runs 'optapply run' every day at 07:00."""
    log = Path("data") / "logs" / "run.log"
    action = f"cmd /c cd /d {paths.ROOT} && {_venv_cli()} run >> {log} 2>&1"
    typer.echo("Run this once in a terminal to schedule the daily run (the computer must be on at 07:00):")
    typer.echo(f'schtasks /Create /SC DAILY /ST 07:00 /TN optapply-daily /TR "{action}" /F')


@app.command()
def autostart():
    """Print the Windows commands that start the Telegram listener and the dashboard whenever you log in."""
    typer.echo("Run these once in a terminal so the bot and the dashboard run whenever you're logged in:")
    for name, command in (("listen", "listen"), ("serve", "serve")):
        log = Path("data") / "logs" / f"{name}.log"
        action = f"cmd /c cd /d {paths.ROOT} && {_venv_cli()} {command} >> {log} 2>&1"
        typer.echo(f'schtasks /Create /SC ONLOGON /TN optapply-{name} /TR "{action}" /F')


DASHBOARD_PORT = 8765
TAILSCALE_EXE = r"C:\Program Files\Tailscale\tailscale.exe"


def tailscale_host() -> str | None:
    """This PC's Tailscale name (e.g. pc.tailnet.ts.net), the host `tailscale serve` forwards. None if unknown."""
    import shutil
    import subprocess

    exe = shutil.which("tailscale") or TAILSCALE_EXE
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=10).stdout
        name = json.loads(out)["Self"]["DNSName"]
    except Exception:  # noqa: BLE001 - not installed, not running, unexpected output
        return None
    return name.rstrip(".") or None


def build_app(port: int, desktop: bool = False, extra_hosts: tuple[str, ...] = ()):
    """The app the desktop window and `serve` both show, wired to the real stores, launchers and scheduler."""
    from optapply.phone import PhoneAccess
    from optapply.schedule import ScheduleStore, TaskScheduler
    from optapply.web.app import create_app, open_with_default_app, show_in_folder

    return create_app(jobs=make_jobs(), fieldqs=FieldQuestionStore(paths.DB), questions=make_store(),
                      answers_path=paths.ANSWERS, prefs_loader=load_preferences, launch_run=launch_run,
                      launch_apply=launch_apply, launch_scout=launch_scout, launch_solve=launch_solve,
                      launch_add=launch_add,
                      claude_expired=auth_expired, renew_claude=renew_login,
                      dashboard_url=dashboard_url(), port=port, extra_hosts=extra_hosts,
                      schedules=ScheduleStore(), tasks=TaskScheduler(), is_running=run_in_progress,
                      desktop=desktop, open_path=open_with_default_app if desktop else None,
                      reveal_path=show_in_folder if desktop else None, root=paths.ROOT,
                      phone=PhoneAccess(port))


@app.command()
def desktop():
    """Open the optapply desktop app: schedule the agents, watch them work, and answer what they need."""
    from optapply.desktop import main

    main()


@app.command("desktop-shortcut")
def desktop_shortcut():
    """Put an optapply shortcut on the Desktop and in the Start menu (Windows)."""
    import subprocess
    import sys

    if sys.platform != "win32":
        typer.echo("shortcuts are only made on Windows; run `optapply desktop` instead")
        raise typer.Exit(1)
    scripts = Path(sys.executable).parent
    target = scripts / "optapply-desktop.exe"
    args = ""
    if not target.exists():  # not installed as a GUI script yet: start the module with the windowless interpreter
        target, args = scripts / "pythonw.exe", "-m optapply.desktop"
    icon = paths.ROOT / "optapply" / "web" / "static" / "icon.ico"
    made = []
    for folder in ("Desktop", "Programs"):
        ps = ("$s=(New-Object -ComObject WScript.Shell);"
              f"$dir=[Environment]::GetFolderPath('{folder}');"
              "$l=$s.CreateShortcut((Join-Path $dir 'optapply.lnk'));"
              f"$l.TargetPath='{target}';$l.Arguments='{args}';$l.WorkingDirectory='{paths.ROOT}';"
              f"$l.IconLocation='{icon},0';$l.Description='optapply: find roles and apply';$l.Save();"
              "Write-Output (Join-Path $dir 'optapply.lnk')")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
        if r.returncode:
            typer.echo(f"could not make the {folder} shortcut: {r.stderr.strip()[:300]}", err=True)
        else:
            made.append(r.stdout.strip())
    for path in made:
        typer.echo(f"shortcut: {path}")
    if not made:
        raise typer.Exit(1)


@app.command()
def serve(port: int = typer.Option(DASHBOARD_PORT, help="Local port (the dashboard listens on 127.0.0.1 only)")):
    """Run the phone dashboard on this PC. Reach it from your phone through Tailscale:

    once, run `tailscale serve --bg 8765`; it prints the https://….ts.net address. Put that in .env as
    DASHBOARD_URL=… (this also makes Telegram quiet: one alert per run) and open it on your phone.
    """
    import uvicorn

    url = dashboard_url()
    ts = tailscale_host()
    app_ = build_app(port, extra_hosts=(ts,) if ts else ())
    phone = url or (f"https://{ts}/" if ts else "run tailscale serve --bg 8765")
    typer.echo(f"dashboard on http://127.0.0.1:{port} — from your phone: {phone}")
    if not url:
        typer.echo(f"one-time setup: tailscale serve --bg {port}, then add DASHBOARD_URL=<the https address> to .env")
    uvicorn.run(app_, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    app()
