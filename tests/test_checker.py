from optapply import paths
from optapply.profile.models import load_master
from optapply.resume.plan import BulletPick, baseline_plan
from optapply.tailor.checker import check_plan, strip_bad_rewrites

P = load_master(paths.MASTER)


def codes(plan):
    return sorted(v.code for v in check_plan(P, plan))


def with_rewrite(bid, text):
    plan = baseline_plan(P)
    for e in plan.experience + plan.projects:
        for i, b in enumerate(e.bullets):
            if b.id == bid:
                e.bullets[i] = BulletPick(id=bid, rewrite=text)
    return plan


def test_baseline_is_clean():
    assert check_plan(P, baseline_plan(P)) == []


def test_honest_rewrite_passes():
    assert codes(with_rewrite(
        "northwind-3",
        "Cut partner onboarding **from 3 days to 15 minutes** and removed a 2,000-row file limit with a "
        "RESTful import API for per-region, per-carrier, and batch uploads",
    )) == []


def test_new_number_rejected():
    assert codes(with_rewrite("northwind-4", "Shipped with 91% line and 84% branch coverage and 97% uptime")) == ["new_number"]


def test_magnitude_change_rejected():
    assert "new_magnitude" in codes(with_rewrite(
        "northwind-1", "Built a shipment-tracking service processing 13 million transactions per year"))


def test_invented_tech_rejected_but_known_tech_ok():
    assert codes(with_rewrite("bl-3", "Deployed on Flask and Kafka for 3 support teams; teams who published the drafts saw 25% fewer repeat tickets over 2 months")) == ["unknown_term"]
    assert codes(with_rewrite("bl-3", "Deployed on PostgreSQL and AWS RDS for 3 support teams; teams who published the drafts saw 25% fewer repeat tickets over 2 months")) == []


def test_structure_rules():
    plan = baseline_plan(P)
    plan.experience = plan.experience[1:]
    plan.projects[0].bullets.append(BulletPick(id="northwind-1"))
    plan.skills[0].items = ["Rust"] + plan.skills[0].items[1:]
    plan.coursework.append("Underwater Basket Weaving")
    assert {"missing_experience", "bullet_owner_mismatch", "unknown_skill",
            "missing_base_skill", "unknown_course"} <= set(codes(plan))


def test_extra_skill_allowed():
    plan = baseline_plan(P)
    plan.skills[0].items.append("SystemVerilog")
    assert check_plan(P, plan) == []


def test_strip_bad_rewrites():
    plan = with_rewrite("northwind-4", "Achieved **97% line coverage**")
    fixed = strip_bad_rewrites(plan, check_plan(P, plan))
    assert check_plan(P, fixed) == []
    assert fixed.experience[0].bullets[3].rewrite is None


# --- Final-review fixes: smuggled claims must be caught -------------------------------------

import pytest

POSTING = "We build on Kafka and Terraform. Experience with Go is a plus. You will write scalable services."


@pytest.mark.parametrize("bid, rewrite, code", [
    ("bl-1", "Kafka-backed multi-agent support pipeline in Python using LangGraph", "unknown_term"),
    ("os-1", "Rust thread scheduler with condition variables and reader-writer locks", "unknown_term"),
    ("northwind-1", "Built a shipment-tracking service with kafka for 30+ Northwind Fleet microservices", "unknown_term"),
    ("northwind-1", "Built a shipment-tracking service for 30+ Northwind Fleet microservices processing 13 billion transactions per day", "new_magnitude"),
    ("hl-1", "Automated weekly report workflows for 2,000+ entries, saving 6+ hours daily", "new_magnitude"),
    ("bl-3", "Deployed as a Flask app on PostgreSQL serving millions of users", "new_magnitude"),
    ("northwind-2", "Designed a two-tier resilience path across ten regions", "new_magnitude"),
    ("bl-3", "Deployed as a Flask app on PostgreSQL and AWS RDS, doubling published drafts", "new_magnitude"),
    ("northwind-1", "Led a team building a shipment-tracking service for 30+ Northwind Fleet microservices", "new_claim"),
    ("northwind-2", "Single-handedly designed a two-tier resilience path with zero lookup failures", "new_claim"),
    ("northwind-1", "Built a shipment-tracking service with PyTorch for 30+ Northwind Fleet microservices", "moved_term"),
    ("bl-3", "Deployed as a Flask app on PostgreSQL and Kubernetes", "moved_term"),
    ("northwind-4", "Achieved ≥91% line coverage (JaCoCo)", "unsafe_char"),
])
def test_smuggled_claims_rejected(bid, rewrite, code):
    assert code in [v.code for v in check_plan(P, with_rewrite(bid, rewrite), posting=POSTING)]


@pytest.mark.parametrize("bid, rewrite", [
    ("bl-3", "Deployed on Flask, PostgreSQL and AWS RDS for 3 support teams; teams who published the drafts saw 25% fewer repeat tickets over 2 months"),
    ("tl-1", "Built an offline-first hiking-log app in React Native and TypeScript on Supabase/PostgreSQL"),
    ("os-2", "Built a VirtIO block device driver with interrupt-driven I/O and DMA buffer management"),
    ("northwind-2", "Kept order lookup at 99.5% availability through Oracle outages with a two-tier fallback at 45 ms p99 latency and 400 requests per second"),
])
def test_honest_rewrites_still_pass(bid, rewrite):
    assert check_plan(P, with_rewrite(bid, rewrite), posting=POSTING) == []


def test_too_many_bullets_rejected():
    plan = baseline_plan(P, project_ids=("image-classifier", "demo-soc", "tiny-cpu", "calculator"))
    assert "too_many_bullets" in codes(plan)  # 11 experience + 16 project bullets can never fit one page


def test_free_text_may_repeat_numbers_from_the_role_title():
    from optapply import paths
    from optapply.profile.models import load_master
    from optapply.tailor.checker import check_free_text
    p = load_master(paths.MASTER)
    text = "I want to join CMT as a Software Engineer 1 on the cloud team."
    assert not [v for v in check_free_text(p, text, "", allowed="CMT Software Engineer 1, Cloud") if v.code == "new_number"]
    assert [v for v in check_free_text(p, "I led 40 engineers.", "", allowed="CMT") if v.code == "new_number"]


@pytest.mark.parametrize("bid, rewrite, code", [
    ("bl-2", "Built a prompt-evaluator agent that checks every draft", "dropped_number"),
    ("bl-2", "Built a prompt-evaluator agent cutting rejected drafts from 12% to 45% at 2 minutes per run", "changed_metric"),
    ("northwind-1", "Cut lookup time from 10 minutes to 2 hours for 8 teams across 30+ microservices", "changed_metric"),
    ("bl-3", "Deployed on Flask for 3 support teams, driving 25% fewer repeat tickets over 2 months", "new_claim"),
    ("os-1", "Shipped a thread scheduler to production", "new_claim"),
    ("es-3", "Built event deduplication with Claude Code", "moved_term"),
])
def test_results_cannot_be_dropped_changed_or_inflated(bid, rewrite, code):
    assert code in codes(with_rewrite(bid, rewrite))


def test_part_numbers_may_be_dropped():
    plan = baseline_plan(P, project_ids=("demo-soc",))
    plan.projects[0].bullets[1] = BulletPick(id="soc-2", rewrite="Implemented SPI communication with an accelerometer")
    assert check_plan(P, plan) == []


def test_claude_code_is_only_in_skills():
    assert not any("claude" in " ".join([*e.tech, *(b.text for b in e.bullets)]).lower() for e in P.entries())
