"""Fill the LaTeX template from the master profile and a tailoring plan."""
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from optapply import paths
from optapply.profile.models import MasterProfile
from optapply.resume.latex import latex
from optapply.resume.plan import EntryPick, TailoringPlan


def _env(template_dir: Path) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        block_start_string="((*",
        block_end_string="*))",
        variable_start_string="(((",
        variable_end_string=")))",
        comment_start_string="((=",
        comment_end_string="=))",
        autoescape=False,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    env.filters["latex"] = latex
    return env


_API = re.compile(r"\bAPIs?\b")
# Width budget for a project heading line ("Name | tech, tech    dates"), in average-character units.
# Calibrated against pdflatex's overfull-alignment warnings for this template: bold name characters
# run wider than plain text, italic tech names narrower.
HEADING_BUDGET = 103.0  # largest value with no overfull heading across all 13 projects (see test_compile)


def _heading_width(name: str, tech: list[str], dates: str) -> float:
    return 1.15 * len(name) + 0.9 * len(", ".join(tech)) + len(dates)


def heading_tech(name: str, tech: list[str], dates: str) -> list[str]:
    """The technologies shown in a project heading: no APIs, and trimmed from the end until it fits."""
    shown = [t for t in tech if not _API.search(t)]
    while shown and _heading_width(name, shown, dates) > HEADING_BUDGET:
        shown.pop()
    return shown


def _bullets(p: MasterProfile, pick: EntryPick) -> list[str]:
    return [b.rewrite or p.bullet(b.id).text for b in pick.bullets]


def render_tex(p: MasterProfile, plan: TailoringPlan, template: Path = paths.TEMPLATE) -> str:
    experiences = {x.id: x for x in p.experience}
    projects = {pr.id: pr for pr in p.projects}
    context = {
        "c": p.contact,
        "education": p.education,
        "coursework": plan.coursework,
        "experience": [
            {**experiences[pick.id].model_dump(exclude={"bullets"}), "bullets": _bullets(p, pick)}
            for pick in plan.experience
        ],
        "projects": [
            {**projects[pick.id].model_dump(exclude={"bullets"}), "bullets": _bullets(p, pick),
             "tech": heading_tech(projects[pick.id].name, projects[pick.id].tech, projects[pick.id].dates)}
            for pick in plan.projects
        ],
        "skills": plan.skills,
    }
    return _env(template.parent).get_template(template.name).render(**context)
