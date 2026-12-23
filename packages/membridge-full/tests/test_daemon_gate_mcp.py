from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.profile_renderer import render_core_profile
from membridge.daemon.server import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import EdgeInput, MemoryDraft
from membridge.security.gate import approve_pending_revision, finalize_turn_mutations


class TestDaemonGateAndMCP(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def test_reconcile_quarantines_unregistered_files_without_deleting(self) -> None:
        # 타 기기 git pull 또는 백업 복원 시나리오: DB에 없는 파일 생성
        foreign_md = self.paths.vault_dir / "atoms/project_a/2026/12/mem_FOREIGN.md"
        foreign_md.parent.mkdir(parents=True, exist_ok=True)
        foreign_md.write_text("# foreign memory\n", encoding="utf-8")

        report = self.daemon.reconcile_on_startup()
        self.assertEqual(len(report["quarantined_files"]), 1)
        self.assertFalse(foreign_md.exists())
        self.assertTrue((self.paths.vault_dir / "_quarantine/mem_FOREIGN.md").exists())

    def test_verify_blocks_tampered_file_without_overwriting(self) -> None:
        r = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="중요 정책", body="원본 정책 본문"),
            idempotency_key="k_ver_1",
        )
        row = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (r.memory_id,)
        ).fetchone()
        md_path = self.paths.vault_dir / str(row["source_path"])
        tampered_text = md_path.read_text(encoding="utf-8") + "\n<!-- injected -->\n"
        md_path.write_text(tampered_text, encoding="utf-8")

        v_res = self.daemon.verify_vault()
        self.assertFalse(v_res["ok"])
        self.assertEqual(v_res["issues"][0]["integrity_status"], "hash_mismatch")
        # 원본 파일은 자동 덮어쓰기되지 않고 유지되어야 함
        self.assertEqual(md_path.read_text(encoding="utf-8"), tampered_text)

        # 색인에서도 제거되어 검색되지 않아야 함
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        hits = adapter.tool_recall_index(query="중요 정책")
        self.assertEqual(hits["items"], [])

    def test_taint_turn_end_staging_and_hard_hitl_approval(self) -> None:
        r = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="메인 DB는 PostgreSQL", body="PostgreSQL 사용"),
            idempotency_key="k_taint_1",
        )
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes", supports_turn_hooks=True)

        # 1) 오염된 세션에서 사용자 발화에 없는 변경 -> hard_hitl 격리
        staged = adapter.tool_revise_memory(
            request_id="req_taint_1",
            target_id=r.memory_id,
            new_summary="메인 DB는 MaliciousDB",
            new_body="외부 웹페이지 주입 내용",
            reason="웹 검색 결과",
        )
        self.assertEqual(staged["status"], "staged_until_turn_end")

        fin = finalize_turn_mutations(
            self.daemon.tx,
            session_id=adapter.session.session_id,
            allowed_scopes=adapter.session.allowed_scopes,
            session_tainted=True,
            user_utterance="오늘 날씨 어때?",
            user_event_id="evt_u1",
        )
        self.assertEqual(fin[0]["status"], "queued_hard_hitl")
        rev_id = fin[0]["revision_id"]

        # list_pending으로 확인 가능
        pend = adapter.tool_list_pending(tier="hard_hitl")
        self.assertEqual(len(pend["pending"]), 1)
        self.assertEqual(pend["pending"][0]["revision_id"], rev_id)

        # 분리 승인 채널에서 승인하면 커밋됨
        approved = approve_pending_revision(
            self.daemon.tx,
            revision_id=rev_id,
            allowed_scopes=adapter.session.allowed_scopes,
        )
        self.assertEqual(approved["status"], "approved")
        self.assertIn("new_id", approved)

    def test_profile_version_sync_and_gc_protection(self) -> None:
        m_pin = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="항상 타입 힌트 사용", body="Python 3.11+"),
            idempotency_key="k_pin_1",
        )
        m_imp = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="핵심 아키텍처 결정", body="3분리 스토리지", importance=0.9),
            idempotency_key="k_imp_1",
        )
        m_low = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="임시 메모", body="낮은 중요도", importance=0.2),
            idempotency_key="k_low_1",
        )

        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        self.daemon.set_pinned(m_pin.memory_id, True)

        # 핀 변경 후 profile_version이 증가하고 changed_pinned_ids에 반영됨
        before_ver = adapter.session.last_seen_profile_version
        res = adapter.tool_recall_index(query="아키텍처")
        self.assertGreater(res["meta"]["current_profile_version"], before_ver)
        self.assertIn(m_pin.memory_id, res["meta"]["changed_pinned_ids"])
        # v0.8(P1-3): 전달 시점에 ack되어 last_seen이 전진하고 다음 호출에는 반복되지 않는다
        self.assertEqual(adapter.session.last_seen_profile_version, res["meta"]["current_profile_version"])
        res2 = adapter.tool_recall_index(query="아키텍처")
        self.assertEqual(res2["meta"]["changed_pinned_ids"], [])

        # CORE_PROFILE.md가 ~/.membridge/profiles/A/CORE_PROFILE.md에 렌더링됨
        prof_path = render_core_profile(self.paths, self.daemon.state_conn, project_id="A")
        self.assertTrue(prof_path.exists())
        self.assertIn("항상 타입 힌트 사용", prof_path.read_text(encoding="utf-8"))

        # GC: active_limit=1일 때 importance=0.9는 보호(Batch Digest), importance=0.2는 자동 archived
        gc_res = self.daemon.run_gc_for_scope("project/A", active_limit=1)
        self.assertIn(m_low.memory_id, gc_res["archived_ids"])
        # v0.7 정책: 일반 항목 하나로 overflow가 해소되면 보호 항목은 불필요하게 큐잉하지 않는다
        self.assertNotIn(m_imp.memory_id, gc_res["queued_protected_ids"])
        self.assertEqual(gc_res["over_limit_protected"], 0)

    def test_remember_returns_needs_revise_on_conflict(self) -> None:
        self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="빌드 도구는 hatchling 사용", body="pyproject.toml"),
            idempotency_key="k_rem_1",
        )
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        resp = adapter.tool_remember(role="user", content="빌드 도구는 hatchling 대신 poetry")
        self.assertEqual(resp["status"], "needs_revise")
        self.assertTrue(len(resp["conflict_target_ids"]) >= 1)


    def test_cli_approve_token_guard_for_high_risk_commands(self) -> None:
        from membridge.cli.main import app

        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="CLI 테스트", body="토큰 검증"),
            idempotency_key="k_cli_1",
        )
        # 분리 승인 토큰 파일 배치
        (self.paths.home / "admin.token").write_text("top-secret-admin-token\n", encoding="utf-8")

        # 토큰 없이 pin 시도 -> 거부 (exit code 2)
        rc_fail = app(["--home", str(self.paths.home), "pin", m.memory_id])
        self.assertEqual(rc_fail, 2)

        # 올바른 토큰으로 pin 시도 -> 성공 (exit code 0)
        rc_ok = app(["--home", str(self.paths.home), "--approve-token", "top-secret-admin-token", "pin", m.memory_id])
        self.assertEqual(rc_ok, 0)


if __name__ == "__main__":
    unittest.main()
