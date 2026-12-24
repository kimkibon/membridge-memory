from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from membridge.cli.main import app as cli_app
from membridge.config import JudgeConfig, MemBridgePaths, load_config
from membridge.daemon.consolidator import JudgeCandidate
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.daemon.llm_judge import JudgeDeferError, LLMJudge, create_llm_judge
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.storage.state_db import connect_state_db


def _bad_judge(record):
    raise JudgeDeferError("JUDGE_CALL_FAILED: RuntimeError")


def _good_judge(record):
    return [
        JudgeCandidate(
            action="ADD",
            summary="재판정 성공 기억",
            body=str(record.get("text", "")),
            confidence=0.9,
            importance=0.5,
        )
    ]


class TestDeferredQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths, judge_fn=_bad_judge)
        self.adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")

    def tearDown(self) -> None:
        try:
            self.daemon.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def _remember(self, text: str) -> dict:
        return self.adapter.tool_remember(
            role="user", content=text, force=True, flush=True
        )

    def test_judge_failure_parks_record_survives_wal_rotation_and_retry_commits(self) -> None:
        res = self._remember("보류되어야 하는 원문 기록입니다")
        self.assertEqual(res["my_status"], "deferred")
        self.assertEqual(self.daemon.deferred_judge_count(), 1)
        row = self.daemon.state_conn.execute(
            "SELECT event_id, attempts, last_error, record_json FROM deferred_judge"
        ).fetchone()
        self.assertEqual(row["attempts"], 0)
        self.assertIn("JUDGE_ERROR", str(row["last_error"]))
        self.assertIn("보류되어야 하는 원문 기록입니다", str(row["record_json"]))
        marker = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM wal_commits WHERE idempotency_key LIKE '%:defer'"
        ).fetchone()
        self.assertEqual(marker["c"], 1)

        # WAL 회전으로 스테이징 파일이 비워져도 보류 원문은 deferred_judge에 남는다
        self.daemon.consolidator.wal_rotate_bytes = 1
        rep = self.daemon.flush_wal()
        self.assertTrue(rep["wal_rotated"])
        wal = self.paths.wal_dir / "stm_queue.jsonl"
        if wal.exists():
            self.assertEqual(wal.stat().st_size, 0)
        self.assertEqual(self.daemon.deferred_judge_count(), 1)

        self.daemon.consolidator.judge_fn = _good_judge
        rep2 = self.daemon.retry_deferred()
        self.assertEqual(rep2["processed_events"], 1)
        self.assertEqual(len(rep2["committed_ids"]), 1)
        self.assertEqual(rep2["deferred_remaining"], 0)
        self.assertEqual(self.daemon.deferred_judge_count(), 0)
        mem = self.daemon.state_conn.execute(
            "SELECT summary FROM memory_state WHERE id = ?", (rep2["committed_ids"][0],)
        ).fetchone()
        self.assertEqual(mem["summary"], "재판정 성공 기억")
        left = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM wal_commits WHERE idempotency_key LIKE '%:defer'"
        ).fetchone()
        self.assertEqual(left["c"], 0)
        self.assertEqual(self.adapter._meta()["judge_deferred_count"], 0)

    def test_all_defer_candidates_are_parked_then_retried(self) -> None:
        self.daemon.consolidator.judge_fn = lambda rec: [
            JudgeCandidate(action="DEFER", summary="", body="")
        ]
        res = self._remember("판정자가 보류한 기록입니다")
        self.assertEqual(res["my_status"], "deferred")
        row = self.daemon.state_conn.execute(
            "SELECT last_error FROM deferred_judge"
        ).fetchone()
        self.assertEqual(row["last_error"], "JUDGE_DEFERRED")

        self.daemon.consolidator.judge_fn = _good_judge
        rep = self.daemon.retry_deferred()
        self.assertEqual(len(rep["committed_ids"]), 1)
        self.assertEqual(rep["deferred_remaining"], 0)

    def test_retry_failure_increments_attempts_and_keeps_record(self) -> None:
        self._remember("재시도해도 실패하는 기록")
        rep = self.daemon.retry_deferred()
        self.assertEqual(rep["deferred"], 1)
        self.assertEqual(rep["deferred_remaining"], 1)
        row = self.daemon.state_conn.execute(
            "SELECT attempts, last_error FROM deferred_judge"
        ).fetchone()
        self.assertEqual(row["attempts"], 1)
        self.assertIn("JUDGE_ERROR", str(row["last_error"]))

    def test_cli_flush_wal_retry_deferred_offline(self) -> None:
        self._remember("CLI로 재판정할 보류 기록")
        self.daemon.close()

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_app(["--home", str(self.paths.home), "flush-wal", "--retry-deferred"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["processed_events"], 1)
        self.assertEqual(len(out["committed_ids"]), 1)
        self.assertEqual(out["deferred_remaining"], 0)

        self.daemon = MemBridgeDaemon(self.paths)  # heuristic judge (CLI default)
        row = self.daemon.state_conn.execute(
            "SELECT summary FROM memory_state WHERE id = ?", (out["committed_ids"][0],)
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["summary"], "CLI로 재판정할 보류 기록")
        self.assertEqual(self.daemon.deferred_judge_count(), 0)

    def test_host_judge_defer_candidate_is_parked_and_requeued_on_retry(self) -> None:
        cfg = load_config(home=self.paths.home)
        cfg.judge.mode = "host"
        self.daemon.close()
        self.daemon = MemBridgeDaemon(self.paths, config=cfg)
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        adapter.tool_remember(role="user", content="호스트 판정 보류 기록", force=True, flush=True)
        row = self.daemon.state_conn.execute(
            "SELECT event_id FROM judge_queue"
        ).fetchone()
        self.assertIsNotNone(row)
        event_id = str(row["event_id"])
        res = self.daemon.consolidator.submit_judgment(
            event_id, [{"action": "DEFER", "summary": "", "body": ""}]
        )
        self.assertEqual(res["status"], "deferred")
        self.assertEqual(self.daemon.deferred_judge_count(), 1)
        self.assertEqual(self.daemon.judge_queue_count(), 0)

        rep = self.daemon.retry_deferred()
        self.assertEqual(rep["judge_enqueued"], 1)
        self.assertEqual(rep["deferred_remaining"], 0)
        self.assertEqual(self.daemon.judge_queue_count(), 1)

    def test_purge_scrubs_deferred_judge_rows_of_source_event(self) -> None:
        from membridge.models import MemoryDraft

        res = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="purge 대상 기억", body="본문"),
            idempotency_key="purge_dec_src",
            event_id="evt_shared_purge",
        )
        self.daemon.state_conn.execute(
            "INSERT INTO deferred_judge(event_id, record_json, attempts, last_error, deferred_at, updated_at) "
            "VALUES ('evt_shared_purge', '{\"text\": \"x\"}', 0, '', 1, 1)"
        )
        self.assertEqual(self.daemon.deferred_judge_count(), 1)
        out = self.daemon.tx.purge_memory(res.memory_id)
        self.assertEqual(out["stage"], "done")
        self.assertEqual(self.daemon.deferred_judge_count(), 0)

    def test_ipc_flush_wal_retry_deferred_dispatch(self) -> None:
        self._remember("IPC로 재판정할 보류 기록")
        server = MemBridgeIPCServer(self.daemon, transport="tcp")
        server.start(background=True)
        try:
            client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
            first = client.call("flush_wal", {"retry_deferred": True, "limit": 5}, timeout=5.0)
            self.assertEqual(first["processed_events"], 1)
            self.assertEqual(first["deferred_remaining"], 1)  # 아직 실패하는 judge

            self.daemon.consolidator.judge_fn = _good_judge
            second = client.call("flush_wal", {"retry_deferred": True, "limit": 5}, timeout=5.0)
            self.assertEqual(len(second["committed_ids"]), 1)
            self.assertEqual(second["deferred_remaining"], 0)
        finally:
            server.stop()


class TestLLMJudgeV2(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.paths = MemBridgePaths(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _server(self, scenario: list[tuple[int, dict]]):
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

            def log_message(self, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, calls

    def test_provider_endpoint_defaults_and_config_key_env(self) -> None:
        conn = connect_state_db(self.paths.state_db_path)
        try:
            base = "http://127.0.0.1:11434/v1"
            ep = lambda **kw: LLMJudge(  # noqa: E731
                JudgeConfig(mode="openai_compatible", model_id="m", base_url=base, **kw), conn
            )._endpoint()
            self.assertEqual(ep(provider="ollama"), "http://127.0.0.1:11434/v1/chat/completions")
            self.assertEqual(ep(provider="openai"), "https://api.openai.com/v1/chat/completions")
            self.assertEqual(
                ep(provider="gemini"),
                "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            )
            self.assertEqual(ep(provider="openai_compatible"), base + "/chat/completions")
            custom = LLMJudge(
                JudgeConfig(
                    mode="openai_compatible",
                    provider="openai",
                    model_id="m",
                    base_url="http://localhost:9999/v1",
                ),
                conn,
            )
            self.assertEqual(custom._endpoint(), "http://localhost:9999/v1/chat/completions")
        finally:
            conn.close()

        (self.home / "config.yaml").write_text(
            "judge:\n  mode: openai_compatible\n  provider: gemini\n  model_id: g-model\n",
            encoding="utf-8",
        )
        cfg = load_config(home=self.home)
        self.assertEqual(cfg.judge.provider, "gemini")
        self.assertEqual(cfg.judge.api_key_env, "GEMINI_API_KEY")

        (self.home / "config.yaml").write_text(
            "judge:\n  mode: gemini\n  model_id: g-model\n", encoding="utf-8"
        )
        cfg2 = load_config(home=self.home)
        conn2 = connect_state_db(self.paths.state_db_path)
        try:
            j = create_llm_judge(cfg2.judge, conn2)
            self.assertIsNotNone(j)
            self.assertEqual(j.provider(), "gemini")  # type: ignore[attr-defined]
        finally:
            conn2.close()

    def test_related_memories_are_attached_and_masked(self) -> None:
        daemon = MemBridgeDaemon(self.paths)
        try:
            daemon.tx.commit_add(
                MemoryDraft(
                    scope="project/A",
                    summary="데이터베이스는 PostgreSQL 16으로 결정",
                    body="PostgreSQL 16 + pgvector를 쓰기로 했다",
                    kind="decision",
                    decision={"chosen": "PostgreSQL 16 + pgvector", "rationale": "pgvector"},
                ),
                idempotency_key="rel_seed",
            )
            content = json.dumps({"candidates": [{"action": "ADD", "summary": "새 사실", "body": "본문"}]})
            srv, calls = self._server(
                [(200, {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 5}})]
            )
            try:
                cfg = JudgeConfig(
                    mode="openai_compatible",
                    model_id="m",
                    base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                    timeout_seconds=3,
                    max_retries=0,
                    daily_token_limit=1000,
                )
                judge = LLMJudge(cfg, daemon.state_conn, index_conn=daemon.tx.index_conn)
                secret = "sk-" + "B" * 40
                judge(
                    {
                        "event_id": "e1",
                        "scope": "project/A",
                        "role": "user",
                        "tainted": False,
                        "text": f"PostgreSQL 결정을 다시 검토하자는 메모가 왔다 {secret}",
                        "edges": [],
                    }
                )
                self.assertEqual(len(calls), 1)
                sent = json.dumps(calls[0], ensure_ascii=False)
                self.assertNotIn(secret, sent)
                user_payload = json.loads(calls[0]["messages"][1]["content"])
                self.assertIn("related", user_payload)
                self.assertTrue(user_payload["related"])
                self.assertEqual(user_payload["related"][0]["kind"], "decision")
                self.assertIn("PostgreSQL", user_payload["related"][0]["summary"])
                self.assertIn("chosen", user_payload["related"][0])
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            daemon.close()

    def test_failure_after_retries_raises_defer_error(self) -> None:
        srv, calls = self._server([(500, {"error": "down"})])
        try:
            conn = connect_state_db(self.paths.state_db_path)
            try:
                cfg = JudgeConfig(
                    mode="openai_compatible",
                    model_id="m",
                    base_url=f"http://127.0.0.1:{srv.server_port}/v1",
                    timeout_seconds=3,
                    max_retries=1,
                    daily_token_limit=1000,
                )
                judge = LLMJudge(cfg, conn, sleep=lambda s: None)
                with self.assertRaises(JudgeDeferError) as ctx:
                    judge(
                        {
                            "event_id": "e2",
                            "scope": "project/A",
                            "role": "user",
                            "tainted": False,
                            "text": "서버가 죽어 있는 기록",
                            "edges": [],
                        }
                    )
                self.assertTrue(ctx.exception.reason.startswith("JUDGE_CALL_FAILED"))
                self.assertEqual(len(calls), 2)  # 초기 1 + 재시도 1
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
