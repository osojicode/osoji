"""Single-shot completions through the installed OpenAI Codex CLI."""

from __future__ import annotations

import json
from copy import deepcopy

from ._cli_base import (
    CLIProvider, CLIStream, check_windows_args, cli_error_text, cli_timeout,
    explicit_denial, isolated_workspace, resolve_cli, run_cli,
)
from .registry import strip_provider_prefix
from .types import CompletionOptions, CompletionResult, ToolDefinition

_DISABLED_FEATURES = """
apps browser_use browser_use_external browser_use_full_cdp_access computer_use goals
hooks image_generation in_app_browser multi_agent pets pets_creation plugins remote_plugin
shell_tool sleep_tool tool_suggest unified_exec view_image realtime_conversation
workspace_dependencies worktrees skill_mcp_dependency_install memories code_mode_host
collaboration_modes incremental_tools incremental_tools_legacy incremental_tools_legacy_gcp
model_catalog_in_context model_catalog_lookup in_app_chat in_app_local_automation
defer_async_user_messaging tool_call_mcp_elicitation steer
""".split()


def _strict_schema(schema: dict) -> dict:
    result = deepcopy(schema)
    result.pop("default", None)
    if result.get("type") == "object" or "properties" in result:
        required = result.get("required", [])
        properties = {}
        for name, child in result.get("properties", {}).items():
            converted = _strict_schema(child)
            if name not in required:
                converted = {"anyOf": [converted, {"type": "null"}]}
            properties[name] = converted
        result.update(
            additionalProperties=False, properties=properties, required=list(properties),
        )
    if isinstance(result.get("items"), dict):
        result["items"] = _strict_schema(result["items"])
    for keyword in ("anyOf", "oneOf", "allOf"):
        if keyword in result:
            result[keyword] = [_strict_schema(child) for child in result[keyword]]
    for keyword in ("$defs", "definitions"):
        if keyword in result:
            result[keyword] = {name: _strict_schema(child) for name, child in result[keyword].items()}
    return result


def _drop_optional_nulls(value: object, schema: dict) -> object:
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        return {
            name: _drop_optional_nulls(child, properties.get(name, {}))
            for name, child in value.items()
            if child is not None or name not in properties or name in required
        }
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [_drop_optional_nulls(child, schema["items"]) for child in value]
    return value


def _consume(stream: CLIStream, event: dict) -> None:
    kind = event["type"]
    if kind in ("error", "turn.failed"):
        stream.notices.append(cli_error_text(event.get("error") or event.get("message") or kind))
    elif kind == "turn.completed":
        stream.usage = event.get("usage") or {}
        stream.complete = True
    elif kind in ("item.started", "item.updated", "item.completed"):
        item = event["item"]
        name = item["type"]
        if name == "error":
            # Item-level errors are notices (the turn can still complete);
            # they only become diagnostics when the turn itself fails.
            stream.notices.append(cli_error_text(item.get("message") or item.get("error") or name))
        elif name == "agent_message":
            if kind == "item.completed":
                stream.answer = item["text"]
        elif name != "reasoning":
            status = "pending"
            if kind == "item.completed":
                status = "execution"
                if item.get("exit_code") is None and (
                    item.get("status") in ("declined", "denied")
                    or (item.get("status") == "failed" and explicit_denial(
                        item.get("error") or item.get("aggregated_output")
                    ))
                ):
                    status = "denied"
            stream.tool_event(item["id"], name, status)


class CodexProvider(CLIProvider):
    """Run completions through an installed, signed-in Codex CLI.

    Calls run with tools denied in an empty temporary directory. Usage counts
    against the ChatGPT plan's limits.
    """

    def __init__(self) -> None:
        self._binary = resolve_cli("codex", "OSOJI_CODEX_PATH")
        super().__init__()

    def _effective_system(self, system: str | None) -> str:
        return system or "Answer the user's request using only the supplied text."

    @property
    def name(self) -> str:
        return "codex"

    def _map_model(self, model: str) -> str:
        return strip_provider_prefix(self.name, model)

    async def _execute_and_parse(
        self, prompt: str, system: str | None, options: CompletionOptions,
        forced_tool: ToolDefinition | None,
    ) -> CompletionResult:
        model = self._map_model(options.model)
        timeout = cli_timeout()
        with isolated_workspace(self.name) as (job, workspace):
            instructions = job / "instructions.txt"
            instructions.write_text(
                self._effective_system(system), encoding="utf-8", newline="\n",
            )
            last = job / "last.txt"
            args = [
                self._binary, "exec", "--ignore-user-config", "--ignore-rules",
                "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only",
            ]
            for feature in _DISABLED_FEATURES:
                args.extend(["--disable", feature])
            args.extend(["-c", "web_search=disabled", "-c", f"model_instructions_file={instructions}"])
            if model:
                args.extend(["-m", model])
            args.append("--json")
            if forced_tool:
                schema = job / "schema.json"
                schema.write_text(json.dumps(_strict_schema(forced_tool.input_schema)), encoding="utf-8")
                args.extend(["--output-schema", str(schema)])
            args.extend(["-o", str(last), "-"])
            check_windows_args(args)
            exit_code, stdout, stderr = await run_cli(args, prompt, workspace, timeout, "Codex")
            stream = CLIStream(self.name)
            output_answer = last.read_text(encoding="utf-8") if last.is_file() else None
            stream.read(stdout, stderr, exit_code, _consume, output_answer=output_answer)
            if forced_tool:
                try:
                    stream.structured = _drop_optional_nulls(
                        json.loads(stream.answer), forced_tool.input_schema,
                    )
                except json.JSONDecodeError:
                    # Let the shared loop request the missing structured output.
                    pass
            return stream.result(model, forced_tool)
