import subprocess
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from optapply import paths
from optapply.apply.fieldq import FieldQuestionStore
from optapply.discovery.prefs import Preferences
from optapply.questions import QuestionStore
from optapply.schedule import (Schedule, ScheduleError, ScheduleStore, TaskScheduler, next_fire, upcoming, validate,
                               week_grid)
from optapply.tracker import JobStore, Listing
from optapply.web.app import create_app

HOST = "127.0.0.1:8765"
SAME = {"Origin": f"http://{HOST}", "HX-Request": "true"}
WED_0900 = datetime(2026, 11, 25, 9, 0)  # a Wednesday


def done(code=0, err=""):
    return subprocess.CompletedProcess([], code, "", err)


# --- the model ---------------------------------------------------------------------------------

def test_validate_normalises_days_and_time():
    assert validate("hunt", ["Fri", "mon", "monday"], "7:05") == ("hunt", ["mon", "fri"], "07:05")
    for kind, days, time, msg in (("nap", ["mon"], "07:00", "what"), ("hunt", [], "07:00", "day"),
                                  ("hunt", ["mon"], "7pm", "time")):
        with pytest.raises(ScheduleError, match=msg):
            validate(kind, days, time)


def test_next_fire_same_day_later_next_week_and_disabled():
    s = Schedule(id="a", kind="hunt", days=["wed", "fri"], time="10:30")
    assert next_fire(s, WED_0900) == datetime(2026, 11, 25, 10, 30)
    assert next_fire(s, datetime(2026, 11, 25, 10, 30)) == datetime(2026, 11, 27, 10, 30)  # exactly now: not again
    only_wed = Schedule(id="b", kind="hunt", days=["wed"], time="08:00")
    assert next_fire(only_wed, WED_0900) == datetime(2026, 12, 2, 8, 0)
    assert next_fire(Schedule(id="c", kind="hunt", days=["wed"], time="10:00", enabled=False), WED_0900) is None


def test_upcoming_merges_schedules_soonest_first():
    a = Schedule(id="a", kind="hunt", days=["mon", "tue", "wed", "thu", "fri"], time="07:00")
    b = Schedule(id="b", kind="apply", days=["wed"], time="13:00")
    runs = upcoming([a, b], WED_0900, limit=3)
    assert [(u.schedule.id, u.at) for u in runs] == [("b", datetime(2026, 11, 25, 13, 0)),
                                                     ("a", datetime(2026, 11, 26, 7, 0)),
                                                     ("a", datetime(2026, 11, 27, 7, 0))]


def test_week_grid_and_labels():
    a = Schedule(id="a", kind="hunt", days=["mon", "tue", "wed", "thu", "fri"], time="07:00")
    b = Schedule(id="b", kind="apply", days=["mon"], time="06:00")
    off = Schedule(id="c", kind="scout", days=["mon"], time="05:00", enabled=False)
    grid = week_grid([a, b, off])
    assert [s.id for s in grid[0]["runs"]] == ["b", "a"] and grid[5]["runs"] == []
    assert a.days_label == "Weekdays" and b.days_label == "Mon"
    assert Schedule(id="d", kind="hunt", days=["sat", "sun"], time="09:00").days_label == "Weekends"


def test_store_add_update_delete_roundtrip(tmp_path):
    store = ScheduleStore(tmp_path / "s.json")
    s = store.add("scout", ["sat"], "09:15", note="  weekend  ")
    assert store.get(s.id).note == "weekend" and store.get(s.id).label == "Scout only"
    assert store.update(s.id, enabled=False).enabled is False
    with pytest.raises(ScheduleError):
        store.update(s.id, days=[])
    assert store.get(s.id).days == ["sat"]  # a bad edit changes nothing
    assert store.delete(s.id).id == s.id and store.all() == [] and store.delete(s.id) is None


def test_store_ignores_a_corrupt_file(tmp_path):
    (tmp_path / "s.json").write_text("{not json", encoding="utf-8")
    assert ScheduleStore(tmp_path / "s.json").all() == []


# --- Windows Task Scheduler --------------------------------------------------------------------

def test_register_creates_weekly_task_running_the_scheduled_module():
    calls = []
    tasks = TaskScheduler(run=lambda a: (calls.append(a), done())[1], available=True, python=r"C:\venv\pythonw.exe")
    s = Schedule(id="abc", kind="hunt", days=["fri", "mon"], time="07:30")
    assert tasks.register(s) == ""
    args = calls[0]
    assert args[:2] == ["schtasks", "/Create"] and args[args.index("/D") + 1] == "MON,FRI"
    assert args[args.index("/ST") + 1] == "07:30" and args[args.index("/TN") + 1] == r"\optapply\hunt-abc"
    assert args[args.index("/TR") + 1] == r'"C:\venv\pythonw.exe" -m optapply.scheduled hunt' and args[-1] == "/F"


def test_disabled_schedule_is_removed_and_a_missing_task_is_fine():
    calls = []
    tasks = TaskScheduler(run=lambda a: (calls.append(a), done(1, "ERROR: The system cannot find the file specified."))[1],
                          available=True, python="py")
    assert tasks.register(Schedule(id="x", kind="apply", days=["mon"], time="07:00", enabled=False)) == ""
    assert calls[0][:2] == ["schtasks", "/Delete"]


def test_register_reports_a_refusal_and_unavailable_platforms():
    tasks = TaskScheduler(run=lambda a: done(1, "ERROR: Access is denied."), available=True, python="py")
    assert "Access is denied" in tasks.register(Schedule(id="x", kind="hunt", days=["mon"], time="07:00"))
    off = TaskScheduler(run=lambda a: pytest.fail("must not run"), available=False)
    assert "Windows Task Scheduler" in off.register(Schedule(id="x", kind="hunt", days=["mon"], time="07:00"))
    assert off.unregister(Schedule(id="x", kind="hunt", days=["mon"], time="07:00")) == ""


def test_scheduled_entry_point_runs_the_kind_and_logs(monkeypatch):
    import optapply.cli as cli
    from optapply import scheduled

    seen = []
    monkeypatch.setattr(cli, "app", lambda args, standalone_mode: seen.append(args))
    assert scheduled.main(["scout"]) == 0 and seen == [["run", "--dry-run", "--notify-done"]]
    assert "scheduled scout only" in (paths.DATA / "logs" / "run.log").read_text(encoding="utf-8")
    assert scheduled.main(["bogus"]) == 2


def test_launch_scout_is_a_dry_run(tmp_path):
    from optapply.runner import RunLock, launch_scout

    spawned = []
    assert launch_scout(spawn=lambda *a, **k: spawned.append(a[0]), lock=RunLock(tmp_path / "run.lock")) is True
    assert spawned[-1][-4:] == ["optapply.cli", "run", "--dry-run", "--notify-done"]


# --- the app's schedule page, overview and activity --------------------------------------------

@pytest.fixture
def app_env(tmp_path):
    db = tmp_path / "db"
    jobs = JobStore(db)
    calls, opened = [], []
    store = ScheduleStore(tmp_path / "schedules.json")
    tasks = TaskScheduler(run=lambda a: (calls.append(a), done())[1], available=True, python="pyw")
    app = create_app(jobs=jobs, fieldqs=FieldQuestionStore(db), questions=QuestionStore(db),
                     answers_path=paths.ANSWERS,
                     prefs_loader=lambda: Preferences(roles=["backend"], categories=[], exclude_title_words=[],
                                                      preferred_locations=[]),
                     launch_run=lambda: True, launch_apply=lambda: True, launch_scout=lambda: True,
                     schedules=store, tasks=tasks, is_running=lambda: True, desktop=True,
                     open_path=opened.append, root=tmp_path,
                     now=lambda: datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc))
    return TestClient(app, base_url=f"http://{HOST}"), jobs, store, calls, opened


def test_schedule_add_toggle_delete_through_the_page(app_env):
    client, _, store, calls, _ = app_env
    r = client.post("/schedule", data={"kind": "hunt", "days": ["mon", "wed"], "time": "06:45"}, headers=SAME)
    assert r.status_code == 200 and "Scheduled full hunt" in r.text and 'id="sched"' in r.text
    s = store.all()[0]
    assert calls[-1][1] == "/Create" and s.days == ["mon", "wed"]
    assert "Paused" in client.post(f"/schedule/{s.id}/toggle", headers=SAME).text and calls[-1][1] == "/Delete"
    assert store.get(s.id).enabled is False
    assert "Removed" in client.post(f"/schedule/{s.id}/delete", headers=SAME).text and store.all() == []
    assert "Pick at least one day" in client.post("/schedule", data={"kind": "hunt", "time": "06:45"}, headers=SAME).text
    assert "gone" in client.post("/schedule/nope/toggle", headers=SAME).text


def test_schedule_page_and_overview_show_the_next_run(app_env):
    client, _, store, _, _ = app_env
    store.add("apply", ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "23:59")
    html = client.get("/schedule").text
    assert "Apply queued" in html and "23:59" in html and "Coming up" in html
    overview = client.get("/").text
    assert "Agent working" in overview and "Overview" in overview


def test_schedule_posts_need_the_apps_origin(app_env):
    client, _, store, _, _ = app_env
    r = client.post("/schedule", data={"kind": "hunt", "days": ["mon"], "time": "06:45"},
                    headers={"Origin": "http://evil.example", "HX-Request": "true"})
    assert r.status_code == 403 and store.all() == []


def test_activity_feed_names_what_happened(app_env):
    client, jobs, _, _, _ = app_env
    j = jobs.add(Listing(simplify_id="1", company="Ramp", title="Software Engineer", locations=["NYC"],
                         url="https://jobs.example/1"), "ashby")
    jobs.set_state(j.id, "described")
    jobs.set_state(j.id, "ready_auto")
    html = client.get("/activity").text
    assert "Tailored a resume" in html and "Found a new role" in html and "Ramp" in html
    assert "Read the description" not in html  # quiet events stay out of the feed


def test_open_only_allows_known_files(app_env, tmp_path):
    client, _, _, _, opened = app_env
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "preferences.yaml").write_text("x", encoding="utf-8")
    assert "Opened" in client.post("/open/preferences", headers=SAME).text and opened == [tmp_path / "profile" / "preferences.yaml"]
    assert client.post("/open/..%2F..%2Fwindows", headers=SAME).status_code == 404
    assert "doesn" in client.post("/open/answers", headers=SAME).text and len(opened) == 1


def test_open_is_off_outside_the_desktop_app(tmp_path):
    db = tmp_path / "db"
    app = create_app(jobs=JobStore(db), fieldqs=FieldQuestionStore(db), questions=QuestionStore(db),
                     answers_path=paths.ANSWERS, prefs_loader=lambda: None, launch_run=lambda: True,
                     launch_apply=lambda: True)
    client = TestClient(app, base_url=f"http://{HOST}")
    assert client.post("/open/preferences", headers=SAME).status_code == 404
