"""LLM provider wrapper that enforces proactive rate limiting."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from ..rate_limiter import RateLimiter
from .base import LLMProvider
from .errors import ProviderCircuitBreaker, classify_permanent_error
from .tokens import TokenCounter, estimate_tokens_offline
from .types import (
    CompletionOptions, CompletionResult, Message, ProviderPermanentError,
    RateLimitMetadata, SubscriptionCLIError,
)

_MAX_RATE_LIMIT_RETRIES = 3


def _parse_header_int(headers: dict[str, str], key: str) -> int | None:
    """Parse an integer from a response header, returning None on failure."""
    value = headers.get(key)
    if value is None:
        return None
    try:
        parsed = int(value)
        return parsed if parsed > 0 else None
    except (ValueError, TypeError):
        return None


class RateLimitedProvider(LLMProvider):
    """Wrap an LLM provider with proactive RPM/TPM reservation tracking."""

    def __init__(
        self,
        provider: LLMProvider,
        rate_limiter: RateLimiter,
        *,
        token_counter: TokenCounter | None = None,
        circuit_breaker: ProviderCircuitBreaker | None = None,
    ) -> None:
        self._provider = provider
        self._rate_limiter = rate_limiter
        self._token_counter = token_counter
        # Optional shared latch: once a permanent (billing/auth) error is seen,
        # every subsequent call short-circuits instead of issuing a doomed
        # request. None outside the multi-phase audit (create_runtime supplies
        # one only when the orchestrator attached it to config).
        self._circuit_breaker = circuit_breaker

    @property
    def name(self) -> str:
        return self._provider.name

    def _effective_max_tokens(self, options: CompletionOptions) -> int:
        """Mirror the output clamp the wrapped provider applies to the request,
        so the reservation matches what will actually be sent."""
        planned = getattr(type(self._provider), "planned_max_tokens", None)
        if callable(planned):
            return planned(self._provider, options)
        cap = getattr(self._provider, "max_output_tokens", None)
        if cap is None:
            return options.max_tokens
        return min(options.max_tokens, cap)

    async def complete(
        self,
        messages: list[Message],
        system: str | None,
        options: CompletionOptions,
    ) -> CompletionResult:
        reservation_key = options.reservation_key or "default"
        retry_count = 0

        while True:
            # Circuit open: fail before reserving budget or making another request.
            if self._circuit_breaker is not None and self._circuit_breaker.tripped:
                raise self._circuit_breaker.error
            try:
                estimated_input_tokens = await self._estimate_input_tokens(messages, system, options)
            except ProviderPermanentError as exc:
                if self._circuit_breaker is not None:
                    self._circuit_breaker.trip(exc)
                raise
            reserved_input_tokens = (
                math.ceil(estimated_input_tokens * self._rate_limiter.input_safety_multiplier)
                if estimated_input_tokens > 0
                else 0
            )
            ticket = await self._rate_limiter.acquire(
                reservation_key=reservation_key,
                estimated_input_tokens=reserved_input_tokens,
                reserved_output_tokens=options.reserved_output_tokens,
                max_output_tokens=self._effective_max_tokens(options),
            )

            try:
                # A concurrent request can trip the breaker while this one waits for a ticket.
                if self._circuit_breaker is not None and self._circuit_breaker.tripped:
                    raise self._circuit_breaker.error
                result = await self._provider.complete(messages, system, options)
            except Exception as exc:
                if not self._is_retryable_error(exc):
                    await self._rate_limiter.finalize_failure(ticket, is_rate_limit=False)
                    # Billing/auth-class failures are permanent: raise the typed
                    # error and trip the shared breaker so the rest of the run
                    # short-circuits rather than retrying identically-doomed calls.
                    permanent = classify_permanent_error(exc)
                    if permanent is not None:
                        if self._circuit_breaker is not None:
                            self._circuit_breaker.trip(permanent)
                        if permanent is exc:
                            raise
                        raise permanent from exc
                    raise
                retry_after = self._extract_retry_after(exc) or min(30.0, float(2 ** retry_count))
                await self._rate_limiter.finalize_failure(
                    ticket,
                    is_rate_limit=True,
                    retry_after=retry_after,
                )
                if retry_count >= _MAX_RATE_LIMIT_RETRIES:
                    if isinstance(exc, SubscriptionCLIError) and exc.is_rate_limit:
                        permanent = ProviderPermanentError(
                            f"{exc.provider} CLI rate-limit retries exhausted: {exc}",
                            provider=exc.provider,
                            reason="billing",
                        )
                        if self._circuit_breaker is not None:
                            self._circuit_breaker.trip(permanent)
                        raise permanent from exc
                    raise
                retry_count += 1
                continue

            stats = await self._rate_limiter.finalize_success(
                ticket,
                actual_input_tokens=result.input_tokens,
                actual_output_tokens=result.output_tokens,
            )
            result.rate_limit = RateLimitMetadata(
                reservation_key=reservation_key,
                reserved_input_tokens=ticket.reserved_input_tokens,
                reserved_output_tokens=ticket.reserved_output_tokens,
                actual_input_tokens=result.input_tokens,
                actual_output_tokens=result.output_tokens,
                retry_count=retry_count,
                input_headroom_pct=stats.input_headroom_pct,
                output_headroom_pct=stats.output_headroom_pct,
            )
            if not self._rate_limiter._auto_tuned and result.response_headers:
                await self._auto_tune_from_headers(result.response_headers)
            return result

    async def close(self) -> None:
        await self._provider.close()
        if self._token_counter is not None:
            await self._token_counter.close()

    def get_rate_limit_summary(self) -> str:
        return self._rate_limiter.get_summary()

    async def _auto_tune_from_headers(self, headers: dict[str, str]) -> None:
        """Extract rate limit capacity from response headers and tune upward."""
        rpm = _parse_header_int(headers, "anthropic-ratelimit-requests-limit")
        if rpm is None:
            rpm = _parse_header_int(headers, "x-ratelimit-limit-requests")

        tpm = _parse_header_int(headers, "anthropic-ratelimit-tokens-limit")
        if tpm is None:
            tpm = _parse_header_int(headers, "x-ratelimit-limit-tokens")

        if rpm is None and tpm is None:
            return

        await self._rate_limiter.update_limits(
            requests_per_minute=rpm,
            input_tokens_per_minute=tpm,
        )

    async def _estimate_input_tokens(
        self,
        messages: list[Message],
        system: str | None,
        options: CompletionOptions,
    ) -> int:
        if options.estimated_input_tokens is not None:
            return max(0, options.estimated_input_tokens)

        if self._token_counter is not None:
            try:
                return max(
                    0,
                    await self._token_counter.count_tokens_async(
                        messages,
                        system=system,
                        model=options.model,
                    ),
                )
            except ProviderPermanentError:
                raise
            except Exception:
                pass

        parts: list[str] = []
        if system:
            parts.append(system)

        for message in messages:
            parts.append(str(message.role.value))
            if isinstance(message.content, str):
                parts.append(message.content)
            else:
                parts.append(str(message.content))

        if options.tools:
            parts.extend(tool.name for tool in options.tools)
            parts.extend(tool.description for tool in options.tools)
            parts.extend(str(tool.input_schema) for tool in options.tools)

        if options.tool_choice:
            parts.append(str(options.tool_choice))

        return estimate_tokens_offline("\n".join(parts))

    def _is_retryable_error(self, exc: BaseException) -> bool:
        if isinstance(exc, SubscriptionCLIError):
            return exc.retryable

        # Anthropic SDK errors
        try:
            import anthropic as _a
            if isinstance(exc, (_a.RateLimitError, _a.APIConnectionError, _a.InternalServerError)):
                return True
            if isinstance(exc, _a.APIStatusError) and exc.status_code in {500, 502, 503, 504, 529}:
                return True
        except ImportError:
            pass

        # OpenAI SDK errors (also covers OpenRouter)
        try:
            import openai as _o
            if isinstance(exc, (_o.RateLimitError, _o.APIConnectionError, _o.InternalServerError)):
                return True
            if isinstance(exc, _o.APIStatusError) and exc.status_code in {500, 502, 503, 504, 529}:
                return True
        except ImportError:
            pass

        # google-genai reports status in APIError.code.
        try:
            from google.genai import errors as _g
            if isinstance(exc, _g.APIError) and exc.code in {429, 500, 502, 503, 504}:
                return True
        except ImportError:
            pass

        return False

    def _extract_retry_after(self, exc: BaseException) -> float | None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
        if headers is None:
            return None

        retry_after_ms = headers.get("retry-after-ms")
        if retry_after_ms:
            try:
                return max(0.0, float(retry_after_ms) / 1000.0)
            except ValueError:
                pass

        retry_after = headers.get("retry-after")
        if retry_after:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                try:
                    retry_time = parsedate_to_datetime(retry_after)
                except (TypeError, ValueError):
                    return None
                if retry_time.tzinfo is None:
                    retry_time = retry_time.replace(tzinfo=timezone.utc)
                return max(0.0, (retry_time - datetime.now(timezone.utc)).total_seconds())

        return None

    def _status_code(self, exc: BaseException) -> int | None:
        status_code = getattr(exc, "status_code", None)
        if isinstance(status_code, int):
            return status_code
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            return status_code
        return None
