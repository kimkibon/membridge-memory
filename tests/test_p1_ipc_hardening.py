from __future__ import annotations

import socket
import tempfile
import time
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.daemon.server import MemBridgeDaemon


class TestIpcHardening(unittest.TestCase):
    """P1: 유휴 연결이 데몬 전체를 막지 않고, 유휴 타임아웃으로 정리되어야 한다."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self.server = MemBridgeIPCServer(self.daemon, transport="tcp")
        self.server.CONNECTION_IDLE_TIMEOUT = 0.5
        self.server.start(background=True)
        self.client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)

    def tearDown(self) -> None:
        self.server.stop()
        self.daemon.close()
        self.tmp.cleanup()

    def test_stalled_client_does_not_block_other_clients_and_times_out(self) -> None:
        stalled = socket.create_connection(("127.0.0.1", self.server.tcp_port), timeout=2.0)
        try:
            # 연결만 열고 아무것도 보내지 않아도 다른 클라이언트의 ping이 즉시 처리되어야 한다
            t0 = time.monotonic()
            ping = self.client.call("ping", timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertEqual(ping["status"], "ok")
            self.assertLess(elapsed, 1.0)

            # 유휴 타임아웃이 지나면 서버가 그 연결을 닫아야 한다
            stalled.settimeout(2.5)
            try:
                data = stalled.recv(1)
            except (ConnectionResetError, OSError):
                data = b""
            self.assertEqual(data, b"")
        finally:
            stalled.close()

    def test_remember_role_is_forwarded_over_ipc(self) -> None:
        bound = self.client.call("bind_session", {"project_id": "A", "agent_id": "hermes"})
        sid = bound["session_id"]

        agent_res = self.client.call(
            "remember",
            {"session_id": sid, "content": "에이전트가 IPC로 저장한 사실", "flush": True},
        )
        self.assertEqual(agent_res["my_status"], "queued_for_approval")

        user_res = self.client.call(
            "remember",
            {
                "session_id": sid,
                "content": "사용자가 IPC로 말한 사실",
                "flush": True,
                "role": "user",
            },
        )
        self.assertEqual(user_res["my_status"], "committed")
        row = self.daemon.state_conn.execute(
            "SELECT trust_level FROM memory_state WHERE id = ?", (user_res["my_memory_id"],)
        ).fetchone()
        self.assertEqual(row["trust_level"], "user_direct")


if __name__ == "__main__":
    unittest.main()
