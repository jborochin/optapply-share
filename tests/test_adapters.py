import json
from pathlib import Path

from optapply.apply.adapters import ADAPTERS, Action, text_challenge
from optapply.apply.resolve import Resolved

FX = Path(__file__).parent / "fixtures" / "forms"
GH_HTML = (FX / "greenhouse.html").read_text(encoding="utf-8")
GH_API = json.loads((FX / "greenhouse_api.json").read_text(encoding="utf-8"))
LEVER_HTML = (FX / "lever.html").read_text(encoding="utf-8")
ASHBY_HTML = (FX / "ashby.html").read_text(encoding="utf-8")


def by_label(form, text):
    return next(f for f in form.fields if text.lower() in f.label.lower())


def test_greenhouse_reads_dom_with_api_options():
    form = ADAPTERS["greenhouse"].read_form(GH_HTML, GH_API)
    sponsorship = by_label(form, "sponsorship")
    assert sponsorship.kind == "select" and sponsorship.required and sponsorship.options == ["Yes", "No"]
    assert sponsorship.widget == "combobox" and sponsorship.ref == '[id="question_20662148004"]'
    resume = by_label(form, "resume")
    assert resume.kind == "file" and resume.required and resume.ref == '[id="resume"]'
    assert by_label(form, "first name").required and not by_label(form, "preferred first name").required
    vet = by_label(form, "veteran")
    assert not vet.required and "I am not a protected veteran" in vet.options
    loc = by_label(form, "location (city)")
    assert loc.kind == "text" and loc.widget == "autocomplete" and loc.required
    country = by_label(form, "country")
    assert country.kind == "text" and country.widget == "combobox"  # exact match: never a prefix pick
    keys = [f.key for f in form.fields]
    assert "resume_text" not in keys and "g-recaptcha-response" not in keys and len(keys) == len(set(keys))
    assert not by_label(form, "cover letter").required


def test_greenhouse_without_api_still_reads_fields():
    form = ADAPTERS["greenhouse"].read_form(GH_HTML, None)
    assert by_label(form, "sponsorship").options == [] and by_label(form, "email").kind == "text"


def test_greenhouse_custom_file_field_takes_the_api_question_not_attach():
    html = ('<form id="application-form"><div class="label">Please provide a copy of your transcript</div>'
            '<button type="button">Attach</button><label for="question_1">Attach</label>'
            '<input id="question_1" type="file"></form>')
    api = {"questions": [{"label": "Please provide a copy of your transcript.", "required": True,
                          "fields": [{"name": "question_1", "type": "input_file", "values": []}]}]}
    f = ADAPTERS["greenhouse"].read_form(html, api).fields[0]
    assert f.label == "Please provide a copy of your transcript." and f.kind == "file" and f.required


def test_lever_reads_saved_page():
    form = ADAPTERS["lever"].read_form(LEVER_HTML, None)
    assert by_label(form, "full name").ref == '[name="name"]' and by_label(form, "full name").required
    assert by_label(form, "resume").kind == "file"
    assert by_label(form, "current location").widget == "autocomplete"
    live = by_label(form, "live in the united states")
    assert live.kind == "select" and live.widget == "radio" and live.options == ["Yes", "No"] and live.required
    assert by_label(form, "sponsorship").key.endswith("[field1]")
    gender = by_label(form, "gender")
    assert gender.options == ["Male", "Female", "Decline to self-identify"] and not gender.required
    assert "White (Not Hispanic or Latino)" in by_label(form, "race").options
    assert not by_label(form, "linkedin").required


def test_ashby_reads_saved_page():
    form = ADAPTERS["ashby"].read_form(ASHBY_HTML, None)
    assert by_label(form, "name").ref == '[id="_systemfield_name"]' and by_label(form, "name").required
    assert by_label(form, "resume").kind == "file" and by_label(form, "resume").required
    office = by_label(form, "coming into the office")
    assert office.kind == "textarea" and office.required
    assert by_label(form, "legally authorized").kind == "text"
    assert not by_label(form, "why kira").required


def test_plan_maps_values_to_actions():
    gh = ADAPTERS["greenhouse"]
    form = gh.read_form(GH_HTML, GH_API)
    sp, resume, email = by_label(form, "sponsorship"), by_label(form, "resume"), by_label(form, "email")
    actions = gh.plan(form, {sp.key: Resolved(value="No", source="learned"),
                             resume.key: Resolved(value="/r.pdf", source="standard"),
                             email.key: Resolved(value="a@b.c", source="standard")})
    assert Action("combobox", sp.ref, "No") in actions and Action("upload", resume.ref, "/r.pdf") in actions
    assert Action("fill", email.ref, "a@b.c") in actions

    lever = ADAPTERS["lever"]
    lf = lever.read_form(LEVER_HTML, None)
    live, gender = by_label(lf, "live in the united states"), by_label(lf, "gender")
    acts = lever.plan(lf, {live.key: Resolved(value="Yes", source="learned"),
                           gender.key: Resolved(value="Male", source="learned")})
    assert Action("check", f'[name="{live.key}"][value="Yes"]', "Yes") in acts
    assert Action("select", gender.ref, "Male") in acts


def test_challenge_detection():
    for html in (GH_HTML, LEVER_HTML, ASHBY_HTML):  # hidden captcha frames and scripts are not challenges
        assert text_challenge(html) is None
    assert text_challenge("<p>Enter the verification code we emailed you</p>") == "verification code"
    assert text_challenge("<h1>Access denied</h1>") == "blocked"
    assert text_challenge("<script>var s='verification code'</script><p>hi</p>") is None


def test_confirmed_markers():
    assert ADAPTERS["greenhouse"].confirmed("https://job-boards.greenhouse.io/x/jobs/1/confirmation", "")
    assert ADAPTERS["greenhouse"].confirmed("https://x", "<h1>Thank you for applying.</h1>")
    assert ADAPTERS["lever"].confirmed("https://jobs.lever.co/x/1/thanks", "")
    assert ADAPTERS["ashby"].confirmed("https://x", "<p>Your application was successfully submitted.</p>")
    assert not ADAPTERS["ashby"].confirmed("https://x", ASHBY_HTML)
    assert not ADAPTERS["lever"].confirmed("https://jobs.lever.co/x/1/apply", LEVER_HTML)


def test_form_urls():
    from dataclasses import replace

    from test_resolve import JOB
    assert ADAPTERS["lever"].form_url(replace(JOB, url="https://jobs.lever.co/a/b")) == "https://jobs.lever.co/a/b/apply"
    assert ADAPTERS["lever"].form_url(replace(JOB, url="https://jobs.lever.co/a/b/apply")) == "https://jobs.lever.co/a/b/apply"
    assert ADAPTERS["ashby"].form_url(replace(JOB, url="https://jobs.ashbyhq.com/k/u")) == "https://jobs.ashbyhq.com/k/u/application"
    assert ADAPTERS["greenhouse"].api_url(replace(JOB, url="https://job-boards.greenhouse.io/selffinancial/jobs/6255478004")) == \
        "https://boards-api.greenhouse.io/v1/boards/selffinancial/jobs/6255478004?questions=true"


def test_unticked_checkbox_answer_plans_nothing():
    from optapply.apply.adapters import plan_basic
    from optapply.apply.form import Form, FormField

    f = FormField(key="c", label="I agree", kind="checkbox", required=False, ref="#c")
    form = Form(ats="lever", fields=[f])
    assert plan_basic(form, {"c": Resolved(value="No", source="learned")}) == []
    assert plan_basic(form, {"c": Resolved(value="Yes", source="learned")}) == [Action("check", "#c", "Yes")]


# --- Ashby: system fields by id, the Education History group -----------------------------------

ASHBY_EDU = (FX / "ashby_education.html").read_text(encoding="utf-8")


def test_ashby_system_name_field_is_the_name_whatever_its_label_says():
    form = ADAPTERS["ashby"].read_form(ASHBY_EDU, None)
    name = next(f for f in form.fields if f.key == "_systemfield_name")
    assert name.label == "Full Name" and name.kind == "text" and name.required


def test_ashby_education_history_becomes_ordinary_fields():
    form = ADAPTERS["ashby"].read_form(ASHBY_EDU, None)
    by = {f.key: f for f in form.fields}
    assert "_systemfield_education_history" not in by  # no "unsupported" blocker any more
    school = by["_systemfield_education_history-school"]
    assert school.kind == "text" and school.widget == "search" and school.required and school.label == "School"
    assert "combobox" in school.ref
    assert by["_systemfield_education_history-degree"].kind == "text"
    assert by["_systemfield_education_history-major"].label == "Field of Study"
    start_m = by["_systemfield_education_history-startDate-month"]
    assert start_m.kind == "select" and start_m.options[:2] == ["January", "February"] and len(start_m.options) == 12
    assert start_m.label == "Education start date (month)" and start_m.ref.endswith(">> nth=0")
    end_y = by["_systemfield_education_history-endDate-year"]
    assert "2027" in end_y.options and end_y.ref.endswith(">> nth=3") and end_y.label == "Education end date (year)"
    assert by["_systemfield_education_history-isCurrent"].kind == "checkbox"


def test_ashby_education_plans_search_and_selects():
    from optapply.apply.resolve import Resolved

    form = ADAPTERS["ashby"].read_form(ASHBY_EDU, None)
    acts = ADAPTERS["ashby"].plan(form, {
        "_systemfield_education_history-school": Resolved(value="University of Minnesota Twin-Cities", source="general"),
        "_systemfield_education_history-endDate-month": Resolved(value="May", source="learned")})
    assert [a.op for a in acts] == ["search", "select"]


ASHBY_GROUPS = (FX / "ashby_groups.html").read_text(encoding="utf-8")
NYC = "7ae2c0cc-0b5b-44d6-90d6-4debe1c3d7e7"
VISA = "9cd83b07-3e65-44cc-9ba2-f81c600a6c36"


def test_ashby_reads_radio_and_checkbox_groups():
    by = {f.key: f for f in ADAPTERS["ashby"].read_form(ASHBY_GROUPS, None).fields}
    visa = by[VISA]
    assert visa.label.startswith("Do you now, or will you in the future, need sponsorship")
    assert visa.kind == "select" and visa.widget == "radio" and visa.required and visa.options == ["Yes", "No"]
    assert visa.ref == f'[data-field-path="{VISA}"]'
    nyc = by[NYC]
    assert nyc.kind == "multiselect" and nyc.widget == "checkboxes" and nyc.required
    assert nyc.options[0] == "I can reliably be in NYC for in-person collaboration." and len(nyc.options) == 3
    assert not any(f.kind == "unsupported" for f in by.values())


def test_ashby_group_answers_click_the_option_label():
    form = ADAPTERS["ashby"].read_form(ASHBY_GROUPS, None)
    nyc_pick = "I am not currently in NYC, but I am willing to relocate."
    acts = ADAPTERS["ashby"].plan(form, {VISA: Resolved(value="No", source="learned"),
                                         NYC: Resolved(value=[nyc_pick], source="job")})
    assert Action("click", f'[data-field-path="{VISA}"] label:text-is("No")', "No") in acts
    assert Action("click", f'[data-field-path="{NYC}"] label:text-is("{nyc_pick}")', nyc_pick) in acts


def test_ashby_required_question_it_cannot_read_is_a_blocker_field():
    html = ('<div class="ashby-application-form-section-container"><div data-field-path="q1">'
            '<div class="mystery-widget"><label class="_heading _required_f7cvd_91 ashby-application-form-question-title" '
            'for="q1">Pick a time slot</label><div role="grid"></div></div></div>'
            '<div data-field-path="q2"><div class="mystery-widget"><label class="ashby-application-form-question-title" '
            'for="q2">Optional extra</label></div></div></div>')
    fields = ADAPTERS["ashby"].read_form(html, None).fields
    assert [(f.key, f.label, f.kind, f.required) for f in fields] == [("q1", "Pick a time slot", "unsupported", True)]


GH_GROUPS = (FX / "greenhouse_groups.html").read_text(encoding="utf-8")
SALARY = "question_39157461002[]"


def test_greenhouse_reads_a_checkbox_group_as_one_question():
    fields = ADAPTERS["greenhouse"].read_form(GH_GROUPS, None).fields
    by = {f.key: f for f in fields}
    salary = by[SALARY]
    assert salary.label == "What is your target salary range?" and salary.kind == "multiselect" and salary.required
    assert salary.widget == "checkboxes" and salary.options[0] == "$40,000 - $49,999" and len(salary.options) == 7
    assert by["question_1"].kind == "checkbox" and len(fields) == 2  # a lone checkbox is still a yes/no box


def test_greenhouse_ticks_a_group_by_option_text():
    a = ADAPTERS["greenhouse"]
    form = a.read_form(GH_GROUPS, None)
    acts = a.plan(form, {SALARY: Resolved(value=["$60,000 - $69,999", "$100,000+"], source="learned")})
    assert [(x.op, x.ref) for x in acts] == [
        ("check", f'[id="{SALARY}"] label:text-is("$60,000 - $69,999")'),
        ("check", f'[id="{SALARY}"] label:text-is("$100,000+")')]


# Real Ashby markup (Starbridge, Shield AI, 2026-11): inputs without ids, keyed by their field path
ASHBY_IDLESS = """<form>
<div class="_fieldEntry ashby-application-form-field-entry" data-field-path="_systemfield_location">
  <label class="_required ashby-application-form-question-title" for="_systemfield_location">Location</label>
  <div><input class="ashby-application-form-input-autocomplete" placeholder="Start typing..." role="combobox"
       value=""><button></button></div></div>
<div class="_fieldEntry ashby-application-form-field-entry" data-field-path="c1ab">
  <label class="_required ashby-application-form-question-title" for="c1ab">When are you available for full time work?</label>
  <div class="react-datepicker-wrapper"><input type="text" placeholder="Pick date..."
       class="ashby-application-form-input-date" value=""></div></div>
<div data-field-path="625c"><fieldset class="_fieldEntry">
  <label class="_required ashby-application-form-question-title" for="625c">How did you hear about us?</label>
  <div><input class="ashby-application-form-input-autocomplete" role="combobox" value=""><button></button></div>
</fieldset></div>
</form>"""


def test_ashby_reads_location_date_and_type_to_filter_fields_without_ids():
    form = ADAPTERS["ashby"].read_form(ASHBY_IDLESS, None)
    assert not [f for f in form.fields if f.kind == "unsupported"]
    loc = by_label(form, "current location")  # the built-in location field, whatever the employer calls it
    assert (loc.kind, loc.widget, loc.required) == ("text", "autocomplete", True)
    assert loc.ref == '[data-field-path="_systemfield_location"] input[role="combobox"]'
    date = by_label(form, "available for full time")
    assert (date.kind, date.widget) == ("text", "date") and date.ref == '[data-field-path="c1ab"] input.ashby-application-form-input-date'
    hear = by_label(form, "how did you hear")
    assert (hear.kind, hear.widget, hear.required) == ("text", "autocomplete", True)
    actions = ADAPTERS["ashby"].plan(form, {loc.key: Resolved(value="Cedar Falls, IA", source="sensitive"),
                                            date.key: Resolved(value="August 16, 2027", source="sensitive")})
    assert Action("autocomplete", loc.ref, "Cedar Falls, IA") in actions and Action("date", date.ref, "August 16, 2027") in actions


def test_greenhouse_education_dates_are_named_as_the_schools():
    from optapply.apply.adapters.greenhouse import _education_dates
    from optapply.apply.form import FormField
    fields = [FormField(key=k, label=lab, kind="text", required=True) for k, lab in
              [("school--0", "School"), ("start-month--0", "Start date month"), ("end-year--0", "End date year"),
               ("start-month--1", "Start date month")]]  # no school--1 next to it: left as it was
    assert [f.label for f in _education_dates(fields)] == ["School", "Education start date (month)",
                                                           "Education end date (year)", "Start date month"]


def test_date_pickers_take_month_day_year():
    import pytest
    from optapply.apply.execute import ActionError, as_picker_date
    assert as_picker_date("August 16, 2027") == "08/16/2027" and as_picker_date("May 2027") == "05/01/2027"
    assert as_picker_date("2027-08-16") == "08/16/2027"
    with pytest.raises(ActionError):
        as_picker_date("as soon as possible")
