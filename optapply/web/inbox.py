"""Everything that needs the owner, as one list: the dashboard Inbox and the Telegram alert count."""
from dataclasses import dataclass
from typing import Literal

from optapply.apply.fieldq import FieldQuestion, FieldQuestionStore
from optapply.questions import QuestionStore, TechQuestion
from optapply.tracker import Job, JobStore

Kind = Literal["code", "approve", "answer", "tech", "yourself", "manual", "check", "captcha"]
# Job states that are an Inbox item by themselves.
JOB_KINDS: dict[str, Kind] = {"awaiting_code": "code", "awaiting_approval": "approve", "apply_yourself": "yourself", "ready_manual": "manual",
                              "submit_failed": "check", "awaiting_captcha": "captcha", "solving": "captcha"}


@dataclass
class Item:
    kind: Kind
    at: str  # ISO-8601 UTC, for newest-first ordering
    job: Job | None = None
    field: FieldQuestion | None = None
    tech: TechQuestion | None = None
    lead: bool = False  # the first open question of its job: its card offers finishing the whole form on the PC


def build_inbox(jobs: JobStore, fieldqs: FieldQuestionStore, questions: QuestionStore) -> list[Item]:
    items: list[Item] = []
    for state, kind in JOB_KINDS.items():
        for job in jobs.by_state(state):
            items.append(Item(kind, jobs.last_event_at(job.id), job=job))
    waiting = {j.id: j for j in jobs.by_state("needs_answers")}
    led: set[int] = set()
    for q in fieldqs.open_questions():
        job = waiting.get(q.job_id)
        if job is not None:
            items.append(Item("answer", q.last_sent or jobs.last_event_at(job.id), job=job, field=q,
                              lead=job.id not in led))
            led.add(job.id)
    for q in questions.open_questions():
        items.append(Item("tech", q.last_sent or "", tech=q))
    items.sort(key=lambda i: i.at, reverse=True)
    items.sort(key=lambda i: i.kind != "code")  # an emailed code expires in minutes: always on top
    return items


def needs_you_count(jobs: JobStore, fieldqs: FieldQuestionStore, questions: QuestionStore) -> int:
    return len(build_inbox(jobs, fieldqs, questions))
