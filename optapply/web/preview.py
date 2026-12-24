"""A PDF (the resume, a cover letter) as one tall image, so a phone can read it in the dashboard's viewer:
phone browsers show a PDF only by downloading it or as its first page.

Rendered on this PC by Chromium's own PDF viewer (the full Chromium build Playwright installs, run headless),
once per PDF version: the image is kept next to the PDF and redone when the PDF changes.
"""
import threading
from pathlib import Path

from optapply.resume.compile import page_count

# The viewer's pages are drawn at device scale 1 only (at 2 they come out at half size in a corner), so a
# sharp image takes a wide window: a Letter page fit to 1600px wide, about 190 dpi
WIDTH = 1600
PAGE_HEIGHT = round(WIDTH * 11 / 8.5) + 16  # one page at that width, plus the viewer's gap between pages
SETTLE_MS = 2500    # the viewer draws the pages after load

_lock = threading.Lock()


def preview_path(pdf: Path) -> Path:
    return pdf.with_name(f".{pdf.stem}.preview.png")


def _fresh(pdf: Path, out: Path) -> bool:
    return out.is_file() and out.stat().st_mtime >= pdf.stat().st_mtime


def pdf_preview(pdf: Path, render=None) -> Path:
    """The image of every page of `pdf`, rendered now if there's none for this version of it yet."""
    out = preview_path(pdf)
    if _fresh(pdf, out):
        return out
    with _lock:  # one Chromium at a time; a second request for the same PDF uses the first one's image
        if not _fresh(pdf, out):
            tmp = out.with_suffix(".tmp.png")
            (render or _render)(pdf, tmp)
            tmp.replace(out)
    return out


def _render(pdf: Path, out: Path) -> None:
    from playwright.sync_api import sync_playwright

    try:
        pages = max(1, page_count(pdf))
    except Exception:  # noqa: BLE001 - an unreadable count: draw room for one page
        pages = 1
    with sync_playwright() as p:
        # The headless shell has no PDF viewer; the full Chromium, headless, does
        browser = p.chromium.launch(channel="chromium", headless=True)
        try:
            page = browser.new_page(viewport={"width": WIDTH, "height": PAGE_HEIGHT * pages})
            page.goto(pdf.resolve().as_uri() + "#toolbar=0&navpanes=0&view=FitH")
            page.wait_for_timeout(SETTLE_MS)
            page.screenshot(path=str(out))
        finally:
            browser.close()
