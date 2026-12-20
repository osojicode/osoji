"""Tests for diff JSON formatting."""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from osoji.cli import main
from osoji.diff import DiffFileChange, DiffImpactReport, format_diff_json


def test_diff_json_without_changes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".git").mkdir()
    with patch("osoji.diff.get_diff_files", return_value=[]):
        result = CliRunner().invoke(main, ["diff", "HEAD", "--format", "json"])

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout)["changed_source"] == []


@pytest.mark.parametrize("options", [[], ["--update"]], ids=["plain", "update"])
def test_diff_json_with_deleted_source(tmp_path, monkeypatch, options):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    # A deletion triggers regeneration but leaves no source to send to a provider.
    change = DiffFileChange(Path("old.py"), "deleted", is_source=True, is_doc=False)
    with patch("osoji.diff.get_diff_files", return_value=[change]):
        result = CliRunner().invoke(main, ["diff", "main", "--format", "json", *options])

    assert result.exit_code == 1, result.stderr
    assert json.loads(result.stdout)["stale_shadows"][0]["status"] == "deleted_source"
    assert "Running git ls-files" in result.stderr
    if options:
        assert "Regenerating stale shadow documentation" in result.stderr
        assert "No source files found" in result.stderr


def test_format_diff_json_includes_config_snapshot():
    report = DiffImpactReport(
        base_ref="main",
        changed_source=[],
        changed_docs=[],
        stale_shadows=[],
        doc_references=[],
        config_snapshot={
            "resolution_order": ["cli", "env", "project", "global", "builtin"],
            "provider": {"value": "openai", "source": "project", "trace": []},
            "models": {
                "small": {"value": "gpt-5-mini", "source": "global", "trace": []},
                "medium": {"value": "gpt-5.2", "source": "project", "trace": []},
                "large": {"value": "gpt-5.4", "source": "project", "trace": []},
            },
        },
    )

    payload = json.loads(format_diff_json(report))

    assert payload["config"]["provider"]["value"] == "openai"
    assert payload["config"]["models"]["medium"]["value"] == "gpt-5.2"
