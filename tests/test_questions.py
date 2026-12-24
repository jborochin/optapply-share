from datetime import datetime, timedelta, timezone

from optapply.questions import QuestionStore
from optapply.tailor.tailor import QuestionDraft

D = QuestionDraft(entry_id="northwind", term="Kafka", bullet_id="northwind-1", rewrite="... Kafka ...")
T0 = datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc)


def test_one_question_per_pair_case_insensitive(tmp_path):
    s = QuestionStore(tmp_path / "q.db")
    q = s.create(D, "Acme", "SWE")
    assert q.id and q.status == "open" and q.company == "Acme"
    assert s.create(QuestionDraft("northwind", "kafka", "northwind-2", "x"), "Other", "SWE") is None
    assert s.create(QuestionDraft("brightleaf", "Kafka", "bl-1", "x"), "Acme", "SWE") is not None


def test_close_once(tmp_path):
    s = QuestionStore(tmp_path / "q.db")
    q = s.create(D, "Acme", "SWE")
    assert s.close(q.id, True) is True
    assert s.close(q.id, False) is False
    assert s.get(q.id).status == "confirmed" and s.open_questions() == []
    assert s.create(D, "Acme", "SWE") is None  # closed pairs are never re-asked


def test_due_for_send_and_resend(tmp_path):
    s = QuestionStore(tmp_path / "q.db")
    q = s.create(D, "Acme", "SWE")
    assert [x.id for x in s.due(T0)] == [q.id]
    s.mark_sent(q.id, 555, T0)
    assert s.due(T0 + timedelta(hours=23)) == []
    assert [x.id for x in s.due(T0 + timedelta(hours=24))] == [q.id]
    assert s.get(q.id).message_id == 555


def test_plural_is_same_question(tmp_path):
    s = QuestionStore(tmp_path / "q.db")
    assert s.create(QuestionDraft("northwind", "LLMs", "northwind-1", "x"), "Acme", "SWE") is not None
    assert s.create(QuestionDraft("northwind", "LLM", "northwind-1", "x"), "Acme", "SWE") is None


def test_each_question_gets_a_random_nonce(tmp_path):
    s = QuestionStore(tmp_path / "q.db")
    a = s.create(D, "Acme", "SWE")
    b = s.create(QuestionDraft("northwind", "Rust", "northwind-1", "x"), "Acme", "SWE")
    assert len(a.nonce) == 8 and a.nonce != b.nonce


def test_telegram_offset_persists(tmp_path):
    s = QuestionStore(tmp_path / "q.db")
    assert s.get_offset() is None
    s.set_offset(41)
    assert QuestionStore(tmp_path / "q.db").get_offset() == 41


def test_generic_values(tmp_path):
    s = QuestionStore(tmp_path / "q.db")
    assert s.get_value("last_run") is None
    s.set_value("last_run", '{"ok": true}')
    assert s.get_value("last_run") == '{"ok": true}'
