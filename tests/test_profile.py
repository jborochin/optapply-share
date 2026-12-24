from optapply.profile.models import load_master, profile_problems
from optapply import paths


def test_real_master_loads_and_is_valid():
    p = load_master(paths.MASTER)
    assert p.contact.name == "Alex Sample"
    assert [e.id for e in p.experience] == ["northwind", "brightleaf", "harborline"]
    assert len(p.projects) == 7
    assert p.bullet("northwind-3").text.endswith("**cutting partner onboarding from 3 days to 15 minutes**")
    assert p.owner_of("cpu-4") == "tiny-cpu"
    assert profile_problems(p) == []


def test_duplicate_bullet_id_is_a_problem():
    p = load_master(paths.MASTER)
    p.projects[0].bullets[0].id = "northwind-1"
    assert any("duplicate id northwind-1" in s for s in profile_problems(p))


def test_unbacked_extra_skill_is_a_problem():
    p = load_master(paths.MASTER)
    p.skills[0].extra.append("Rust")
    assert any("extra skill Rust" in s for s in profile_problems(p))
