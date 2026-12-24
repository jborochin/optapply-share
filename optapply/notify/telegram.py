"""Telegram Bot API notifier: questions with Yes/No buttons, answers by long polling.

The computer only makes outbound calls to Telegram, so nothing is exposed to the internet.
Taps are accepted only from the owner's chat.
"""
import json
import re
from collections.abc import Callable
from pathlib import Path

import httpx

from optapply.notify import (Answer, Approval, Button, Command, FieldPick, FieldReply, FieldScope, JobAction, JobOpen,
                             JobStatus)
from optapply.questions import TechQuestion
from optapply.tracker import Job

API = "https://api.telegram.org/bot{token}/{method}"
_CALLBACK = re.compile(r"^tq:(\d+):([0-9a-f]{8}):([yn])$")
_JOB_CALLBACK = re.compile(r"^ja:(\d+):([0-9a-f]{8}):([as])$")
_OPEN_CALLBACK = re.compile(r"^jo:(\d+):([0-9a-f]{8})$")
_STATUS_CALLBACK = re.compile(r"^js:(\d+):([0-9a-f]{8}):(applied|interview|rejected|offer|skipped)$")
_FIELD_PICK = re.compile(r"^fq:(\d+):([0-9a-f]{8}):(\d+)$")
_FIELD_SCOPE = re.compile(r"^fs:(\d+):([0-9a-f]{8})$")
_APPROVAL = re.compile(r"^ap:(\d+):([0-9a-f]{8}):([0-9a-f]{8}):([yn])$")
MAX_OPTION_BUTTONS = 8
MAX_CAPTION = 1024
_COMMAND = re.compile(r"^/([A-Za-z_]+)(?:@\w+)?(?:\s+(.*))?$", re.S)
MAX_TEXT = 4096
MAX_DIGEST_JOBS = 20


class NotifyError(Exception):
    pass


def _call(client: httpx.Client, token: str, method: str, body: dict):
    try:
        response = client.post(API.format(token=token, method=method), json=body)
        data = response.json()
    except (httpx.HTTPError, ValueError) as e:
        raise NotifyError(f"Telegram {method} failed: {e}") from e
    if not data.get("ok"):
        raise NotifyError(f"Telegram {method} failed: {data.get('description', 'unknown error')}")
    return data["result"]


def question_text(q: TechQuestion, entry_name: str) -> str:
    return (f"optapply · {q.company} — {q.title}\n"
            f"Did you use {q.term} at {entry_name}?\n"
            f'Proposed bullet: "{q.rewrite}"')


class TelegramNotifier:
    def __init__(self, token: str, chat_id: int, client: httpx.Client | None = None, offsets=None,
                 trace: Callable[[str], None] | None = None):
        """`offsets` (e.g. a QuestionStore) saves the update offset so restarts don't re-read old taps.
        `trace` gets one line per received update, saying what it was or why it was ignored."""
        self.token, self.chat_id = token, int(chat_id)
        self.client = client or httpx.Client(timeout=40)
        self.offsets = offsets
        self.offset: int | None = offsets.get_offset() if offsets else None
        self.trace = trace

    def _trace(self, line: str) -> None:
        if self.trace:
            self.trace(line)

    def _call(self, method: str, body: dict):
        return _call(self.client, self.token, method, body)

    def send_question(self, q: TechQuestion, entry_name: str) -> int:
        result = self._call("sendMessage", {
            "chat_id": self.chat_id,
            "text": question_text(q, entry_name),
            "reply_markup": {"inline_keyboard": [[
                {"text": "Yes", "callback_data": f"tq:{q.id}:{q.nonce}:y"},
                {"text": "No", "callback_data": f"tq:{q.id}:{q.nonce}:n"},
            ]]},
        })
        return result["message_id"]

    def send_digest(self, jobs: list[Job], auto_count: int) -> int:
        shown = jobs[:MAX_DIGEST_JOBS]
        lines = [f"optapply · {len(jobs)} resumes ready to apply manually"]
        if auto_count:
            lines.append(f"+{auto_count} being applied automatically (/review)")
        for job in shown:
            where = job.locations[0] if job.locations else "location n/a"
            lines.append(f"\n{job.score} · {job.company} — {job.title} ({where})\n{job.url}")
        if len(jobs) > len(shown):
            lines.append(f"\n…and {len(jobs) - len(shown)} more (optapply jobs)")
        text = "\n".join(lines)
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT - 1] + "…"
        keyboard = [[{"text": f"✓ {job.company}"[:60], "callback_data": f"ja:{job.id}:{job.nonce}:a"},
                     {"text": f"✗ {job.company}"[:60], "callback_data": f"ja:{job.id}:{job.nonce}:s"}]
                    for job in shown]
        result = self._call("sendMessage", {"chat_id": self.chat_id, "text": text,
                                            "reply_markup": {"inline_keyboard": keyboard},
                                            "link_preview_options": {"is_disabled": True}})
        return result["message_id"]

    def ack(self, callback_id: str | None, text: str = "") -> None:
        if callback_id:
            body = {"callback_query_id": callback_id}
            if text:
                body["text"] = text
            self._call("answerCallbackQuery", body)

    @staticmethod
    def _markup(buttons: list[list[Button]] | None) -> dict:
        return {"inline_keyboard": [[{"text": label[:60], "callback_data": data} for label, data in row]
                                    for row in buttons or []]}

    def send_text(self, text: str, buttons: list[list[Button]] | None = None) -> int:
        body = {"chat_id": self.chat_id, "text": text[:MAX_TEXT], "link_preview_options": {"is_disabled": True}}
        if buttons:
            body["reply_markup"] = self._markup(buttons)
        return self._call("sendMessage", body)["message_id"]

    def _upload(self, method: str, field: str, path: Path, mime: str, caption: str,
                buttons: list[list[Button]] | None) -> int:
        data = {"chat_id": str(self.chat_id), "caption": caption[:MAX_CAPTION]}
        if buttons:
            data["reply_markup"] = json.dumps(self._markup(buttons))
        path = Path(path)
        try:
            with path.open("rb") as f:
                response = self.client.post(API.format(token=self.token, method=method), data=data,
                                            files={field: (path.name, f, mime)})
            result = response.json()
        except (httpx.HTTPError, ValueError, OSError) as e:
            raise NotifyError(f"Telegram {method} failed: {e}") from e
        if not result.get("ok"):
            raise NotifyError(f"Telegram {method} failed: {result.get('description', 'unknown error')}")
        return result["result"]["message_id"]

    def send_document(self, path: Path, caption: str, buttons: list[list[Button]] | None = None) -> int:
        return self._upload("sendDocument", "document", path, "application/pdf", caption, buttons)

    def send_photo(self, path: Path, caption: str, buttons: list[list[Button]] | None = None) -> int:
        return self._upload("sendPhoto", "photo", path, "image/png", caption, buttons)

    def send_field_question(self, fq, job: Job) -> int:
        """One form question: option buttons, or a "reply to this message" prompt for typed answers."""
        lines = [f"optapply · {job.company} — {job.title}", fq.label]
        if fq.proposal:
            lines.append(f"Suggested: {fq.proposal}")
        body = {"chat_id": self.chat_id, "link_preview_options": {"is_disabled": True}}
        if fq.options and len(fq.options) <= MAX_OPTION_BUTTONS and fq.kind != "multiselect":  # a tap saves one
            buttons = [{"text": opt[:60], "callback_data": f"fq:{fq.id}:{fq.nonce}:{i}"}
                       for i, opt in enumerate(fq.options)]
            rows = [buttons] if len(buttons) <= 2 else [[b] for b in buttons]  # Yes/No side by side
            body["reply_markup"] = {"inline_keyboard": rows}
        else:
            if fq.options:
                lines += [f"{i + 1}. {opt}" for i, opt in enumerate(fq.options)]
                lines.append("Reply with the options' text, one per line or separated by commas."
                             if fq.kind == "multiselect" else "Reply with the option's text.")
            else:
                lines.append("Reply to this message with your answer.")
            body["reply_markup"] = {"force_reply": True, "input_field_placeholder": "Type your answer"}
        body["text"] = "\n".join(lines)[:MAX_TEXT]
        return self._call("sendMessage", body)["message_id"]

    def poll(self, timeout: int = 0) -> list[Answer | JobAction | Command | JobOpen | JobStatus]:
        body = {"timeout": timeout, "allowed_updates": ["callback_query", "message"]}
        if self.offset is not None:
            body["offset"] = self.offset
        answers = []
        for update in self._call("getUpdates", body):
            self.offset = update["update_id"] + 1
            message = update.get("message")
            if message:
                text = (message.get("text") or "").strip()
                chat = (message.get("chat") or {}).get("id")
                replied = (message.get("reply_to_message") or {}).get("message_id")
                if chat != self.chat_id:
                    self._trace(f"ignored a message from chat {chat} (not TELEGRAM_CHAT_ID {self.chat_id})")
                elif replied and text and not text.startswith("/"):
                    answers.append(FieldReply(int(replied), text))
                    self._trace(f"received reply to message {replied}")
                elif m := _COMMAND.match(text):
                    answers.append(Command(m[1].lower(), (m[2] or "").strip()))
                    self._trace(f"received {text[:80]}")
                else:
                    self._trace(f"ignored a message that isn't a command: {text[:40]!r} (try /help)")
                continue
            query = update.get("callback_query")
            if not query:
                continue
            chat = (query.get("message") or {}).get("chat", {}).get("id")
            if chat != self.chat_id:
                self._trace(f"ignored a button tap from chat {chat} (not TELEGRAM_CHAT_ID {self.chat_id})")
                continue
            data = query.get("data") or ""
            if any(p.match(data) for p in (_CALLBACK, _JOB_CALLBACK, _OPEN_CALLBACK, _STATUS_CALLBACK, _FIELD_PICK,
                                           _FIELD_SCOPE, _APPROVAL)):
                self._trace(f"received button {data}")
            else:
                self._trace(f"ignored an unrecognised button: {data[:40]!r}")
            if match := _CALLBACK.match(data):
                answers.append(Answer(question_id=int(match[1]), confirmed=match[3] == "y",
                                      callback_id=query["id"], nonce=match[2]))
            elif match := _JOB_CALLBACK.match(data):
                answers.append(JobAction(job_id=int(match[1]), applied=match[3] == "a",
                                         callback_id=query["id"], nonce=match[2]))
            elif match := _OPEN_CALLBACK.match(data):
                answers.append(JobOpen(int(match[1]), match[2], query["id"]))
            elif match := _STATUS_CALLBACK.match(data):
                answers.append(JobStatus(int(match[1]), match[2], match[3], query["id"]))
            elif match := _FIELD_PICK.match(data):
                answers.append(FieldPick(int(match[1]), match[2], int(match[3]), query["id"]))
            elif match := _FIELD_SCOPE.match(data):
                answers.append(FieldScope(int(match[1]), match[2], query["id"]))
            elif match := _APPROVAL.match(data):
                answers.append(Approval(int(match[1]), match[2], match[4] == "y", query["id"], match[3]))
        if self.offsets and self.offset is not None:
            self.offsets.set_offset(self.offset)
        return answers

    def mark_answered(self, q: TechQuestion, confirmed: bool, callback_id: str | None) -> None:
        if callback_id:
            self._call("answerCallbackQuery", {"callback_query_id": callback_id})
        if q.message_id:
            verdict = "✓ Confirmed" if confirmed else "✗ Declined"
            self._call("editMessageText", {
                "chat_id": self.chat_id,
                "message_id": q.message_id,
                "text": f"optapply · {q.company} — {q.title}\n{q.term}\n\n{verdict}",
            })


def find_chats(token: str, client: httpx.Client | None = None) -> list[tuple[int, str]]:
    """Chats that have messaged the bot, for one-time setup of TELEGRAM_CHAT_ID."""
    client = client or httpx.Client(timeout=40)
    chats: dict[int, str] = {}
    for update in _call(client, token, "getUpdates", {"allowed_updates": ["message"]}):
        chat = (update.get("message") or {}).get("chat")
        if chat:
            chats[chat["id"]] = chat.get("first_name") or chat.get("username") or chat.get("title") or ""
    return list(chats.items())
