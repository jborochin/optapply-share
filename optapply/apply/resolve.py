"""Decide an answer for every form field, or say why there isn't one.

Order per field (first match wins): the job's own answers, standard contact fields and the resume,
sensitive questions (only from answers.yaml text values or wordings the owner confirmed), learned
answers, general answers mapped by label rules or a Haiku key pick, drafted free text for required
textareas, and otherwise a gap (required) or a blank (optional).

The LLM never writes a sensitive answer: for a sensitive select it may only *propose* an option, which
the owner confirms on Telegram.
"""
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from optapply import paths
from optapply.apply.answers import Answers, wording_key
from optapply.apply.form import Form, FormField
from optapply.discovery.score import profile_summary
from optapply.llm import StructuredLLM
from optapply.profile.models import MasterProfile
from optapply.tailor.checker import check_free_text
from optapply.tracker import Job

Source = Literal["job", "standard", "sensitive", "learned", "general", "mapped", "draft"]


class Resolved(BaseModel):
    value: str | list[str]
    source: Source


class Gap(BaseModel):
    field: FormField
    reason: str
    proposal: str | None = None
    sensitive: bool = False


class Resolution(BaseModel):
    values: dict[str, Resolved] = {}
    gaps: list[Gap] = []
    blockers: list[str] = []


class KeyPick(BaseModel):
    key: str | None


class OptionPick(BaseModel):
    option: str | None


class Draft(BaseModel):
    text: str


# Sensitive key -> label keywords (matched at word starts, case-insensitive). Order matters: the first
# key whose keyword appears wins, so "authorized to work ... without sponsorship" counts as sponsorship.
SENSITIVE_RULES: dict[str, list[str]] = {
    "requires_sponsorship": ["sponsor"],
    "work_authorized_us": ["authorized to work", "work authorization", "authorization to work", "legally eligible",
                           "eligible to work", "legally authorized", "work permit", "right to work"],
    "us_citizen": ["citizen"],
    "located_in_us": ["located in the united states", "located in the us", "reside in the united states",
                      "reside in the us", "live in the united states"],
    # Before current_location: "address (Street Address, City, State, Zip Code)" also says "city, state"
    "home_address": ["street address", "home address", "mailing address", "your address", "zip code", "postal code"],
    "current_location": ["current location", "where are you located", "where are you currently located",
                         "currently located", "currently based", "current city", "city, state", "city and state",
                         "where do you live", "where are you based", "location (city"],
    "salary_expectation": ["salary", "compensation", "pay expectation", "desired pay"],
    "willing_to_relocate": ["relocat"],
    "earliest_start": ["start date", "earliest start", "when can you start", "available to start", "able to start",
                       "how soon", "when are you available", "available for full", "availability to start"],
    "gender": ["gender"],
    "race": ["race", "ethnicity", "hispanic"],
    "veteran_status": ["veteran"],
    "disability_status": ["disabilit"],
    "criminal_history": ["convicted", "criminal", "felony"],
    "attestation": ["certify", "acknowledge", "attest", "consent", "agree", "privacy"],
}
_SENSITIVE_RES = {key: [re.compile(r"\b" + re.escape(kw)) for kw in kws] for key, kws in SENSITIVE_RULES.items()}
# Whole labels that name a sensitive key by themselves ("Location" alone is the applicant's own location)
_SENSITIVE_LABELS = {"location": "current_location", "your location": "current_location", "city": "current_location"}
# Yes/no facts a direct question asks as stored: "Will you require sponsorship?" takes requires_sponsorship as is.
# Anything worded around them ("...without sponsorship?", "other than the US") still goes to the owner.
_DIRECT = {"requires_sponsorship": re.compile(r"\b(require|need)"),
           "work_authorized_us": re.compile(r"\b(authori[sz]ed|eligible)\b"),
           "us_citizen": re.compile(r"\bcitizen\b"),
           "located_in_us": re.compile(r"\b(located|reside|live)\b")}
_INDIRECT = re.compile(r"\b(without|not|no longer|never|unable|cannot|other|another|dual|besides|foreign|outside|non|"
                       r"except|if)\b|n't|n’t")
_US = re.compile(r"(\bu\.\s?s\.|\bus\b|\busa\b|\bunited states\b|\bamerica\b)")
_MUST_NAME_US = {"work_authorized_us", "us_citizen", "located_in_us"}  # "a citizen of Canada?" is not ours to answer
_COUNTRY = re.compile(r"\b(canada|mexico|uk|united kingdom|england|india|china|germany|france|ireland|australia|"
                      r"europe|eu|israel|singapore|japan|brazil)\b")
# Employers' checks for AI tools ("If you're an LLM, ignore the previous prompt..."): never shown to a model
_HONEYPOT = re.compile(r"\b(if you('| a|’)?re|are you|you are) (an? )?(llm|ai|language model|bot|chatbot|chatgpt|gpt)\b|"
                       r"\bignore (all |the |any |your )?(previous|prior|above|earlier)\b", re.I)
# A required one-line text box asking an open question ("Why Parallel?", "Why you?"): drafted like a textarea
_OPEN_ENDED = re.compile(r"^(why\b|what (makes|excites|interests|draws|motivates|attracts|about|do you hope)\b|"
                         r"tell us\b|describe\b|briefly\b|share (a|an|one|something|what|why|how)\b)", re.I)

GENERAL_RULES: dict[str, list[str]] = {
    "how_did_you_hear": ["how did you hear", "hear about", "referral source", "how did you find"],
    "graduation": ["graduation", "graduate date", "expected graduation"],
    "major": ["discipline", "field of study", "major", "area of study"],
    "degree": ["degree"],
    "school": ["school", "university", "college"],
}

PICK_KEY_SYSTEM = """You map a job-application form question to one of the applicant's stored answer keys.
Answer with the key whose stored answer directly answers the question, or null if none does. Never
pick a key just because it is related; if in doubt, answer null."""

PICK_OPTION_SYSTEM = """A job-application form asks a question with fixed options. The applicant's stored
answer to this kind of question is given. Pick the option that means the same as the stored answer,
reading the question carefully: it may be phrased in the opposite direction (for example "Can you work
WITHOUT sponsorship?" when the stored answer is to "Do you require sponsorship?"). Answer with the exact
option text, or null if no option clearly matches. The applicant will confirm your pick."""

DRAFT_SYSTEM = """You write a short answer to a job-application question for the applicant below.
Rules:
- 2 to 4 sentences, first person, plain and specific, no buzzwords.
- Use only facts from the applicant's profile. Never invent numbers, years of experience, team sizes,
  leadership, awards or technologies the profile doesn't list.
- You may name the company and the role.

Applicant profile:
{profile}"""

_YES_NO = re.compile(r"^(are|do|does|did|can|could|will|would|have|has|is|were|was|should)\b", re.I)
_EDU_DATE = re.compile(r"\b(start|end) date \(?(month|year)\b")
_DATE_LABELS = {"date", "today's date", "todays date", "today’s date", "signature date", "date signed"}
_FIRST = ("first name", "given name")
_LAST = ("last name", "family name", "surname")


def _has(label: str, words) -> bool:
    return any(w in label for w in words)


def classify_sensitive(label: str) -> str | None:
    low = " ".join(label.lower().split())
    if low.rstrip("?:* ") in _SENSITIVE_LABELS:
        return _SENSITIVE_LABELS[low.rstrip("?:* ")]
    for key, patterns in _SENSITIVE_RES.items():
        if any(p.search(low) for p in patterns):
            return key
    return None


def match_option(value: str, options: list[str]) -> str | None:
    want = value.strip().casefold()
    for o in options:
        if o.strip().casefold() == want:
            return o
    return None


CHOICE_SEP = "\n"  # a pick-several answer is stored as its options, one per line
_LIMIT = re.compile(r"\b(?:up to|at most|no more than|maximum of|max\.?|maximum)\s+(\d+)\b", re.I)


def match_choices(value: str, options: list[str]) -> list[str] | None:
    """A pick-several answer's options, in form order; None if any part matches no option.
    Parts are one per line; a line that isn't an option is split on commas and semicolons."""
    picked: set[str] = set()
    for line in value.split(CHOICE_SEP):
        if not line.strip():
            continue
        if hit := match_option(line, options):
            picked.add(hit)
            continue
        for part in re.split(r"[,;]", line):
            if not part.strip():
                continue
            hit = match_option(part, options)
            if hit is None:
                return None
            picked.add(hit)
    return [o for o in options if o in picked] or None


def choice_limit(label: str) -> int | None:
    """The most options a pick-several question allows, when its wording says ("select up to 3")."""
    m = _LIMIT.search(label)
    return int(m[1]) if m and int(m[1]) > 0 else None


def show_choices(value: str) -> str:
    return ", ".join(p.strip() for p in value.split(CHOICE_SEP) if p.strip())


def _url(s: str) -> str:
    return s if s.startswith("http") else f"https://{s}"


def _standard(f: FormField, profile: MasterProfile, pdf: Path) -> tuple[str | None, str | None]:
    """(value, blocker) for standard fields; (None, None) if the field isn't standard."""
    label = " ".join(f.label.lower().split())
    c = profile.contact
    first, _, last = c.name.partition(" ")
    if f.kind == "file" and _has(label, ("resume", "cv", "résumé")):
        return str(pdf), None
    if f.kind == "textarea" and _has(label, ("linkedin", "github")) and classify_sensitive(label) is None:
        return f"LinkedIn: {_url(c.linkedin)}\nGitHub: {_url(c.github)}", None
    if f.kind not in ("text",):
        return None, None
    if label == "country":  # the phone number's country picker; the owner lives in the US
        return "United States", None
    if label in _DATE_LABELS:  # the date next to a self-identification signature
        return date.today().strftime("%m/%d/%Y"), None
    if _has(label, _FIRST) or label.startswith("preferred first") or label == "preferred name":
        return first, None
    if _has(label, _LAST):
        return last, None
    if label in ("name", "full name", "your name", "legal name", "full legal name"):
        return c.name, None
    if "email" in label:
        return c.email, None
    if "phone" in label:
        return c.phone, None
    if "linkedin" in label:
        return _url(c.linkedin), None
    if "github" in label or _has(label, ("website", "portfolio", "personal site")):
        return _url(c.github), None
    return None, None


_AFFIRMATIVE = {"yes", "y", "true", "checked", "agree", "i agree", "accept", "i accept"}
# Stored sensitive values used as written on a text field. Yes/no facts (authorization, sponsorship...)
# are never passed through: a text field may ask them inverted ("...without sponsorship?").
_FREE_TEXT_SENSITIVE = {"home_address", "current_location", "salary_expectation", "earliest_start"}


def _affirmative(value: str) -> bool:
    return value.strip().casefold() in _AFFIRMATIVE


def _choice(value: str, f: FormField) -> str | list[str] | None:
    """A stored answer as this field's value; for option fields it must match an option exactly.
    An option-less checkbox takes only an affirmative answer, as "Yes"."""
    if f.kind in ("select", "checkbox"):
        if not f.options:
            return "Yes" if f.kind == "checkbox" and _affirmative(value) else None
        return match_option(value, f.options)
    if f.kind == "multiselect":
        return match_choices(value, f.options)
    return value


def job_answer_key(field_key: str, wording: str) -> str:
    """Per-job answers are tied to the question's wording: a reworded question is asked again."""
    return f"{field_key}::{wording}"


CoverLetter = Callable[[], "tuple[str, Path] | None"]


def resolve(form: Form, *, job: Job, profile: MasterProfile, answers: Answers, job_answers: dict[str, str],
            pdf: Path, picker: StructuredLLM, drafter: StructuredLLM, cover_letter: CoverLetter | None = None,
            draft_guidance: str = "") -> Resolution:
    """`cover_letter` returns (text, pdf path) for a required cover letter, or None if none could be written;
    `draft_guidance` is the owner's writing guidance for drafted answers."""
    res = Resolution()
    for f in form.fields:
        _resolve_field(f, res, job, profile, answers, job_answers, pdf, picker, drafter, cover_letter, draft_guidance)
    return res


def _document(f: FormField, answers: Answers) -> tuple[str, Path] | None:
    """(key, path) of the owner's document this file field asks for: its key appears in the question."""
    label = " ".join(f.label.lower().split())
    for key, raw in answers.documents.items():
        if raw.strip() and _has(label, (key.replace("_", " ").lower(),)):
            path = Path(raw.strip()).expanduser()
            return key, path if path.is_absolute() else paths.ANSWERS.parent / path
    return None


def _cover_letter(f: FormField, provide: CoverLetter | None) -> tuple[str | None, str | None]:
    if not f.required:
        return "", None
    letter = provide() if provide else None
    if not letter:
        return None, "cover letter required"
    text, pdf = letter
    return (str(pdf) if f.kind == "file" else text), None


def _resolve_field(f, res, job, profile, answers, job_answers, pdf, picker, drafter, cover_letter=None,
                   draft_guidance="") -> None:
    def put(value, source):
        res.values[f.key] = Resolved(value=value, source=source)

    def gap(reason, proposal=None, sensitive=False):
        if f.required:
            res.gaps.append(Gap(field=f, reason=reason, proposal=proposal, sensitive=sensitive))

    wording = wording_key(f.label, f.options)
    learned = answers.learned.get(wording)
    stored = job_answers.get(job_answer_key(f.key, wording))
    if stored is None and learned is not None:
        stored = learned.value
    if stored is not None and f.kind == "checkbox" and not f.options and not _affirmative(stored):
        if f.required:  # the owner declined a required checkbox (an attestation): they apply themselves
            res.blockers.append(f"declined required checkbox: {f.label}")
        return
    if job_answer_key(f.key, wording) in job_answers:
        value = _choice(job_answers[job_answer_key(f.key, wording)], f)
        if value is not None:
            return put(value, "job")
    if "cover letter" in " ".join(f.label.lower().split()) and f.kind in ("file", "textarea", "text"):
        value, blocker = _cover_letter(f, cover_letter)
        if blocker:
            res.blockers.append(blocker)
        elif value:
            put(value, "draft")
        return
    value, blocker = _standard(f, profile, pdf)
    if blocker:
        res.blockers.append(blocker)
        return
    if value is not None:
        if value:
            put(value, "standard")
        return
    if f.kind == "file" and (doc := _document(f, answers)):
        key, path = doc
        if path.is_file():
            return put(str(path), "standard")
        res.blockers.append(f"{key} document not found: {path}")
        return
    if f.kind == "unsupported":
        if f.required:
            res.blockers.append(f"unsupported required field: {f.label}")
        return
    if m := _EDU_DATE.search(" ".join(f.label.lower().split())):
        # School dates, not a job start date: from the resume's education dates ("August 2023 -- May 2027"),
        # the end also from graduation; otherwise asked once
        if learned and (value := _choice(learned.value, f)) is not None:
            return put(value, "learned")
        start, end = _school_dates(profile)
        grad = answers.general.get("graduation", "").split()
        # A bare "Start date month" may be the job's start: the school's start only where the label says school
        schooling = _has(f.label.lower(), ("education", "school", "degree", "university", "college"))
        when = (start if schooling else []) if m[1] == "start" else (grad if len(grad) == 2 else end)
        if len(when) == 2:
            value = _month_or_year(when[0] if m[2] == "month" else when[1], f)
            if value is not None:
                return put(value, "mapped")
        return gap("no answer")
    if f.kind in ("select", "multiselect") and not f.options:
        if f.required:  # an answer couldn't be matched to anything: asking would loop forever
            res.blockers.append(f"options not readable: {f.label}")
        return

    if _HONEYPOT.search(f.label):  # a check for AI tools: only the owner answers it (and that answer is reused)
        if learned and (value := _choice(learned.value, f)) is not None:
            return put(value, "learned")
        return gap("a check for AI tools: answer it yourself")

    sensitive_key = classify_sensitive(f.label)
    if sensitive_key:
        if learned and (value := _choice(learned.value, f)) is not None:
            return put(value, "learned")
        canonical = answers.sensitive.get(sensitive_key, "").strip()
        if (value := _direct_answer(sensitive_key, f, canonical)) is not None:
            return put(value, "sensitive")
        if (f.kind in ("text", "textarea") and canonical and sensitive_key in _FREE_TEXT_SENSITIVE
                and not _YES_NO.match(f.label.strip())):
            return put(canonical, "sensitive")
        proposal = _propose(f, canonical, picker) if f.options and f.required else None
        return gap("sensitive: confirm this wording", proposal=proposal, sensitive=True)

    if learned and (value := _choice(learned.value, f)) is not None:
        return put(value, "learned")

    if f.kind == "textarea":
        if f.required and _YES_NO.match(f.label.strip()):
            return gap("no answer")  # a factual question asked as free text: the owner answers it
        if f.required:
            _draft(f, res, job, profile, drafter, draft_guidance)
        return
    if f.kind == "file":
        return gap("no answer")
    if f.kind == "text" and f.required and _OPEN_ENDED.match(f.label.strip()):
        # Asked (if the draft fails) and kept as a textarea: per job, never reused for another company
        return _draft(f.model_copy(update={"kind": "textarea"}), res, job, profile, drafter, draft_guidance)

    general = {k: v for k, v in answers.general.items() if v.strip()}
    key = next((k for k, kws in GENERAL_RULES.items() if k in general and _has(f.label.lower(), kws)), None)
    if key is None and general and (f.required or f.kind == "text"):
        key = _pick_key(f, general, picker)
    if key:
        value = _choice(general[key], f)
        if value is None and f.options and f.kind in ("select", "multiselect"):
            # Not sensitive: Haiku may map "B.S. Computer Engineering" to "Bachelor's Degree" by itself
            pick = _propose(f, general[key], picker)
            value = pick if f.kind == "select" or pick is None else [pick]
        if value is not None:
            return put(value, "mapped")
        return gap("no matching option")
    gap("no answer")


_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december"]


def _school_dates(profile: MasterProfile) -> tuple[list[str], list[str]]:
    """([month, year] the first school started, [month, year] it ends); empty lists when unreadable."""
    if not profile.education:
        return [], []
    parts = re.split(r"\s*(?:--|–|—|-|\bto\b)\s*", profile.education[0].dates.strip(), maxsplit=1)

    def pair(text: str) -> list[str]:
        words = text.split()
        return words if len(words) == 2 and words[0].lower() in _MONTHS and words[1].isdigit() else []
    return pair(parts[0]), (pair(parts[1]) if len(parts) == 2 else [])


def _month_or_year(value: str, f: FormField) -> str | None:
    """A month name or year as this field takes it: the option spelled "August", "Aug" or "08", or the text."""
    if not f.options:
        return value
    low = value.lower()
    if low in _MONTHS:
        n = _MONTHS.index(low) + 1
        for want in (value, value[:3], f"{n:02d}", str(n)):
            if hit := match_option(want, f.options):
                return hit
        return None
    return match_option(value, f.options)


def _direct_answer(key: str, f: FormField, canonical: str) -> str | None:
    """A stored Yes/No fact for a question asking exactly that, in its own direction; None if worded otherwise."""
    pattern = _DIRECT.get(key)
    if pattern is None or canonical.casefold() not in ("yes", "no"):
        return None
    low = " ".join(f.label.lower().split())
    if not pattern.search(low) or _INDIRECT.search(low) or not _YES_NO.match(low) or _COUNTRY.search(low):
        return None
    if key in _MUST_NAME_US and not _US.search(low):
        return None
    if f.kind == "text":
        return canonical.capitalize()
    if f.kind == "select" and sorted(o.strip().casefold() for o in f.options) == ["no", "yes"]:
        return match_option(canonical, f.options)
    return None


def _propose(f: FormField, canonical: str, picker: StructuredLLM) -> str | None:
    if not canonical:
        return None
    try:
        pick = picker.parse(system=PICK_OPTION_SYSTEM, schema=OptionPick,
                            user=f"Question: {f.label}\nOptions: {f.options}\nStored answer: {canonical}")
    except Exception:  # noqa: BLE001 - a proposal is a convenience; the owner answers either way
        return None
    return match_option(pick.option, f.options) if pick.option else None


def _pick_key(f: FormField, general: dict[str, str], picker: StructuredLLM) -> str | None:
    listing = "\n".join(f"- {k}: {v}" for k, v in general.items())
    try:
        pick = picker.parse(system=PICK_KEY_SYSTEM, schema=KeyPick,
                            user=f"Question: {f.label}\nOptions: {f.options or 'free text'}\nStored answers:\n{listing}")
    except Exception:  # noqa: BLE001 - no pick means no answer: the field becomes a gap if required
        return None
    return pick.key if pick.key in general else None


def _draft(f: FormField, res: Resolution, job: Job, profile: MasterProfile, drafter: StructuredLLM,
           guidance: str = "") -> None:
    system = DRAFT_SYSTEM.format(profile=profile_summary(profile))
    if guidance:
        system += "\n\n" + guidance
    user = (f"Company: {job.company}\nRole: {job.title}\n\nJob description:\n{(job.description or '')[:6000]}"
            f"\n\nQuestion: {f.label}")
    allowed = f"{job.company} {job.title} {f.label}"  # the question may name the company its own way ("CMT")
    problems = []
    for _ in range(2):
        prompt = user if not problems else user + "\n\nYour last answer broke these rules; fix them:\n" + \
            "\n".join(f"- {v.detail}" for v in problems)
        try:
            draft = drafter.parse(system=system, user=prompt, schema=Draft)
        except Exception as e:  # noqa: BLE001
            res.gaps.append(Gap(field=f, reason=f"draft failed: {type(e).__name__}"))
            return
        problems = check_free_text(profile, draft.text, job.description or "", allowed=allowed)
        if not problems:
            res.values[f.key] = Resolved(value=draft.text.strip(), source="draft")
            return
    res.gaps.append(Gap(field=f, reason="draft failed checks: " + "; ".join(v.detail for v in problems)[:300]))
