"""Summarize the benchmark: rows, labels and counting rows by split and taxonomy.

Usage:
    python scripts/bench/stats.py [--bench bench] [--reader sonnet-r1] [--markdown]

"Counting" rows are checkout-domain corrections and deletions — the headline
recall denominator. ``document`` and ``workspace`` corrections and deletions
are reported on their own lines, along with rows flagged ``needs_tree_check``.
The domain ``other`` rate covers all corrections and deletions. Kind and
shape rates use the checkout denominator.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tomllib
from collections import Counter, defaultdict
from pathlib import Path

if __package__ in (None, ""):  # run as `python scripts/bench/stats.py`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench.score import COUNTING_DOMAIN, COUNTING_PARTITIONS, label_of, needs_tree_check  # noqa: E402


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def summarize_bench(bench_dir: Path, *, reader: str | None) -> dict:
    repos_cfg = tomllib.loads((bench_dir / "repos.toml").read_text(encoding="utf-8"))
    repos: dict[str, dict] = {}
    splits: dict[str, Counter] = defaultdict(Counter)
    by_kind: Counter = Counter()
    by_shape: Counter = Counter()
    doc_by_kind: Counter = Counter()
    doc_by_shape: Counter = Counter()
    ws_by_kind: Counter = Counter()
    ws_by_shape: Counter = Counter()
    partition: Counter = Counter()
    domain: Counter = Counter()
    label_versions: Counter = Counter()
    totals: Counter = Counter()
    tree_checks = 0

    for cfg in repos_cfg.get("repo", []):
        name = cfg["name"]
        rows = _rows(bench_dir / name / "rows.labeled.jsonl") or _rows(bench_dir / name / "rows.jsonl")
        entry = {"split": cfg.get("split"), "language": cfg.get("language"),
                 "rows": len(rows), "labeled": 0, "counting": 0,
                 "document": 0, "workspace": 0, "needs_tree_check": 0, "by_shape": Counter()}
        for row in rows:
            label = label_of(row, reader)
            if not label:
                continue
            entry["labeled"] += 1
            label_versions[label.get("label_version") or "pre-1.2"] += 1
            if needs_tree_check(label):
                entry["needs_tree_check"] += 1
                tree_checks += 1
            part = label.get("partition") or "other"
            partition[part] += 1
            if part in COUNTING_PARTITIONS:
                dom = label.get("domain") or "none"
                kind = label.get("kind") or "other"
                shape = label.get("claim_shape") or "other"
                domain[dom] += 1
                if dom == COUNTING_DOMAIN:
                    entry["counting"] += 1
                    by_kind[kind] += 1
                    by_shape[shape] += 1
                    entry["by_shape"][shape] += 1
                elif dom == "document":
                    entry["document"] += 1
                    doc_by_kind[kind] += 1
                    doc_by_shape[shape] += 1
                elif dom == "workspace":
                    entry["workspace"] += 1
                    ws_by_kind[kind] += 1
                    ws_by_shape[shape] += 1
        entry["by_shape"] = dict(entry["by_shape"])
        repos[name] = entry
        for key in ("rows", "labeled", "counting"):
            splits[cfg.get("split", "?")][key] += entry[key]
            totals[key] += entry[key]

    counting = totals["counting"]
    claims = domain.total()
    return {
        "reader": reader,
        "repos": repos,
        "splits": {k: dict(v) for k, v in splits.items()},
        "by_kind": dict(by_kind),
        "by_shape": dict(by_shape),
        "partition": dict(partition),
        "domain": dict(domain),
        "document": {
            "rows": sum(e["document"] for e in repos.values()),
            "by_kind": dict(doc_by_kind),
            "by_shape": dict(doc_by_shape),
        },
        "workspace": {
            "rows": sum(e["workspace"] for e in repos.values()),
            "by_kind": dict(ws_by_kind),
            "by_shape": dict(ws_by_shape),
        },
        "needs_tree_check": tree_checks,
        "label_versions": dict(label_versions),
        "other_rate": {
            "domain": domain["other"] / claims if claims else None,
            "kind": (by_kind.get("other", 0) / counting) if counting else None,
            "shape": (by_shape.get("other", 0) / counting) if counting else None,
        },
        "totals": dict(totals),
    }


def render_markdown(summary: dict) -> str:
    lines = ["| repo | split | language | rows | labeled | counting | shapes |", "|---|---|---|---:|---:|---:|---|"]
    for name, e in summary["repos"].items():
        shapes = ", ".join(f"{k} {v}" for k, v in sorted(e["by_shape"].items(), key=lambda kv: -kv[1]))
        lines.append(f"| {name} | {e['split']} | {e['language']} | {e['rows']} | {e['labeled']} | {e['counting']} | {shapes} |")
    t = summary["totals"]
    lines.append(f"| **total** | | | {t.get('rows', 0)} | {t.get('labeled', 0)} | {t.get('counting', 0)} | |")
    lines.append("")
    lines.append("Splits: " + "; ".join(f"{k}: {v.get('counting', 0)} counting of {v.get('rows', 0)} rows"
                                        for k, v in summary["splits"].items()))
    lines.append("Kinds: " + ", ".join(f"{k} {v}" for k, v in sorted(summary["by_kind"].items(), key=lambda kv: -kv[1])))
    lines.append("Shapes: " + ", ".join(f"{k} {v}" for k, v in sorted(summary["by_shape"].items(), key=lambda kv: -kv[1])))
    lines.append("Partitions: " + ", ".join(f"{k} {v}" for k, v in sorted(summary["partition"].items(), key=lambda kv: -kv[1])))
    lines.append("Domains (corrections/deletions): " + ", ".join(f"{k} {v}" for k, v in sorted(summary["domain"].items(), key=lambda kv: -kv[1])))
    doc = summary.get("document") or {"rows": 0, "by_kind": {}}
    doc_kinds = ", ".join(f"{k} {v}" for k, v in sorted(doc["by_kind"].items(), key=lambda kv: -kv[1]))
    lines.append(f"Document: {doc['rows']}" + (f" ({doc_kinds})" if doc_kinds else ""))
    ws = summary.get("workspace") or {"rows": 0, "by_kind": {}}
    ws_kinds = ", ".join(f"{k} {v}" for k, v in sorted(ws["by_kind"].items(), key=lambda kv: -kv[1]))
    lines.append(f"Workspace: {ws['rows']}" + (f" ({ws_kinds})" if ws_kinds else ""))
    lines.append(f"Needs tree check: {summary.get('needs_tree_check', 0)}")
    orate = summary["other_rate"]
    domains = summary["domain"]
    rate = f"{orate['domain']:.3f}" if orate["domain"] is not None else "n/a"
    lines.append(f"Domain other: {domains.get('other', 0)} of {sum(domains.values())} ({rate})")
    lines.append(f"Checkout other rate: kind {orate['kind']:.3f}, shape {orate['shape']:.3f}"
                 if orate["kind"] is not None else "Checkout other rate: n/a")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bench", type=Path, default=Path(os.environ.get("OSOJI_BENCH_DIR", "../osoji-bench")),
                    help="checkout of osojicode/osoji-bench (default: $OSOJI_BENCH_DIR or ../osoji-bench)")
    ap.add_argument("--reader", default=None)
    ap.add_argument("--markdown", action="store_true")
    args = ap.parse_args()
    summary = summarize_bench(args.bench, reader=args.reader)
    print(render_markdown(summary) if args.markdown else json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
