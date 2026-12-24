"""The master profile: the only source of truth for tailored resumes."""
from collections import Counter
from pathlib import Path

import yaml
from pydantic import BaseModel

from optapply import paths


class Bullet(BaseModel):
    id: str
    text: str


class Experience(BaseModel):
    id: str
    title: str
    company: str
    location: str
    dates: str
    tech: list[str] = []  # used in the role; never rendered, but a rewrite may name it
    bullets: list[Bullet]
    confirmed_tech: list[str] = []
    declined_tech: list[str] = []


class Project(BaseModel):
    id: str
    name: str
    tech: list[str] = []
    dates: str = ""
    bullets: list[Bullet]
    confirmed_tech: list[str] = []
    declined_tech: list[str] = []


class Education(BaseModel):
    school: str
    location: str
    degree: str
    gpa: str
    dates: str
    coursework: list[str]


class Contact(BaseModel):
    name: str
    phone: str
    email: str
    linkedin: str
    github: str


class SkillGroup(BaseModel):
    group: str
    items: list[str]
    extra: list[str] = []


class MasterProfile(BaseModel):
    contact: Contact
    education: list[Education]
    experience: list[Experience]
    projects: list[Project]
    skills: list[SkillGroup]

    def entries(self) -> list[Experience | Project]:
        return [*self.experience, *self.projects]

    def entry(self, entry_id: str) -> "Experience | Project":
        for entry in self.entries():
            if entry.id == entry_id:
                return entry
        raise KeyError(entry_id)

    def bullet(self, bullet_id: str) -> Bullet:
        for entry in self.entries():
            for b in entry.bullets:
                if b.id == bullet_id:
                    return b
        raise KeyError(bullet_id)

    def owner_of(self, bullet_id: str) -> str:
        for entry in self.entries():
            if any(b.id == bullet_id for b in entry.bullets):
                return entry.id
        raise KeyError(bullet_id)


def load_master(path: Path | None = None, answers_path: Path | None = None) -> MasterProfile:
    """Load master.yaml and merge the owner's technology answers (defaults resolved at call time)."""
    from optapply.profile.answers import load_answers

    path, answers_path = path or paths.MASTER, answers_path or paths.TECH_ANSWERS
    with open(path, encoding="utf-8") as f:
        p = MasterProfile.model_validate(yaml.safe_load(f))
    answers = load_answers(answers_path)
    for entry in p.entries():
        if entry.id in answers:
            entry.confirmed_tech = answers[entry.id]["confirmed"]
            entry.declined_tech = answers[entry.id]["declined"]
    return p


def profile_problems(p: MasterProfile) -> list[str]:
    problems: list[str] = []
    ids = [e.id for e in p.entries()] + [b.id for e in p.entries() for b in e.bullets]
    for dup, n in Counter(ids).items():
        if n > 1:
            problems.append(f"duplicate id {dup}")
    entry_text = " ".join(
        " ".join(e.tech) + " " + " ".join(b.text for b in e.bullets) for e in p.entries()
    ).lower()
    for group in p.skills:
        for skill in group.extra:
            if skill.lower() not in entry_text:
                problems.append(f"extra skill {skill} not backed by any entry")
    return problems
