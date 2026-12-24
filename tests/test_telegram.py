import json

import httpx
import pytest

from optapply.notify import Answer
from optapply.notify.telegram import NotifyError, TelegramNotifier, find_chats
from optapply.questions import TechQuestion

Q = TechQuestion(id=7, entry_id="northwind", term="Kafka", bullet_id="northwind-1", rewrite="with Kafka",
                 company="Acme", title="SWE", status="open", message_id=None, last_sent=None, nonce="abcd1234")


def client(handler):
    calls = []

    def wrapped(request):
        calls.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content or b"{}")))
        return httpx.Response(200, json=handler(calls[-1][0], calls[-1][1]))

    return httpx.Client(transport=httpx.MockTransport(wrapped)), calls


def test_send_question_has_yes_no_buttons():
    c, calls = client(lambda m, b: {"ok": True, "result": {"message_id": 42}})
    assert TelegramNotifier("T", 99, c).send_question(Q, "Northwind Inc.") == 42
    method, body = calls[0]
    assert method == "sendMessage" and body["chat_id"] == 99
    assert "Did you use Kafka at Northwind Inc.?" in body["text"] and "Acme — SWE" in body["text"]
    buttons = body["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == ["tq:7:abcd1234:y", "tq:7:abcd1234:n"]


def cb(update_id, chat, data):
    return {"update_id": update_id, "callback_query": {"id": f"cb{update_id}", "data": data,
            "message": {"message_id": 42, "chat": {"id": chat}}}}


def test_poll_accepts_only_owner_chat_and_advances_offset():
    updates = [cb(1, 99, "tq:7:abcd1234:y"), cb(2, 12345, "tq:7:abcd1234:n"), cb(3, 99, "garbage"), cb(4, 99, "tq:7:y")]
    c, calls = client(lambda m, b: {"ok": True, "result": updates})
    n = TelegramNotifier("T", 99, c)
    assert n.poll() == [Answer(question_id=7, confirmed=True, callback_id="cb1", nonce="abcd1234")]
    n.poll()
    assert calls[1][1]["offset"] == 5


def test_mark_answered_acks_and_edits():
    c, calls = client(lambda m, b: {"ok": True, "result": True})
    q = TechQuestion(**{**Q.__dict__, "message_id": 42})
    TelegramNotifier("T", 99, c).mark_answered(q, False, "cb1")
    assert [m for m, _ in calls] == ["answerCallbackQuery", "editMessageText"]
    assert calls[1][1]["text"].endswith("✗ Declined") and calls[1][1]["message_id"] == 42


def test_api_error_raises():
    c, _ = client(lambda m, b: {"ok": False, "description": "Unauthorized"})
    with pytest.raises(NotifyError, match="Unauthorized"):
        TelegramNotifier("T", 99, c).send_question(Q, "Northwind Inc.")


def test_find_chats():
    upd = [{"update_id": 1, "message": {"chat": {"id": 99, "first_name": "Alex"}, "text": "hi"}}]
    c, _ = client(lambda m, b: {"ok": True, "result": upd})
    assert find_chats("T", c) == [(99, "Alex")]


def test_offset_survives_restarts(tmp_path):
    from optapply.questions import QuestionStore
    store = QuestionStore(tmp_path / "q.db")
    c, calls = client(lambda m, b: {"ok": True, "result": [cb(9, 99, "tq:7:abcd1234:y")]})
    TelegramNotifier("T", 99, c, offsets=store).poll()
    assert store.get_offset() == 10
    TelegramNotifier("T", 99, c, offsets=store).poll()
    assert calls[1][1]["offset"] == 10


from optapply.notify import JobAction
from optapply.tracker import Job


def J(i, company="Acme"):
    return Job(id=i, simplify_id=str(i), company=company, title="SWE", locations=["Denver, CO"], url=f"https://x/{i}",
               ats="workday", category="Software", posted_at=0, description="d", state="ready_manual", state_reason="",
               score=80, score_reason="", out_dir=None, nonce="feedbeef", attempts=0)


def test_digest_message_and_buttons():
    c, calls = client(lambda m, b: {"ok": True, "result": {"message_id": 5}})
    TelegramNotifier("T", 99, c).send_digest([J(1), J(2, "Stripe")], auto_count=3)
    body = calls[0][1]
    assert "2 resumes ready to apply manually" in body["text"] and "+3 being applied automatically (/review)" in body["text"]
    assert "80 · Stripe — SWE (Denver, CO)" in body["text"]
    rows = body["reply_markup"]["inline_keyboard"]
    assert [b["callback_data"] for b in rows[1]] == ["ja:2:feedbeef:a", "ja:2:feedbeef:s"]


def test_digest_caps_at_20_jobs():
    c, calls = client(lambda m, b: {"ok": True, "result": {"message_id": 5}})
    TelegramNotifier("T", 99, c).send_digest([J(i) for i in range(25)], auto_count=0)
    body = calls[0][1]
    assert len(body["reply_markup"]["inline_keyboard"]) == 20 and "…and 5 more" in body["text"]


def test_poll_parses_job_actions():
    c, _ = client(lambda m, b: {"ok": True, "result": [cb(1, 99, "ja:4:feedbeef:s"), cb(2, 5, "ja:4:feedbeef:a")]})
    assert TelegramNotifier("T", 99, c).poll() == [JobAction(job_id=4, applied=False, callback_id="cb1", nonce="feedbeef")]


from optapply.notify import Command, JobOpen, JobStatus


def msg(update_id, chat, text):
    return {"update_id": update_id, "message": {"message_id": 1, "chat": {"id": chat}, "text": text}}


def test_poll_parses_commands_and_job_buttons_from_owner_only():
    updates = [msg(1, 99, "/job 12"), msg(2, 99, "/jobs@OptApplyBot"), msg(3, 99, "hello"), msg(4, 5, "/run"),
               cb(5, 99, "jo:12:feedbeef"), cb(6, 99, "js:12:feedbeef:interview"), cb(7, 5, "js:12:feedbeef:offer"),
               cb(8, 99, "js:12:feedbeef:hired")]
    c, calls = client(lambda m, b: {"ok": True, "result": updates})
    got = TelegramNotifier("T", 99, c).poll()
    assert got == [Command("job", "12"), Command("jobs", ""), JobOpen(12, "feedbeef", "cb5"),
                   JobStatus(12, "feedbeef", "interview", "cb6")]
    assert calls[0][1]["allowed_updates"] == ["callback_query", "message"]


def test_poll_traces_every_update_and_why_it_was_ignored():
    updates = [msg(1, 99, "/help"), msg(2, 5, "/run"), msg(3, 99, "hello"), cb(4, 99, "jo:12:feedbeef"),
               cb(5, 7, "jo:12:feedbeef"), cb(6, 99, "garbage")]
    c, _ = client(lambda m, b: {"ok": True, "result": updates})
    lines = []
    TelegramNotifier("T", 99, c, trace=lines.append).poll()
    assert lines == ["received /help",
                     "ignored a message from chat 5 (not TELEGRAM_CHAT_ID 99)",
                     "ignored a message that isn't a command: 'hello' (try /help)",
                     "received button jo:12:feedbeef",
                     "ignored a button tap from chat 7 (not TELEGRAM_CHAT_ID 99)",
                     "ignored an unrecognised button: 'garbage'"]


def test_send_text_with_buttons():
    c, calls = client(lambda m, b: {"ok": True, "result": {"message_id": 3}})
    assert TelegramNotifier("T", 99, c).send_text("hi", [[("Open #1", "jo:1:feedbeef")]]) == 3
    assert calls[0][1]["reply_markup"]["inline_keyboard"][0][0] == {"text": "Open #1", "callback_data": "jo:1:feedbeef"}


def test_send_document_is_multipart(tmp_path):
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4 x")
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["ctype"] = request.headers["content-type"]
        seen["body"] = request.content
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 4}})

    n = TelegramNotifier("T", 99, httpx.Client(transport=httpx.MockTransport(handler)))
    assert n.send_document(pdf, "Resume", [[("Applied", "js:1:feedbeef:applied")]]) == 4
    assert seen["path"].endswith("/sendDocument") and seen["ctype"].startswith("multipart/form-data")
    assert b"%PDF-1.4 x" in seen["body"] and b"js:1:feedbeef:applied" in seen["body"]


from optapply.apply.fieldq import FieldQuestion
from optapply.notify import Approval, FieldPick, FieldReply, FieldScope


def FQ(**kw):
    base = dict(id=5, job_id=1, field_key="q", label="Will you require sponsorship?", kind="select",
                options=["Yes", "No"], proposal="No", sensitive=True, wording="w", nonce="feedbeef", message_id=None,
                status="open", answer=None, scope="general", last_sent=None)
    base.update(kw)
    return FieldQuestion(**base)


def test_send_photo_is_multipart(tmp_path):
    png = tmp_path / "filled.png"
    png.write_bytes(b"\x89PNG x")
    seen = {}

    def handler(request):
        seen["path"], seen["body"] = request.url.path, request.content
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 6}})

    n = TelegramNotifier("T", 99, httpx.Client(transport=httpx.MockTransport(handler)))
    assert n.send_photo(png, "x" * 2000, [[("Approve & submit", "ap:1:feedbeef:y")]]) == 6
    assert seen["path"].endswith("/sendPhoto") and b"\x89PNG x" in seen["body"] and b"ap:1:feedbeef:y" in seen["body"]
    assert b"x" * 1024 in seen["body"] and b"x" * 1025 not in seen["body"]


def test_field_question_buttons_and_force_reply():
    c, calls = client(lambda m, b: {"ok": True, "result": {"message_id": 8}})
    n = TelegramNotifier("T", 99, c)
    assert n.send_field_question(FQ(), J(1)) == 8
    body = calls[0][1]
    assert "Acme — SWE" in body["text"] and "Will you require sponsorship?" in body["text"]
    assert "Suggested: No" in body["text"]
    assert [b["callback_data"] for b in body["reply_markup"]["inline_keyboard"][0]] == ["fq:5:feedbeef:0", "fq:5:feedbeef:1"]
    n.send_field_question(FQ(kind="text", options=[], proposal=None), J(1))
    body = calls[1][1]
    assert body["reply_markup"]["force_reply"] is True and "Reply to this message" in body["text"]
    many = [f"Option {i}" for i in range(12)]
    n.send_field_question(FQ(options=many, proposal=None), J(1))
    body = calls[2][1]
    assert body["reply_markup"]["force_reply"] is True and "12. Option 11" in body["text"]
    assert "Reply with the option's text" in body["text"]


def test_poll_parses_field_taps_replies_and_approvals():
    reply = {"update_id": 9, "message": {"message_id": 20, "chat": {"id": 99}, "text": "Minneapolis, MN",
                                         "reply_to_message": {"message_id": 8}}}
    foreign = {"update_id": 10, "message": {"message_id": 21, "chat": {"id": 5}, "text": "x",
                                            "reply_to_message": {"message_id": 8}}}
    cmd_reply = {"update_id": 11, "message": {"message_id": 22, "chat": {"id": 99}, "text": "/help",
                                              "reply_to_message": {"message_id": 8}}}
    updates = [cb(1, 99, "fq:5:feedbeef:1"), cb(2, 99, "fs:5:feedbeef"), cb(3, 99, "ap:7:feedbeef:0123abcd:y"),
               cb(4, 99, "ap:7:feedbeef:0123abcd:n"), cb(5, 7, "fq:5:feedbeef:0"), reply, foreign, cmd_reply]
    c, _ = client(lambda m, b: {"ok": True, "result": updates})
    lines = []
    got = TelegramNotifier("T", 99, c, trace=lines.append).poll()
    assert got == [FieldPick(5, "feedbeef", 1, "cb1"), FieldScope(5, "feedbeef", "cb2"),
                   Approval(7, "feedbeef", True, "cb3", "0123abcd"), Approval(7, "feedbeef", False, "cb4", "0123abcd"),
                   FieldReply(8, "Minneapolis, MN"), Command("help", "")]
    assert "received reply to message 8" in lines


def test_callback_data_under_64_bytes():
    c, calls = client(lambda m, b: {"ok": True, "result": {"message_id": 8}})
    TelegramNotifier("T", 99, c).send_field_question(FQ(id=999999, options=[str(i) for i in range(8)]), J(1))
    datas = [b["callback_data"] for row in calls[0][1]["reply_markup"]["inline_keyboard"] for b in row]
    assert all(len(d.encode()) <= 64 for d in datas)


def test_pick_several_question_asks_for_a_reply_not_taps():
    c, calls = client(lambda m, b: {"ok": True, "result": {"message_id": 8}})
    TelegramNotifier("T", 99, c).send_field_question(FQ(kind="multiselect", options=["Front-end", "Back-end"]), J(1))
    body = calls[0][1]
    assert body["reply_markup"]["force_reply"] is True and "2. Back-end" in body["text"]
    assert "one per line or separated by commas" in body["text"]
