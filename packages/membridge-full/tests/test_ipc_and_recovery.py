from __future__ import annotations

import os
import socket
import stat
import tempfile
import unittest
from pathlib import Path

from membridge.cli.main import app as cli_app
from membridge.config import MemBridgePaths
from membridge.daemon.ipc import DaemonLockError, MemBridgeIPCClient, MemBridgeIPCServer
from membridge.daemon.server import MemBridgeDaemon
from membridge.daemon.transactions import ScopeForbiddenError
from membridge.models import MemoryDraft
from membridge.storage.recovery import (
    import_quarantined_file,
    list_quarantined_files,
    rebuild_state_from_vault_and_events,
)


class TestIPCAndRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def test_tcp_ipc_cross_platform_auth_and_rpc_flow(self) -> None:
        server = MemBridgeIPCServer(self.daemon, transport="tcp")
        server.start(background=True)
        try:
            self.assertIsNotNone(server.tcp_port)
            self.assertIsNotNone(server.auth_token)

            bad_client = MemBridgeIPCClient(tcp_port=server.tcp_port, auth_token="wrong-token")
            with self.assertRaises(PermissionError):
                bad_client.call("ping")

            client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
            ping = client.call("ping")
            self.assertEqual(ping["status"], "ok")
            self.assertEqual(ping["transport"], "tcp")

            s_a = client.call(
                "bind_session",
                {"project_id": "A", "agent_id": "hermes", "supports_turn_hooks": True},
            )
            s_b = client.call("bind_session", {"project_id": "B", "agent_id": "claude"})

            r1 = self.daemon.tx.commit_add(
                MemoryDraft(scope="project/A", summary="IPC 전송은 TCP/UDS 공용", body="크로스플랫폼"),
                idempotency_key="ipc_tcp_k1",
            )
            hits = client.call("recall_index", {"session_id": s_a["session_id"], "query": "크로스플랫폼"})
            self.assertEqual([h["id"] for h in hits["items"]], [r1.memory_id])

            with self.assertRaises(ScopeForbiddenError):
                client.call("get_memory", {"session_id": s_b["session_id"], "ids": [r1.memory_id]})

            staged = client.call(
                "revise_memory",
                {
                    "session_id": s_a["session_id"],
                    "request_id": "ipc_tcp_req_1",
                    "target_id": r1.memory_id,
                    "new_summary": "IPC 전송은 Windows TCP + Unix UDS 공용",
                    "new_body": "인증 토큰 포함",
                    "reason": "Windows 지원",
                },
            )
            self.assertEqual(staged["status"], "staged_until_turn_end")

            fin = client.call(
                "finalize_turn",
                {
                    "session_id": s_a["session_id"],
                    "tainted": False,
                    "user_utterance": "IPC 전송은 Windows TCP + Unix UDS 공용으로 바꿔줘",
                    "user_event_id": "evt_tcp_u1",
                },
            )
            self.assertEqual(fin[0]["status"], "committed")
        finally:
            server.stop()

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name != "nt", "Unix domain sockets only")
    def test_uds_ipc_lock_unlink_bind(self) -> None:
        sock_path = self.paths.run_dir / "membridged.sock"
        sock_path.write_text("stale socket", encoding="utf-8")

        server = MemBridgeIPCServer(self.daemon, socket_path=sock_path, transport="unix")
        server.start(background=True)
        try:
            mode = stat.S_IMODE(os.stat(sock_path).st_mode)
            self.assertEqual(mode, 0o600)

            server2 = MemBridgeIPCServer(self.daemon, socket_path=sock_path, transport="unix")
            with self.assertRaises(DaemonLockError):
                server2.start(background=True)

            client = MemBridgeIPCClient(socket_path=sock_path)
            self.assertEqual(client.call("ping")["status"], "ok")
        finally:
            server.stop()

    def test_rebuild_state_from_vault_and_events(self) -> None:
        m_pin = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="핀 기억",
                body="고정 원칙",
                importance=0.95,
                trust_level="agent_generated",
            ),
            idempotency_key="rb_1",
        )
        self.daemon.set_pinned(m_pin.memory_id, True)

        m_ret = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="폐기할 기억", body="오래된 내용"),
            idempotency_key="rb_2",
        )
        self.daemon.tx.retire_memory(
            request_id="rb_ret_1",
            target_id=m_ret.memory_id,
            reason="더 이상 안 씀",
            allowed_scopes={"global/user", "project/A"},
        )

        self.daemon.close()
        for p in (self.paths.state_db_path, self.paths.index_db_path):
            if p.exists():
                p.unlink()

        report = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(report["status"], "rebuilt")
        self.assertEqual(report["active_indexed"], 1)
        self.assertEqual(report["archive_indexed"], 1)
        self.assertGreaterEqual(report["profile_version"], 1)

        self.daemon = MemBridgeDaemon(self.paths)
        pin_row = self.daemon.state_conn.execute(
            "SELECT pinned, status, importance, trust_level FROM memory_state WHERE id = ?",
            (m_pin.memory_id,),
        ).fetchone()
        ret_row = self.daemon.state_conn.execute(
            "SELECT status FROM memory_state WHERE id = ?", (m_ret.memory_id,)
        ).fetchone()
        tomb_row = self.daemon.state_conn.execute(
            "SELECT reason FROM tombstones WHERE id = ?", (m_ret.memory_id,)
        ).fetchone()
        self.assertEqual(pin_row["pinned"], 1)
        self.assertEqual(pin_row["status"], "active")
        self.assertAlmostEqual(float(pin_row["importance"]), 0.95, places=3)
        self.assertEqual(pin_row["trust_level"], "agent_generated")
        self.assertEqual(ret_row["status"], "archived")
        self.assertEqual(tomb_row["reason"], "retired")

    def test_quarantine_import_and_discard_cli(self) -> None:
        q1 = self.paths.vault_dir / "_quarantine/pulled_from_other_pc.md"
        q2 = self.paths.vault_dir / "_quarantine/junk.md"
        q1.write_text("---\nscope: project/A\nsummary: 타 기기 기억\n---\n\n본문 내용\n", encoding="utf-8")
        q2.write_text("불필요 파일\n", encoding="utf-8")

        self.assertEqual(list_quarantined_files(self.paths), ["junk.md", "pulled_from_other_pc.md"])

        imp = import_quarantined_file(self.daemon.tx, filename="pulled_from_other_pc.md")
        self.assertEqual(imp["status"], "imported")
        self.assertFalse(q1.exists())

        rc = cli_app(["--home", str(self.paths.home), "quarantine", "discard", "junk.md"])
        self.assertEqual(rc, 0)
        self.assertFalse(q2.exists())
        self.assertEqual(list_quarantined_files(self.paths), [])


if __name__ == "__main__":
    unittest.main()
