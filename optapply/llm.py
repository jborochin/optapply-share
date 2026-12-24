"""Structured-output calls to Claude: through the API (API key) or through Claude Code (`claude -p`,
billed to the subscription the CLI is signed in with). `OPTAPPLY_LLM` in .env picks one."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from optapply import paths

T = TypeVar("T", bound=BaseModel)

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(Exception):
    pass


class LLMRefusal(LLMError):
    pass


class LLMLimitReached(LLMError):
    """The subscription's usage limit (or a rate limit) was hit: stop for now, nothing is wrong with the job."""


class LLMAuthExpired(LLMLimitReached):
    """Claude Code's sign-in has expired, so every call fails until it is renewed. Handled like a usage
    limit (stop, no strike against the job, carry on next run); the app shows a button to renew it."""


class StructuredLLM(Protocol):
    def parse(self, *, system: str, user: str, schema: type[T]) -> T: ...


class AnthropicLLM:
    def __init__(self, model: str = DEFAULT_MODEL, effort: str = "high", client=None, fallbacks: bool = True):
        """`fallbacks=False` for models without server-side refusal fallback (e.g. Claude Haiku 5.5)."""
        if client is None:
            import anthropic

            client = anthropic.Anthropic()
        self.model, self.effort, self.client, self.fallbacks = model, effort, client, fallbacks

    def parse(self, *, system: str, user: str, schema: type[T]) -> T:
        import anthropic

        extra = {"betas": [FALLBACK_BETA], "fallbacks": "default"} if self.fallbacks else {}
        try:
            response = self._call(system, user, schema, extra)
        except anthropic.APIError as e:  # rate limits, overload, network: the caller retries this job later
            raise LLMError(f"{type(e).__name__}: {e}") from e
        except ValidationError as e:  # refusal or truncation text that isn't the requested JSON
            raise LLMError(f"unparseable model output: {e}") from e
        if response.stop_reason == "refusal":
            raise LLMRefusal("the model declined this request")
        if response.parsed_output is None:
            raise LLMError(f"no structured output (stop_reason={response.stop_reason})")
        return response.parsed_output

    def _call(self, system: str, user: str, schema, extra: dict):
        return self.client.beta.messages.parse(
            model=self.model,
            max_tokens=16000,
            # The system prompt carries the whole master profile and is identical across jobs: cache it.
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user}],
            output_format=schema,
            output_config={"effort": self.effort},
            **extra,
        )


# No console window for the child: optapply's background runs have no console, so Windows would otherwise
# open one for every `claude` call, and it takes the focus from whatever the owner is using.
NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

CLAUDE_CODE_TIMEOUT_S = 900
AUTH_FLAG_NAME = "claude_auth_expired"
_AUTH_MARKERS = ("401", "authenticat", "/login", "not logged in", "oauth", "token has expired", "token expired",
                 "invalid api key", "credentials")
# Variables that would make the CLI bill an API key instead of the signed-in subscription.
_API_AUTH_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def find_claude() -> str:
    """The Claude Code executable: OPTAPPLY_CLAUDE, then PATH, then the default install location
    (Task Scheduler jobs often run without ~/.local/bin on PATH)."""
    override = os.environ.get("OPTAPPLY_CLAUDE")
    if override:
        return override
    found = shutil.which("claude")
    if found:
        return found
    default = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    return str(default)


def _auth_flag() -> Path:
    return paths.DATA / AUTH_FLAG_NAME


def auth_expired() -> bool:
    """True once a call has failed because the sign-in expired, until it is renewed."""
    return _auth_flag().exists()


def _mark_auth(expired: bool) -> None:
    flag = _auth_flag()
    try:
        if expired:
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text("Claude Code's sign-in expired", encoding="utf-8")
        else:
            flag.unlink(missing_ok=True)
    except OSError:  # the marker only drives a banner; never fail a run over it
        pass


def _looks_like_auth_failure(text: str, status) -> bool:
    low = text.lower()
    return status == 401 or any(m in low for m in _AUTH_MARKERS)


_login_lock = threading.Lock()


def renew_login(spawn=subprocess.Popen, exe: str | None = None) -> bool:
    """Start `claude auth login` (the subscription sign-in): it opens the browser to approve and, once
    that is done, the expired marker is cleared. False if a sign-in is already waiting."""
    if not _login_lock.acquire(blocking=False):
        return False
    try:
        proc = spawn([exe or find_claude(), "auth", "login", "--claudeai"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except BaseException:
        _login_lock.release()
        raise

    def wait() -> None:
        try:
            if proc.wait(timeout=600) == 0:
                _mark_auth(False)
        except Exception:  # noqa: BLE001 - timed out waiting for the owner: leave the marker, let them retry
            proc.kill()
        finally:
            _login_lock.release()

    threading.Thread(target=wait, daemon=True).start()
    return True


class ClaudeCodeLLM:
    """One non-interactive `claude -p` call per request: no tools, no session saved, structured output.

    The system prompt goes in a temp file (it holds the whole profile and can pass the Windows
    command-line limit); the user prompt goes on stdin. Runs in an empty temp folder so no project
    CLAUDE.md or settings change the answer.
    """

    def __init__(self, model: str = DEFAULT_MODEL, effort: str = "high", run=subprocess.run, exe: str | None = None,
                 timeout_s: float = CLAUDE_CODE_TIMEOUT_S):
        self.model, self.effort, self.run, self.exe, self.timeout_s = model, effort, run, exe, timeout_s

    def parse(self, *, system: str, user: str, schema: type[T]) -> T:
        env = {k: v for k, v in os.environ.items() if k not in _API_AUTH_VARS}
        with tempfile.TemporaryDirectory(prefix="optapply-llm-") as work:
            system_file = Path(work) / "system.txt"
            system_file.write_text(system, encoding="utf-8")
            args = [self.exe or find_claude(), "-p", "--output-format", "json",
                    "--json-schema", json.dumps(schema.model_json_schema()),
                    "--model", self.model, "--effort", self.effort, "--system-prompt-file", str(system_file),
                    "--tools", "", "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "project"]
            try:
                proc = self.run(args, input=user, capture_output=True, encoding="utf-8", errors="replace",
                                timeout=self.timeout_s, env=env, cwd=work, creationflags=NO_WINDOW)
            except subprocess.TimeoutExpired as e:
                raise LLMError(f"claude -p timed out after {self.timeout_s:.0f}s") from e
            except OSError as e:  # not installed, not executable
                raise LLMError(f"could not start Claude Code ({args[0]}): {e}") from e
        return self._read(proc, schema)

    @staticmethod
    def _read(proc, schema: type[T]) -> T:
        try:
            out = json.loads(proc.stdout or "")
        except ValueError:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            if _looks_like_auth_failure(detail, None):
                _mark_auth(True)
                raise LLMAuthExpired(f"Claude sign-in expired: {detail}") from None
            raise LLMError(f"claude -p exited {proc.returncode} without a result: {detail}") from None
        if not isinstance(out, dict):
            raise LLMError("claude -p returned an unexpected result")
        text = str(out.get("result") or "")
        if out.get("is_error") or proc.returncode:
            if _looks_like_auth_failure(text, out.get("api_error_status")):
                _mark_auth(True)
                raise LLMAuthExpired(f"Claude sign-in expired: {text[:200]}")
            if out.get("api_error_status") == 429 or "limit" in text.lower():
                raise LLMLimitReached(f"Claude usage limit: {text[:200]}")
            raise LLMError(f"claude -p failed: {text[:300]}")
        if out.get("stop_reason") == "refusal":
            raise LLMRefusal("the model declined this request")
        _mark_auth(False)  # it worked, so the sign-in is good
        data = out.get("structured_output")
        try:
            if data is None:
                if not text:
                    raise LLMError("claude -p returned no structured output")
                return schema.model_validate_json(text)
            return schema.model_validate(data)
        except ValidationError as e:
            raise LLMError(f"unparseable model output: {e}") from e


def make_structured_llm(model: str, effort: str, fallbacks: bool = True) -> StructuredLLM:
    """The backend named by OPTAPPLY_LLM: `api` (default, uses ANTHROPIC_API_KEY) or `claude-code`."""
    backend = (os.environ.get("OPTAPPLY_LLM") or "api").strip().lower()
    if backend == "claude-code":
        return ClaudeCodeLLM(model=model, effort=effort)
    if backend == "api":
        return AnthropicLLM(model=model, effort=effort, fallbacks=fallbacks)
    raise ValueError(f"OPTAPPLY_LLM must be 'api' or 'claude-code', not {backend!r}")
