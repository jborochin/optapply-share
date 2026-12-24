from datetime import datetime, timedelta, timezone

import pytest

from optapply import paths
from optapply.apply.answers import load_answers, wording_key
from optapply.apply.fieldq import FieldQuestionStore
from optapply.apply.form import FormField
from optapply.apply.resolve import Gap
from optapply.apply.review import Review, approval_buttons, fill_tag
from optapply.notify import Approval, FieldPick, FieldReply, FieldScope
from optapply.tracker import JobStore, Listing

NOW = datetime(2027, 1, 15, 18, tzinfo=timezone.utc)
SPONSOR = FormField(key="q9", label="Will you require sponsorship?", kind="select", required=True, options=["Yes", "No"])
CITY = FormField(key="city", label="Current location", kind="text", required=True)
WHY = FormField(key="why", label="Why us?", kind="textarea", required=True)


class FakeN:
    def __init__(self):
        self.texts, self.acks, self.fqs, self.photos = [], [], [], []

    def send_text(self, text, buttons=None):
        self.texts.append((text, buttons))
        return 1

    def ack(self, cid, text=""):
        self.acks.append((cid, text))

    def send_field_question(self, fq, job):
        self.fqs.append(fq.id)
        return 500 + fq.id

    def send_photo(self, path, caption, buttons=None):
        self.photos.append((path, caption, buttons))
        return 2


@pytest.fixture
def env(tmp_path):
    jobs, fqs, n, launched = JobStore(tmp_path / "db"), FieldQuestionStore(tmp_path / "db"), FakeN(), []
    j = jobs.add(Listing(simplify_id="1", company="Acme", title="SWE", locations=["Denver, CO"], url="https://x/1"),
                 "lever")
    jobs.set_state(j.id, "needs_answers")
    review = Review(fqs, jobs, n, paths.ANSWERS, launch_apply=lambda: launched.append(1) or True, now=lambda: NOW)
    return review, jobs, fqs, n, launched, jobs.get(j.id)


def ask(fqs, job, field, message_id):
    q = fqs.create(job.id, Gap(field=field, reason="x"))
    fqs.mark_sent(q.id, message_id, NOW)
    return fqs.get(q.id)


def test_pick_records_learns_and_offers_only_this_job(env):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, SPONSOR, 50)
    ask(fqs, job, CITY, 51)
    review.handle(FieldPick(q.id, q.nonce, 1, "c1"))
    assert fqs.get(q.id).answer == "No" and jobs.job_answers(job.id) == {f"q9::{q.wording}": "No"}
    assert load_answers().learned[wording_key(SPONSOR.label, SPONSOR.options)].value == "No"
    text, buttons = n.texts[-1]
    assert text == "Saved: 'Will you require sponsorship?' → No" and buttons == [[("Only this job", f"fs:{q.id}:{q.nonce}")]]
    assert n.acks[-1] == ("c1", "Saved") and not launched and jobs.get(job.id).state == "needs_answers"


def test_reply_records_text_answer(env):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, CITY, 51)
    review.handle(FieldReply(51, "  Minneapolis, MN "))
    assert fqs.get(q.id).answer == "Minneapolis, MN" and jobs.job_answers(job.id)[f"city::{q.wording}"] == "Minneapolis, MN"


def test_reply_to_unknown_message_is_rejected(env):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, CITY, 51)
    review.handle(FieldReply(999, "hello"))
    assert n.texts[-1][0] == "That reply doesn't match an open question." and fqs.get(q.id).status == "open"
    review.handle(FieldReply(51, "Minneapolis, MN"))
    review.handle(FieldReply(51, "Denver, CO"))  # already answered: the first answer stands
    assert fqs.get(q.id).answer == "Minneapolis, MN" and n.texts[-1][0] == "That reply doesn't match an open question."


def test_reply_must_match_options(env):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, SPONSOR, 50)
    review.handle(FieldReply(50, "nope"))
    assert fqs.get(q.id).status == "open" and n.texts[-1][0] == "Please pick one of: Yes, No"
    review.handle(FieldReply(50, "no"))
    assert fqs.get(q.id).answer == "No"


def test_last_answer_releases_job_and_launches_apply(env):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, SPONSOR, 50)
    review.handle(FieldPick(q.id, q.nonce, 0, "c1"))
    assert jobs.get(job.id).state == "ready_auto" and launched == [1]
    assert n.texts[-1][0] == "All answers in — applying to Acme now."


def test_release_when_a_run_is_busy(env):
    review, jobs, fqs, n, launched, job = env
    review.launch_apply = lambda: False
    q = ask(fqs, job, SPONSOR, 50)
    review.handle(FieldPick(q.id, q.nonce, 0, "c1"))
    assert jobs.get(job.id).state == "ready_auto" and "next run" in n.texts[-1][0]


def test_only_this_job_forgets_learned(env):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, SPONSOR, 50)
    ask(fqs, job, CITY, 51)
    review.handle(FieldPick(q.id, q.nonce, 0, "c1"))
    review.handle(FieldScope(q.id, q.nonce, "c2"))
    assert wording_key(SPONSOR.label, SPONSOR.options) not in load_answers().learned
    assert jobs.job_answers(job.id)[f"q9::{q.wording}"] == "Yes" and fqs.get(q.id).scope == "job"
    assert n.acks[-1] == ("c2", "Kept for this job only")


def test_forged_nonce_does_nothing(env):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, SPONSOR, 50)
    review.handle(FieldPick(q.id, "00000000", 0, "c1"))
    review.handle(FieldPick(q.id, q.nonce, 7, "c2"))  # out of range
    review.handle(FieldScope(q.id, "00000000", "c3"))
    assert fqs.get(q.id).status == "open" and jobs.job_answers(job.id) == {}
    assert [a for a in n.acks] == [("c1", "This question is closed"), ("c2", "This question is closed"),
                                   ("c3", "This question is closed")]


def test_approval_approves_and_launches(env):
    review, jobs, fqs, n, launched, job = env
    jobs.set_state(job.id, "awaiting_approval", fill="{}")
    review.handle(Approval(job.id, job.nonce, True, "c1", fill_tag(jobs.get(job.id).fill)))
    assert jobs.get(job.id).state == "approved" and launched == [1] and n.acks[-1] == ("c1", "Submitting…")
    jobs.set_state(job.id, "awaiting_approval")
    review.handle(Approval(job.id, job.nonce, False, "c2", fill_tag(jobs.get(job.id).fill)))
    assert jobs.get(job.id).state == "skipped" and n.acks[-1] == ("c2", "Skipped")


def test_approval_on_wrong_state_refused(env):
    review, jobs, fqs, n, launched, job = env
    jobs.set_state(job.id, "submitted")
    review.handle(Approval(job.id, job.nonce, True, "c1", fill_tag("")))
    review.handle(Approval(job.id, "00000000", True, "c2", fill_tag("")))
    assert jobs.get(job.id).state == "submitted" and not launched
    assert n.acks == [("c1", "Can't change this job"), ("c2", "Can't change this job")]


def test_textarea_answer_is_not_learned(env):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, WHY, 52)
    review.handle(FieldReply(52, "I like your product."))
    assert not load_answers().learned and jobs.job_answers(job.id)[f"why::{q.wording}"] == "I like your product."
    assert n.texts[-2][0] == "Saved for this job: 'Why us?'"


def test_resend_due(env):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, CITY, 51)
    assert review.resend_due() == 0
    review.now = lambda: NOW + timedelta(hours=25)
    assert review.resend_due() == 1 and n.fqs == [q.id] and fqs.get(q.id).message_id == 500 + q.id


def test_handle_never_raises(env):
    review, *_ = env
    review.fieldqs = None
    review.handle(FieldReply(1, "x"))  # no exception


def test_stale_approve_button_from_an_older_fill_is_refused(env):
    review, jobs, fqs, n, launched, job = env
    jobs.set_state(job.id, "awaiting_approval", fill='{"signature": "old"}')
    old_buttons = approval_buttons(jobs.get(job.id))
    jobs.set_state(job.id, "awaiting_approval", fill='{"signature": "new"}')
    old_tag = old_buttons[0][0][1].split(":")[3]
    review.handle(Approval(job.id, job.nonce, True, "c1", old_tag))
    assert jobs.get(job.id).state == "awaiting_approval" and n.acks[-1] == ("c1", "This form changed — use the newest screenshot")
    new_tag = approval_buttons(jobs.get(job.id))[0][0][1].split(":")[3]
    review.handle(Approval(job.id, job.nonce, True, "c2", new_tag))
    assert jobs.get(job.id).state == "approved"


def test_checkbox_question_gets_yes_no_and_learns_under_form_wording(env):
    review, jobs, fqs, n, launched, job = env
    box = FormField(key="cert", label="I certify the above is true", kind="checkbox", required=True)
    q = ask(fqs, job, box, 53)
    assert q.options == ["Yes", "No"] and q.wording == wording_key(box.label, [])
    review.handle(FieldPick(q.id, q.nonce, 1, "c1"))
    assert load_answers().learned[wording_key(box.label, [])].value == "No"


def test_failed_save_keeps_question_open(env, monkeypatch):
    review, jobs, fqs, n, launched, job = env
    q = ask(fqs, job, SPONSOR, 50)
    import optapply.apply.actions as rv

    def broken(*a, **k):
        raise PermissionError("answers.yaml is locked")

    monkeypatch.setattr(rv, "learn", broken)
    review.handle(FieldPick(q.id, q.nonce, 1, "c1"))
    assert fqs.get(q.id).status == "open" and jobs.job_answers(job.id) == {}
    assert n.texts[-1][0].startswith("Something went wrong")
