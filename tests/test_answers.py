import yaml

from optapply import paths
from optapply.profile.answers import record_answer
from optapply.profile.models import load_master
from optapply.resume.plan import BulletPick, baseline_plan
from optapply.tailor.checker import check_plan

REWRITE = ("Built a shipment-tracking service with Kafka adopted by 8 teams across 30+ Northwind Fleet microservices, cutting lookup time from 2 hours to 10 minutes")


def plan_with(p, bid, entry_index, rewrite):
    plan = baseline_plan(p)
    plan.experience[entry_index].bullets[0] = BulletPick(id=bid, rewrite=rewrite)
    return plan


def test_missing_or_empty_answers_file(tmp_path):
    assert load_master(paths.MASTER, tmp_path / "nope.yaml").experience[0].confirmed_tech == []
    (tmp_path / "empty.yaml").write_text("", encoding="utf-8")
    assert load_master(paths.MASTER, tmp_path / "empty.yaml").experience[0].confirmed_tech == []


def test_violation_carries_terms(tmp_path):
    p = load_master(paths.MASTER, tmp_path / "a.yaml")
    v = [x for x in check_plan(p, plan_with(p, "northwind-1", 0, REWRITE)) if x.code == "unknown_term"]
    assert v and v[0].terms == ["Kafka"]


def test_confirmed_term_allowed_only_in_its_entry(tmp_path):
    ans = tmp_path / "a.yaml"
    record_answer("northwind", "Kafka", True, ans)
    p = load_master(paths.MASTER, ans)
    assert check_plan(p, plan_with(p, "northwind-1", 0, REWRITE)) == []
    kt = "Built end-to-end multi-agent support pipeline in Python using LangGraph and Kafka"
    assert "moved_term" in [x.code for x in check_plan(p, plan_with(p, "bl-1", 1, kt))]


def test_record_answer_flips_and_dedupes_case_insensitively(tmp_path):
    ans = tmp_path / "a.yaml"
    record_answer("northwind", "Kafka", True, ans)
    record_answer("northwind", "kafka", True, ans)
    record_answer("northwind", "KAFKA", False, ans)
    data = yaml.safe_load(ans.read_text(encoding="utf-8"))
    assert data == {"northwind": {"confirmed": [], "declined": ["KAFKA"]}}


# --- Final-review fixes ---------------------------------------------------------------------

import pytest

from optapply.profile.answers import AnswersError, load_answers


def test_defaults_resolve_at_call_time():
    record_answer("northwind", "Kafka", True)  # writes paths.TECH_ANSWERS (patched to tmp by conftest)
    assert load_master().experience[0].confirmed_tech == ["Kafka"]


def test_plural_and_case_are_one_term(tmp_path):
    ans = tmp_path / "a.yaml"
    record_answer("northwind", "LLMs", True, ans)
    record_answer("northwind", "llm", False, ans)
    assert load_answers(ans) == {"northwind": {"confirmed": [], "declined": ["llm"]}}


@pytest.mark.parametrize("text, expected", [
    ("northwind:\n  confirmed: Kafka\n", {"northwind": {"confirmed": ["Kafka"], "declined": []}}),
    ("northwind:\n", {"northwind": {"confirmed": [], "declined": []}}),
    ("northwind:\n  confirmed: [2, Kafka]\n", {"northwind": {"confirmed": ["2", "Kafka"], "declined": []}}),
])
def test_hand_edited_shapes_are_normalized(tmp_path, text, expected):
    ans = tmp_path / "a.yaml"
    ans.write_text(text, encoding="utf-8")
    assert load_answers(ans) == expected


@pytest.mark.parametrize("text", ["- northwind\n- kt\n", "northwind: [unclosed\n", "northwind:\n  confirmed: {a: 1}\n"])
def test_malformed_answers_file_gives_clear_error(tmp_path, text):
    ans = tmp_path / "a.yaml"
    ans.write_text(text, encoding="utf-8")
    with pytest.raises(AnswersError, match="a.yaml"):
        load_answers(ans)


def test_multi_word_technology_is_one_term(tmp_path):
    p = load_master(paths.MASTER, tmp_path / "a.yaml")
    plan = plan_with(p, "northwind-2", 0, "Designed a two-tier resilience path on Google Cloud with zero lookup failures")
    terms = [t for v in check_plan(p, plan) for t in v.terms]
    assert terms == ["Google Cloud"]
