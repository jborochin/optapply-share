"""The last check in the owner's window: a Submit press with a required field still empty is stopped once."""
import pytest

pytest.importorskip("playwright")
from playwright.sync_api import Error as PlaywrightError, sync_playwright  # noqa: E402

from optapply.apply.browser import PlaywrightSession  # noqa: E402

FORM = """<form id="application-form" onsubmit="event.preventDefault(); document.body.dataset.sent = (+(document.body.dataset.sent||0) + 1)">
  <div class="field-wrapper"><label for="name">Name</label><input id="name"></div>
  <div class="field-wrapper"><label for="why">Why us?</label><textarea id="why"></textarea></div>
  <div class="field-wrapper select"><input id="combo" role="combobox"><div class="select__value-container"></div></div>
  <fieldset id="q[]"><legend>Pick</legend><input type="checkbox" id="a" name="q[]"><label for="a">A</label></fieldset>
  <div class="field-wrapper" style="display:none"><input id="hidden_q"></div>
  <button type="submit">Submit</button>
</form>"""

FIELDS = [{"ref": '[id="name"]', "label": "Name", "kind": "text", "widget": ""},
          {"ref": '[id="why"]', "label": "Why us?", "kind": "textarea", "widget": ""},
          {"ref": '[id="combo"]', "label": "Country", "kind": "select", "widget": "combobox"},
          {"ref": '[id="q[]"]', "label": "Pick", "kind": "multiselect", "widget": "checkboxes"},
          {"ref": '[id="hidden_q"]', "label": "Hidden", "kind": "text", "widget": ""},
          {"ref": 'select >> nth=0', "label": "Unreadable", "kind": "select", "widget": ""}]


class Adapter:
    submit_selector = '#application-form button[type="submit"]'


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
def session(browser):
    s = PlaywrightSession(browser)
    s.page.set_content(FORM)
    s.hand_over(Adapter(), [], "note", check=FIELDS)
    yield s
    s.close()


def sent(page) -> int:
    return int(page.evaluate("document.body.dataset.sent || 0"))


def test_an_empty_required_field_stops_the_first_submit_and_is_named(session):
    page = session.page
    page.fill("#name", "Alex")
    page.click("button[type=submit]")
    assert sent(page) == 0
    banner = page.inner_text("#optapply-banner")
    assert "Why us?" in banner and "Country" in banner and "Pick" in banner
    assert "Name" not in banner.split("Still empty:")[1] and "Hidden" not in banner and "Unreadable" not in banner


def test_pressing_submit_again_with_the_same_fields_empty_sends_anyway(session):
    page = session.page
    page.click("button[type=submit]")
    assert sent(page) == 0
    page.click("button[type=submit]")
    assert sent(page) == 1


def test_a_form_with_every_field_answered_sends_on_the_first_press(session):
    page = session.page
    page.fill("#name", "Alex")
    page.fill("#why", "Because")
    page.evaluate("document.querySelector('.select__value-container').innerHTML = "
                  "'<div class=\"select__single-value\">United States</div>'")
    page.check("#a")
    page.click("button[type=submit]")
    assert sent(page) == 1


def test_fixing_some_fields_warns_again_about_the_rest(session):
    page = session.page
    page.click("button[type=submit]")
    page.fill("#name", "Alex")
    page.fill("#why", "Because")
    page.click("button[type=submit]")
    assert sent(page) == 0
    assert "Why us?" not in page.inner_text("#optapply-banner")
