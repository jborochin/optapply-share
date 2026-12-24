from optapply.apply.answers import Answers
from optapply.discovery.prefs import Preferences
from optapply.discovery.score import JobScore, profile_summary, score_job, work_authorization
from optapply.profile.models import load_master
from optapply.tracker import Job

PREFS = Preferences(roles=["backend"], categories=[], exclude_title_words=[], preferred_locations=["Denver"])


def job(locs):
    return Job(id=1, simplify_id="1", company="Acme", title="SWE", locations=locs, url="u", ats="greenhouse",
               category="Software", posted_at=0, description="Java backend", state="described", state_reason="",
               score=None, score_reason="", out_dir=None, nonce="abcd1234", attempts=0)


class FakeLLM:
    def __init__(self, out):
        self.out, self.calls = out, []

    def parse(self, *, system, user, schema):
        self.calls.append((system, user, schema))
        return self.out


def test_denver_bonus_and_clamp():
    assert score_job(job(["Denver, CO"]), PREFS, "s", FakeLLM(JobScore(score=60, reason="r", dealbreakers=[])))[0] == 65
    assert score_job(job(["Denver, CO"]), PREFS, "s", FakeLLM(JobScore(score=98, reason="r", dealbreakers=[])))[0] == 100
    assert score_job(job(["Austin, TX"]), PREFS, "s", FakeLLM(JobScore(score=60, reason="r", dealbreakers=[])))[0] == 60


def test_prompt_contents():
    llm = FakeLLM(JobScore(score=50, reason="r", dealbreakers=["requires 3 years"]))
    _, _, deal = score_job(job(["Austin, TX"]), PREFS, "SUMMARY", llm)
    system, user, schema = llm.calls[0]
    assert deal == ["requires 3 years"] and schema is JobScore
    assert "SUMMARY" in system and "2+ years" in system and "Java backend" in user and "Acme" in user
    assert user.startswith("Company: Acme\n")


def system_for(prefs=PREFS, auth=None):
    llm = FakeLLM(JobScore(score=50, reason="r", dealbreakers=[]))
    score_job(job(["Austin, TX"]), prefs, "s", llm, **({"auth": auth} if auth else {}))
    return llm.calls[0][0]


def test_role_dealbreaker_comes_from_preferences():
    prefs = PREFS.model_copy(update={"roles": ["financial analyst", "consulting"]})
    system = system_for(prefs)
    assert "financial analyst, consulting" in system
    assert "software engineering" not in system.lower()


def test_no_role_dealbreaker_without_roles():
    system = system_for(PREFS.model_copy(update={"roles": []}))
    assert "kind of role" not in system and "()" not in system


def answers(**sensitive):
    return Answers(sensitive=sensitive)


def test_us_citizen_is_fine_with_citizenship_requirements():
    auth = work_authorization(answers(us_citizen="Yes", requires_sponsorship="No"))
    system = system_for(auth=auth)
    assert "US citizen" in system and "citizenship or clearance eligibility are fine" in system


def test_needs_sponsorship_makes_no_sponsorship_postings_dealbreakers():
    auth = work_authorization(answers(us_citizen="No", requires_sponsorship="yes"))
    system = system_for(auth=auth)
    assert "will need visa sponsorship" in system
    assert "- the posting rules out visa sponsorship" in system
    assert "They are a US citizen" not in system


def test_authorized_non_citizen_cannot_take_citizenship_only_roles():
    auth = work_authorization(answers(us_citizen="No", requires_sponsorship="No"))
    system = system_for(auth=auth)
    assert "without sponsorship" in system and "not a US citizen" in system
    assert "- requires US citizenship or security clearance eligibility" in system
    assert "rules out visa sponsorship" not in system


def test_blank_answers_say_nothing_about_authorization():
    system = system_for()
    assert "citizen" not in system.lower() and "sponsorship" not in system.lower()
    assert system_for(auth=work_authorization(Answers())) == system


def test_profile_summary_has_no_contact_details():
    s = profile_summary(load_master())
    assert "Software Engineer Intern at Northwind Inc." in s and "alexsample" not in s and "555" not in s
