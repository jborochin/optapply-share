"""The real browser: one headless Chromium per run, a fresh context (cookies, storage) per job. A visible one
(`headless=False`) only for the owner to solve a captcha in (`optapply solve`).

Plain Playwright defaults: no stealth plugins, no User-Agent or fingerprint changes. If a site blocks or
challenges this browser, the job goes to the owner.
"""
import json
from pathlib import Path

from optapply.apply.execute import (click_submit, enter_code, read_options, run_actions, visible_challenge,
                                    visible_refs, wait_confirmed)
from optapply.links import LINKEDIN_DOMAINS, is_linkedin

PAGE_TIMEOUT_MS = 15000
SETTLE_MS = 2500
# Outline a field left for the owner: its question block where the page has one, else the control itself
_OUTLINE_JS = """el => {
  const box = el.closest('[data-field-path], .application-question, .field-wrapper, .select, .text-input-wrapper,'
    + ' .input-wrapper, fieldset, li') || el;
  box.style.outline = '3px solid #f59e0b';
  box.style.outlineOffset = '6px';
  box.style.borderRadius = '6px';
  box.setAttribute('data-optapply-left', '1');
}"""
# A note across the top of the page; it never takes clicks, so the form works as usual underneath
_BANNER_JS = """note => {
  const b = document.createElement('div');
  b.id = 'optapply-banner';
  b.textContent = note;
  b.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:2147483647;padding:10px 16px;background:#f59e0b;'
    + 'color:#111;font:600 14px/1.4 system-ui,sans-serif;text-align:center;pointer-events:none;';
  document.body.appendChild(b);
}"""
# The last check before the owner's Submit goes through: a required field still empty stops that press, is
# outlined, and the banner names it. Pressing Submit again with the same fields empty sends anyway (this check
# can misread a site's custom widget; the site's own check still runs). A field it can't find or read counts
# as answered.
_GUARD_JS = r"""g => {
  const first = !window.__optapplyGuard;
  window.__optapplyGuard = g;
  if (!first) return;
  const BLOCK = '[data-field-path], .application-question, .field-wrapper, .select, .text-input-wrapper,'
    + ' .input-wrapper, fieldset, li';
  const PICKED = '[class*="single-value"], [class*="singleValue"], [class*="multi-value"], [class*="multiValue"]';
  const shown = el => !!el && el.getClientRects().length > 0;
  const find = ref => { try { return Array.from(document.querySelectorAll(ref)); } catch (e) { return []; } };
  const answered = f => {
    const els = find(f.ref);
    if (!els.length) return true;
    const el = els[0], block = el.closest(BLOCK) || el;
    if (!shown(block)) return true;  // hidden by the form's own logic: not asked
    if (f.widget === 'checkboxes' || f.widget === 'radio' || f.kind === 'checkbox') {
      const boxes = els.flatMap(e => e.matches('input') ? [e]
        : Array.from(e.querySelectorAll('input[type=checkbox], input[type=radio]')));
      return !boxes.length || boxes.some(b => b.checked);
    }
    if (el.type === 'file')
      return el.files.length > 0 || /\.(pdf|docx?|txt|rtf|odt|png|jpe?g)\b/i.test(block.textContent);
    if (['combobox', 'autocomplete', 'search'].includes(f.widget))
      return !!(el.value || '').trim() || !!block.querySelector(PICKED);
    if (el.tagName === 'SELECT') return !!el.value;
    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') return !!el.value.trim();
    return true;  // a widget this can't read (buttons, a custom control)
  };
  const banner = (text, warn) => {
    let b = document.getElementById('optapply-banner');
    if (!b) {
      b = document.createElement('div');
      b.id = 'optapply-banner';
      b.style.cssText = 'position:fixed;top:0;left:0;right:0;z-index:2147483647;padding:10px 16px;color:#111;'
        + 'font:600 14px/1.4 system-ui,sans-serif;text-align:center;pointer-events:none;';
      document.body.appendChild(b);
    }
    b.textContent = text;
    b.style.background = warn ? '#f87171' : '#f59e0b';
  };
  const check = e => {
    const guard = window.__optapplyGuard;
    const missing = guard.fields.filter(f => !answered(f));
    const key = missing.map(f => f.ref).join('|');
    if (!missing.length || key === window.__optapplyWarned) return;  // all answered, or sent anyway
    window.__optapplyWarned = key;
    e.preventDefault();
    e.stopImmediatePropagation();
    let firstBox = null;
    for (const f of missing) {
      const el = find(f.ref)[0];
      const box = el.closest(BLOCK) || el;
      box.style.outline = '3px solid #ef4444';
      box.style.outlineOffset = '6px';
      box.style.borderRadius = '6px';
      firstBox = firstBox || box;
    }
    const names = missing.map(f => f.label).join(', ');
    banner('Not sent yet. Still empty: ' + names + '. Fill ' + (missing.length > 1 ? 'them' : 'it')
      + ', or press Submit again to send anyway.', true);
    if (firstBox) firstBox.scrollIntoView({block: 'center'});
  };
  window.addEventListener('click', e => {
    const sel = window.__optapplyGuard.submit;
    if (e.target.closest && e.target.closest(sel)) check(e);
  }, true);
  window.addEventListener('submit', e => {
    const sel = window.__optapplyGuard.submit;
    if (e.target.querySelector && e.target.querySelector(sel)) check(e);
  }, true);
}"""


class PlaywrightSession:
    def __init__(self, browser, fit_window: bool = False):
        # A visible window lays the page out at the window's own size; the fixed 1280x720 default clips
        # anything taller or wider (a captcha's Verify button) out of reach
        self.context = browser.new_context(no_viewport=True) if fit_window else browser.new_context()
        self.context.route(is_linkedin, lambda route: route.abort())  # optapply never requests LinkedIn
        self.page = self.context.new_page()
        self.page.set_default_timeout(PAGE_TIMEOUT_MS)

    def open(self, url: str) -> tuple[str, str]:
        response = self.page.goto(url, wait_until="load", timeout=45000)
        self.page.wait_for_timeout(SETTLE_MS)  # let React forms render
        status = response.status if response else 0
        if status in (403, 429):
            return "<p>Access denied</p>", self.page.url
        if status >= 400:
            raise RuntimeError(f"HTTP {status} for {url}")
        return self.page.content(), self.page.url

    def challenge(self) -> str | None:
        return visible_challenge(self.page)

    def run_actions(self, actions) -> None:
        run_actions(self.page, actions)

    def page_html(self) -> str:
        self.page.wait_for_timeout(500)  # let fields revealed by the last answers render
        return self.page.content()

    def field_options(self, ref: str) -> list[str]:
        return read_options(self.page, ref)

    def visible_refs(self, refs: list[str]) -> set[str]:
        return visible_refs(self.page, refs)

    def screenshot(self, path: Path) -> None:
        self.page.screenshot(path=str(path), full_page=True)

    def submit(self, adapter) -> tuple[bool, str | None]:
        self._adapter = adapter
        return click_submit(self.page, adapter)

    def enter_code(self, code: str) -> tuple[bool, str | None]:
        return enter_code(self.page, self._adapter, code)

    def hand_over(self, adapter, left: list[str] = (), note: str = "", check: list[dict] = ()) -> None:
        """Bring the filled form forward for the owner to finish: the fields in `left` (refs) are outlined and
        the first is scrolled to; with none left, the Submit button is. `note` shows in a banner on the page.
        `check` ({ref, label, kind, widget} of each required field) is checked again when they press Submit,
        on this page and after a reload."""
        if check:
            arg = {"submit": adapter.submit_selector, "fields": list(check)}
            try:
                self.page.evaluate(_GUARD_JS, arg)
                self.page.add_init_script(f"window.addEventListener('DOMContentLoaded', () => ({_GUARD_JS})"
                                          f"({json.dumps(arg)}));")
            except Exception:  # noqa: BLE001 - without the check the site's own one still runs
                pass
        outlined = 0
        for ref in left:
            try:
                self.page.locator(ref).first.evaluate(_OUTLINE_JS)
                outlined += 1
            except Exception:  # noqa: BLE001 - a field the page no longer shows: the banner still says what's left
                pass
        if note:
            try:
                self.page.evaluate(_BANNER_JS, note)
            except Exception:  # noqa: BLE001
                pass
        target = self.page.locator('[data-optapply-left="1"]').first if outlined else \
            self.page.locator(adapter.submit_selector).first
        try:
            target.scroll_into_view_if_needed(timeout=5000)
        except Exception:  # noqa: BLE001 - the owner can scroll themselves
            pass
        self.page.bring_to_front()

    def wait_for_owner(self, adapter, timeout_s: float) -> bool:
        """True once the owner's submission is confirmed; False if the window closes or time runs out."""
        self.page.set_default_timeout(0)
        ok, _ = wait_confirmed(self.page, adapter, before_url=self.page.url,
                               already=adapter.confirmed(self.page.url, self.page.content()),
                               timeout_s=timeout_s, stop_on_challenge=False, poll_ms=1000)
        return ok

    def close(self) -> None:
        self.context.close()


class BrowserPool:
    """Starts Chromium on first use; `close()` shuts it down."""

    def __init__(self, headless: bool = True):
        self._pw = self._browser = None
        self._headless = headless

    def launch_args(self) -> list[str]:
        # The route in PlaywrightSession never sees where a redirect leads; this stops the lookup itself
        rules = ", ".join(f"MAP {host} ~NOTFOUND" for d in LINKEDIN_DOMAINS for host in (d, f"*.{d}"))
        return [f"--host-resolver-rules={rules}"] + ([] if self._headless else ["--start-maximized"])

    def new_session(self) -> PlaywrightSession:
        if self._browser is None:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=self._headless, args=self.launch_args())
        return PlaywrightSession(self._browser, fit_window=not self._headless)

    def close(self) -> None:
        if self._browser is not None:
            self._browser.close()
        if self._pw is not None:
            self._pw.stop()
        self._pw = self._browser = None
