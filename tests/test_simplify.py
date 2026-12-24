import httpx

from optapply.discovery.prefs import Preferences
from optapply.discovery.simplify import fetch_listings, select

NOW = 1_800_000_000
PREFS = Preferences(roles=[], categories=["Software"], exclude_title_words=[], preferred_locations=[], lookback_days=14)


def raw(**kw):
    base = dict(id="1", company_name="Acme", title="SWE", locations=["Denver, CO"], category="Software",
                url="https://job-boards.greenhouse.io/acme/jobs/123?utm_source=Simplify&ref=Simplify",
                date_posted=NOW - 86400, active=True, is_visible=True)
    return {**base, **kw}


def test_select_rules():
    rows = [raw(), raw(id="2", active=False), raw(id="3", is_visible=False), raw(id="4", category="Hardware"),
            raw(id="5", date_posted=NOW - 15 * 86400)]
    [listing] = select(rows, PREFS, NOW)
    assert listing.simplify_id == "1" and listing.company == "Acme"
    assert listing.url == "https://job-boards.greenhouse.io/acme/jobs/123"


def test_embed_url_keeps_query():
    u = "https://boards.greenhouse.io/embed/job_app?for=acme&token=123"
    assert select([raw(url=u)], PREFS, NOW)[0].url == u


def test_fetch_listings():
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[raw()])))
    assert fetch_listings(c, "https://example/listings.json")[0]["id"] == "1"


def test_query_strings_keep_job_ids_but_drop_tracking():
    u = "https://recruiting.ultipro.com/X/JobBoard/Y/OpportunityDetail?opportunityId=abc-123&utm_source=Simplify&ref=Simplify"
    assert select([raw(url=u)], PREFS, NOW)[0].url == \
        "https://recruiting.ultipro.com/X/JobBoard/Y/OpportunityDetail?opportunityId=abc-123"
