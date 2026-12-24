from typer.testing import CliRunner

from optapply import cli, paths
from optapply.cli import app
from optapply.profile.models import load_master
from optapply.resume.plan import baseline_plan

runner = CliRunner()


def test_check_profile_ok():
    r = runner.invoke(app, ["check-profile"])
    assert r.exit_code == 0 and "profile OK: 3 experiences, 7 projects" in r.output


def test_tailor_writes_outputs(tmp_path, monkeypatch):
    plan = baseline_plan(load_master(paths.MASTER))

    class FakeLLM:
        def parse(self, **kwargs):
            return plan

    monkeypatch.setattr(cli, "make_llm", lambda model, effort: FakeLLM())
    jd = tmp_path / "jd.txt"
    jd.write_text("Backend Java role", encoding="utf-8")
    out = tmp_path / "out"
    r = runner.invoke(app, ["tailor", str(jd), "--company", "Acme", "--title", "SWE", "--out", str(out)])
    assert r.exit_code == 0, r.output
    assert (out / "plan.json").exists() and (out / "Alex_Sample_Resume.pdf").exists()


def test_failed_tailor_leaves_no_stale_resume(tmp_path, monkeypatch):
    from optapply.resume.fit import FitError

    out = tmp_path / "out"
    out.mkdir()
    for name in ("Alex_Sample_Resume.pdf", "Alex_Sample_Resume.tex", "plan.json"):
        (out / name).write_text("from an earlier job", encoding="utf-8")
    plan = baseline_plan(load_master(paths.MASTER))

    class FakeLLM:
        def parse(self, **kwargs):
            return plan

    def failing_fit(*args, **kwargs):
        raise FitError("too long")

    monkeypatch.setattr(cli, "make_llm", lambda model, effort: FakeLLM())
    monkeypatch.setattr(cli, "fit_one_page", failing_fit)
    jd = tmp_path / "jd.txt"
    jd.write_text("role", encoding="utf-8")
    r = runner.invoke(app, ["tailor", str(jd), "--company", "Acme", "--title", "SWE", "--out", str(out)])
    assert r.exit_code == 1
    assert sorted(p.name for p in out.iterdir()) == []


def test_tailor_queues_question_without_telegram(tmp_path, monkeypatch):
    from optapply.questions import QuestionStore
    from optapply.resume.plan import BulletPick

    p = load_master(paths.MASTER)
    plan = baseline_plan(p)
    plan.experience[0].bullets[0] = BulletPick(
        id="northwind-1", rewrite="Built a shipment-tracking service with Kafka for 30+ Northwind Fleet microservices")

    class FakeLLM:
        def parse(self, **kwargs):
            return plan

    store = QuestionStore(tmp_path / "q.db")
    monkeypatch.setattr(cli, "make_llm", lambda model, effort: FakeLLM())
    monkeypatch.setattr(cli, "make_notifier", lambda: None)
    monkeypatch.setattr(cli, "make_store", lambda: store)
    jd = tmp_path / "jd.txt"
    jd.write_text("We use Kafka", encoding="utf-8")
    r = runner.invoke(app, ["tailor", str(jd), "--company", "Acme", "--title", "SWE", "--out", str(tmp_path / "o")])
    assert r.exit_code == 0, r.output
    assert "asked (Telegram not configured" in r.output and "Kafka at Northwind Inc." in r.output
    r2 = runner.invoke(app, ["questions"])
    assert "Kafka at Northwind Inc." in r2.output and "Acme / SWE" in r2.output


def test_listen_requires_telegram(monkeypatch):
    monkeypatch.setattr(cli, "make_notifier", lambda: None)
    r = runner.invoke(app, ["listen", "--once"])
    assert r.exit_code == 1 and "Telegram not configured" in r.output


def test_listen_says_it_is_listening_and_traces_updates(tmp_path, monkeypatch):
    from optapply.notify import Command

    class N:
        trace = None

        def poll(self, timeout=0):
            self.trace("received /help")
            return [Command("help", "")]

        def send_text(self, text, buttons=None):
            return 1

    n = N()
    monkeypatch.setattr(cli, "make_notifier", lambda: n)
    r = runner.invoke(app, ["listen", "--once"])
    assert r.exit_code == 0, r.output
    assert "listening for Telegram messages" in r.output
    assert "received /help" in r.output and "replied to /help" in r.output


def test_listen_backs_off_when_telegram_is_down(tmp_path):
    from optapply.notify.telegram import NotifyError
    from optapply.questions import QuestionStore

    class Down:
        def poll(self, timeout=0):
            raise NotifyError("no network")

    sleeps = []
    cli._listen_loop(QuestionStore(tmp_path / "q.db"), Down(), once=False, sleep=sleeps.append, max_cycles=4)
    assert sleeps == [5, 10, 20, 40]


def test_run_mark_and_jobs(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from pathlib import Path

    import httpx

    from optapply.discovery.describe import Fetcher
    from optapply.discovery.score import JobScore
    from optapply.resume.fit import FitResult

    now = datetime.now(timezone.utc).timestamp()
    row = dict(id="1", company_name="Acme", title="Software Engineer", locations=["Denver, CO"], category="Software",
               url="https://careers-acme.icims.com/jobs/1", date_posted=now - 3600, active=True, is_visible=True)
    page = '<script type="application/ld+json">{"@type": "JobPosting", "description": "Java"}</script>'
    plan = baseline_plan(load_master(paths.MASTER))

    class Scorer:
        def parse(self, **kw):
            return JobScore(score=70, reason="good", dealbreakers=[])

    class Tailor:
        def parse(self, **kw):
            return plan

    def fake_fit(p, pl, out_dir):
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        return FitResult(plan=pl, pdf=Path(out_dir) / "r.pdf", dropped=[])

    monkeypatch.setattr(paths, "DATA", tmp_path / "data")
    monkeypatch.setattr(cli, "fetch_raw_listings", lambda url: [row])
    monkeypatch.setattr(cli, "make_fetcher", lambda: Fetcher(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page))), sleep=lambda s: None))
    monkeypatch.setattr(cli, "make_scorer", lambda: Scorer())
    monkeypatch.setattr(cli, "make_llm", lambda model, effort: Tailor())
    monkeypatch.setattr(cli, "fit_one_page", fake_fit)
    r = runner.invoke(app, ["run"])
    assert r.exit_code == 0, r.output
    assert "tailored 1" in r.output
    r = runner.invoke(app, ["jobs"])
    assert "ready_manual" in r.output and "75" in r.output and "Acme — Software Engineer" in r.output
    r = runner.invoke(app, ["mark", "1", "applied"])
    assert r.exit_code == 0 and "ready_manual → applied" in r.output
    assert runner.invoke(app, ["mark", "1", "bogus"]).exit_code == 2
    assert runner.invoke(app, ["mark", "99", "applied"]).exit_code == 1


def test_schedule_prints_task_command():
    r = runner.invoke(app, ["schedule"])
    assert "schtasks /Create /SC DAILY /ST 07:00 /TN optapply-daily" in r.output and r"Scripts\optapply.exe run" in r.output


def test_run_records_failure_in_last_run(monkeypatch):
    import json

    from optapply.questions import QuestionStore

    def boom(url):
        raise RuntimeError("listings down")

    monkeypatch.setattr(cli, "fetch_raw_listings", boom)
    r = runner.invoke(app, ["run"])
    assert r.exit_code == 1
    last = json.loads(QuestionStore().get_value("last_run"))
    assert last["ok"] is False and "listings down" in last["error"]


def test_run_skips_when_locked(monkeypatch):
    from optapply.runner import RunLock

    lock = RunLock()
    lock.acquire()
    try:
        r = runner.invoke(app, ["run"])
    finally:
        lock.release()
    assert r.exit_code == 0 and "another run is in progress" in r.output


def test_notify_done_reports_failure(monkeypatch):
    sent = []

    class N:
        def send_text(self, text, buttons=None):
            sent.append(text)
            return 1

        def poll(self, timeout=0):
            return []

    def boom(url):
        raise RuntimeError("listings down")

    monkeypatch.setattr(cli, "make_notifier", lambda: N())
    monkeypatch.setattr(cli, "fetch_raw_listings", boom)
    runner.invoke(app, ["run", "--notify-done"])
    assert any(t.startswith("Run failed:") and "listings down" in t for t in sent)


def test_autostart_prints_logon_task():
    r = runner.invoke(app, ["autostart"])
    assert "/SC ONLOGON /TN optapply-listen" in r.output and r"Scripts\optapply.exe listen" in r.output


def test_listen_survives_unexpected_errors(tmp_path):
    from optapply.questions import QuestionStore

    class Broken:
        def poll(self, timeout=0):
            raise RuntimeError("database is locked")

    sleeps = []
    cli._listen_loop(QuestionStore(tmp_path / "q.db"), Broken(), once=False, sleep=sleeps.append, max_cycles=3)
    assert sleeps == [5, 10, 20]


def test_run_leaves_telegram_to_a_running_listener(monkeypatch):
    from optapply.runner import ListenLock

    polled = []

    class N:
        def poll(self, timeout=0):
            polled.append(timeout)
            return []

        def send_text(self, text, buttons=None):
            return 1

    def boom(url):
        raise RuntimeError("stop here")

    monkeypatch.setattr(cli, "make_notifier", lambda: N())
    monkeypatch.setattr(cli, "fetch_raw_listings", boom)
    with ListenLock():
        runner.invoke(app, ["run"])
    assert polled == []
    runner.invoke(app, ["run"])
    assert polled  # no listener: the run drains answers itself


def test_apply_command_runs_stage_with_lock(monkeypatch):
    import json

    from optapply.apply.stage import ApplyReport
    from optapply.questions import QuestionStore
    from optapply.runner import RunLock

    seen = {}

    def fake_stage(notifier, jobs, only_job=None, max_jobs=None, **kw):
        seen.update(only_job=only_job, max_jobs=max_jobs, locked=RunLock().is_held())
        return ApplyReport(submitted=1, awaiting=2)

    monkeypatch.setattr(cli, "apply_stage", fake_stage)
    r = runner.invoke(app, ["apply", "--job", "4", "--max", "2"])
    assert r.exit_code == 0, r.output
    assert seen == {"only_job": 4, "max_jobs": 2, "locked": True} and "submitted 1 | awaiting approval 2" in r.output
    last = json.loads(QuestionStore().get_value("last_apply"))
    assert last["ok"] and "submitted 1" in last["summary"]


def test_apply_skips_when_locked(monkeypatch):
    from optapply.runner import RunLock

    monkeypatch.setattr(cli, "apply_stage", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran")))
    lock = RunLock()
    lock.acquire()
    try:
        r = runner.invoke(app, ["apply"])
    finally:
        lock.release()
    assert r.exit_code == 0 and "another run is in progress" in r.output


def test_apply_notify_done(monkeypatch):
    from optapply.apply.stage import ApplyReport

    sent = []

    class N:
        def send_text(self, text, buttons=None):
            sent.append(text)
            return 1

    monkeypatch.setattr(cli, "make_notifier", lambda: N())
    monkeypatch.setattr(cli, "ListenLock", lambda: type("L", (), {"is_held": lambda self: True})())
    monkeypatch.setattr(cli, "apply_stage", lambda *a, **k: ApplyReport(submitted=3))
    r = runner.invoke(app, ["apply", "--notify-done"])
    assert r.exit_code == 0, r.output
    assert sent[-1].startswith("Apply run finished: submitted 3")


def test_run_includes_apply_summary(monkeypatch):
    from optapply.apply.stage import ApplyReport

    calls = []
    monkeypatch.setattr(cli, "fetch_raw_listings", lambda url: [])
    monkeypatch.setattr(cli, "make_fetcher", lambda: None)
    monkeypatch.setattr(cli, "make_scorer", lambda: None)
    monkeypatch.setattr(cli, "make_llm", lambda model, effort: None)
    monkeypatch.setattr(cli, "apply_stage", lambda *a, **k: calls.append(1) or ApplyReport(deferred=2))
    r = runner.invoke(app, ["run"])
    assert r.exit_code == 0, r.output
    assert calls == [1] and "deferred 2" in r.output
    r = runner.invoke(app, ["run", "--dry-run"])
    assert calls == [1]  # a dry run scores only: no applying


def test_setup_browser_invokes_playwright(monkeypatch):
    import subprocess

    seen = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **k: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    r = runner.invoke(app, ["setup-browser"])
    assert r.exit_code == 0 and seen[0][-3:] == ["playwright", "install", "chromium"]


def test_playwright_session_smoke(tmp_path):
    from pathlib import Path

    import pytest

    pytest.importorskip("playwright")
    from optapply.apply.browser import BrowserPool

    pool = BrowserPool()
    try:
        try:
            s = pool.new_session()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"Chromium not available: {e}")
        html, url = s.open((Path(__file__).parent / "fixtures" / "forms" / "local_form.html").as_uri())
        assert "application-form" in html and s.challenge() is None
        s.screenshot(tmp_path / "shot.png")
        assert (tmp_path / "shot.png").stat().st_size > 1000
        s.close()
    finally:
        pool.close()


def test_quiet_alert_rules():
    sent = []

    class N:
        def send_text(self, text, buttons=None):
            sent.append(text)
            return 1

    url = "https://pc.tail.ts.net"
    assert cli.quiet_alert(N(), 3, url) and sent[-1] == f"optapply · 3 things need you\n{url}"
    assert not cli.quiet_alert(N(), 0, url) and len(sent) == 1
    assert cli.quiet_alert(N(), 0, url, failed="RuntimeError: listings down")
    assert sent[-1] == f"optapply · Run failed: RuntimeError: listings down\n{url}"
    assert cli.quiet_alert(N(), 1, url, failed="x") and "1 thing needs you" in sent[-1] and "Run failed: x" in sent[-1]
    assert not cli.quiet_alert(None, 5, url)


def test_quiet_run_sends_one_message(monkeypatch):
    from optapply.apply.stage import ApplyReport

    sent, stage_notifiers = [], []

    class N:
        def send_text(self, text, buttons=None):
            sent.append(text)
            return 1

        def send_digest(self, jobs, auto_count):
            raise AssertionError("no digest in quiet mode")

        def poll(self, timeout=0):
            return []

    monkeypatch.setenv("DASHBOARD_URL", "https://pc.tail.ts.net")
    monkeypatch.setattr(cli, "make_notifier", lambda: N())
    monkeypatch.setattr(cli, "fetch_raw_listings", lambda url: [])
    monkeypatch.setattr(cli, "make_fetcher", lambda: None)
    monkeypatch.setattr(cli, "make_scorer", lambda: None)
    monkeypatch.setattr(cli, "make_llm", lambda model, effort: None)
    monkeypatch.setattr(cli, "needs_you", lambda: 2)
    monkeypatch.setattr(cli, "apply_stage", lambda notifier, jobs, **k: stage_notifiers.append(notifier) or ApplyReport())
    r = runner.invoke(app, ["run", "--notify-done"])
    assert r.exit_code == 0, r.output
    assert sent == ["optapply · 2 things need you\nhttps://pc.tail.ts.net"] and stage_notifiers == [None]


def test_quiet_listener_skips_resends(tmp_path, monkeypatch):
    from optapply.questions import QuestionStore

    calls = []
    monkeypatch.setenv("DASHBOARD_URL", "https://pc.tail.ts.net")
    monkeypatch.setattr(cli, "_drain_answers", lambda *a, **k: True)
    monkeypatch.setattr(cli, "send_due", lambda *a, **k: calls.append("send_due"))
    monkeypatch.setattr(cli, "make_review", lambda n: type("R", (), {"resend_due": lambda self: calls.append("resend")})())
    cli._listen_loop(QuestionStore(tmp_path / "q.db"), object(), once=True)
    assert calls == []
    monkeypatch.delenv("DASHBOARD_URL")
    cli._listen_loop(QuestionStore(tmp_path / "q.db"), object(), once=True)
    assert calls == ["send_due", "resend"]


def test_serve_binds_loopback_only(monkeypatch):
    import uvicorn

    seen = {}
    monkeypatch.setattr(cli, "tailscale_host", lambda: None)
    monkeypatch.setattr(uvicorn, "run", lambda app_, host, port, **k: seen.update(host=host, port=port, app=app_))
    r = runner.invoke(app, ["serve"])
    assert r.exit_code == 0, r.output
    assert seen["host"] == "127.0.0.1" and seen["port"] == 8765 and seen["app"] is not None
    assert "tailscale serve --bg 8765" in r.output


def test_autostart_prints_both_tasks():
    r = runner.invoke(app, ["autostart"])
    assert "/TN optapply-listen" in r.output and "/TN optapply-serve" in r.output and r"Scripts\optapply.exe serve" in r.output


def test_quiet_alert_includes_submissions():
    sent = []

    class N:
        def send_text(self, text, buttons=None):
            sent.append(text)
            return 1

    assert cli.quiet_alert(N(), 0, "https://u", submitted=2) and sent[-1] == "optapply · Submitted today: 2\nhttps://u"
    cli.quiet_alert(N(), 1, "https://u", submitted=1)
    assert sent[-1] == "optapply · 1 thing needs you\nSubmitted today: 1\nhttps://u"


def test_quiet_apply_run_alerts_only_on_change_or_failure(monkeypatch):
    from optapply.apply.stage import ApplyReport

    sent, counts = [], iter([3, 3])

    class N:
        def send_text(self, text, buttons=None):
            sent.append(text)
            return 1

    monkeypatch.setenv("DASHBOARD_URL", "https://u")
    monkeypatch.setattr(cli, "make_notifier", lambda: N())
    monkeypatch.setattr(cli, "ListenLock", lambda: type("L", (), {"is_held": lambda self: True})())
    monkeypatch.setattr(cli, "needs_you", lambda: next(counts))
    monkeypatch.setattr(cli, "apply_stage", lambda *a, **k: ApplyReport())
    assert runner.invoke(app, ["apply", "--notify-done"]).exit_code == 0 and sent == []  # nothing new: quiet
    counts = iter([3, 4])
    monkeypatch.setattr(cli, "needs_you", lambda: next(counts))
    runner.invoke(app, ["apply", "--notify-done"])
    assert sent == ["optapply · 4 things need you\nhttps://u"]


def test_apply_crash_inside_run_is_reported_as_failure(monkeypatch):
    sent = []

    class N:
        def send_text(self, text, buttons=None):
            sent.append(text)
            return 1

        def poll(self, timeout=0):
            return []

    def broken(*a, **k):
        raise RuntimeError("playwright missing")

    monkeypatch.setenv("DASHBOARD_URL", "https://u")
    monkeypatch.setattr(cli, "make_notifier", lambda: N())
    monkeypatch.setattr(cli, "fetch_raw_listings", lambda url: [])
    monkeypatch.setattr(cli, "make_fetcher", lambda: None)
    monkeypatch.setattr(cli, "make_scorer", lambda: None)
    monkeypatch.setattr(cli, "make_llm", lambda model, effort: None)
    monkeypatch.setattr(cli, "needs_you", lambda: 0)
    monkeypatch.setattr(cli, "apply_stage", broken)
    runner.invoke(app, ["run"])
    assert sent and "Apply failed: RuntimeError: playwright missing" in sent[-1]


def test_serve_allows_this_pcs_tailscale_name(monkeypatch):
    import uvicorn
    from fastapi.testclient import TestClient

    seen = {}
    monkeypatch.setattr(cli, "tailscale_host", lambda: "mypc.tail1234.ts.net")
    monkeypatch.setattr(uvicorn, "run", lambda app_, host, port, **k: seen.update(app=app_))
    runner.invoke(app, ["serve"])
    assert TestClient(seen["app"], base_url="https://mypc.tail1234.ts.net").get("/").status_code == 200
    assert TestClient(seen["app"], base_url="https://other.example").get("/").status_code == 403


def test_tailscale_host_parses_status_json(monkeypatch):
    import subprocess

    out = '{"Self": {"DNSName": "mypc.tail1234.ts.net."}}'
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=out, stderr=""))
    assert cli.tailscale_host() == "mypc.tail1234.ts.net"

    def missing(*a, **k):
        raise FileNotFoundError("tailscale")

    monkeypatch.setattr(subprocess, "run", missing)
    assert cli.tailscale_host() is None


def test_wait_for_code_reads_once_and_times_out():
    from optapply.questions import QuestionStore

    store = QuestionStore()
    slept = []
    assert cli.wait_for_code(7, timeout_s=9, poll_s=3, sleep=slept.append) is None and slept == [3, 3, 3]
    store.set_value("code:7", "AB12CD34")
    assert cli.wait_for_code(7, timeout_s=9, poll_s=3, sleep=slept.append) == "AB12CD34"
    assert not store.get_value("code:7")


def _code_job():
    from optapply.tracker import Listing

    return cli.make_jobs().add(Listing(simplify_id="s1", company="Acme", title="SWE", locations=[],
                                       url="https://boards.greenhouse.io/acme/jobs/1"), "greenhouse")


class FakeInbox:
    def __init__(self, codes):
        self.codes, self.asked = list(codes), []

    def find_code(self, company, since):
        self.asked.append((company, since))
        code = self.codes.pop(0)
        if isinstance(code, Exception):
            raise code
        return code


def test_wait_for_code_finds_it_in_the_inbox(monkeypatch):
    from datetime import datetime, timedelta, timezone

    job = _code_job()
    start = datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(cli, "_now", lambda: start)
    inbox = FakeInbox([None, "aB3dE9fK"])
    assert cli.wait_for_code(job.id, timeout_s=60, poll_s=3, sleep=lambda s: None, inbox=inbox) == "aB3dE9fK"
    company, since = inbox.asked[0]
    assert company == "Acme" and start - timedelta(minutes=5) <= since < start


def test_inbox_is_checked_every_few_polls_not_every_poll():
    job = _code_job()
    inbox = FakeInbox([None] * 20)
    assert cli.wait_for_code(job.id, timeout_s=30, poll_s=3, sleep=lambda s: None, inbox=inbox, mail_every_s=12) is None
    assert len(inbox.asked) == 3  # at 0s, 12s, 24s


def test_inbox_failure_still_takes_the_dashboard_code():
    from optapply.questions import QuestionStore

    job = _code_job()
    store = QuestionStore()

    def sleep(s):
        store.set_value(f"code:{job.id}", "PASTED12")

    inbox = FakeInbox([RuntimeError("token expired")] * 5)
    assert cli.wait_for_code(job.id, timeout_s=30, poll_s=3, sleep=sleep, inbox=inbox) == "PASTED12"


def test_gmail_login_explains_the_missing_client_file():
    r = runner.invoke(app, ["gmail-login"])
    assert r.exit_code == 1 and "gmail_client_secret.json" in r.output


def _one_submitted():
    from optapply.tracker import JobStore, Listing
    jobs = JobStore(paths.DB)
    j = jobs.add(Listing(simplify_id="s1", company="Sheetco", title="Software Engineer", locations=["Denver, CO"],
                         url="https://x/s1"), "lever")
    jobs.set_state(j.id, "submitted")
    return j


def test_sheet_sync_dry_run_prints_rows():
    _one_submitted()
    r = runner.invoke(app, ["sheet-sync", "--dry-run"])
    assert r.exit_code == 0, r.output
    assert "Sheetco" in r.output and "would append 1 row(s)" in r.output


def test_sheet_sync_without_setup_exits_1():
    _one_submitted()
    r = runner.invoke(app, ["sheet-sync"])
    assert r.exit_code == 1 and "not set up" in r.output


def test_mark_applied_syncs_sheet(monkeypatch):
    from optapply import sheet
    j = _one_submitted()
    calls = []
    monkeypatch.setattr(sheet, "sync_quietly", lambda jobs: calls.append(jobs) or 0)
    assert runner.invoke(app, ["mark", str(j.id), "skipped"]).exit_code == 0
    assert calls == []
    assert runner.invoke(app, ["mark", str(j.id), "applied"]).exit_code == 0
    assert len(calls) == 1


def test_launch_add_spawns_detached_command():
    from optapply.runner import launch_add

    calls = []
    assert launch_add(7, spawn=lambda args, **kw: calls.append(args))
    assert calls[0][-4:] == ["-m", "optapply.cli", "add-job", "7"]


def _added_job():
    from optapply import cli

    return cli.make_jobs().add_manual(company="Acme", title="SWE", url="", ats="other", description="Backend Java")


def _offline(monkeypatch):
    from optapply import cli
    from optapply.discovery.score import JobScore
    from optapply.manual import PostingFacts
    from optapply.resume.compile import resume_jobname
    from optapply.resume.fit import FitResult
    from optapply.resume.plan import baseline_plan
    from tests.test_apply_stage import pdf_file

    class Scorer:
        def parse(self, *, system, user, schema):
            if schema is PostingFacts:
                return PostingFacts(company="", title="", location="")
            return JobScore(score=80, reason="r", dealbreakers=[])

    class Tailor:
        def parse(self, **kw):
            return baseline_plan(cli.load_master())

    def fit(p, plan, out_dir):
        return FitResult(plan=plan, pdf=pdf_file(out_dir / f"{resume_jobname(p)}.pdf"), dropped=[])

    monkeypatch.setattr(cli, "make_scorer", Scorer)
    monkeypatch.setattr(cli, "make_llm", lambda model, effort: Tailor())
    monkeypatch.setattr(cli, "fit_one_page", fit)
    monkeypatch.setattr(cli, "make_notifier", lambda: None)


def test_add_job_command_processes_and_releases_lock(monkeypatch):
    from optapply import cli
    from optapply.manual import job_lock

    _offline(monkeypatch)
    job = _added_job()
    r = runner.invoke(app, ["add-job", str(job.id)])
    assert r.exit_code == 0, r.output
    assert cli.make_jobs().get(job.id).state == "ready_manual" and not job_lock(job.id).is_held()


def test_add_job_command_leaves_a_job_another_process_holds(monkeypatch):
    from optapply import cli
    from optapply.manual import job_lock

    _offline(monkeypatch)
    job = _added_job()
    with job_lock(job.id):
        assert runner.invoke(app, ["add-job", str(job.id)]).exit_code == 0
    assert cli.make_jobs().get(job.id).state == "tailoring"


def test_add_job_setup_failure_marks_tailor_failed(monkeypatch):
    from optapply import cli

    _offline(monkeypatch)
    job = _added_job()

    def broken():
        raise ValueError("master.yaml: bad")

    monkeypatch.setattr(cli, "load_master", broken)
    assert runner.invoke(app, ["add-job", str(job.id)]).exit_code == 1
    after = cli.make_jobs().get(job.id)
    assert (after.state, after.state_reason) == ("tailor_failed", "ValueError: master.yaml: bad")
