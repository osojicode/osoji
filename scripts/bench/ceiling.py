"""Measure Tier A documentation claim coverage at benchmark row parents.

Usage:
    python scripts/bench/ceiling.py --repo <checkout> --rows <rows.labeled.jsonl>
        --out <dir> [--reader NAME] [--window 5] [--max-parents N] [--row-ids FILE]

Each parent JSON doubles as a checkpoint and a findings file for bench.score.
Resuming measures any selected documents absent from the checkpoint.
For grouped hunks, the span includes the unchanged lines between them, so
on-line counts are an upper bound.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bench.run import _git, restore_checkout, select_parents  # noqa: E402
from bench.score import counting_rows, label_of, norm_path, old_line_bounds  # noqa: E402
from osoji.claims_docs import extract_doc_claims  # noqa: E402
from osoji.config import Config  # noqa: E402
from osoji.diagnostics import diagnostic  # noqa: E402
from osoji.factreg import PathRegistry, ScriptRegistry  # noqa: E402
from osoji.tier_a import EvidencePacket, packet_message, packet_remediation, verify_doc_claims  # noqa: E402
from osoji.walker import clear_repo_files_cache  # noqa: E402


def _issue(packet: EvidencePacket) -> dict:
    claim = packet.claim
    default_grade = ("error", 1.0) if claim.kind == "script_exists" else ("warning", 0.8)
    severity, confidence = packet.grade or default_grade
    return {
        "path": claim.doc_path, "severity": severity, "confidence": confidence,
        "category": "doc_nonexistent_artifact", "message": packet_message(packet),
        "remediation": packet_remediation(packet), "line_start": claim.line, "line_end": claim.line,
        "exclude_key": "doc-claims", "verdict": "confirmed",
        "origin": {"source": "static", "plugin": "tier_a"},
    }


def _error_message(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
        return exc.stderr.strip()
    return str(exc) or type(exc).__name__


def _measure_parent(repo: Path, parent: str, docs: list[str]) -> dict:
    result = {"issues": [], "meta": {"parent": parent, "docs": []}, "documents": {}}
    try:
        _git(repo, "checkout", "-q", parent)
    except (OSError, subprocess.CalledProcessError) as exc:
        return {**result, "status": "checkout_failed", "error": _error_message(exc)}

    clear_repo_files_cache()
    try:
        config = Config(root_path=repo, quiet=True)
        paths = PathRegistry.from_config(config)
        scripts = ScriptRegistry.from_config(config)
        revision = _git(repo, "rev-parse", "--short", "HEAD")
    except Exception as exc:
        return {**result, "status": "registry_failed", "error": _error_message(exc)}

    for path in docs:
        try:
            doc = repo / path
            if not doc.is_file():
                result["documents"][path] = {"status": "document_missing"}
                continue
            claims = extract_doc_claims(path, doc.read_text(encoding="utf-8"))
            packets = verify_doc_claims(claims, paths, scripts, index_revision=revision)
            issues = [_issue(p) for p in packets if p.verdict == "contradicted"]
        except Exception as exc:
            result["documents"][path] = {"status": "extraction_failed", "error": _error_message(exc)}
            continue

        result["meta"]["docs"].append(path)
        result["issues"].extend(issues)
        result["documents"][path] = {
            "status": "ok",
            "claims_in_document": len(claims),
            "claims": [
                {"kind": p.claim.kind, "line": p.claim.line, "text": p.claim.text, "verdict": p.verdict}
                for p in packets
            ],
        }
    return result


def _row_record(row: dict, result: dict, reader: str | None, window: int) -> dict:
    doc = result["documents"].get(norm_path(row["path"]))
    if doc is None:
        doc = {"status": result.get("status", "document_not_measured")}
        if "error" in result:
            doc["error"] = result["error"]
    label = label_of(row, reader) or {}
    lo, hi = old_line_bounds(row)
    claims = doc.get("claims", [])
    on_lines = [c for c in claims if lo <= c["line"] <= hi]
    in_window = [c for c in claims if lo - window <= c["line"] <= hi + window]
    record = {
        "row_id": row["row_id"], "parent": row["parent"], "path": row["path"],
        **{key: label[key] for key in ("claim_shape", "kind") if key in label},
        "status": doc["status"],
    }
    if "error" in doc:
        record["error"] = doc["error"]
    return {
        **record, "claims_in_document": doc.get("claims_in_document", 0),
        "claims_on_lines": on_lines, "claims_in_window": in_window,
        "contradicted_on_lines": any(c["verdict"] == "contradicted" for c in on_lines),
        "contradicted_in_window": any(c["verdict"] == "contradicted" for c in in_window),
    }


def _counts(records: list[dict]) -> dict:
    counts = {
        "rows_selected": len(records),
        "by_status": dict(Counter(row["status"] for row in records)),
    }
    for field in ("claims_in_document", "claims_on_lines", "claims_in_window",
                  "contradicted_on_lines", "contradicted_in_window"):
        counts[f"rows_with_{field}"] = sum(bool(row[field]) for row in records)
    for field in ("claims_on_lines", "claims_in_window"):
        claims = [claim for row in records for claim in row[field]]
        counts[field] = {
            "by_kind": dict(Counter(claim["kind"] for claim in claims)),
            "by_verdict": dict(Counter(claim["verdict"] for claim in claims)),
        }
    return counts


def _write(path: Path, content: str) -> None:
    """Publish complete files so an interrupted write cannot mark a parent done."""
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(content)
            stream.close()
            pending.replace(path)
        finally:
            stream.close()
            pending.unlink(missing_ok=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--rows", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--reader")
    ap.add_argument("--window", type=int, default=5)
    ap.add_argument("--max-parents", type=int)
    ap.add_argument("--row-ids", type=Path)
    args = ap.parse_args()
    if args.window < 0:
        ap.error("--window must be nonnegative")
    if args.max_parents is not None and args.max_parents < 1:
        ap.error("--max-parents must be positive")

    rows = [json.loads(line) for line in args.rows.read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.row_ids is not None:
        ids = {line.strip() for line in args.row_ids.read_text(encoding="utf-8").splitlines() if line.strip()}
        rows = [row for row in rows if row["row_id"] in ids]
    plan = select_parents(rows, reader=args.reader, max_parents=args.max_parents)
    rows_by_parent: dict[str, list[dict]] = defaultdict(list)
    for row in counting_rows(rows, args.reader):
        rows_by_parent[row["parent"]].append(row)

    repo = args.repo.resolve()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    failures = out / "failures"
    planned_parents = {entry["parent"] for entry in plan}
    checkpoints = {}
    for path in out.glob("*.json"):
        parent = path.stem
        if parent not in planned_parents and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", parent):
            continue
        checkpoint = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(checkpoint, dict) or "documents" not in checkpoint:
            ap.error(f"{out} contains {path.name} from another tool (missing 'documents'); use a different --out directory")
        if parent in planned_parents:
            checkpoints[parent] = checkpoint

    pending = {}
    for entry in plan:
        parent = entry["parent"]
        checkpoint = checkpoints.get(parent)
        if checkpoint is None:
            failure = failures / f"{parent}.json"
            if failure.exists():
                checkpoint = json.loads(failure.read_text(encoding="utf-8"))
                checkpoints[parent] = checkpoint
        missing = [doc for doc in entry["docs"] if doc not in (checkpoint or {}).get("documents", {})]
        if checkpoint is None or missing or "status" in checkpoint:
            pending[parent] = missing

    if pending:
        try:
            with restore_checkout(repo):
                for parent, missing in pending.items():
                    result = _measure_parent(repo, parent, missing)
                    previous = checkpoints.get(parent)
                    if previous is not None:
                        result["documents"] = {**previous["documents"], **result["documents"]}
                        result["meta"]["docs"] = previous["meta"]["docs"] + result["meta"]["docs"]
                        result["issues"] = previous["issues"] + result["issues"]
                    checkpoint = out / f"{parent}.json"
                    failure = failures / checkpoint.name
                    encoded = json.dumps(result, indent=1, ensure_ascii=False) + "\n"
                    if "status" in result:
                        failures.mkdir(exist_ok=True)
                        _write(failure, encoded)
                        checkpoint.unlink(missing_ok=True)
                    else:
                        _write(checkpoint, encoded)
                        failure.unlink(missing_ok=True)
                    checkpoints[parent] = result
                    statuses = Counter(doc["status"] for doc in result["documents"].values())
                    detail = result.get("status") or ", ".join(f"{n} {status}" for status, n in statuses.items())
                    diagnostic(f"  [{parent[:10]}] {detail}, {len(result['issues'])} issue(s)")
        finally:
            clear_repo_files_cache()

    for entry in plan:
        parent = entry["parent"]
        result = checkpoints[parent]
        records.extend(_row_record(row, result, args.reader, args.window) for row in rows_by_parent[parent])

    by_shape: dict[str, list[dict]] = defaultdict(list)
    for row in records:
        by_shape[row.get("claim_shape", "other")].append(row)
    summary = {**_counts(records), "by_claim_shape": {shape: _counts(group) for shape, group in by_shape.items()}}
    _write(out / "rows.jsonl", "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records))
    encoded = json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False)
    _write(out / "summary.json", encoded + "\n")
    print(encoded)


if __name__ == "__main__":
    main()
