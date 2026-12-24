#!/usr/bin/env python3
"""MemBridge LLM Judge extraction pipeline eval harness (scripted mock LLM).

Feeds scripts/eval/judge_records.jsonl through the real path
WAL append -> WALConsolidator.flush -> LLMJudge (urllib HTTP to a local OpenAI-compatible
mock server) -> coerce_candidates -> commit / deferred_judge, then checks:
- expected outcome per record (committed decision / committed atom / deferred),
- decision structured-field recovery (chosen/alternatives/rationale/revisit_if) and atom summary,
- deferred records kept in deferred_judge when the model output is invalid/empty.

The mock server returns scripted `llm_candidates` / `llm_content`, so this measures the
pipeline contract (prompt payload, parse, validation, commit, defer) rather than real model IQ.

Usage:
    python scripts/eval_judge.py [--min-accuracy 0.9] [--min-field 0.9] [--verbose]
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
from membridge.security.gate import append_wal_event  # noqa: E402

EVAL_SCOPE = "project/eval"
DEFAULT_RECORDS = ROOT / "scripts" / "eval" / "judge_records.jsonl"
TOKENS_PER_CALL = 25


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


class MockJudgeServer:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = records
        self.calls: list[dict[str, Any]] = []
        self.unmatched = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw)
                outer.calls.append(body)
                try:
                    user_payload = json.loads(body["messages"][-1]["content"])
                    sent_text = str(user_payload.get("text", "")).strip()
                except Exception:
                    sent_text = ""
                matched = next(
                    (r for r in outer.records if str(r["text"]).strip() == sent_text), None
                )
                if matched is None:
                    outer.unmatched += 1
                    content = json.dumps({"candidates": []})
                elif "llm_content" in matched:
                    content = str(matched["llm_content"])
                else:
                    content = json.dumps(
                        {"candidates": matched.get("llm_candidates") or []},
                        ensure_ascii=False,
                    )
                payload = {
                    "choices": [{"message": {"content": content}}],
                    "usage": {"total_tokens": TOKENS_PER_CALL},
                }
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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


def _field_text(decision: dict[str, Any], field: str) -> str:
    if field == "alternatives":
        parts: list[str] = []
        for alt in decision.get("alternatives") or []:
            if isinstance(alt, dict):
                parts.extend(str(alt.get(k) or "") for k in ("option", "why_not"))
        return " ".join(parts)
    if field == "revisit_if":
        return " ".join(str(x) for x in (decision.get("revisit_if") or []))
    return str(decision.get(field) or "")


def evaluate(
    records: list[dict[str, Any]], report: dict[str, Any], daemon: MemBridgeDaemon
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    details: list[dict[str, Any]] = []
    assertions_total = 0
    assertions_ok = 0
    correct = 0
    committed = 0
    deferred_expected = 0
    deferred_seen = 0

    rows = daemon.state_conn.execute(
        "SELECT id, kind, summary, decision_json FROM memory_state"
    ).fetchall()
    by_summary = {str(r["summary"]): r for r in rows}
    deferred_rows = daemon.state_conn.execute(
        "SELECT event_id, record_json, last_error FROM deferred_judge"
    ).fetchall()
    deferred_texts = [str(r["record_json"]) for r in deferred_rows]

    for rec in records:
        expect = rec.get("expect") or {}
        want_status = str(expect.get("status", "committed"))
        detail: dict[str, Any] = {
            "id": rec["id"],
            "expect": want_status,
            "kind_ok": None,
            "summary_ok": None,
            "field_results": {},
            "ok": False,
        }
        if want_status == "deferred":
            deferred_expected += 1
            parked = any(str(rec["text"]).strip() in t for t in deferred_texts)
            if parked:
                deferred_seen += 1
                detail["ok"] = True
            details.append(detail)
            continue

        committed += 1
        row = by_summary.get(str(expect.get("summary", "")))
        if row is None:
            details.append(detail)
            continue
        detail["kind_ok"] = str(row["kind"]) == str(expect.get("kind", "atom"))
        detail["summary_ok"] = True
        all_fields_ok = True
        if str(row["kind"]) == "decision":
            decision = json.loads(str(row["decision_json"] or "{}"))
            for field, needle in (expect.get("fields") or {}).items():
                assertions_total += 1
                ok = str(needle).lower() in _field_text(decision, field).lower()
                if ok:
                    assertions_ok += 1
                else:
                    all_fields_ok = False
                detail["field_results"][field] = ok
        detail["ok"] = bool(detail["kind_ok"] and detail["summary_ok"] and all_fields_ok)
        if detail["ok"]:
            correct += 1
        details.append(detail)

    total = len(records)
    summary: dict[str, Any] = {
        "records": total,
        "committed_expected": committed,
        "deferred_expected": deferred_expected,
        "committed_correct": correct,
        "deferred_ok": deferred_seen,
        "accuracy": round((correct + deferred_seen) / total, 4) if total else 0.0,
        "field_assertion_recall": round(assertions_ok / assertions_total, 4)
        if assertions_total
        else 1.0,
        "field_assertions": [assertions_ok, assertions_total],
        "llm_calls": int(report.get("processed_events", 0)),
        "committed_ids_total": len(report.get("committed_ids") or []),
        "deferred_remaining": int(report.get("deferred_remaining", 0)),
    }
    return details, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate LLM judge extraction pipeline with scripted mock LLM")
    parser.add_argument("--records", type=Path, default=DEFAULT_RECORDS)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--min-accuracy", type=float, default=None)
    parser.add_argument("--min-field", type=float, default=None, help="Minimum field_assertion_recall")
    args = parser.parse_args(argv)

    records = load_jsonl(args.records)
    server = MockJudgeServer(records)
    server.start()
    try:
        with tempfile.TemporaryDirectory(prefix="membridge_eval_judge_", ignore_cleanup_errors=True) as tmp:
            paths = MemBridgePaths(Path(tmp))
            cfg = load_config(home=paths.home)
            cfg.judge.mode = "openai_compatible"
            cfg.judge.provider = "openai_compatible"
            cfg.judge.base_url = server.base_url
            cfg.judge.model_id = "mock-judge"
            cfg.judge.max_retries = 0
            cfg.judge.timeout_seconds = 5
            cfg.judge.daily_token_limit = 1000000
            cfg.judge.api_key_env = ""
            daemon = MemBridgeDaemon(paths, config=cfg)
            try:
                session_id = "eval_judge_session"
                for rec in records:
                    append_wal_event(
                        paths,
                        session_id=session_id,
                        scope=EVAL_SCOPE,
                        role=str(rec.get("role", "user")),
                        tainted=False,
                        text=str(rec["text"]),
                    )
                report = daemon.flush_wal()
                details, summary = evaluate(records, report, daemon)
            finally:
                daemon.close()
    finally:
        server.stop()

    summary["unmatched_requests"] = server.unmatched

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        if args.verbose:
            for d in details:
                failed = [k for k, ok in d["field_results"].items() if not ok]
                extra = f" fields_fail={failed}" if failed else ""
                print(f"[{'OK' if d['ok'] else 'FAIL':4}] {d['id']:22} expect={d['expect']}{extra}")
            print()
        print("MemBridge judge pipeline eval (scripted mock LLM)")
        print(f"  records={summary['records']} accuracy={summary['accuracy']:.1%} "
              f"(committed {summary['committed_correct']}/{summary['committed_expected']}, "
              f"deferred {summary['deferred_ok']}/{summary['deferred_expected']})")
        print(f"  field_assertion_recall={summary['field_assertion_recall']:.1%} "
              f"({summary['field_assertions'][0]}/{summary['field_assertions'][1]})  "
              f"deferred_remaining={summary['deferred_remaining']}  "
              f"unmatched_requests={summary['unmatched_requests']}")

    rc = 0
    if args.min_accuracy is not None and summary["accuracy"] < args.min_accuracy:
        print(f"FAIL: accuracy {summary['accuracy']:.4f} < {args.min_accuracy:.4f}", file=sys.stderr)
        rc = 1
    if args.min_field is not None and summary["field_assertion_recall"] < args.min_field:
        print(
            f"FAIL: field_assertion_recall {summary['field_assertion_recall']:.4f} < {args.min_field:.4f}",
            file=sys.stderr,
        )
        rc = 1
    if summary["unmatched_requests"]:
        print(f"FAIL: {summary['unmatched_requests']} judge requests had no fixture match", file=sys.stderr)
        rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
