import base64
import json
from datetime import datetime, timezone

import httpx

from optapply.mail import GmailInbox, extract_code

GREENHOUSE = """Hi Alex,

Copy and paste this code into the security code field on your application:

aB3dE9fK

After you enter the code, resubmit your application.
Thanks, Acme Recruiting"""


def test_greenhouse_security_code_is_found():
    assert extract_code("Security code for your application to Acme", GREENHOUSE) == "aB3dE9fK"


def test_numeric_code_after_the_word_code():
    assert extract_code("Your verification code", "Your verification code is 482913. It expires in 10 minutes.") == "482913"


def test_html_body_is_read_as_text():
    body = "<p>Your confirmation code:</p><div style='font-size:20px'><b>QX7P2M</b></div><p>Thanks</p>"
    assert extract_code("Confirm your email", body) == "QX7P2M"


def test_no_code_in_an_ordinary_email():
    assert extract_code("Thanks for applying to Acme", "We received your application and will review it in 2026.") is None


def test_words_after_code_are_not_mistaken_for_it():
    assert extract_code("Code", "Here is your code: Please wait while we generate it.") is None


# --- Gmail API ---------------------------------------------------------------------------------

SINCE = datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc)
MS = int(SINCE.timestamp() * 1000)


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _msg(mid, sender, subject, body, at_ms, html=False):
    part = {"mimeType": "text/html" if html else "text/plain", "body": {"data": _b64(body)}}
    return {"id": mid, "internalDate": str(at_ms), "payload": {
        "mimeType": "multipart/alternative",
        "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}],
        "parts": [part]}}


def _inbox(messages, seen=None):
    seen = seen if seen is not None else []

    def handler(req: httpx.Request):
        seen.append(req)
        assert req.method == "GET", "the inbox is only ever read"
        assert req.headers["Authorization"] == "Bearer tok"
        path = req.url.path
        if path.endswith("/messages"):
            return httpx.Response(200, json={"messages": [{"id": m["id"]} for m in messages]} if messages else {})
        mid = path.rsplit("/", 1)[1]
        return httpx.Response(200, json=next(m for m in messages if m["id"] == mid))

    return GmailInbox(httpx.Client(transport=httpx.MockTransport(handler)), token=lambda: "tok")


def test_finds_the_code_emailed_after_submit():
    seen = []
    inbox = _inbox([_msg("1", "Acme <no-reply@us.greenhouse-mail.io>", "Security code for your application to Acme",
                         GREENHOUSE, MS + 5000)], seen)
    assert inbox.find_code("Acme", SINCE) == "aB3dE9fK"
    q = seen[0].url.params["q"]
    assert f"after:{int(SINCE.timestamp())}" in q


def test_ignores_codes_from_before_submit():
    inbox = _inbox([_msg("1", "no-reply@greenhouse.io", "Security code for Acme", GREENHOUSE, MS - 60_000)])
    assert inbox.find_code("Acme", SINCE) is None


def test_prefers_the_email_that_names_the_company():
    other = _msg("1", "no-reply@greenhouse.io", "Security code for Globex", "Your security code: ZZ99YY11", MS + 9000)
    ours = _msg("2", "no-reply@greenhouse.io", "Security code for Acme", GREENHOUSE, MS + 3000)
    assert _inbox([other, ours]).find_code("Acme", SINCE) == "aB3dE9fK"


def test_no_matching_mail_is_none():
    assert _inbox([]).find_code("Acme", SINCE) is None


def test_html_only_message():
    m = _msg("1", "no-reply@greenhouse.io", "Acme security code", "<p>Your security code:</p><h2>K8M2Q7RT</h2>",
             MS + 1000, html=True)
    assert _inbox([m]).find_code("Acme", SINCE) == "K8M2Q7RT"


def test_no_inbox_until_gmail_login_has_run():
    from optapply import mail

    assert mail.connect() is None


def test_saved_token_gives_a_read_only_inbox():
    from optapply import mail

    mail.token_path().parent.mkdir(parents=True, exist_ok=True)
    mail.token_path().write_text(json.dumps({
        "token": "tok", "refresh_token": "r", "client_id": "c", "client_secret": "s",
        "token_uri": "https://oauth2.googleapis.com/token", "scopes": mail.SCOPES,
        "expiry": "2999-01-01T00:00:00Z"}), encoding="utf-8")
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={})

    inbox = mail.connect(httpx.Client(transport=httpx.MockTransport(handler)))
    assert inbox.find_code("Acme", SINCE) is None
    assert seen[0].headers["Authorization"] == "Bearer tok" and mail.SCOPES == [
        "https://www.googleapis.com/auth/gmail.readonly"]
