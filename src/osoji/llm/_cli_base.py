"""Shared single-shot CLI transport and structured response validation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import tempfile
from abc import abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from ._interaction_log import LoggedProvider
from .errors import classify_permanent_error
from .types import (
    CLIToolExecutionError,
    CompletionOptions,
    CompletionResult,
    Message,
    MessageRole,
    ProviderPermanentError,
    RequiredToolCallError,
    SubscriptionCLIError,
    ToolCall,
    ToolDefinition,
    ToolSchemaValidationError,
)
from .validate import validate_tool_input

logger = logging.getLogger(__name__)

_MAX_TOOL_VALIDATION_ATTEMPTS = 3
_DEFAULT_LLM_TIMEOUT = 1200
# A subscription CLI inherits no credentials: not API keys (so a call cannot
# bill a key), and not tokens, secrets or credential files for any vendor or
# for osoji itself (so they are not handed to another program). Names are
# matched by what they denote, plus the few that fit no pattern. A provider
# may keep the variables its own CLI signs in with.
_CREDENTIAL_NAME = re.compile(
    r"(?:^|_)(?:API_?KEY|ACCESS_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?)(?:_|$)"
)
API_KEYS = frozenset({
    "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_IDENTITY_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN_FILE", "GOOGLE_APPLICATION_CREDENTIALS",
    "OSOJI_OPENAI_SUBJECT_TOKEN_FILE", "OSOJI_TOKEN", "CODEX_API_KEY",
})


def child_environment(keep: frozenset[str] | set[str] = frozenset()) -> dict[str, str]:
    """The environment for a CLI child: the parent's, minus credentials."""
    kept = {name.upper() for name in keep}
    return {
        key: value for key, value in os.environ.items()
        if key.upper() in kept
        or (key.upper() not in API_KEYS and not _CREDENTIAL_NAME.search(key.upper()))
    }


class CLIProvider(LoggedProvider):
    @abstractmethod
    def _map_model(self, model: str) -> str:
        """Return the model as passed to the CLI."""
        ...

    @abstractmethod
    async def _execute_and_parse(
        self, prompt: str, system: str | None, options: CompletionOptions,
        forced_tool: ToolDefinition | None,
    ) -> CompletionResult:
        ...

    async def complete(
        self,
        messages: list[Message],
        system: str | None,
        options: CompletionOptions,
    ) -> CompletionResult:
        prompt = self._serialize_messages(messages)
        forced_tool = self._get_forced_tool(options)

        if forced_tool:
            prompt = self._inject_tool_description(prompt, forced_tool)

        result = await self._complete_attempt(prompt, system, options, forced_tool, attempt=1)

        if forced_tool is None:
            return result

        # --- tool validation / retry loop ---
        total_input = result.input_tokens
        total_output = result.output_tokens
        attempts = 1

        while True:
            if not result.tool_calls:
                if attempts >= _MAX_TOOL_VALIDATION_ATTEMPTS:
                    raise RequiredToolCallError(
                        tool_name=forced_tool.name,
                        attempts=attempts,
                        stop_reason=result.stop_reason,
                    )
                prompt = self._append_missing_tool_feedback(prompt, forced_tool)
                result = await self._complete_attempt(
                    prompt, system, options, forced_tool, attempt=attempts + 1,
                )
                total_input += result.input_tokens
                total_output += result.output_tokens
                attempts += 1
                continue

            errors = self._validate_tool_calls(
                result.tool_calls, options,
            )
            if not errors:
                return CompletionResult(
                    content=result.content,
                    tool_calls=result.tool_calls,
                    input_tokens=total_input,
                    output_tokens=total_output,
                    model=result.model,
                    stop_reason=result.stop_reason,
                )

            if attempts >= _MAX_TOOL_VALIDATION_ATTEMPTS:
                raise ToolSchemaValidationError(
                    tool_errors=errors,
                    attempts=attempts,
                )

            prompt = self._append_validation_feedback(prompt, errors)
            result = await self._complete_attempt(
                prompt, system, options, forced_tool, attempt=attempts + 1,
            )
            total_input += result.input_tokens
            total_output += result.output_tokens
            attempts += 1

    async def _complete_attempt(
        self, prompt: str, system: str | None, options: CompletionOptions,
        forced_tool: ToolDefinition | None, *, attempt: int,
    ) -> CompletionResult:
        if self._interaction_log_path is None:
            return await self._execute_and_parse(prompt, system, options, forced_tool)

        messages = []
        effective_system = self._effective_system(system)
        if effective_system:
            messages.append({"role": "system", "content": effective_system})
        messages.append({"role": "user", "content": prompt})
        request = {
            "model": self._map_model(options.model),
            "messages": messages,
            "max_tokens": options.max_tokens,
            "temperature": options.temperature,
            "tools": [
                {"name": tool.name, "description": tool.description, "input_schema": tool.input_schema}
                for tool in options.tools
            ],
            "tool_choice": options.tool_choice,
        }
        try:
            result = await self._execute_and_parse(prompt, system, options, forced_tool)
        except (Exception, asyncio.CancelledError) as exc:
            # CLI exceptions can embed raw stdout, stderr, and arguments.
            # Persist only a summary made from structured diagnostic fields.
            message = f"{self.name} CLI attempt failed"
            error: dict[str, Any] = {"type": type(exc).__name__}
            source = exc
            if isinstance(exc, ProviderPermanentError) and isinstance(exc.__cause__, SubscriptionCLIError):
                source = exc.__cause__
            exit_code = getattr(source, "exit_code", None)
            if type(exit_code) is int:
                message += f" (exit code {exit_code})"
                error["exit_code"] = exit_code
            error["message"] = message
            if isinstance(exc, TimeoutError):
                timeout = getattr(exc, "timeout_seconds", None)
                if type(timeout) is int:
                    error["timeout_seconds"] = timeout
            permanent = classify_permanent_error(exc)
            if permanent is not None:
                error["reason"] = permanent.reason
            entry = self._interaction_header(attempt)
            entry.update(request=request, error=error)
            self._append_interaction(entry)
            raise

        entry = self._interaction_header(attempt)
        entry.update(request=request, response=self._interaction_response(result))
        self._append_interaction(entry)
        return result

    def _effective_system(self, system: str | None) -> str | None:
        return system

    async def close(self) -> None:
        pass

    # ------------------------------------------------------------------
    # Message serialization
    # ------------------------------------------------------------------

    def _serialize_messages(self, messages: list[Message]) -> str:
        if (
            len(messages) == 1
            and messages[0].role == MessageRole.USER
        ):
            return self._content_to_str(messages[0].content)

        parts: list[str] = []
        for msg in messages:
            label = {
                MessageRole.USER: "User",
                MessageRole.ASSISTANT: "Assistant",
                MessageRole.SYSTEM: "System",
            }.get(msg.role, str(msg.role))  # type: ignore[arg-type]
            parts.append(f"[{label}]\n{self._content_to_str(msg.content)}")
        return "\n\n".join(parts)

    @staticmethod
    def _content_to_str(content: str | list[dict[str, Any]]) -> str:
        if isinstance(content, str):
            return content
        text_parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type", "text") == "text":
                    text_parts.append(block.get("text", ""))
                else:
                    text_parts.append(json.dumps(block))
            else:
                text_parts.append(str(block))
        return "\n".join(text_parts)

    # ------------------------------------------------------------------
    # Tool helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _get_forced_tool(options: CompletionOptions) -> ToolDefinition | None:
        if not options.tool_choice:
            return None
        if options.tool_choice.get("type") != "tool":
            return None
        tool_name = options.tool_choice.get("name")
        if not tool_name:
            return None
        for tool in options.tools:
            if tool.name == tool_name:
                return tool
        return None

    @staticmethod
    def _inject_tool_description(prompt: str, tool: ToolDefinition) -> str:
        return (
            f"{prompt}\n\n"
            f"You must respond with structured data for the tool \"{tool.name}\".\n"
            f"Tool description: {tool.description}\n"
            f"Respond with JSON matching the schema. "
            f"Do not include any text outside the JSON."
        )

    @staticmethod
    def _append_missing_tool_feedback(
        prompt: str, tool: ToolDefinition,
    ) -> str:
        return (
            f"{prompt}\n\n"
            f"[System feedback]\n"
            f"Your previous response did not provide structured output "
            f"for the required tool \"{tool.name}\". "
            f"You MUST respond with valid JSON matching the schema."
        )

    @staticmethod
    def _append_validation_feedback(
        prompt: str, errors: dict[str, list[str]],
    ) -> str:
        lines = ["[System feedback]", "Schema validation errors in your previous response:"]
        for tool_name, tool_errors in sorted(errors.items()):
            for error in tool_errors:
                lines.append(f"- {tool_name}: {error}")
        lines.append("Please respond again with corrected values.")
        return f"{prompt}\n\n" + "\n".join(lines)

    def _validate_tool_calls(
        self,
        tool_calls: list[ToolCall],
        options: CompletionOptions,
    ) -> dict[str, list[str]]:
        schema_by_name = {tool.name: tool.input_schema for tool in options.tools}
        all_errors: dict[str, list[str]] = {}
        for tc in tool_calls:
            errors: list[str] = []
            schema = schema_by_name.get(tc.name)
            if schema:
                errors.extend(validate_tool_input(tc.input, schema))
            for validator in options.tool_input_validators:
                errors.extend(validator(tc.name, tc.input))
            if errors:
                all_errors[tc.name] = errors
        return all_errors

    # ------------------------------------------------------------------
    # CLI execution
    # ------------------------------------------------------------------

    def _neutral_cwd(self) -> str:
        """Give CLI sessions a working directory outside the calling project.

        Claude Code resolves auto-memory and project-level .claude/ settings
        from its working directory, even when --settings excludes CLAUDE.md.
        A dedicated empty temp directory keeps that context out of completions
        (osojicode/work#50). Claude Code runs with --tools "".
        """
        path = Path(tempfile.gettempdir()) / f"osoji-{self.name}-neutral"
        path.mkdir(parents=True, exist_ok=True)
        return str(path)


def cli_timeout() -> int:
    return int(os.environ.get("OSOJI_LLM_TIMEOUT", _DEFAULT_LLM_TIMEOUT))


def _kill_windows_descendants(pid: int) -> None:
    """Terminate descendants if Windows denies taskkill's process lookup."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("usage", wintypes.DWORD),
            ("pid", wintypes.DWORD), ("heap", ctypes.c_size_t),
            ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD), ("priority", wintypes.LONG),
            ("flags", wintypes.DWORD), ("executable", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32")
    snapshot = kernel.CreateToolhelp32Snapshot
    snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    snapshot.restype = wintypes.HANDLE
    first = kernel.Process32FirstW
    next_entry = kernel.Process32NextW
    first.argtypes = next_entry.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
    open_process = kernel.OpenProcess
    open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_process.restype = wintypes.HANDLE
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    process_snapshot = snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if process_snapshot in (None, ctypes.c_void_p(-1).value):
        return
    children: dict[int, list[int]] = {}
    try:
        entry = ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        found = first(process_snapshot, ctypes.byref(entry))
        while found:
            children.setdefault(entry.parent, []).append(entry.pid)
            found = next_entry(process_snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(process_snapshot)

    descendants = []
    pending = [pid]
    while pending:
        direct = children.pop(pending.pop(), [])
        descendants.extend(direct)
        pending.extend(direct)
    for child in reversed(descendants):
        process = open_process(0x0001, False, child)  # PROCESS_TERMINATE
        if process:
            try:
                kernel.TerminateProcess(process, 1)
            finally:
                kernel.CloseHandle(process)


async def _kill_tree(proc: asyncio.subprocess.Process, env: dict[str, str]) -> None:
    try:
        if os.name == "nt":
            root = Path(env.get("SystemRoot", r"C:\Windows"))
            killer = await asyncio.create_subprocess_exec(
                str(root / "System32" / "taskkill.exe"), "/PID", str(proc.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
            try:
                await asyncio.wait_for(killer.wait(), timeout=10)
            except TimeoutError:
                killer.kill()
                await killer.wait()
            if killer.returncode:
                _kill_windows_descendants(proc.pid)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        if os.name == "nt":
            _kill_windows_descendants(proc.pid)
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def run_cli(
    args: list[str], prompt: str, cwd: str | Path, timeout: int, display_name: str,
    *, keep_env: frozenset[str] | set[str] = frozenset(),
) -> tuple[int, str, str]:
    env = child_environment(keep_env)
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=str(cwd), env=env, start_new_session=os.name != "nt",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    communication = asyncio.create_task(proc.communicate(input=prompt.encode("utf-8")))
    try:
        stdout, stderr = await asyncio.wait_for(asyncio.shield(communication), timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        await _kill_tree(proc, env)
        await communication
        if isinstance(exc, asyncio.CancelledError):
            raise
        error = TimeoutError(
            f"{display_name} CLI timed out after {timeout}s. "
            "Set OSOJI_LLM_TIMEOUT to a higher value (e.g. 1800)."
        )
        setattr(error, "timeout_seconds", timeout)
        raise error from exc
    return proc.returncode, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")


def resolve_cli(executable: str, override: str) -> str:
    binary = os.environ.get(override) or shutil.which(executable)
    if not binary:
        raise RuntimeError(
            f"{executable} CLI not found. Install it and sign in, "
            f"or set {override} to the binary location."
        )
    return str(Path(binary).resolve())


def check_windows_args(args: list[str]) -> None:
    # A batch shim can reparse arguments even when launched with shell=False.
    if os.name != "nt" or Path(args[0]).suffix.lower() not in {".cmd", ".bat"}:
        return
    labels = {"-m": "model (-m)", "-c": "configuration (-c)",
              "--output-schema": "output schema (--output-schema)", "-o": "output file (-o)"}
    for index, arg in enumerate(args):
        if re.search(r'["&|<>^%!\r\n()]', arg):
            label = labels.get(args[index - 1], f"argument {index}") if index else "executable"
            raise ValueError(f"Unsafe shell metacharacter in {label}")



@contextmanager
def isolated_workspace(provider: str) -> Iterator[tuple[Path, Path]]:
    with tempfile.TemporaryDirectory(prefix=f"osoji-{provider}-") as directory:
        job = Path(directory).resolve()
        workspace = job / "work"
        workspace.mkdir()
        yield job, workspace


@dataclass
class CLIStream:
    provider: str
    answer: str | None = None
    structured: object = None
    usage: dict = field(default_factory=dict)
    complete: bool = False
    notices: list[str] = field(default_factory=list)
    pending: set[str | int] = field(default_factory=set)

    def tool_event(self, identifier: str | int, name: str, status: str) -> None:
        if status == "pending":
            self.pending.add(identifier)
        elif status == "denied":
            self.pending.discard(identifier)
            logger.debug("%s CLI denied tool %s", self.provider, name)
        else:
            raise CLIToolExecutionError(
                f"{self.provider} CLI reported possible execution of {name}; answer discarded"
            )

    def read(
        self, stdout: str, stderr: str, exit_code: int,
        consume: Callable[[CLIStream, dict], None],
        *, output_answer: str | None = None,
    ) -> None:
        malformed = False
        for line in stdout.splitlines():
            if not line.strip():
                continue
            try:
                consume(self, json.loads(line))
            except (AttributeError, KeyError, TypeError, ValueError):
                malformed = True

        if self.pending:
            raise CLIToolExecutionError(
                f"{self.provider} CLI did not confirm tool denial; answer discarded"
            )
        if output_answer is not None:
            self.answer = output_answer
        if exit_code or not self.complete or not isinstance(self.answer, str) or not self.answer.strip():
            diagnostics = [*self.notices, stderr.strip()]
            detail = "\n".join(filter(None, diagnostics)) or "no completed turn with a final answer"
            error = SubscriptionCLIError(self.provider, exit_code, detail)
            permanent = classify_permanent_error(error)
            if permanent:
                raise permanent from error
            raise error
        if malformed:
            raise RuntimeError(f"{self.provider} CLI returned a malformed or incomplete event stream")
        for notice in self.notices:
            logger.debug("%s CLI notice: %s", self.provider, notice)

    def result(self, model: str, tool: ToolDefinition | None) -> CompletionResult:
        calls = []
        if tool and isinstance(self.structured, dict):
            calls.append(ToolCall(f"cli_{uuid4().hex[:12]}", tool.name, self.structured))
        return CompletionResult(
            content=None if calls else self.answer,
            tool_calls=calls,
            input_tokens=self.usage.get("input_tokens", 0),
            output_tokens=self.usage.get("output_tokens", 0),
            model=model or self.provider,
            stop_reason="end_turn",
        )


def cli_error_text(value: object) -> str:
    if isinstance(value, dict):
        return str(value.get("message") or value)
    return str(value)


def explicit_denial(detail: object) -> bool:
    return bool(re.search(
        r"\b(?:denied|blocked|rejected) by (?:the )?(?:policy|hook|sandbox)\b",
        str(detail), re.IGNORECASE,
    ))

