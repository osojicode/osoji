"""Tests for the benchmark row labeler (bench Phase 0.1, wiki specs/0005).

An LLM reader labels each mined row: partition (was the parent text wrong?),
domain (what its truth depends on, decisions/0029), kind (the PR #643
taxonomy) and claim shape (what the claim asserts: path, script, symbol,
behaviour, ...). The labeler is resumable and records one label per reader
so a panel can be built from repeated runs.
"""

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "src"))

from bench.label import (  # noqa: E402
    CLAIM_SHAPES,
    DOMAINS,
    KINDS,
    LABEL_TOOL,
    LABEL_VERSION,
    PARTITIONS,
    SYSTEM_PROMPT,
    build_messages,
    label_rows,
    validate_label,
)
from osoji.config import Config  # noqa: E402
from osoji.llm.types import CompletionResult, ToolCall  # noqa: E402
from osoji.llm.validate import validate_tool_input  # noqa: E402


def _row(n: int = 1) -> dict:
    return {
        "row_id": f"fixture:abc123def0:{n}", "repo": "fixture", "commit": "abc123def0" + "0" * 30,
        "parent": "1" * 40, "commit_date": "2026-01-01T00:00:00Z", "subject": "fix README port",
        "path": "README.md", "renamed_to": None, "old_start": 3, "old_len": 1,
        "new_start": 3, "new_len": 1, "hunk_count": 1, "hunk_seqs": [1], "old_starts": [3],
        "minus_text": ["Run `python app.py --port 8000`."],
        "plus_text": ["Run `python app.py --port 8080`."],
        "context_before": ["# App", ""], "context_after": ["", "See docs/guide.md."],
        "minus_lines": 1, "plus_lines": 1, "labels": None,
    }


_GOOD = {
    "partition": "correction", "domain": "checkout", "kind": "false_statement",
    "claim_shape": "value", "claim": "The README says the default port is 8000; it is 8080.",
    "evidence_path": "src/app.py", "reasoning": "default changed", "confidence": 0.9,
}


class FakeProvider:
    def __init__(self, inputs=None, error=None):
        self.calls = 0
        self._inputs = list(inputs or [])
        self._error = error

    async def complete(self, messages, system, options):
        self.calls += 1
        if self._error is not None:
            raise self._error
        data = self._inputs.pop(0) if self._inputs else dict(_GOOD)
        return CompletionResult(
            content=None,
            tool_calls=[ToolCall(id=f"t{self.calls}", name=LABEL_TOOL.name, input=data)],
            input_tokens=50, output_tokens=20, model="test", stop_reason="tool_use",
        )

    async def close(self):
        pass


class TestTaxonomy:
    def test_every_closed_set_has_an_other_outlet(self):
        for values in (PARTITIONS, DOMAINS, KINDS, CLAIM_SHAPES):
            assert "other" in values

    def test_domains_kinds_and_version_constants(self):
        assert set(DOMAINS) == {"document", "checkout", "workspace", "world", "runtime", "other"}
        assert "deprecated_form" in KINDS
        assert LABEL_VERSION == "1.2"

    def test_tool_schema_enumerates_the_taxonomy(self):
        props = LABEL_TOOL.input_schema["properties"]
        assert props["partition"]["enum"] == list(PARTITIONS)
        assert props["domain"]["enum"] == list(DOMAINS) + ["none"]
        assert props["kind"]["enum"] == list(KINDS)
        assert props["claim_shape"]["enum"] == list(CLAIM_SHAPES)
        assert props["needs_tree_check"]["type"] == "boolean"
        assert "needs_tree_check" not in LABEL_TOOL.input_schema["required"]
        assert set(LABEL_TOOL.input_schema["required"]) >= {"partition", "claim", "claim_shape"}

    def test_tool_validator_accepts_optional_boolean_needs_tree_check(self):
        assert validate_tool_input(_GOOD, LABEL_TOOL.input_schema) == []
        assert validate_tool_input({**_GOOD, "needs_tree_check": True}, LABEL_TOOL.input_schema) == []
        assert validate_tool_input({**_GOOD, "needs_tree_check": False}, LABEL_TOOL.input_schema) == []
        assert validate_tool_input({**_GOOD, "needs_tree_check": None}, LABEL_TOOL.input_schema) != []


class TestBuildMessages:
    def test_user_message_carries_diff_and_context(self):
        system, user = build_messages(_row())
        assert "README.md" in user and "fix README port" in user
        assert "-Run `python app.py --port 8000`." in user
        assert "+Run `python app.py --port 8080`." in user
        assert "See docs/guide.md." in user
        assert "3" in user  # old-side line number

    def test_system_states_principles_not_catalogs(self):
        system, _ = build_messages(_row())
        assert "checkout" in system and "world" in system and "runtime" in system
        assert "correction" in system and "restructure" in system
        assert "claim_shape" in system or "claim shape" in system

    @pytest.fixture
    def sections(self):
        sections = dict(re.findall(r"^## (\w+)[^\n]*\n(.*?)(?=^## |\Z)", SYSTEM_PROMPT, re.M | re.S))
        sections["claim_shape"], _, instructions = sections["claim_shape"].partition("\n\n")
        sections["needs_tree_check"], _, sections["output"] = instructions.rpartition("\n\n")
        return sections

    def test_prompt_defines_every_entry_in_its_own_section(self, sections):
        for name, values in (("partition", PARTITIONS), ("domain", (*DOMAINS, "none")),
                             ("kind", KINDS), ("claim_shape", CLAIM_SHAPES)):
            if name in ("kind", "claim_shape"):
                entries = dict(re.findall(r"(?:^|, )(\w+) \(([^)]+)\)", sections[name]))
                assert sections[name].rstrip().endswith(", other.")
                values = [value for value in values if value != "other"]
            else:
                entries = dict(re.findall(r"^- (\w+)(?: —|:) (\S.+)$", sections[name], re.M))
            for value in values:
                assert len(entries.get(value, "").split()) >= 3, (name, value)
            if name == "domain":
                assert "review" in entries["other"] and "reasoning" in entries["other"]

    def test_tree_check_requires_lookup_reasoning(self, sections):
        body = sections["needs_tree_check"]
        assert "needs_tree_check" in body and "true" in body and "false" in body
        assert "reasoning" in body and re.search(r"look(?:ed)? up|verify|check which", body)

    def test_prompt_and_tool_allow_unverified_claims(self, sections):
        for text in (sections["output"], LABEL_TOOL.input_schema["properties"]["claim"]["description"]):
            assert "needs_tree_check" in text and "unverified" in text and "fix" in text


class TestValidateLabel:
    def test_unknown_enum_values_route_to_other(self):
        data = {**_GOOD, "kind": "weird_kind", "claim_shape": "??", "partition": "novel"}
        label = validate_label(data)
        assert label["kind"] == "other"
        assert label["claim_shape"] == "other"
        assert label["partition"] == "other"

    def test_unknown_domain_becomes_none(self):
        assert validate_label({**_GOOD, "domain": "elsewhere"})["domain"] is None

    def test_other_domain_is_distinct_from_no_claim(self):
        data = {**_GOOD, "domain": "other"}
        assert validate_tool_input(data, LABEL_TOOL.input_schema) == []
        assert validate_label(data)["domain"] == "other"
        assert validate_label({**_GOOD, "domain": "none"})["domain"] is None

    def test_missing_claim_is_rejected(self):
        with pytest.raises(ValueError):
            validate_label({k: v for k, v in _GOOD.items() if k != "claim"})

    def test_confidence_is_clamped(self):
        assert validate_label({**_GOOD, "confidence": 7})["confidence"] == 1.0

    def test_accepts_new_domains_and_deprecated_form_kind(self):
        assert validate_label({**_GOOD, "domain": "document"})["domain"] == "document"
        assert validate_label({**_GOOD, "domain": "workspace"})["domain"] == "workspace"
        assert validate_label({**_GOOD, "kind": "deprecated_form"})["kind"] == "deprecated_form"

    def test_needs_tree_check_defaults_false_and_preserves_boolean(self):
        assert validate_label(_GOOD)["needs_tree_check"] is False
        assert validate_label({**_GOOD, "needs_tree_check": True})["needs_tree_check"] is True
        assert validate_label({**_GOOD, "needs_tree_check": False})["needs_tree_check"] is False

    @pytest.mark.parametrize("value", ["true", "false", "yes", [False], 1, 2, None])
    def test_non_boolean_tree_check_defaults_to_false(self, value):
        assert validate_label({**_GOOD, "needs_tree_check": value})["needs_tree_check"] is False

    def test_flagged_label_survives_empty_reasoning(self):
        label = validate_label({**_GOOD, "needs_tree_check": True, "reasoning": ""})
        assert label["needs_tree_check"] is True


class TestLabelRows:
    def test_writes_labels_per_reader_and_resumes(self, temp_dir):
        config = Config(root_path=temp_dir, respect_gitignore=False, quiet=True)
        out = temp_dir / "rows.labeled.jsonl"
        rows = [_row(1), _row(2)]
        provider = FakeProvider()

        summary = asyncio.run(label_rows(rows, provider, config, model="m", reader="r1", out_path=out))

        assert provider.calls == 2
        assert summary["labeled"] == 2 and summary["failed"] == 0
        written = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
        assert [w["row_id"] for w in written] == [r["row_id"] for r in rows]
        assert written[0]["labels"]["r1"]["kind"] == "false_statement"
        assert written[0]["labels"]["r1"]["model"] == "m"

        erroring = FakeProvider(error=RuntimeError("must not be called"))
        summary2 = asyncio.run(label_rows(rows, erroring, config, model="m", reader="r1", out_path=out))
        assert erroring.calls == 0
        assert summary2["skipped"] == 2

    def test_second_reader_adds_a_label_without_clobbering(self, temp_dir):
        config = Config(root_path=temp_dir, respect_gitignore=False, quiet=True)
        out = temp_dir / "rows.labeled.jsonl"
        rows = [_row(1)]
        asyncio.run(label_rows(rows, FakeProvider(), config, model="m", reader="r1", out_path=out))
        asyncio.run(label_rows(rows, FakeProvider([{**_GOOD, "kind": "wrong_count"}]), config,
                               model="m2", reader="r2", out_path=out))

        (written,) = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
        assert set(written["labels"]) == {"r1", "r2"}
        assert written["labels"]["r2"]["kind"] == "wrong_count"

    def test_partial_batch_keeps_rows_outside_the_batch(self, temp_dir):
        """--limit or a subset re-run must never drop rows already in the file."""
        config = Config(root_path=temp_dir, respect_gitignore=False, quiet=True)
        out = temp_dir / "rows.labeled.jsonl"
        asyncio.run(label_rows([_row(1), _row(2), _row(3)], FakeProvider(), config,
                               model="m", reader="r1", out_path=out))

        asyncio.run(label_rows([_row(2)], FakeProvider(), config, model="m2", reader="r2", out_path=out))

        written = {w["row_id"]: w for w in (json.loads(l) for l in out.read_text(encoding="utf-8").splitlines())}
        assert list(written) == [_row(i)["row_id"] for i in (1, 2, 3)]
        assert set(written[_row(1)["row_id"]]["labels"]) == {"r1"}
        assert set(written[_row(2)["row_id"]]["labels"]) == {"r1", "r2"}
        assert set(written[_row(3)["row_id"]]["labels"]) == {"r1"}

    def test_failure_is_recorded_and_does_not_stop_the_batch(self, temp_dir):
        config = Config(root_path=temp_dir, respect_gitignore=False, quiet=True)
        out = temp_dir / "rows.labeled.jsonl"
        rows = [_row(1), _row(2)]
        provider = FakeProvider(inputs=[{"partition": "correction"}, dict(_GOOD)])  # first lacks claim

        summary = asyncio.run(label_rows(rows, provider, config, model="m", reader="r1", out_path=out))

        assert summary["failed"] == 1 and summary["labeled"] == 1
        written = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
        assert written[0]["labels"] is None or "r1" not in (written[0]["labels"] or {})
        assert written[1]["labels"]["r1"]["kind"] == "false_statement"

    def test_records_label_version_and_tolerates_unversioned_existing_labels(self, temp_dir):
        config = Config(root_path=temp_dir, respect_gitignore=False, quiet=True)
        out = temp_dir / "rows.labeled.jsonl"
        legacy_row = _row(1)
        legacy_row["labels"] = {
            "legacy": {
                "partition": "correction", "domain": "checkout", "kind": "false_statement",
                "claim_shape": "value", "claim": "c", "evidence_path": None,
                "reasoning": "r", "confidence": 0.8, "model": "old", "labeled_at": "2026-01-01T00:00:00Z",
            },
        }
        out.write_text(json.dumps(legacy_row) + "\n", encoding="utf-8")
        provider = FakeProvider(inputs=[{**_GOOD, "needs_tree_check": True}])

        asyncio.run(label_rows([_row(1)], provider, config, model="m", reader="r1", out_path=out))

        (written,) = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines()]
        assert written["labels"]["r1"]["label_version"] == LABEL_VERSION
        assert written["labels"]["r1"]["needs_tree_check"] is True
        assert "label_version" not in written["labels"]["legacy"]
        assert "needs_tree_check" not in written["labels"]["legacy"]
