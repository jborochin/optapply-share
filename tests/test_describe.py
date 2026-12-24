import httpx
import pytest

from optapply.discovery.describe import DescribeError, Fetcher, ats_of, describe, html_to_text

ROUTES = {
    "/v1/boards/acme/jobs/123": {"content": "&lt;p&gt;Build &amp;amp; ship&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Java&lt;/li&gt;&lt;/ul&gt;"},
    "/v0/postings/acme/abc-1": {"descriptionPlain": "Intro.", "lists": [{"text": "You have", "content": "<li>Python</li>"}],
                                "additionalPlain": "Benefits."},
    "/posting-api/job-board/acme": {"jobs": [{"id": "u-1", "descriptionPlain": "Ashby role."}]},
}
PAGE = ('<html><script type="application/ld+json">{"@graph": [{"@type": "Organization"},'
        '{"@type": "JobPosting", "description": "<p>Workday role</p>"}]}</script></html>')


def fetcher(sleeps=None):
    def handler(req):
        if req.url.path in ROUTES:
            return httpx.Response(200, json=ROUTES[req.url.path])
        if "myworkdayjobs" in req.url.host:
            return httpx.Response(200, text=PAGE)
        if "nojsonld" in req.url.host:
            return httpx.Response(200, text="<html>hi</html>")
        return httpx.Response(500)

    t = [0.0]
    return Fetcher(httpx.Client(transport=httpx.MockTransport(handler)),
                   sleep=(sleeps.append if sleeps is not None else (lambda s: None)), clock=lambda: t[0])


def test_ats_of():
    assert ats_of("https://job-boards.greenhouse.io/acme/jobs/1") == "greenhouse"
    assert ats_of("https://jobs.lever.co/acme/x") == "lever"
    assert ats_of("https://jobs.ashbyhq.com/acme/x") == "ashby"
    assert ats_of("https://acme.wd5.myworkdayjobs.com/x") == "workday"
    assert ats_of("https://wd1.myworkdaysite.com/recruiting/avnet/External/job/1") == "workday"
    assert ats_of("https://careers-acme.icims.com/jobs/1") == "icims"
    assert ats_of("https://acme.com/careers/1") == "other"


def test_html_to_text():
    assert html_to_text("<p>A &amp; B</p><ul><li>x</li><li>y</li></ul>") == "A & B\n- x\n- y"


@pytest.mark.parametrize("url, expected", [
    ("https://job-boards.greenhouse.io/acme/jobs/123", "Build & ship\n- Java"),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=123", "Build & ship\n- Java"),
    ("https://jobs.lever.co/acme/abc-1", "Intro.\nYou have\n- Python\nBenefits."),
    ("https://jobs.ashbyhq.com/acme/u-1", "Ashby role."),
    ("https://acme.wd5.myworkdayjobs.com/en-US/careers/job/1", "Workday role"),
])
def test_describe_routes(url, expected):
    assert describe(url, fetcher()) == expected


def test_no_jsonld_is_none_and_http_error_raises():
    assert describe("https://nojsonld.example.com/job/1", fetcher()) is None
    with pytest.raises(DescribeError):
        describe("https://broken.example.com/job/1", fetcher())


def test_polite_interval_per_host():
    sleeps = []
    f = fetcher(sleeps)
    describe("https://acme.wd5.myworkdayjobs.com/a", f)
    describe("https://acme.wd5.myworkdayjobs.com/b", f)
    assert sleeps == [1.0]


def test_invalid_url_is_a_describe_error():
    class Boom:
        def get(self, *a, **k):
            raise httpx.InvalidURL("bad")

    with pytest.raises(DescribeError):
        describe("https://acme.example.com/job/1", Fetcher(Boom(), sleep=lambda s: None))


def test_polite_interval_is_per_site_not_per_subdomain():
    sleeps = []
    f = fetcher(sleeps)
    describe("https://acme.wd5.myworkdayjobs.com/a", f)
    describe("https://other.wd1.myworkdayjobs.com/b", f)
    assert sleeps == [1.0]


def test_rate_limit_is_marked_for_later():
    def handler(req):
        return httpx.Response(429)

    f = Fetcher(httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    with pytest.raises(DescribeError) as e:
        describe("https://acme.wd5.myworkdayjobs.com/a", f)
    assert e.value.rate_limited
