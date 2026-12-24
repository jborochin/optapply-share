"""The owner's yes/no answers about technologies per experience or project.

Stored apart from master.yaml so the pipeline never rewrites the owner's hand-written profile.
Shape: {entry_id: {confirmed: [term, ...], declined: [term, ...]}}
"""
import os
import tempfile
from pathlib import Path

import yaml

from optapply import paths
from optapply.terms import term_key


class AnswersError(Exception):
    pass


def _as_terms(value, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, int, float)):
        return [str(value)]
    if isinstance(value, list) and all(isinstance(v, (str, int, float)) for v in value):
        return [str(v) for v in value]
    raise AnswersError(f"{where} must be a list of technology names")


def load_answers(path: Path | None = None) -> dict[str, dict[str, list[str]]]:
    path = Path(path or paths.TECH_ANSWERS)
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise AnswersError(f"{path}: not valid YAML ({e})") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise AnswersError(f"{path}: expected 'entry_id: {{confirmed: [...], declined: [...]}}' at the top level")
    answers = {}
    for entry, value in data.items():
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise AnswersError(f"{path}: entry '{entry}' must have 'confirmed' and/or 'declined' lists")
        answers[str(entry)] = {
            "confirmed": _as_terms(value.get("confirmed"), f"{path}: {entry}.confirmed"),
            "declined": _as_terms(value.get("declined"), f"{path}: {entry}.declined"),
        }
    return answers


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def record_answer(entry_id: str, term: str, confirmed: bool, path: Path | None = None) -> None:
    path = Path(path or paths.TECH_ANSWERS)
    data = load_answers(path)
    lists = data.setdefault(entry_id, {"confirmed": [], "declined": []})
    keep, drop = ("confirmed", "declined") if confirmed else ("declined", "confirmed")
    key = term_key(term)
    lists[drop] = [t for t in lists[drop] if term_key(t) != key]
    if key not in {term_key(t) for t in lists[keep]}:
        lists[keep].append(term)
    _write_atomic(path, yaml.safe_dump(data, sort_keys=True, allow_unicode=True))
