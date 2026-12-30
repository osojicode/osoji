"""Shared JSONL interaction logging for SDK and subscription providers."""

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import LLMProvider
from .types import CompletionResult

logger = logging.getLogger(__name__)


class LoggedProvider(LLMProvider):
    def __init__(self) -> None:
        self._interaction_log_path: Path | None = None
        self._interaction_log_sequence = 0
        env_log_path = os.environ.get("OSOJI_LLM_LOG_PATH")
        if env_log_path:
            self.set_interaction_log_path(env_log_path)

    def set_interaction_log_path(self, path: str | os.PathLike[str] | None) -> None:
        """Enable JSONL logging for each provider interaction."""
        if not path:
            self._interaction_log_path = None
            return
        resolved = Path(path)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        self._interaction_log_path = resolved

    def _interaction_header(self, attempt: int) -> dict[str, Any]:
        self._interaction_log_sequence += 1
        return {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sequence": self._interaction_log_sequence,
            "provider": self.name,
            "attempt": attempt,
        }

    @staticmethod
    def _interaction_response(result: CompletionResult) -> dict[str, Any]:
        return {
            "content": result.content,
            "tool_calls": [
                {"id": tc.id, "name": tc.name, "input": tc.input}
                for tc in result.tool_calls
            ],
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "model": result.model,
            "stop_reason": result.stop_reason,
        }

    def _append_interaction(self, entry: dict[str, Any]) -> None:
        if self._interaction_log_path is None:
            return
        try:
            self._interaction_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._interaction_log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except (OSError, TypeError, ValueError) as exc:
            logger.warning(
                "Failed to write LLM interaction log to %s: %s",
                self._interaction_log_path,
                exc,
            )
