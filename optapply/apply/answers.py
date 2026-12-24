"""The owner's canonical form answers (profile/answers.yaml, gitignored).

- `sensitive`: work authorization, sponsorship, EEO, salary... Only ever used as written, or through a
  wording the owner confirmed.
- `general`: graduation, school, degree... Safe to map onto matching questions.
- `documents`: files to upload when a form asks for them, e.g. `transcript: transcript.pdf` (a relative
  path is relative to the profile folder). A file field whose question names the key gets that file.
- `learned`: answers the owner gave on Telegram, keyed by `wording_key(label, options)` so a reworded
  question (or changed options) is a new question.
"""
import os
import re
import tempfile
import threading
from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError

from optapply import paths


class AnswersFileError(Exception):
    pass


class LearnedAnswer(BaseModel):
    label: str
    options: list[str] = []
    value: str


class Answers(BaseModel):
    sensitive: dict[str, str] = {}
    general: dict[str, str] = {}
    documents: dict[str, str] = {}
    learned: dict[str, LearnedAnswer] = {}


def _norm(s: str) -> str:
    s = re.sub(r"[^a-z0-9 ?]", "", " ".join(str(s).lower().split()))
    return " ".join(s.split())


def wording_key(label: str, options: list[str]) -> str:
    key = _norm(label)
    if options:
        key += " || " + " | ".join(sorted(_norm(o) for o in options))
    return key


def load_answers(path: Path | None = None) -> Answers:
    path = Path(path or paths.ANSWERS)
    if not path.exists():
        return Answers()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for section in ("sensitive", "general"):  # YAML turns bare yes/no into booleans
            if isinstance(data.get(section), dict):
                data[section] = {k: _text(v) for k, v in data[section].items()}
        data["learned"] = data.get("learned") or {}
        data["documents"] = {k: _text(v) for k, v in (data.get("documents") or {}).items()}
        return Answers.model_validate(data)
    except (yaml.YAMLError, ValidationError, AttributeError) as e:
        raise AnswersFileError(f"{path}: {e}") from e


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return str(v)


def save_answers(a: Answers, path: Path | None = None) -> None:
    path = Path(path or paths.ANSWERS)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(a.model_dump(), sort_keys=False, allow_unicode=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# Read-modify-write of answers.yaml is serialized within a process (the dashboard answers in threads).
_WRITE_LOCK = threading.Lock()


def learn(path: Path | None, label: str, options: list[str], value: str, key: str | None = None) -> str:
    """Save an answer for reuse under `key` (default: the wording of `label` + `options`)."""
    with _WRITE_LOCK:
        a = load_answers(path)
        key = key or wording_key(label, options)
        a.learned[key] = LearnedAnswer(label=label, options=list(options), value=value)
        save_answers(a, path)
    return key


def forget(path: Path | None, key: str, value: str) -> bool:
    with _WRITE_LOCK:
        a = load_answers(path)
        if key not in a.learned or a.learned[key].value != value:
            return False
        del a.learned[key]
        save_answers(a, path)
    return True
