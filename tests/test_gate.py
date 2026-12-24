from optapply.apply.form import Form, FormField
from optapply.apply.gate import decide
from optapply.apply.resolve import Gap, Resolution

F = FormField(key="q", label="Q", kind="text", required=True)


def d(form=None, res=None, **kw):
    args = dict(mode="dry_run", approved=False, submitted_today=0, company_open=0, already_applied=False,
                daily_cap=30, company_cap=3)
    args.update(kw)
    return decide(form or Form(ats="lever", fields=[F]), res or Resolution(), **args)


def test_clean_dry_run_awaits_approval():
    assert d().action == "awaiting_approval"


def test_clean_live_submits():
    assert d(mode="live").action == "submit"


def test_dry_run_approved_submits():
    assert d(approved=True).action == "submit"


def test_gaps_need_answers():
    r = d(res=Resolution(gaps=[Gap(field=F, reason="no answer")]), mode="live")
    assert r.action == "needs_answers" and r.reasons == ["Q: no answer"]


def test_blockers_and_challenge_go_to_apply_yourself():
    assert d(res=Resolution(blockers=["cover letter required"])).reasons == ["cover letter required"]
    r = d(form=Form(ats="lever", fields=[F], challenge="captcha"), res=Resolution(gaps=[Gap(field=F, reason="x")]))
    assert r.action == "apply_yourself" and r.reasons == ["captcha"]


def test_challenge_beats_everything_except_already_applied():
    r = d(form=Form(ats="lever", fields=[F], challenge="captcha"), already_applied=True)
    assert r.action == "apply_yourself" and r.reasons == ["already submitted"]


def test_caps_defer():
    assert d(mode="live", submitted_today=30).action == "deferred"
    r = d(mode="live", company_open=3)
    assert r.action == "deferred" and "3 open applications" in r.reasons[0]
    assert d(approved=True, submitted_today=30).action == "deferred"
