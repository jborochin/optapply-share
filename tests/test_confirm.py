from datetime import datetime, timezone

import yaml

from optapply import paths
from optapply.confirm import apply_answers, queue_questions, send_due
from optapply.notify import Answer
from optapply.notify.telegram import NotifyError
from optapply.profile.models import load_master
from optapply.questions import QuestionStore
from optapply.tailor.tailor import QuestionDraft

NOW = datetime(2026, 11, 24, 9, tzinfo=timezone.utc)
P = load_master(paths.MASTER)
D = QuestionDraft("northwind", "Kafka", "northwind-1", "with Kafka")


class FakeNotifier:
    def __init__(self, answers=(), fail=False):
        self.sent, self.marked, self.answers, self.fail = [], [], list(answers), fail

    def send_question(self, q, entry_name):
        if self.fail:
            raise NotifyError("offline")
        self.sent.append((q.id, entry_name))
        return 100 + q.id

    def poll(self, timeout=0):
        out, self.answers = self.answers, []
        return out

    def mark_answered(self, q, confirmed, callback_id):
        self.marked.append((q.id, confirmed, callback_id))


def test_queue_sends_once_with_entry_name(tmp_path):
    s, n = QuestionStore(tmp_path / "q.db"), FakeNotifier()
    [q] = queue_questions([D, D], "Acme", "SWE", s, n, P, NOW)
    assert n.sent == [(q.id, "Northwind Inc.")] and s.get(q.id).message_id == 100 + q.id


def test_offline_telegram_keeps_question_due(tmp_path):
    s = QuestionStore(tmp_path / "q.db")
    [q] = queue_questions([D], "Acme", "SWE", s, FakeNotifier(fail=True), P, NOW)
    assert [x.id for x in s.due(NOW)] == [q.id]
    assert send_due(s, None, P, NOW) == 0  # no notifier configured: nothing sent, nothing raised


def test_answer_recorded_once_first_wins(tmp_path):
    s, ans = QuestionStore(tmp_path / "q.db"), tmp_path / "a.yaml"
    [q] = queue_questions([D], "Acme", "SWE", s, FakeNotifier(), P, NOW)
    n = FakeNotifier(answers=[Answer(q.id, True, "c1", q.nonce), Answer(q.id, False, "c2", q.nonce),
                              Answer(999, True, "c3", q.nonce)])
    assert apply_answers(s, n, ans) == 1
    assert yaml.safe_load(ans.read_text(encoding="utf-8")) == {"northwind": {"confirmed": ["Kafka"], "declined": []}}
    assert s.get(q.id).status == "confirmed"
    assert (q.id, True, "c1") in n.marked and (q.id, True, "c2") in n.marked


def test_tap_with_wrong_nonce_changes_nothing(tmp_path):
    s, ans = QuestionStore(tmp_path / "q.db"), tmp_path / "a.yaml"
    [q] = queue_questions([D], "Acme", "SWE", s, FakeNotifier(), P, NOW)
    n = FakeNotifier(answers=[Answer(q.id, True, "c1", "00000000")])  # e.g. a button from a wiped database
    assert apply_answers(s, n, ans) == 0
    assert s.get(q.id).status == "open" and not ans.exists() and n.marked == []


def test_failed_save_keeps_question_open(tmp_path, monkeypatch):
    from optapply import confirm
    s = QuestionStore(tmp_path / "q.db")
    [q] = queue_questions([D], "Acme", "SWE", s, FakeNotifier(), P, NOW)

    def broken(*a, **k):
        raise PermissionError("file locked")

    monkeypatch.setattr(confirm, "record_answer", broken)
    assert apply_answers(s, FakeNotifier(answers=[Answer(q.id, True, "c1", q.nonce)]), tmp_path / "a.yaml") == 0
    assert s.get(q.id).status == "open"


from optapply.notify import JobAction
from optapply.tracker import JobStore, Listing


def test_job_actions_update_tracker(tmp_path):
    jobs = JobStore(tmp_path / "q.db")
    j = jobs.add(Listing(simplify_id="1", company="Acme", title="SWE", locations=["Denver, CO"], url="u"), "workday")
    jobs.set_state(j.id, "ready_manual")
    n = FakeNotifier(answers=[JobAction(j.id, True, "c1", "00000000"), JobAction(j.id, True, "c2", j.nonce),
                              JobAction(j.id, False, "c3", j.nonce)])
    n.acks = []
    n.ack = lambda cid, text="": n.acks.append((cid, text))
    apply_answers(QuestionStore(tmp_path / "q.db"), n, tmp_path / "a.yaml", jobs=jobs)
    assert jobs.get(j.id).state == "applied" and ("c2", "Marked applied") in n.acks


def test_commands_are_routed_to_the_bot(tmp_path):
    from optapply.notify import Command

    class RecordingBot:
        seen = []

        def handle(self, update):
            self.seen.append(update)

    n = FakeNotifier(answers=[Command("jobs", "")])
    assert apply_answers(QuestionStore(tmp_path / "q.db"), n, tmp_path / "a.yaml", bot=RecordingBot()) == 0
    assert RecordingBot.seen == [Command("jobs", "")]


def test_form_taps_and_replies_are_routed_to_review(tmp_path):
    from optapply.notify import Approval, Command, FieldPick, FieldReply, FieldScope

    seen = {"review": [], "bot": []}

    class Rec:
        def __init__(self, key):
            self.key = key

        def handle(self, update):
            seen[self.key].append(update)

    updates = [FieldPick(1, "feedbeef", 0, "c"), FieldReply(5, "x"), FieldScope(1, "feedbeef", "c"),
               Approval(2, "feedbeef", True, "c"), Command("mode", "")]
    n = FakeNotifier(answers=updates)
    apply_answers(QuestionStore(tmp_path / "q.db"), n, tmp_path / "a.yaml", bot=Rec("bot"), review=Rec("review"))
    assert seen["review"] == updates[:4] and seen["bot"] == [Command("mode", "")]
