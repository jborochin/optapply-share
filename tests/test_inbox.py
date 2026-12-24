from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.form import FormField
from optapply.apply.resolve import Gap
from optapply.questions import QuestionStore
from optapply.tailor.tailor import QuestionDraft
from optapply.tracker import JobStore, Listing
from optapply.web.inbox import build_inbox, needs_you_count


def seed(tmp_path):
    db = tmp_path / "db"
    jobs, fqs, qs = JobStore(db), FieldQuestionStore(db), QuestionStore(db)
    ids = {}
    for i, state in enumerate(["awaiting_approval", "needs_answers", "apply_yourself", "ready_manual", "submit_failed",
                               "no_description", "needs_answers", "submitted"], start=1):
        j = jobs.add(Listing(simplify_id=str(i), company=f"Co{i}", title="SWE", locations=["Denver, CO"],
                             url=f"https://x/{i}"), "lever")
        jobs.set_state(j.id, state)
        ids.setdefault(state, []).append(j.id)
    f = FormField(key="q", label="Q?", kind="text", required=True)
    open_q = fqs.create(ids["needs_answers"][0], Gap(field=f, reason="x"))
    done_q = fqs.create(ids["needs_answers"][1], Gap(field=f, reason="x"))
    fqs.answer(done_q.id, "x")
    tech = qs.create(QuestionDraft(entry_id="northwind", term="Kafka", bullet_id="northwind-1", rewrite="r"), "Co1", "SWE")
    return jobs, fqs, qs, ids, open_q, tech


def test_inbox_kinds_and_order(tmp_path):
    jobs, fqs, qs, ids, open_q, tech = seed(tmp_path)
    items = build_inbox(jobs, fqs, qs)
    kinds = sorted(i.kind for i in items)
    assert kinds == ["answer", "approve", "check", "manual", "tech", "yourself"]
    answer = next(i for i in items if i.kind == "answer")
    assert answer.field.id == open_q.id and answer.job.id == ids["needs_answers"][0]
    assert next(i for i in items if i.kind == "tech").tech.id == tech.id
    assert all(i.job is None or i.job.state != "no_description" for i in items)
    ats = [i.at for i in items]
    assert ats == sorted(ats, reverse=True)


def test_needs_you_count(tmp_path):
    jobs, fqs, qs, *_ = seed(tmp_path)
    assert needs_you_count(jobs, fqs, qs) == 6
