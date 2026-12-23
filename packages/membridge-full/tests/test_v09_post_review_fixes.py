from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.daemon.transactions import ScopeForbiddenError
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.security.gate import approve_pending_revision, enqueue_pending_revision
from membridge.storage.recovery import rebuild_state_from_vault_and_events
from membridge.storage.snapshot import snapshot_checksum, state_snapshot_path, verify_snapshot
from membridge.storage.state_db import connect_state_db


class TestV09PostReviewFixes(unittest.TestCase):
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

    def _add(self, summary: str, *, scope: str = "project/A", **kw) -> str:
        return self.daemon.tx.commit_add(
            MemoryDraft(scope=scope, summary=summary, body=f"본문 {summary}", **kw),
            idempotency_key=f"k:{summary}:{scope}",
        ).memory_id

    # R1: 손상된 payload가 있어도 list_pending이 깨지지 않는다
    def test_r1_list_pending_tolerates_corrupt_payload_json(self) -> None:
        rev = enqueue_pending_revision(
            self.daemon.state_conn, tier="batch_digest", action="ADD", target_id=None,
            candidate_payload={"scope": "project/A", "summary": "s", "body": "b", "importance": 0.5},
            reason="ok",
        )
        self.daemon.state_conn.execute(
            "UPDATE pending_revisions SET candidate_payload_json='{bad json' WHERE revision_id=?", (rev,)
        )
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="a")
        res = ad.tool_list_pending()  # 예외 없이 반환되어야 함
        self.assertNotIn(rev, {p["revision_id"] for p in res["pending"]})

    # R2: 엣지 스코프 규칙을 ingress와 커밋에서 동일하게 {base_scope, global/user}
    def test_r2_edge_scope_rule_consistent(self) -> None:
        m_agent = self._add("에이전트 전용 규칙", scope="agent/hermes")
        m_global = self._add("전역 규칙", scope="global/user")
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        # project 기준: global/user 허용, agent 스코프 타깃은 일관되게 거부
        ok = ad.tool_remember(role="user", 
            content="프로젝트 규칙 데이터베이스", force=True, flush=True,
            edges=[{"target_id": m_global, "relation": "depends_on"}],
        )
        self.assertEqual(ok["my_status"], "committed")
        with self.assertRaises(ScopeForbiddenError):
            ad.tool_remember(role="user", 
                content="에이전트 타깃 참조", force=True,
                edges=[{"target_id": m_agent, "relation": "depends_on"}],
            )
        # agent 스코프 기준 기억은 같은 agent 스코프 타깃 엣지 허용
        ok2 = ad.tool_remember(role="user", 
            content="에이전트 범위 규칙", force=True, flush=True, scope="agent/hermes",
            edges=[{"target_id": m_agent, "relation": "contradicts"}],
        )
        self.assertEqual(ok2["my_status"], "committed")
        row = self.daemon.state_conn.execute(
            "SELECT 1 FROM memory_edges WHERE source_id = ? AND target_id = ? AND relation='contradicts'",
            (ok2["my_memory_id"], m_agent),
        ).fetchone()
        self.assertIsNotNone(row)

    # R3: 사이드카 실패 warnings가 approve 경로 outcome으로 전달된다
    def test_r3_approve_retire_surfaces_sidecar_warnings(self) -> None:
        m = self._add("보관 경고 대상")
        rev = enqueue_pending_revision(
            self.daemon.state_conn, tier="batch_digest", action="RETIRE", target_id=m,
            candidate_payload={"reason": "정리", "target_status": "archived"},
            reason="cleanup",
        )
        with mock.patch(
            "membridge.daemon.transactions.write_tombstone_sidecar",
            side_effect=OSError("disk full"),
        ):
            out = approve_pending_revision(
                self.daemon.tx, revision_id=rev, allowed_scopes={"global/user", "project/A"}
            )
        self.assertEqual(out["status"], "approved")
        self.assertTrue(any("TOMBSTONE_SIDECAR_WRITE_FAILED" in w for w in out.get("warnings", [])))

    # R4: IPC 세션 상한/LRU 축출 + stdio caller 자동 재바인딩
    def test_r4_ipc_session_cap_and_rebind(self) -> None:
        from membridge.mcp.stdio_server import make_session_caller

        srv = MemBridgeIPCServer(self.daemon, transport="tcp", max_sessions=2)
        srv.start(background=True)
        try:
            client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
            call, state = make_session_caller(
                client, {"project_id": "A", "agent_id": "hermes", "supports_turn_hooks": False}
            )
            first_sid = state["session_id"]
            # 두 번 더 바인딩해 첫 세션을 축출
            client.call("bind_session", {"project_id": "A", "agent_id": "x1"})
            client.call("bind_session", {"project_id": "A", "agent_id": "x2"})
            res = call("list_pending", {})  # Unbound session → 자동 재바인딩 후 성공해야 함
            self.assertIn("pending", res)
            self.assertNotEqual(state["session_id"], first_sid)
            self.assertLessEqual(len(srv._sessions), 2)
        finally:
            srv.stop()

    # R5: profile_changes 이력 상한
    def test_r5_profile_changes_retention(self) -> None:
        m = self._add("핀 토글 대상")
        with mock.patch("membridge.daemon.transactions.PROFILE_CHANGES_MAX_ROWS", 5):
            for i in range(8):
                self.daemon.set_pinned(m, bool(i % 2 == 0))
            cnt = self.daemon.state_conn.execute(
                "SELECT COUNT(*) AS c FROM profile_changes"
            ).fetchone()["c"]
            self.assertLessEqual(cnt, 5)
            ver = int(self.daemon.state_conn.execute(
                "SELECT value FROM daemon_meta WHERE key='profile_version'"
            ).fetchone()["value"])
            self.assertIsNotNone(self.daemon.state_conn.execute(
                "SELECT 1 FROM profile_changes WHERE version = ?", (ver,)
            ).fetchone())
        self.daemon.compact_events(force=True, rotate=False)
        snap = json.loads(state_snapshot_path(self.paths).read_text(encoding="utf-8"))
        self.assertLessEqual(len(snap["profile_changes"]), 1000)

    # R6: purge는 스냅샷만 갱신하고 아카이브를 만들지 않는다 + 부팅도 아카이브 미생성
    def test_r6_purge_and_boot_do_not_create_archives(self) -> None:
        m = self._add("삭제 대상")
        res = self.daemon.tx.purge_memory(m)
        self.assertTrue(res["snapshot_refreshed"])
        archives = list(self.paths.home.glob("state_events.*.jsonl"))
        self.assertEqual(archives, [])
        self.assertTrue(self.paths.state_events_path.exists())
        self.assertGreater(len(self.paths.state_events_path.read_text(encoding="utf-8").splitlines()), 0)
        rep = self.daemon.reconcile_on_startup()
        self.assertFalse(rep["events_compacted"]["rotated"])
        self.assertIn("snapshot_check", rep)
        self.assertEqual(list(self.paths.home.glob("state_events.*.jsonl")), [])

    # R7: 데몬이 admin.token 없이 떠 있고 CLI가 --allow-insecure-local로 위임하면 auth 오류를 숨기지 않는다
    def test_r7_cli_admin_delegation_reports_auth_error(self) -> None:
        from membridge.cli.main import app as cli_app

        m = self._add("인증 오류 대상")
        srv = MemBridgeIPCServer(self.daemon, transport="tcp")
        srv.start(background=True)
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_app(
                    ["--home", str(self.paths.home), "--allow-insecure-local", "pin", m]
                )
            out = json.loads(buf.getvalue())
            self.assertEqual(rc, 2)
            self.assertEqual(out["error"], "ADMIN_TOKEN_REQUIRED")
        finally:
            srv.stop()

    # R8: 스냅샷 체크섬/능동 검증 + 손상 시 verify 실패·rebuild 폴백
    def test_r8_snapshot_checksum_verification_and_fallback(self) -> None:
        m = self._add("체크섬 대상")
        self.daemon.compact_events(force=True)  # rotate=True → 아카이브 생성
        snap_path = state_snapshot_path(self.paths)
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        self.assertEqual(snap["schema_version"], "2")
        self.assertEqual(snap["checksum"], snapshot_checksum(snap))
        self.assertTrue(verify_snapshot(self.paths)["ok"])
        self.assertTrue(self.daemon.verify_vault()["snapshot"]["ok"])
        # 유효 JSON이지만 내용 변조(체크섬 불일치) → 능동 검증 실패
        snap["profile_version"] = int(snap.get("profile_version", 0)) + 99
        snap_path.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        vs = verify_snapshot(self.paths)
        self.assertFalse(vs["ok"])
        self.assertEqual(vs["reason"], "CHECKSUM_MISMATCH")
        vr = self.daemon.verify_vault()
        self.assertFalse(vr["ok"])
        self.assertFalse(vr["snapshot"]["ok"])
        # state.db·이벤트 유실 시 체크섬 불일치 스냅샷은 폴백(아카이브 재생)으로 복구
        self.daemon.close()
        for name in ("state.db", "state.db-wal", "state.db-shm", "index.db", "index.db-wal", "index.db-shm", "state_events.jsonl"):
            p = self.paths.home / name
            if p.exists():
                p.unlink()
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertFalse(rep["snapshot_applied"])
        self.assertTrue(rep["snapshot_corrupt"])
        self.assertGreaterEqual(rep["events_files_replayed"], 1)
        conn = connect_state_db(self.paths.state_db_path)
        try:
            row = conn.execute("SELECT status FROM memory_state WHERE id = ?", (m,)).fetchone()
            self.assertEqual(row["status"], "active")
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)

    # R8b(3차 점검): 스냅샷 schema_version을 1로 낮추고 체크섬을 지우는 다운그레이드 우회 거부
    def test_r8b_snapshot_schema_downgrade_rejected(self) -> None:
        m = self._add("스냅샷 다운그레이드 대상")
        self.daemon.compact_events(force=True)  # rotate=True → 아카이브 생성, v2 스냅샷
        snap_path = state_snapshot_path(self.paths)
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        snap["schema_version"] = "1"
        snap.pop("checksum", None)
        snap_path.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        vs = verify_snapshot(self.paths)
        self.assertFalse(vs["ok"])
        self.assertEqual(vs["reason"], "LEGACY_UNVERIFIED_SCHEMA")
        self.daemon.close()
        for name in ("state.db", "state.db-wal", "state.db-shm", "index.db", "index.db-wal", "index.db-shm", "state_events.jsonl"):
            p = self.paths.home / name
            if p.exists():
                p.unlink()
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertFalse(rep["snapshot_applied"])
        self.assertTrue(rep["snapshot_corrupt"])
        self.assertGreaterEqual(rep["events_files_replayed"], 1)
        conn = connect_state_db(self.paths.state_db_path)
        try:
            row = conn.execute("SELECT status FROM memory_state WHERE id = ?", (m,)).fetchone()
            self.assertEqual(row["status"], "active")
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)


if __name__ == "__main__":
    unittest.main()
