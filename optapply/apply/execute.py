"""Perform planned form actions on a live Playwright page, detect visible challenges, and submit."""
import re
import time
from datetime import datetime

from optapply.apply.adapters import Action, text_challenge

OPTION = '[role="option"]:visible, .dropdown-results .dropdown-location:visible'
_CHALLENGE_JS = """() => {
  const hosts = /recaptcha|hcaptcha|challenges\\.cloudflare\\.com|turnstile/i;
  for (const f of document.querySelectorAll('iframe')) {
    if (!hosts.test(f.getAttribute('src') || '')) continue;
    if (f.closest('.grecaptcha-badge')) continue;          // the invisible-reCAPTCHA badge
    const r = f.getBoundingClientRect();
    if (r.width <= 30 || r.height <= 30) continue;
    if (r.bottom <= 0 || r.right <= 0 || r.top >= innerHeight + 5000) continue;  // parked off-screen
    let e = f, hidden = false;
    while (e) {
      const s = getComputedStyle(e);
      if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) { hidden = true; break; }
      e = e.parentElement;
    }
    if (!hidden) return 'captcha';
  }
  return null;
}"""


_DIAL_CODE = re.compile(r"\s*\+\d{1,4}$")
UPLOAD_SETTLE_MS = 15000


class ActionError(Exception):
    pass


def _pick_option(page, want, exact: bool, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        options = page.locator(OPTION)
        texts = [" ".join(t.split()) for t in options.all_inner_texts()]
        for i, t in enumerate(texts):
            # "United States +1": phone-country lists append the dialing code; it never decides the match
            bare = _DIAL_CODE.sub("", t)
            if (exact and want.casefold() in (t.casefold(), bare.casefold())) or \
                    (not exact and t.casefold().startswith(want.casefold())):
                options.nth(i).click()
                return
        page.wait_for_timeout(200)
    page.keyboard.press("Escape")
    raise ActionError(f"no option {'matching' if exact else 'starting with'} {want!r}")


def normalized(s: str) -> str:
    """For matching a search result to a stored answer: case, spaces and punctuation don't count."""
    return re.sub(r"[^0-9a-z]+", "", s.casefold())


def _search(page, loc, want: str, timeout_s: float = 4.0) -> None:
    """Type into a search-as-you-type dropdown and pick the result equal to `want` after normalizing.
    Shorter queries are tried when the full text finds nothing (sites differ on dashes and commas)."""
    words = want.split()
    queries = [want] + [" ".join(words[:n]) for n in (3, 2) if len(words) > n]
    goal, need = normalized(want), _tokens(want)
    for q in queries:
        loc.click()
        loc.fill("")
        loc.press_sequentially(q, delay=30)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            options = page.locator(OPTION)
            # A result can carry extra lines under its name (Ashby: country, web domain): match the name
            texts = [(t.strip().splitlines() or [""])[0] for t in options.all_inner_texts()]
            for i, t in enumerate(texts):
                if normalized(t) == goal:
                    options.nth(i).click()
                    return
            # "University of Minnesota at Twin-Cities" for "University of Minnesota Twin-Cities": every
            # word of the answer is there and only filler words were added; the shortest such result wins
            close = [(len(_tokens(t)), i) for i, t in enumerate(texts) if need and _tokens(t) - _FILLER == need - _FILLER]
            if close:
                options.nth(min(close)[1]).click()
                return
            page.wait_for_timeout(250)
    page.keyboard.press("Escape")
    raise ActionError(f"no search result matching {want!r}")


_FILLER = {"of", "at", "the", "in", "and", "for", "a", "an"}


def _tokens(s: str) -> set[str]:
    return set(re.findall(r"[0-9a-z]+", s.casefold()))


def read_options(page, ref: str, settle_ms: int = 600) -> list[str]:
    """Open a dropdown whose choices load only when opened and read its own list (aria-controls), so
    another open list on the page (a phone-country picker) never leaks in. Closes it again."""
    loc = page.locator(ref).first
    try:
        loc.scroll_into_view_if_needed(timeout=3000)
        loc.click(timeout=3000)
        page.wait_for_timeout(settle_ms)
        owned = loc.get_attribute("aria-controls") or loc.get_attribute("aria-owns")
        if not owned:
            return []
        texts = page.locator(f'[id="{owned}"] [role="option"]').all_inner_texts()
        return [" ".join(t.split()) for t in texts if t.strip()]
    except Exception:  # noqa: BLE001 - unreadable: the field keeps no options and resolves as before
        return []
    finally:
        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass


_HIDDEN_JS = """refs => refs.filter(ref => {
  let el;
  try { el = document.querySelector(ref); } catch (e) { return false; }   // not plain CSS: assume visible
  if (!el || el.type === 'file') return false;
  return el.offsetParent === null && getComputedStyle(el).position !== 'fixed';
})"""


def visible_refs(page, refs: list[str]) -> set[str]:
    """The refs whose element isn't hidden by its page (display: none on it or a parent). File inputs, refs
    that aren't plain CSS, and refs not found all count as visible: only a positively hidden field is dropped."""
    css = [r for r in refs if ">>" not in r]
    try:
        hidden = set(page.evaluate(_HIDDEN_JS, css))
    except Exception:  # noqa: BLE001
        hidden = set()
    return {r for r in refs if r not in hidden}


_DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%d %B %Y", "%B %Y", "%b %Y")


def as_picker_date(value: str) -> str:
    """A stored date ("August 16, 2027", "May 2027") as a date picker types it: MM/DD/YYYY (a month alone: the 1st)."""
    text = " ".join(value.replace(",", ", ").split()).replace(" ,", ",")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).strftime("%m/%d/%Y")
        except ValueError:
            continue
    raise ActionError(f"not a date: {value!r}")


def run_actions(page, actions: list[Action]) -> None:
    for a in actions:
        loc = page.locator(a.ref).first
        try:
            if a.op == "fill":
                value = a.value
                if (loc.get_attribute("type") or "").lower() == "number" and not re.fullmatch(r"\s*-?\d+(\.\d+)?\s*", value):
                    m = re.search(r"\d+", value)  # "May 2027" in a year box → 2027
                    if not m:
                        raise ActionError(f"number box {a.ref} can't take {value!r}")
                    value = m[0]
                loc.fill(value)
            elif a.op == "select":
                loc.select_option(label=a.value)
            elif a.op == "check":
                loc.check()
            elif a.op == "upload":
                loc.set_input_files(a.value)
                # Uploads continue in the background (Ashby): let them finish before anything else happens
                try:
                    page.wait_for_load_state("networkidle", timeout=UPLOAD_SETTLE_MS)
                except Exception:  # noqa: BLE001 - a page that never goes idle still gets the grace period
                    pass
                page.wait_for_timeout(1000)
            elif a.op == "click":
                loc.click()
            elif a.op == "combobox":
                loc.click()
                loc.fill(a.value)
                _pick_option(page, a.value, exact=True)
            elif a.op == "autocomplete":
                # Typed key by key: some sites (Lever) only suggest on real keystrokes
                city = a.value.split(",")[0].strip()
                loc.click()
                loc.fill("")
                loc.press_sequentially(city, delay=50)
                try:
                    _pick_option(page, city, exact=False)
                except ActionError:
                    # No suggestion for this place: most location boxes take free text, so keep the full answer
                    loc.fill(a.value)
                    page.keyboard.press("Escape")
            elif a.op == "search":
                _search(page, loc, a.value)
            elif a.op == "date":
                loc.click()
                loc.fill(as_picker_date(a.value))
                page.keyboard.press("Enter")  # closes the calendar with the typed date kept
            else:
                raise ActionError(f"unknown action {a.op}")
        except ActionError:
            raise
        except Exception as e:  # noqa: BLE001 - Playwright timeouts etc.: report which field failed
            raise ActionError(f"{a.op} {a.ref}: {type(e).__name__}: {str(e).splitlines()[0][:200]}") from e


def visible_challenge(page) -> str | None:
    """A CAPTCHA a person would have to solve, actually shown on the page (hidden widgets don't count)."""
    try:
        return page.evaluate(_CHALLENGE_JS)
    except Exception:  # noqa: BLE001 - page navigating mid-check
        return None


_CODE_FIELDS_JS = """() => {
  const visible = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const inputs = [...document.querySelectorAll('input')].filter(i =>
    visible(i) && ['text', 'tel', 'number', ''].includes((i.getAttribute('type') || '').toLowerCase()));
  const named = inputs.filter(i => /code|otp|verif|security/i.test(
    [i.id, i.name, i.getAttribute('aria-label'), i.getAttribute('autocomplete'), i.placeholder].join(' ')));
  const pool = named.length ? named : inputs.filter(i => !i.value);
  const singles = pool.filter(i => i.maxLength === 1);
  const chosen = singles.length >= 4 ? singles : pool.slice(0, 1);
  chosen.forEach((i, n) => i.setAttribute('data-optapply-code', n));
  return chosen.length;
}"""
_VERIFY_BUTTON = re.compile(r"submit|verify|confirm|continue", re.I)


def enter_code(page, adapter, code: str, timeout_s: float = 30) -> tuple[bool, str | None]:
    """Type an emailed verification code the owner supplied into the page and finish the submission.

    Handles one code box, or one box per character. Returns (confirmed, challenge seen after)."""
    code = "".join(code.split())
    count = page.evaluate(_CODE_FIELDS_JS)
    if not count:
        raise ActionError("no verification code field found on the page")
    if count == 1:
        box = page.locator('[data-optapply-code="0"]')
        box.click()
        box.fill(code)
    else:
        for n, ch in enumerate(code[:count]):
            page.locator(f'[data-optapply-code="{n}"]').fill(ch)
    before_url = page.url
    buttons = page.get_by_role("button", name=_VERIFY_BUTTON)
    if buttons.count():
        buttons.last.click()
    else:
        page.keyboard.press("Enter")
    return _await_confirmation(page, adapter, before_url, already=False, timeout_s=timeout_s)


def _await_confirmation(page, adapter, before_url: str, already: bool, timeout_s: float) -> tuple[bool, str | None]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            html, url = page.content(), page.url
        except Exception:  # noqa: BLE001 - navigating
            page.wait_for_timeout(300)
            continue
        if adapter.confirmed(url, html) and (not already or url != before_url):
            return True, None
        if challenge := visible_challenge(page):
            return False, challenge
        page.wait_for_timeout(500)
    return False, None


def click_submit(page, adapter, timeout_s: float = 30) -> tuple[bool, str | None]:
    """Click submit once and wait for the confirmation. Returns (confirmed, challenge seen after the click).

    A marker already on the page before the click (a job description saying "thanks for applying")
    only counts once the URL changes."""
    before_url = page.url
    already = adapter.confirmed(before_url, page.content())
    page.locator(adapter.submit_selector).first.click()
    return wait_confirmed(page, adapter, before_url=before_url, already=already, timeout_s=timeout_s)


def wait_confirmed(page, adapter, *, before_url: str, already: bool, timeout_s: float,
                   stop_on_challenge: bool = True, poll_ms: int = 500) -> tuple[bool, str | None]:
    """Wait for the adapter's confirmation. A marker already on the page (`already`) only counts once the URL
    changes. Returns (False, challenge) when a challenge shows (unless `stop_on_challenge` is off: a person is
    solving it), and (False, None) on timeout or when the page is closed."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if page.is_closed():
            return False, None
        try:
            html, url = page.content(), page.url
        except Exception:  # noqa: BLE001 - navigating, or the window was just closed
            if page.is_closed():
                return False, None
            time.sleep(0.3)
            continue
        if adapter.confirmed(url, html) and (not already or url != before_url):
            return True, None
        if stop_on_challenge:
            if challenge := visible_challenge(page):
                return False, challenge
            if (text := text_challenge(html)) == "verification code":
                return False, text
        try:
            page.wait_for_timeout(poll_ms)
        except Exception:  # noqa: BLE001 - closed while waiting
            if page.is_closed():
                return False, None
    return False, None
