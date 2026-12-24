"""Phone access: turn Tailscale `serve` on or off for the dashboard from the app.

Only `tailscale serve` (your own devices on your tailnet) is ever used, never `funnel` (public internet).
If something else already made the dashboard public, it is reported and can be switched off.
"""
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from urllib.parse import urlsplit

TAILSCALE_EXE = r"C:\Program Files\Tailscale\tailscale.exe"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


class PhoneError(Exception):
    """A message fit to show the owner."""


@dataclass
class PhoneStatus:
    installed: bool = True
    host: str | None = None       # this PC's Tailscale name
    on: bool = False              # `serve` forwards the tailnet to some local port
    port: int | None = None       # the local port it forwards to
    public: bool = False          # Funnel is on: reachable from the internet
    note: str = ""                # why it can't be used (not installed, not signed in, ...)

    def url(self) -> str | None:
        return f"https://{self.host}/" if self.host and self.on else None


def parse_serve(raw: str) -> tuple[int | None, bool]:
    """(local port the tailnet address forwards to, whether Funnel is on) from `tailscale serve status --json`."""
    try:
        data = json.loads(raw or "{}") or {}
    except ValueError:
        return None, False
    public = any(bool(v) for v in (data.get("AllowFunnel") or {}).values())
    for site in (data.get("Web") or {}).values():
        for handler in (site.get("Handlers") or {}).values():
            proxy = handler.get("Proxy") or ""
            if proxy:
                try:
                    port = urlsplit(proxy).port
                except ValueError:
                    continue
                if port:
                    return port, public
    return None, public


class PhoneAccess:
    def __init__(self, port: int, run=subprocess.run, exe: str | None = None):
        self.port = port
        self._run = run
        self._exe = exe

    def _tailscale(self, *args: str, timeout: int = 15) -> str:
        exe = self._exe or shutil.which("tailscale") or TAILSCALE_EXE
        try:
            r = self._run([exe, *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          creationflags=_NO_WINDOW)
        except FileNotFoundError:
            raise PhoneError("Tailscale isn't installed on this PC") from None
        except subprocess.TimeoutExpired:
            raise PhoneError("Tailscale didn't answer. If it asks you to enable HTTPS certificates, do that at "
                             "login.tailscale.com/admin/dns, then try again") from None
        if r.returncode:
            detail = (r.stderr or r.stdout or "").strip().splitlines()
            raise PhoneError(f"Tailscale said: {detail[-1] if detail else 'it failed'}"[:300])
        return r.stdout

    def status(self) -> PhoneStatus:
        try:
            me = json.loads(self._tailscale("status", "--json", timeout=10))
            host = (me["Self"]["DNSName"] or "").rstrip(".") or None
            if me.get("BackendState") not in (None, "Running"):
                return PhoneStatus(note="Tailscale isn't connected on this PC. Open it and sign in.")
        except PhoneError as e:
            return PhoneStatus(installed="installed" not in str(e), note=str(e))
        except (ValueError, KeyError, TypeError):
            return PhoneStatus(note="Couldn't read Tailscale's status")
        if not host:
            return PhoneStatus(note="Tailscale has no name for this PC yet. Enable MagicDNS in the admin console.")
        try:
            port, public = parse_serve(self._tailscale("serve", "status", "--json", timeout=10))
        except PhoneError as e:
            return PhoneStatus(host=host, note=str(e))
        return PhoneStatus(host=host, on=port is not None, port=port, public=public)

    def enable(self) -> PhoneStatus:
        before = self.status()
        if before.note:
            raise PhoneError(before.note)
        self._tailscale("serve", "--bg", str(self.port), timeout=25)
        after = self.status()
        if after.port != self.port:
            raise PhoneError("Tailscale didn't switch phone access on")
        return after

    def disable(self) -> PhoneStatus:
        before = self.status()
        if before.note:
            raise PhoneError(before.note)
        if before.on:
            self._tailscale("serve", "--https=443", "off")
        if before.public:  # Funnel was on (set up outside this app): shut it too
            try:
                self._tailscale("funnel", "--https=443", "off")
            except PhoneError:
                pass
        after = self.status()
        if after.on or after.public:
            raise PhoneError("Tailscale is still sharing the dashboard; run `tailscale serve reset` on this PC")
        return after
