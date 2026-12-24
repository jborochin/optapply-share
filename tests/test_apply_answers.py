import pytest

from optapply import paths
from optapply.apply.answers import Answers, AnswersFileError, learn, forget, load_answers, wording_key
from optapply.discovery.prefs import load_preferences


def test_wording_key_normalizes_and_sorts():
    assert wording_key("  Will you require SPONSORSHIP? ", ["No", "Yes"]) == \
        wording_key("will you require sponsorship?", ["yes", "no"])
    assert wording_key("Can you work without sponsorship?", ["Yes", "No"]) != \
        wording_key("Will you require sponsorship?", ["Yes", "No"])
    assert wording_key("Onsite?", []) == "onsite?"


def test_learn_forget_roundtrip(tmp_path):
    p = tmp_path / "a.yaml"
    k = learn(p, "Onsite in NYC?", ["Yes", "No"], "Yes")
    assert load_answers(p).learned[k].value == "Yes"
    assert not forget(p, k, "No")
    assert forget(p, k, "Yes") and k not in load_answers(p).learned


def test_learn_keeps_other_sections(tmp_path):
    p = tmp_path / "a.yaml"
    p.write_text("sensitive:\n  us_citizen: 'Yes'\n", encoding="utf-8")
    learn(p, "Q?", [], "x")
    assert load_answers(p).sensitive == {"us_citizen": "Yes"}


def test_missing_file_is_empty_and_bad_yaml_names_file(tmp_path):
    assert load_answers(tmp_path / "none.yaml") == Answers()
    bad = tmp_path / "bad.yaml"
    bad.write_text("sensitive: [", encoding="utf-8")
    with pytest.raises(AnswersFileError, match="bad.yaml"):
        load_answers(bad)


def test_default_path_is_isolated_copy_of_example():
    assert paths.ANSWERS != paths.ROOT / "profile" / "answers.yaml"
    assert load_answers().sensitive.get("requires_sponsorship") == "No"


def test_preferences_default_to_dry_run(tmp_path):
    p = tmp_path / "prefs.yaml"
    p.write_text("roles: [x]\ncategories: [y]\nexclude_title_words: []\npreferred_locations: []\n", encoding="utf-8")
    prefs = load_preferences(p)
    assert prefs.apply_mode == "dry_run" and prefs.daily_submit_cap == 30
    assert prefs.per_company_open_cap == 3 and prefs.apply_pacing_seconds == 20


def test_real_preferences_stay_in_dry_run():
    assert load_preferences(paths.PREFERENCES).apply_mode == "dry_run"


def test_example_file_has_no_personal_values():
    a = load_answers(paths.ANSWERS_EXAMPLE)
    assert all(v in ("", "Yes", "No") for v in a.sensitive.values()) and not a.learned
