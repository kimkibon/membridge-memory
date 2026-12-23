from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import EdgeInput, MemoryDraft
from membridge.security.gate import approve_pending_revision
from membridge.storage.recovery import rebuild_state_from_vault_and_events
from membridge.storage.snapshot import state_snapshot_path
from membridge.storage.state_db import connect_state_db
from membridge.storage.vault import edges_ledger_path, load_edge_ledger, tombstone_sidecar_path


class TestV07AuditFixes(unittest.TestCase):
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
            idempotency_key=f"k:{summary}",
        ).memory_id

    def _wipe_state(self, *, keep_snapshot: bool = False, keep_archives: bool = False) -> None:
        self.daemon.close()
        names = ["state.db", "state.db-wal", "state.db-shm", "index.db", "index.db-wal", "index.db-shm", "state_events.jsonl"]
        if not keep_snapshot:
            names.append("state_snapshot.json")
        for name in names:
            p = self.paths.home / name
            if p.exists():
                p.unlink()
        if not keep_archives:
            for p in self.paths.home.glob("state_events.*.jsonl"):
                p.unlink()

    # C1: 스냅샷(오래됨) → 사이드카 순서 수정: archived 부활 금지
    def test_c1_sidecar_not_overwritten_by_stale_snapshot(self) -> None:
        m = self._add("보관될 기억")
        self.daemon.compact_events(force=True)  # 부팅 스냅샷(active 시점)
        self.daemon.tx.retire_memory(
            request_id="c1-r1", target_id=m, reason="archive",
            allowed_scopes={"project/A"}, target_status="archived",
        )
        self.assertTrue(tombstone_sidecar_path(self.paths.vault_dir, m).exists())
        self._wipe_state(keep_snapshot=True, keep_archives=False)
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertTrue(rep["snapshot_applied"])
        self.assertEqual(rep["sidecars_applied"], 1)
        conn = connect_state_db(self.paths.state_db_path)
        try:
            status = conn.execute("SELECT status FROM memory_state WHERE id = ?", (m,)).fetchone()["status"]
            self.assertEqual(status, "archived")
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)

    # C4: 손상 스냅샷 시 아카이브 이벤트 시간순 재생 폴백
    def test_c4_corrupt_snapshot_falls_back_to_archived_events(self) -> None:
        m = self._add("핀 기억")
        self.daemon.set_pinned(m, True)
        comp = self.daemon.compact_events(force=True)
        self.assertTrue(comp["rotated"])
        self.daemon.close()
        state_snapshot_path(self.paths).write_text("{broken json", encoding="utf-8")
        for name in ("state.db", "state.db-wal", "state.db-shm", "index.db", "index.db-wal", "index.db-shm"):
            p = self.paths.home / name
            if p.exists():
                p.unlink()
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertFalse(rep["snapshot_applied"])
        self.assertTrue(rep["snapshot_corrupt"])
        self.assertGreaterEqual(rep["events_files_replayed"], 1)
        self.assertGreater(rep["events_replayed"], 0)
        conn = connect_state_db(self.paths.state_db_path)
        try:
            row = conn.execute("SELECT pinned FROM memory_state WHERE id = ?", (m,)).fetchone()
            self.assertEqual(int(row["pinned"]), 1)
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)

    # C3: purge 후 스냅샷 갱신 + 이벤트 완전 유실 시에도 dangling edge/묘비 소실 없음
    def test_c3_purge_refreshes_snapshot_and_removes_ledger_refs(self) -> None:
        a = self._add("삭제 대상")
        b = self._add("참조 기억", edges=[EdgeInput(target_id=a, relation="derived_from")])
        self.daemon.compact_events(force=True)  # purge 이전 스냅샷
        res = self.daemon.tx.purge_memory(a)
        self.assertTrue(res["snapshot_refreshed"])
        # 원장에 a 참조가 있으면 제거돼야 함 (직접 원장에 심어 확인)
        self.assertNotIn(a, [e.get("source_id") for e in load_edge_ledger(self.paths.vault_dir)])
        self._wipe_state(keep_snapshot=True, keep_archives=False)
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertTrue(rep["snapshot_applied"])
        conn = connect_state_db(self.paths.state_db_path)
        try:
            edge = conn.execute("SELECT 1 FROM memory_edges WHERE target_id = ?", (a,)).fetchone()
            self.assertIsNone(edge)
            tomb = conn.execute("SELECT reason FROM tombstones WHERE id = ?", (a,)).fetchone()
            self.assertIsNotNone(tomb)
            self.assertEqual(tomb["reason"], "purged")
            b_status = conn.execute("SELECT status FROM memory_state WHERE id = ?", (b,)).fetchone()["status"]
            self.assertEqual(b_status, "active")
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)

    # C5: 큐잉 후 타깃 purge → 커밋 시점 재검증으로 dangling edge 드롭
    def test_c5_commit_time_edge_revalidation_drops_dangling(self) -> None:
        tgt = self._add("곧 삭제될 타깃")
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        q = ad.tool_remember(role="user", 
            content="새 사실 데이터베이스 규칙", edges=[{"target_id": tgt, "relation": "depends_on"}], flush=False
        )
        self.assertEqual(q["status"], "queued")
        self.daemon.tx.purge_memory(tgt)
        self.daemon.flush_wal()
        row = self.daemon.state_conn.execute(
            "SELECT 1 FROM memory_edges WHERE target_id = ?", (tgt,)
        ).fetchone()
        self.assertIsNone(row)
        # 직접 commit_add도 존재하지 않는 타깃 엣지를 드롭
        m = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A", summary="직접 커밋", body="본문",
                edges=[EdgeInput(target_id="mem_NOPE", relation="contradicts")],
            ),
            idempotency_key="c5-direct",
        ).memory_id
        cnt = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM memory_edges WHERE source_id = ?", (m,)
        ).fetchone()["c"]
        self.assertEqual(cnt, 0)

    # C2: 오염 세션 NOOP edges는 hard_hitl EDGE_ADD 대기 → 승인 후 부착
    def test_c2_tainted_noop_edges_require_approval(self) -> None:
        target = self._add("타깃 규칙")
        clean = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="clean")
        r1 = clean.tool_remember(role="user", content="중복 문장 테스트 데이터베이스", force=True, flush=True)
        dup_id = r1["my_memory_id"]
        tainted = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="evil")
        tainted.session.session_tainted = True
        r2 = tainted.tool_remember(role="user", 
            content="중복 문장 테스트 데이터베이스", force=False, flush=True,
            edges=[{"target_id": target, "relation": "contradicts"}],
        )
        self.assertEqual(r2["my_status"], "queued_for_approval")
        rev_id = r2["my_revision_id"]
        self.assertEqual(
            self.daemon.state_conn.execute(
                "SELECT 1 FROM memory_edges WHERE source_id = ? AND target_id = ?", (dup_id, target)
            ).fetchone(),
            None,
        )
        prow = self.daemon.state_conn.execute(
            "SELECT tier, action FROM pending_revisions WHERE revision_id = ?", (rev_id,)
        ).fetchone()
        self.assertEqual((prow["tier"], prow["action"]), ("hard_hitl", "EDGE_ADD"))
        out = approve_pending_revision(
            self.daemon.tx, revision_id=rev_id, allowed_scopes={"global/user", "project/A"}
        )
        self.assertEqual(out["status"], "approved")
        self.assertEqual(out["edges_added"], 1)
        self.assertIsNotNone(
            self.daemon.state_conn.execute(
                "SELECT 1 FROM memory_edges WHERE source_id = ? AND target_id = ? AND relation='contradicts'",
                (dup_id, target),
            ).fetchone()
        )

    # Q4: clean NOOP edges는 Vault 원장에 기록되고, 이벤트·스냅샷 유실 시 원장으로 복원
    def test_edge_ledger_records_noop_and_restores_after_event_loss(self) -> None:
        target = self._add("기준 타깃 규칙")
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        r1 = ad.tool_remember(role="user", content="원장 중복 문장 데이터베이스", force=True, flush=True)
        dup_id = r1["my_memory_id"]
        r2 = ad.tool_remember(role="user", 
            content="원장 중복 문장 데이터베이스", force=False, flush=True,
            edges=[{"target_id": target, "relation": "contradicts", "reason": "감사 근거"}],
        )
        self.assertEqual(r2["my_status"], "noop")
        ledger = edges_ledger_path(self.paths.vault_dir)
        self.assertTrue(ledger.exists())
        entries = load_edge_ledger(self.paths.vault_dir)
        self.assertTrue(any(e["source_id"] == dup_id and e["target_id"] == target for e in entries))
        # 이벤트·스냅샷·아카이브 전부 제거하고 원장만 남긴다
        self._wipe_state(keep_snapshot=False, keep_archives=False)
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertGreaterEqual(rep["ledger_edges_applied"], 1)
        conn = connect_state_db(self.paths.state_db_path)
        try:
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM memory_edges WHERE source_id = ? AND target_id = ? AND relation='contradicts'",
                (dup_id, target),
            ).fetchone())
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)


if __name__ == "__main__":
    unittest.main()
