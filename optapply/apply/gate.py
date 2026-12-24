"""Whether a filled form may be submitted now, and if not, where the job goes instead."""
from dataclasses import dataclass, field
from typing import Literal

from optapply.apply.form import Form
from optapply.apply.resolve import Resolution

Action = Literal["submit", "awaiting_approval", "needs_answers", "apply_yourself", "deferred"]


@dataclass
class Decision:
    action: Action
    reasons: list[str] = field(default_factory=list)


def decide(form: Form, res: Resolution, *, mode: str, approved: bool, submitted_today: int, company_open: int,
           already_applied: bool, daily_cap: int, company_cap: int) -> Decision:
    if already_applied:
        return Decision("apply_yourself", ["already submitted"])
    if form.challenge or res.blockers:
        return Decision("apply_yourself", ([form.challenge] if form.challenge else []) + list(res.blockers))
    if res.gaps:
        return Decision("needs_answers", [f"{g.field.label}: {g.reason}" for g in res.gaps])
    if submitted_today >= daily_cap:
        return Decision("deferred", [f"daily cap of {daily_cap} submissions reached"])
    if company_open >= company_cap:
        return Decision("deferred", [f"{company_open} open applications at this company (cap {company_cap})"])
    if mode == "live" or approved:
        return Decision("submit")
    return Decision("awaiting_approval")
