import pytest

from optapply import paths
from optapply.job import JobPosting
from optapply.profile.models import load_master
from optapply.resume.plan import BulletPick, baseline_plan
from optapply.tailor.prompts import build_system_prompt
from optapply.tailor.tailor import TailorError, tailor

P = load_master(paths.MASTER)
JOB = JobPosting(company="Acme", title="New Grad SWE", description="Java, Spring Boot, distributed systems")


class FakeLLM:
    def __init__(self, plans):
        self.plans, self.users = list(plans), []

    def parse(self, *, system, user, schema):
        self.users.append(user)
        return self.plans.pop(0)


def bad_number_plan():
    plan = baseline_plan(P)
    plan.experience[0].bullets[3] = BulletPick(id="northwind-4", rewrite="Shipped to production with 91% line and 84% branch coverage and 99% uptime")
    return plan


def test_clean_plan_first_try():
    r = tailor(P, JOB, FakeLLM([baseline_plan(P)]))
    assert r.attempts == 1 and r.stripped == []


def test_retry_includes_violations_then_strips():
    llm = FakeLLM([bad_number_plan(), bad_number_plan()])
    r = tailor(P, JOB, llm)
    assert r.attempts == 2
    assert "northwind-4" in llm.users[1] and "new_number" in llm.users[1]
    assert r.plan.experience[0].bullets[3].rewrite is None
    assert [v.code for v in r.stripped] == ["new_number"]


def test_structural_failure_after_retry_raises():
    broken = baseline_plan(P)
    broken.experience = []
    with pytest.raises(TailorError):
        tailor(P, JOB, FakeLLM([broken, broken]))


def test_posting_technologies_are_checked():
    job = JobPosting(company="Acme", title="Backend", description="Our stack: Kafka, Terraform.")
    plan = baseline_plan(P)
    plan.experience[0].bullets[0] = BulletPick(
        id="northwind-1", rewrite="Built a shipment-tracking service with kafka adopted by 8 teams across 30+ Northwind Fleet microservices, cutting lookup time from 2 hours to 10 minutes")
    r = tailor(P, job, FakeLLM([plan, plan]))
    assert [v.code for v in r.stripped] == ["unknown_term"]
    assert r.plan.experience[0].bullets[0].rewrite is None


from optapply.tailor.tailor import QuestionDraft

KAFKA = "Built a shipment-tracking service with Kafka adopted by 8 teams across 30+ Northwind Fleet microservices, cutting lookup time from 2 hours to 10 minutes"


def kafka_plan(p):
    plan = baseline_plan(p)
    plan.experience[0].bullets[0] = BulletPick(id="northwind-1", rewrite=KAFKA)
    return plan


def test_rejected_technology_becomes_question():
    job = JobPosting(company="Acme", title="Backend", description="Kafka shop")
    r = tailor(P, job, FakeLLM([kafka_plan(P), kafka_plan(P)]))
    assert r.questions == [QuestionDraft(entry_id="northwind", term="Kafka", bullet_id="northwind-1", rewrite=KAFKA)]


def test_declined_technology_is_not_asked(tmp_path):
    from optapply.profile.answers import record_answer

    ans = tmp_path / "a.yaml"
    record_answer("northwind", "kafka", False, ans)
    p = load_master(paths.MASTER, ans)
    r = tailor(p, JOB, FakeLLM([kafka_plan(p), kafka_plan(p)]))
    assert r.questions == [] and r.plan.experience[0].bullets[0].rewrite is None


def test_number_violations_are_not_questions():
    r = tailor(P, JOB, FakeLLM([bad_number_plan(), bad_number_plan()]))
    assert r.questions == []


def test_claude_code_is_never_asked_about():
    plan = baseline_plan(P)
    plan.experience[0].bullets[0] = BulletPick(id="northwind-1", rewrite=KAFKA.replace("Kafka", "Claude Code"))
    r = tailor(P, JOB, FakeLLM([plan, plan]))
    assert r.questions == [] and r.plan.experience[0].bullets[0].rewrite is None


def test_prompt_says_to_bold_impact():
    system = " ".join(build_system_prompt(P).split())
    assert "Bold impact: the result (what improved and by how much, or who adopted or used it)." in system
    assert "Never bold a language or tool name on its own." in system
