"""Fetch a job's description: ATS APIs for Greenhouse/Lever/Ashby, JSON-LD on any other job page."""
import html
import json
import re
import time
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx

MAX_CHARS = 20_000
USER_AGENT = "Mozilla/5.0 (compatible; optapply)"
_BLOCK_TAGS = {"p", "br", "div", "ul", "ol", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "li"}
_LD_JSON = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)


class DescribeError(Exception):
    """The description could not be fetched this time (network or HTTP error); worth retrying later.

    `rate_limited` means the site asked us to slow down (HTTP 429): retry next run without counting it.
    """

    def __init__(self, message: str, rate_limited: bool = False):
        super().__init__(message)
        self.rate_limited = rate_limited


def _site(url: str) -> str:
    """The registrable part of the host, so every company's *.myworkdayjobs.com shares one pace."""
    host = urlsplit(url).netloc.lower().split(":")[0]
    return ".".join(host.split(".")[-2:])


def _check(url: str, response: httpx.Response) -> None:
    if response.status_code == 429:
        raise DescribeError(f"{url}: HTTP 429 (rate limited)", rate_limited=True)
    if response.status_code >= 400:
        raise DescribeError(f"{url}: HTTP {response.status_code}")


def ats_of(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    for marker, name in (("greenhouse.io", "greenhouse"), ("lever.co", "lever"), ("ashbyhq.com", "ashby"),
                         ("myworkdayjobs.com", "workday"),
                         ("myworkdaysite.com", "workday"), ("icims.com", "icims")):
        if host.endswith(marker):
            return name
    return "other"


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")

    def handle_endtag(self, tag):
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(text: str) -> str:
    # Greenhouse returns HTML that is itself HTML-escaped (sometimes twice).
    while "<" not in text and "&lt;" in text:
        text = html.unescape(text)
    parser = _TextParser()
    parser.feed(text)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)[:MAX_CHARS]


class Fetcher:
    """HTTP GET with a browser-like User-Agent and at least `min_interval` seconds between hits to one host."""

    def __init__(self, client: httpx.Client, sleep=time.sleep, clock=time.monotonic, min_interval: float = 1.0):
        self.client, self.sleep, self.clock, self.min_interval = client, sleep, clock, min_interval
        self._last: dict[str, float] = {}

    def get(self, url: str) -> httpx.Response:
        host = _site(url)
        if host in self._last:
            wait = self.min_interval - (self.clock() - self._last[host])
            if wait > 0:
                self.sleep(wait)
        try:
            return self.client.get(url, headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=30)
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise DescribeError(f"{url}: {e}") from e
        finally:
            self._last[host] = self.clock()


def _get_json(fetcher: Fetcher, url: str):
    response = fetcher.get(url)
    _check(url, response)
    try:
        return response.json()
    except ValueError as e:
        raise DescribeError(f"{url}: not JSON") from e


def _greenhouse(parts, fetcher: Fetcher) -> str | None:
    if parts.path.startswith("/embed/job_app"):
        query = parse_qs(parts.query)
        slug, job_id = (query.get("for") or [None])[0], (query.get("token") or [None])[0]
    else:
        m = re.match(r"^/([^/]+)/jobs/(\d+)", parts.path)
        slug, job_id = (m[1], m[2]) if m else (None, None)
    if not slug or not job_id:
        return None
    data = _get_json(fetcher, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}")
    return html_to_text(data.get("content") or "") or None


def _lever(parts, fetcher: Fetcher) -> str | None:
    m = re.match(r"^/([^/]+)/([^/?#]+)", parts.path)
    if not m:
        return None
    data = _get_json(fetcher, f"https://api.lever.co/v0/postings/{m[1]}/{m[2]}")
    pieces = [data.get("descriptionPlain") or ""]
    for item in data.get("lists") or []:
        pieces += [item.get("text") or "", html_to_text(item.get("content") or "")]
    pieces.append(data.get("additionalPlain") or "")
    return "\n".join(p.strip() for p in pieces if p and p.strip())[:MAX_CHARS] or None


def _ashby(parts, fetcher: Fetcher) -> str | None:
    m = re.match(r"^/([^/]+)/([^/?#]+)", parts.path)
    if not m:
        return None
    data = _get_json(fetcher, f"https://api.ashbyhq.com/posting-api/job-board/{m[1]}")
    for job in data.get("jobs") or []:
        if job.get("id") == m[2]:
            text = job.get("descriptionPlain") or html_to_text(job.get("descriptionHtml") or "")
            return text.strip()[:MAX_CHARS] or None
    return None


def _job_postings(node):
    if isinstance(node, list):
        for item in node:
            yield from _job_postings(item)
    elif isinstance(node, dict):
        kind = node.get("@type")
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            yield node
        yield from _job_postings(node.get("@graph") or [])


def _json_ld(url: str, fetcher: Fetcher) -> str | None:
    response = fetcher.get(url)
    _check(url, response)
    for block in _LD_JSON.findall(response.text):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for posting in _job_postings(data):
            text = html_to_text(posting.get("description") or "")
            if text:
                return text
    return None


def describe(url: str, fetcher: Fetcher) -> str | None:
    parts = urlsplit(url)
    ats = ats_of(url)
    handler = {"greenhouse": _greenhouse, "lever": _lever, "ashby": _ashby}.get(ats)
    if handler:
        text = handler(parts, fetcher)
        if text is not None or ats != "greenhouse":
            return text
    return _json_ld(url, fetcher)
