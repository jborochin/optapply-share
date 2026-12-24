import json
import subprocess
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from optapply import paths
from optapply.discovery.prefs import Preferences
from optapply.apply.fieldq import FieldQuestionStore
from optapply.phone import PhoneAccess, PhoneError, parse_serve
from optapply.questions import QuestionStore
from optapply.tracker import JobStore
from optapply.web.app import create_app

HOST = "pc.tail1234.ts.net"
SERVE_8765 = json.dumps({"TCP": {"443": {"HTTPS": True}},
                         "Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8765"}}}}})
FUNNEL = json.dumps({"AllowFunnel": {f"{HOST}:443": True}, **json.loads(SERVE_8765)})


class FakeTailscale:
    """Stands in for the tailscale CLI: remembers what `serve` forwards to, records every command."""

    def __init__(self, serve="{}", state="Running", fail=None):
        self.serve, self.state, self.fail, self.calls = serve, state, fail, []

    def __call__(self, cmd, **kw):
        args = cmd[1:]
        self.calls.append(args)
        if self.fail and args[0] == self.fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="boom: no certs\n")
        if args[:1] == ["status"]:
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
                {"BackendState": self.state, "Self": {"DNSName": HOST + "."}}))
        if args[:2] == ["serve", "status"]:
            return SimpleNamespace(returncode=0, stderr="", stdout=self.serve)
        if args[:2] == ["serve", "--bg"]:
            port = args[2]
            self.serve = json.dumps({"Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": f"http://127.0.0.1:{port}"}}}}})
        elif args[:2] == ["serve", "--https=443"]:
            self.serve = "{}"
        elif args[:2] == ["funnel", "--https=443"]:
            self.serve = "{}"
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_parse_serve():
    assert parse_serve("{}") == (None, False)
    assert parse_serve("") == (None, False)
    assert parse_serve("not json") == (None, False)
    assert parse_serve(SERVE_8765) == (8765, False)
    assert parse_serve(FUNNEL) == (8765, True)


def test_enable_and_disable_use_serve_only():
    ts = FakeTailscale()
    ph = PhoneAccess(8765, run=ts, exe="ts")
    assert not ph.status().on
    st = ph.enable()
    assert st.on and st.port == 8765 and st.url() == f"https://{HOST}/"
    assert ["serve", "--bg", "8765"] in ts.calls
    st = ph.disable()
    assert not st.on and st.url() is None
    assert all(c[0] != "funnel" for c in ts.calls)  # never opened to the internet


def test_disable_also_closes_a_funnel_someone_else_opened():
    ts = FakeTailscale(serve=FUNNEL)
    ph = PhoneAccess(8765, run=ts, exe="ts")
    assert ph.status().public
    ph.disable()
    assert not ph.status().public and ["funnel", "--https=443", "off"] in ts.calls


def test_enable_reports_problems():
    with pytest.raises(PhoneError, match="isn't connected"):
        PhoneAccess(8765, run=FakeTailscale(state="Stopped"), exe="ts").enable()
    with pytest.raises(PhoneError, match="no certs"):
        PhoneAccess(8765, run=FakeTailscale(fail="serve"), exe="ts").enable()

    def missing(*a, **k):
        raise FileNotFoundError

    st = PhoneAccess(8765, run=missing, exe="ts").status()
    assert not st.installed and "isn't installed" in st.note

    def hang(*a, **k):
        raise subprocess.TimeoutExpired("ts", 1)

    with pytest.raises(PhoneError, match="HTTPS certificates"):
        PhoneAccess(8765, run=hang, exe="ts")._tailscale("serve", "--bg", "1")


def make_client(tmp_path, ts, port=8765):
    db = tmp_path / "db"
    app = create_app(jobs=JobStore(db), fieldqs=FieldQuestionStore(db), questions=QuestionStore(db),
                     answers_path=paths.ANSWERS,
                     prefs_loader=lambda: Preferences(roles=[], categories=[], exclude_title_words=[],
                                                      preferred_locations=[]),
                     launch_run=lambda: True, launch_apply=lambda: True, port=port,
                     phone=PhoneAccess(port, run=ts, exe="ts"))
    return TestClient(app, base_url=f"http://127.0.0.1:{port}")


SAME = {"Origin": "http://127.0.0.1:8765", "HX-Request": "true"}


def test_settings_panel_buttons_flow(tmp_path):
    ts = FakeTailscale()
    c = make_client(tmp_path, ts)
    html = c.get("/settings").text
    assert "Phone access" in html and 'hx-post="/phone/on"' in html and "/phone/off" not in html
    r = c.post("/phone/on", headers=SAME)
    assert "Phone access is on" in r.text and f"https://{HOST}/" in r.text and 'hx-post="/phone/off"' in r.text
    assert 'hx-post="/phone/on"' not in r.text
    r = c.post("/phone/off", headers=SAME)
    assert "Phone access is off" in r.text and 'hx-post="/phone/on"' in r.text and "/phone/off" not in r.text


def test_panel_shows_error_and_other_port_and_public(tmp_path):
    c = make_client(tmp_path, FakeTailscale(fail="serve"))
    assert "no certs" in c.post("/phone/on", headers=SAME).text
    c = make_client(tmp_path, FakeTailscale(serve=SERVE_8765), port=9999)
    html = c.get("/settings", headers={"host": "127.0.0.1:9999"}).text
    assert "another copy" in html and "Switch to this app" in html
    c = make_client(tmp_path, FakeTailscale(serve=FUNNEL))
    assert "whole internet" in c.get("/settings").text


def test_phone_routes_are_guarded(tmp_path):
    c = make_client(tmp_path, FakeTailscale())
    assert c.post("/phone/on", headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post("/phone/sideways", headers=SAME).status_code == 404
    assert c.post("/phone/on", headers={**SAME, "host": "evil.example"}).status_code == 403


def test_tailscale_name_is_allowed_once_known(tmp_path):
    """After a restart the phone's address must work without anyone opening Settings on the PC first."""
    ts = FakeTailscale(serve=SERVE_8765)
    c = make_client(tmp_path, ts)
    r = c.get("/settings", headers={"host": HOST})
    assert r.status_code == 200
    assert c.get("/settings", headers={"host": "evil.example"}).status_code == 403


def test_no_phone_control_without_phone_access(tmp_path):
    db = tmp_path / "db"
    app = create_app(jobs=JobStore(db), fieldqs=FieldQuestionStore(db), questions=QuestionStore(db),
                     answers_path=paths.ANSWERS,
                     prefs_loader=lambda: Preferences(roles=[], categories=[], exclude_title_words=[],
                                                      preferred_locations=[]),
                     launch_run=lambda: True, launch_apply=lambda: True)
    c = TestClient(app, base_url="http://127.0.0.1:8765")
    assert "Phone access" not in c.get("/settings").text
    assert c.post("/phone/on", headers=SAME).status_code == 404
