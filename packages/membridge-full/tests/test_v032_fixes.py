from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from membridge.cli.main import app as cli_app
from membridge.config import MemBridgePaths
from membridge.daemon.ipc import DaemonLockError, ExclusiveFileLock, MemBridgeIPCServer
from membridge.daemon.profile_renderer import render_core_profile
from membridge.daemon.server import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import EdgeInput, MemoryDraft
from membridge.storage.recovery import rebuild_state_from_vault_and_events
from membridge.storage.vault import parse_vault_markdown


def _run_cli(*argv: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_app(list(argv))
    out = buf.getvalue().strip()
    try:
        return rc, json.loads(out)
    except Exception:
        return rc, {"raw": out}


class TestV032Fixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def test_high_risk_admin_cli_rejected_while_writer_lock_held_and_verify_delegates(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="락 테스트 기억", body="본문"),
            idempotency_key="lk_1",
        )
        # 외부 프로세스가 데몬 writer 락을 점유한 상황 시뮬레이션
        lock = ExclusiveFileLock(self.paths.run_dir / "membridged.lock")
        lock.acquire()
        try:
            for argv in (
                ("--allow-insecure-local", "unpin", m.memory_id),
                ("--allow-insecure-local", "purge", m.memory_id),
                ("rebuild-state",),
                ("verify",),
            ):
                rc, out = _run_cli("--home", str(self.paths.home), *argv)
                self.assertEqual(rc, 5, msg=f"{argv} -> {out}")
                self.assertEqual(out.get("error"), "DAEMON_RUNNING")
            # 거부됐어도 데이터는 그대로
            row = self.daemon.state_conn.execute(
                "SELECT status FROM memory_state WHERE id = ?", (m.memory_id,)
            ).fetchone()
            self.assertEqual(row["status"], "active")
        finally:
            lock.release()

        # 데몬이 실제로 떠 있으면 verify/flush-wal/gc는 IPC로 위임되어 성공한다
        server = MemBridgeIPCServer(self.daemon, transport="tcp")
        server.start(background=True)
        try:
            rc, out = _run_cli("--home", str(self.paths.home), "verify")
            self.assertEqual(rc, 0, msg=str(out))
            self.assertIn("checked", out)
            self.assertTrue(out.get("ok"))
        finally:
            server.stop()

    def test_second_daemon_lock_loser_does_not_unlink_winner_runtime_files(self) -> None:
        server1 = MemBridgeIPCServer(self.daemon, transport="tcp")
        server1.start(background=True)
        try:
            port_before = server1.port_path.read_text(encoding="utf-8")
            token_before = server1.token_path.read_text(encoding="utf-8")
            loser = MemBridgeIPCServer(self.daemon, transport="tcp")
            with self.assertRaises(DaemonLockError):
                loser.start(background=True)
            # stop()을 호출해도 승자 파일을 지우지 않아야 함
            loser.stop()
            self.assertTrue(server1.port_path.exists())
            self.assertEqual(server1.port_path.read_text(encoding="utf-8"), port_before)
            self.assertEqual(server1.token_path.read_text(encoding="utf-8"), token_before)
            # 승자 서버는 계속 응답
            from membridge.daemon.ipc import MemBridgeIPCClient

            self.assertEqual(
                MemBridgeIPCClient.from_run_dir(self.paths.run_dir).call("ping")["status"], "ok"
            )
        finally:
            server1.stop()

    def test_remember_flush_distinguishes_own_result_in_shared_wal(self) -> None:
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        # 다른 세션의 이전 이벤트가 WAL에 남아 있는 상태
        other = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="other")
        other.tool_remember(role="user", content="이전 세션이 남긴 큐 항목", force=True, flush=False)

        res = ad.tool_remember(role="user", content="내 세션의 새 사실", force=True, flush=True)
        self.assertEqual(res["my_status"], "committed")
        self.assertIsNotNone(res["my_memory_id"])
        self.assertIn(res["my_memory_id"], res["committed_ids"])
        self.assertGreaterEqual(len(res["committed_ids"]), 2)  # 공유 WAL 전체가 소비됨
        mine = self.daemon.state_conn.execute(
            "SELECT summary FROM memory_state WHERE id = ?", (res["my_memory_id"],)
        ).fetchone()
        self.assertEqual(mine["summary"], "내 세션의 새 사실")

        # 동일 내용 재전송 -> NOOP (기존 ID 반환)
        again = ad.tool_remember(role="user", content="내 세션의 새 사실", force=True, flush=True)
        self.assertEqual(again["my_status"], "noop")
        self.assertEqual(again["my_memory_id"], res["my_memory_id"])

        # 오염 세션 remember -> hard_hitl 대기, own revision_id 반환
        ad.session.session_tainted = True
        tainted = ad.tool_remember(role="user", content="오염 세션에서 저장 시도", force=True, flush=True)
        self.assertEqual(tainted["my_status"], "queued_for_approval")
        self.assertIsNotNone(tainted["my_revision_id"])

    def test_rebuild_uses_config_embedding_and_never_resurrects_superseded(self) -> None:
        self.paths.config_path.write_text(
            "embedding:\n  provider: gemini\n  model_id: gemini-embedding-001\n  dim: 768\n",
            encoding="utf-8",
        )
        a = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="원본 기억", body="v1"), idempotency_key="rb_1"
        )
        a2 = self.daemon.tx.revise_memory(
            request_id="rb_rev_1",
            target_id=a.memory_id,
            new_summary="개정 기억",
            new_body="v2",
            reason="개정",
            allowed_scopes={"global/user", "project/A"},
        )
        self.daemon.close()
        self.paths.state_db_path.unlink()
        self.paths.index_db_path.unlink()

        report = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(report["embedding_model_id"], "gemini-embedding-001")
        self.assertEqual(report["embedding_dim"], 768)

        con = sqlite3.connect(str(self.paths.index_db_path))
        try:
            meta = dict(con.execute("SELECT key, value FROM index_meta").fetchall())
        finally:
            con.close()
        self.assertEqual(meta["embedding_model_id"], "gemini-embedding-001")
        self.assertEqual(meta["embedding_dim"], "768")

        self.daemon = MemBridgeDaemon(self.paths)
        old_row = self.daemon.state_conn.execute(
            "SELECT status FROM memory_state WHERE id = ?", (a.memory_id,)
        ).fetchone()
        new_row = self.daemon.state_conn.execute(
            "SELECT status FROM memory_state WHERE id = ?", (a2.memory_id,)
        ).fetchone()
        self.assertEqual(old_row["status"], "superseded")
        self.assertEqual(new_row["status"], "active")

    def test_profile_total_token_budget_caps_snapshot_section(self) -> None:
        self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="프로젝트 핀 규칙", body="b", importance=0.9),
            idempotency_key="pb_1",
        )
        self.daemon.set_pinned(
            self.daemon.tx.commit_add(
                MemoryDraft(scope="project/A", summary="프로젝트 핀 규칙2", body="b"), idempotency_key="pb_1b"
            ).memory_id,
            True,
        )
        self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="스냅샷 후보 요약", body="b", importance=0.1),
            idempotency_key="pb_2",
        )
        # 총 예산이 매우 작으면 스냅샷이 잘려야 함
        tight = render_core_profile(
            self.paths,
            self.daemon.state_conn,
            project_id="A",
            global_pinned_budget=250,
            project_pinned_budget=400,
            snapshot_budget=400,
            total_token_budget=10,
        )
        tight_txt = tight.read_text(encoding="utf-8")
        self.assertIn("## Project Snapshot\n- (none)", tight_txt)
        self.assertNotIn("스냅샷 후보 요약", tight_txt)

        normal = render_core_profile(
            self.paths,
            self.daemon.state_conn,
            project_id="A",
            global_pinned_budget=250,
            project_pinned_budget=400,
            snapshot_budget=400,
            total_token_budget=1200,
        )
        self.assertIn("스냅샷 후보 요약", normal.read_text(encoding="utf-8"))

    def test_frontmatter_derived_from_reflects_edges(self) -> None:
        base = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="기초 지식", body="원천"), idempotency_key="df_1"
        )
        derived = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="파생 지식",
                body="파생 본문",
                edges=[EdgeInput(target_id=base.memory_id, relation="derived_from", reason="파생")],
            ),
            idempotency_key="df_2",
        )
        row = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (derived.memory_id,)
        ).fetchone()
        meta, _ = parse_vault_markdown(self.paths.vault_dir / str(row["source_path"]))
        self.assertEqual(meta.get("derived_from"), [base.memory_id])


if __name__ == "__main__":
    unittest.main()
