"""Tests for the benchmark scorer (bench Phase 0, wiki specs/0005).

Given labeled rows (the docs-fix ground truth at a parent commit) and the
findings osoji produced at that parent, the scorer decides which rows were
hit and reports recall overall, by kind and by claim shape. Only rows
labeled correction/deletion in the checkout domain count. Findings that hit
no row are the precision candidates a reader panel adjudicates later.
"""

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from bench.score import counting_rows, label_of, main, match_findings, score  # noqa: E402


def _row(n, *, path="README.md", start=10, length=2, minus=("Run `npm run build`.",),
         partition="correction", domain="checkout", kind="wrong_command", shape="script",
         reader="r1", parent="p1"):
    return {
        "row_id": f"x:{parent}:{n}", "repo": "x", "commit": "c" * 40, "parent": parent,
        "path": path, "old_start": start, "old_len": length, "minus_text": list(minus),
        "plus_text": ["fixed"], "labels": {
            reader: {"partition": partition, "domain": domain, "kind": kind,
                     "claim_shape": shape, "claim": "c", "confidence": 0.8},
        },
    }


def _finding(path="README.md", line_start=10, line_end=None, message="says X", category="doc_stale_content"):
    return {"path": path, "line_start": line_start, "line_end": line_end, "message": message,
            "category": category, "severity": "error", "exclude_key": "doc-analysis"}


class TestLabelOf:
    def test_named_reader(self):
        row = _row(1)
        assert label_of(row, "r1")["kind"] == "wrong_command"

    def test_missing_reader_is_none(self):
        assert label_of(_row(1), "r9") is None

    def test_default_reader_is_the_only_one(self):
        assert label_of(_row(1), None)["kind"] == "wrong_command"


class TestCountingRows:
    def test_only_checkout_corrections_and_deletions_count(self):
        rows = [
            _row(1), _row(2, partition="deletion"), _row(3, partition="addition"),
            _row(4, partition="restructure"), _row(5, domain="world"), _row(6, domain="runtime"),
            _row(7, domain="document"), _row(8, domain="workspace"), _row(9, domain="other"),
        ]
        assert [r["row_id"] for r in counting_rows(rows, "r1")] == ["x:p1:1", "x:p1:2"]

    def test_unlabeled_rows_never_count(self):
        row = _row(1)
        row["labels"] = None
        assert counting_rows([row], "r1") == []


class TestMatchFindings:
    def test_line_overlap_within_window(self):
        row = _row(1, start=10, length=2)
        assert match_findings(row, [_finding(line_start=14)], window=3)
        assert not match_findings(row, [_finding(line_start=15)], window=3)

    def test_line_range_finding(self):
        row = _row(1, start=10, length=2)
        assert match_findings(row, [_finding(line_start=1, line_end=9)], window=0) == []
        assert match_findings(row, [_finding(line_start=1, line_end=10)], window=0)

    def test_phrase_overlap_hits_without_lines(self):
        row = _row(1, minus=("Run `npm run build` to compile.",))
        f = _finding(line_start=None, message="The doc says `npm run build` but the script is `pnpm build`.")
        assert match_findings(row, [f], window=0)

    def test_other_path_never_matches(self):
        assert match_findings(_row(1), [_finding(path="docs/other.md", line_start=10)], window=5) == []

    def test_path_normalisation(self):
        assert match_findings(_row(1, path="docs/a.md"), [_finding(path="docs\\a.md", line_start=10)], window=0)


class TestScore:
    def test_recall_by_kind_and_shape(self):
        rows = [
            _row(1, kind="wrong_command", shape="script", start=10),
            _row(2, kind="wrong_path", shape="path", start=50),
            _row(3, kind="false_statement", shape="behaviour", start=90),
            _row(4, partition="addition"),  # never counts
        ]
        findings = {"p1": [_finding(line_start=11), _finding(line_start=300, message="unrelated")]}

        result = score(rows, findings, reader="r1", window=3)

        assert result["rows"] == 3 and result["hits"] == 1
        assert result["recall"] == 1 / 3
        assert result["by_kind"]["wrong_command"] == {"rows": 1, "hits": 1}
        assert result["by_kind"]["wrong_path"] == {"rows": 1, "hits": 0}
        assert result["by_shape"]["script"] == {"rows": 1, "hits": 1}
        assert result["findings_total"] == 2
        assert result["findings_candidate"] == 1  # same doc, no overlap: adjudicate
        assert result["findings_unmatched"] == 0
        assert result["rows_detail"][0]["hit"] is True
        assert result["rows_detail"][1]["hit"] is False

    def test_same_doc_findings_without_overlap_are_candidates_not_unmatched(self):
        # The shipping doc checker emits no line numbers, so a finding on the
        # right document that quotes nothing from the removed text is neither
        # a hit nor noise: it is a candidate for reader adjudication.
        rows = [_row(1, start=10, minus=("the old claim",))]
        findings = {"p1": [_finding(line_start=None, message="something else about this doc"),
                           _finding(path="other.md", line_start=None, message="elsewhere")]}

        result = score(rows, findings, reader="r1", window=0)

        assert result["hits"] == 0
        assert result["rows_detail"][0]["candidates"] == ["something else about this doc"]
        assert result["rows_with_candidates"] == 1
        assert result["findings_candidate"] == 1
        assert result["findings_unmatched"] == 1  # only the other-doc finding

    def test_parent_without_findings_counts_as_all_misses(self):
        rows = [_row(1, parent="p1"), _row(2, parent="p2")]
        result = score(rows, {"p1": [_finding(line_start=10)]}, reader="r1", window=0)
        assert (result["rows"], result["hits"]) == (2, 1)
        assert result["parents_run"] == 1 and result["parents_total"] == 2

    def test_parent_override_scores_rows_at_a_snapshot(self):
        rows = [_row(1, parent="p1"), _row(2, parent="p2"), _row(3, parent="p3")]
        findings = {"snap": [_finding(line_start=10)]}

        result = score(rows, findings, reader="r1", window=0,
                       parent_override={"x:p1:1": "snap", "x:p2:2": "snap"}, run_parents_only=True)

        assert (result["rows"], result["hits"]) == (2, 2)
        assert result["parents_run"] == 1

    def test_only_parents_with_a_run_when_requested(self):
        rows = [_row(1, parent="p1"), _row(2, parent="p2")]
        result = score(rows, {"p1": [_finding(line_start=10)]}, reader="r1", window=0, run_parents_only=True)
        assert (result["rows"], result["hits"]) == (1, 1)

    def test_deprecated_form_counts_in_checkout_headline_and_by_kind(self):
        rows = [
            _row(1, kind="deprecated_form", shape="script", start=10),
            _row(2, kind="deprecated_form", shape="symbol_signature", start=50),
        ]
        findings = {"p1": [_finding(line_start=10)]}

        result = score(rows, findings, reader="r1", window=0)

        assert (result["rows"], result["hits"], result["recall"]) == (2, 1, 0.5)
        assert result["by_kind"]["deprecated_form"] == {"rows": 2, "hits": 1}

    def test_document_and_workspace_rows_report_separately_outside_headline(self):
        rows = [
            _row(1, domain="checkout", start=10),
            _row(2, domain="document", path="docs/self.md", start=20),
            _row(3, domain="document", partition="deletion", path="docs/self.md", start=60),
            _row(4, domain="document", partition="restructure", path="docs/self.md", start=90),
            _row(5, domain="workspace", path="docs/sibling.md", start=30),
            _row(6, domain="workspace", parent="p2", partition="deletion"),
            _row(7, domain="document", path="unseen.md"),
            _row(8, domain="document", reader="r2"),
        ]
        findings = {
            "p1": [
                _finding(path="README.md", line_start=10),
                _finding(path="docs/self.md", line_start=20),
                _finding(path="docs/self.md", line_start=None),
                _finding(path="docs/sibling.md", line_start=30),
            ],
        }

        result = score(rows, findings, reader="r1", window=0, run_parents_only=True)

        assert (result["rows"], result["hits"], result["recall"]) == (1, 1, 1.0)
        assert result["by_kind"] == {"wrong_command": {"rows": 1, "hits": 1}}
        assert result["by_shape"] == {"script": {"rows": 1, "hits": 1}}
        assert result["document"] == {"rows_available": 3, "rows_evaluated": 2, "hits": 1, "recall": 0.5}
        assert result["workspace"] == {"rows_available": 2}
        assert result["findings_matched_by_domain"] == {"checkout": 1, "document": 1}
        assert result["findings_matched"] == 2
        assert result["findings_candidate"] == 1
        assert result["findings_unmatched"] == 1

    def test_document_only_findings_distinguish_hits_candidates_and_unmatched(self):
        row = _row(1, domain="document")
        findings = {"p1": [_finding(), _finding(line_start=None)]}
        result = score([row], findings, reader="r1", window=0)
        assert result["rows"] == 0 and result["recall"] is None
        assert result["document"] == {"rows_available": 1, "rows_evaluated": 1, "hits": 1, "recall": 1.0}
        assert result["findings_matched_by_domain"] == {"checkout": 0, "document": 1}
        assert result["findings_candidate"] == 1
        assert result["findings_unmatched"] == 0

    def test_one_finding_can_match_both_domains_but_counts_once(self):
        rows = [_row(1), _row(2, domain="document"), _row(3, domain="document", start=90)]
        result = score(rows, {"p1": [_finding()]}, reader="r1")
        assert result["findings_matched_by_domain"] == {"checkout": 1, "document": 1}
        assert result["findings_matched"] == result["findings_total"] == 1
        assert result["findings_candidate"] == result["findings_unmatched"] == 0

    def test_unseen_document_is_never_evaluated_through_a_snapshot(self):
        row = _row(1, domain="document")
        for findings in ({"snap": [_finding()]}, {"p1": [], "snap": [_finding()]}):
            result = score([row], findings, reader="r1", parent_override={row["row_id"]: "snap"})
            assert result["document"] == {"rows_available": 1, "rows_evaluated": 0, "hits": 0, "recall": None}
            assert result["findings_unmatched"] == 1

    def test_result_files_limit_document_scoring_to_original_parent_coverage(self, temp_dir, monkeypatch, capsys):
        rows = [
            _row(1, domain="document", path="docs/a.md"),
            _row(2, domain="document", path="docs/b.md"),
            _row(3, domain="document", parent="p2"),
            _row(4, domain="document", parent="p3"),
            _row(5, domain="workspace"),
        ]
        path = temp_dir / "rows.jsonl"
        path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
        results = {
            "p1": {"meta": {"docs": ["./docs\\a.md"]}, "issues": []},
            "p2": [_finding()],
            "snap": {"meta": {"docs": ["README.md", "docs/b.md"]}, "issues": [_finding()]},
            "snapshot-rows": {rows[2]["row_id"]: "snap", rows[3]["row_id"]: "snap"},
        }
        for name, data in results.items():
            (temp_dir / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["score.py", "--rows", str(path), "--findings-dir", str(temp_dir),
                                          "--reader", "r1", "--run-parents-only", "--snapshot-rows",
                                          str(temp_dir / "snapshot-rows.json")])
        main()
        result = json.loads(capsys.readouterr().out)
        assert result["document"] == {"rows_available": 4, "rows_evaluated": 2, "hits": 1, "recall": 0.5}
        assert result["workspace"] == {"rows_available": 1}
        assert result["findings_matched_by_domain"] == {"checkout": 0, "document": 1}
        assert result["findings_unmatched"] == 1

    def test_only_boolean_true_flags_a_scored_row(self):
        values = [True, False, "true", "false", 1, [False]]
        rows = [_row(i) for i in range(len(values))]
        for row, value in zip(rows, values):
            row["labels"]["r1"]["needs_tree_check"] = value
        result = score(rows, {}, reader="r1")
        assert [r["needs_tree_check"] for r in result["rows_detail"]] == [True, False, False, False, False, False]

    def test_older_labels_without_needs_tree_check_or_version_still_score(self):
        row = _row(1, start=10)
        assert "needs_tree_check" not in row["labels"]["r1"]
        assert "label_version" not in row["labels"]["r1"]

        result = score([row], {"p1": [_finding(line_start=10)]}, reader="r1", window=0)

        assert result["hits"] == 1
        assert result["rows_detail"][0]["needs_tree_check"] is False
