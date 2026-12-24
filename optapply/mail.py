"""Find emailed verification codes in the owner's Gmail, read-only (gmail.readonly scope)."""
from __future__ import annotations

import base64
import html
import re
from datetime import datetime
from pathlib import Path
from typing import Callable

from optapply import paths

API = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

_KEYWORD = re.compile(r"\b(code|passcode|one-time password|otp|pin)\b", re.I)
_TOKEN = re.compile(r"\b[A-Za-z0-9]{4,12}\b")
_YEAR = re.compile(r"(19|20)\d\d")


def _text(body: str) -> str:
    """Plain text of an email body, HTML tags turned into line breaks."""
    body = re.sub(r"(?is)<(script|style).*?</\1>", " ", body)
    return html.unescape(re.sub(r"<[^>]+>", "\n", body))


def _code_like(t: str) -> bool:
    has_digit, has_alpha = any(c.isdigit() for c in t), any(c.isalpha() for c in t)
    if has_digit and has_alpha:
        return True
    if t.isdigit():
        return not _YEAR.fullmatch(t)
    if t.isupper():
        return len(t) >= 6
    return any(c.isupper() for c in t[1:]) and any(c.islower() for c in t)  # mixed case such as aBcDeFgH


def extract_code(subject: str, body: str) -> str | None:
    """The verification code in an email: the first code-like token shortly after the word "code"."""
    text = f"{subject}\n{_text(body)}"
    for kw in _KEYWORD.finditer(text):
        for tok in _TOKEN.findall(text[kw.end():kw.end() + 300]):
            if _code_like(tok):
                return tok
    return None


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _bodies(part: dict, mime: str) -> list[str]:
    found = [_decode(part["body"]["data"])] if part.get("mimeType") == mime and part.get("body", {}).get("data") else []
    for sub in part.get("parts", []):
        found += _bodies(sub, mime)
    return found


class GmailInbox:
    """Searches recent mail through the Gmail REST API. Only ever sends GET requests."""

    def __init__(self, http, token: Callable[[], str]):
        self.http, self.token = http, token

    def _get(self, url: str, **params) -> dict:
        r = self.http.get(url, params=params, headers={"Authorization": f"Bearer {self.token()}"}, timeout=20)
        r.raise_for_status()
        return r.json()

    def find_code(self, company: str, since: datetime) -> str | None:
        """The newest code emailed at or after `since`, preferring mail that names the company."""
        q = f"after:{int(since.timestamp())} in:anywhere (code OR passcode)"
        ids = [m["id"] for m in self._get(API, q=q, maxResults=10).get("messages", [])]
        since_ms = since.timestamp() * 1000
        found = []  # (names the company, received ms, code)
        for mid in ids:
            m = self._get(f"{API}/{mid}", format="full")
            at = int(m.get("internalDate", 0))
            if at < since_ms:
                continue
            payload = m.get("payload", {})
            headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
            body = "\n".join(_bodies(payload, "text/plain")) or "\n".join(_bodies(payload, "text/html"))
            subject = headers.get("subject", "")
            if code := extract_code(subject, body):
                named = company.lower() in f"{headers.get('from', '')} {subject} {body}".lower()
                found.append((named, at, code))
        return max(found)[2] if found else None


def client_secret_path() -> Path:
    """The OAuth client (Desktop app) downloaded from Google Cloud Console."""
    return paths.DATA / "gmail_client_secret.json"


def token_path() -> Path:
    return paths.DATA / "gmail_token.json"


def login() -> Path:
    """One-time browser consent for read-only Gmail access; saves the token for later runs."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = InstalledAppFlow.from_client_secrets_file(str(client_secret_path()), SCOPES).run_local_server(port=0)
    token_path().parent.mkdir(parents=True, exist_ok=True)
    token_path().write_text(creds.to_json(), encoding="utf-8")
    return token_path()


def connect(http=None) -> GmailInbox | None:
    """The owner's inbox once `optapply gmail-login` has run; None otherwise."""
    path = token_path()
    if not path.exists():
        return None
    import httpx
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = Credentials.from_authorized_user_file(str(path), SCOPES)

    def token() -> str:
        if not creds.valid:
            creds.refresh(Request())
            path.write_text(creds.to_json(), encoding="utf-8")
        return creds.token

    return GmailInbox(http or httpx.Client(), token)
