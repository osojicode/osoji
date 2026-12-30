"""Tests for provider registry, factory, and direct-SDK provider adapters."""

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic
import httpx
import httpx2
import openai
import pytest
from anthropic.lib.credentials import WorkloadIdentityError
from click.testing import CliRunner
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from google.genai.errors import ClientError, ServerError
from openai import OAuthError

from osoji.cli import main
from osoji.config import Config
from osoji.llm.anthropic import AnthropicProvider
from osoji.llm.errors import ProviderCircuitBreaker, classify_permanent_error
from osoji.llm.factory import create_provider
from osoji.llm.google import GoogleProvider
from osoji.llm.logging import LoggingProvider
from osoji.llm.openai import OpenAIProvider
from osoji.llm.openrouter import OpenRouterProvider
from osoji.llm.rate_limited import RateLimitedProvider
from osoji.llm.registry import (
    get_provider_spec,
    normalize_provider_name,
    provider_names,
    qualify_model_name,
    strip_provider_prefix,
)
from osoji.llm.runtime import create_runtime
from osoji.llm.types import (
    CompletionResult,
    CompletionOptions,
    Message,
    MessageRole,
    ProviderPermanentError,
    RequiredToolCallError,
    ToolDefinition,
)

SIMPLE_SCHEMA = {
    "type": "object",
    "properties": {
        "value": {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
    },
    "required": ["value"],
}

_CREDENTIAL_CASES = [
    ("anthropic", "osoji.llm.anthropic.anthropic.AsyncAnthropic", "ant auth login"),
    ("google", "osoji.llm.google.genai.Client", "gcloud auth application-default login"),
    ("openai", "osoji.llm.openai.openai.AsyncOpenAI", "OSOJI_OPENAI_SUBJECT_TOKEN_FILE"),
]

_EXPIRED_OPENAI_IDENTITY = OAuthError(
    response=httpx2.Response(
        400,
        request=httpx2.Request("POST", "https://example.invalid/token"),
    ),
    body={"error": "invalid_grant", "error_description": "expired subject token"},
)


@pytest.fixture
def credential_settings(monkeypatch, tmp_path):
    token_file = tmp_path / "subject.jwt"
    token_file.touch()
    settings = {
        "anthropic": {"ANTHROPIC_AUTH_TOKEN": "test-auth-token"},
        "google": {
            "GOOGLE_GENAI_USE_VERTEXAI": "true",
            "GOOGLE_CLOUD_PROJECT": "test-project",
            "GOOGLE_CLOUD_LOCATION": "global",
        },
        "openai": {
            "OSOJI_OPENAI_IDENTITY_PROVIDER_ID": "test-identity-provider",
            "OSOJI_OPENAI_SERVICE_ACCOUNT_ID": "test-service-account",
            "OSOJI_OPENAI_SUBJECT_TOKEN_FILE": str(token_file),
        },
    }
    for provider, values in settings.items():
        monkeypatch.delenv(get_provider_spec(provider).api_key_env, raising=False)
        for name in values:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_USE_ENTERPRISE", raising=False)
    return settings


@pytest.mark.parametrize(("provider", "target", "guidance"), _CREDENTIAL_CASES)
@pytest.mark.parametrize("mode", ["key", "keyless", "missing", "both"])
def test_provider_credential_modes(provider, target, guidance, mode, credential_settings, monkeypatch):
    key_env = get_provider_spec(provider).api_key_env
    if mode in {"key", "both"}:
        monkeypatch.setenv(key_env, "test-key")
    if mode in {"keyless", "both"}:
        for name, value in credential_settings[provider].items():
            monkeypatch.setenv(name, value)

    if provider == "google" and mode == "both":
        client = create_provider(provider)
        try:
            assert client._genai_client._api_client.vertexai
            assert client._genai_client._api_client.project is None
        finally:
            asyncio.run(client.close())
        return

    with patch(target) as sdk:
        sdk.return_value.credentials = None
        sdk.return_value.auth_token = "test-auth-token" if provider == "anthropic" and mode == "keyless" else None
        if mode == "missing":
            with pytest.raises(RuntimeError) as error:
                create_provider(provider)
            assert key_env in str(error.value)
            assert guidance in str(error.value)
            assert "sign in again" not in str(error.value)
            if provider == "anthropic":
                sdk.assert_called_once_with()
                sdk.return_value.messages.create.assert_not_called()
            else:
                sdk.assert_not_called()
            return

        create_provider(provider)
        if mode in {"key", "both"}:
            sdk.assert_called_once_with(api_key="test-key")
        elif provider == "anthropic":
            sdk.assert_called_once_with()
        elif provider == "google":
            sdk.assert_called_once_with(vertexai=True, project="test-project", location="global")
        else:
            identity = sdk.call_args.kwargs["workload_identity"]
            assert sdk.call_args.args == ()
            assert set(sdk.call_args.kwargs) == {"workload_identity"}
            assert identity["identity_provider_id"] == "test-identity-provider"
            assert identity["service_account_id"] == "test-service-account"
            assert identity["provider"]["token_type"] == "jwt"
            get_token = identity["provider"]["get_token"]
            token_file = Path(credential_settings["openai"]["OSOJI_OPENAI_SUBJECT_TOKEN_FILE"])
            for token in ["first.jwt", "rotated.jwt"]:
                token_file.write_text(f"{token}\n", encoding="utf-8")
                assert get_token() == token
            token_file.unlink()
            with pytest.raises(openai.OpenAIError):
                get_token()


@pytest.mark.parametrize(("provider", "_target", "_guidance"), _CREDENTIAL_CASES)
@pytest.mark.parametrize("mode", ["key", "keyless", "missing", "both"])
def test_credentials_notice(provider, _target, _guidance, mode, credential_settings, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OSOJI_PROVIDER", provider)
    monkeypatch.setenv("OSOJI_MODEL", "test-model")
    if mode in {"key", "both"}:
        key_env = get_provider_spec(provider).api_key_env
        monkeypatch.setenv(key_env, "test-key")
        expected = f"using the API key from {key_env}"
    elif mode == "keyless":
        expected = "keyless settings found"
    else:
        expected = "no credentials configured"
    if mode in {"keyless", "both"}:
        for name, value in credential_settings[provider].items():
            monkeypatch.setenv(name, value)

    runner = CliRunner()
    for args in (["config", "show"], ["--quiet", "config", "show"]):
        result = runner.invoke(main, args)
        assert result.exit_code == 0, result.output
        assert result.output.count("Credentials:") == 1
        assert expected in result.output
        assert "test-key" not in result.output
        assert "test-auth-token" not in result.output
        if provider == "google" and mode == "both":
            assert "Vertex AI express mode" in result.output
            assert "AI Studio" in result.output
            assert "unset GOOGLE_GENAI_USE_VERTEXAI" in result.output

    result = runner.invoke(main, ["shadow", "--dry-run", "--no-gitignore"])
    assert result.exit_code == 0, result.output
    assert result.stderr.count("Credentials:") == (1 if mode == "both" else 0)


@pytest.mark.parametrize("enterprise,vertex,enabled", [
    (None, "true", True), ("true", "false", True), ("false", "true", False),
])
def test_google_vertex_settings(enterprise, vertex, enabled, credential_settings, monkeypatch):
    if enterprise is not None:
        monkeypatch.setenv("GOOGLE_GENAI_USE_ENTERPRISE", enterprise)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", vertex)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    with patch("osoji.llm.google.genai.Client") as sdk:
        if enabled:
            GoogleProvider()
            sdk.assert_called_once_with(vertexai=True, project="test-project", location="global")
        else:
            with pytest.raises(RuntimeError, match="GOOGLE_GENAI_USE_VERTEXAI"):
                GoogleProvider()
            sdk.assert_not_called()


@pytest.mark.parametrize(("provider", "target", "guidance", "failure", "vendor_message"), [
    (*_CREDENTIAL_CASES[0], WorkloadIdentityError("expired login", status_code=400), None),
    (*_CREDENTIAL_CASES[1], RefreshError("expired ADC"), None),
    (*_CREDENTIAL_CASES[1], DefaultCredentialsError("no ADC"), None),
    (*_CREDENTIAL_CASES[2], _EXPIRED_OPENAI_IDENTITY, None),
    (*_CREDENTIAL_CASES[2], openai.OpenAIError("missing subject-token file"), None),
    (*_CREDENTIAL_CASES[0], anthropic.CredentialsError("expired credentials"), None),
    (*_CREDENTIAL_CASES[0], anthropic.AuthenticationError(
        "Expired token",
        response=httpx.Response(401, request=httpx.Request("POST", "https://example.invalid")),
        body=None,
    ), None),
    (*_CREDENTIAL_CASES[1], ClientError(401, {"error": {"status": "UNAUTHENTICATED"}}), None),
    (*_CREDENTIAL_CASES[2], openai.AuthenticationError(
        "Expired token",
        response=httpx2.Response(401, request=httpx2.Request("POST", "https://example.invalid")),
        body=None,
    ), None),
    (*_CREDENTIAL_CASES[0], anthropic.PermissionDeniedError(
        "Your organization does not have access to model claude-x",
        response=httpx.Response(403, request=httpx.Request("POST", "https://example.invalid")),
        body=None,
    ), "Your organization does not have access to model claude-x"),
    (*_CREDENTIAL_CASES[1], ClientError(
        403, {"error": {"status": "PERMISSION_DENIED", "message": "Vertex AI API is not enabled"}},
    ), "Vertex AI API is not enabled"),
    (*_CREDENTIAL_CASES[2], openai.PermissionDeniedError(
        "Project does not have access to this model",
        response=httpx2.Response(403, request=httpx2.Request("POST", "https://example.invalid")),
        body=None,
    ), "Project does not have access to this model"),
])
def test_keyless_permanent_failure_trips_circuit_breaker(
    provider, target, guidance, failure, vendor_message, credential_settings, monkeypatch, tmp_path,
):
    for name, value in credential_settings[provider].items():
        monkeypatch.setenv(name, value)
    config = Config(root_path=tmp_path, provider=provider, model="test-model")
    config.provider_circuit_breaker = ProviderCircuitBreaker()
    request = AsyncMock(side_effect=failure)
    with patch(target) as sdk:
        sdk.return_value.messages.create = request
        sdk.return_value.chat.completions.create = request
        sdk.return_value.aio.models.generate_content = request
        runtime, _ = create_runtime(config)
        for _ in range(2):
            with pytest.raises(ProviderPermanentError) as error:
                asyncio.run(runtime.complete(
                    [Message(role=MessageRole.USER, content="Hello")],
                    None,
                    CompletionOptions(model="test-model", max_tokens=32, estimated_input_tokens=5),
                ))
            assert error.value.reason == "auth"
            if vendor_message:
                assert error.value.status_code == 403
                assert vendor_message in str(error.value)
                assert guidance not in str(error.value)
            else:
                assert guidance in str(error.value)
                assert "credentials unavailable" in str(error.value)
        request.assert_awaited_once()
        assert config.provider_circuit_breaker.tripped


def test_google_sdk_unauthenticated_is_permanent():
    failure = ClientError(401, {"error": {"status": "UNAUTHENTICATED"}}, None)
    permanent = classify_permanent_error(failure)
    assert permanent is not None
    assert permanent.reason == "auth"
    assert permanent.status_code == 401


def test_openrouter_requires_its_own_key(credential_settings, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    for name, value in credential_settings["openai"].items():
        monkeypatch.setenv(name, value)
    with patch("osoji.llm.openrouter.openai.AsyncOpenAI") as sdk:
        with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY"):
            create_provider("openrouter")
        sdk.assert_not_called()


def test_anthropic_expired_profile_during_token_count_stops_before_completion(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    config = Config(root_path=tmp_path, provider="anthropic")
    config.provider_circuit_breaker = ProviderCircuitBreaker()
    with patch("osoji.llm.anthropic.anthropic.AsyncAnthropic") as sdk:
        sdk.return_value.messages.count_tokens = AsyncMock(
            side_effect=WorkloadIdentityError("expired login", status_code=400),
        )
        runtime, _ = create_runtime(config)
        with pytest.raises(ProviderPermanentError, match="ant auth login"):
            asyncio.run(runtime.complete(
                [Message(role=MessageRole.USER, content="Hello")],
                None,
                CompletionOptions(model="test-model", max_tokens=32),
            ))
        sdk.return_value.messages.create.assert_not_called()
        assert config.provider_circuit_breaker.tripped


def test_standalone_shadow_continues_after_key_failure(credential_settings, monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "first.py").write_text("first = 1\n", encoding="utf-8")
    (tmp_path / "second.py").write_text("second = 2\n", encoding="utf-8")
    with (
        patch("osoji.llm.google.genai.Client") as sdk,
        patch("osoji.shadow._run_plugin_extraction", return_value={}),
        patch("osoji.shadow.MAX_PENDING_TASKS", 1),
    ):
        request = AsyncMock(side_effect=ClientError(401, {"error": {"message": "Invalid API key"}}))
        sdk.return_value.aio.models.generate_content = request
        sdk.return_value.aio.aclose = AsyncMock()
        result = CliRunner().invoke(main, ["shadow", "--no-gitignore", "--provider", "google"])
        assert result.exit_code == 1
        assert "Invalid API key" in result.output
        assert request.await_count >= 2
        sdk.return_value.aio.aclose.assert_awaited_once()
        sdk.return_value.close.assert_called_once()


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_google_retries_transient_sdk_errors(status, credential_settings, monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    config = Config(root_path=tmp_path, provider="google")
    error_type = ClientError if status == 429 else ServerError
    with (
        patch("osoji.llm.google.genai.Client"),
        patch.object(GoogleProvider, "complete", new_callable=AsyncMock) as complete,
    ):
        response = CompletionResult(
            content="ok", tool_calls=[], input_tokens=5, output_tokens=1,
            model="test-model", stop_reason="stop",
        )
        complete.side_effect = [error_type(status, {}), response]
        runtime, _ = create_runtime(config)
        result = asyncio.run(runtime.complete(
            [Message(role=MessageRole.USER, content="Hello")],
            None,
            CompletionOptions(model="test-model", max_tokens=32, estimated_input_tokens=5),
        ))
        assert result.content == "ok"
        assert result.rate_limit.retry_count == 1
        assert complete.await_count == 2


TOOL_DEF = ToolDefinition(
    name="test_tool",
    description="A test tool",
    input_schema=SIMPLE_SCHEMA,
)


def _make_openai_response(*, content=None, tool_calls=None, input_tokens=100, output_tokens=50, finish_reason="tool_calls"):
    message = {}
    if content is not None:
        message["content"] = content
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{"message": message, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens},
        "model": "gpt-test",
    }


def test_provider_names_include_all_supported_providers():
    assert provider_names() == (
        "anthropic", "claude-code", "codex", "google", "openai", "openrouter",
    )


def test_registry_normalizes_and_reports_metadata():
    assert normalize_provider_name("OPENROUTER") == "openrouter"
    google = get_provider_spec("google")
    assert google.api_key_env == "GEMINI_API_KEY"


def test_model_qualification_helpers_handle_cross_provider_prefixes():
    # Direct SDKs don't want provider prefixes — qualify_model_name now strips them.
    assert qualify_model_name("openai", "gpt-4.1-mini") == "gpt-4.1-mini"
    assert qualify_model_name("openrouter", "openai/gpt-4.1-mini") == "gpt-4.1-mini"
    assert strip_provider_prefix("google", "gemini/gemini-2.0-flash") == "gemini-2.0-flash"


@pytest.mark.parametrize(
    ("provider_name", "env_var", "provider_type"),
    [
        ("anthropic", "ANTHROPIC_API_KEY", AnthropicProvider),
        ("openai", "OPENAI_API_KEY", OpenAIProvider),
        ("google", "GEMINI_API_KEY", GoogleProvider),
        ("openrouter", "OPENROUTER_API_KEY", OpenRouterProvider),
    ],
)
def test_create_provider_returns_expected_wrapper(monkeypatch, provider_name, env_var, provider_type):
    monkeypatch.setenv(env_var, "test-key")

    provider = create_provider(provider_name)

    assert isinstance(provider, provider_type)


def test_create_provider_rejects_unknown_name():
    with pytest.raises(ValueError, match="Unknown provider"):
        create_provider("bogus")


def test_create_runtime_wraps_provider_with_reservation_limiter(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    config = Config(root_path=tmp_path, provider="openai", model="gpt-4.1-mini")

    logging_provider, rate_limiter = create_runtime(config)
    try:
        assert isinstance(logging_provider, LoggingProvider)
        assert isinstance(logging_provider._provider, RateLimitedProvider)
        assert logging_provider.name == "openai"
        assert logging_provider._provider._rate_limiter is rate_limiter
        assert logging_provider._provider._provider._interaction_log_path == config.llm_interactions_log_path
    finally:
        asyncio.run(logging_provider.close())


def test_logging_provider_reports_length_stops_in_summary(capsys):
    class StubProvider:
        @property
        def name(self):
            return "openai"

        async def complete(self, messages, system, options):
            return CompletionResult(
                content=None,
                tool_calls=[],
                input_tokens=100,
                output_tokens=32,
                model="gpt-test",
                stop_reason="length",
            )

        async def close(self):
            return None

    provider = LoggingProvider(StubProvider(), verbose=True)

    asyncio.run(
        provider.complete(
            messages=[Message(role=MessageRole.USER, content="Test")],
            system="Return plain text.",
            options=CompletionOptions(
                model="gpt-4.1-mini",
                max_tokens=128,
                reservation_key="shadow.file",
            ),
        )
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[tokens]" in captured.err
    assert "[warn] stop_reason=length" in captured.err

    summary = provider.get_token_summary()
    assert "Warnings: 1 response(s) ended with stop_reason=length" in summary
    assert "shadow.file (model=gpt-test, max_tokens=128)" in summary


@pytest.fixture
def openai_provider(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    return OpenAIProvider()


def test_openai_provider_retries_invalid_tool_input(openai_provider):
    first_response = _make_openai_response(
        content=[{"type": "text", "text": "retry me"}],
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "test_tool", "arguments": '{"value": "bad"}'},
            }
        ],
    )
    second_response = _make_openai_response(
        content=[{"type": "output_text", "text": "fixed"}],
        tool_calls=[
            {
                "id": "call_2",
                "type": "function",
                "function": {"name": "test_tool", "arguments": '{"value": {"x": "ok"}}'},
            }
        ],
        input_tokens=120,
        output_tokens=60,
    )
    openai_provider._client.chat.completions.create = AsyncMock(side_effect=[first_response, second_response])

    result = asyncio.run(
        openai_provider.complete(
            messages=[Message(role=MessageRole.USER, content="Test")],
            system="Use the tool.",
            options=CompletionOptions(
                model="gpt-4.1-mini",
                tools=[TOOL_DEF],
                tool_choice={"type": "tool", "name": "test_tool"},
            ),
        )
    )

    assert openai_provider._client.chat.completions.create.call_count == 2
    first_call = openai_provider._client.chat.completions.create.call_args_list[0]
    assert first_call.kwargs["model"] == "gpt-4.1-mini"
    assert first_call.kwargs["tool_choice"] == {"type": "function", "function": {"name": "test_tool"}}

    retry_messages = openai_provider._client.chat.completions.create.call_args_list[1].kwargs["messages"]
    assert retry_messages[-2]["role"] == "assistant"
    assert retry_messages[-1]["role"] == "tool"
    assert retry_messages[-1]["tool_call_id"] == "call_1"
    assert "expected object" in retry_messages[-1]["content"]

    assert result.content == "fixed"
    assert result.tool_calls[0].input == {"value": {"x": "ok"}}
    assert result.input_tokens == 220
    assert result.output_tokens == 110


def test_openai_provider_retries_missing_required_tool_call(openai_provider):
    first_response = _make_openai_response(
        content=None,
        tool_calls=None,
        finish_reason="length",
    )
    second_response = _make_openai_response(
        tool_calls=[
            {
                "id": "call_2",
                "type": "function",
                "function": {"name": "test_tool", "arguments": '{"value": {"x": "ok"}}'},
            }
        ],
        input_tokens=120,
        output_tokens=60,
    )
    openai_provider._client.chat.completions.create = AsyncMock(
        side_effect=[first_response, second_response]
    )

    result = asyncio.run(
        openai_provider.complete(
            messages=[Message(role=MessageRole.USER, content="Test")],
            system="Use the tool.",
            options=CompletionOptions(
                model="gpt-4.1-mini",
                max_tokens=128,
                tools=[TOOL_DEF],
                tool_choice={"type": "tool", "name": "test_tool"},
            ),
        )
    )

    assert openai_provider._client.chat.completions.create.call_count == 2
    assert openai_provider._client.chat.completions.create.call_args_list[1].kwargs["max_tokens"] == 256
    retry_messages = openai_provider._client.chat.completions.create.call_args_list[1].kwargs["messages"]
    assert retry_messages[-1]["role"] == "user"
    assert "did not call the required tool `test_tool`" in retry_messages[-1]["content"]
    assert "output token limit" in retry_messages[-1]["content"]
    assert result.tool_calls[0].name == "test_tool"
    assert result.input_tokens == 220
    assert result.output_tokens == 110


def test_openai_provider_missing_required_tool_call_raises_after_three_attempts(openai_provider):
    no_tool_response = _make_openai_response(
        content=None,
        tool_calls=None,
        finish_reason="length",
    )
    openai_provider._client.chat.completions.create = AsyncMock(
        side_effect=[no_tool_response, no_tool_response, no_tool_response]
    )

    with pytest.raises(
        RequiredToolCallError,
        match="Required tool call 'test_tool' missing after 3 attempts",
    ):
        asyncio.run(
            openai_provider.complete(
                messages=[Message(role=MessageRole.USER, content="Test")],
                system="Use the tool.",
                options=CompletionOptions(
                    model="gpt-4.1-mini",
                    max_tokens=128,
                    tools=[TOOL_DEF],
                    tool_choice={"type": "tool", "name": "test_tool"},
                ),
            )
        )

    assert openai_provider._client.chat.completions.create.call_count == 3
    assert openai_provider._client.chat.completions.create.call_args_list[1].kwargs["max_tokens"] == 256
    assert openai_provider._client.chat.completions.create.call_args_list[2].kwargs["max_tokens"] == 256


def test_openai_provider_does_not_expand_retry_budget_without_length_stop(openai_provider):
    first_response = _make_openai_response(
        content="I forgot the tool",
        tool_calls=None,
        finish_reason="stop",
    )
    second_response = _make_openai_response(
        tool_calls=[
            {
                "id": "call_2",
                "type": "function",
                "function": {"name": "test_tool", "arguments": '{"value": {"x": "ok"}}'},
            }
        ],
        input_tokens=120,
        output_tokens=60,
    )
    openai_provider._client.chat.completions.create = AsyncMock(
        side_effect=[first_response, second_response]
    )

    asyncio.run(
        openai_provider.complete(
            messages=[Message(role=MessageRole.USER, content="Test")],
            system="Use the tool.",
            options=CompletionOptions(
                model="gpt-4.1-mini",
                max_tokens=128,
                tools=[TOOL_DEF],
                tool_choice={"type": "tool", "name": "test_tool"},
            ),
        )
    )

    assert openai_provider._client.chat.completions.create.call_count == 2
    assert openai_provider._client.chat.completions.create.call_args_list[1].kwargs["max_tokens"] == 128


def test_openai_provider_logs_each_attempt(tmp_path, openai_provider):
    log_path = tmp_path / ".osoji" / "logs" / "llm-interactions.jsonl"
    openai_provider.set_interaction_log_path(log_path)

    first_response = _make_openai_response(
        content=None,
        tool_calls=None,
        finish_reason="length",
    )
    second_response = _make_openai_response(
        tool_calls=[
            {
                "id": "call_2",
                "type": "function",
                "function": {"name": "test_tool", "arguments": '{"value": {"x": "ok"}}'},
            }
        ],
        input_tokens=120,
        output_tokens=60,
    )
    openai_provider._client.chat.completions.create = AsyncMock(
        side_effect=[first_response, second_response]
    )

    asyncio.run(
        openai_provider.complete(
            messages=[Message(role=MessageRole.USER, content="Test")],
            system="Use the tool.",
            options=CompletionOptions(
                model="gpt-4.1-mini",
                tools=[TOOL_DEF],
                tool_choice={"type": "tool", "name": "test_tool"},
            ),
        )
    )

    entries = [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(entries) == 2
    assert entries[0]["attempt"] == 1
    assert entries[0]["response"]["stop_reason"] == "length"
    assert entries[0]["response"]["tool_calls"] == []
    assert entries[1]["attempt"] == 2
    assert entries[1]["response"]["tool_calls"][0]["name"] == "test_tool"


def test_openai_provider_warns_for_unserializable_interaction(tmp_path, openai_provider, caplog):
    log = tmp_path / "interactions.jsonl"
    openai_provider.set_interaction_log_path(log)
    response = _make_openai_response(content="ok", finish_reason="stop")
    openai_provider._client.chat.completions.create = AsyncMock(return_value=response)
    tool = ToolDefinition("test_tool", "Test tool", {"type": "object", "default": object()})

    result = asyncio.run(
        openai_provider.complete(
            messages=[Message(role=MessageRole.USER, content="Test")],
            system=None,
            options=CompletionOptions(model="gpt-4.1-mini", tools=[tool]),
        )
    )

    assert result.content == "ok"
    assert log.read_text(encoding="utf-8") == ""
    assert any(
        record.levelname == "WARNING"
        and "Failed to write LLM interaction log" in record.message
        and "not JSON serializable" in record.message
        for record in caplog.records
    )


def test_openai_provider_forwards_explicit_temperature(openai_provider):
    response = _make_openai_response(content="ok", finish_reason="stop")
    openai_provider._client.chat.completions.create = AsyncMock(return_value=response)

    result = asyncio.run(
        openai_provider.complete(
            messages=[Message(role=MessageRole.USER, content="Test")],
            system="Return plain text.",
            options=CompletionOptions(
                model="gpt-4.1-mini",
                temperature=0.3,
                max_tokens=32,
            ),
        )
    )

    assert openai_provider._client.chat.completions.create.call_args.kwargs["temperature"] == 0.3
    assert result.content == "ok"


def test_default_options_omit_temperature(openai_provider):
    """CompletionOptions.temperature defaults to None, which must cause the
    provider to omit the temperature key entirely.  This is a regression guard:
    sending temperature=0.0 breaks models that reject explicit zero (e.g. gpt-5)
    and is unnecessary for structured tool-use outputs where the JSON schema
    already constrains the response.
    """
    response = _make_openai_response(content="ok", finish_reason="stop")
    openai_provider._client.chat.completions.create = AsyncMock(return_value=response)

    result = asyncio.run(
        openai_provider.complete(
            messages=[Message(role=MessageRole.USER, content="Test")],
            system="Return plain text.",
            options=CompletionOptions(
                model="gpt-4.1-mini",
                max_tokens=32,
            ),
        )
    )

    kwargs = openai_provider._client.chat.completions.create.call_args.kwargs
    assert "temperature" not in kwargs
    assert result.content == "ok"


def test_close_does_not_raise(openai_provider):
    """close() must not raise."""
    asyncio.run(openai_provider.close())
