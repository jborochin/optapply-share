"""Score a posting's fit with Claude Haiku: cheap triage before Opus tailors the good ones."""
from dataclasses import dataclass

from pydantic import BaseModel

from optapply import skills
from optapply.apply.answers import Answers
from optapply.discovery.filters import mentions_preferred
from optapply.discovery.prefs import Preferences
from optapply.llm import StructuredLLM, make_structured_llm
from optapply.profile.models import MasterProfile
from optapply.tracker import Job

SCORER_MODEL = "claude-haiku-5-5"
PREFERRED_BONUS = 5

SYSTEM = """\
You screen job postings for one candidate and rate how well each fits them. Be decisive and brief.

Candidate:
{summary}

What they want: full-time new-grad roles{roles}. Located in the US or remote within the US.
Preferred locations (a mild plus, not a requirement): {preferred}.{authorization}

Dealbreakers (list each one that applies in `dealbreakers`, otherwise leave it empty):
- requires 2+ years of full-time professional experience
- requires a master's degree or PhD
- not full-time (internship, co-op, contract, part-time)
- not located in or remote within the US
{extra_dealbreakers}
Score 0-100 for fit with the candidate's background and wants: 90+ excellent fit, 70 good, 50 plausible,
below 40 poor. Give a one-sentence reason.
"""


class JobScore(BaseModel):
    score: int
    reason: str
    dealbreakers: list[str]


@dataclass(frozen=True)
class WorkAuth:
    """What the scorer is told about the candidate's US work authorization, and the dealbreakers it implies."""
    note: str = ""
    dealbreakers: tuple[str, ...] = ()


def _yes_no(value: str) -> bool | None:
    v = value.strip().lower()
    return True if v in ("yes", "y", "true") else False if v in ("no", "n", "false") else None


def work_authorization(answers: Answers) -> WorkAuth:
    """From the owner's own answers (us_citizen, requires_sponsorship); blank or unclear answers say nothing."""
    citizen = _yes_no(answers.sensitive.get("us_citizen", ""))
    sponsor = _yes_no(answers.sensitive.get("requires_sponsorship", ""))
    if citizen:
        return WorkAuth("They are a US citizen and need no sponsorship, so postings that require citizenship or "
                        "clearance eligibility are fine.")
    if sponsor:
        return WorkAuth("They will need visa sponsorship to work in the US.",
                        ("the posting rules out visa sponsorship, or requires US citizenship or security clearance "
                         "eligibility",))
    if sponsor is False:
        if citizen is False:
            return WorkAuth("They can work in the US without sponsorship but are not a US citizen.",
                            ("requires US citizenship or security clearance eligibility",))
        return WorkAuth("They can work in the US without sponsorship.")
    return WorkAuth()


def profile_summary(p: MasterProfile) -> str:
    edu = p.education[0]
    lines = [f"{edu.degree}, {edu.school}, {edu.dates} (GPA {edu.gpa})"]
    lines += [f"{x.title} at {x.company} ({x.dates})" for x in p.experience]
    lines.append("Projects: " + ", ".join(pr.name for pr in p.projects))
    lines += [f"{g.group}: {', '.join(g.items)}" for g in p.skills]
    return "\n".join(lines)


def score_job(job: Job, prefs: Preferences, summary: str, llm: StructuredLLM,
              auth: WorkAuth = WorkAuth()) -> tuple[int, str, list[str]]:
    roles = ", ".join(prefs.roles)
    extra = list(auth.dealbreakers)
    if roles:  # the field they want; a closely related title isn't a dealbreaker
        extra.append(f"not the kind of role they want ({roles}); closely related roles in the same field are fine")
    system = SYSTEM.format(summary=summary, roles=f" ({roles})" if roles else "",
                           preferred=", ".join(prefs.preferred_locations) or "none",
                           authorization=f" {auth.note}" if auth.note else "",
                           extra_dealbreakers="".join(f"- {x}\n" for x in extra))
    if extra := skills.for_prefs(prefs, "scoring"):
        system += "\n" + extra
    user = (f"Company: {job.company}\nTitle: {job.title}\nLocations: {'; '.join(job.locations)}\n\n"
            f"Description:\n{job.description or ''}")
    result = llm.parse(system=system, user=user, schema=JobScore)
    score = result.score + (PREFERRED_BONUS if mentions_preferred(job.locations, prefs.preferred_locations) else 0)
    return max(0, min(100, score)), result.reason, list(result.dealbreakers)


def make_scorer_llm() -> StructuredLLM:
    # Claude Haiku 5.5 has no server-side refusal fallback; a refused job is retried on the next run.
    return make_structured_llm(SCORER_MODEL, "low", fallbacks=False)
