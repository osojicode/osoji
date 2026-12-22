"""Provider-aware token counting utilities."""

from __future__ import annotations

import json
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from anthropic import AsyncAnthropic

from ..config import ANTHROPIC_MODEL_MEDIUM, DEFAULT_PROVIDER
from .registry import normalize_provider_name, strip_provider_prefix
from .types import Message, MessageRole, ToolDefinition

# Bounds memory growth of the per-text count cache in long-lived counters;
# least-recently-used entries are evicted once the bound is reached.
_MAX_CACHE_ENTRIES = 10_000


class TokenCounter:
    """Token counter with Anthropic exact counting and offline fallback."""

    def __init__(
        self,
        *,
        provider: str = DEFAULT_PROVIDER,
        default_model: str | None = None,
    ) -> None:
        self._provider = normalize_provider_name(provider)
        self._default_model = default_model
        self._client: AsyncAnthropic | None = None
        self._keyless = False
        self._cache: OrderedDict[str, int] = OrderedDict()

    @property
    def label(self) -> str:
        if self._provider == DEFAULT_PROVIDER:
            return "Anthropic API"
        return "offline estimator"

    @property
    def cache_key_prefix(self) -> str:
        model = self._default_model or "unset"
        return f"{self._provider}:{model}:{self.label}"

    async def _get_client(self) -> AsyncAnthropic:
        if self._client is None:
            from .anthropic import _make_anthropic_client

            self._client, self._keyless = _make_anthropic_client()
        return self._client

    def _resolved_model(self, model: str | None) -> str:
        resolved = model or self._default_model
        if resolved:
            return resolved
        if self._provider == DEFAULT_PROVIDER:
            return ANTHROPIC_MODEL_MEDIUM
        raise RuntimeError(
            f"No token-counting model configured for provider '{self._provider}'."
        )

    async def count_tokens_async(
        self,
        messages: list[Message],
        system: str | None = None,
        model: str | None = None,
    ) -> int:
        resolved_model = self._resolved_model(model)
        if self._provider == DEFAULT_PROVIDER:
            return await self._count_with_anthropic(messages, system, resolved_model)
        return estimate_completion_input_tokens_offline(messages, system=system)

    async def _count_with_anthropic(
        self,
        messages: list[Message],
        system: str | None,
        model: str,
    ) -> int:
        client = await self._get_client()
        api_messages = [
            {
                "role": msg.role.value if isinstance(msg.role, MessageRole) else msg.role,
                "content": msg.content,
            }
            for msg in messages
        ]
        kwargs: dict[str, Any] = {
            "model": strip_provider_prefix(self._provider, model),
            "messages": api_messages,
        }
        if system:
            kwargs["system"] = system

        from anthropic import AnthropicError

        from .anthropic import _is_anthropic_credential_error
        from .errors import keyless_auth_error

        try:
            response = await client.messages.count_tokens(**kwargs)
        except AnthropicError as exc:
            if self._keyless and _is_anthropic_credential_error(exc):
                raise keyless_auth_error(self._provider, exc) from None
            raise
        return int(response.input_tokens)

    async def count_text_async(self, text: str) -> int:
        """Count tokens for a single text, memoized in a bounded LRU cache.

        The cache holds at most ``_MAX_CACHE_ENTRIES`` entries; the least
        recently used entry is evicted when the bound is exceeded.
        """
        resolved_model = self._resolved_model(None)
        cache_key = f"{self.cache_key_prefix}:{resolved_model}:{hash(text)}"
        if cache_key in self._cache:
            self._cache.move_to_end(cache_key)
            return self._cache[cache_key]

        messages = [Message(role=MessageRole.USER, content=text)]
        count = await self.count_tokens_async(messages, model=resolved_model)

        self._cache[cache_key] = count
        if len(self._cache) > _MAX_CACHE_ENTRIES:
            self._cache.popitem(last=False)

        return count

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None


def estimate_tokens_offline(text: str) -> int:
    """Estimate tokens without provider-specific counting."""
    return len(text) // 4


def estimate_completion_input_tokens_offline(
    messages: list[Message],
    *,
    system: str | None = None,
    tools: list[ToolDefinition] | None = None,
    tool_choice: dict[str, str] | None = None,
) -> int:
    """Estimate completion input size using the request payload shape."""
    payload: dict[str, Any] = {
        "system": system,
        "messages": [
            {
                "role": (
                    message.role.value
                    if isinstance(message.role, MessageRole)
                    else str(message.role)
                ),
                "content": message.content,
            }
            for message in messages
        ],
    }

    if tools:
        payload["tools"] = [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in tools
        ]
    if tool_choice:
        payload["tool_choice"] = tool_choice

    return estimate_tokens_offline(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    )
