"""Audit follow-up regressions (2026-12-27): P-02 IPC timeout/retry, P-04 archive score."""
from __future__ import annotations

import inspect
import tempfile
import time
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.daemon.server import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.retrieval.search import search_archive


class TestIpcTimeoutRegression(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self.server = MemBridgeIPCServer(self.daemon, transport="tcp")
        self.server.start(background=True)
        self.client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)

    def tearDown(self) -> None:
        self.server.stop()
        self.daemon.close()
        self.tmp.cleanup()

    def test_default_ipc_timeout_is_at_least_sixty_seconds(self) -> None:
        default = inspect.signature(MemBridgeIPCClient.call).parameters["timeout"].default
        self.assertGreaterEqual(float(default), 60.0)

    def test_read_timeout_does_not_resend_mutating_request(self) -> None:
        calls: int = 0
        original = self.server._dispatch

        def slow_dispatch(method, params):
            nonlocal calls
            if method == "remember":
                calls += 1
                time.sleep(0.25)
            return original(method, params)

        self.server._dispatch = slow_dispatch  # type: ignore[method-assign]
        bound = self.client.call("bind_session", {"project_id": "A", "agent_id": "hermes"})
        with self.assertRaises(TimeoutError):
            self.client.call(
                "remember",
                {
                    "session_id": bound["session_id"],
                    "content": "타임아웃 재전송 금지 테스트 기억",
                    "flush": True,
                },
                timeout=0.05,
            )
        time.sleep(0.30)
        self.assertEqual(calls, 1)


class TestArchiveScoreRegression(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        for i, summary in enumerate(
            (
                "PostgreSQL 데이터베이스 백업 결정",
                "데이터베이스 복구 절차",
                "데이터베이스 연결 설정",
            )
        ):
            m = self.daemon.tx.commit_add(
                MemoryDraft(
                    scope="project/A",
                    summary=summary,
                    body=f"{summary} 본문 {i}",
                    importance=0.7,
                    trust_level="agent_generated",
                ),
                idempotency_key=f"archive-score-{i}",
            )
            self.daemon.tx.retire_memory(
                request_id=f"archive-score-retire-{i}",
                target_id=m.memory_id,
                reason="archive score test",
                allowed_scopes={"global/user", "project/A"},
                target_status="archived",
            )

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def test_search_archive_returns_positive_monotonic_score(self) -> None:
        hits = search_archive(
            self.daemon.tx.index_conn,
            query="데이터베이스",
            allowed_scopes={"global/user", "project/A"},
            state_conn=self.daemon.state_conn,
            limit=5,
        )
        self.assertGreaterEqual(len(hits), 2)
        scores = [h.get("score") for h in hits]
        self.assertTrue(all(isinstance(s, (int, float)) and s > 0 for s in scores))
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_mcp_search_archive_exposes_score(self) -> None:
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        result = adapter.tool_search_archive(query="데이터베이스", limit=5)
        items = result["items"]
        self.assertGreaterEqual(len(items), 2)
        self.assertTrue(all(isinstance(i.get("score"), (int, float)) and i["score"] > 0 for i in items))


if __name__ == "__main__":
    unittest.main()
