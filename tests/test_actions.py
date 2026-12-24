import pytest

from optapply import paths
from optapply.apply.actions import answer_field, decide_approval, keep_for_job_only
from optapply.apply.answers import load_answers, wording_key
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.form import FormField
from optapply.apply.resolve import Gap
from optapply.apply.review import Review, fill_tag
from optapply.confirm import answer_tech
from optapply.notify import FieldPick
from optapply.questions import QuestionStore
from optapply.tailor.tailor import QuestionDraft
from optapply.tracker import JobStore, Listing

SPONSOR = FormField(key="q9", label="Will you require sponsorship?", kind="select", required=True, options=["Yes", "No"])
CITY = FormField(key="city", label="Current location", kind="text", required=True)


@pytest.fixture
def env(tmp_path):
    jobs, fqs, launched = JobStore(tmp_path / "db"), FieldQuestionStore(tmp_path / "db"), []
    j = jobs.add(Listing(simplify_id="1", company="Acme", title="SWE", locations=["Denver, CO"], url="https://x/1"),
                 "lever")
    jobs.set_state(j.id, "needs_answers")
    return jobs, fqs, lambda: launched.append(1) or True, launched, jobs.get(j.id)


def test_answer_field_saves_learns_and_releases(env):
    jobs, fqs, launch, launched, job = env
    q = fqs.create(job.id, Gap(field=SPONSOR, reason="x"))
    r = answer_field(fqs, jobs, paths.ANSWERS, q.id, "no", launch)
    assert r.status == "saved" and r.value == "No" and r.released == "applying" and launched == [1]
    assert load_answers().learned[wording_key(SPONSOR.label, SPONSOR.options)].value == "No"
    assert jobs.get(job.id).state == "ready_auto"


def test_answer_field_keeps_job_while_questions_remain(env):
    jobs, fqs, launch, launched, job = env
    q = fqs.create(job.id, Gap(field=SPONSOR, reason="x"))
    fqs.create(job.id, Gap(field=CITY, reason="x"))
    r = answer_field(fqs, jobs, paths.ANSWERS, q.id, "Yes", launch)
    assert r.status == "saved" and r.released == "" and jobs.get(job.id).state == "needs_answers"


def test_answer_field_bad_option_and_empty(env):
    jobs, fqs, launch, launched, job = env
    q = fqs.create(job.id, Gap(field=SPONSOR, reason="x"))
    c = fqs.create(job.id, Gap(field=CITY, reason="x"))
    assert answer_field(fqs, jobs, paths.ANSWERS, q.id, "maybe", launch).status == "bad_option"
    assert answer_field(fqs, jobs, paths.ANSWERS, c.id, "   ", launch).status == "empty"
    assert fqs.get(q.id).status == "open" and fqs.get(c.id).status == "open"


def test_answer_field_closed_question(env):
    jobs, fqs, launch, launched, job = env
    q = fqs.create(job.id, Gap(field=CITY, reason="x"))
    answer_field(fqs, jobs, paths.ANSWERS, q.id, "Minneapolis, MN", launch)
    r = answer_field(fqs, jobs, paths.ANSWERS, q.id, "Denver, CO", launch)
    assert r.status == "closed" and fqs.get(q.id).answer == "Minneapolis, MN"
    assert answer_field(fqs, jobs, paths.ANSWERS, 999, "x", launch).status == "closed"


def test_keep_for_job_only(env):
    jobs, fqs, launch, launched, job = env
    q = fqs.create(job.id, Gap(field=SPONSOR, reason="x"))
    assert not keep_for_job_only(fqs, paths.ANSWERS, q.id)  # not answered yet
    answer_field(fqs, jobs, paths.ANSWERS, q.id, "No", launch)
    assert keep_for_job_only(fqs, paths.ANSWERS, q.id)
    assert wording_key(SPONSOR.label, SPONSOR.options) not in load_answers().learned and fqs.get(q.id).scope == "job"


def test_decide_approval_states(env):
    jobs, fqs, launch, launched, job = env
    jobs.set_state(job.id, "awaiting_approval", fill='{"v": 1}')
    tag = fill_tag('{"v": 1}')
    assert decide_approval(jobs, job.id, "deadbeef", True, launch).status == "stale"
    r = decide_approval(jobs, job.id, tag, True, launch)
    assert r.status == "approved" and r.launched and jobs.get(job.id).state == "approved"
    assert decide_approval(jobs, job.id, tag, True, launch).status == "refused"
    jobs.set_state(job.id, "awaiting_approval")
    assert decide_approval(jobs, job.id, tag, False, launch).status == "skipped"
    assert jobs.get(job.id).state == "skipped" and decide_approval(jobs, 999, tag, True, launch).status == "refused"


def test_answer_tech_first_wins(tmp_path):
    store = QuestionStore(tmp_path / "db")
    q = store.create(QuestionDraft(entry_id="northwind", term="Kafka", bullet_id="northwind-1", rewrite="with Kafka"), "Acme", "SWE")
    assert answer_tech(store, q.id, True) and not answer_tech(store, q.id, False)
    assert store.get(q.id).status == "confirmed"
    import yaml
    assert "Kafka" in yaml.safe_load(paths.TECH_ANSWERS.read_text(encoding="utf-8"))["northwind"]["confirmed"]


def test_actions_first_answer_wins_across_channels(env):
    jobs, fqs, launch, launched, job = env
    q = fqs.create(job.id, Gap(field=SPONSOR, reason="x"))
    answer_field(fqs, jobs, paths.ANSWERS, q.id, "No", launch)

    class N:
        acks, texts = [], []

        def ack(self, cid, text=""):
            self.acks.append((cid, text))

        def send_text(self, text, buttons=None):
            self.texts.append(text)

    n = N()
    Review(fqs, jobs, n, paths.ANSWERS, launch_apply=launch).handle(FieldPick(q.id, q.nonce, 0, "c1"))
    assert n.acks == [("c1", "This question is closed")] and fqs.get(q.id).answer == "No"


def test_racing_answers_leave_the_winner_everywhere(env, monkeypatch):
    from optapply.apply.resolve import job_answer_key

    jobs, fqs, launch, launched, job = env
    q = fqs.create(job.id, Gap(field=SPONSOR, reason="x"))
    real_answer = FieldQuestionStore.answer

    def other_channel_wins(self, qid, value):
        real_answer(self, qid, "Yes")  # the other tap lands first
        return False

    monkeypatch.setattr(FieldQuestionStore, "answer", other_channel_wins)
    r = answer_field(fqs, jobs, paths.ANSWERS, q.id, "No", launch)
    assert r.status == "closed"
    assert jobs.job_answers(job.id)[job_answer_key(q.field_key, q.wording)] == "Yes"
    assert load_answers().learned[q.wording].value == "Yes"


STACK = FormField(key="stack", label="Which part of the stack? (Please ONLY select up to 2 choices)", kind="multiselect",
                  required=True, options=["Front-end", "Back-end", "Full-stack"], widget="checkboxes")


def test_answer_field_multiselect_keeps_every_pick_in_form_order(env):
    jobs, fqs, launch, launched, job = env
    q = fqs.create(job.id, Gap(field=STACK, reason="x"))
    r = answer_field(fqs, jobs, paths.ANSWERS, q.id, "full-stack\nFront-end", launch)
    assert r.status == "saved" and r.value == "Front-end\nFull-stack"
    assert load_answers().learned[wording_key(STACK.label, STACK.options)].value == "Front-end\nFull-stack"


def test_answer_field_multiselect_rejects_unknown_and_over_the_limit(env):
    jobs, fqs, launch, launched, job = env
    q = fqs.create(job.id, Gap(field=STACK, reason="x"))
    assert answer_field(fqs, jobs, paths.ANSWERS, q.id, "Front-end, Rust", launch).status == "bad_option"
    assert answer_field(fqs, jobs, paths.ANSWERS, q.id, "Front-end, Back-end, Full-stack", launch).status == "too_many"
    assert fqs.get(q.id).status == "open"
    assert answer_field(fqs, jobs, paths.ANSWERS, q.id, "Front-end, Back-end", launch).status == "saved"


def _awaiting(jobs, job, values):
    import json
    jobs.set_state(job.id, "awaiting_approval", "", fill=json.dumps({"signature": "s", "values": values}))
    return jobs.get(job.id)


def test_edit_fill_answer_changes_what_submit_types(env):
    import json
    from optapply.apply.actions import edit_fill_answer, fill_tag
    jobs, fqs, launch, launched, job = env
    addr = "Please enter your address (Street Address, City, State, Zip Code)"
    job = _awaiting(jobs, job, {
        "addr": {"value": "Cedar Falls, IA", "source": "sensitive", "label": addr, "kind": "textarea", "options": []},
        "pay": {"value": "Yes", "source": "learned", "label": "Over 18?", "kind": "select", "options": ["Yes", "No"]},
        "email": {"value": "a@b.c", "source": "standard", "label": "Email", "kind": "text", "options": []}})
    tag = fill_tag(job.fill)
    r = edit_fill_answer(jobs, paths.ANSWERS, job.id, tag, "addr", "1 Main St, Cedar Falls, IA 50613", True)
    assert r.status == "saved" and r.value == "1 Main St, Cedar Falls, IA 50613"
    after = jobs.get(job.id)
    v = json.loads(after.fill)["values"]["addr"]
    assert v["value"] == "1 Main St, Cedar Falls, IA 50613" and v["source"] == "job" and v["edited"]
    assert after.state == "awaiting_approval" and fill_tag(after.fill) != tag
    assert wording_key(addr, []) not in load_answers().learned  # long free text stays with this job
    assert any(k.startswith("addr::") for k in jobs.job_answers(job.id))
    # the old page's tag no longer works; a standard field can't be retyped here; options must match
    assert edit_fill_answer(jobs, paths.ANSWERS, job.id, tag, "pay", "No", True).status == "stale"
    tag = fill_tag(after.fill)
    assert edit_fill_answer(jobs, paths.ANSWERS, job.id, tag, "email", "x@y.z", True).status == "refused"
    assert edit_fill_answer(jobs, paths.ANSWERS, job.id, tag, "pay", "Maybe", True).status == "bad_option"
    assert edit_fill_answer(jobs, paths.ANSWERS, job.id, tag, "pay", "  ", True).status == "empty"
    r = edit_fill_answer(jobs, paths.ANSWERS, job.id, tag, "pay", "no", True)
    assert r.status == "saved" and load_answers().learned[wording_key("Over 18?", ["Yes", "No"])].value == "No"


def test_edit_fill_answer_only_while_awaiting_approval(env):
    from optapply.apply.actions import edit_fill_answer, fill_tag
    jobs, fqs, launch, launched, job = env
    job = _awaiting(jobs, job, {"a": {"value": "x", "source": "learned", "label": "A"}})
    jobs.set_state(job.id, "approved", "", fill=job.fill)
    assert edit_fill_answer(jobs, paths.ANSWERS, job.id, fill_tag(job.fill), "a", "y", False).status == "refused"


def test_answer_does_not_release_a_hand_added_job(env):
    jobs, fqs, launch, launched, job = env
    jobs.set_state(job.id, "needs_answers", manual=1)
    q = fqs.create(job.id, Gap(field=CITY, reason="x"))
    r = answer_field(fqs, jobs, paths.ANSWERS, q.id, "Denver, CO", launch)
    assert r.status == "saved" and r.released == "" and launched == []
    assert jobs.get(job.id).state == "needs_answers"


def test_approval_of_a_hand_added_job_is_refused(env):
    jobs, fqs, launch, launched, job = env
    jobs.set_state(job.id, "awaiting_approval", manual=1, fill="{}")
    r = decide_approval(jobs, job.id, fill_tag("{}"), True, launch)
    assert r.status == "refused" and launched == [] and jobs.get(job.id).state == "awaiting_approval"
