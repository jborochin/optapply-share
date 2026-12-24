"""The optapply app: FastAPI + Jinja2 pages, with HTMX swapping cards in place. The desktop window
(optapply.desktop) and the phone dashboard (`optapply serve`) both show it.

Served on 127.0.0.1 only; Tailscale `serve` proxies the owner's devices to it. Every state change goes
through the same actions Telegram uses (optapply.apply.actions, confirm.answer_tech, the tracker), so
the two channels never disagree. POSTs must come from this app's own pages (Origin check).
"""
import json
import logging
import os
import subprocess
from time import monotonic
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from optapply import manual
from optapply.apply.adapters import ADAPTERS
from optapply.apply.actions import answer_field, decide_approval, edit_fill_answer, fill_tag, keep_for_job_only
from optapply.apply.resolve import CHOICE_SEP, choice_limit, show_choices
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.solve import can_solve, parked_state
from optapply.apply.stage import fill_missing
from optapply.apply.stage import fill_answers, fill_rows, the_pdf
from optapply.bot import CHANGEABLE_FROM, PHONE_STATUSES
from optapply.confirm import answer_tech, entry_name
from optapply.profile.models import load_master
from optapply.phone import PhoneAccess, PhoneError, PhoneStatus
from optapply.questions import QuestionStore
from optapply.schedule import DAYS, KINDS, ScheduleError, ScheduleStore, TaskScheduler, upcoming, week_grid
from optapply import sheet
from optapply.tracker import JobStore
from optapply.web.icons import icon
from optapply.web.inbox import build_inbox
from optapply.web.preview import pdf_preview

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
APPLIED_STATES = {"submitted", "applied", "interview", "rejected", "offer"}
JOB_TAB_STATES = ["awaiting_approval", "approved", "needs_answers", "awaiting_captcha", "ready_auto", "ready_manual",
                  "apply_yourself", "submit_failed", "scored"]
PREVIEW_NAMES = {"resume.pdf", "cover_letter.pdf"}
FILE_NAMES = {"filled.png", "submitted.png", "after_submit.png", "resume.pdf", "cover_letter.pdf"}
# The status a card's buttons set, per card kind.
DONE_LABELS = {"yourself": ("Done", "Skip"), "manual": ("Done", "Skip"), "check": ("Went through", "Didn't"),
               "captcha": ("Went through", "Didn't")}
# How each state reads in the app: a short label and a tone (lime: done well, amber: needs you, red: failed,
# sky: in progress, grey: settled).
STATE_META = {
    "discovered": ("Found", "grey"), "filtered_out": ("Filtered out", "grey"), "described": ("Read", "grey"),
    "no_description": ("Link only", "grey"), "scored": ("Scored", "sky"), "below_threshold": ("Below threshold", "grey"),
    "score_failed": ("Scoring failed", "red"), "ready_auto": ("Queued to apply", "sky"),
    "ready_manual": ("Apply yourself", "amber"), "tailor_failed": ("Tailoring failed", "red"),
    "awaiting_approval": ("Approve form", "amber"), "approved": ("Approved", "sky"),
    "needs_answers": ("Needs an answer", "amber"), "apply_yourself": ("Apply yourself", "amber"),
    "submitting": ("Submitting", "sky"), "submitted": ("Submitted", "lime"), "awaiting_code": ("Enter code", "amber"),
    "awaiting_captcha": ("Solve captcha", "amber"), "solving": ("Open on your PC", "sky"),
    "submit_failed": ("Check submit", "red"), "applied": ("Applied", "lime"), "skipped": ("Skipped", "grey"),
    "interview": ("Interview", "lime"), "rejected": ("Rejected", "red"), "offer": ("Offer", "lime"),
    "closed": ("Closed", "grey"), "tailoring": ("Tailoring…", "sky"),
}
# What the activity feed says when a job enters a state.
EVENT_VERBS = {
    "discovered": "Found a new role", "no_description": "No description, link only", "scored": "Scored a match",
    "below_threshold": "Scored below threshold", "score_failed": "Scoring failed", "ready_auto": "Tailored a resume",
    "ready_manual": "Tailored a resume", "tailor_failed": "Tailoring failed",
    "awaiting_approval": "Filled the form for your approval", "approved": "Approved", "needs_answers": "Needs an answer",
    "apply_yourself": "Handed over to you", "submitting": "Submitting", "submitted": "Submitted the application",
    "awaiting_code": "Waiting for the emailed code", "submit_failed": "Submit not confirmed",
    "awaiting_captcha": "Waiting for you to solve a captcha", "solving": "Opened the form on your PC",
    "applied": "Marked applied", "skipped": "Skipped", "interview": "Interview", "rejected": "Rejected",
    "offer": "Offer", "closed": "Listing closed", "tailoring": "Tailoring a resume",
}
QUIET_EVENTS = {"filtered_out", "described"}  # dozens per run: left out of the feed
TAILORED_STATES = {"ready_auto", "ready_manual", "awaiting_approval", "approved", "needs_answers", "apply_yourself",
                   "submitting", "awaiting_code", "awaiting_captcha", "solving", "submit_failed", *APPLIED_STATES}
MATCHED_STATES = {"scored", "tailor_failed", *TAILORED_STATES}
ROLE_GROUPS = {"you": {"awaiting_approval", "needs_answers", "apply_yourself", "ready_manual", "submit_failed",
                       "awaiting_captcha", "solving", "tailor_failed"},
               "queued": {"ready_auto", "approved", "scored", "tailoring"}}
# Listed on Roles only for jobs added by hand: the owner is waiting on those
ADDED_STATES = ("tailoring", "tailor_failed")
# Files the desktop app may open in their default program. Nothing else can be opened.
OPENABLE = {"preferences": "profile/preferences.yaml", "profile": "profile/master.yaml",
            "answers": "profile/answers.yaml", "logs": "data/logs"}
MONO_TONES = ("lime", "sky", "amber", "coral", "mint", "sand")


def _web_url(url: str | None) -> str:
    """Only http(s) links are rendered; a javascript: URL from a listing feed becomes inert."""
    return url if url and urlsplit(url).scheme in ("http", "https") else ""


def _ago(iso: str, now: datetime) -> str:
    try:
        then = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return ""
    secs = max(0, int((now - then).total_seconds()))
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def _when(at: datetime, now: datetime) -> str:
    """'today', 'tomorrow' or the weekday, for a local datetime."""
    days = (at.date() - now.date()).days
    return "today" if days == 0 else "tomorrow" if days == 1 else at.strftime("%A")


def _monogram(company: str) -> tuple[str, str]:
    words = [w for w in company.replace("-", " ").split() if w[:1].isalnum()]
    letters = "".join(w[0] for w in words[:2]).upper() or "?"
    return letters, MONO_TONES[sum(map(ord, company)) % len(MONO_TONES)]


def _summary_parts(summary: str) -> list[str]:
    return [p.strip() for p in (summary or "").split("|") if p.strip()]


def open_with_default_app(path: Path) -> None:
    os.startfile(path)  # type: ignore[attr-defined]  # Windows only, where the desktop app runs


def show_in_folder(path: Path) -> None:
    """Open the file's folder in Explorer with the file selected (Windows only, like the desktop app)."""
    subprocess.Popen(f'explorer /select,"{path}"')  # noqa: S603 - explorer needs this exact quoting


def _place(job) -> str:
    """The job's first location, and how many more there are."""
    if job is None or not job.locations:
        return "location n/a"
    more = len(job.locations) - 1
    return job.locations[0] + (f" +{more} more" if more else "")


def _local_midnight_utc(now: datetime) -> str:
    local = now.astimezone()
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()


def create_app(*, jobs: JobStore, fieldqs: FieldQuestionStore, questions: QuestionStore, answers_path: Path,
               prefs_loader: Callable, launch_run: Callable[[], bool], launch_apply: Callable[[], bool],
               launch_scout: Callable[[], bool] = lambda: False,
               launch_solve: Callable[[int], bool] = lambda job_id: False,
               launch_add: Callable[[int], bool] = lambda job_id: False,
               claude_expired: Callable[[], bool] = lambda: False, renew_claude: Callable[[], bool] = lambda: False,
               dashboard_url: str | None = None,
               tech_answers_path: Path | None = None, profile_loader=load_master,
               now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), port: int = 8765,
               extra_hosts: tuple[str, ...] = (), schedules: ScheduleStore | None = None,
               tasks: TaskScheduler | None = None, is_running: Callable[[], bool] = lambda: False,
               desktop: bool = False, open_path: Callable[[Path], None] | None = None,
               reveal_path: Callable[[Path], None] | None = None,
               root: Path | None = None, preview_render: Callable | None = None,
               phone: PhoneAccess | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["web_url"] = _web_url
    templates.env.globals.update(icon=icon, state_meta=lambda s: STATE_META.get(s, (s.replace("_", " "), "grey")),
                                 monogram=_monogram, summary_parts=_summary_parts, KINDS=KINDS, DAYS=DAYS,
                                 solvable=lambda job: can_solve(job, jobs.last_event_at(job.id), now()),
                                 place=_place, can_reveal=reveal_path is not None,
                                 file_path=lambda job, name: str(p.resolve()) if (p := _file_path(job, name)) else "",
                                 choice_limit=choice_limit, show_choices=show_choices, fill_missing=fill_missing,
                                 # a changed stylesheet or script gets a new URL, so a phone's cached copy isn't reused
                                 static_v=lambda name: int((HERE / "static" / name).stat().st_mtime))
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    schedules = schedules or ScheduleStore()
    tasks = tasks or TaskScheduler(available=False)
    root = Path(root) if root else HERE.parents[1]
    # Only these names reach the app: the loopback address and the Tailscale name. Anything else (a DNS
    # rebinding page in a browser on this PC) is refused, for reads as well as writes.
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}", *extra_hosts}
    if dashboard_url:
        allowed.add(urlsplit(dashboard_url).netloc)

    looked_up = [-60.0]

    @app.middleware("http")
    async def known_hosts_and_same_origin(request: Request, call_next):
        host = request.headers.get("host", "")
        if host not in allowed and phone is not None and monotonic() - looked_up[0] > 30:
            looked_up[0] = monotonic()  # the Tailscale name isn't known yet (app just started): look it up, rarely
            await run_in_threadpool(phone_status)
        if host not in allowed:
            return Response("Forbidden: unknown host", status_code=403)
        if request.method == "POST":
            origin = urlsplit(request.headers.get("origin") or "").netloc
            if origin not in allowed:
                return Response("Forbidden: requests must come from the dashboard", status_code=403)
        return await call_next(request)

    def entry(entry_id: str) -> str:
        try:
            return entry_name(profile_loader(), entry_id)
        except Exception:  # noqa: BLE001 - a half-edited profile must not break the page
            return entry_id

    def safe_running() -> bool:
        try:
            return bool(is_running())
        except Exception:  # noqa: BLE001 - a status light must never break a page
            return False

    def safe_expired() -> bool:
        try:
            return bool(claude_expired())
        except Exception:  # noqa: BLE001 - a banner must never break a page
            return False

    def last(key: str) -> dict | None:
        raw = questions.get_value(key)
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def local_now() -> datetime:
        """Local wall-clock time, naive: schedules are set in local time."""
        return now().astimezone().replace(tzinfo=None)

    def agent_ctx() -> dict:
        n = local_now()
        runs = [r for r in (last("last_run"), last("last_apply")) if r and r.get("at")]
        latest = max(runs, key=lambda r: r["at"]) if runs else None
        nxt = upcoming(schedules.all(), n, limit=1)
        return {"running": safe_running(), "latest": latest, "latest_ago": _ago(latest["at"], now()) if latest else "",
                "next": nxt[0] if nxt else None, "next_when": _when(nxt[0].at, n) if nxt else "",
                "prefs": prefs_loader(), "today": jobs.submissions_since(_local_midnight_utc(now()))}

    def page(request: Request, name: str, **ctx) -> HTMLResponse:
        count = len(build_inbox(jobs, fieldqs, questions))
        base = {"count": count, "entry": entry, "fill_tag": fill_tag, "fill_answers": fill_answers, "fill_rows": fill_rows,
                "has_file": has_file, "done_labels": DONE_LABELS, "desktop": desktop, "running": safe_running(),
                "claude_expired": safe_expired()}
        return templates.TemplateResponse(request, name, {**base, **ctx})

    def fragment(request: Request, **ctx) -> HTMLResponse:
        if request.headers.get("hx-request") != "true":  # plain form post: back to where it came from
            return RedirectResponse(request.headers.get("referer") or "/", status_code=303)
        return templates.TemplateResponse(request, "_result.html", ctx)

    def has_file(job, name: str) -> bool:
        return _file_path(job, name) is not None

    def _file_path(job, name: str) -> Path | None:
        if job is None or name not in FILE_NAMES or not job.out_dir:
            return None
        if name == "resume.pdf":
            return the_pdf(job)
        if name == "cover_letter.pdf":  # written only when an application required one
            letters = sorted((Path(job.out_dir) / "cover").glob("*.pdf"))
            return letters[0] if len(letters) == 1 else None
        p = Path(job.out_dir) / name
        return p if p.is_file() else None

    # --- pages ----------------------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def overview(request: Request):
        week_ago = (now() - timedelta(days=7)).isoformat()
        counts = jobs.counts()
        total = sum(counts.values())
        funnel = [("Found", total), ("Matched", sum(counts.get(s, 0) for s in MATCHED_STATES)),
                  ("Tailored", sum(counts.get(s, 0) for s in TAILORED_STATES)),
                  ("Applied", sum(counts.get(s, 0) for s in APPLIED_STATES)),
                  ("Interviews", counts.get("interview", 0) + counts.get("offer", 0))]
        stats = {"new_week": jobs.added_since(week_ago),
                 "tailored_week": jobs.entered_since(("ready_auto", "ready_manual"), week_ago)}
        return page(request, "overview.html", items=build_inbox(jobs, fieldqs, questions), tab="inbox",
                    funnel=funnel, top=max(total, 1), stats=stats,
                    today_label=f"{local_now():%A, %B} {local_now().day}", **agent_ctx())

    @app.get("/agent", response_class=HTMLResponse)
    def agent_card(request: Request):
        return templates.TemplateResponse(request, "_agent.html", agent_ctx())

    @app.get("/agent/mini", response_class=HTMLResponse)
    def agent_mini(request: Request):
        return templates.TemplateResponse(request, "_agent_mini.html", agent_ctx())

    @app.get("/activity", response_class=HTMLResponse)
    def activity(request: Request):
        events = [{**e, "verb": EVENT_VERBS.get(e["to_state"], e["to_state"].replace("_", " ")),
                   "tone": STATE_META.get(e["to_state"], ("", "grey"))[1], "ago": _ago(e["at"], now())}
                  for e in jobs.recent_events(60) if e["to_state"] not in QUIET_EVENTS
                  # a job being tailored notes its progress without changing state
                  and not e["from_state"] == e["to_state"] == "tailoring"]
        for e in events:
            e["company"], e["title"] = e["company"] or "Unknown company", e["title"] or "Unknown role"
        return templates.TemplateResponse(request, "_activity.html", {"events": events[:16]})

    @app.get("/approve/{job_id}", response_class=HTMLResponse)
    def approve_page(request: Request, job_id: int):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404)
        return page(request, "approve.html", job=job, tab="inbox")

    @app.post("/approve/{job_id}/answer", response_class=HTMLResponse)
    def post_edit_answer(request: Request, job_id: int, key: str = Form(""), tag: str = Form(""),
                         value: list[str] = Form([]), reuse: str = Form("")):
        r = edit_fill_answer(jobs, answers_path, job_id, tag, key, CHOICE_SEP.join(value), reuse == "1")
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404)
        errors = {"stale": "This form changed. Reload to see the newest answers",
                  "refused": "This answer can't be changed now",
                  "bad_option": f"Pick one of the options for: {r.label}",
                  "too_many": f"Pick at most {choice_limit(r.label)} for: {r.label}",
                  "empty": f"Type an answer for: {r.label}"}
        ctx = {"job": job, "fill_tag": fill_tag, "fill_rows": fill_rows, "has_file": has_file}
        if r.status != "saved":
            return templates.TemplateResponse(request, "_approval.html", {**ctx, "error": errors[r.status]})
        return templates.TemplateResponse(request, "_approval.html", {**ctx, "message": f"Saved: {r.label} → {r.value}"})

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request):
        active = [j for s in JOB_TAB_STATES for j in jobs.by_state(s)]
        active += [j for s in ADDED_STATES for j in jobs.by_state(s) if j.manual]
        active.sort(key=lambda j: (j.score or 0), reverse=True)
        group = {j.id: next((g for g, states in ROLE_GROUPS.items() if j.state in states), "other") for j in active}
        tally = {g: sum(1 for v in group.values() if v == g) for g in ("you", "queued")}
        return page(request, "jobs.html", active=active, group=group, tally=tally,
                    link_only=jobs.by_state("no_description"), tab="jobs")

    def startable(job) -> bool:
        return manual.can_start(job, now(), jobs.last_event_at(job.id))

    def job_view(request: Request, job, error: str = "", typed: str = "") -> HTMLResponse:
        working = job.state == "tailoring" and not startable(job)
        # which tailoring panel the page shows: "retry" (it failed or died), "new" (never had a resume) or none
        offer = ""
        if job.state in ("tailor_failed", "tailoring") and not working:
            offer = "retry"
        elif job.state in manual.NO_RESUME:
            offer = "new"
        sent = [j for j in jobs.same_role(job.company, job.title, exclude=job.id)
                if j.state in APPLIED_STATES | {"submitting", "submit_failed"}] if job.manual else []
        return page(request, "job.html", job=job, events=jobs.events(job.id), statuses=PHONE_STATUSES,
                    changeable=job.state in CHANGEABLE_FROM, tab="jobs", working=working, offer=offer, sent=sent,
                    refill=bool(job.manual and job.state == "ready_manual" and job.url and job.ats in ADAPTERS),
                    error=error, typed=typed)

    @app.get("/job/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: int):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404)
        return job_view(request, job)

    # --- adding a job by hand -------------------------------------------------------------------

    def start_tailoring(job_id: int) -> None:
        try:
            why = "" if launch_add(job_id) else "the background process didn't start"
        except Exception as e:  # noqa: BLE001 - the job offers a retry instead of waiting forever
            why = f"{type(e).__name__}: {e}"
        if why:
            jobs.transition(job_id, "tailoring", "tailor_failed", f"couldn't start tailoring: {why}"[:500])

    def pasted(text: str) -> str:
        return text.replace("\r\n", "\n")  # as a browser posts a textarea

    def run_busy() -> bool:
        return bool(is_running())

    @app.get("/add", response_class=HTMLResponse)
    def add_page(request: Request):
        return page(request, "add.html", tab="jobs", values={}, error="")

    @app.post("/add", response_class=HTMLResponse)
    def post_add(request: Request, link: str = Form(""), description: str = Form(""), company: str = Form(""),
                 title: str = Form("")):
        try:
            job, go = manual.add(jobs, link=link, description=pasted(description), company=company, title=title,
                                 fieldqs=fieldqs, run_busy=run_busy)
        except manual.AddError as e:
            values = {"link": link, "description": description, "company": company, "title": title}
            return page(request, "add.html", tab="jobs", values=values, error=str(e))
        if go:
            start_tailoring(job.id)
        return RedirectResponse(f"/job/{job.id}", status_code=303)

    @app.post("/job/{job_id}/tailor", response_class=HTMLResponse)
    def post_tailor(request: Request, job_id: int, description: str = Form("")):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404)
        try:
            started = manual.start(jobs, job_id, pasted(description), fieldqs=fieldqs, run_busy=run_busy, now=now())
        except manual.AddError as e:
            return job_view(request, job, error=str(e), typed=description)
        if started:
            start_tailoring(job_id)
        return RedirectResponse(f"/job/{job_id}", status_code=303)

    @app.get("/job/{job_id}/progress", response_class=HTMLResponse)
    def job_progress(request: Request, job_id: int):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404)
        if job.state == "tailoring" and not startable(job):
            return templates.TemplateResponse(request, "_job_progress.html", {"job": job})
        return Response("", headers={"HX-Refresh": "true"})  # done, failed or stuck: the whole page changes

    @app.get("/applied", response_class=HTMLResponse)
    def applied_page(request: Request):
        rows = jobs.recent(APPLIED_STATES, 1000, order_by_score=False)
        tally = {s: sum(1 for j in rows if j.state == s) for s in ("interview", "offer", "rejected")}
        return page(request, "applied.html", rows=rows, last=jobs.last_event_at, tally=tally, tab="applied")

    @app.get("/application/{job_id}", response_class=HTMLResponse)
    def application_page(request: Request, job_id: int):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404)
        record = jobs.application(job_id)
        sent = fill_answers(record["answers_json"]) if record else fill_answers(job.fill)
        return page(request, "application.html", job=job, record=record, sent=sent, statuses=PHONE_STATUSES,
                    tab="applied")

    def phone_status():
        """Phone-access state for the Settings panel; None when this build has no phone control."""
        if phone is None:
            return None
        try:
            st = phone.status()
        except Exception as e:  # noqa: BLE001 - a status panel must never break the page
            st = PhoneStatus(note=f"Couldn't check Tailscale: {e}"[:200])
        if st.host:
            allowed.add(st.host)  # the phone's address must reach the app once it's switched on
        return st

    def phone_panel(request: Request, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, "_phone.html", {"phone": phone_status(), "port": port, **ctx})

    @app.post("/phone/{action}", response_class=HTMLResponse)
    def post_phone(request: Request, action: str):
        if phone is None or action not in ("on", "off"):
            raise HTTPException(404)
        try:
            phone.enable() if action == "on" else phone.disable()
        except PhoneError as e:
            return phone_panel(request, error=str(e))
        except Exception as e:  # noqa: BLE001
            return phone_panel(request, error=f"Couldn't change phone access: {e}"[:300])
        return phone_panel(request, message="Phone access is on" if action == "on" else "Phone access is off")

    @app.get("/phone", response_class=HTMLResponse)
    def get_phone(request: Request):
        if phone is None:
            raise HTTPException(404)
        return phone_panel(request)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        prefs = prefs_loader()
        today = jobs.submissions_since(_local_midnight_utc(now()))
        return page(request, "settings.html", prefs=prefs, today=today, last_run=last("last_run"),
                    last_apply=last("last_apply"), backend=os.environ.get("OPTAPPLY_LLM", "api"),
                    openable=OPENABLE if open_path else {}, tab="settings",
                    phone=phone_status(), port=port)

    @app.get("/files/{job_id}/{name}")
    def files(job_id: int, name: str):
        path = _file_path(jobs.get(job_id), name)
        if path is None:
            raise HTTPException(404)
        # never cached: an approval must show the screenshot of the form being approved
        return FileResponse(path, headers={"Cache-Control": "no-store"})

    @app.get("/preview/{job_id}/{name}")
    def preview(job_id: int, name: str):
        """A PDF (resume, cover letter) as one image of its pages, for the dashboard's viewer on a phone."""
        if name not in PREVIEW_NAMES:
            raise HTTPException(404)
        path = _file_path(jobs.get(job_id), name)
        if path is None:
            raise HTTPException(404)
        try:
            image = pdf_preview(path, render=preview_render)
        except Exception as e:  # noqa: BLE001 - the viewer offers the PDF itself instead
            log.warning("no preview of %s: %s", path, e)
            raise HTTPException(500, "couldn't render the PDF") from e
        return FileResponse(image, headers={"Cache-Control": "no-store"})

    @app.post("/reveal/{job_id}/{name}")
    def reveal(job_id: int, name: str):
        """Show a resume or cover letter in its folder on this PC (desktop app only)."""
        path = _file_path(jobs.get(job_id), name) if name in PREVIEW_NAMES else None
        if reveal_path is None or path is None:
            raise HTTPException(404)
        reveal_path(path.resolve())
        return Response(status_code=204)

    # --- schedule -------------------------------------------------------------------------------

    def schedule_ctx(**extra) -> dict:
        n = local_now()
        items = schedules.all()
        return {"schedules": items, "grid": week_grid(items), "upcoming": upcoming(items, n, limit=6),
                "today_key": DAYS[n.weekday()], "when": lambda at: _when(at, n), "tasks_available": tasks.available,
                "message": "", "error": "", **extra}

    @app.get("/schedule", response_class=HTMLResponse)
    def schedule_page(request: Request):
        return page(request, "schedule.html", tab="schedule", **schedule_ctx())

    def schedule_result(request: Request, message: str = "", error: str = ""):
        if request.headers.get("hx-request") != "true":
            return RedirectResponse("/schedule", status_code=303)
        return templates.TemplateResponse(request, "_schedule_body.html", schedule_ctx(message=message, error=error))

    @app.post("/schedule", response_class=HTMLResponse)
    async def post_schedule(request: Request):
        form = await request.form()
        try:
            s = schedules.add(str(form.get("kind", "")), [str(d) for d in form.getlist("days")],
                              str(form.get("time", "")), str(form.get("note", "")))
        except ScheduleError as e:
            return schedule_result(request, error=str(e))
        problem = tasks.register(s)
        done = f"Scheduled {s.label.lower()}: {s.days_label.lower()} at {s.time}"
        return schedule_result(request, message="" if problem else done, error=problem)

    @app.post("/schedule/sync", response_class=HTMLResponse)
    def post_schedule_sync(request: Request):
        problems = tasks.sync(schedules.all())
        return schedule_result(request, message="" if problems else "Every schedule is registered with Windows",
                               error="; ".join(problems))

    @app.post("/schedule/{sid}/toggle", response_class=HTMLResponse)
    def post_schedule_toggle(request: Request, sid: str):
        s = schedules.get(sid)
        if s is None:
            return schedule_result(request, error="That schedule is gone")
        s = schedules.update(sid, enabled=not s.enabled)
        problem = tasks.register(s)
        done = f"{'Turned on' if s.enabled else 'Paused'}: {s.label.lower()} at {s.time}"
        return schedule_result(request, message="" if problem else done, error=problem)

    @app.post("/schedule/{sid}/delete", response_class=HTMLResponse)
    def post_schedule_delete(request: Request, sid: str):
        s = schedules.delete(sid)
        if s is None:
            return schedule_result(request, error="That schedule is gone")
        problem = tasks.unregister(s)
        return schedule_result(request, message="" if problem else f"Removed {s.label.lower()} at {s.time}",
                               error=problem)

    # --- actions --------------------------------------------------------------------------------

    @app.post("/field/{qid}", response_class=HTMLResponse)
    def post_field(request: Request, qid: int, value: list[str] = Form([])):
        # A pick-several question posts one `value` per ticked box
        r = answer_field(fieldqs, jobs, answers_path, qid, CHOICE_SEP.join(value), launch_apply)
        q = r.question
        if r.status == "closed":
            return fragment(request, message=f"Already answered: {show_choices(q.answer)}" if q and q.answer
                            else "This question is closed")
        if r.status == "bad_option":
            return fragment(request, error="Pick one of: " + ", ".join(q.options), field=q)
        if r.status == "too_many":
            return fragment(request, error=f"Pick at most {choice_limit(q.label)}", field=q)
        if r.status == "empty":
            return fragment(request, error="Pick at least one" if q.kind == "multiselect" else "Type an answer first",
                            field=q)
        released = {"applying": f"All answers in — applying to {r.company} now.",
                    "next_run": f"All answers in — {r.company} will be applied in the next run."}.get(r.released, "")
        return fragment(request, message=f"Saved: {q.label} → {show_choices(r.value)}", released=released,
                        only_this_job=q.id if q.kind != "textarea" else None)

    @app.post("/field/{qid}/only-this-job", response_class=HTMLResponse)
    def post_only_this_job(request: Request, qid: int):
        ok = keep_for_job_only(fieldqs, answers_path, qid)
        return fragment(request, message="Kept for this job only" if ok else "This question is closed")

    @app.post("/tech/{qid}", response_class=HTMLResponse)
    def post_tech(request: Request, qid: int, confirmed: str = Form("")):
        if confirmed not in ("yes", "no"):
            raise HTTPException(400)
        q = questions.get(qid)
        if q is None:
            return fragment(request, message="This question is closed")
        if not answer_tech(questions, qid, confirmed == "yes", tech_answers_path):
            status = questions.get(qid).status
            return fragment(request, message=f"Already answered: {'yes' if status == 'confirmed' else 'no'}")
        return fragment(request, message=f"Saved: {q.term} at {entry(q.entry_id)} → {confirmed}")

    def _approval(request: Request, job_id: int, tag: str, approve: bool):
        r = decide_approval(jobs, job_id, tag, approve, launch_apply)
        if r.status == "stale":
            return fragment(request, error="This form changed — reload to see the newest screenshot")
        if r.status == "refused":
            return fragment(request, message="Nothing to do: this job already moved on")
        if r.status == "skipped":
            return fragment(request, message=f"Skipped {r.company}")
        return fragment(request, message=f"Submitting {r.company}…" if r.launched
                        else f"Approved {r.company} — it will be submitted when the current run ends")

    @app.post("/approve/{job_id}", response_class=HTMLResponse)
    def post_approve(request: Request, job_id: int, tag: str = Form("")):
        return _approval(request, job_id, tag, True)

    @app.post("/skip/{job_id}", response_class=HTMLResponse)
    def post_skip(request: Request, job_id: int, tag: str = Form("")):
        return _approval(request, job_id, tag, False)

    @app.post("/job/{job_id}/status", response_class=HTMLResponse)
    def post_status(request: Request, job_id: int, status: str = Form(""), from_state: str = Form("", alias="from")):
        job = jobs.get(job_id)
        if job is None or status not in PHONE_STATUSES or job.state not in CHANGEABLE_FROM:
            return fragment(request, error="Can't change this job")
        # Compare-and-set against the state the page showed: a stale page or a second tap changes nothing.
        expected = from_state or job.state
        if expected != job.state or not jobs.transition(job_id, expected, status, "dashboard"):
            current = jobs.get(job_id)
            return fragment(request, message=f"Already {current.state.replace('_', ' ')}")
        if status == "applied":
            sheet.sync_in_background(jobs)
        return fragment(request, message=f"Marked {status}")

    @app.post("/code/{job_id}", response_class=HTMLResponse)
    def post_code(request: Request, job_id: int, code: str = Form("")):
        job = jobs.get(job_id)
        code = "".join(code.split())
        if job is None or job.state != "awaiting_code":
            return fragment(request, message="This job isn't waiting for a code anymore")
        if not code:
            return fragment(request, error="Paste the code first")
        questions.set_value(f"code:{job_id}", code)  # the waiting apply run picks it up within seconds
        return fragment(request, message="Sending the code… you'll see the result on this job shortly")

    @app.post("/solve/{job_id}", response_class=HTMLResponse)
    def post_solve(request: Request, job_id: int):
        job = jobs.get(job_id)
        if not can_solve(job, jobs.last_event_at(job_id), now()):
            return fragment(request, message="This job can't be opened on your PC anymore")
        parked = job.state if job.state != "solving" else parked_state(jobs, job_id)
        # Compare-and-set first: a second tap (or a second device) can't open two windows
        if not jobs.transition(job_id, job.state, "solving", "opening the form in a window on your PC"):
            return fragment(request, message="Already opening")
        try:
            launch_solve(job_id)
        except Exception as e:  # noqa: BLE001 - put it back so the button works again
            jobs.transition(job_id, "solving", parked, f"couldn't open the window: {e}"[:300])
            return fragment(request, error="Couldn't open the browser window on your PC")
        return fragment(request, message="Opening the form in a browser window on your PC…")

    @app.post("/run", response_class=HTMLResponse)
    def post_run(request: Request):
        return fragment(request, message="Run started" if launch_run() else "A run is already in progress")

    @app.post("/scout", response_class=HTMLResponse)
    def post_scout(request: Request):
        return fragment(request, message="Scout run started" if launch_scout() else "A run is already in progress")

    @app.post("/apply", response_class=HTMLResponse)
    def post_apply(request: Request):
        return fragment(request, message="Apply run started" if launch_apply() else "A run is already in progress")

    @app.post("/claude/renew", response_class=HTMLResponse)
    def post_renew_claude(request: Request):
        try:
            started = renew_claude()
        except Exception as e:  # noqa: BLE001 - Claude Code missing or unrunnable
            return fragment(request, error=f"Couldn't start the Claude sign-in: {e}"[:300])
        if not started:
            return fragment(request, message="A Claude sign-in is already waiting in your browser")
        return fragment(request, message="Approve the sign-in in the browser tab that just opened, then run again")

    @app.post("/open/{what}", response_class=HTMLResponse)
    def post_open(request: Request, what: str):
        rel = OPENABLE.get(what)
        if open_path is None or rel is None:
            raise HTTPException(404)
        target = root / rel
        if not target.exists():
            return fragment(request, error=f"{rel} doesn't exist yet")
        open_path(target)
        return fragment(request, message=f"Opened {rel}")

    return app
