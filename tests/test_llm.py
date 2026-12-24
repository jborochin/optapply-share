from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from optapply.llm import AnthropicLLM, LLMRefusal


class Out(BaseModel):
    x: int


class FakeMessages:
    def __init__(self, resp):
        self.resp, self.kwargs = resp, None

    def parse(self, **kw):
        self.kwargs = kw
        return self.resp


def client_returning(resp):
    msgs = FakeMessages(resp)
    return SimpleNamespace(beta=SimpleNamespace(messages=msgs)), msgs


def test_parse_sends_expected_request():
    c, msgs = client_returning(SimpleNamespace(stop_reason="end_turn", parsed_output=Out(x=1)))
    assert AnthropicLLM(client=c).parse(system="S", user="U", schema=Out) == Out(x=1)
    kw = msgs.kwargs
    assert kw["model"] == "claude-opus-5-5" and kw["output_format"] is Out
    assert kw["output_config"] == {"effort": "high"}
    assert kw["betas"] == ["server-side-fallback-2026-07-01"] and kw["fallbacks"] == "default"
    assert "temperature" not in kw and "thinking" not in kw


def test_refusal_raises():
    c, _ = client_returning(SimpleNamespace(stop_reason="refusal", parsed_output=None))
    with pytest.raises(LLMRefusal):
        AnthropicLLM(client=c).parse(system="S", user="U", schema=Out)


def test_haiku_scorer_sends_no_fallbacks():
    c, msgs = client_returning(SimpleNamespace(stop_reason="end_turn", parsed_output=Out(x=1)))
    AnthropicLLM(model="claude-haiku-5-5", effort="low", fallbacks=False, client=c).parse(system="S", user="U", schema=Out)
    assert "fallbacks" not in msgs.kwargs and "betas" not in msgs.kwargs
    assert msgs.kwargs["model"] == "claude-haiku-5-5" and msgs.kwargs["output_config"] == {"effort": "low"}


def test_sdk_errors_become_llm_errors():
    import anthropic
    import httpx
    from optapply.llm import LLMError

    class Failing:
        def parse(self, **kw):
            raise anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))

    with pytest.raises(LLMError):
        AnthropicLLM(client=SimpleNamespace(beta=SimpleNamespace(messages=Failing()))).parse(system="S", user="U", schema=Out)


def test_unparseable_output_becomes_llm_error():
    import pydantic
    from optapply.llm import LLMError

    try:
        Out.model_validate({})
    except pydantic.ValidationError as e:
        err = e

    class Garbage:
        def parse(self, **kw):
            raise err

    with pytest.raises(LLMError):
        AnthropicLLM(client=SimpleNamespace(beta=SimpleNamespace(messages=Garbage()))).parse(system="S", user="U", schema=Out)


# --- Claude Code backend (claude -p, billed to the signed-in subscription) -------------------

import json
import subprocess
from pathlib import Path

from optapply.llm import ClaudeCodeLLM, LLMError, LLMLimitReached, make_structured_llm


class FakeRun:
    """Stands in for subprocess.run: records the call, reads the system prompt file while it exists."""

    def __init__(self, stdout="", returncode=0, raises=None):
        self.stdout, self.returncode, self.raises = stdout, returncode, raises
        self.args = self.kwargs = self.system = None

    def __call__(self, args, **kwargs):
        self.args, self.kwargs = args, kwargs
        self.system_path = Path(args[args.index("--system-prompt-file") + 1])
        self.system = self.system_path.read_text(encoding="utf-8")
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(args, self.returncode, stdout=self.stdout, stderr="")


def ok(output, **extra):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
                       "result": json.dumps(output), "structured_output": output, **extra})


def cc(run, **kw):
    return ClaudeCodeLLM(model=kw.pop("model", "claude-opus-5-5"), effort=kw.pop("effort", "high"), run=run,
                         exe="claude", **kw)


def test_claude_code_sends_prompt_schema_and_model(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    run = FakeRun(ok({"x": 7}))
    assert cc(run, effort="low").parse(system="SYSTEM ü", user="USER ü", schema=Out) == Out(x=7)
    a = run.args
    assert a[0] == "claude" and "-p" in a
    assert a[a.index("--output-format") + 1] == "json"
    assert json.loads(a[a.index("--json-schema") + 1]) == Out.model_json_schema()
    assert a[a.index("--model") + 1] == "claude-opus-5-5" and a[a.index("--effort") + 1] == "low"
    assert a[a.index("--tools") + 1] == "" and "--no-session-persistence" in a and "--bare" not in a
    assert run.system == "SYSTEM ü"
    assert run.kwargs["input"] == "USER ü" and run.kwargs["encoding"] == "utf-8"
    # the API key must never reach the CLI, or it would bill the API instead of the subscription
    env = run.kwargs["env"]
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    # run outside the project so no project CLAUDE.md or settings shape the answer
    assert Path(run.kwargs["cwd"]).resolve() != Path.cwd().resolve()
    assert not run.system_path.exists()  # the prompt holds the profile: removed after the call


def test_claude_code_usage_limit_is_its_own_error():
    out = json.dumps({"type": "result", "subtype": "success", "is_error": True,
                      "result": "Claude AI usage limit reached|1767225600"})
    with pytest.raises(LLMLimitReached):
        cc(FakeRun(out, returncode=1)).parse(system="S", user="U", schema=Out)


def test_claude_code_429_is_a_limit():
    out = json.dumps({"type": "result", "is_error": True, "api_error_status": 429, "result": "API Error: 429"})
    with pytest.raises(LLMLimitReached):
        cc(FakeRun(out, returncode=1)).parse(system="S", user="U", schema=Out)


def test_claude_code_other_error_is_llm_error_not_limit():
    out = json.dumps({"type": "result", "is_error": True, "result": "API Error: 500 overloaded"})
    with pytest.raises(LLMError) as e:
        cc(FakeRun(out, returncode=1)).parse(system="S", user="U", schema=Out)
    assert not isinstance(e.value, LLMLimitReached) and "overloaded" in str(e.value)


def test_claude_code_refusal():
    out = json.dumps({"type": "result", "is_error": False, "stop_reason": "refusal", "result": ""})
    with pytest.raises(LLMRefusal):
        cc(FakeRun(out)).parse(system="S", user="U", schema=Out)


@pytest.mark.parametrize("stdout", ["not json", "", ok({"y": 1}), json.dumps({"type": "result", "is_error": False})])
def test_claude_code_bad_output_is_llm_error(stdout):
    with pytest.raises(LLMError):
        cc(FakeRun(stdout)).parse(system="S", user="U", schema=Out)


def test_claude_code_falls_back_to_result_text():
    out = json.dumps({"type": "result", "is_error": False, "result": '{"x": 3}'})
    assert cc(FakeRun(out)).parse(system="S", user="U", schema=Out) == Out(x=3)


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired("claude", 1), FileNotFoundError("claude")])
def test_claude_code_process_failures_are_llm_errors(exc):
    run = FakeRun(raises=exc)
    with pytest.raises(LLMError):
        cc(run).parse(system="S", user="U", schema=Out)
    assert not run.system_path.exists()


def test_backend_is_chosen_by_env(monkeypatch):
    monkeypatch.setenv("OPTAPPLY_LLM", "claude-code")
    llm = make_structured_llm("claude-haiku-5-5", "low", fallbacks=False)
    assert isinstance(llm, ClaudeCodeLLM) and llm.model == "claude-haiku-5-5" and llm.effort == "low"
    monkeypatch.setenv("OPTAPPLY_LLM", "api")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    llm = make_structured_llm("claude-opus-5-5", "high")
    assert isinstance(llm, AnthropicLLM) and llm.fallbacks
    monkeypatch.delenv("OPTAPPLY_LLM")
    assert isinstance(make_structured_llm("claude-opus-5-5", "high"), AnthropicLLM)  # default: unchanged
    monkeypatch.setenv("OPTAPPLY_LLM", "chatgpt")
    with pytest.raises(ValueError):
        make_structured_llm("claude-opus-5-5", "high")


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    from optapply import paths
    monkeypatch.setattr(paths, "DATA", tmp_path)
    return tmp_path


def test_claude_code_expired_sign_in_is_flagged(data_dir):
    from optapply.llm import LLMAuthExpired, auth_expired
    out = json.dumps({"type": "result", "is_error": True, "api_error_status": 401,
                      "result": "OAuth token has expired. Please run /login"})
    with pytest.raises(LLMAuthExpired) as e:
        cc(FakeRun(out, returncode=1)).parse(system="S", user="U", schema=Out)
    assert isinstance(e.value, LLMLimitReached) and auth_expired()  # stops the run like a limit, shows the banner
    cc(FakeRun(ok({"x": 1}))).parse(system="S", user="U", schema=Out)
    assert not auth_expired()  # a good call clears it


def test_claude_code_not_logged_in_without_json(data_dir):
    from optapply.llm import LLMAuthExpired
    with pytest.raises(LLMAuthExpired):
        cc(FakeRun("Not logged in · Please run /login", returncode=1)).parse(system="S", user="U", schema=Out)


def test_claude_code_runs_without_a_console_window():
    from optapply.llm import NO_WINDOW
    run = FakeRun(ok({"x": 1}))
    cc(run).parse(system="S", user="U", schema=Out)
    assert run.kwargs["creationflags"] == NO_WINDOW


def test_renew_login_signs_in_hidden_then_clears_the_flag(data_dir):
    import time
    from optapply.llm import NO_WINDOW, _mark_auth, auth_expired, renew_login
    _mark_auth(True)
    seen = {}

    class Proc:
        def wait(self, timeout=None):
            return 0

    def spawn(args, **kw):
        seen["args"], seen["flags"] = args, kw["creationflags"]
        return Proc()

    assert renew_login(spawn=spawn, exe="claude")
    assert seen["args"] == ["claude", "auth", "login", "--claudeai"] and seen["flags"] == NO_WINDOW
    for _ in range(50):
        if not auth_expired():
            break
        time.sleep(0.05)
    assert not auth_expired()
