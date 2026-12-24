"""When the agents run: schedules the owner sets in the desktop app, registered with Windows Task Scheduler.

data/schedules.json is the source of truth. Every enabled schedule becomes one task in the Task Scheduler
folder \\optapply\\ that runs `pythonw -m optapply.scheduled <kind>`, so runs happen at their times even
when the app is closed. A disabled or deleted schedule has no task. Runs still share the run lock, so
two schedules that meet (or a schedule and a Run now) never overlap: the second one does nothing.
"""
import json
import secrets
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from optapply import paths

Kind = Literal["hunt", "scout", "apply"]
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# What each kind runs and how the app names it.
KINDS: dict[str, dict] = {
    "hunt": {"label": "Full hunt", "short": "full hunt", "args": ["run"], "log": "run.log",
             "about": "Find new roles, score them, tailor resumes and fill applications"},
    "scout": {"label": "Scout only", "short": "scout", "args": ["run", "--dry-run"], "log": "run.log",
              "about": "Find and score new roles; no resumes, no applications"},
    "apply": {"label": "Apply queued", "short": "apply run", "args": ["apply"], "log": "apply.log",
              "about": "Fill applications for roles already tailored and waiting"},
}
TASK_FOLDER = "optapply"


@dataclass
class Schedule:
    id: str
    kind: Kind
    days: list[str]
    time: str  # "HH:MM", local time
    enabled: bool = True
    note: str = ""

    @property
    def label(self) -> str:
        return KINDS[self.kind]["label"]

    @property
    def days_label(self) -> str:
        days = [d for d in DAYS if d in self.days]
        if len(days) == 7:
            return "Every day"
        if days == list(DAYS[:5]):
            return "Weekdays"
        if days == list(DAYS[5:]):
            return "Weekends"
        return ", ".join(d.capitalize() for d in days)

    @property
    def task_name(self) -> str:
        return f"\\{TASK_FOLDER}\\{self.kind}-{self.id}"


class ScheduleError(ValueError):
    pass


def validate(kind: str, days: list[str], time: str) -> tuple[Kind, list[str], str]:
    if kind not in KINDS:
        raise ScheduleError("Pick what the agent should do")
    days = [d for d in DAYS if d in {x.strip().lower()[:3] for x in days}]
    if not days:
        raise ScheduleError("Pick at least one day")
    try:
        t = datetime.strptime(time.strip(), "%H:%M")
    except ValueError:
        raise ScheduleError("Use a time like 07:30") from None
    return kind, days, f"{t.hour:02d}:{t.minute:02d}"  # type: ignore[return-value]


def next_fire(s: Schedule, now: datetime) -> datetime | None:
    """The next local time this schedule runs after `now` (a naive or aware local datetime)."""
    if not s.enabled or not s.days:
        return None
    hour, minute = (int(x) for x in s.time.split(":"))
    for ahead in range(8):
        day = now + timedelta(days=ahead)
        at = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if DAYS[at.weekday()] in s.days and at > now:
            return at
    return None


class ScheduleStore:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or paths.DATA / "schedules.json")

    def all(self) -> list[Schedule]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError:
            return []
        out = []
        for item in raw:
            try:
                out.append(Schedule(**item))
            except TypeError:
                continue
        return out

    def get(self, sid: str) -> Schedule | None:
        return next((s for s in self.all() if s.id == sid), None)

    def _write(self, items: list[Schedule]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(s) for s in items], indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, kind: str, days: list[str], time: str, note: str = "") -> Schedule:
        kind, days, time = validate(kind, days, time)
        s = Schedule(id=secrets.token_hex(3), kind=kind, days=days, time=time, note=note.strip()[:60])
        self._write([*self.all(), s])
        return s

    def update(self, sid: str, **changes) -> Schedule | None:
        items = self.all()
        for i, s in enumerate(items):
            if s.id == sid:
                if {"kind", "days", "time"} & changes.keys():
                    kind, days, time = validate(changes.get("kind", s.kind), changes.get("days", s.days),
                                                changes.get("time", s.time))
                    changes.update(kind=kind, days=days, time=time)
                items[i] = Schedule(**{**asdict(s), **changes})
                self._write(items)
                return items[i]
        return None

    def delete(self, sid: str) -> Schedule | None:
        items = self.all()
        gone = next((s for s in items if s.id == sid), None)
        if gone:
            self._write([s for s in items if s.id != sid])
        return gone


def _pythonw() -> str:
    """The venv's pythonw.exe (no console window pops up when a task fires), else this interpreter."""
    exe = Path(sys.executable)
    windowless = exe.with_name("pythonw.exe")
    return str(windowless if windowless.exists() else exe)


def _run_hidden(args: list[str]) -> subprocess.CompletedProcess:
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.run(args, capture_output=True, text=True, timeout=20, creationflags=flags)


class TaskScheduler:
    """Keeps Windows Task Scheduler in step with the saved schedules. `run` is injectable for tests."""

    def __init__(self, run: Callable[[list[str]], subprocess.CompletedProcess] = _run_hidden,
                 available: bool | None = None, python: str | None = None):
        self._run = run
        self.available = sys.platform == "win32" if available is None else available
        self.python = python or _pythonw()

    def action(self, s: Schedule) -> str:
        return f'"{self.python}" -m optapply.scheduled {s.kind}'

    def register(self, s: Schedule) -> str:
        """Create or replace the task for `s` (or remove it if disabled). Returns an error line, or ""."""
        if not self.available:
            return "Scheduling uses Windows Task Scheduler, which isn't available on this computer"
        if not s.enabled:
            return self.unregister(s)
        days = ",".join(d.upper() for d in DAYS if d in s.days)
        r = self._run(["schtasks", "/Create", "/SC", "WEEKLY", "/D", days, "/ST", s.time, "/TN", s.task_name,
                       "/TR", self.action(s), "/F"])
        return "" if r.returncode == 0 else f"Task Scheduler refused it: {(r.stderr or r.stdout).strip()[:200]}"

    def unregister(self, s: Schedule) -> str:
        if not self.available:
            return ""
        r = self._run(["schtasks", "/Delete", "/TN", s.task_name, "/F"])
        missing = "cannot find" in (r.stderr or "").lower() or "does not exist" in (r.stderr or "").lower()
        return "" if r.returncode == 0 or missing else f"Couldn't remove the task: {(r.stderr or r.stdout).strip()[:200]}"

    def sync(self, schedules: list[Schedule]) -> list[str]:
        """Register every schedule again (after a move of the project folder or a new venv)."""
        return [e for e in (self.register(s) for s in schedules) if e]


@dataclass
class Upcoming:
    schedule: Schedule
    at: datetime


def upcoming(schedules: list[Schedule], now: datetime, limit: int = 5) -> list[Upcoming]:
    """The next runs across all schedules, soonest first (each schedule may appear more than once)."""
    out: list[Upcoming] = []
    for s in schedules:
        cursor = now
        for _ in range(limit):
            at = next_fire(s, cursor)
            if at is None:
                break
            out.append(Upcoming(s, at))
            cursor = at
    out.sort(key=lambda u: u.at)
    return out[:limit]


def week_grid(schedules: list[Schedule]) -> list[dict]:
    """Mon..Sun, each with the enabled runs that day ordered by time: the Schedule page's week strip."""
    grid = [{"day": d, "runs": []} for d in DAYS]
    for s in schedules:
        if not s.enabled:
            continue
        for cell in grid:
            if cell["day"] in s.days:
                cell["runs"].append(s)
    for cell in grid:
        cell["runs"].sort(key=lambda s: s.time)
    return grid


__all__ = ["DAYS", "KINDS", "Schedule", "ScheduleError", "ScheduleStore", "TaskScheduler", "Upcoming", "next_fire",
           "upcoming", "validate", "week_grid"]
