from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from membridge.config import JudgeConfig, MemBridgePaths, load_config
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.llm_judge import JudgeDeferError, LLMJudge
from membridge.daemon.transactions import EmbeddingReindexError, ScopeForbiddenError
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.storage.snapshot import state_snapshot_path
from membridge.storage.state_db import connect_state_db


class _FakeEmbeddingProvider:
    provider_name = "fake"

    def __init__(self, model_id: str = "fake-model-v1", dim: int = 8) -> None:
        self.model_id = model_id
        self.dim = dim

    def embed(self, text: str):
        return b"\x00" * (self.dim * 4)


class TestV11JudgeAndReindex(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.paths = MemBridgePaths(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_config(self, text: str) -> Path:
        cfg = self.home / "config.yaml"
        cfg.write_text(text, encoding="utf-8")
        return cfg

    def _daemon(self, config_file: Path | None = None, **kw) -> MemBridgeDaemon:
        cfg = load_config(home=self.home, config_file=config_file)
        return MemBridgeDaemon(self.paths, config=cfg, **kw)

    # ── reindex / 임베딩 지문 ──
    def test_reindex_drift_detection_verify_and_cli(self) -> None:
        from membridge.cli.main import app as cli_app

        d = self._daemon()
        d.tx.commit_add(MemoryDraft(scope="project/A", summary="기억 하나", body="본문"), idempotency_key="r1")
        self.assertFalse(d.reindex_required)
        d.close()

        # 설정을 다른 모델/차원으로 변경 → 기존 인덱스 지문과 불일치 감지
        self._write_config(
            'embedding:\n  provider: ollama\n  model_id: bge-m3\n  dim: 768\n'
            '  base_url: "http://127.0.0.1:9"\n  timeout_seconds: 1\n'
        )
        d2 = self._daemon()
        try:
            self.assertTrue(d2.reindex_required)
            vs = d2.verify_vault()
            self.assertTrue(vs["reindex_required"])
            self.assertEqual(vs["embedding"]["indexed"]["model_id"], "default")
            self.assertEqual(vs["embedding"]["model_id"], "bge-m3")
            # dry-run은 변경 없이 계획만 반환
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_app(["--home", str(self.home), "reindex", "--dry-run"])
            out = json.loads(buf.getvalue())
            self.assertEqual(rc, 0)
            self.assertEqual(out["status"], "dry_run")
            self.assertTrue(out["reindex_required_before"])
            self.assertEqual(out["active_memories"], 1)
            # 실제 실행: 이 환경의 sqlite-vec 유무에 따라 명확한 오류 코드가 달라진다
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_app(["--home", str(self.home), "reindex"])
            out = json.loads(buf.getvalue())
            self.assertEqual(out["status"], "error")
            self.assertIn(out["error_code"], ("SQLITE_VEC_UNAVAILABLE", "EMBEDDING_FAILED"))
            self.assertEqual(rc, 1)
        finally:
            d2.close()

    def test_reindex_success_updates_fingerprint_and_failure_keeps_index(self) -> None:
        self._write_config('embedding:\n  provider: fake\n  model_id: fake-model-v2\n  dim: 8\n')
        d = self._daemon(embedding_provider=_FakeEmbeddingProvider("fake-model-v2", 8))
        d.tx.commit_add(MemoryDraft(scope="project/A", summary="재색인 대상", body="본문"), idempotency_key="r2")

        # vec_loaded=True로 가정하고 내부 블루-그린 재구축을 모의: 성공 시 지문 갱신
        d.vec_loaded = True
        d.reindex_required = True

        def fake_rebuild(*, stats=None, fail_on_embed_error=False):
            if stats is not None:
                stats.update({"active": 1, "archived": 0, "embedded": 1, "embed_failed": 0})
            d.tx.index_conn.execute(
                "INSERT OR REPLACE INTO index_meta(key, value) VALUES "
                "('embedding_model_id','fake-model-v2'),('embedding_dim','8'),('embedding_provider','fake')"
            )
            d.tx.index_conn.commit()
            d.tx.vec_loaded = True

        try:
            with mock.patch.object(d.tx, "_rebuild_index_blue_green", side_effect=fake_rebuild):
                res = d.reindex_embeddings()
            self.assertEqual(res["status"], "reindexed")
            self.assertFalse(res["reindex_required"])
            self.assertFalse(d.reindex_required)
            self.assertEqual(d.embedding_status()["indexed"]["model_id"], "fake-model-v2")

            d.reindex_required = True
            with mock.patch.object(
                d.tx, "_rebuild_index_blue_green", side_effect=EmbeddingReindexError("boom")
            ):
                res2 = d.reindex_embeddings()
            self.assertEqual(res2["status"], "error")
            self.assertEqual(res2["error_code"], "EMBEDDING_FAILED")
            self.assertTrue(d.reindex_required)
        finally:
            d.close()

    # ── host Judge 모드 ──
    def test_host_judge_queue_scope_and_submit(self) -> None:
        cfg = self._write_config('judge:\n  mode: host\n')
        d = self._daemon(config_file=cfg)
        try:
            self.assertEqual(d.judge_mode, "host")
            ad_a = MemBridgeMCPAdapter(d, project_id="A", agent_id="hermes")
            ad_b = MemBridgeMCPAdapter(d, project_id="B", agent_id="other")
            rec_a = ad_a.tool_remember(role="user", content="프로젝트 A 결정사항 데이터베이스", force=True, flush=True)
            rec_b = ad_b.tool_remember(role="user", content="프로젝트 B 비밀 결정사항", force=True, flush=True)
            self.assertEqual(d.judge_queue_count(), 2)
            self.assertIn(rec_a["meta"]["judge_mode"], ("host",))
            self.assertGreaterEqual(rec_a["meta"]["judge_pending_count"], 1)
            # 스코프 격리: A 세션은 B 대기열을 볼 수 없다
            q_a = ad_a.tool_list_judge_queue()
            ids_a = {r["event_id"] for r in q_a["records"]}
            q_b = ad_b.tool_list_judge_queue()
            ids_b = {r["event_id"] for r in q_b["records"]}
            self.assertEqual(len(ids_a), 1)
            self.assertEqual(len(ids_b), 1)
            self.assertTrue(ids_a.isdisjoint(ids_b))
            event_a = next(iter(ids_a))
            event_b = next(iter(ids_b))
            # 타 스코프 이벤트 제출 거부
            with self.assertRaises(ScopeForbiddenError):
                ad_a.tool_submit_judgments(
                    items=[{"event_id": event_b, "candidates": [{"action": "ADD", "summary": "x", "body": "y"}]}]
                )
            # 정상 제출: ADD 후보가 실제 기억으로 커밋된다
            before = d.state_conn.execute("SELECT COUNT(*) AS c FROM memory_state").fetchone()["c"]
            res = ad_a.tool_submit_judgments(
                items=[{
                    "event_id": event_a,
                    "candidates": [{
                        "action": "ADD",
                        "summary": "A 결정사항",
                        "body": "A 결정사항 데이터베이스",
                        "importance": 0.8,
                        "confidence": 0.9,
                    }],
                }]
            )
            self.assertEqual(res["results"][0]["status"], "applied")
            after = d.state_conn.execute("SELECT COUNT(*) AS c FROM memory_state").fetchone()["c"]
            self.assertEqual(after, before + 1)
            self.assertEqual(d.judge_queue_count(), 1)
            self.assertEqual(res["meta"]["judge_pending_count"], 1)
            # 잘못된 후보는 invalid_payload
            bad = ad_b.tool_submit_judgments(
                items=[{"event_id": event_b, "candidates": [{"action": "DELETE", "summary": "x"}]}]
            )
            self.assertEqual(bad["results"][0]["status"], "invalid_payload")
            self.assertEqual(d.judge_queue_count(), 1)
            # NOOP은 커밋 없이 큐에서 제거
            noop = ad_b.tool_submit_judgments(
                items=[{"event_id": event_b, "candidates": [{"action": "NOOP", "summary": "", "body": ""}]}]
            )
            self.assertEqual(noop["results"][0]["status"], "applied")
            self.assertEqual(d.judge_queue_count(), 0)
        finally:
            d.close()

    # ── openai_compatible LLM Judge ──
    def _run_judge_server(self, scenario: list[tuple[int, dict]]):
        calls: list[dict] = []
        state = {"i": 0}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                calls.append(json.loads(raw))
                code, payload = scenario[min(state["i"], len(scenario) - 1)]
                state["i"] += 1
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # silence
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, calls

    @staticmethod
    def _agent_wal_record(text: str) -> dict:
        return {
            "event_id": "evt1",
            "scope": "project/A",
            "role": "user",
            "tainted": False,
            "text": text,
            "edges": [],
        }

    def test_llm_judge_parses_json_and_masks_secret(self) -> None:
        content = json.dumps({
            "candidates": [{
                "action": "ADD",
                "summary": "DB 선택",
                "body": "PostgreSQL 사용 결정",
                "importance": 0.9,
                "confidence": 0.8,
                "reason": "사용자 결정",
            }]
        }, ensure_ascii=False)
        srv, calls = self._run_judge_server([
            (200, {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 42}})
        ])
        try:
            conn = connect_state_db(self.paths.state_db_path)
            try:
                cfg = JudgeConfig(
                    mode="openai_compatible", model_id="fake-llm",
                    base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                    timeout_seconds=3, max_retries=0, daily_token_limit=1000,
                )
                judge = LLMJudge(cfg, conn)
                secret = "sk-" + "A" * 40
                cands = judge(self._agent_wal_record(f"우리는 PostgreSQL을 쓰기로 결정했다 {secret}"))
                self.assertEqual(len(cands), 1)
                self.assertEqual(cands[0].action, "ADD")
                self.assertEqual(cands[0].summary, "DB 선택")
                self.assertAlmostEqual(cands[0].importance, 0.9)
                # 외부 전송 본문에 원문 시크릿이 그대로 나가지 않는다
                self.assertEqual(len(calls), 1)
                sent = json.dumps(calls[0], ensure_ascii=False)
                self.assertNotIn(secret, sent)
                self.assertIn("PostgreSQL", sent)
                self.assertEqual(judge._get_used(), 42)
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_llm_judge_retry_budget_and_defer(self) -> None:
        content = json.dumps({"candidates": [{"action": "ADD", "summary": "재시도 성공", "body": "본문"}]})
        srv, calls = self._run_judge_server([
            (500, {"error": "temporary"}),
            (200, {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 7}}),
            (200, {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 7}}),
        ])
        try:
            conn = connect_state_db(self.paths.state_db_path)
            try:
                cfg = JudgeConfig(
                    mode="openai_compatible", model_id="fake-llm",
                    base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                    timeout_seconds=3, max_retries=1, daily_token_limit=10,
                )
                judge = LLMJudge(cfg, conn)
                c1 = judge(self._agent_wal_record("첫 번째 기록"))
                self.assertEqual(c1[0].summary, "재시도 성공")
                self.assertEqual(len(calls), 2)  # 500 → 재시도 200
                self.assertEqual(judge._get_used(), 7)
                c2 = judge(self._agent_wal_record("두 번째 기록"))
                self.assertEqual(c2[0].summary, "재시도 성공")
                self.assertEqual(judge._get_used(), 14)
                # 예산 초과 → LLM 호출 없이 JudgeDeferError(레코드는 deferred_judge에 보류)
                calls_before = len(calls)
                with self.assertRaises(JudgeDeferError) as ctx:
                    judge(self._agent_wal_record("세 번째 기록은 보류"))
                self.assertEqual(len(calls), calls_before)
                self.assertEqual(ctx.exception.reason, "JUDGE_BUDGET_EXCEEDED")
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_llm_judge_malformed_output_defers(self) -> None:
        srv, calls = self._run_judge_server([
            (200, {"choices": [{"message": {"content": "not json at all"}}], "usage": {"total_tokens": 3}})
        ])
        try:
            conn = connect_state_db(self.paths.state_db_path)
            try:
                cfg = JudgeConfig(
                    mode="openai_compatible", model_id="fake-llm",
                    base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                    timeout_seconds=3, max_retries=0, daily_token_limit=100,
                )
                judge = LLMJudge(cfg, conn)
                with self.assertRaises(JudgeDeferError) as ctx:
                    judge(self._agent_wal_record("깨진 응답 보류 기록"))
                self.assertIn("JUDGE_PARSE_FAILED", ctx.exception.reason)
                self.assertEqual(len(calls), 1)
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
