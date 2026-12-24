from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.daemon.transactions import ScopeForbiddenError
from membridge.mcp.adapter import DEFAULT_ASSISTANT_DOMAINS, MemBridgeMCPAdapter

DEC = {"chosen": "주말 업무 연락 안 받음", "rationale": "워라밸 우선"}


class TestAssistantMode(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        try:
            self.daemon.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_assistant_mode_scopes_and_default_scope(self) -> None:
        self.daemon.close()
        cfg_home = self.paths.home
        self.daemon = MemBridgeDaemon(MemBridgePaths(cfg_home))
        adapter = MemBridgeMCPAdapter(
            self.daemon, project_id="assistant", agent_id="default", mode="assistant"
        )
        self.assertEqual(adapter.session.mode, "assistant")
        self.assertEqual(adapter.session.default_scope, "global/user")
        self.assertEqual(
            adapter.session.allowed_scopes,
            {"global/user", "agent/default"} | {f"domain/{d}" for d in DEFAULT_ASSISTANT_DOMAINS},
        )
        # 업무/재무 도메인 스코프 저장 성공
        res = adapter.tool_remember(
            role="user",
            content="주말 업무 연락은 받지 않기로 결정",
            kind="decision",
            decision=DEC,
            scope="domain/work",
            flush=True,
        )
        self.assertEqual(res["my_status"], "committed")
        row = self.daemon.state_conn.execute(
            "SELECT scope, kind FROM memory_state WHERE id = ?", (res["my_memory_id"],)
        ).fetchone()
        self.assertEqual((row["scope"], row["kind"]), ("domain/work", "decision"))
        # scope 생략 시 global/user
        res2 = adapter.tool_remember(
            role="user", content="나는 결론부터 3줄 이내 보고를 좋아해", flush=True
        )
        self.assertEqual(
            self.daemon.state_conn.execute(
                "SELECT scope FROM memory_state WHERE id = ?", (res2["my_memory_id"],)
            ).fetchone()["scope"],
            "global/user",
        )
        # 미허용 프로젝트/도메인은 차단
        for bad in ("project/secret_alpha", "project/assistant"):
            with self.assertRaises(ScopeForbiddenError):
                adapter.tool_remember(role="user", content="x", scope=bad, flush=False)
        with self.assertRaises(ScopeForbiddenError):
            adapter.tool_remember(role="user", content="x", scope="domain/unknown", flush=False)

    def test_assistant_mode_narrowed_domains_and_project_mode_preserved(self) -> None:
        adapter = MemBridgeMCPAdapter(
            self.daemon,
            project_id="assistant",
            agent_id="default",
            mode="assistant",
            domains=["work", "finance"],
        )
        self.assertEqual(
            adapter.session.allowed_scopes,
            {"global/user", "agent/default", "domain/work", "domain/finance"},
        )
        self.assertNotIn("domain/health", adapter.session.allowed_scopes)
        with self.assertRaises(ScopeForbiddenError):
            adapter.tool_remember(role="user", content="x", scope="domain/health", flush=False)

        proj = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        self.assertEqual(proj.session.mode, "project")
        self.assertEqual(proj.session.project_scope, "project/A")
        self.assertEqual(proj.session.default_scope, "project/A")
        self.assertNotIn("domain/work", proj.session.allowed_scopes)
        with self.assertRaises(ScopeForbiddenError):
            proj.tool_remember(role="user", content="x", scope="domain/work", flush=False)

    def test_ipc_bind_session_assistant_mode(self) -> None:
        server = MemBridgeIPCServer(self.daemon, transport="tcp")
        server.start(background=True)
        try:
            client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
            bound = client.call(
                "bind_session",
                {
                    "project_id": "assistant",
                    "agent_id": "default",
                    "mode": "assistant",
                    "domains": ["work", "finance"],
                },
                timeout=5.0,
            )
            self.assertEqual(bound["mode"], "assistant")
            self.assertEqual(bound["domains"], ["work", "finance"])
            self.assertIn("domain/work", bound["allowed_scopes"])
            self.assertIn("domain/finance", bound["allowed_scopes"])
            self.assertNotIn("project/assistant", bound["allowed_scopes"])
            res = client.call(
                "remember",
                {
                    "session_id": bound["session_id"],
                    "content": "투자는 지수 ETF 적립식만 하기로 결정",
                    "role": "user",
                    "kind": "decision",
                    "decision": {"chosen": "지수 ETF 적립식", "rationale": "레버리지·코인 금지"},
                    "scope": "domain/finance",
                    "flush": True,
                },
                timeout=10.0,
            )
            self.assertEqual(res["my_status"], "committed")
        finally:
            server.stop()


class TestClientRefresh(unittest.TestCase):
    def test_ipc_client_reconnects_after_daemon_restart_new_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = MemBridgePaths(Path(tmp))
            daemon = MemBridgeDaemon(paths)
            s1 = MemBridgeIPCServer(daemon, transport="tcp")
            s1.start(background=True)
            try:
                client = MemBridgeIPCClient.from_run_dir(paths.run_dir)
                first = client.call("verify", {}, timeout=5.0)
                self.assertIn("ok", first)
                s1.stop()
                s2 = MemBridgeIPCServer(daemon, transport="tcp")
                s2.start(background=True)
                try:
                    # 같은 클라이언트가 run/의 새 포트를 다시 읽고 자동 재연결해야 한다
                    second = client.call("verify", {}, timeout=5.0)
                    self.assertIn("ok", second)
                finally:
                    s2.stop()
            finally:
                try:
                    daemon.close()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
