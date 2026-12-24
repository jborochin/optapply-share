from pathlib import Path

from optapply.bot import Bot
from optapply.notify import Command, JobOpen, JobStatus
from optapply.questions import QuestionStore
from optapply.tracker import JobStore, Listing


class FakeN:
    def __init__(self, fail_doc=False):
        self.texts, self.docs, self.acks, self.fail_doc = [], [], [], fail_doc

    def send_text(self, text, buttons=None):
        self.texts.append((text, buttons))
        return 1

    def send_document(self, path, caption, buttons=None):
        if self.fail_doc:
            raise OSError("gone")
        self.docs.append((Path(path).name, caption))
        return 2

    def ack(self, cid, text=""):
        self.acks.append((cid, text))

    def send_question(self, q, name):
        return 3


def setup(tmp_path, **kw):
    jobs, qs = JobStore(tmp_path / "db"), QuestionStore(tmp_path / "db")
    j = jobs.add(Listing(simplify_id="1", company="Acme", title="SWE", locations=["Denver, CO"], url="https://x/1"), "lever")
    out = tmp_path / "jobs" / "1-acme-swe"
    out.mkdir(parents=True)
    (out / "Alex_Sample_Resume.pdf").write_bytes(b"%PDF")
    jobs.set_state(j.id, "ready_manual", score=88, score_reason="great fit", out_dir=str(out))
    n = FakeN(**kw)
    return Bot(jobs, qs, n, launch_run=lambda: True), jobs, n, jobs.get(j.id)


def test_jobs_list_and_open_buttons(tmp_path):
    bot, _, n, j = setup(tmp_path)
    bot.handle(Command("jobs", ""))
    text, buttons = n.texts[-1]
    assert "#1 · 88 · Acme — SWE (Denver, CO)" in text and buttons == [[("Open #1", f"jo:1:{j.nonce}")]]


def test_job_card_sends_pdf(tmp_path):
    bot, _, n, j = setup(tmp_path)
    bot.handle(Command("job", "1"))
    assert "Score 88: great fit" in n.texts[-1][0] and "https://x/1" in n.texts[-1][0]
    assert n.docs == [("Alex_Sample_Resume.pdf", "Tailored resume for Acme")]
    assert n.texts[-1][1][0][1] == ("Interview", f"js:1:{j.nonce}:interview")


def test_bad_job_args(tmp_path):
    bot, _, n, _ = setup(tmp_path)
    for arg, reply in [("", "Usage: /job <id>"), ("abc", "Usage: /job <id>"), ("99", "No job #99")]:
        bot.handle(Command("job", arg))
        assert n.texts[-1][0] == reply


def test_pdf_failure_still_sends_card(tmp_path):
    bot, _, n, _ = setup(tmp_path, fail_doc=True)
    bot.handle(Command("job", "1"))
    assert any("Score 88" in t for t, _ in n.texts) and n.texts[-1][0].startswith("Couldn't send the PDF")


def test_status_buttons_and_forgery(tmp_path):
    bot, jobs, n, j = setup(tmp_path)
    bot.handle(JobStatus(1, "00000000", "offer", "c1"))
    assert jobs.get(1).state == "ready_manual" and n.acks[-1] == ("c1", "Can't change this job")
    bot.handle(JobStatus(1, j.nonce, "interview", "c2"))
    assert jobs.get(1).state == "interview" and n.acks[-1] == ("c2", "Marked interview")
    bot.handle(JobOpen(1, "00000000", "c3"))
    assert n.acks[-1] == ("c3", "") and len(n.docs) == 0


def test_run_and_help(tmp_path):
    bot, _, n, _ = setup(tmp_path)
    bot.handle(Command("run", ""))
    assert n.texts[-1][0].startswith("Run started")
    bot.launch_run = lambda: False
    bot.handle(Command("run", ""))
    assert n.texts[-1][0] == "A run is already in progress."
    bot.handle(Command("bogus", ""))
    assert "/jobs" in n.texts[-1][0] and "/run" in n.texts[-1][0]


def test_handler_never_raises(tmp_path):
    bot, jobs, n, _ = setup(tmp_path)
    bot.jobs = None  # force an internal error
    bot.handle(Command("jobs", ""))
    assert n.texts[-1][0].startswith("Something went wrong")


def test_linkonly_today_and_status(tmp_path):
    bot, jobs, n, _ = setup(tmp_path)
    w = jobs.add(Listing(simplify_id="2", company="BigCo", title="SWE I", locations=["Austin, TX"],
                         url="https://bigco.wd5.myworkdayjobs.com/j/2"), "workday")
    jobs.set_state(w.id, "no_description", "workday: link only")
    bot.handle(Command("linkonly", ""))
    assert "BigCo — SWE I" in n.texts[-1][0] and "https://bigco.wd5.myworkdayjobs.com/j/2" in n.texts[-1][0]
    bot.handle(Command("today", ""))
    assert "No run recorded yet." in n.texts[-1][0] and "Acme — SWE" in n.texts[-1][0]
    bot.questions.set_value("last_run", '{"at": "2027-01-15T07:00:00+00:00", "ok": true, "summary": "tailored 3"}')
    bot.handle(Command("status", ""))
    assert "ready_manual: 1" in n.texts[-1][0] and "tailored 3" in n.texts[-1][0] and "Open questions: 0" in n.texts[-1][0]


def test_bot_traces_replies_and_failures(tmp_path):
    bot, _, n, j = setup(tmp_path)
    lines = []
    bot.trace = lines.append
    bot.handle(Command("help", ""))
    bot.handle(JobOpen(1, j.nonce, "c1"))
    bot.jobs = None
    bot.handle(Command("jobs", ""))
    assert lines[0] == "replied to /help" and lines[1] == "replied to button for job #1"
    assert lines[2].startswith("failed to answer /jobs: AttributeError")


def test_long_lists_stay_under_telegram_limit(tmp_path):
    bot, jobs, n, _ = setup(tmp_path)
    for i in range(2, 60):
        j = jobs.add(Listing(simplify_id=str(i), company=f"Company {i}", title="Software Engineer I, Platform",
                             locations=["Austin, TX"], url="https://bigco.wd5.myworkdayjobs.com/en-US/External_Careers/"
                             f"job/Austin-TX/Software-Engineer-I--Platform_R{i:06d}-1?source=x"), "workday")
        jobs.set_state(j.id, "no_description", "workday: link only")
    bot.handle(Command("linkonly", ""))
    text, buttons = n.texts[-1]
    assert len(text) <= 4000 and "of 58" in text and len(buttons) == text.count("\n#") + text.startswith("#")


def test_bot_apply_review_mode(tmp_path):
    from optapply.apply.fieldq import FieldQuestionStore
    from optapply.apply.form import FormField
    from optapply.apply.resolve import Gap
    from optapply.discovery.prefs import Preferences

    bot, jobs, n, j = setup(tmp_path)
    launched = []
    bot.launch_apply = lambda: launched.append(1) or True
    bot.handle(Command("apply", ""))
    assert n.texts[-1][0] == "Apply run started." and launched == [1]
    bot.launch_apply = lambda: False
    bot.handle(Command("apply", ""))
    assert n.texts[-1][0] == "A run is already in progress."

    bot.prefs_loader = lambda: Preferences(roles=[], categories=[], exclude_title_words=[], preferred_locations=[])
    bot.handle(Command("mode", ""))
    assert n.texts[-1][0] == "Apply mode: dry_run (submitted today: 0 of 30). Change it in profile/preferences.yaml."

    fq = FieldQuestionStore(tmp_path / "db")
    bot.fieldqs = fq
    jobs.set_state(j.id, "needs_answers")
    q = fq.create(j.id, Gap(field=FormField(key="c", label="City", kind="text", required=True), reason="x"))
    sent = []
    n.send_field_question = lambda q_, job: sent.append(q_.id) or 77
    (tmp_path / "jobs" / "1-acme-swe" / "filled.png").write_bytes(b"png")
    k = jobs.add(Listing(simplify_id="9", company="Beta", title="SWE", locations=["Austin, TX"], url="https://x/9"), "lever")
    jobs.set_state(k.id, "awaiting_approval", out_dir=str(tmp_path / "jobs" / "1-acme-swe"))
    photos = []
    n.send_photo = lambda path, caption, buttons=None: photos.append((caption, buttons)) or 78
    bot.handle(Command("review", ""))
    assert sent == [q.id] and fq.get(q.id).message_id == 77
    k2 = jobs.get(k.id)
    from optapply.apply.review import approval_buttons
    assert photos and photos[0][1] == approval_buttons(k2)
    bot.handle(Command("help", ""))
    assert "/apply" in n.texts[-1][0] and "/review" in n.texts[-1][0] and "/mode" in n.texts[-1][0]


def test_telegram_applied_tap_syncs_in_background(tmp_path, monkeypatch):
    from optapply import sheet
    bot, jobs, n, j = setup(tmp_path)
    calls = []
    monkeypatch.setattr(sheet, "sync_in_background", lambda js: calls.append(js))
    bot.handle(JobStatus(1, j.nonce, "applied", "c1"))
    assert jobs.get(1).state == "applied" and calls == [jobs]
