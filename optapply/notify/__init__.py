"""Channels that put technology questions in front of the owner and bring answers back."""
from dataclasses import dataclass
from typing import Protocol

from optapply.questions import TechQuestion
from optapply.tracker import Job


@dataclass
class Answer:
    question_id: int
    confirmed: bool
    callback_id: str | None
    nonce: str = ""


@dataclass
class JobAction:
    """An Applied/Skip tap on a job in the daily digest."""

    job_id: int
    applied: bool
    callback_id: str | None
    nonce: str


@dataclass
class Command:
    """A slash command typed in the owner's chat, e.g. /job 12 -> Command("job", "12")."""

    name: str
    arg: str


@dataclass
class JobOpen:
    job_id: int
    nonce: str
    callback_id: str


@dataclass
class JobStatus:
    job_id: int
    nonce: str
    status: str
    callback_id: str


@dataclass
class FieldPick:
    """A tap on one option of a form question: fq:<id>:<nonce>:<option index>."""

    question_id: int
    nonce: str
    option_index: int
    callback_id: str


@dataclass
class FieldReply:
    """A text reply (Telegram "reply to") to a form-question message."""

    reply_to: int
    text: str


@dataclass
class FieldScope:
    """[Only this job] under a saved answer: fs:<id>:<nonce>."""

    question_id: int
    nonce: str
    callback_id: str


@dataclass
class Approval:
    """[Approve & submit] / [Skip] under a filled-form screenshot: ap:<job>:<nonce>:<fill tag>:y|n.
    The fill tag ties the tap to the exact filled form it was shown with."""

    job_id: int
    nonce: str
    approve: bool
    callback_id: str
    fill_tag: str = ""


Button = tuple[str, str]  # (label, callback_data)


class Notifier(Protocol):
    def send_question(self, q: TechQuestion, entry_name: str) -> int: ...

    def send_digest(self, jobs: list[Job], auto_count: int) -> int: ...

    def poll(self, timeout: int = 0) -> list[Answer | JobAction]: ...

    def ack(self, callback_id: str | None, text: str = "") -> None: ...

    def send_text(self, text: str, buttons: list[list[Button]] | None = None) -> int: ...

    def send_document(self, path, caption: str, buttons: list[list[Button]] | None = None) -> int: ...

    def mark_answered(self, q: TechQuestion, confirmed: bool, callback_id: str | None) -> None: ...

    def send_photo(self, path, caption: str, buttons: list[list[Button]] | None = None) -> int: ...

    def send_field_question(self, fq, job: Job) -> int: ...
