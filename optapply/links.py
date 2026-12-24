"""What optapply knows about a job link: how to compare two of them, and which sites it must not request."""
import re
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from optapply.discovery.describe import DescribeError, ats_of

LINKEDIN_DOMAINS = ("linkedin.com", "lnkd.in")
_TRACKING = {"embed", "ref", "source", "gh_src", "jr_id", "fbclid", "src", "nl", "fr"}  # nl, fr: Jobvite
_HYPERLINK = re.compile(r'^=HYPERLINK\(\s*"([^"]+)"', re.IGNORECASE)
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:(?!\d)", re.IGNORECASE)  # "host:8000/x" has no scheme
_LINKEDIN_VIEW = re.compile(r"^/jobs/view/(?:[^/]*-)?(\d+)/?$", re.IGNORECASE)


def _with_scheme(link: str) -> str:
    link = link.strip()
    return link if not link or _SCHEME.match(link) else f"https://{link.lstrip('/')}"


def _host(url: str) -> str:
    try:
        return (urlsplit(_with_scheme(url)).hostname or "").rstrip(".")
    except ValueError:
        return ""


def is_linkedin(url: str) -> bool:
    host = _host(url)
    return any(host == d or host.endswith(f".{d}") for d in LINKEDIN_DOMAINS)


def is_workday(url: str) -> bool:
    return ats_of(_with_scheme(url)) == "workday"


def _linkedin_job(url: str) -> str:
    """A LinkedIn job link in its one short form; any other link as it was."""
    if not is_linkedin(url):
        return url
    parts = urlsplit(url)
    if not parts.path.lower().startswith("/jobs/"):
        return url
    m = _LINKEDIN_VIEW.match(parts.path)
    current = (parse_qs(parts.query).get("currentJobId") or [""])[0]
    job_id = m[1] if m else current if current.isdigit() else ""
    return f"https://www.linkedin.com/jobs/view/{job_id}" if job_id else url


def normalize(link: str) -> str:
    """A pasted link as it is stored: with a scheme, LinkedIn job links shortened. "" when blank;
    ValueError when it isn't a web link."""
    url = _with_scheme(link)
    if not url:
        return ""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme.lower() not in ("http", "https") or "." not in host or any(c.isspace() for c in parts.netloc):
        raise ValueError(f"not a web link: {link!r}")
    return _linkedin_job(url)


def posting_url(url: str) -> str:
    """The job's posting link without tracking parameters (and, on Ashby, without the /application form page)."""
    parts = urlsplit(_linkedin_job(url.strip()) if url.strip() else "")
    path = parts.path.rstrip("/")
    if parts.netloc.lower().endswith("ashbyhq.com") and path.endswith("/application"):
        path = path[: -len("/application")]
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in _TRACKING and not k.lower().startswith("utm_")]
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query), ""))


def link_key(cell: str) -> str:
    """What two links have in common when they point at the same posting. A HYPERLINK formula counts as its URL."""
    cell = cell.strip()
    if m := _HYPERLINK.match(cell):
        cell = m.group(1)
    parts = urlsplit(posting_url(cell))
    query = "&".join(sorted(parts.query.split("&"))) if parts.query else ""
    return f"{parts.netloc.lower().removeprefix('www.')}{parts.path}?{query}"


def refuse_linkedin(request: httpx.Request) -> None:
    """An httpx request hook, so a LinkedIn address is refused even as the target of a redirect."""
    if is_linkedin(str(request.url)):
        raise DescribeError(f"{request.url}: optapply never requests LinkedIn")
