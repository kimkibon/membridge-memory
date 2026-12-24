#!/usr/bin/env python3
"""MemBridge decision-memory evaluation harness (kind='decision').

Seeds scripts/eval/decisions_corpus.jsonl (decisions + distractor atoms) into a throwaway
home and runs scripts/eval/decision_queries.jsonl through recall_index():
- recall@k of the expected decision,
- structured-field recovery (chosen / alternatives / rationale / revisit_if assertions on the top hit),
- zero-hit rate and negative-query false positives.

Usage:
    python scripts/eval_decisions.py [--min-recall5 0.9] [--min-field 0.9] [--verbose]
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
DEFAULT_CORPUS = ROOT / "scripts" / "eval" / "decisions_corpus.jsonl"
DEFAULT_QUERIES = ROOT / "scripts" / "eval" / "decision_queries.jsonl"


class EvalHome:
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
        id_map: dict[str, str] = {}
        for entry in corpus:
            fixture_id = str(entry["id"])
            scope = str(entry.get("scope") or EVAL_SCOPE)
            decision = entry.get("decision")
            draft = MemoryDraft(
                scope=scope,
                summary=str(entry["summary"]),
                body=str(entry.get("body") or entry["summary"]),
                kind="decision" if isinstance(decision, dict) else "atom",
                decision=decision if isinstance(decision, dict) else None,
            )
            res = self.tx.commit_add(
                draft, idempotency_key=f"eval:{fixture_id}", source_channel="cli"
            )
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


def _field_text(decision: dict[str, Any], field: str) -> str:
    if field in ("alternatives", "alternatives2"):
        parts: list[str] = []
        for alt in decision.get("alternatives") or []:
            if isinstance(alt, dict):
                parts.extend(str(alt.get(k) or "") for k in ("option", "why_not"))
        return " ".join(parts)
    if field == "revisit_if":
        return " ".join(str(x) for x in (decision.get("revisit_if") or []))
    return str(decision.get(field) or "")


def evaluate(
    home: EvalHome,
    queries: list[dict[str, Any]],
    id_map: dict[str, str],
    *,
    k_max: int = 5,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    details: list[dict[str, Any]] = []
    assertions_total = 0
    assertions_ok = 0
    for q in queries:
        expect_fixture = q.get("expect")
        target = id_map.get(str(expect_fixture)) if expect_fixture else None
        hits = home.run_query(str(q["query"]), limit=k_max)
        ranked = [str(h["id"]) for h in hits]
        rank: int | None = None
        if target is not None:
            for pos, mid in enumerate(ranked, start=1):
                if mid == target:
                    rank = pos
                    break
        top = hits[0] if hits else None
        top_decision = (top or {}).get("decision") or {}
        field_results: dict[str, bool] = {}
        for field, needle in (q.get("fields") or {}).items():
            assertions_total += 1
            ok = bool(top and rank == 1 and str(needle).lower() in _field_text(top_decision, field).lower())
            if ok:
                assertions_ok += 1
            field_results[field] = ok
        details.append(
            {
                "id": q["id"],
                "query": q["query"],
                "expect": expect_fixture,
                "num_results": len(ranked),
                "rank": rank,
                "field_results": field_results,
                "top_kind": (top or {}).get("kind"),
                "top_summary": (top or {}).get("summary"),
            }
        )

    positives = [d for d in details if d["expect"]]
    negatives = [d for d in details if not d["expect"]]

    def _rate(rows: list[dict[str, Any]], fn) -> float:
        return round(sum(1 for r in rows if fn(r)) / len(rows), 4) if rows else 0.0

    summary: dict[str, Any] = {
        "queries": len(details),
        "positive_queries": len(positives),
        "negative_queries": len(negatives),
        "recall@1": _rate(positives, lambda r: r["rank"] == 1),
        "recall@3": _rate(positives, lambda r: r["rank"] is not None and r["rank"] <= 3),
        "recall@5": _rate(positives, lambda r: r["rank"] is not None and r["rank"] <= 5),
        "mrr": round(
            sum(1.0 / r["rank"] for r in positives if r["rank"]) / len(positives), 4
        )
        if positives
        else 0.0,
        "zero_hit_rate": _rate(positives, lambda r: r["num_results"] == 0),
        "field_assertion_recall": round(assertions_ok / assertions_total, 4) if assertions_total else 1.0,
        "field_assertions": [assertions_ok, assertions_total],
        "negative_false_positive_rate": _rate(negatives, lambda r: r["num_results"] > 0),
        "mean_results": round(sum(d["num_results"] for d in details) / len(details), 2)
        if details
        else 0.0,
    }
    return details, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate MemBridge decision-kind retrieval and field recovery")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--min-recall5", type=float, default=None)
    parser.add_argument("--min-field", type=float, default=None, help="Minimum field_assertion_recall")
    args = parser.parse_args(argv)

    corpus = load_jsonl(args.corpus)
    queries = load_jsonl(args.queries)
    with tempfile.TemporaryDirectory(prefix="membridge_eval_decisions_", ignore_cleanup_errors=True) as tmp:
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
                if d["expect"]:
                    verdict = f"rank={d['rank']}" if d["rank"] else "MISS"
                else:
                    verdict = "NEG-OK" if d["num_results"] == 0 else "NEG-FP"
                failed = [k for k, ok in d["field_results"].items() if not ok]
                extra = f" fields_fail={failed}" if failed else ""
                print(f"[{verdict:7}] {d['id']:16} n={d['num_results']}{extra}  {d['query']}")
            print()

        print("MemBridge decision eval")
        print(f"  corpus={args.corpus.name} queries={summary['queries']} "
              f"(positive={summary['positive_queries']}, negative={summary['negative_queries']})")
        print(f"  recall@1={summary['recall@1']:.1%}  recall@3={summary['recall@3']:.1%}  "
              f"recall@5={summary['recall@5']:.1%}  MRR={summary['mrr']:.3f}")
        print(f"  field_assertion_recall={summary['field_assertion_recall']:.1%} "
              f"({summary['field_assertions'][0]}/{summary['field_assertions'][1]})  "
              f"zero_hit_rate={summary['zero_hit_rate']:.1%}  "
              f"negative_fp_rate={summary['negative_false_positive_rate']:.1%}")

    rc = 0
    if args.min_recall5 is not None and summary["recall@5"] < args.min_recall5:
        print(f"FAIL: recall@5 {summary['recall@5']:.4f} < {args.min_recall5:.4f}", file=sys.stderr)
        rc = 1
    if args.min_field is not None and summary["field_assertion_recall"] < args.min_field:
        print(
            f"FAIL: field_assertion_recall {summary['field_assertion_recall']:.4f} < {args.min_field:.4f}",
            file=sys.stderr,
        )
        rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
