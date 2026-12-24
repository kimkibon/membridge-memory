#!/usr/bin/env python3
"""MemBridge stage-3 synthesis eval harness.

For each scenario in scripts/eval/synthesis_corpus.jsonl (fresh home):
- seed decisions in the scenario scope (including excluded external_untrusted ones),
- run daemon.synthesize(scope, dry_run=True) and check synthesizer mode, eligible source set,
  criteria coverage, body citations of every eligible source,
- queue -> approve_pending_revision and verify kind='synthesis', synthesis_sources rows,
  derived_from edges, vault frontmatter, and the CORE_PROFILE.md "Judgment Criteria" section,
- LLM scenarios call a local OpenAI-compatible mock server with scripted responses
  (success parsed into criteria; invalid content -> deferred without heuristic fallback).

Usage:
    python scripts/eval_synthesis.py [--min-accuracy 0.9] [--min-criteria 0.9] [--verbose]
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from membridge.config import MemBridgePaths, load_config  # noqa: E402
from membridge.daemon.core import MemBridgeDaemon  # noqa: E402
from membridge.models import MemoryDraft  # noqa: E402
from membridge.security.gate import approve_pending_revision  # noqa: E402
from membridge.storage.vault import parse_vault_markdown  # noqa: E402

DEFAULT_CORPUS = ROOT / "scripts" / "eval" / "synthesis_corpus.jsonl"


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


class MockSynthServer:
    """Scripted /chat/completions server keyed by the scope in the user payload."""

    def __init__(self, scenarios: list[dict[str, Any]]) -> None:
        self.by_scope = {str(s["scope"]): s for s in scenarios if s.get("mode") == "llm"}
        self.calls: list[dict[str, Any]] = []
        self.unmatched = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8")
                body = json.loads(raw)
                outer.calls.append(body)
                try:
                    payload = json.loads(body["messages"][-1]["content"])
                    scope = str(payload.get("scope", ""))
                except Exception:
                    scope = ""
                scenario = outer.by_scope.get(scope)
                if scenario is None:
                    outer.unmatched += 1
                    content = "{}"
                elif "llm_content" in scenario:
                    content = str(scenario["llm_content"])
                else:
                    content = json.dumps(scenario.get("llm_response") or {}, ensure_ascii=False)
                resp = {
                    "choices": [{"message": {"content": content}}],
                    "usage": {"total_tokens": 40},
                }
                encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def run_scenario(scenario: dict[str, Any], mock_base_url: str) -> tuple[bool, dict[str, Any]]:
    scope = str(scenario["scope"])
    expect = scenario.get("expect") or {}
    is_llm = str(scenario.get("mode")) == "llm"
    detail: dict[str, Any] = {
        "id": scenario["id"],
        "mode": "llm" if is_llm else "heuristic",
        "criteria_ok": 0,
        "criteria_total": 0,
        "cited": 0,
        "citable": 0,
        "errors": [],
    }
    errors: list[str] = detail["errors"]

    with tempfile.TemporaryDirectory(prefix="membridge_eval_synth_", ignore_cleanup_errors=True) as tmp:
        paths = MemBridgePaths(Path(tmp))
        cfg = load_config(home=paths.home)
        if is_llm:
            cfg.judge.mode = "openai_compatible"
            cfg.judge.provider = "openai_compatible"
            cfg.judge.base_url = mock_base_url
            cfg.judge.model_id = "mock-synth"
            cfg.judge.max_retries = 0
            cfg.judge.timeout_seconds = 5
            cfg.judge.daily_token_limit = 100000
            cfg.judge.api_key_env = ""
        daemon = MemBridgeDaemon(paths, config=cfg)
        try:
            eligible_ids: list[str] = []
            excluded_ids: list[str] = []
            for i, d in enumerate(scenario.get("decisions") or []):
                res = daemon.tx.commit_add(
                    MemoryDraft(
                        scope=scope,
                        summary=str(d["summary"]),
                        body=str(d.get("body") or d["summary"]),
                        kind="decision",
                        trust_level=str(d.get("trust_level", "user_direct")),
                        decision=d["decision"],
                    ),
                    idempotency_key=f"eval-{scenario['id']}-{i}",
                )
                if str(d.get("trust_level", "user_direct")) == "external_untrusted":
                    excluded_ids.append(res.memory_id)
                else:
                    eligible_ids.append(res.memory_id)

            if expect.get("deferred"):
                res = daemon.synthesize(scope)
                if res.get("status") != "deferred":
                    errors.append(f"expected deferred, got {res.get('status')}")
                if not str(res.get("reason", "")).startswith(str(expect.get("reason_prefix", ""))):
                    errors.append(f"deferred reason {res.get('reason')} != {expect.get('reason_prefix')}")
                if daemon.state_conn.execute(
                    "SELECT COUNT(*) AS c FROM memory_state WHERE kind = 'synthesis'"
                ).fetchone()["c"] != 0:
                    errors.append("deferred scenario must not create synthesis memory")
                return not errors, detail

            preview = daemon.synthesize(scope, dry_run=True)
            if preview.get("status") != "preview":
                errors.append(f"preview status {preview.get('status')} ({preview.get('reason')})")
                return False, detail
            if preview.get("synthesizer") != expect.get("synthesizer"):
                errors.append(
                    f"synthesizer {preview.get('synthesizer')} != {expect.get('synthesizer')}"
                )
            src_ids = {s["id"] for s in preview.get("sources") or []}
            if len(src_ids) != int(expect.get("eligible", len(eligible_ids))) or not src_ids <= set(eligible_ids):
                errors.append(f"eligible sources mismatch: {sorted(src_ids)}")
            if any(eid in src_ids for eid in excluded_ids):
                errors.append("external_untrusted source leaked into synthesis sources")
            candidate = preview.get("candidate") or {}
            criteria = [str(c) for c in candidate.get("criteria") or []]
            for term in expect.get("criteria_include") or []:
                detail["criteria_total"] += 1
                if any(str(term).lower() in c.lower() for c in criteria):
                    detail["criteria_ok"] += 1
                else:
                    errors.append(f"criteria missing {term!r} in {criteria}")
            if expect.get("summary_contains") and str(expect["summary_contains"]) not in str(candidate.get("summary", "")):
                errors.append(f"summary missing {expect['summary_contains']!r}")
            if expect.get("require_citations", True):
                body = str(candidate.get("body", ""))
                for mid in eligible_ids:
                    detail["citable"] += 1
                    if mid in body:
                        detail["cited"] += 1
                    else:
                        errors.append(f"body does not cite source {mid}")

            queued = daemon.synthesize(scope)
            if queued.get("status") != "queued_for_approval":
                errors.append(f"queue status {queued.get('status')} ({queued.get('reason')})")
                return False, detail
            approved = approve_pending_revision(
                daemon.tx,
                revision_id=queued["revision_id"],
                allowed_scopes={scope, "global/user"},
            )
            if approved.get("status") != "approved":
                errors.append(f"approve status {approved.get('status')}")
                return False, detail
            syn_id = approved["memory_id"]
            row = daemon.state_conn.execute(
                "SELECT kind, summary FROM memory_state WHERE id = ?", (syn_id,)
            ).fetchone()
            if row is None or str(row["kind"]) != "synthesis":
                errors.append("approved memory is not kind=synthesis")
            ss_count = daemon.state_conn.execute(
                "SELECT COUNT(*) AS c FROM synthesis_sources WHERE synthesis_id = ?", (syn_id,)
            ).fetchone()["c"]
            if int(ss_count) != len(eligible_ids):
                errors.append(f"synthesis_sources {ss_count} != {len(eligible_ids)}")
            edge_count = daemon.state_conn.execute(
                "SELECT COUNT(*) AS c FROM memory_edges WHERE source_id = ? AND relation = 'derived_from'",
                (syn_id,),
            ).fetchone()["c"]
            if int(edge_count) != len(eligible_ids):
                errors.append(f"derived_from edges {edge_count} != {len(eligible_ids)}")
            vrow = daemon.state_conn.execute(
                "SELECT source_path FROM memory_state WHERE id = ?", (syn_id,)
            ).fetchone()
            meta, _ = parse_vault_markdown(paths.vault_dir / str(vrow["source_path"]))
            if len(meta.get("synthesis_sources") or []) != len(eligible_ids):
                errors.append("vault frontmatter synthesis_sources mismatch")

            daemon.refresh_profiles([scope])
            prof_path = next(paths.profiles_dir.rglob("CORE_PROFILE.md"))
            text = prof_path.read_text(encoding="utf-8")
            if "## Judgment Criteria (synthesis)" not in text:
                errors.append("profile missing Judgment Criteria section")
            if str(row["summary"]) not in text:
                errors.append("profile missing synthesis summary")
            detail["synthesis_id"] = syn_id
            return not errors, detail
        finally:
            daemon.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate MemBridge stage-3 synthesis pipeline")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--min-accuracy", type=float, default=None)
    parser.add_argument("--min-criteria", type=float, default=None)
    parser.add_argument("--min-citations", type=float, default=None)
    args = parser.parse_args(argv)

    scenarios = load_jsonl(args.corpus)
    server = MockSynthServer(scenarios)
    server.start()
    details: list[dict[str, Any]] = []
    try:
        for scenario in scenarios:
            ok, detail = run_scenario(scenario, server.base_url)
            detail["ok"] = ok
            details.append(detail)
    finally:
        server.stop()

    passed = sum(1 for d in details if d["ok"])
    crit_ok = sum(d["criteria_ok"] for d in details)
    crit_total = sum(d["criteria_total"] for d in details)
    cited = sum(d["cited"] for d in details)
    citable = sum(d["citable"] for d in details)
    summary: dict[str, Any] = {
        "scenarios": len(details),
        "passed": passed,
        "accuracy": round(passed / len(details), 4) if details else 0.0,
        "criteria_assertions": [crit_ok, crit_total],
        "criteria_recall": round(crit_ok / crit_total, 4) if crit_total else 1.0,
        "citation_coverage": round(cited / citable, 4) if citable else 1.0,
        "llm_calls": len(server.calls),
        "unmatched_requests": server.unmatched,
    }

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        if args.verbose:
            for d in details:
                print(
                    f"[{'OK' if d['ok'] else 'FAIL':4}] {d['id']:16} mode={d['mode']:9} "
                    f"criteria={d['criteria_ok']}/{d['criteria_total']} "
                    f"cited={d['cited']}/{d['citable']}"
                )
                for e in d["errors"]:
                    print(f"        - {e}")
            print()
        print("MemBridge synthesis eval (stage 3)")
        print(
            f"  scenarios={summary['scenarios']} accuracy={summary['accuracy']:.1%} "
            f"({passed}/{len(details)})"
        )
        print(
            f"  criteria_recall={summary['criteria_recall']:.1%} "
            f"({crit_ok}/{crit_total})  citation_coverage={summary['citation_coverage']:.1%} "
            f"({cited}/{citable})  llm_calls={summary['llm_calls']} "
            f"unmatched={summary['unmatched_requests']}"
        )

    rc = 0
    if args.min_accuracy is not None and summary["accuracy"] < args.min_accuracy:
        print(f"FAIL: accuracy {summary['accuracy']:.4f} < {args.min_accuracy:.4f}", file=sys.stderr)
        rc = 1
    if args.min_criteria is not None and summary["criteria_recall"] < args.min_criteria:
        print(f"FAIL: criteria_recall {summary['criteria_recall']:.4f} < {args.min_criteria:.4f}", file=sys.stderr)
        rc = 1
    if args.min_citations is not None and summary["citation_coverage"] < args.min_citations:
        print(f"FAIL: citation_coverage {summary['citation_coverage']:.4f} < {args.min_citations:.4f}", file=sys.stderr)
        rc = 1
    if summary["unmatched_requests"]:
        print(f"FAIL: {summary['unmatched_requests']} unmatched mock requests", file=sys.stderr)
        rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
