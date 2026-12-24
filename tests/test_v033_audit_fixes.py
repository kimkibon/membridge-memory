from __future__ import annotations

import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.lockfile import ExclusiveFileLock
from membridge.daemon.server import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.retrieval.search import recall_index
from membridge.security.gate import approve_pending_revision, enqueue_pending_revision, finalize_turn_mutations
from membridge.storage.recovery import rebuild_state_from_vault_and_events

SECRET = "sk-proj-abcdefghijklmnopqrstuvwxyz1234567890"


class TestV033AuditFixes(unittest.TestCase):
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

    # I1: MCP revise 경로 마스킹 + purge 후 시크릿 잔존 제거
    def test_mcp_revise_masks_secret_and_purge_leaves_no_residue(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="기존 규칙", body="원본"), idempotency_key="s1"
        )
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        res = ad.tool_revise_memory(
            request_id="r1", target_id=m.memory_id, new_summary="키 규칙",
            new_body=f"key: {SECRET}", reason="update",
        )
        self.assertEqual(res["status"], "queued_batch_digest")
        self.assertIn("OPENAI_KEY", res["masked_kinds"])
        self.assertFalse(SECRET in str(res))
        pending_payload = str(
            self.daemon.state_conn.execute(
                "SELECT candidate_payload_json FROM pending_revisions WHERE revision_id = ?",
                (res["revision_id"],),
            ).fetchone()[0]
        )
        self.assertNotIn(SECRET, pending_payload)
        self.assertIn("REDACTED", pending_payload)

        ap = approve_pending_revision(
            self.daemon.tx, revision_id=res["revision_id"], allowed_scopes={"global/user", "project/A"}
        )
        self.assertEqual(ap["status"], "approved")
        new_id = ap["new_id"]
        row = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (new_id,)
        ).fetchone()
        vault_text = (self.paths.vault_dir / str(row["source_path"])).read_text(encoding="utf-8")
        self.assertNotIn(SECRET, vault_text)
        self.assertIn("REDACTED:OPENAI_KEY", vault_text)

        # 승인 후 pending payload 스크럽 + purge 후 state.db 원문 바이트 잔존 없음
        self.daemon.tx.purge_memory(new_id)
        self.assertNotIn(SECRET.encode(), self.paths.state_db_path.read_bytes())

    def test_mcp_revise_hook_finalize_path_also_masks(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="기존2", body="b"), idempotency_key="s2"
        )
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes", supports_turn_hooks=True)
        st = ad.tool_revise_memory(
            request_id="rq2", target_id=m.memory_id, new_summary="키 규칙", new_body=f"sk: {SECRET}", reason="u"
        )
        self.assertEqual(st["status"], "staged_until_turn_end")
        fin = finalize_turn_mutations(
            self.daemon.tx,
            session_id=ad.session.session_id,
            allowed_scopes=ad.session.allowed_scopes,
            session_tainted=False,
            user_utterance="키 규칙으로 바꿔",
            user_event_id="evt1",
        )
        self.assertEqual(fin[0]["status"], "committed")
        row = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (fin[0]["new_id"],)
        ).fetchone()
        txt = (self.paths.vault_dir / str(row["source_path"])).read_text(encoding="utf-8")
        self.assertNotIn(SECRET, txt)
        self.assertIn("REDACTED", txt)

    # I2: 오염 hookless 세션은 hard_hitl
    def test_tainted_hookless_revise_and_retire_use_hard_hitl(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="규칙 X", body="b"), idempotency_key="t1"
        )
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="cursor")
        ad.session.session_tainted = True
        r = ad.tool_revise_memory(
            request_id="q3", target_id=m.memory_id, new_summary="규칙 Y", new_body="b2", reason="injected"
        )
        self.assertEqual(r["status"], "queued_hard_hitl")
        self.assertEqual(r["tier"], "hard_hitl")
        row = self.daemon.state_conn.execute(
            "SELECT tier, status FROM pending_revisions WHERE revision_id = ?", (r["revision_id"],)
        ).fetchone()
        self.assertEqual((row["tier"], row["status"]), ("hard_hitl", "pending"))
        rt = ad.tool_retire_memory(request_id="q4", target_id=m.memory_id, reason="injected")
        self.assertEqual(rt["tier"], "hard_hitl")

    # D7: 기본 recall은 untrusted 기억을 제외하고, 명시적 include_untrusted=True에서만 노출·오염 전파
    def test_recall_of_untrusted_memory_marks_session_tainted(self) -> None:
        self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A", summary="외부 웹 스크래핑 규칙 데이터베이스",
                body="외부 내용", trust_level="external_untrusted",
                taint_flags=["external_untrusted"],
            ),
            idempotency_key="u1",
        )
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        self.assertFalse(ad.session.session_tainted)
        res = ad.tool_recall_index(query="데이터베이스")
        self.assertEqual(len(res["items"]), 0)
        self.assertFalse(ad.session.session_tainted)
        self.assertFalse(res["meta"]["session_tainted"])
        res2 = ad.tool_recall_index(query="데이터베이스", include_untrusted=True)
        self.assertEqual(len(res2["items"]), 1)
        self.assertTrue(ad.session.session_tainted)
        self.assertTrue(res2["meta"]["session_tainted"])

    # I4: 재색인 실패 후에도 데몬 index 연결이 살아 있어야 함 (POSIX에서도 동일하게 검증하도록 os.replace 실패를 모의)
    def test_failed_purge_keeps_daemon_index_usable_and_resumes(self) -> None:
        from unittest import mock

        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="대상 기억", body="b"), idempotency_key="p1"
        )
        # 플랫폼 독립적으로 Windows 파일 공유 위반과 동일한 실패를 주입한다.
        with mock.patch(
            "membridge.daemon.transactions.os.replace",
            side_effect=PermissionError("locked"),
        ), mock.patch("time.sleep", return_value=None):
            with self.assertRaises(OSError):
                self.daemon.tx.purge_memory(m.memory_id)
        # 실패 직후에도 recall이 닫힌 커넥션 오류 없이 동작해야 함
        hits = recall_index(
            self.daemon.state_conn, self.daemon.tx.index_conn, query="대상 기억",
            allowed_scopes={"project/A"},
        )
        self.assertIsInstance(hits, list)
        job_id = self.daemon.state_conn.execute(
            "SELECT job_id, stage FROM purge_jobs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(job_id["stage"], "state_cleaned")
        # 실패 원인이 제거된 뒤 재개하면 정상 완료
        res = self.daemon.tx.purge_memory(m.memory_id, job_id=str(job_id["job_id"]))
        self.assertEqual(res["stage"], "done")
        hits2 = recall_index(
            self.daemon.state_conn, self.daemon.tx.index_conn, query="대상 기억",
            allowed_scopes={"project/A"},
        )
        self.assertEqual(hits2, [])

    # I5: 손상된 state_events 줄은 건너뛰고 복구
    def test_rebuild_skips_corrupt_event_lines(self) -> None:
        self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="복구 테스트", body="b"), idempotency_key="e1"
        )
        self.daemon.close()
        with open(self.paths.state_events_path, "a", encoding="utf-8") as f:
            f.write("{broken json\n")
        self.paths.state_db_path.unlink()
        self.paths.index_db_path.unlink()
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(rep["status"], "rebuilt")
        self.assertEqual(rep["events_skipped"], 1)
        self.assertEqual(rep["active_indexed"], 1)
        self.daemon = MemBridgeDaemon(self.paths)

    # I8: 멀티라인 기억도 충돌 감지
    def test_multiline_remember_detects_conflict(self) -> None:
        self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="데이터베이스는 SQLite WAL 사용", body="x"),
            idempotency_key="m1",
        )
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        res = ad.tool_remember(role="user", content="메모\n데이터베이스는 PostgreSQL 사용")
        self.assertEqual(res["status"], "needs_revise")

    # I9: 완전 동일 문장은 NOOP으로 처리되어 confirm_count 증가
    def test_duplicate_remember_takes_noop_path(self) -> None:
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        r1 = ad.tool_remember(role="user", content="데이터베이스는 SQLite WAL 사용한다", flush=True)
        self.assertEqual(r1["my_status"], "committed")
        r2 = ad.tool_remember(role="user", content="데이터베이스는 SQLite WAL 사용한다", flush=True)
        self.assertEqual(r2["my_status"], "noop")
        self.assertEqual(r2["my_memory_id"], r1["my_memory_id"])
        row = self.daemon.state_conn.execute(
            "SELECT confirm_count FROM memory_state WHERE id = ?", (r1["my_memory_id"],)
        ).fetchone()
        self.assertEqual(row["confirm_count"], 1)

    # I10: purge/unpin된 핀 ID는 removed_pinned_ids로 분리
    def test_meta_separates_removed_pinned_ids(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="핀 규칙", body="b"), idempotency_key="p2"
        )
        d = self.daemon
        ad = MemBridgeMCPAdapter(d, project_id="A", agent_id="hermes")
        d.set_pinned(m.memory_id, True)
        meta1 = ad.tool_recall_index(query="없는쿼리")["meta"]
        self.assertIn(m.memory_id, meta1["changed_pinned_ids"])
        d.tx.purge_memory(m.memory_id)
        meta2 = ad.tool_recall_index(query="없는쿼리")["meta"]
        self.assertNotIn(m.memory_id, meta2["changed_pinned_ids"])
        self.assertIn(m.memory_id, meta2["removed_pinned_ids"])

    # I11: approve ADD 페이로드 검증
    def test_approve_add_rejects_invalid_importance_and_empty_summary(self) -> None:
        rev = enqueue_pending_revision(
            self.daemon.state_conn, tier="batch_digest", action="ADD", target_id=None,
            candidate_payload={"scope": "project/A", "summary": "이상 중요도", "body": "b", "importance": 1.5},
            reason="t",
        )
        out = approve_pending_revision(
            self.daemon.tx, revision_id=rev, allowed_scopes={"global/user", "project/A"}
        )
        self.assertEqual(out["status"], "invalid_payload")
        self.assertEqual(out["field"], "importance")
        st = self.daemon.state_conn.execute(
            "SELECT status FROM pending_revisions WHERE revision_id = ?", (rev,)
        ).fetchone()
        self.assertEqual(st["status"], "pending")

        rev2 = enqueue_pending_revision(
            self.daemon.state_conn, tier="batch_digest", action="ADD", target_id=None,
            candidate_payload={"scope": "project/A", "summary": "   ", "body": "b", "importance": 0.5},
            reason="t2",
        )
        out2 = approve_pending_revision(
            self.daemon.tx, revision_id=rev2, allowed_scopes={"global/user", "project/A"}
        )
        self.assertEqual(out2["status"], "invalid_payload")
        self.assertEqual(out2["field"], "summary")

    # I12: 존재하지 않는 id purge 무부작용 / valid_until 만료 즉시 recall 제외
    def test_purge_unknown_id_no_side_effects_and_expired_hidden_from_recall(self) -> None:
        res = self.daemon.tx.purge_memory("mem_DOESNOTEXIST")
        self.assertEqual(res["status"], "not_found")
        self.assertEqual(
            self.daemon.state_conn.execute("SELECT COUNT(*) AS c FROM tombstones").fetchone()["c"], 0
        )
        self.assertEqual(
            self.daemon.state_conn.execute("SELECT COUNT(*) AS c FROM purge_jobs").fetchone()["c"], 0
        )

        self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="만료된 규칙 데이터베이스", body="b", valid_until=1),
            idempotency_key="v1",
        )
        hits = recall_index(
            self.daemon.state_conn, self.daemon.tx.index_conn, query="데이터베이스",
            allowed_scopes={"project/A"},
        )
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
