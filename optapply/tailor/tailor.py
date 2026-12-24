"""Ask Claude for a tailoring plan, check it, retry once, then fall back to original wording."""
from dataclasses import dataclass, field

from optapply.job import JobPosting
from optapply.llm import LLMError, LLMLimitReached, StructuredLLM
from optapply.profile.models import MasterProfile
from optapply.resume.plan import TailoringPlan
from optapply.tailor.checker import REWRITE_CODES, Violation, check_plan, strip_bad_rewrites
from optapply.tailor.prompts import build_system_prompt, build_user_prompt
from optapply.terms import term_key


class TailorError(Exception):
    pass


QUESTION_CODES = {"unknown_term", "moved_term"}


@dataclass
class QuestionDraft:
    """A technology the owner should confirm for one entry (asked later; the bullet was reverted)."""

    entry_id: str
    term: str
    bullet_id: str
    rewrite: str


@dataclass
class TailorResult:
    plan: TailoringPlan
    attempts: int
    stripped: list[Violation] = field(default_factory=list)
    questions: list[QuestionDraft] = field(default_factory=list)


def _question_drafts(p: MasterProfile, plan: TailoringPlan, violations: list[Violation]) -> list[QuestionDraft]:
    rewrites = {b.id: b.rewrite for e in [*plan.experience, *plan.projects] for b in e.bullets}
    drafts: list[QuestionDraft] = []
    seen: set[tuple[str, str]] = set()
    for v in violations:
        if v.code not in QUESTION_CODES or not v.bullet_id:
            continue
        entry = p.entry(p.owner_of(v.bullet_id))
        declined = {term_key(t) for t in entry.declined_tech}
        for term in v.terms:
            if "claude" in term_key(term).split():
                continue  # Claude Code stays in Skills, so never ask about it for an entry
            key = (entry.id, term_key(term))
            if term_key(term) in declined or key in seen:
                continue
            seen.add(key)
            drafts.append(QuestionDraft(entry.id, term, v.bullet_id, rewrites.get(v.bullet_id) or ""))
    return drafts


def tailor(p: MasterProfile, job: JobPosting, llm: StructuredLLM, guidance: str = "") -> TailorResult:
    system = build_system_prompt(p, guidance)
    posting = f"{job.title}\n{job.description}"
    feedback = None
    for attempt in (1, 2):
        try:
            plan = llm.parse(system=system, user=build_user_prompt(job, feedback), schema=TailoringPlan)
        except LLMLimitReached:
            raise  # not this job's fault: the pipeline stops and retries it next run
        except LLMError as e:
            raise TailorError(f"LLM call failed: {e}") from e
        violations = check_plan(p, plan, posting)
        if not violations:
            return TailorResult(plan=plan, attempts=attempt)
        feedback = violations

    structural = [v for v in violations if v.code not in REWRITE_CODES]
    if structural:
        raise TailorError("plan still invalid after retry: " + "; ".join(f"{v.code}: {v.detail}" for v in structural))
    fixed = strip_bad_rewrites(plan, violations)
    remaining = check_plan(p, fixed, posting)
    if remaining:
        raise TailorError("plan invalid after stripping rewrites: " + "; ".join(v.detail for v in remaining))
    return TailorResult(plan=fixed, attempts=2, stripped=violations,
                        questions=_question_drafts(p, plan, violations))
