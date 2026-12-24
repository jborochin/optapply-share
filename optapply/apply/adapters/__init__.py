"""Per-ATS knowledge: where the form is, how to read it, how to fill it, how to tell it went through.

Reading and planning are pure functions over HTML (tested on saved real pages); `optapply.apply.execute`
performs the planned actions on a live Playwright page.
"""
import re
from dataclasses import dataclass
from typing import Literal, Protocol

from optapply.apply.adapters.dom import parse
from optapply.apply.form import Form, FormField
from optapply.apply.resolve import Resolved

Op = Literal["fill", "select", "combobox", "autocomplete", "search", "check", "upload", "click", "date"]


@dataclass(frozen=True)
class Action:
    op: Op
    ref: str
    value: str


class Adapter(Protocol):
    ats: str
    submit_selector: str

    def form_url(self, job) -> str: ...

    def fetch_api(self, job, client) -> dict | None: ...

    def read_form(self, html: str, api_json: dict | None) -> Form: ...

    def plan(self, form: Form, values: dict[str, Resolved]) -> list[Action]: ...

    def detect_challenge(self, html: str) -> str | None: ...

    def confirmed(self, url: str, html: str) -> bool: ...


_TEXT_CHALLENGES = [
    ("verification code", re.compile(r"\b(verification|security|confirmation) code\b", re.I)),
    ("blocked", re.compile(r"\baccess denied\b|\bunusual traffic\b|\bare you a robot\b|\brequest blocked\b", re.I)),
]


def text_challenge(html: str) -> str | None:
    """Visible-text signs that a person is needed (codes, block pages). Captcha frames are checked live."""
    text = parse(html).text()
    for name, pattern in _TEXT_CHALLENGES:
        if pattern.search(text):
            return name
    return None


def text_has(html: str, phrases: tuple[str, ...]) -> bool:
    text = parse(html).text().lower()
    return any(p in text for p in phrases)


def attr_ref(name: str, value: str) -> str:
    return f'[{name}="{value}"]'


def clean_label(s: str) -> str:
    return " ".join(s.replace("✱", "").split()).rstrip("*").strip()


_AFFIRMATIVE = {"yes", "y", "true", "checked", "agree", "i agree", "accept", "i accept"}


def plan_basic(form: Form, values: dict[str, Resolved]) -> list[Action]:
    """Actions for the common widgets; adapters add their own special cases."""
    actions: list[Action] = []
    for f in form.fields:
        r = values.get(f.key)
        if r is None:
            continue
        vals = r.value if isinstance(r.value, list) else [r.value]
        if f.kind == "checkbox" and not f.options and not all(v.strip().casefold() in _AFFIRMATIVE for v in vals):
            continue  # never tick a box the owner said no to
        for v in vals:
            actions.append(_action(f, v))
    return actions


def _action(f: FormField, v: str) -> Action:
    if f.kind == "file":
        return Action("upload", f.ref, v)
    if f.widget == "radio":
        return Action("check", f'{f.ref}[value="{v}"]', v)
    if f.widget == "checkboxes":
        return Action("check", f'{f.ref}[value="{v}"]', v)
    if f.widget == "buttons":
        return Action("click", f"{f.ref} button:text-is(\"{v}\")", v)
    if f.widget == "combobox":
        return Action("combobox", f.ref, v)
    if f.widget == "autocomplete":
        return Action("autocomplete", f.ref, v)
    if f.widget == "search":
        return Action("search", f.ref, v)
    if f.widget == "date":
        return Action("date", f.ref, v)
    if f.kind in ("select", "multiselect"):
        return Action("select", f.ref, v)
    if f.kind == "checkbox":
        return Action("check", f.ref, v)  # only reached for affirmative answers (see plan_basic)
    return Action("fill", f.ref, v)


from optapply.apply.adapters.ashby import AshbyAdapter  # noqa: E402
from optapply.apply.adapters.greenhouse import GreenhouseAdapter  # noqa: E402
from optapply.apply.adapters.lever import LeverAdapter  # noqa: E402

ADAPTERS: dict[str, Adapter] = {"greenhouse": GreenhouseAdapter(), "lever": LeverAdapter(), "ashby": AshbyAdapter()}
