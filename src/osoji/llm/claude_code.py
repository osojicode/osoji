"""LLM provider that uses the locally installed Claude Code CLI."""

from __future__ import annotations

import json
import logging
import os
import shutil
from typing import Any
from uuid import uuid4

from ._cli_base import CLIProvider, cli_timeout, run_cli
from .types import (
    CompletionOptions,
    CompletionResult,
    ToolCall,
    ToolDefinition,
)

logger = logging.getLogger(__name__)


class ClaudeCodeCLIError(RuntimeError):
    """Raised when the Claude Code CLI returns an error."""

    def __init__(
        self,
        *,
        exit_code: int,
        stderr: str,
        command: list[str],
    ) -> None:
        self.exit_code = exit_code
        self.stderr = stderr
        self.command = command
        super().__init__(
            f"Claude Code CLI exited with code {exit_code}: {stderr.strip()}"
        )


class ClaudeCodeProvider(CLIProvider):
    """LLM provider that routes requests through the Claude Code CLI.

    Uses ``claude -p`` in non-interactive mode with ``--json-schema`` for
    structured output.  This lets users leverage their Claude subscription
    quota instead of paying per-token API charges.
    """

    def __init__(self) -> None:
        resolved = os.environ.get("OSOJI_CLAUDE_PATH")
        if not resolved:
            resolved = shutil.which("claude")
        if not resolved:
            raise RuntimeError(
                "Claude Code CLI not found. Install it "
                "(https://docs.anthropic.com/en/docs/claude-code) "
                "or set OSOJI_CLAUDE_PATH to the binary location."
            )
        super().__init__()
        self._claude_path = resolved

    @property
    def name(self) -> str:
        return "claude-code"

    def _build_cli_args(
        self,
        system: str | None,
        options: CompletionOptions,
        forced_tool: ToolDefinition | None,
    ) -> list[str]:
        args = [
            self._claude_path,
            "-p",
            "--output-format", "json",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--settings", json.dumps({"claudeMdExcludes": ["**/*"]}),
            "--tools", "",
        ]

        if system:
            args.extend(["--system-prompt", system])

        model = self._map_model(options.model)
        if model:
            args.extend(["--model", model])

        if forced_tool:
            args.extend(["--json-schema", json.dumps(forced_tool.input_schema)])

        max_budget = os.environ.get("OSOJI_CLAUDE_CODE_MAX_BUDGET")
        if max_budget:
            args.extend(["--max-budget-usd", max_budget])

        return args

    @staticmethod
    def _map_model(model: str) -> str:
        stripped = model.strip()
        for prefix in ("anthropic/", "claude-code/"):
            if stripped.startswith(prefix):
                stripped = stripped[len(prefix):]
        return stripped

    async def _execute_cli(
        self,
        args: list[str],
        prompt: str,
    ) -> dict[str, Any]:
        exit_code, stdout_text, stderr_text = await run_cli(
            args, prompt, self._neutral_cwd(), cli_timeout(), "Claude Code",
            # Claude Code can be signed in through these; the API key is
            # still dropped so a call uses the subscription.
            keep_env={"ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"},
        )
        if exit_code != 0:
            # Claude Code with --output-format json may put error info in
            # stdout rather than stderr.  Extract it so callers see the real
            # error message instead of an empty string.
            error_detail = stderr_text
            if not error_detail.strip() and stdout_text.strip():
                try:
                    data = json.loads(stdout_text)
                    error_detail = data.get("result", stdout_text[:500])
                except json.JSONDecodeError:
                    error_detail = stdout_text[:500]
            raise ClaudeCodeCLIError(
                exit_code=exit_code,
                stderr=error_detail,
                command=args,
            )
        try:
            data = json.loads(stdout_text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Claude Code CLI returned invalid JSON: {exc}\n"
                f"Raw output: {stdout_text[:500]}"
            ) from exc

        if data.get("is_error"):
            raise ClaudeCodeCLIError(
                exit_code=1,
                stderr=data.get("result", "Unknown error"),
                command=args,
            )

        return data

    async def _execute_and_parse(
        self,
        prompt: str,
        system: str | None,
        options: CompletionOptions,
        forced_tool: ToolDefinition | None,
    ) -> CompletionResult:
        args = self._build_cli_args(system, options, forced_tool)
        data = await self._execute_cli(args, prompt)
        return self._parse_response(data, forced_tool)

    # ------------------------------------------------------------------
    # Response parsing
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_response(
        data: dict[str, Any],
        forced_tool: ToolDefinition | None,
    ) -> CompletionResult:
        input_tokens = 0
        output_tokens = 0
        model_name = ""
        for model, usage in (data.get("modelUsage") or {}).items():
            if isinstance(usage, dict):
                input_tokens += usage.get("inputTokens", 0)
                output_tokens += usage.get("outputTokens", 0)
            if not model_name:
                model_name = model

        structured_output = data.get("structured_output")
        content = data.get("result")

        tool_calls: list[ToolCall] = []
        if forced_tool and structured_output is not None:
            if not isinstance(structured_output, dict):
                logger.warning(
                    "Claude Code structured_output was %s, expected dict; using empty dict",
                    type(structured_output).__name__,
                )
            tool_input = structured_output if isinstance(structured_output, dict) else {}
            tool_calls.append(
                ToolCall(
                    id=f"cc_{uuid4().hex[:12]}",
                    name=forced_tool.name,
                    input=tool_input,
                )
            )

        return CompletionResult(
            content=content if not tool_calls else None,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            model=model_name or "claude-code",
            stop_reason="end_turn",
        )
