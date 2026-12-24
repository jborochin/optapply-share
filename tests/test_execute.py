from pathlib import Path

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import Error as PlaywrightError, sync_playwright  # noqa: E402

from optapply.apply.adapters import Action  # noqa: E402
from optapply.apply.execute import ActionError, click_submit, run_actions, visible_challenge, wait_confirmed  # noqa: E402

FX = Path(__file__).parent / "fixtures" / "forms"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except PlaywrightError as e:
            pytest.skip(f"Chromium not installed: {e}")
        yield b
        b.close()


@pytest.fixture
def page(browser):
    pg = browser.new_page()
    yield pg
    pg.close()


class StubAdapter:
    submit_selector = '#application-form button[type="submit"]'

    def confirmed(self, url, html):
        return "Thanks for applying" in html


def test_run_actions_fills_every_widget(page, tmp_path):
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    page.goto((FX / "local_form.html").as_uri())
    run_actions(page, [
        Action("fill", '[id="name"]', "Alex"),
        Action("fill", '[id="about"]', "Hello"),
        Action("select", '[id="native"]', "Female"),
        Action("combobox", '[id="combo"]', "No"),
        Action("autocomplete", '[id="city"]', "Minneapolis, MN"),
        Action("check", '[name="radio"][value="No"]', "No"),
        Action("check", '[id="agree"]', "Yes"),
        Action("click", '.yesno button:text-is("Yes")', "Yes"),
        Action("upload", '[id="resume"]', str(pdf)),
    ])
    assert page.input_value("#name") == "Alex" and page.input_value("#about") == "Hello"
    assert page.input_value("#native") == "Female" and page.get_attribute("#combo", "data-chosen") == "No"
    assert page.get_attribute("#city", "data-chosen") == "Minneapolis, Minnesota, United States"
    assert page.is_checked('[name="radio"][value="No"]') and page.is_checked("#agree")
    assert page.eval_on_selector("#yn", "e => e.value") == "Yes"
    assert page.eval_on_selector("#resume", "e => e.files[0].name") == "r.pdf"


def test_combobox_without_exact_option_raises(page):
    page.goto((FX / "local_form.html").as_uri())
    with pytest.raises(ActionError, match="Maybe"):
        run_actions(page, [Action("combobox", '[id="combo"]', "Maybe")])


def test_badge_is_not_a_challenge_and_visible_frame_is(page):
    page.goto((FX / "local_form.html").as_uri())
    assert visible_challenge(page) is None
    page.goto((FX / "challenge.html").as_uri())
    assert visible_challenge(page) == "captcha"


def test_click_submit_sees_confirmation(page):
    page.goto((FX / "local_form.html").as_uri())
    assert click_submit(page, StubAdapter(), timeout_s=10) == (True, None)


def test_click_submit_reports_challenge(page):
    page.goto((FX / "challenge.html").as_uri())
    page.evaluate("() => { document.getElementById('application-form').onsubmit = e => e.preventDefault(); }")
    assert click_submit(page, StubAdapter(), timeout_s=3) == (False, "captcha")


def test_click_submit_without_confirmation(page):
    page.goto((FX / "local_form.html").as_uri())
    page.evaluate("() => { document.getElementById('application-form').onsubmit = e => e.preventDefault(); }")
    assert click_submit(page, StubAdapter(), timeout_s=2) == (False, None)


def test_marker_already_on_the_page_is_not_a_confirmation(page):
    page.goto((FX / "local_form.html").as_uri())
    page.evaluate("() => { document.body.insertAdjacentHTML('beforeend', '<p>Thanks for applying</p>');"
                  " document.getElementById('application-form').onsubmit = e => e.preventDefault(); }")
    assert click_submit(page, StubAdapter(), timeout_s=2) == (False, None)


def test_owner_watch_ignores_the_captcha_and_sees_the_owners_submit(page):
    page.goto((FX / "challenge.html").as_uri())
    page.evaluate("() => setTimeout(() => document.body.insertAdjacentHTML('beforeend', '<p>Thanks for applying</p>'), 1500)")
    assert wait_confirmed(page, StubAdapter(), before_url=page.url, already=False, timeout_s=10,
                          stop_on_challenge=False) == (True, None)


def test_owner_watch_ends_when_the_window_closes(browser):
    import time

    pg = browser.new_page()
    pg.goto((FX / "local_form.html").as_uri())
    url = pg.url
    pg.close()  # the owner closed the window
    start = time.monotonic()
    assert wait_confirmed(pg, StubAdapter(), before_url=url, already=False, timeout_s=10,
                          stop_on_challenge=False) == (False, None)
    assert time.monotonic() - start < 2


# --- live-form bugs ----------------------------------------------------------------------------

COMBO_WITH_DIAL_CODES = """<input id="country" role="combobox"><div id="l" role="listbox" style="display:none">
<div role="option">United States Minor Outlying Islands +1</div><div role="option">United States +1</div></div>
<script>const c=document.getElementById('country'), l=document.getElementById('l');
c.addEventListener('input',()=>l.style.display='block');
l.querySelectorAll('[role=option]').forEach(o=>o.addEventListener('click',()=>{c.dataset.chosen=o.textContent}));</script>"""

KEYUP_ONLY_AUTOCOMPLETE = """<input id="loc" name="location"><div class="dropdown-results"></div>
<script>const i=document.getElementById('loc'), d=document.querySelector('.dropdown-results');
i.addEventListener('keyup',()=>{ if(i.value.length>5){ d.innerHTML='';
  const o=document.createElement('div'); o.className='dropdown-location'; o.textContent='Cedar Falls, IA, USA';
  o.addEventListener('click',()=>{i.dataset.chosen=o.textContent}); d.appendChild(o);} });</script>"""


def test_combobox_ignores_a_trailing_dial_code(page):
    page.set_content(COMBO_WITH_DIAL_CODES)
    run_actions(page, [Action("combobox", '[id="country"]', "United States")])
    assert page.get_attribute("#country", "data-chosen") == "United States +1"


def test_autocomplete_types_keystrokes(page):
    page.set_content(KEYUP_ONLY_AUTOCOMPLETE)
    run_actions(page, [Action("autocomplete", '[name="location"]', "Cedar Falls, IA")])
    assert page.get_attribute("#loc", "data-chosen") == "Cedar Falls, IA, USA"


def test_upload_waits_for_the_page_to_settle():
    calls = []

    class Loc:
        first = property(lambda self: self)

        def set_input_files(self, v):
            calls.append(("upload", v))

    class FakePage:
        def locator(self, ref):
            return Loc()

        def wait_for_load_state(self, state, timeout=None):
            calls.append(("wait", state))

        def wait_for_timeout(self, ms):
            calls.append(("sleep", ms))

    run_actions(FakePage(), [Action("upload", "#r", "/r.pdf")])
    assert calls[0] == ("upload", "/r.pdf") and ("wait", "networkidle") in calls


EIGHT_BOXES = """<p>Enter the 8-character security code sent to your email</p>
<form id="verify" onsubmit="event.preventDefault(); const v=[...document.querySelectorAll('.code input')].map(i=>i.value).join('');
  if (v==='AB12CD34') document.body.innerHTML='<h1>Thanks for applying!</h1>'">
<div class="code">""" + "".join(f'<input maxlength="1" aria-label="code character {i}" type="text">' for i in range(8)) + """</div>
<button type="submit">Submit application</button></form>"""

ONE_BOX = """<p>Enter the security code we emailed you</p>
<input id="name" value="Alex"><input id="security_code" autocomplete="one-time-code">
<button onclick="if(document.getElementById('security_code').value==='AB12CD34') document.body.innerHTML='<h1>Thanks for applying!</h1>'">Verify</button>"""


def test_enter_code_fills_eight_single_character_boxes(page):
    from optapply.apply.execute import enter_code

    page.set_content(EIGHT_BOXES)
    assert enter_code(page, StubAdapter(), "AB12CD34", timeout_s=5) == (True, None)


def test_enter_code_fills_one_code_box_not_other_fields(page):
    from optapply.apply.execute import enter_code

    page.set_content(ONE_BOX)
    assert enter_code(page, StubAdapter(), "AB12CD34", timeout_s=5) == (True, None)


# --- Live widgets: choices read from the open dropdown, search boxes, hidden fields -------------

from optapply.apply.execute import normalized, read_options, visible_refs  # noqa: E402


def test_read_options_reads_only_the_dropdowns_own_list(page):
    page.goto((FX / "live_form.html").as_uri())
    assert read_options(page, '[id="hispanic"]') == ["Yes", "No", "Decline To Self Identify"]
    assert page.locator('[id="hispanic-listbox"]').count() == 0  # closed again afterwards


def test_read_options_of_a_search_box_shows_its_first_page(page):
    page.goto((FX / "live_form.html").as_uri())
    assert len(read_options(page, '[id="school"]')) == 100


def test_hidden_fields_are_reported_but_tiny_file_inputs_count_as_visible(page):
    page.goto((FX / "live_form.html").as_uri())
    refs = ['[id="sig"]', '[id="race"]', '[id="visible-text"]', '[id="resume"]', '[id="missing"]',
            '.x >> nth=0']
    assert visible_refs(page, refs) == {'[id="visible-text"]', '[id="resume"]', '[id="missing"]', '.x >> nth=0'}


def test_choosing_an_answer_reveals_the_dependent_field(page):
    page.goto((FX / "live_form.html").as_uri())
    run_actions(page, [Action("combobox", '[id="hispanic"]', "No")])
    assert '[id="race"]' in visible_refs(page, ['[id="race"]'])


def test_search_types_and_picks_the_option_equal_after_normalizing(page):
    page.goto((FX / "live_form.html").as_uri())
    run_actions(page, [Action("search", '[id="school"]', "University of Minnesota Twin-Cities")])
    assert page.get_attribute("#school", "data-chosen") == "University of Minnesota - Twin-Cities"


def test_search_without_a_match_raises(page):
    page.goto((FX / "live_form.html").as_uri())
    with pytest.raises(ActionError):
        run_actions(page, [Action("search", '[id="school"]', "Hogwarts School of Witchcraft")])


def test_normalized_ignores_case_and_punctuation():
    assert normalized("University of Minnesota - Twin-Cities") == normalized("university of minnesota twin cities")


def test_search_accepts_a_result_that_only_adds_words(page):
    page.goto((FX / "live_form.html").as_uri())
    page.evaluate("SCHOOLS.push('University of Wisconsin at Madison', 'University of Wisconsin at Madison School of Medicine')")
    run_actions(page, [Action("search", '[id="school"]', "University of Wisconsin Madison")])
    assert page.get_attribute("#school", "data-chosen") == "University of Wisconsin at Madison"


def test_number_box_gets_the_number_from_the_answer(page):
    page.goto((FX / "live_form.html").as_uri())
    page.evaluate("document.body.insertAdjacentHTML('beforeend', '<input id=\"yr\" type=\"number\">')")
    run_actions(page, [Action("fill", '[id="yr"]', "May 2027")])
    assert page.input_value("#yr") == "2027"


def test_autocomplete_without_suggestions_keeps_the_typed_text(page):
    page.goto((FX / "live_form.html").as_uri())
    run_actions(page, [Action("autocomplete", '[id="visible-text"]', "Cedar Falls, IA")])
    assert page.input_value("#visible-text") == "Cedar Falls, IA"


def test_search_matches_the_first_line_of_a_multi_line_result(page):
    page.goto((FX / "live_form.html").as_uri())
    page.evaluate("SCHOOLS.push('Northwestern University|United States|northwestern.edu')")
    run_actions(page, [Action("search", '[id="school"]', "Northwestern University")])
    assert page.get_attribute("#school", "data-chosen") == "Northwestern University"
