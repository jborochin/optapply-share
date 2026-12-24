"""Save a public application page (rendered DOM) or a Greenhouse questions API response as a test fixture.

Usage:
    uv run python scripts/capture_forms.py URL OUT.html
    uv run python scripts/capture_forms.py --greenhouse-api BOARD/JOB_ID OUT.json

Only loads the page: it never types into a field or clicks anything except scrolling.
"""
import json
import sys
from pathlib import Path

import httpx


def capture_page(url: str, out: Path) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(url, wait_until="networkidle", timeout=60000)
        page.mouse.wheel(0, 20000)
        page.wait_for_timeout(1500)
        out.write_text(page.content(), encoding="utf-8")
        browser.close()


def capture_greenhouse_api(board_job: str, out: Path) -> None:
    board, job_id = board_job.split("/")
    r = httpx.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}",
                  params={"questions": "true"}, timeout=30)
    r.raise_for_status()
    data = r.json()
    data["content"] = ""  # the posting text isn't needed by the form tests
    out.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1] == "--greenhouse-api":
        capture_greenhouse_api(sys.argv[2], Path(sys.argv[3]))
    else:
        capture_page(sys.argv[1], Path(sys.argv[2]))
    print("saved", sys.argv[-1], Path(sys.argv[-1]).stat().st_size, "bytes")
