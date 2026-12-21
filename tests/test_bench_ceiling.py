"""Exercise the mechanical documentation benchmark on historical checkouts."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from bench import ceiling, score
from bench.score import _load_findings_dir
from tests.test_bench_run import _commit, _git, _row


@pytest.fixture
def history(temp_dir):
    repo = temp_dir / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    base = _commit(repo, "parent", {
        "README.md": "# Project\nProse\nRun `npm run stale`.\nProse\nRun `npm run build`.\n",
        "plain.md": "Prose only.\n",
        "package.json": '{"scripts": {"build": "tool"}}',
    })
    tip = _commit(repo, "update", {
        "README.md": "Run `npm run build`.\n",
        "later.md": "Run `npm run stale`.\n",
        "guide.md": "Run `npm run added`.\n",
        "client/package.json": '{"scripts": {"added": "tool"}}',
    })
    return repo, base, tip, temp_dir


def _run(history, rows, monkeypatch, capsys, *options):
    repo, _, _, root = history
    rows_file = root / "input.jsonl"
    rows_file.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    out = root / "out"
    monkeypatch.setattr(sys, "argv", [
        "ceiling.py", "--repo", str(repo), "--rows", str(rows_file),
        "--out", str(out), "--reader", "r1", *options,
    ])
    ceiling.main()
    captured = capsys.readouterr()
    summary = json.loads(captured.out)
    assert summary == json.loads((out / "summary.json").read_text(encoding="utf-8"))
    records = [json.loads(line) for line in (out / "rows.jsonl").read_text(encoding="utf-8").splitlines()]
    return {record["row_id"]: record for record in records}, summary, out


def test_measures_rows_and_resumes(history, monkeypatch, capsys):
    repo, base, tip, _ = history
    branch = _git(repo, "symbolic-ref", "HEAD")
    rows = [
        _row("exact", base, "./README.md", date="1"),
        {**_row("near", base, "README.md", date="1"), "old_start": 2},
        _row("none", base, "plain.md", date="1"),
        _row("missing", base, "later.md", date="1"),
        _row("addition", base, "README.md", date="1", partition="addition"),
        _row("document", base, "README.md", date="1", domain="document"),
    ]
    records, summary, out = _run(history, rows, monkeypatch, capsys, "--window", "1")
    assert set(records) == {"exact", "near", "none", "missing"}
    assert records["exact"]["claims_in_document"] == 2
    assert records["exact"]["claims_on_lines"] == [
        {"kind": "script_exists", "line": 3, "text": "stale", "verdict": "contradicted"},
    ]
    assert records["near"]["claims_on_lines"] == []
    assert records["near"]["contradicted_in_window"]
    assert records["none"]["claims_in_document"] == 0
    assert records["missing"]["status"] == "document_missing"
    assert summary["rows_selected"] == 4
    assert summary["by_status"] == {"ok": 3, "document_missing": 1}
    assert summary["by_claim_shape"]["behaviour"]["rows_selected"] == 4
    assert summary["claims_on_lines"]["by_verdict"] == {"contradicted": 1}
    assert summary["claims_in_window"]["by_kind"] == {"script_exists": 2}
    findings, docs = _load_findings_dir(out)
    assert list(findings) == [base]
    assert docs[base] == ["README.md", "plain.md"]
    assert [(f["path"], f["line_start"], f["exclude_key"]) for f in findings[base]] == [
        ("README.md", 3, "doc-claims"),
    ]
    assert _git(repo, "symbolic-ref", "HEAD") == branch
    assert _git(repo, "rev-parse", "HEAD") == tip

    def unexpected_extract(*args):
        pytest.fail("resumed parent must not extract claims again")

    monkeypatch.setattr(ceiling, "extract_doc_claims", unexpected_extract)
    assert _run(history, rows, monkeypatch, capsys, "--window", "1")[:2] == (records, summary)
    ids = out.parent / "ids.txt"
    ids.write_text("near\n", encoding="utf-8")
    selected, filtered, _ = _run(history, rows, monkeypatch, capsys, "--row-ids", str(ids), "--window", "0")
    assert set(selected) == {"near"}
    assert filtered["rows_selected"] == 1
    assert selected["near"]["claims_in_window"] == []


def test_failed_checkout_and_extraction_allow_later_parent(history, monkeypatch, capsys):
    repo, base, tip, _ = history
    _git(repo, "checkout", "-q", "--detach", tip)
    extract = ceiling.extract_doc_claims

    def fail_one(path, content):
        if path == "plain.md":
            raise ValueError("bad document")
        return extract(path, content)

    monkeypatch.setattr(ceiling, "extract_doc_claims", fail_one)
    rows = [
        _row("checkout", "f" * 40, "README.md", date="3"),
        _row("extract", base, "plain.md", date="2"),
        _row("base", base, "README.md", date="2"),
        {**_row("success", tip, "guide.md", date="1"), "old_start": 1},
    ]
    records, _, _ = _run(history, rows, monkeypatch, capsys)
    assert records["checkout"]["status"] == "checkout_failed"
    assert records["checkout"]["error"]
    assert records["extract"]["status"] == "extraction_failed"
    assert records["extract"]["error"] == "bad document"
    assert records["base"]["status"] == "ok"
    assert records["success"]["status"] == "ok"
    assert not records["success"]["contradicted_on_lines"]
    assert records["success"]["claims_in_document"] == 1
    assert [c["verdict"] for c in records["success"]["claims_on_lines"]] == ["supported"]
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git(repo, "rev-parse", "HEAD") == tip
    limited, _, _ = _run(history, rows, monkeypatch, capsys, "--max-parents", "2")
    assert set(limited) == {"checkout", "extract", "base"}


def test_grouped_hunks_count_unchanged_lines_between_hunks(history, monkeypatch, capsys):
    _, base, _, _ = history
    row = {**_row("grouped", base, "README.md", date="1"), "old_start": 1, "old_len": 5,
           "old_starts": [1, 5], "hunk_seqs": [1, 2], "minus_lines": 2}
    records, _, _ = _run(history, [row], monkeypatch, capsys, "--window", "0")
    assert [claim["line"] for claim in records["grouped"]["claims_on_lines"]] == [3, 5]


def test_failed_checkout_is_retried_and_excluded_from_score(history, monkeypatch, capsys):
    _, base, _, root = history
    missing = "f" * 40
    rows = [_row("failed", missing, "README.md", date="2"),
            _row("exact", base, "README.md", date="1")]
    git = ceiling._git
    attempts = []

    def track_checkout(repo, *args):
        if args == ("checkout", "-q", missing):
            attempts.append(missing)
        return git(repo, *args)

    monkeypatch.setattr(ceiling, "_git", track_checkout)
    for expected_attempts in (1, 2):
        records, _, out = _run(history, rows, monkeypatch, capsys)
        assert records["failed"]["status"] == "checkout_failed"
        assert records["failed"]["error"]
        assert len(attempts) == expected_attempts
        assert not (out / f"{missing}.json").exists()
        failure = json.loads((out / "failures" / f"{missing}.json").read_text(encoding="utf-8"))
        assert failure["error"] == records["failed"]["error"]

    monkeypatch.setattr(sys, "argv", [
        "score.py", "--rows", str(root / "input.jsonl"), "--findings-dir", str(out),
        "--reader", "r1", "--run-parents-only",
    ])
    score.main()
    summary = json.loads(capsys.readouterr().out)
    assert {key: summary[key] for key in ("rows", "hits", "recall", "parents_run")} == {
        "rows": 1, "hits": 1, "recall": 1.0, "parents_run": 1,
    }


def test_registry_failure_during_resume_preserves_measured_documents(history, monkeypatch, capsys):
    _, base, _, _ = history
    first = _row("exact", base, "README.md", date="1")
    rows = [first, _row("extra", base, "plain.md", date="1")]
    original, _, out = _run(history, [first], monkeypatch, capsys)

    def fail_registry(*args):
        raise ValueError("bad registry")

    with monkeypatch.context() as patch:
        patch.setattr(ceiling.PathRegistry, "from_config", fail_registry)
        records, _, _ = _run(history, rows, patch, capsys)
    assert records["extra"]["status"] == "registry_failed"
    assert records["extra"]["error"] == "bad registry"
    assert not (out / f"{base}.json").exists()
    assert base not in _load_findings_dir(out)[0]

    extract = ceiling.extract_doc_claims

    def extract_extra(path, content):
        assert path == "plain.md"
        return extract(path, content)

    monkeypatch.setattr(ceiling, "extract_doc_claims", extract_extra)
    records, _, _ = _run(history, rows, monkeypatch, capsys)
    assert records["exact"] == original["exact"]
    assert records["extra"]["status"] == "ok"
    assert (out / f"{base}.json").exists()
    assert not (out / "failures" / f"{base}.json").exists()


def test_resume_measures_only_new_documents(history, monkeypatch, capsys):
    _, base, _, _ = history
    first = _row("exact", base, "README.md", date="1")
    original, _, _ = _run(history, [first], monkeypatch, capsys)
    extract = ceiling.extract_doc_claims
    measured = []

    def track_extract(path, content):
        measured.append(path)
        return extract(path, content)

    monkeypatch.setattr(ceiling, "extract_doc_claims", track_extract)
    rows = [first, _row("extra", base, "plain.md", date="1")]
    records, _, out = _run(history, rows, monkeypatch, capsys)
    assert measured == ["plain.md"]
    assert records["exact"] == original["exact"]
    assert records["extra"]["status"] == "ok"
    findings, docs = _load_findings_dir(out)
    assert docs[base] == ["README.md", "plain.md"]
    assert [finding["path"] for finding in findings[base]] == ["README.md"]


def test_foreign_findings_are_rejected_before_checkout(history, monkeypatch, capsys):
    _, base, tip, root = history
    out = root / "out"
    out.mkdir()
    foreign = out / f"{base}.json"
    content = json.dumps({"issues": [], "meta": {"docs": ["README.md"]}})
    foreign.write_text(content, encoding="utf-8")

    def unexpected_checkout(*args):
        pytest.fail("must validate output directory before entering the checkout context")

    monkeypatch.setattr(ceiling, "restore_checkout", unexpected_checkout)
    rows = [_row("pending", tip, "guide.md", date="2"), _row("foreign", base, "README.md", date="1")]
    with pytest.raises(SystemExit) as exc:
        _run(history, rows, monkeypatch, capsys)
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert str(out.resolve()) in error
    assert "another tool" in error
    assert foreign.read_text(encoding="utf-8") == content


def test_missing_claim_shape_is_counted_under_other(history, monkeypatch, capsys):
    _, base, _, _ = history
    row = _row("exact", base, "README.md", date="1")
    del row["labels"]["r1"]["claim_shape"]
    _, summary, _ = _run(history, [row], monkeypatch, capsys)
    assert set(summary["by_claim_shape"]) == {"other"}
    assert summary["by_claim_shape"]["other"]["rows_selected"] == 1


def test_interrupt_restores_original_branch(history, monkeypatch, capsys):
    repo, base, tip, _ = history
    branch = _git(repo, "symbolic-ref", "HEAD")

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(ceiling, "extract_doc_claims", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _run(history, [_row("exact", base, "README.md", date="1")], monkeypatch, capsys)
    assert _git(repo, "symbolic-ref", "HEAD") == branch
    assert _git(repo, "rev-parse", "HEAD") == tip
