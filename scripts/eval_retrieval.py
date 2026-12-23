#!/usr/bin/env python3
"""MemBridge retrieval evaluation harness (stdlib + membridge only).

Seeds a throwaway home with scripts/eval/corpus.jsonl, runs every query in
scripts/eval/queries.jsonl through recall_index(), and reports recall@k, MRR,
zero-hit rate and negative-query false positives.

Usage:
    python scripts/eval_retrieval.py            # human-readable report
    python scripts/eval_retrieval.py --json     # machine-readable summary
    python scripts/eval_retrieval.py --verbose  # per-query hit/miss lines
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from membridge.config import MemBridgePaths  # noqa: E402
from membridge.daemon.transactions import TransactionManager  # noqa: E402
from membridge.models import MemoryDraft  # noqa: E402
from membridge.retrieval.search import recall_index  # noqa: E402
from membridge.storage.index_db import connect_index_db  # noqa: E402
from membridge.storage.state_db import connect_state_db  # noqa: E402
from membridge.storage.vault import init_vault  # noqa: E402

EVAL_SCOPE = "project/eval"
KS = (1, 3, 5)
DEFAULT_CORPUS = ROOT / "scripts" / "eval" / "corpus.jsonl"
DEFAULT_QUERIES = ROOT / "scripts" / "eval" / "queries.jsonl"


class EvalHome:
    """Ephemeral MemBridge home; closes sqlite handles before cleanup (Windows)."""

    def __init__(self, tmp_dir: Path) -> None:
        self.paths = MemBridgePaths(tmp_dir)
        self.paths.ensure_dirs()
        init_vault(self.paths.vault_dir)
        self.state_conn = connect_state_db(self.paths.state_db_path)
        self.index_conn, self.vec_loaded = connect_index_db(
            self.paths.index_db_path, require_vec=False
        )
        self.tx = TransactionManager(
            self.paths, self.state_conn, self.index_conn, vec_loaded=self.vec_loaded
        )

    def close(self) -> None:
        for conn in (self.index_conn, self.state_conn):
            try:
                conn.close()
            except Exception:
                pass

    def seed(self, corpus: list[dict[str, Any]]) -> dict[str, str]:
        """Commit the corpus; return fixture id -> memory id."""
        id_map: dict[str, str] = {}
        for entry in corpus:
            fixture_id = str(entry["id"])
            draft = MemoryDraft(
                scope=str(entry.get("scope") or EVAL_SCOPE),
                summary=str(entry["summary"]),
                body=str(entry.get("body") or entry["summary"]),
            )
            res = self.tx.commit_add(draft, idempotency_key=f"eval:{fixture_id}", source_channel="cli")
            id_map[fixture_id] = res.memory_id
        return id_map

    def run_query(self, query: str, *, limit: int) -> list[dict[str, Any]]:
        return recall_index(
            self.state_conn,
            self.index_conn,
            query=query,
            allowed_scopes={EVAL_SCOPE},
            limit=limit,
        )


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"{path}:{line_no}: invalid JSON: {exc}") from exc
        if not isinstance(item, dict):
            raise SystemExit(f"{path}:{line_no}: expected a JSON object")
        rows.append(item)
    return rows


def evaluate(
    home: EvalHome,
    queries: list[dict[str, Any]],
    id_map: dict[str, str],
    *,
    k_max: int = max(KS),
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    details: list[dict[str, Any]] = []
    for q in queries:
        expect = [id_map[str(e)] for e in q.get("expect") or [] if str(e) in id_map]
        hits = home.run_query(str(q["query"]), limit=k_max)
        ranked = [str(h["id"]) for h in hits]
        rank: int | None = None
        for pos, mid in enumerate(ranked, start=1):
            if mid in expect:
                rank = pos
                break
        details.append(
            {
                "id": q["id"],
                "lang": q.get("lang", "?"),
                "style": q.get("style", "?"),
                "query": q["query"],
                "expect": q.get("expect") or [],
                "num_results": len(ranked),
                "rank": rank,
                "top_summary": hits[0]["summary"] if hits else None,
            }
        )

    positives = [d for d in details if d["style"] != "negative" and d["expect"]]
    negatives = [d for d in details if d["style"] == "negative"]

    def _rate(rows: list[dict[str, Any]], fn) -> float:
        return round(sum(1 for r in rows if fn(r)) / len(rows), 4) if rows else 0.0

    summary: dict[str, Any] = {
        "queries": len(details),
        "positive_queries": len(positives),
        "negative_queries": len(negatives),
        "recall@1": _rate(positives, lambda r: r["rank"] is not None and r["rank"] <= 1),
        "recall@3": _rate(positives, lambda r: r["rank"] is not None and r["rank"] <= 3),
        "recall@5": _rate(positives, lambda r: r["rank"] is not None and r["rank"] <= 5),
        "mrr": round(
            sum(1.0 / r["rank"] for r in positives if r["rank"]) / len(positives), 4
        )
        if positives
        else 0.0,
        "zero_hit_rate": _rate(positives, lambda r: r["num_results"] == 0),
        "negative_false_positive_rate": _rate(negatives, lambda r: r["num_results"] > 0),
        "mean_results": round(
            sum(d["num_results"] for d in details) / len(details), 2
        )
        if details
        else 0.0,
        "by_group": {},
    }
    groups: dict[str, list[dict[str, Any]]] = {}
    for d in positives:
        groups.setdefault(f"{d['lang']}/{d['style']}", []).append(d)
    for name, rows in sorted(groups.items()):
        summary["by_group"][name] = {
            "n": len(rows),
            "recall@1": _rate(rows, lambda r: r["rank"] is not None and r["rank"] <= 1),
            "recall@5": _rate(rows, lambda r: r["rank"] is not None and r["rank"] <= 5),
            "zero_hit_rate": _rate(rows, lambda r: r["num_results"] == 0),
        }
    return details, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate MemBridge recall_index retrieval quality")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--json", action="store_true", help="Print only the summary JSON")
    parser.add_argument("--verbose", action="store_true", help="Print one line per query")
    parser.add_argument(
        "--min-recall5",
        type=float,
        default=None,
        help="Exit non-zero if recall@5 is below this threshold (CI gate, e.g. 0.9)",
    )
    args = parser.parse_args(argv)

    corpus = load_jsonl(args.corpus)
    queries = load_jsonl(args.queries)
    with tempfile.TemporaryDirectory(prefix="membridge_eval_", ignore_cleanup_errors=True) as tmp:
        home = EvalHome(Path(tmp))
        try:
            id_map = home.seed(corpus)
            details, summary = evaluate(home, queries, id_map)
        finally:
            home.close()

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        if args.verbose:
            for d in details:
                if d["style"] == "negative":
                    verdict = "NEG-OK" if d["num_results"] == 0 else "NEG-FP"
                else:
                    verdict = f"rank={d['rank']}" if d["rank"] else "MISS"
                print(f"[{verdict:6}] {d['id']:16} n={d['num_results']}  {d['query']}")
            print()

        print("MemBridge retrieval eval")
        print(f"  corpus={args.corpus.name} queries={summary['queries']} "
              f"(positive={summary['positive_queries']}, negative={summary['negative_queries']})")
        print(f"  recall@1={summary['recall@1']:.1%}  recall@3={summary['recall@3']:.1%}  "
              f"recall@5={summary['recall@5']:.1%}  MRR={summary['mrr']:.3f}")
        print(f"  zero_hit_rate={summary['zero_hit_rate']:.1%}  "
              f"negative_fp_rate={summary['negative_false_positive_rate']:.1%}  "
              f"mean_results={summary['mean_results']}")
        for name, g in summary["by_group"].items():
            print(f"  [{name:16}] n={g['n']:2}  recall@1={g['recall@1']:.1%}  "
                  f"recall@5={g['recall@5']:.1%}  zero_hit={g['zero_hit_rate']:.1%}")

    if args.min_recall5 is not None and summary["recall@5"] < args.min_recall5:
        print(
            f"FAIL: recall@5 {summary['recall@5']:.4f} < --min-recall5 {args.min_recall5:.4f}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
