"""Offline protocol and isolation tests for subscription CLI providers."""

import asyncio
import json
from unittest.mock import AsyncMock
import os
import shlex
import sys
import time
from pathlib import Path

import pytest

from osoji.config import Config
from osoji.llm import (
    CLIToolExecutionError, CompletionOptions, Message, MessageRole,
    SubscriptionCLIError, ToolDefinition, ToolSchemaValidationError, create_provider,
)
from osoji.llm.errors import ProviderCircuitBreaker, classify_permanent_error
from osoji.llm.codex import _drop_optional_nulls
from osoji.llm.rate_limited import RateLimitedProvider
from osoji.llm.tokens import TokenCounter
from osoji.llm.types import ProviderPermanentError
from osoji.rate_limiter import RateLimiter, get_config_with_overrides

pytestmark = pytest.mark.asyncio

_KEYS = ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY")
_DISABLED = """
apps browser_use browser_use_external browser_use_full_cdp_access computer_use goals
hooks image_generation in_app_browser multi_agent pets pets_creation plugins remote_plugin
shell_tool sleep_tool tool_suggest unified_exec view_image realtime_conversation
workspace_dependencies worktrees skill_mcp_dependency_install memories code_mode_host
collaboration_modes incremental_tools incremental_tools_legacy incremental_tools_legacy_gcp
model_catalog_in_context model_catalog_lookup in_app_chat in_app_local_automation
defer_async_user_messaging tool_call_mcp_elicitation steer
""".split()
_SCHEMA = {
    "type": "object",
    "properties": {
        "records": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "flag": {"type": "boolean", "default": False},
                },
                "required": ["name"],
            },
        },
    },
    "required": ["records"],
}
_MESSAGES = [Message(MessageRole.USER, 'review this & that %PATH% "quoted"\n' + "x" * 40_000)]
_SYSTEM = 'system instructions "quoted" & separate'
_FAKE = r"""
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
cwd = Path.cwd()
scenario = json.loads(Path(os.environ["FAKE_CLI_SCENARIO"]).read_text(encoding="utf-8"))
entry = {
    "args": args, "exe": sys.executable, "cwd": str(cwd),
    "files": sorted(p.relative_to(cwd).as_posix() for p in cwd.rglob("*") if p.is_file()),
    "keys": [key for key in os.environ if key.endswith("_API_KEY")],
    "stdin": sys.stdin.buffer.read().decode(),
}
for flag in ("--output-schema",):
    if flag in args:
        file = Path(args[args.index(flag) + 1])
        entry[flag] = json.loads(file.read_text(encoding="utf-8"))
for arg in args:
    if arg.startswith("model_instructions_file="):
        entry["system"] = Path(arg.split("=", 1)[1]).read_text(encoding="utf-8")
with open(os.environ["FAKE_CLI_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(entry) + "\n")
    log.flush()
if scenario.get("sleep"):
    time.sleep(60)
if "-o" in args and "last" in scenario:
    Path(args[args.index("-o") + 1]).write_text(scenario["last"], encoding="utf-8")
for event in scenario.get("events", []):
    print(json.dumps(event) if isinstance(event, dict) else event)
print(scenario.get("stderr", ""), file=sys.stderr)
sys.exit(scenario.get("exit", 0))
"""


@pytest.fixture
def cli(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("this must stay in the project", encoding="utf-8")
    monkeypatch.chdir(project)
    for key in _KEYS:
        monkeypatch.setenv(key, "not-for-the-cli")
    monkeypatch.setenv("OSOJI_LLM_TIMEOUT", "10")
    script = tmp_path / "fake_cli.py"
    script.write_text(_FAKE, encoding="utf-8")
    scenario_file = tmp_path / "scenario.json"
    log = tmp_path / "invocations.jsonl"
    monkeypatch.setenv("FAKE_CLI_LOG", str(log))
    monkeypatch.setenv("FAKE_CLI_SCENARIO", str(scenario_file))
    if os.name == "nt":
        launcher = tmp_path / "fake_cli.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "fake_cli"
        launcher.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o700)
    monkeypatch.setenv("OSOJI_CODEX_PATH", str(launcher))

    def scenario(**data):
        scenario_file.write_text(json.dumps(data), encoding="utf-8")

    def invocations():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    return create_provider("codex"), scenario, invocations


def _answer():
    return [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "stream answer"}},
        {"type": "turn.completed", "usage": {"input_tokens": 22, "output_tokens": 4}},
    ]


def _tool_event(status, *, kind="item.completed", **fields):
    return {"type": kind, "item": {
        "id": "tool-1", "type": "command_execution", "status": status, **fields,
    }}


async def test_plain_and_lockdown(cli):
    provider, scenario, invocations = cli
    scenario(events=_answer(), last="final answer")
    result = await provider.complete(_MESSAGES, _SYSTEM, CompletionOptions(model="other/model"))
    assert result.content == "final answer"
    assert result.model == "other/model"
    assert (result.input_tokens, result.output_tokens) == (22, 4)
    call, = invocations()
    cwd = Path(call["cwd"])
    job = cwd.parent
    assert Path(call["exe"]).resolve() == Path(sys.executable).resolve()
    assert cwd != Path.cwd()
    assert not job.exists()
    assert not (Path.cwd() / ".agents").exists()
    assert not set(_KEYS).intersection(call["keys"])
    args = [
        "exec", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
        "--ephemeral", "--sandbox", "read-only",
    ]
    for feature in _DISABLED:
        args.extend(["--disable", feature])
    assert call["args"] == args + [
        "-c", "web_search=disabled", "-c", f"model_instructions_file={job / 'instructions.txt'}",
        "-m", "other/model", "--json", "-o", str(job / "last.txt"), "-",
    ]
    assert call["files"] == []
    assert call["system"] == _SYSTEM
    assert call["stdin"] == _MESSAGES[0].content


async def test_interaction_log_from_environment(cli, tmp_path, monkeypatch):
    _, scenario, _ = cli
    log = tmp_path / "logs" / "interactions.jsonl"
    monkeypatch.setenv("OSOJI_LLM_LOG_PATH", str(log))
    provider = create_provider("codex")
    scenario(events=_answer(), last="not-for-the-cli")
    result = await provider.complete(_MESSAGES, _SYSTEM, CompletionOptions(model="other/model"))

    entry, = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert entry["request"]["messages"] == [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": _MESSAGES[0].content},
    ]
    assert entry["response"]["content"] == result.content == "not-for-the-cli"
    assert entry["response"]["model"] == "other/model"
    assert (entry["response"]["input_tokens"], entry["response"]["output_tokens"]) == (22, 4)


async def test_interaction_log_preserves_text_with_short_credential_value(cli, tmp_path, monkeypatch):
    provider, scenario, invocations = cli
    log = tmp_path / "interactions.jsonl"
    provider.set_interaction_log_path(log)
    monkeypatch.setenv("SOME_TOKEN", "1")
    scenario(events=_answer(), last="answer 1")

    await provider.complete(
        [Message(MessageRole.USER, "prompt 1")], None,
        CompletionOptions(
            model="codex/model-1",
            tools=[ToolDefinition("report1", "Report records", _SCHEMA)],
        ),
    )

    entry = json.loads(log.read_text(encoding="utf-8"))
    call, = invocations()
    assert entry["request"]["messages"][-1]["content"] == call["stdin"] == "prompt 1"
    assert entry["request"]["model"] == call["args"][call["args"].index("-m") + 1] == "model-1"
    assert entry["request"]["tools"][0]["name"] == "report1"
    assert entry["response"]["content"] == "answer 1"


async def test_interaction_log_records_cli_error(cli, tmp_path):
    provider, scenario, _ = cli
    log = tmp_path / "interactions.jsonl"
    provider.set_interaction_log_path(log)
    scenario(exit=1, stderr="OPENAI_API_KEY=not-for-the-cli")
    with pytest.raises(SubscriptionCLIError, match="not-for-the-cli"):
        await provider.complete(_MESSAGES, None, CompletionOptions(model=""))

    entry = json.loads(log.read_text(encoding="utf-8"))
    assert entry["attempt"] == 1
    assert entry["error"] == {
        "type": "SubscriptionCLIError",
        "message": "codex CLI attempt failed (exit code 1)",
        "exit_code": 1,
    }
    assert entry["request"]["messages"][0] == {
        "role": "system", "content": "Answer the user's request using only the supplied text.",
    }
    assert "response" not in entry


async def test_interaction_log_records_each_tool_validation_attempt(cli, tmp_path):
    provider, scenario, invocations = cli
    log = tmp_path / "interactions.jsonl"
    provider.set_interaction_log_path(log)
    data = {"records": [{"name": 1}]}
    scenario(events=_answer(), last=json.dumps(data))
    options = CompletionOptions(
        model="", tools=[ToolDefinition("report", "Report records", _SCHEMA)],
        tool_choice={"type": "tool", "name": "report"},
    )

    with pytest.raises(ToolSchemaValidationError):
        await provider.complete(_MESSAGES, None, options)

    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [(entry["attempt"], entry["sequence"]) for entry in entries] == [(1, 1), (2, 2), (3, 3)]
    for entry, call in zip(entries, invocations(), strict=True):
        assert entry["request"]["messages"][-1]["content"] == call["stdin"]
        assert entry["response"]["tool_calls"][0]["input"] == data
        assert (entry["response"]["input_tokens"], entry["response"]["output_tokens"]) == (22, 4)
    assert "Schema validation errors" in entries[1]["request"]["messages"][-1]["content"]


async def test_no_interaction_log_without_path(cli, tmp_path, monkeypatch):
    _, scenario, _ = cli
    monkeypatch.delenv("OSOJI_LLM_LOG_PATH", raising=False)
    provider = create_provider("codex")
    scenario(events=_answer(), last="final answer")
    await provider.complete(_MESSAGES, None, CompletionOptions(model=""))

    assert list(tmp_path.rglob("*.jsonl")) == [tmp_path / "invocations.jsonl"]


async def test_interaction_log_write_failure_warns(cli, tmp_path, caplog):
    provider, scenario, _ = cli
    log = tmp_path / "interactions.jsonl"
    log.mkdir()
    provider.set_interaction_log_path(log)
    scenario(events=_answer(), last="final answer")

    result = await provider.complete(_MESSAGES, None, CompletionOptions(model=""))

    assert result.content == "final answer"
    assert any(
        record.levelname == "WARNING" and "Failed to write LLM interaction log" in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize("optional", [False, True])
async def test_structured_output(cli, optional):
    provider, scenario, invocations = cli
    record = {"name": "item"}
    if optional:
        record["flag"] = None
    data = {"records": [record]}
    scenario(events=_answer(), last=json.dumps(data))
    options = CompletionOptions(
        model="", tools=[ToolDefinition("report", "Report records", _SCHEMA)],
        tool_choice={"type": "tool", "name": "report"},
    )
    result = await provider.complete(_MESSAGES, None, options)
    assert result.content is None
    tool, = result.tool_calls
    assert tool.name == "report"
    assert tool.input == {"records": [{"name": "item"}]}
    call, = invocations()
    assert "-m" not in call["args"] and "--model" not in call["args"]
    assert result.model == "codex"
    assert "Tool description: Report records" in call["stdin"]
    schema = call["--output-schema"]
    nested = schema["properties"]["records"]["items"]
    assert schema["additionalProperties"] is nested["additionalProperties"] is False
    assert schema["required"] == ["records"]
    assert nested["required"] == ["name", "flag"]
    assert nested["properties"]["flag"] == {"anyOf": [{"type": "boolean"}, {"type": "null"}]}


async def test_denied_tool_keeps_answer(cli, caplog):
    provider, scenario, _ = cli
    started = _tool_event("in_progress", kind="item.started")
    updated = _tool_event("in_progress", kind="item.updated")
    denied = _tool_event("declined")
    scenario(events=[started, updated, denied, *_answer()], last="final answer")
    caplog.set_level("DEBUG", logger="osoji.llm._cli_base")
    result = await provider.complete(_MESSAGES, None, CompletionOptions(model="model"))
    assert result.content == "final answer"
    assert "denied tool" in caplog.text


@pytest.mark.parametrize("item", [
    _tool_event("completed", exit_code=0),
    _tool_event("failed", exit_code=1),
    _tool_event("declined", exit_code=1),
    _tool_event("unknown"),
    {"type": "item.completed", "item": {"id": "other", "type": "unknown_tool"}},
])
async def test_tool_execution_discards_answer_even_after_final_event(cli, item):
    provider, scenario, _ = cli
    scenario(events=[*_answer(), item], last="final answer")
    with pytest.raises(CLIToolExecutionError, match="answer discarded"):
        await provider.complete(_MESSAGES, None, CompletionOptions(model="model"))


@pytest.mark.parametrize("reason", ["billing", "auth"])
async def test_permanent_failure_trips_circuit(cli, reason, tmp_path):
    provider, scenario, invocations = cli
    log = tmp_path / "interactions.jsonl"
    provider.set_interaction_log_path(log)
    error = (
        "You've hit your usage limit. Try again at 3:05 PM."
        if reason == "billing" else "Not logged in. Run codex login."
    )
    scenario(exit=1, events=[{"type": "item.completed", "item": {"id": "e", "type": "error", "message": error}}])
    breaker = ProviderCircuitBreaker()
    wrapped = RateLimitedProvider(
        provider, RateLimiter(get_config_with_overrides("codex")), circuit_breaker=breaker,
    )
    for _ in range(2):
        with pytest.raises(ProviderPermanentError) as exc:
            await wrapped.complete(_MESSAGES, None, CompletionOptions(model="model"))
        assert exc.value.reason == reason
        assert exc.value.provider == "codex"
        assert breaker.error is exc.value
    assert len(invocations()) == 1
    entry = json.loads(log.read_text(encoding="utf-8"))
    assert entry["error"] == {
        "type": "ProviderPermanentError",
        "message": "codex CLI attempt failed (exit code 1)",
        "exit_code": 1,
        "reason": reason,
    }


async def test_transient_failure_retries(cli, monkeypatch):
    provider, scenario, invocations = cli
    scenario(exit=1, stderr="429 Too Many Requests")
    limiter = RateLimiter(get_config_with_overrides("codex"))
    finalize = limiter.finalize_failure

    async def recover(ticket, *, is_rate_limit, retry_after=None):
        assert is_rate_limit
        scenario(events=_answer(), last="final answer")
        await finalize(ticket, is_rate_limit=is_rate_limit, retry_after=0.001)

    monkeypatch.setattr(limiter, "finalize_failure", recover)
    wrapped = RateLimitedProvider(provider, limiter)
    result = await wrapped.complete(_MESSAGES, None, CompletionOptions(model="model"))
    assert result.content == "final answer"
    assert result.rate_limit.retry_count == 1
    calls = invocations()
    assert len({call["cwd"] for call in calls}) == 2
    assert all(not Path(call["cwd"]).exists() for call in calls)


async def test_nonzero_discards_success(cli):
    provider, scenario, _ = cli
    scenario(events=_answer(), last="final answer", exit=7, stderr="launcher failed")
    with pytest.raises(SubscriptionCLIError, match="exit 7.*launcher failed"):
        await provider.complete(_MESSAGES, None, CompletionOptions(model="model"))


async def test_malformed_output_discards_success(cli):
    provider, scenario, _ = cli
    scenario(events=[*_answer(), "not JSON"], last="final answer")
    with pytest.raises(RuntimeError, match="malformed or incomplete"):
        await provider.complete(_MESSAGES, None, CompletionOptions(model="model"))


async def test_timeout_cleans_workspace(cli, monkeypatch, tmp_path):
    provider, scenario, invocations = cli
    log = tmp_path / "interactions.jsonl"
    provider.set_interaction_log_path(log)
    scenario(sleep=True)
    monkeypatch.setenv("OSOJI_LLM_TIMEOUT", "2")
    start = time.monotonic()
    with pytest.raises(TimeoutError, match="timed out after 2s"):
        await provider.complete(_MESSAGES, None, CompletionOptions(model="model"))
    assert time.monotonic() - start < 30
    call, = invocations()
    assert not Path(call["cwd"]).parent.exists()
    entry = json.loads(log.read_text(encoding="utf-8"))
    assert entry["error"] == {
        "type": "TimeoutError", "message": "codex CLI attempt failed", "timeout_seconds": 2,
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows batch shim argument handling")
async def test_windows_shell_metacharacters_rejected_before_launch(cli):
    provider, _, _ = cli
    with pytest.raises(ValueError, match="Unsafe shell metacharacter.*model"):
        await provider.complete(_MESSAGES, None, CompletionOptions(model="model&whoami"))


async def test_model_resolution_and_offline_tokens(cli, monkeypatch):
    config = Config(Path.cwd(), provider="codex")
    expected = ("gpt-6-luna", "gpt-6.2-sol", "gpt-6.3-astra")
    assert tuple(config.model_for(tier) for tier in ("small", "medium", "large")) == expected
    monkeypatch.setenv("OSOJI_MODEL_MEDIUM", "other/vendor-model")
    config = Config(Path.cwd(), provider="codex")
    assert config.model_for("medium") == "other/vendor-model"
    assert Config(Path.cwd(), provider="codex", model="cli-choice").model_for("medium") == "cli-choice"
    counter = TokenCounter(provider="codex", default_model=config.model_for("medium"))
    assert counter.label == "offline estimator"
    assert await counter.count_tokens_async(_MESSAGES) > 0


@pytest.mark.parametrize("kind", ["item.started", "item.updated"])
async def test_unconfirmed_tool_denial_discards_answer(cli, kind):
    provider, scenario, _ = cli
    scenario(events=[_tool_event("in_progress", kind=kind), *_answer()])
    with pytest.raises(CLIToolExecutionError, match="did not confirm tool denial"):
        await provider.complete(_MESSAGES, None, CompletionOptions(model="model"))


@pytest.mark.parametrize("notice, message", [
    (
        {"type": "item.completed", "item": {"id": "e", "type": "error"}},
        "Code Mode is unavailable because code-mode host is disabled...",
    ),
    (
        {"type": "error"},
        "Reconnecting... 1/5 (stream disconnected before completion)",
    ),
])
async def test_completed_turn_keeps_answer_with_notice(cli, caplog, notice, message):
    provider, scenario, _ = cli
    notice.get("item", notice)["message"] = message
    scenario(events=[notice, *_answer()])
    caplog.set_level("DEBUG", logger="osoji.llm._cli_base")
    result = await provider.complete(_MESSAGES, None, CompletionOptions(model="model"))
    assert result.content == "stream answer"
    assert message in caplog.text


async def test_completed_turn_without_answer_combines_diagnostics(cli):
    provider, scenario, _ = cli
    scenario(events=[{"type": "error", "message": "stream disconnected"}, _answer()[-1]],
             stderr="launcher warning")
    with pytest.raises(SubscriptionCLIError) as exc:
        await provider.complete(_MESSAGES, None, CompletionOptions(model="model"))
    assert exc.value.detail == "stream disconnected\nlauncher warning"


async def test_completed_turn_accepts_answer_from_output_file(cli):
    provider, scenario, _ = cli
    scenario(events=[_answer()[-1]], last="file answer")
    result = await provider.complete(_MESSAGES, None, CompletionOptions(model="model"))
    assert result.content == "file answer"


@pytest.mark.parametrize("detail, reason", [
    ("You've hit your usage limit. Try again at 3:05 PM.", "billing"),
    ("rate limit reached: you have reached the usage limit for requests per minute", None),
    ("you hit your usage limit for the current request window", None),
])
async def test_classify_subscription_quota(detail, reason):
    error = classify_permanent_error(SubscriptionCLIError("codex", 0, detail))
    assert (error.reason if error else None) == reason


async def test_exhausted_rate_limit_stops_audit_calls(cli, monkeypatch):
    provider, scenario, invocations = cli
    scenario(events=[{"type": "error", "message":
                      "stream error: exceeded retry limit, last status: 429 Too Many Requests"}])
    limiter = RateLimiter(get_config_with_overrides("codex"))
    finalize = limiter.finalize_failure

    async def finalize_without_delay(ticket, *, is_rate_limit, retry_after=None):
        assert is_rate_limit
        await finalize(ticket, is_rate_limit=is_rate_limit, retry_after=0.001)

    monkeypatch.setattr(limiter, "finalize_failure", finalize_without_delay)
    breaker = ProviderCircuitBreaker()
    wrapped = RateLimitedProvider(provider, limiter, circuit_breaker=breaker)
    for _ in range(10):
        with pytest.raises(ProviderPermanentError) as exc:
            await wrapped.complete(_MESSAGES, None, CompletionOptions(model="model"))
        assert exc.value.reason == "billing"
        assert breaker.error is exc.value
    assert len(invocations()) == 4


async def test_drop_optional_nulls_preserves_anyof_branch_fields():
    schema = {"anyOf": [
        {"type": "object", "properties": {"flag": {"type": "boolean"}}},
        {"type": "object", "properties": {"flag": {"type": "null"}}, "required": ["flag"]},
    ]}
    assert _drop_optional_nulls({"flag": None}, schema) == {"flag": None}


@pytest.mark.skipif(os.name != "nt", reason="Windows native executable argument handling")
async def test_windows_native_executable_accepts_metacharacters(cli, monkeypatch, tmp_path):
    binary = tmp_path / "Codex (native).exe"
    monkeypatch.setenv("OSOJI_CODEX_PATH", str(binary))
    run = AsyncMock(return_value=(0, "\n".join(map(json.dumps, _answer())), ""))
    monkeypatch.setattr("osoji.llm.codex.run_cli", run)
    result = await create_provider("codex").complete(
        _MESSAGES, None, CompletionOptions(model="model&variant"),
    )
    assert result.content == "stream answer"
    assert "model&variant" in run.await_args.args[0]


def test_cli_child_environment_drops_every_credential_variable(monkeypatch):
    from osoji.llm import _cli_base

    secrets = [
        "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_IDENTITY_TOKEN",
        "ANTHROPIC_IDENTITY_TOKEN_FILE", "GOOGLE_APPLICATION_CREDENTIALS",
        "OSOJI_OPENAI_SUBJECT_TOKEN_FILE", "OSOJI_TOKEN",
    ]
    for name in secrets:
        monkeypatch.setenv(name, "secret-value")
    monkeypatch.setenv("OSOJI_UNRELATED_SETTING", "kept")
    captured = {}

    async def fake_exec(*args, **kwargs):
        captured.update(kwargs["env"])
        raise OSError("stop before launch")

    monkeypatch.setattr(_cli_base.asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(OSError):
        asyncio.run(_cli_base.run_cli(["cli"], "prompt", ".", 5, "CLI"))
    assert not [name for name in secrets if name in captured]
    assert "secret-value" not in captured.values()
    assert captured["OSOJI_UNRELATED_SETTING"] == "kept"


def test_cli_child_environment_drops_credentials_by_what_they_denote(monkeypatch):
    from osoji.llm._cli_base import child_environment

    dropped = ["CODEX_API_KEY", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "SOME_VENDOR_APIKEY",
               "DB_PASSWORD", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "NPM_TOKEN_FILE"]
    kept = ["PATH", "TOKENIZERS_PARALLELISM", "CODEX_HOME", "OSOJI_CODEX_PATH", "KEYBOARD_LAYOUT"]
    for name in dropped:
        monkeypatch.setenv(name, "secret-value")
    for name in kept:
        monkeypatch.setenv(name, "plain")
    env = {key.upper() for key in child_environment()}
    assert not [name for name in dropped if name in env]
    assert all(name in env for name in kept)
    claude_env = {key.upper() for key in child_environment({"ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"})}
    assert {"ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"} <= claude_env
    assert "GH_TOKEN" not in claude_env and "CODEX_API_KEY" not in claude_env
