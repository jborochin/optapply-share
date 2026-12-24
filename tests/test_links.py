import httpx
import pytest

from optapply.apply.browser import BrowserPool, PlaywrightSession
from optapply.discovery.describe import DescribeError, Fetcher
from optapply.links import is_linkedin, is_workday, link_key, normalize, posting_url, refuse_linkedin


@pytest.mark.parametrize("raw", [
    "linkedin.com/jobs/view/123", "HTTPS://WWW.LINKEDIN.COM/jobs/view/123/?trackingId=x",
    "https://www.linkedin.com/jobs/search/?currentJobId=123&f=1", "https://www.linkedin.com/jobs/view/swe-at-acme-123",
])
def test_linkedin_job_links_normalize(raw):
    assert normalize(raw) == "https://www.linkedin.com/jobs/view/123"
    assert posting_url(normalize(raw)) == "https://www.linkedin.com/jobs/view/123"
    assert link_key(raw if "://" in raw else f"https://{raw}") == link_key("https://linkedin.com/jobs/view/123")


def test_linkedin_hosts():
    assert is_linkedin("lnkd.in/abc") and is_linkedin("https://uk.linkedin.com/x") and is_linkedin("LinkedIn.com")
    assert not is_linkedin("https://notlinkedin.com/x") and not is_linkedin("https://a.com/?u=linkedin.com")
    assert not is_linkedin("")


def test_workday_hosts():
    assert is_workday("acme.wd5.myworkdayjobs.com/en-US/x") and not is_workday("https://jobs.lever.co/acme/1")


def test_other_links_gain_a_scheme_only():
    assert normalize("  jobs.lever.co/acme/1?utm_source=x ") == "https://jobs.lever.co/acme/1?utm_source=x"


@pytest.mark.parametrize("raw", ["javascript:alert(1)", "ftp://a.com/x", "https://", "not a link"])
def test_bad_links(raw):
    with pytest.raises(ValueError):
        normalize(raw)


def test_blank_link():
    assert normalize("   ") == ""


def test_redirect_to_linkedin_is_never_requested():
    seen = []

    def handler(req):
        seen.append(req.url.host)
        return httpx.Response(302, headers={"location": "https://www.linkedin.com/jobs/view/1"})

    client = httpx.Client(transport=httpx.MockTransport(handler), event_hooks={"request": [refuse_linkedin]})
    with pytest.raises(DescribeError):
        Fetcher(client).get("https://jobs.example/1")
    assert seen == ["jobs.example"]


def test_fetcher_used_by_the_app_refuses_linkedin():
    from optapply.cli import make_fetcher

    assert refuse_linkedin in make_fetcher().client.event_hooks["request"]


class FakeContext:
    def __init__(self):
        self.routes = []

    def route(self, matcher, handler):
        self.routes.append((matcher, handler))

    def new_page(self):
        return type("Page", (), {"set_default_timeout": lambda self, ms: None})()


def test_browser_context_blocks_linkedin():
    context = FakeContext()
    PlaywrightSession(type("Browser", (), {"new_context": lambda self, **kw: context})())
    [(matcher, handler)] = context.routes
    assert matcher("https://platform.linkedin.com/in.js") and not matcher("https://jobs.lever.co/a")
    aborted = []
    handler(type("Route", (), {"abort": lambda self: aborted.append(1)})())
    assert aborted == [1]


def test_browser_cannot_resolve_linkedin_even_after_a_redirect():
    """Request routes don't see redirect targets, so the browser is also started unable to look LinkedIn up."""
    [rules] = [a for a in BrowserPool().launch_args() if a.startswith("--host-resolver-rules=")]
    for host in ("linkedin.com", "*.linkedin.com", "lnkd.in", "*.lnkd.in"):
        assert f"MAP {host} ~NOTFOUND" in rules
    assert "--start-maximized" in BrowserPool(headless=False).launch_args()
