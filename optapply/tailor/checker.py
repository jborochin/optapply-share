"""Deterministic checks that a tailoring plan invents nothing.

Structural rules keep the plan inside the master profile; rewrite rules make sure a reworded
bullet adds no number, magnitude or proper term that its source bullet / the profile lacks.
"""
import re
from collections import Counter

from pydantic import BaseModel

from optapply.profile.models import MasterProfile
from optapply.resume.plan import TailoringPlan
from optapply.terms import TOKEN, norm, tokens

REWRITE_CODES = {"new_number", "new_magnitude", "new_claim", "unknown_term", "moved_term", "unsafe_char",
                 "dropped_number", "changed_metric"}
BULLETS_PER_ENTRY = (2, 4)
PROJECTS = (1, 4)
MAX_TOTAL_BULLETS = 18  # more than this can't reach one page within the fit loop's drops

# Words that change a quantity, rate or scale. A rewrite may use one only if its source bullet does.
MAGNITUDES = {
    "thousand", "thousands", "million", "millions", "billion", "billions", "trillion", "trillions",
    "hundred", "hundreds", "dozen", "dozens", "k", "m", "b", "bn",
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
    "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty",
    "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety",
    "double", "doubled", "doubling", "triple", "tripled", "tripling", "quadrupled", "halved", "halving",
    "twice", "thrice", "tenfold",
    "second", "seconds", "minute", "minutes", "hour", "hours", "hourly", "day", "days", "daily",
    "week", "weeks", "weekly", "month", "months", "monthly", "quarter", "quarterly",
    "year", "years", "yearly", "annual", "annually", "decade", "decades",
}
# Words that claim seniority, ownership or recognition. Same rule: only if the source bullet has them.
CLAIMS = {
    "led", "lead", "leads", "leading", "leader", "leadership", "managed", "manage", "manages", "managing",
    "manager", "mentored", "mentoring", "supervised", "directed", "headed", "owned", "owner", "ownership",
    "spearheaded", "sole", "solely", "single", "handedly", "independently", "award", "awarded", "awards",
    "patent", "patented", "published", "promoted", "founded", "founder", "chief", "principal", "senior",
    "team", "teams",
}
# Outcome words a rewrite may not add: shipping, adoption and causation must come from the source bullet.
OUTCOMES = {
    "zero", "production", "shipped", "ship", "launched", "adopted", "adoption", "users", "customers",
    "drove", "drive", "drives", "driving", "caused", "causing",
}
# Generic words that show up inside skill names; they don't identify a technology on their own.
_GENERIC_TECH_WORDS = {"code", "api", "rest", "learn", "js", "v", "native", "boot", "tool", "unix"}
# Non-ASCII characters known to compile with the template's default font encoding.
_SAFE_CHARS = set("–—‘’“”…")

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_STANDALONE_NUMBER = re.compile(r"(?<![A-Za-z0-9.,-])\d+(?:[.,]\d+)*")  # 95%, 8-bit; not p99, LC-3, MAX3421E
_QUANTITY = r"\d[\d.,]*%?(?:\s+(?:ms|seconds?|minutes?|hours?|days?|weeks?|months?))?"
_BEFORE_AFTER = re.compile(rf"from {_QUANTITY} to {_QUANTITY}", re.I)


class Violation(BaseModel):
    code: str
    detail: str
    bullet_id: str | None = None
    terms: list[str] = []


def _numbers(s: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(s)}


_tokens = tokens
_norm = norm


def _before_after(s: str) -> set[str]:
    return {re.sub(r"\s+", " ", m.lower()) for m in _BEFORE_AFTER.findall(s.replace("**", ""))}


def _norms(s: str) -> set[str]:
    return {_norm(t) for t in _tokens(s)}


def _words(s: str, wordlist: set[str]) -> set[str]:
    return {t.lower() for t in _tokens(s) if t.lower() in wordlist}


def _is_term(token: str) -> bool:
    has_alpha = any(c.isalpha() for c in token)
    return any(c.isupper() for c in token) or (has_alpha and any(c.isdigit() for c in token))


def _terms(s: str) -> set[str]:
    """Normalized proper terms in a bullet, ignoring its first (sentence-initial) word."""
    return {_norm(t) for t in _tokens(s)[1:] if _is_term(t)}


def _posting_terms(posting: str) -> set[str]:
    """Words the posting writes only capitalized (Kafka, Terraform, Go): its technology names."""
    tokens = _tokens(posting)
    lowercase = {t for t in tokens if t == t.lower()}
    return {_norm(t) for t in tokens if _is_term(t) and t.lower() not in lowercase}


class _Context:
    def __init__(self, p: MasterProfile, posting: str):
        texts: list[str] = []
        for e in p.education:
            texts += [e.school, e.degree, e.location, *e.coursework]
        for x in p.experience:
            texts += [x.title, x.company, x.location, *x.tech]
        for pr in p.projects:
            texts += [pr.name, *pr.tech]
        for entry in p.entries():
            texts += [b.text for b in entry.bullets]
        for g in p.skills:
            texts += [g.group, *g.items, *g.extra]
        self.vocab = {_norm(t) for text in texts for t in _tokens(text)}
        tech_texts = [s for g in p.skills for s in [*g.items, *g.extra]] + [t for e in p.entries() for t in e.tech]
        self.tech = {_norm(t) for s in tech_texts for t in _tokens(s)}
        self.tech |= {t for entry in p.entries() for b in entry.bullets for t in _terms(b.text)}
        self.tech -= _GENERIC_TECH_WORDS
        self.entry_words: dict[str, set[str]] = {}
        for x in p.experience:
            self.entry_words[x.id] = _norms(" ".join([x.company, x.title, *x.tech, *(b.text for b in x.bullets)]))
        for pr in p.projects:
            self.entry_words[pr.id] = _norms(" ".join([pr.name, *pr.tech, *(b.text for b in pr.bullets)]))
        for entry in p.entries():  # technologies the owner confirmed for this entry
            confirmed = {_norm(t) for term in entry.confirmed_tech for t in _tokens(term)}
            self.entry_words[entry.id] |= confirmed
            self.vocab |= confirmed
            self.tech |= confirmed
        self.posting_terms = _posting_terms(posting)


def _check_rewrite(bullet_id: str, owner: str, source: str, rewrite: str, ctx: _Context) -> list[Violation]:
    out = []

    def flag(code: str, detail: str, terms: list[str] | None = None):
        out.append(Violation(code=code, bullet_id=bullet_id, detail=detail, terms=terms or []))

    if not rewrite.strip():
        flag("unknown_term", "empty rewrite")
        return out
    unsafe = sorted({c for c in rewrite if ord(c) > 126 and c not in _SAFE_CHARS and c not in source})
    if unsafe:
        flag("unsafe_char", f"characters that may not compile: {unsafe}")
    new_numbers = _numbers(rewrite) - _numbers(source)
    if new_numbers:
        flag("new_number", f"numbers not in source: {sorted(new_numbers)}")
    kept = {n.replace(",", "") for n in _STANDALONE_NUMBER.findall(source)} - _numbers(rewrite)
    if kept:
        flag("dropped_number", f"numbers from the source bullet are missing: {sorted(kept)}")
    if not kept and (changed := _before_after(source) - _before_after(rewrite)):
        flag("changed_metric", f"keep these before/after figures word for word: {sorted(changed)}")
    new_mags = _words(rewrite, MAGNITUDES) - _words(source, MAGNITUDES)
    if new_mags:
        flag("new_magnitude", f"quantity, rate or scale words not in source: {sorted(new_mags)}")
    new_claims = _words(rewrite, CLAIMS | OUTCOMES) - _words(source, CLAIMS | OUTCOMES)
    if new_claims:
        flag("new_claim", f"seniority, recognition or outcome words not in source: {sorted(new_claims)}")

    moved, unknown = _flagged_phrases(rewrite, _norms(source), ctx.entry_words[owner], ctx)
    if moved:
        flag("moved_term", f"technologies not used in this entry: {moved}", moved)
    if unknown:
        flag("unknown_term", f"terms not in profile: {unknown}", unknown)
    return out


def _flagged_phrases(rewrite: str, source_words: set[str], allowed_here: set[str], ctx: _Context):
    """Technologies the rewrite adds, grouped into phrases ("Google Cloud", "Spring Boot").

    A token is flagged when it is a technology from another entry (moved) or a term the profile lacks
    (unknown). A capitalized neighbour that the source bullet lacks joins the phrase, so the owner is
    asked about the whole name rather than its single words.
    """
    matches = list(TOKEN.finditer(rewrite))
    kinds: list[str | None] = []
    for i, m in enumerate(matches):
        token, n = m.group(), _norm(m.group())
        kind = None
        if n not in source_words:
            if n in ctx.tech and n not in allowed_here:
                kind = "moved"
            elif n not in ctx.vocab:
                first_word_verb = i == 0 and token.lower().endswith(("ed", "ing"))
                if n in ctx.posting_terms or (_is_term(token) and not first_word_verb):
                    kind = "unknown"
            if kind is None and i > 0 and _is_term(token):
                kind = "neighbour"
        kinds.append(kind)

    moved, unknown = [], []
    i = 0
    while i < len(matches):
        if kinds[i] is None:
            i += 1
            continue
        j = i
        while (j + 1 < len(matches) and kinds[j + 1] is not None
               and re.fullmatch(r"[ 	]+", rewrite[matches[j].end():matches[j + 1].start()])):
            j += 1
        run = kinds[i:j + 1]
        phrase = rewrite[matches[i].start():matches[j].end()]
        if "unknown" in run:
            unknown.append(phrase)
        elif "moved" in run:
            moved.append(phrase)
        i = j + 1
    return moved, unknown


# Scale words a free-text answer may never add (it has no source bullet to inherit them from).
_SCALE_WORDS = {"thousand", "thousands", "million", "millions", "billion", "billions", "trillion", "trillions",
                "hundreds", "dozens", "k", "bn", "double", "doubled", "doubling", "triple", "tripled",
                "tripling", "quadrupled", "halved", "halving", "tenfold"}
_FREE_TEXT_CLAIMS = CLAIMS - {"team", "teams"}  # "join your team" claims nothing
_DURATION = re.compile(r"\b\d+\+?\s*(?:years?|months?|yrs?)\b", re.I)  # "3 years" claims experience


def check_free_text(p: MasterProfile, text: str, posting: str, allowed: str = "") -> list[Violation]:
    """Checks for a drafted form answer ("Why this company?"): no numbers the profile lacks, no scale or
    seniority words, and no technology or proper term outside the profile. `allowed` names words that
    may appear anyway, such as the company and job title."""
    ctx = _Context(p, posting)
    # Numbers the role or question itself names ("Software Engineer 1") aren't claims about the applicant
    profile_numbers = {n for text_ in _profile_texts(p) for n in _numbers(text_)} | _numbers(allowed)
    out = []
    if not text.strip():
        return [Violation(code="unknown_term", detail="empty answer")]
    if new := _numbers(text) - profile_numbers:
        out.append(Violation(code="new_number", detail=f"numbers not in profile: {sorted(new)}"))
    if mags := _words(text, _SCALE_WORDS):
        out.append(Violation(code="new_magnitude", detail=f"scale words: {sorted(mags)}"))
    if durations := _DURATION.findall(text):
        out.append(Violation(code="new_number", detail=f"experience lengths: {durations}"))
    if claims := _words(text, _FREE_TEXT_CLAIMS):
        out.append(Violation(code="new_claim", detail=f"seniority or recognition words: {sorted(claims)}"))
    # Sentence-initial capitals and "I" don't make a word a proper term.
    plain = re.sub(r"(^|[.!?]\s+)([A-Z])(?=[a-z])", lambda m: m[1] + m[2].lower(), text.strip())
    ok = _norms(allowed) | {"i", "im", "ive", "id", "ill"}
    _, unknown = _flagged_phrases(plain, ok, ctx.vocab | ok, ctx)
    if unknown:
        out.append(Violation(code="unknown_term", detail=f"terms not in profile: {unknown}", terms=unknown))
    return out


def _profile_texts(p: MasterProfile) -> list[str]:
    texts = [e.gpa for e in p.education] + [e.dates for e in p.education]
    texts += [b.text for entry in p.entries() for b in entry.bullets]
    return texts


def check_plan(p: MasterProfile, plan: TailoringPlan, posting: str = "") -> list[Violation]:
    v: list[Violation] = []
    master_exp = [x.id for x in p.experience]
    master_proj = {pr.id for pr in p.projects}
    plan_exp = [e.id for e in plan.experience]

    for xid in master_exp:
        if xid not in plan_exp:
            v.append(Violation(code="missing_experience", detail=f"experience {xid} is missing"))
    for xid in plan_exp:
        if xid not in master_exp:
            v.append(Violation(code="unknown_entry", detail=f"unknown experience {xid}"))
    known_order = [x for x in plan_exp if x in master_exp]
    if known_order != [x for x in master_exp if x in known_order]:
        v.append(Violation(code="experience_order", detail=f"experiences must stay in order {master_exp}"))

    for pr in plan.projects:
        if pr.id not in master_proj:
            v.append(Violation(code="unknown_entry", detail=f"unknown project {pr.id}"))
    if not PROJECTS[0] <= len(plan.projects) <= PROJECTS[1]:
        v.append(Violation(code="project_count", detail=f"{len(plan.projects)} projects, need {PROJECTS[0]}-{PROJECTS[1]}"))

    ctx = _Context(p, posting)
    seen = Counter(b.id for e in [*plan.experience, *plan.projects] for b in e.bullets)
    total = sum(seen.values())
    if total > MAX_TOTAL_BULLETS:
        v.append(Violation(code="too_many_bullets", detail=f"{total} bullets, at most {MAX_TOTAL_BULLETS} fit one page"))
    for bid, n in seen.items():
        if n > 1:
            v.append(Violation(code="duplicate_bullet", bullet_id=bid, detail=f"{bid} used {n} times"))
    for entry in [*plan.experience, *plan.projects]:
        if not BULLETS_PER_ENTRY[0] <= len(entry.bullets) <= BULLETS_PER_ENTRY[1]:
            v.append(Violation(code="bullet_count", detail=f"{entry.id} has {len(entry.bullets)} bullets, need 2-4"))
        for pick in entry.bullets:
            try:
                owner = p.owner_of(pick.id)
            except KeyError:
                v.append(Violation(code="unknown_bullet", bullet_id=pick.id, detail=f"unknown bullet {pick.id}"))
                continue
            if owner != entry.id:
                v.append(Violation(code="bullet_owner_mismatch", bullet_id=pick.id,
                                   detail=f"{pick.id} belongs to {owner}, not {entry.id}"))
            if pick.rewrite is not None:
                v += _check_rewrite(pick.id, owner, p.bullet(pick.id).text, pick.rewrite, ctx)

    groups = {g.group: g for g in p.skills}
    picked = {s.group: s for s in plan.skills}
    for s in plan.skills:
        if s.group not in groups:
            v.append(Violation(code="unknown_group", detail=f"unknown skill group {s.group}"))
            continue
        allowed = set(groups[s.group].items) | set(groups[s.group].extra)
        for item in s.items:
            if item not in allowed:
                v.append(Violation(code="unknown_skill", detail=f"{item} is not in {s.group}"))
    for g in p.skills:
        have = set(picked[g.group].items) if g.group in picked else set()
        missing = [i for i in g.items if i not in have]
        if missing:
            v.append(Violation(code="missing_base_skill", detail=f"{g.group} is missing {missing}"))

    courses = {c for e in p.education for c in e.coursework}
    for c in plan.coursework:
        if c not in courses:
            v.append(Violation(code="unknown_course", detail=f"unknown course {c}"))
    return v


def strip_bad_rewrites(plan: TailoringPlan, violations: list[Violation]) -> TailoringPlan:
    bad = {x.bullet_id for x in violations if x.code in REWRITE_CODES}
    fixed = plan.model_copy(deep=True)
    for entry in [*fixed.experience, *fixed.projects]:
        for pick in entry.bullets:
            if pick.id in bad:
                pick.rewrite = None
    return fixed
