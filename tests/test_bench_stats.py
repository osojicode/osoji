"""Tests for the benchmark stats summarizer (bench Phase 0, wiki specs/0005)."""

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from bench.stats import summarize_bench, render_markdown  # noqa: E402


def _label(partition="correction", domain="checkout", kind="false_statement", shape="behaviour"):
    return {"r1": {"partition": partition, "domain": domain, "kind": kind, "claim_shape": shape,
                   "claim": "c", "confidence": 0.8}}


def _bench(temp_dir):
    (temp_dir / "repos.toml").write_text(
        'version = 1\n[[repo]]\nname = "a"\nsplit = "dev"\nlanguage = "Python"\n'
        '[[repo]]\nname = "b"\nsplit = "holdout"\nlanguage = "Go"\n', encoding="utf-8")
    rows_a = [
        {"row_id": "a:1:1", "repo": "a", "labels": _label()},
        {"row_id": "a:1:2", "repo": "a", "labels": _label(kind="wrong_path", shape="path")},
        {"row_id": "a:1:3", "repo": "a", "labels": _label(partition="restructure", domain=None)},
        {"row_id": "a:1:4", "repo": "a", "labels": _label(domain="world", kind="stale_version", shape="value")},
        {"row_id": "a:1:5", "repo": "a", "labels": None},
    ]
    rows_b = [{"row_id": "b:1:1", "repo": "b", "labels": _label(kind="other", shape="other")}]
    for name, rows in (("a", rows_a), ("b", rows_b)):
        d = temp_dir / name
        d.mkdir()
        (d / "rows.labeled.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return temp_dir


def test_summarize_counts_by_split_and_taxonomy(temp_dir):
    s = summarize_bench(_bench(temp_dir), reader="r1")

    assert s["repos"]["a"]["rows"] == 5
    assert s["repos"]["a"]["labeled"] == 4
    assert s["repos"]["a"]["counting"] == 2          # checkout correction/deletion only
    assert s["repos"]["b"]["counting"] == 1
    assert s["splits"]["dev"]["counting"] == 2 and s["splits"]["holdout"]["counting"] == 1
    assert s["by_kind"]["false_statement"] == 1 and s["by_kind"]["wrong_path"] == 1
    assert s["by_shape"]["path"] == 1 and s["by_shape"]["other"] == 1
    assert s["partition"]["restructure"] == 1
    assert s["domain"]["world"] == 1
    assert s["other_rate"]["kind"] == 1 / 3          # among counting rows
    assert s["totals"] == {"rows": 6, "labeled": 5, "counting": 3}


def test_render_markdown_has_one_row_per_repo(temp_dir):
    md = render_markdown(summarize_bench(_bench(temp_dir), reader="r1"))
    assert "| a |" in md and "| b |" in md and "holdout" in md


def test_other_domain_rate_uses_all_corrections_and_deletions_without_checkout_rows(temp_dir):
    bench = _bench(temp_dir)
    for name, labels in (
        ("a", [_label(domain="document"), _label(partition="addition", domain=None)]),
        ("b", [_label(partition="deletion", domain="other"), _label(domain="workspace")]),
    ):
        (bench / name / "rows.labeled.jsonl").write_text(
            "\n".join(json.dumps({"labels": label}) for label in labels), encoding="utf-8",
        )
    summary = summarize_bench(bench, reader="r1")
    assert summary["domain"] == {"document": 1, "other": 1, "workspace": 1}
    assert summary["other_rate"] == {"domain": 1 / 3, "kind": None, "shape": None}
    assert "Domain other: 1 of 3 (0.333)" in render_markdown(summary)


def test_only_boolean_true_counts_as_needing_a_tree_check(temp_dir):
    bench = _bench(temp_dir)
    rows = []
    for value in (True, False, "true", "false", 1, [False]):
        labels = _label()
        labels["r1"]["needs_tree_check"] = value
        rows.append(json.dumps({"labels": labels}))
    (bench / "a" / "rows.labeled.jsonl").write_text("\n".join(rows), encoding="utf-8")
    summary = summarize_bench(bench, reader="r1")
    assert summary["needs_tree_check"] == summary["repos"]["a"]["needs_tree_check"] == 1


def test_document_workspace_deprecated_form_and_tree_check_stats(temp_dir):
    (temp_dir / "repos.toml").write_text(
        'version = 1\n[[repo]]\nname = "a"\nsplit = "dev"\nlanguage = "Python"\n', encoding="utf-8",
    )
    rows = [
        {"row_id": "a:1:1", "repo": "a", "labels": _label(kind="deprecated_form", shape="script")},
        {"row_id": "a:1:2", "repo": "a", "labels": {
            "r1": {"partition": "correction", "domain": "document", "kind": "false_statement",
                   "claim_shape": "value", "claim": "c", "needs_tree_check": False,
                   "label_version": "1.2", "confidence": 0.9},
        }},
        {"row_id": "a:1:3", "repo": "a", "labels": {
            "r1": {"partition": "correction", "domain": "workspace", "kind": "wrong_signature",
                   "claim_shape": "symbol_signature", "claim": "c", "needs_tree_check": True,
                   "label_version": "1.2", "confidence": 0.7},
        }},
        {"row_id": "a:1:4", "repo": "a", "labels": {
            "r1": {"partition": "restructure", "domain": None, "kind": "other",
                   "claim_shape": "other", "claim": "c", "needs_tree_check": True,
                   "label_version": "1.2", "confidence": 0.6},
        }},
    ]
    d = temp_dir / "a"
    d.mkdir()
    (d / "rows.labeled.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    s = summarize_bench(temp_dir, reader="r1")

    assert s["totals"] == {"rows": 4, "labeled": 4, "counting": 1}
    assert s["by_kind"] == {"deprecated_form": 1}
    assert s["other_rate"]["kind"] == 0.0
    assert s["domain"] == {"checkout": 1, "document": 1, "workspace": 1}
    assert s["document"] == {"rows": 1, "by_kind": {"false_statement": 1}, "by_shape": {"value": 1}}
    assert s["workspace"] == {"rows": 1, "by_kind": {"wrong_signature": 1}, "by_shape": {"symbol_signature": 1}}
    assert s["needs_tree_check"] == 2
    assert s["label_versions"] == {"pre-1.2": 1, "1.2": 3}

    md = render_markdown(s)
    lines = md.splitlines()
    assert any(line.startswith("Document: 1") and "false_statement 1" in line for line in lines)
    assert any(line.startswith("Workspace: 1") and "wrong_signature 1" in line for line in lines)
    assert any(line == "Needs tree check: 2" for line in lines)
