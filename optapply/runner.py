"""One run at a time, one Telegram poller at a time, and launching a run in the background for /run.

Locks are operating-system file locks held on an open handle: the OS releases them when the process
exits for any reason (crash, kill, reboot), so a leftover lock file never blocks anything and a reused
PID can't make a dead run look alive.
"""
import os
import subprocess
import sys
from pathlib import Path

from optapply import paths

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class FileLock:
    """A non-blocking exclusive lock on `path`, held until release() or process exit."""

    default_name = "file.lock"

    def __init__(self, path: Path | None = None):
        self.path = Path(path or paths.DATA / self.default_name)
        self._fd: int | None = None

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT)
        if not _try_lock(fd):
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())  # informational only
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            _unlock(self._fd)
        finally:
            os.close(self._fd)
            self._fd = None

    def is_held(self) -> bool:
        """True if some other handle (this or another process) holds the lock right now."""
        if self._fd is not None:
            return True
        if not self.path.exists():
            return False
        probe = FileLock(self.path)
        if probe.acquire():
            probe.release()
            return False
        return True

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


class RunLock(FileLock):
    """Held by `optapply run` for its whole duration."""

    default_name = "run.lock"


class ListenLock(FileLock):
    """Held by `optapply listen`; while it's held, runs leave Telegram polling to the listener."""

    default_name = "listen.lock"


def _launch(command: str | list[str], log_name: str, spawn, lock: RunLock | None) -> bool:
    lock = lock or RunLock()
    if lock.is_held():
        return False
    log_path = paths.DATA / "logs" / log_name
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    with open(log_path, "ab") as log:
        args = [command] if isinstance(command, str) else command
        spawn([sys.executable, "-m", "optapply.cli", *args, "--notify-done"], cwd=str(paths.ROOT),
              stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
    return True


def launch_run(spawn=subprocess.Popen, lock: RunLock | None = None) -> bool:
    """Start `optapply run --notify-done` in the background. False if a run is already in progress."""
    return _launch("run", "run.log", spawn, lock)


def launch_apply(spawn=subprocess.Popen, lock: RunLock | None = None) -> bool:
    """Start `optapply apply --notify-done` (apply stage only) in the background. Shares the run lock."""
    return _launch("apply", "apply.log", spawn, lock)


def launch_scout(spawn=subprocess.Popen, lock: RunLock | None = None) -> bool:
    """Start `optapply run --dry-run` (find and score new roles, no resumes or applications) in the background."""
    return _launch(["run", "--dry-run"], "run.log", spawn, lock)


def launch_solve(job_id: int, spawn=subprocess.Popen) -> bool:
    """Start `optapply solve <job_id>`: a visible browser window on this PC, the form filled, for the owner to finish.
    Takes no run lock: it only watches the owner's own submission."""
    return _detach(["solve", str(job_id)], "solve.log", spawn)


def launch_add(job_id: int, spawn=subprocess.Popen) -> bool:
    """Start `optapply add-job <job_id>`: tailor a job the owner added. Takes no run lock; it has the job's own."""
    return _detach(["add-job", str(job_id)], "add.log", spawn)


def _detach(args: list[str], log_name: str, spawn) -> bool:
    log_path = paths.DATA / "logs" / log_name
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if sys.platform == "win32":
        # No console of its own; the browser window still shows on the desktop of the session that started it
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    with open(log_path, "ab") as log:
        spawn([sys.executable, "-m", "optapply.cli", *args], cwd=str(paths.ROOT),
              stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, creationflags=flags)
    return True


def run_in_progress() -> bool:
    """True while a run or apply pass (started anywhere: the app, a schedule, Telegram) holds the run lock."""
    return RunLock().is_held()
