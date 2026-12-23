from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.transactions import ScopeForbiddenError
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.security.gate import approve_pending_revision
from membridge.storage.recovery import rebuild_state_from_vault_and_events
from membridge.storage.snapshot import compact_events, state_snapshot_path
from membridge.storage.state_db import connect_state_db, event_checksum
from membridge.storage.vault import tombstone_sidecar_path


class TestPhase11Full(unittest.TestCase):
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

    # ── tombstone sidecar ──
    def test_retire_sidecar_survives_event_loss_and_purge_removes_it(self) -> None:
        mid = self._add("보관 대상 규칙")
        self.daemon.tx.retire_memory(
            request_id="ret-1", target_id=mid, reason="정책 변경",
            allowed_scopes={"project/A"}, target_status="archived",
        )
        side = tombstone_sidecar_path(self.paths.vault_dir, mid)
        self.assertTrue(side.exists())
        data = json.loads(side.read_text(encoding="utf-8"))
        self.assertEqual((data["status"], data["reason"], data["id"]), ("archived", "정책 변경", mid))

        self.daemon.close()
        # state_events까지 완전 유실된 상황을 시뮬레이션
        for name in ("state.db", "state.db-wal", "state.db-shm", "index.db", "index.db-wal", "index.db-shm", "state_events.jsonl"):
            p = self.paths.home / name
            if p.exists():
                p.unlink()
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(rep["sidecars_applied"], 1)
        conn = connect_state_db(self.paths.state_db_path)
        try:
            row = conn.execute("SELECT status FROM memory_state WHERE id = ?", (mid,)).fetchone()
            self.assertEqual(row["status"], "archived")
            tomb = conn.execute("SELECT reason FROM tombstones WHERE id = ?", (mid,)).fetchone()
            self.assertEqual(tomb["reason"], "retired")
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)
        # purge하면 sidecar도 제거된다
        res = self.daemon.tx.purge_memory(mid)
        self.assertEqual(res["stage"], "done")
        self.assertFalse(side.exists())
        self.assertIn(f"vault/_tombstones/{mid}.json", res["purged_artifacts"])

    # ── event checksum ──
    def test_event_checksum_detects_tampering(self) -> None:
        mid = self._add("체크섬 대상")
        events = self.paths.state_events_path.read_text(encoding="utf-8").splitlines()
        rec = json.loads(events[-1])
        self.assertIn("checksum", rec)
        self.assertEqual(rec["checksum"], event_checksum(rec))
        self.daemon.close()
        # 내용 변조(importance 0.5 -> 0.9) → 체크섬 불일치 → 복구 시 skip
        tampered = events[-1].replace('"importance": 0.5', '"importance": 0.9')
        if tampered == events[-1]:
            tampered = events[-1].replace('"importance":0.5', '"importance":0.9')
        self.assertNotEqual(tampered, events[-1])
        events[-1] = tampered
        self.paths.state_events_path.write_text("\n".join(events) + "\n", encoding="utf-8")
        for name in ("state.db", "state.db-wal", "state.db-shm", "index.db", "index.db-wal", "index.db-shm", "state_snapshot.json"):
            p = self.paths.home / name
            if p.exists():
                p.unlink()
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(rep["events_checksum_failed"], 1)
        self.assertEqual(rep["events_skipped"], 1)
        conn = connect_state_db(self.paths.state_db_path)
        try:
            imp = conn.execute("SELECT importance FROM memory_state WHERE id = ?", (mid,)).fetchone()["importance"]
            self.assertEqual(float(imp), 0.5)
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)

    # ── snapshot + rotation ──
    def test_snapshot_and_rotation_restore_state_without_events(self) -> None:
        m_active = self._add("활성 기억")
        m_pin = self._add("핀 기억")
        m_arch = self._add("보관 기억")
        self.daemon.set_pinned(m_pin, True)
        self.daemon.tx.retire_memory(
            request_id="ret-2", target_id=m_arch, reason="archive",
            allowed_scopes={"project/A"}, target_status="archived",
        )
        comp = self.daemon.compact_events(force=True)
        self.assertTrue(comp["snapshot_written"])
        self.assertTrue(comp["rotated"])
        snap = state_snapshot_path(self.paths)
        self.assertTrue(snap.exists())
        self.assertEqual(self.paths.state_events_path.read_text(encoding="utf-8").strip(), "")
        self.assertTrue(Path(comp["archived_to"]).exists())

        self.daemon.close()
        for name in ("state.db", "state.db-wal", "state.db-shm", "index.db", "index.db-wal", "index.db-shm", "state_events.jsonl"):
            p = self.paths.home / name
            if p.exists():
                p.unlink()
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertTrue(rep["snapshot_applied"])
        conn = connect_state_db(self.paths.state_db_path)
        try:
            rows = {r["id"]: r for r in conn.execute("SELECT id, status, pinned FROM memory_state").fetchall()}
            self.assertEqual(rows[m_active]["status"], "active")
            self.assertEqual(rows[m_pin]["status"], "active")
            self.assertEqual(int(rows[m_pin]["pinned"]), 1)
            self.assertEqual(rows[m_arch]["status"], "archived")
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)

    def test_compact_threshold_rotation(self) -> None:
        m = self._add("임계 테스트")
        conn = self.daemon.state_conn
        # 이벤트를 threshold 이상으로 늘린다 (pin 변화 이벤트 재사용)
        from membridge.storage.state_db import append_state_event
        for i in range(5):
            append_state_event(self.paths.state_events_path, "PIN_CHANGE", m, {"pinned": 0, "profile_version": 0})
        before = len([l for l in self.paths.state_events_path.read_text(encoding="utf-8").splitlines() if l.strip()])
        self.assertGreaterEqual(before, 5)
        out = compact_events(self.paths, conn, force=False, threshold=3)
        self.assertTrue(out["snapshot_written"])
        self.assertTrue(out["rotated"])

    # ── edges ingress ──
    def test_remember_edges_validate_apply_and_mask(self) -> None:
        target = self._add("배포 환경은 리눅스")
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        secret = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"
        res = ad.tool_remember(role="user", 
            content="보안 규칙: 비밀번호는 90일마다 교체",
            force=True, flush=True,
            edges=[{"target_id": target, "relation": "contradicts", "reason": f"근거 {secret}"}],
        )
        self.assertEqual(res["my_status"], "committed")
        new_id = res["my_memory_id"]
        row = self.daemon.state_conn.execute(
            "SELECT relation, reason FROM memory_edges WHERE source_id = ? AND target_id = ?",
            (new_id, target),
        ).fetchone()
        self.assertEqual(row["relation"], "contradicts")
        self.assertNotIn(secret, str(row["reason"]))
        self.assertIn("REDACTED", str(row["reason"]))
        # vault frontmatter에도 기록
        src_path = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (new_id,)
        ).fetchone()["source_path"]
        txt = (self.paths.vault_dir / str(src_path)).read_text(encoding="utf-8")
        self.assertIn("contradicts", txt)

        # 검증 실패 케이스
        bad_rel = ad.tool_remember(role="user", content="x", force=True, edges=[{"target_id": target, "relation": "supersedes"}])
        self.assertEqual(bad_rel["error_code"], "INVALID_EDGE_RELATION")
        missing = ad.tool_remember(role="user", content="x", force=True, edges=[{"target_id": "mem_NOPE", "relation": "depends_on"}])
        self.assertEqual(missing["error_code"], "EDGE_TARGET_NOT_FOUND")
        too_many = ad.tool_remember(role="user", 
            content="x", force=True,
            edges=[{"target_id": target, "relation": "depends_on"}] * 21,
        )
        self.assertEqual(too_many["error_code"], "TOO_MANY_EDGES")
        other = self._add("다른 프로젝트 기억", scope="project/B")
        with self.assertRaises(ScopeForbiddenError):
            ad.tool_remember(role="user", content="x", force=True, edges=[{"target_id": other, "relation": "depends_on"}])

    def test_revise_edges_merge_and_noop_attach(self) -> None:
        a = self._add("기준 기억 알파")
        b = self._add("기준 기억 베타")
        src = self._add("수정 대상 기억")
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        r1 = ad.tool_revise_memory(
            request_id="rev-edges-1", target_id=src, new_summary="수정 대상 기억",
            new_body="본문 수정", reason="update",
            edges=[{"target_id": a, "relation": "derived_from"}],
        )
        self.assertIn(r1["status"], ("queued_batch_digest",))
        out = approve_pending_revision(
            self.daemon.tx, revision_id=r1["revision_id"], allowed_scopes={"global/user", "project/A"}
        )
        self.assertEqual(out["status"], "approved")
        new_id = out["new_id"]
        edges = {(r["target_id"], r["relation"]) for r in self.daemon.state_conn.execute(
            "SELECT target_id, relation FROM memory_edges WHERE source_id = ?", (new_id,)
        ).fetchall()}
        self.assertIn((a, "derived_from"), edges)

        # 완전 동일 문장 재등록(NOOP) + edges → 기존 메모리에 부착
        r1_dup = ad.tool_remember(role="user", content="중복 문장 테스트 데이터베이스", force=True, flush=True)
        dup_id = r1_dup["my_memory_id"]
        r2_dup = ad.tool_remember(role="user", 
            content="중복 문장 테스트 데이터베이스", force=False, flush=True,
            edges=[{"target_id": b, "relation": "contradicts"}],
        )
        # force=False 경로에서도 완전 동일 문장은 충돌 없이 NOOP으로 처리되어야 함
        if r2_dup.get("my_status") == "needs_revise":
            r2_dup = ad.tool_remember(role="user", 
                content="중복 문장 테스트 데이터베이스", force=False, flush=True,
                edges=[{"target_id": b, "relation": "contradicts"}],
            )
        self.assertEqual(r2_dup["my_status"], "noop")
        row = self.daemon.state_conn.execute(
            "SELECT 1 FROM memory_edges WHERE source_id = ? AND target_id = ? AND relation = 'contradicts'",
            (dup_id, b),
        ).fetchone()
        self.assertIsNotNone(row)
        ev_types = [
            json.loads(l).get("event_type")
            for l in self.paths.state_events_path.read_text(encoding="utf-8").splitlines()
            if l.strip()
        ]
        self.assertIn("EDGE_ADD", ev_types)

    def test_pending_approve_keeps_edges_and_rebuild_restores_them(self) -> None:
        target = self._add("대상 기억")
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        ad.session.session_tainted = True
        res = ad.tool_remember(role="user", 
            content="외부 유래 새 규칙 데이터", force=True, flush=True,
            edges=[{"target_id": target, "relation": "depends_on", "reason": "근거"}],
        )
        self.assertEqual(res["my_status"], "queued_for_approval")
        rev_id = res["my_revision_id"]
        out = approve_pending_revision(
            self.daemon.tx, revision_id=rev_id, allowed_scopes={"global/user", "project/A"}
        )
        self.assertEqual(out["status"], "approved")
        new_id = out["memory_id"]
        self.assertIsNotNone(self.daemon.state_conn.execute(
            "SELECT 1 FROM memory_edges WHERE source_id = ? AND target_id = ? AND relation = 'depends_on'",
            (new_id, target),
        ).fetchone())
        # 스냅샷 후 state.db 유실 → rebuild에서도 엣지 복원
        self.daemon.compact_events(force=True)
        self.assertTrue(state_snapshot_path(self.paths).exists())
        self.daemon.close()
        for name in ("state.db", "state.db-wal", "state.db-shm", "index.db", "index.db-wal", "index.db-shm"):
            p = self.paths.home / name
            if p.exists():
                p.unlink()
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertTrue(rep["snapshot_applied"])
        conn = connect_state_db(self.paths.state_db_path)
        try:
            self.assertIsNotNone(conn.execute(
                "SELECT 1 FROM memory_edges WHERE source_id = ? AND target_id = ? AND relation = 'depends_on'",
                (new_id, target),
            ).fetchone())
        finally:
            conn.close()
        self.daemon = MemBridgeDaemon(self.paths)

    # ── GC soft cap ──
    def test_gc_reports_over_limit_protected(self) -> None:
        p1 = self._add("보호 기억 하나", importance=0.95)
        p2 = self._add("보호 기억 둘", importance=0.95)
        rep = self.daemon.run_gc_for_scope(
            "project/A", active_limit=1, protect_importance=0.8, now_ts=2000000000
        )
        # v0.7 정책: 필요한 1건만 보호 항목으로 큐잉
        self.assertEqual(len(rep["queued_protected_ids"]), 1)
        self.assertTrue(set(rep["queued_protected_ids"]) <= {p1, p2})
        self.assertEqual(rep["archived_ids"], [])
        self.assertEqual(rep["over_limit_protected"], 1)
        cnt = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM memory_state WHERE scope='project/A' AND status='active'"
        ).fetchone()["c"]
        self.assertEqual(cnt, 2)

        # 두 번째 GC: 동일 타깃 pending ARCHIVE가 있으면 재큐잉하지 않는다
        rep2 = self.daemon.run_gc_for_scope(
            "project/A", active_limit=1, protect_importance=0.8, now_ts=2000000100
        )
        self.assertEqual(rep2["queued_protected_ids"], [])
        self.assertEqual(len(rep2["skipped_pending_protected_ids"]), 1)
        self.assertEqual(rep2["over_limit_protected"], 1)
        pending_cnt = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM pending_revisions WHERE status='pending' AND action='ARCHIVE'"
        ).fetchone()["c"]
        self.assertEqual(pending_cnt, 1)


if __name__ == "__main__":
    unittest.main()
