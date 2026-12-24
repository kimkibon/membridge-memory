from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.daemon.lockfile import ExclusiveFileLock
from membridge.daemon.transactions import ConflictError, ScopeForbiddenError
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.security.gate import enqueue_pending_revision
from membridge.storage.recovery import rebuild_state_from_vault_and_events
from membridge.storage.state_db import connect_state_db


class TestV08AiReviewFixes(unittest.TestCase):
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

    def _wipe_state(self, *, keep_snapshot: bool = False) -> None:
        self.daemon.close()
        names = [
            "state.db", "state.db-wal", "state.db-shm",
            "index.db", "index.db-wal", "index.db-shm", "state_events.jsonl",
        ]
        if not keep_snapshot:
            names.append("state_snapshot.json")
        for name in names:
            p = self.paths.home / name
            if p.exists():
                p.unlink()
        for p in self.paths.home.glob("state_events.*.jsonl"):
            p.unlink()

    # P0-1: 부팅 쓰기 전에 락을 획득하고 --once도 락을 거친다
    def test_p0_1_daemon_acquires_lock_before_any_write_and_once_uses_lock(self) -> None:
        from membridge.daemon import server as server_mod

        home2 = Path(self.tmp.name) / "home2"
        paths2 = MemBridgePaths(home2)
        lock = ExclusiveFileLock(paths2.run_dir / "membridged.lock")
        lock.acquire()
        try:
            with mock.patch.object(sys, "argv", ["membridged", "--home", str(home2), "--once"]):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        server_mod.main()
            self.assertEqual(cm.exception.code, 1)
            # 락 패자는 어떤 상태 파일도 만들지 않는다 (reconcile/GC/스냅샷 미실행)
            self.assertFalse(paths2.state_db_path.exists())
            self.assertFalse((home2 / "state_snapshot.json").exists())
        finally:
            lock.release()
        # 락이 풀린 뒤 --once는 정상 완료되고 락을 해제한다
        with mock.patch.object(sys, "argv", ["membridged", "--home", str(home2), "--once"]):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                server_mod.main()
        self.assertTrue(paths2.state_db_path.exists())
        reacquire = ExclusiveFileLock(paths2.run_dir / "membridged.lock")
        reacquire.acquire()
        reacquire.release()

    # P0-3: list_pending 교차 프로젝트 격리
    def test_p0_3_list_pending_filters_to_session_scopes(self) -> None:
        rev_a = enqueue_pending_revision(
            self.daemon.state_conn,
            tier="batch_digest",
            action="ADD",
            target_id=None,
            candidate_payload={"scope": "project/A", "summary": "A 기밀", "body": "b", "importance": 0.5},
            reason="A only reason",
        )
        m_b = self._add("B 프로젝트 기억", scope="project/B")
        rev_b = enqueue_pending_revision(
            self.daemon.state_conn,
            tier="batch_digest",
            action="ARCHIVE",
            target_id=m_b,
            candidate_payload={"target_status": "archived"},
            reason="B only reason",
        )
        ad_b = MemBridgeMCPAdapter(self.daemon, project_id="B", agent_id="agentB")
        ids_b = {p["revision_id"] for p in ad_b.tool_list_pending()["pending"]}
        self.assertIn(rev_b, ids_b)
        self.assertNotIn(rev_a, ids_b)
        ad_a = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="agentA")
        ids_a = {p["revision_id"] for p in ad_a.tool_list_pending()["pending"]}
        self.assertIn(rev_a, ids_a)
        self.assertNotIn(rev_b, ids_a)

    # P0-4: flush=True 응답의 전역 배열을 세션 스코프로 필터
    def test_p0_4_flush_response_hides_other_project_ids(self) -> None:
        ad_a = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="agentA")
        ad_b = MemBridgeMCPAdapter(self.daemon, project_id="B", agent_id="agentB")
        ad_b.tool_remember(role="user", content="프로젝트 B 전용 기억 규칙", force=True, flush=False)
        resp = ad_a.tool_remember(role="user", content="프로젝트 A 전용 기억 규칙", force=True, flush=True)
        bid = self.daemon.state_conn.execute(
            "SELECT id FROM memory_state WHERE scope='project/B' AND status='active'"
        ).fetchone()["id"]
        self.assertNotIn(bid, resp["committed_ids"])
        self.assertIn(resp["my_memory_id"], resp["committed_ids"])
        self.assertEqual(resp["my_status"], "committed")

    # P1-1: 상주 데몬에서 admin token RPC로 pin/approve/purge 무중단 처리 + CLI 위임
    def test_p1_1_admin_rpc_allows_live_pin_approve_purge(self) -> None:
        from membridge.cli.main import app as cli_app

        token = "admin-token-123"
        (self.paths.home / "admin.token").write_text(token + "\n", encoding="utf-8")
        m = self._add("라이브 핀 대상")
        m2 = self._add("CLI 핀 대상")
        rev = enqueue_pending_revision(
            self.daemon.state_conn,
            tier="batch_digest",
            action="ADD",
            target_id=None,
            candidate_payload={"scope": "project/A", "summary": "승인 대상", "body": "b", "importance": 0.5},
            reason="ok",
        )
        srv = MemBridgeIPCServer(self.daemon, transport="tcp")
        srv.start(background=True)
        try:
            client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
            pin_res = client.call("admin_pin", {"memory_id": m, "admin_token": token})
            self.assertEqual(pin_res["status"], "ok")
            self.assertEqual(pin_res["pinned"], 1)
            with self.assertRaises(PermissionError):
                client.call("admin_pin", {"memory_id": m, "admin_token": "wrong"})
            ap = client.call(
                "admin_approve",
                {"revision_id": rev, "scope": "project/A", "admin_token": token},
            )
            self.assertEqual(ap["status"], "approved")
            new_id = ap["memory_id"]
            pr = client.call("admin_purge", {"memory_id": new_id, "admin_token": token})
            self.assertEqual(pr["stage"], "done")
            # CLI 실행도 데몬 상주 중 IPC 관리자 RPC로 무중단 위임된다
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_app(
                    ["--home", str(self.paths.home), "--approve-token", token, "pin", m2]
                )
            self.assertEqual(rc, 0)
            self.assertIn('"pinned": 1', buf.getvalue())
        finally:
            srv.stop()

    # P1-2: hookless revise/retire는 pinned 대상을 hard_hitl, 비활성/미존재 대상은 즉시 거부
    def test_p1_2_hookless_pinned_hard_hitl_and_inactive_target_rejected(self) -> None:
        m = self._add("고정 규칙")
        self.daemon.set_pinned(m, True)
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        r = ad.tool_revise_memory(
            request_id="rev-pin", target_id=m, new_summary="고정 규칙 수정",
            new_body="b2", reason="u",
        )
        self.assertEqual((r["tier"], r["status"]), ("hard_hitl", "queued_hard_hitl"))
        rt = ad.tool_retire_memory(request_id="ret-pin", target_id=m, reason="u")
        self.assertEqual(rt["tier"], "hard_hitl")
        nf = ad.tool_revise_memory(
            request_id="rev-nf", target_id="mem_NOPE", new_summary="x", new_body="y", reason="z"
        )
        self.assertEqual(nf["status"], "not_found")
        self.assertEqual(
            self.daemon.state_conn.execute(
                "SELECT COUNT(*) AS c FROM pending_revisions WHERE target_id='mem_NOPE'"
            ).fetchone()["c"],
            0,
        )
        # archived 대상은 ConflictError
        m2 = self._add("보관 대상")
        self.daemon.tx.retire_memory(
            request_id="ret-arch", target_id=m2, reason="a",
            allowed_scopes={"project/A"}, target_status="archived",
        )
        with self.assertRaises(ConflictError):
            ad.tool_revise_memory(
                request_id="rev-arch", target_id=m2, new_summary="x", new_body="y", reason="z"
            )

    # P1-3: last_seen_profile_version ack로 변경 알림 반복 방지
    def test_p1_3_profile_changes_ack_once(self) -> None:
        m = self._add("핀 알림 대상")
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        self.daemon.set_pinned(m, True)
        meta1 = ad.tool_recall_index(query="핀")["meta"]
        self.assertIn(m, meta1["changed_pinned_ids"])
        self.assertEqual(ad.session.last_seen_profile_version, meta1["current_profile_version"])
        meta2 = ad.tool_recall_index(query="핀")["meta"]
        self.assertEqual(meta2["changed_pinned_ids"], [])
        self.assertEqual(meta2["removed_pinned_ids"], [])

    # P1-4: MCP remember의 scope 허용 (global/user 포함)
    def test_p1_4_mcp_remember_accepts_allowed_scope(self) -> None:
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        r = ad.tool_remember(role="user", content="전역 선호 규칙 데이터베이스", force=True, flush=True, scope="global/user")
        self.assertEqual(r["my_status"], "committed")
        row = self.daemon.state_conn.execute(
            "SELECT scope FROM memory_state WHERE id = ?", (r["my_memory_id"],)
        ).fetchone()
        self.assertEqual(row["scope"], "global/user")
        with self.assertRaises(ScopeForbiddenError):
            ad.tool_remember(role="user", content="남의 프로젝트", force=True, scope="project/B")

    # P2: 스냅샷이 access_count/last_accessed_at/synthesis_sources를 보존
    def test_p2_snapshot_restores_access_and_synthesis_fields(self) -> None:
        m = self._add("접근 통계 대상")
        m_hash = self.daemon.state_conn.execute(
            "SELECT content_hash FROM memory_state WHERE id = ?", (m,)
        ).fetchone()["content_hash"]
        syn = self._add(
            "합성 기억",
            kind="synthesis",
            synthesis_sources=[{"source_id": m, "source_hash": m_hash}],
        )
        self.daemon.state_conn.execute(
            "UPDATE memory_state SET access_count = 7, last_accessed_at = 123456 WHERE id = ?", (m,)
        )
        self.daemon.state_conn.execute(
            "INSERT OR REPLACE INTO synthesis_sources(synthesis_id, source_id, source_hash_at_build, is_stale) "
            "VALUES (?, ?, 'hash-1', 1)",
            (syn, m),
        )
        self.daemon.compact_events(force=True)
        self._wipe_state(keep_snapshot=True)
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertTrue(rep["snapshot_applied"])
        conn = connect_state_db(self.paths.state_db_path)
        try:
            row = conn.execute(
                "SELECT access_count, last_accessed_at FROM memory_state WHERE id = ?", (m,)
            ).fetchone()
            self.assertEqual((int(row["access_count"]), int(row["last_accessed_at"])), (7, 123456))
            ss = conn.execute(
                "SELECT * FROM synthesis_sources WHERE synthesis_id = ? AND source_id = ?", (syn, m)
            ).fetchone()
            self.assertIsNotNone(ss)
            self.assertEqual(int(ss["is_stale"]), 1)
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)

    # P2: 사이드카 기록 실패가 조용히 삼켜지지 않고 warning으로 노출
    def test_p2_sidecar_failure_surfaces_warning(self) -> None:
        m = self._add("사이드카 실패 대상")
        with mock.patch(
            "membridge.daemon.transactions.write_tombstone_sidecar",
            side_effect=OSError("disk full"),
        ):
            res = self.daemon.tx.retire_memory(
                request_id="ret-warn", target_id=m, reason="a",
                allowed_scopes={"project/A"}, target_status="archived",
            )
        self.assertTrue(any("TOMBSTONE_SIDECAR_WRITE_FAILED" in w for w in res.warnings))

    # P2: 스냅샷이 존재하는 홈에서 체크섬 키를 지운 이벤트는 거부(다운그레이드 우회 차단)
    def test_p2_checksum_downgrade_rejected_when_snapshot_exists(self) -> None:
        m = self._add("체크섬 강제 대상")
        self.daemon.compact_events(force=True)
        self._wipe_state(keep_snapshot=True)
        legacy = json.dumps(
            {"ts": 1, "event_type": "PIN_CHANGE", "id": m,
             "fields": {"pinned": 1, "profile_version": 1}},
            ensure_ascii=False,
        )
        with open(self.paths.state_events_path, "a", encoding="utf-8") as f:
            f.write(legacy + "\n")
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertTrue(rep["snapshot_applied"])
        self.assertEqual(rep["events_checksum_failed"], 1)
        self.assertEqual(rep["events_skipped"], 1)
        conn = connect_state_db(self.paths.state_db_path)
        try:
            pinned = conn.execute("SELECT pinned FROM memory_state WHERE id = ?", (m,)).fetchone()["pinned"]
            self.assertEqual(int(pinned), 0)
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)


if __name__ == "__main__":
    unittest.main()
