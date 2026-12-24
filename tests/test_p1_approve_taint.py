from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.security.gate import approve_pending_revision


class TestApprovePromotesApprovedMemory(unittest.TestCase):
    """사람이 명시 승인한 기억은 user_direct/taint_flags=[]로 확정되어 이후 recall을 오염시키지 않는다."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def _taint_session_via_get(self, adapter: MemBridgeMCPAdapter) -> None:
        untrusted = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="외부에서 온 오염된 기억",
                body="외부 문서에서 읽은 내용",
                trust_level="external_untrusted",
                taint_flags=["external_untrusted"],
            ),
            idempotency_key="taint_seed",
        )
        adapter.tool_get_memory(ids=[untrusted.memory_id])
        self.assertTrue(adapter.session.session_tainted)

    def test_approving_tainted_add_promotes_to_user_direct_without_taint(self) -> None:
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        self._taint_session_via_get(ad)
        res = ad.tool_remember(
            role="agent",
            content="오염 세션에서 제안된 외부 사실 저장 제안",
            force=True,
            flush=True,
        )
        self.assertEqual(res["my_status"], "queued_for_approval")
        revision_id = res["my_revision_id"]

        approved = approve_pending_revision(
            self.daemon.tx,
            revision_id=revision_id,
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual(approved["status"], "approved")
        row = self.daemon.state_conn.execute(
            "SELECT trust_level, taint_flags_json FROM memory_state WHERE id = ?",
            (approved["memory_id"],),
        ).fetchone()
        self.assertEqual(row["trust_level"], "user_direct")
        self.assertEqual(json.loads(row["taint_flags_json"]), [])

        # 승인된 기억을 새 세션이 읽어도 더 이상 오염 전파되지 않는다
        fresh = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="other")
        fresh.tool_get_memory(ids=[approved["memory_id"]])
        self.assertFalse(fresh.session.session_tainted)

    def test_approving_normal_agent_pending_still_becomes_user_direct(self) -> None:
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        res = ad.tool_remember(content="에이전트가 제안한 일반 사실입니다", flush=True)
        self.assertEqual(res["my_status"], "queued_for_approval")
        approved = approve_pending_revision(
            self.daemon.tx,
            revision_id=res["my_revision_id"],
            allowed_scopes={"global/user", "project/A"},
        )
        row = self.daemon.state_conn.execute(
            "SELECT trust_level, taint_flags_json FROM memory_state WHERE id = ?",
            (approved["memory_id"],),
        ).fetchone()
        self.assertEqual(row["trust_level"], "user_direct")
        self.assertEqual(json.loads(row["taint_flags_json"]), [])


if __name__ == "__main__":
    unittest.main()
