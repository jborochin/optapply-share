"""The owner's job-search preferences (profile/preferences.yaml)."""
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel

from optapply import paths

LISTINGS_URL = "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/.github/scripts/listings.json"


class SkillPrefs(BaseModel):
    """Names of the owner's skills (folders in skills_dir) whose advice goes into each prompt."""
    tailor: list[str] = []
    answers: list[str] = []
    cover_letter: list[str] = []
    scoring: list[str] = []


class Preferences(BaseModel):
    roles: list[str]
    categories: list[str]
    exclude_title_words: list[str]
    allow_title_phrases: list[str] = []  # phrases that never count as excluded (e.g. "member of technical staff")
    preferred_locations: list[str]
    country: str = "US"
    score_threshold: int = 45
    max_tailor_per_run: int = 40
    lookback_days: int = 14
    listings_url: str = LISTINGS_URL
    apply_mode: Literal["dry_run", "live"] = "dry_run"  # only this file switches it; no phone command can
    daily_submit_cap: int = 30
    per_company_open_cap: int = 3
    apply_pacing_seconds: int = 20
    skills: SkillPrefs = SkillPrefs()
    skills_dir: str = ""  # default ~/.claude/skills
    google_sheet_id: str = ""  # the sheet each application is appended to; empty turns it off
    google_sheet_tab: str = "Sheet1"


def load_preferences(path: Path | None = None) -> Preferences:
    path = Path(path or paths.PREFERENCES)
    return Preferences.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
