import pytest

from optapply.discovery.filters import excluded_title_word, is_us_job, location_kind, mentions_preferred
from optapply.discovery.prefs import load_preferences


@pytest.mark.parametrize("loc, kind", [
    ("Denver, CO", "us"), ("Hybrid - Denver, CO", "us"), ("Washington, DC", "us"),
    ("Remote in USA", "us"), ("Remote", "us"), ("United States", "us"),
    ("London, UK", "non_us"), ("Toronto, ON", "non_us"), ("Remote in Canada", "non_us"), ("Bangalore, India", "non_us"),
    ("Multiple Locations", "unknown"),
])
def test_location_kind(loc, kind):
    assert location_kind(loc) == kind


def test_is_us_job():
    assert is_us_job(["London, UK", "New York, NY"])
    assert is_us_job(["Multiple Locations"]) and is_us_job([])
    assert not is_us_job(["London, UK", "Toronto, ON"])


def test_excluded_title_word():
    words = ["senior", "sr", "lead", "intern"]
    assert excluded_title_word("Senior Software Engineer", words) == "senior"
    assert excluded_title_word("Sr. Backend Engineer", words) == "sr"
    assert excluded_title_word("Software Engineer, Leadership Platform", words) is None
    assert excluded_title_word("Software Engineer Intern", words) == "intern"
    assert excluded_title_word("Software Engineer I", words) is None


def test_mentions_preferred():
    assert mentions_preferred(["Denver, CO", "Remote"], ["Denver"])
    assert not mentions_preferred(["New York, NY"], ["Denver"])


def test_preferences_file_loads():
    p = load_preferences()
    assert p.score_threshold == 45 and "Denver" in p.preferred_locations and "Software" in p.categories
