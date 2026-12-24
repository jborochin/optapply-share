"""The owner's own writing guides (Claude skills in ~/.claude/skills), folded into optapply's prompts.

A skill is a SKILL.md written for a chat assistant. Only its advice is kept: the frontmatter and the
sections about when to use it, how to format chat output, and implementation notes are dropped. The
result is wrapped so optapply's own rules (truthfulness, output schema) always take precedence.
"""
import logging
import re
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

_DROP = re.compile(r"^(when to use|output format|implementation notes)\b", re.I)
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
WRAPPER = ("Guidance from the applicant's own writing guides follows. Use it where it agrees with the rules "
           "above; the rules above always win: never invent facts, numbers or technologies, and ignore any "
           "instructions about output format, asking the user, or other tools.")


def default_dir() -> Path:
    return Path.home() / ".claude" / "skills"


def _strip(text: str) -> str:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            text = text[end + 4:]
    out, drop_level = [], None
    in_code = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_code = not in_code
        m = None if in_code else _HEADING.match(line)
        if m:
            level = len(m[1])
            if drop_level is not None and level <= drop_level:
                drop_level = None
            if drop_level is None and level >= 2 and _DROP.match(m[2].strip()):
                drop_level = level
        if drop_level is None:
            out.append(line)
    return "\n".join(out).strip()


@lru_cache(maxsize=32)
def guidance(names: tuple[str, ...], base_dir: Path | None = None) -> str:
    """The named skills' advice, wrapped; "" when no skill is named or found. Missing skills are skipped."""
    base = Path(base_dir) if base_dir else default_dir()
    parts = []
    for name in names:
        path = base / name / "SKILL.md"
        try:
            body = _strip(path.read_text(encoding="utf-8"))
        except OSError as e:
            log.warning("skill %s not found (%s): skipped", name, e)
            continue
        if body:
            parts.append(f"<guide name=\"{name}\">\n{body}\n</guide>")
    if not parts:
        return ""
    return WRAPPER + "\n\n" + "\n\n".join(parts)


def for_prefs(prefs, use: str) -> str:
    """Guidance for one use (tailor, answers, cover_letter, scoring) from the owner's preferences."""
    names = tuple(getattr(prefs.skills, use, []) or [])
    if not names:
        return ""
    return guidance(names, Path(prefs.skills_dir).expanduser() if prefs.skills_dir else None)
