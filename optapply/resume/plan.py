"""The tailoring plan: which master bullets to use, in what order, with optional rewrites.

The LLM produces this structure; it never produces names, titles, dates or other fixed fields.
"""
from pydantic import BaseModel

from optapply.profile.models import MasterProfile


class BulletPick(BaseModel):
    id: str
    rewrite: str | None = None


class EntryPick(BaseModel):
    id: str
    bullets: list[BulletPick]


class SkillPick(BaseModel):
    group: str
    items: list[str]


class TailoringPlan(BaseModel):
    experience: list[EntryPick]
    projects: list[EntryPick]
    skills: list[SkillPick]
    coursework: list[str]


def _all_bullets(entry) -> EntryPick:
    return EntryPick(id=entry.id, bullets=[BulletPick(id=b.id) for b in entry.bullets])


def baseline_plan(
    p: MasterProfile,
    project_ids: tuple[str, ...] | None = None,
    coursework: list[str] | None = None,
) -> TailoringPlan:
    projects = {pr.id: pr for pr in p.projects}
    if project_ids is None:
        project_ids = tuple(pr.id for pr in p.projects[:3])
    return TailoringPlan(
        experience=[_all_bullets(x) for x in p.experience],
        projects=[_all_bullets(projects[pid]) for pid in project_ids],
        skills=[SkillPick(group=g.group, items=list(g.items)) for g in p.skills],
        coursework=list(coursework) if coursework is not None else p.education[0].coursework[:7],
    )
