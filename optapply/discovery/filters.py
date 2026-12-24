"""Free, deterministic filters applied before any LLM call."""
import re
from typing import Literal

US_STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR "
    "PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
)
CA_PROVINCES = set("AB BC MB NB NL NS NT NU ON PE QC SK YT".split())
NON_US_WORDS = [
    "UK", "United Kingdom", "England", "Canada", "India", "Germany", "Ireland", "France", "Netherlands", "Poland",
    "Spain", "Singapore", "Japan", "China", "Australia", "Mexico", "Brazil", "Israel", "Switzerland", "Sweden",
]
_NON_US = re.compile(r"\b(" + "|".join(re.escape(w) for w in NON_US_WORDS) + r")\b", re.IGNORECASE)
_US_WORDS = re.compile(r"\b(USA|United States|U\.S\.|US)\b")
_REGION_CODE = re.compile(r",\s*([A-Z]{2})\b")


def location_kind(loc: str) -> Literal["us", "non_us", "unknown"]:
    codes = set(_REGION_CODE.findall(loc))
    if codes & US_STATES or _US_WORDS.search(loc):
        return "us"
    if codes & CA_PROVINCES or _NON_US.search(loc):
        return "non_us"
    if re.search(r"\bremote\b", loc, re.IGNORECASE):
        return "us"
    return "unknown"


def is_us_job(locations: list[str]) -> bool:
    """Keep a job unless every location is clearly outside the US."""
    return not locations or any(location_kind(loc) != "non_us" for loc in locations)


def excluded_title_word(title: str, words: list[str], allow: list[str] | tuple = ()) -> str | None:
    for phrase in allow:
        title = re.sub(re.escape(phrase), " ", title, flags=re.IGNORECASE)
    for word in words:
        if re.search(rf"\b{re.escape(word)}\b", title, re.IGNORECASE):
            return word
    return None


def mentions_preferred(locations: list[str], preferred: list[str]) -> bool:
    return any(p.lower() in loc.lower() for loc in locations for p in preferred)
