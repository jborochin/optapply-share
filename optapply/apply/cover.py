"""Cover letters for applications that require one: drafted by Opus from the profile and the posting,
held to the same truthfulness checks as drafted answers, rendered to a one-page PDF with pdflatex.

The PDF goes in `<job folder>/cover/` so the tailored resume stays the job folder's only PDF.
"""
import logging
from collections.abc import Callable
from pathlib import Path

import yaml
from pydantic import BaseModel

from optapply.llm import StructuredLLM
from optapply.profile.models import MasterProfile
from optapply.resume.compile import compile_pdf
from optapply.resume.latex import latex
from optapply.tailor.checker import check_free_text
from optapply.tracker import Job

log = logging.getLogger(__name__)

SYSTEM = """You write a cover letter for the applicant below, for one specific job.
Rules:
- 250 to 400 words, 3 or 4 paragraphs, first person, plain and specific. No greeting line, no sign-off,
  no address block: just the body paragraphs, separated by blank lines.
- Use only facts from the applicant's profile. Never invent numbers, years of experience, team sizes,
  leadership, awards, employers or technologies the profile doesn't list. Don't claim knowledge of the
  company beyond what the job description says.
- You may name the company and the role.

Applicant profile:
{profile}"""


class CoverLetterText(BaseModel):
    text: str


def draft_cover_letter(profile: MasterProfile, job: Job, llm: StructuredLLM, guidance: str = "") -> str | None:
    """The letter's body text, or None if two drafts both broke the truthfulness rules."""
    data = yaml.safe_dump(profile.model_dump(exclude={"contact"}), sort_keys=False, allow_unicode=True)
    system = SYSTEM.format(profile=data) + ("\n\n" + guidance if guidance else "")
    user = (f"Company: {job.company}\nRole: {job.title}\n\nJob description:\n{(job.description or '')[:8000]}")
    allowed = f"{job.company} {job.title}"
    problems = []
    for _ in range(2):
        prompt = user if not problems else user + "\n\nYour last letter broke these rules; fix them:\n" + \
            "\n".join(f"- {v.detail}" for v in problems)
        text = llm.parse(system=system, user=prompt, schema=CoverLetterText).text.strip()
        problems = check_free_text(profile, text, job.description or "", allowed=allowed)
        if not problems:
            return text
    log.warning("cover letter for job %s failed checks: %s", job.id, "; ".join(v.detail for v in problems))
    return None


TEMPLATE = r"""\documentclass[11pt]{article}
\usepackage[margin=1in]{geometry}
\usepackage[T1]{fontenc}
\usepackage{lmodern}
\pagestyle{empty}
\setlength{\parindent}{0pt}
\setlength{\parskip}{0.8em}
\begin{document}
{\Large\bfseries %(name)s}\\
%(contact)s

\vspace{1em}
Dear Hiring Team,

%(body)s

Sincerely,\\
%(name)s
\end{document}
"""


def render_cover_pdf(profile: MasterProfile, text: str, out_dir: Path) -> Path:
    c = profile.contact
    paragraphs = [" ".join(p.split()) for p in text.split("\n\n") if p.strip()]
    tex = TEMPLATE % {"name": latex(c.name), "contact": latex(f"{c.email} | {c.phone} | {c.linkedin}"),
                      "body": "\n\n".join(latex(p) for p in paragraphs)}
    return compile_pdf(tex, Path(out_dir) / "cover", "_".join(c.name.split()) + "_Cover_Letter")


def cover_letter_provider(profile: MasterProfile, job: Job, llm: StructuredLLM, out_dir: Path, guidance: str = "",
                          render: Callable = render_cover_pdf) -> Callable[[], tuple[str, Path] | None]:
    """A callable that writes the job's cover letter the first time it's needed and reuses it after."""
    memo: dict[str, tuple[str, Path] | None] = {}

    def provide() -> tuple[str, Path] | None:
        if "letter" not in memo:
            try:
                text = draft_cover_letter(profile, job, llm, guidance)
                memo["letter"] = (text, render(profile, text, out_dir)) if text else None
            except Exception as e:  # noqa: BLE001 - no letter means the job keeps its "cover letter required" blocker
                log.warning("no cover letter for job %s: %s", job.id, e)
                memo["letter"] = None
        return memo["letter"]

    return provide
