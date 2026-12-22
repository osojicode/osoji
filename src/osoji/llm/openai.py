"""OpenAI provider using the openai SDK directly."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import openai
from openai.auth import SubjectTokenProvider, WorkloadIdentity

from ._provider_base import DirectProvider, _ParsedResponse
from .errors import keyless_auth_error
from .registry import get_provider_spec
from .types import CompletionOptions, Message, MessageRole


def openai_identity_settings() -> tuple[str, str, Path] | None:
    identity_provider = os.environ.get("OSOJI_OPENAI_IDENTITY_PROVIDER_ID")
    service_account = os.environ.get("OSOJI_OPENAI_SERVICE_ACCOUNT_ID")
    token_file = os.environ.get("OSOJI_OPENAI_SUBJECT_TOKEN_FILE")
    if identity_provider and service_account and token_file and Path(token_file).is_file():
        return identity_provider, service_account, Path(token_file)
    return None


def _subject_token_provider(token_file: Path) -> SubjectTokenProvider:
    def get_token() -> str:
        try:
            token = token_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as exc:
            raise openai.OpenAIError("Could not read the workload identity JWT") from exc
        if not token:
            raise openai.OpenAIError("The workload identity JWT file is empty")
        return token

    return SubjectTokenProvider(token_type="jwt", get_token=get_token)


class OpenAIProvider(DirectProvider):
    """OpenAI provider using the openai SDK."""

    _PROVIDER_NAME = "openai"

    def __init__(self) -> None:
        super().__init__()
        spec = get_provider_spec(self._PROVIDER_NAME)
        api_key = os.environ.get(spec.api_key_env)
        self._keyless = not api_key and bool(spec.keyless_setup)
        if api_key:
            self._client = self._make_client(api_key)
        elif self._keyless:
            settings = openai_identity_settings()
            if settings is None:
                raise RuntimeError(spec.credential_error())
            identity_provider, service_account, token_file = settings
            identity = WorkloadIdentity(
                identity_provider_id=identity_provider,
                service_account_id=service_account,
                provider=_subject_token_provider(token_file),
            )
            self._client = openai.AsyncOpenAI(workload_identity=identity)
        else:
            raise RuntimeError(
                f"{spec.api_key_env} environment variable is not set. "
                f"Please set it to your {spec.display_name} API key."
            )

    def _make_client(self, api_key: str) -> openai.AsyncOpenAI:
        return openai.AsyncOpenAI(api_key=api_key)

    @property
    def name(self) -> str:
        return self._PROVIDER_NAME

    async def _call_api(self, **kwargs: Any) -> Any:
        try:
            return await self._client.chat.completions.create(**kwargs)
        except openai.OpenAIError as exc:
            # SubjectTokenProviderError is only exported through its public base.
            if self._keyless and (
                isinstance(exc, openai.AuthenticationError)
                or not isinstance(exc, openai.APIError)
            ):
                raise keyless_auth_error(self.name, exc) from None
            raise

    def _build_request_kwargs(
        self,
        messages: list[Message],
        system: str | None,
        options: CompletionOptions,
    ) -> dict[str, Any]:
        api_messages: list[dict[str, Any]] = []
        if system:
            api_messages.append({"role": "system", "content": system})
        for msg in messages:
            role = msg.role.value if isinstance(msg.role, MessageRole) else str(msg.role)
            api_messages.append({"role": role, "content": msg.content})

        kwargs: dict[str, Any] = {
            "model": options.model,
            "messages": api_messages,
            "max_tokens": options.max_tokens,
        }
        if options.temperature is not None:
            kwargs["temperature"] = options.temperature
        if options.tools:
            kwargs["tools"] = self._convert_tools_openai(options.tools)
        if options.tool_choice:
            kwargs["tool_choice"] = self._convert_tool_choice_openai(options.tool_choice)
        kwargs["timeout"] = self.llm_timeout
        return kwargs

    def _parse_sdk_response(self, response: Any) -> _ParsedResponse:
        return self._parse_openai_response(response)

    async def close(self) -> None:
        await self._client.close()
