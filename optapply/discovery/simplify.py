"""The SimplifyJobs New-Grad-Positions listings: curated new-grad postings (no descriptions)."""
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from optapply.discovery.prefs import Preferences
from optapply.tracker import Listing


def fetch_listings(client: httpx.Client, url: str) -> list[dict]:
    response = client.get(url, timeout=60)
    response.raise_for_status()
    return response.json()


_TRACKING = {"ref", "source", "gh_src", "src"}


def _clean_url(url: str) -> str:
    """Drop tracking parameters only: many job sites put the job id in the query string."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in _TRACKING]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def select(raw: list[dict], prefs: Preferences, now: float) -> list[Listing]:
    since = now - prefs.lookback_days * 86400
    return [
        Listing(
            simplify_id=str(row["id"]),
            company=row.get("company_name", ""),
            title=row.get("title", ""),
            locations=list(row.get("locations") or []),
            url=_clean_url(row["url"]),
            category=row.get("category") or "",
            posted_at=int(row.get("date_posted") or 0),
        )
        for row in raw
        if row.get("active") and row.get("is_visible", True) and row.get("url")
        and row.get("category") in prefs.categories and (row.get("date_posted") or 0) >= since
    ]
