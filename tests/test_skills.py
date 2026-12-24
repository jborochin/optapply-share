from pathlib import Path

from optapply import skills
from optapply.discovery.prefs import Preferences
from optapply.discovery.score import JobScore, score_job
from optapply.job import JobPosting
from optapply.profile.models import load_master
from optapply.resume.plan import baseline_plan
from optapply.tailor.tailor import tailor
from optapply.tracker import Job

SKILL = """---
name: demo
description: a demo skill
---

# Demo

## When to Use This Skill

- when asked

## Core Rules

Lead with the most relevant bullet.

### Sub point
Keep it short.

## Output Format

Wrap everything in a code block.

## Implementation Notes

- internal
"""


def make(tmp_path: Path, name="demo", text=SKILL) -> Path:
    d = tmp_path / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(text, encoding="utf-8")
    return tmp_path


def test_guidance_keeps_the_advice_and_drops_chat_only_sections(tmp_path):
    skills.guidance.cache_clear()
    g = skills.guidance(("demo",), make(tmp_path))
    assert "Lead with the most relevant bullet." in g and "Keep it short." in g
    assert "when asked" not in g and "code block" not in g and "internal" not in g
    assert "description:" not in g
    # the program's own rules always win over the skill
    assert "rules above always win" in g


def test_missing_skill_is_skipped_and_no_names_means_nothing(tmp_path):
    skills.guidance.cache_clear()
    base = make(tmp_path)
    assert skills.guidance((), base) == ""
    assert skills.guidance(("nope",), base) == ""
    g = skills.guidance(("nope", "demo"), base)
    assert "Lead with the most relevant bullet." in g


def test_default_dir_is_the_owner_skills_folder():
    assert skills.default_dir() == Path.home() / ".claude" / "skills"


class Capture:
    def __init__(self, out):
        self.out, self.system = out, None

    def parse(self, *, system, user, schema):
        self.system = system
        return self.out


def test_tailor_prompt_carries_the_guidance():
    p = load_master()
    llm = Capture(baseline_plan(p))
    tailor(p, JobPosting(company="Acme", title="SWE", description="Python"), llm, guidance="GUIDE-XYZ")
    assert llm.system.rstrip().endswith("GUIDE-XYZ")


def test_score_prompt_carries_the_scoring_guidance(tmp_path):
    skills.guidance.cache_clear()
    base = make(tmp_path)
    prefs = Preferences(roles=["backend"], categories=[], exclude_title_words=[], preferred_locations=[],
                        skills={"scoring": ["demo"]}, skills_dir=str(base))
    llm = Capture(JobScore(score=60, reason="r", dealbreakers=[]))
    job = Job(id=1, simplify_id="1", company="Acme", title="SWE", locations=["Austin, TX"], url="u", ats="lever",
              category="Software", posted_at=0, description="Python", state="described", state_reason="", score=None,
              score_reason="", out_dir=None, nonce="n", attempts=0)
    score_job(job, prefs, "summary", llm)
    assert "Lead with the most relevant bullet." in llm.system
