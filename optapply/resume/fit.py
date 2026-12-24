"""Render, compile, and drop bullets until the resume fits on one page."""
from dataclasses import dataclass
from pathlib import Path

from optapply.profile.models import MasterProfile
from optapply.resume.compile import compile_pdf, page_count, resume_jobname
from optapply.resume.plan import EntryPick, TailoringPlan
from optapply.resume.render import render_tex

MIN_BULLETS = 2


class FitError(Exception):
    pass


@dataclass
class FitResult:
    plan: TailoringPlan
    pdf: Path
    dropped: list[str]


def _victim(plan: TailoringPlan) -> EntryPick | None:
    """Projects give up bullets before experience does. Within each, the entry with the most bullets
    (above the minimum) loses one; ties go to the later entry."""
    for section in (plan.projects, plan.experience):
        best = None
        for entry in section:
            if len(entry.bullets) > MIN_BULLETS and (best is None or len(entry.bullets) >= len(best.bullets)):
                best = entry
        if best is not None:
            return best
    return None


def fit_one_page(
    p: MasterProfile,
    plan: TailoringPlan,
    out_dir: Path,
    *,
    compile_fn=compile_pdf,
    count_fn=page_count,
    max_drops: int = 5,
) -> FitResult:
    plan = plan.model_copy(deep=True)
    dropped: list[str] = []
    while True:
        pdf = compile_fn(render_tex(p, plan), out_dir, resume_jobname(p))
        pages = count_fn(pdf)
        if pages <= 1:
            return FitResult(plan=plan, pdf=pdf, dropped=dropped)
        victim = _victim(plan)
        if victim is None or len(dropped) >= max_drops:
            Path(pdf).unlink(missing_ok=True)  # never leave an over-long resume under the real filename
            raise FitError(f"resume is {pages} pages after dropping {dropped or 'nothing'}")
        dropped.append(victim.bullets.pop().id)
