from datetime import datetime, timedelta, timezone

from optapply.apply.answers import wording_key
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.form import FormField
from optapply.apply.resolve import Gap

NOW = datetime(2027, 1, 15, 12, tzinfo=timezone.utc)
F = FormField(key="q1", label="Will you require sponsorship?", kind="select", required=True, options=["Yes", "No"])
G = Gap(field=F, reason="sensitive: confirm this wording", proposal="No", sensitive=True)


def test_create_once_per_field(tmp_path):
    s = FieldQuestionStore(tmp_path / "db")
    q = s.create(7, G)
    assert q.options == ["Yes", "No"] and q.proposal == "No" and q.sensitive and q.status == "open"
    assert q.wording == wording_key(F.label, F.options) and len(q.nonce) == 8
    assert s.create(7, G) is None and s.create(8, G) is not None


def test_first_answer_wins(tmp_path):
    s = FieldQuestionStore(tmp_path / "db")
    q = s.create(7, G)
    assert s.answer(q.id, "No") and not s.answer(q.id, "Yes")
    assert s.get(q.id).answer == "No" and s.get(q.id).status == "answered"


def test_by_message_only_open(tmp_path):
    s = FieldQuestionStore(tmp_path / "db")
    q = s.create(7, G)
    s.mark_sent(q.id, 555, NOW)
    assert s.by_message(555).id == q.id and s.by_message(556) is None
    s.answer(q.id, "No")
    assert s.by_message(555) is None


def test_open_for_job_and_scope(tmp_path):
    s = FieldQuestionStore(tmp_path / "db")
    q = s.create(7, G)
    assert [x.id for x in s.open_for_job(7)] == [q.id] and s.open_for_job(8) == []
    s.set_scope(q.id, "job")
    assert s.get(q.id).scope == "job" and [x.id for x in s.open_questions()] == [q.id]


def test_due_resends_after_24h(tmp_path):
    s = FieldQuestionStore(tmp_path / "db")
    q = s.create(7, G)
    assert [x.id for x in s.due(NOW)] == [q.id]
    s.mark_sent(q.id, 1, NOW)
    assert s.due(NOW + timedelta(hours=23)) == [] and len(s.due(NOW + timedelta(hours=24))) == 1


def test_reopen_job_clears(tmp_path):
    s = FieldQuestionStore(tmp_path / "db")
    s.create(7, G)
    s.reopen_job(7)
    assert s.open_for_job(7) == [] and s.create(7, G) is not None
