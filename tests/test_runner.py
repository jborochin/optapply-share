import os

from optapply.runner import RunLock, launch_run


def test_lock_blocks_a_second_holder_and_frees_on_release(tmp_path):
    p = tmp_path / "run.lock"
    a = RunLock(p)
    assert a.acquire()
    b = RunLock(p)
    assert b.is_held() and not b.acquire()
    a.release()
    assert not b.is_held() and b.acquire()
    b.release()


def test_leftover_file_without_a_live_holder_is_not_a_lock(tmp_path):
    p = tmp_path / "run.lock"
    p.write_text("4242", encoding="utf-8")  # e.g. left behind by a crashed run whose PID was reused
    lock = RunLock(p)
    assert not lock.is_held() and lock.acquire()
    lock.release()


def test_launch_respects_lock(tmp_path):
    spawned = []
    held = RunLock(tmp_path / "run.lock")
    held.acquire()
    assert launch_run(spawn=lambda *a, **k: spawned.append(a), lock=RunLock(tmp_path / "run.lock")) is False
    held.release()
    assert launch_run(spawn=lambda *a, **k: spawned.append(a[0]), lock=RunLock(tmp_path / "run.lock")) is True
    assert spawned[-1][-3:] == ["optapply.cli", "run", "--notify-done"]


def test_context_manager_releases(tmp_path):
    p = tmp_path / "run.lock"
    with RunLock(p) as lock:
        assert lock.acquired and RunLock(p).is_held()
    assert not RunLock(p).is_held()


def test_leftover_file_naming_a_live_unrelated_process_is_not_a_lock(tmp_path):
    p = tmp_path / "run.lock"
    p.write_text(str(os.getppid()), encoding="utf-8")  # a PID that is alive but holds no lock (PID reuse)
    lock = RunLock(p)
    assert not lock.is_held() and lock.acquire()
    lock.release()


def test_lock_held_by_another_process_and_freed_when_it_dies(tmp_path):
    import subprocess
    import sys
    import time

    p = tmp_path / "run.lock"
    code = ("import sys, time; from optapply.runner import RunLock; "
            "l = RunLock(sys.argv[1]); print(l.acquire(), flush=True); time.sleep(30)")
    child = subprocess.Popen([sys.executable, "-c", code, str(p)], stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "True"
        assert RunLock(p).is_held() and not RunLock(p).acquire()
    finally:
        child.kill()
        child.wait()
    time.sleep(0.2)
    assert not RunLock(p).is_held()  # the OS released it when the process died


def test_launch_apply_respects_lock(tmp_path):
    from optapply.runner import launch_apply

    spawned = []
    held = RunLock(tmp_path / "run.lock")
    held.acquire()
    assert launch_apply(spawn=lambda *a, **k: spawned.append(a), lock=RunLock(tmp_path / "run.lock")) is False
    held.release()
    assert launch_apply(spawn=lambda *a, **k: spawned.append(a[0]), lock=RunLock(tmp_path / "run.lock")) is True
    assert spawned[-1][-3:] == ["optapply.cli", "apply", "--notify-done"]
