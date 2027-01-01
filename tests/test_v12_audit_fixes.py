"""Audit follow-up regressions (2026-12-27): P-02 IPC timeout/retry, P-04 archive score."""
from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import tempfile
import time
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.daemon.server import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.mcp.stdio_server import create_mcp_server
from membridge.models import MemoryDraft
from membridge.retrieval.search import search_archive
from membridge.security.gate import approve_pending_revision, decide_tier


class TestGlobalScopeApprovalPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def test_project_agent_global_write_requires_approval(self) -> None:
        adapter = MemBridgeMCPAdapter(
            self.daemon, project_id="A", agent_id="hermes", mode="project"
        )
        out = adapter.tool_remember(
            content="전사 공통 배포 규칙", scope="global/user", role="agent", flush=True
        )
        self.assertEqual(out.get("status"), "approval_required")
        self.assertEqual(out.get("tier"), "hard_hitl")
        self.assertEqual(out.get("error_code"), "GLOBAL_SCOPE_APPROVAL_REQUIRED")
        self.assertTrue(out.get("revision_id"))
        pending = self.daemon.state_conn.execute(
            "SELECT status, action FROM pending_revisions WHERE revision_id = ?",
            (out["revision_id"],),
        ).fetchone()
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["action"], "ADD")
        self.assertEqual(
            self.daemon.state_conn.execute(
                "SELECT COUNT(*) FROM memory_state WHERE scope = 'global/user'"
            ).fetchone()[0],
            0,
        )
        approved = approve_pending_revision(
            self.daemon.tx,
            revision_id=out["revision_id"],
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(
            self.daemon.state_conn.execute(
                "SELECT COUNT(*) FROM memory_state WHERE scope = 'global/user'"
            ).fetchone()[0],
            1,
        )

    def test_project_user_direct_global_write_is_allowed(self) -> None:
        adapter = MemBridgeMCPAdapter(
            self.daemon, project_id="A", agent_id="hermes", mode="project"
        )
        out = adapter.tool_remember(
            content="사용자가 직접 요청한 전역 규칙", scope="global/user", role="user", flush=True
        )
        self.assertNotEqual(out.get("status"), "approval_required")
        self.assertEqual(pending_count(self.daemon, "global/user"), 0)


def pending_count(daemon: MemBridgeDaemon, scope: str) -> int:
    rows = daemon.state_conn.execute(
        "SELECT candidate_payload_json FROM pending_revisions WHERE status = 'pending'"
    ).fetchall()
    return sum(1 for r in rows if json.loads(r["candidate_payload_json"]).get("scope") == scope)


class TestIpcTimeoutRegression(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self.server = MemBridgeIPCServer(self.daemon, transport="tcp")
        self.server.start(background=True)
        self.client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)

    def tearDown(self) -> None:
        self.server.stop()
        self.daemon.close()
        self.tmp.cleanup()

    def test_default_ipc_timeout_is_at_least_sixty_seconds(self) -> None:
        default = inspect.signature(MemBridgeIPCClient.call).parameters["timeout"].default
        self.assertGreaterEqual(float(default), 60.0)

    def test_read_timeout_does_not_resend_mutating_request(self) -> None:
        calls: int = 0
        original = self.server._dispatch

        def slow_dispatch(method, params):
            nonlocal calls
            if method == "remember":
                calls += 1
                time.sleep(0.25)
            return original(method, params)

        self.server._dispatch = slow_dispatch  # type: ignore[method-assign]
        bound = self.client.call("bind_session", {"project_id": "A", "agent_id": "hermes"})
        with self.assertRaises(TimeoutError):
            self.client.call(
                "remember",
                {
                    "session_id": bound["session_id"],
                    "content": "타임아웃 재전송 금지 테스트 기억",
                    "flush": True,
                },
                timeout=0.05,
            )
        time.sleep(0.30)
        self.assertEqual(calls, 1)


class TestArchiveScoreRegression(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        for i, summary in enumerate(
            (
                "PostgreSQL 데이터베이스 백업 결정",
                "데이터베이스 복구 절차",
                "데이터베이스 연결 설정",
            )
        ):
            m = self.daemon.tx.commit_add(
                MemoryDraft(
                    scope="project/A",
                    summary=summary,
                    body=f"{summary} 본문 {i}",
                    importance=0.7,
                    trust_level="agent_generated",
                ),
                idempotency_key=f"archive-score-{i}",
            )
            self.daemon.tx.retire_memory(
                request_id=f"archive-score-retire-{i}",
                target_id=m.memory_id,
                reason="archive score test",
                allowed_scopes={"global/user", "project/A"},
                target_status="archived",
            )

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def test_search_archive_returns_positive_monotonic_score(self) -> None:
        hits = search_archive(
            self.daemon.tx.index_conn,
            query="데이터베이스",
            allowed_scopes={"global/user", "project/A"},
            state_conn=self.daemon.state_conn,
            limit=5,
        )
        self.assertGreaterEqual(len(hits), 2)
        scores = [h.get("score") for h in hits]
        self.assertTrue(all(isinstance(s, (int, float)) and s > 0 for s in scores))
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_mcp_search_archive_exposes_score(self) -> None:
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        result = adapter.tool_search_archive(query="데이터베이스", limit=5)
        items = result["items"]
        self.assertGreaterEqual(len(items), 2)
        self.assertTrue(all(isinstance(i.get("score"), (int, float)) and i["score"] > 0 for i in items))


class TestPolicyFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def _add(self, summary: str, *, kind: str = "atom", **kw) -> str:
        return self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary=summary, body=f"본문 {summary}", kind=kind, **kw),
            idempotency_key=f"k:{summary}",
        ).memory_id

    def test_p07_untrusted_target_mutation_is_always_hard_hitl(self) -> None:
        target = self._add("외부에서 온 신뢰 불가 기억", trust_level="external_untrusted")
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        self.assertFalse(adapter.session.session_tainted)
        revised = adapter.tool_revise_memory(
            request_id="p07-rev",
            target_id=target,
            new_summary="정정 요청",
            new_body="정정 본문",
            reason="검토",
        )
        self.assertEqual(revised["tier"], "hard_hitl")
        self.assertFalse(adapter.session.session_tainted)
        retired = adapter.tool_retire_memory(
            request_id="p07-ret", target_id=target, reason="폐기 검토"
        )
        self.assertEqual(retired["tier"], "hard_hitl")
        self.assertFalse(adapter.session.session_tainted)
        self.assertEqual(decide_tier(action="RETIRE", trust_level="agent_generated", confidence=0.9, target_untrusted=True), "hard_hitl")

    def test_p03_gc_protects_decision_and_synthesis_kinds(self) -> None:
        dec = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A", summary="보호할 결정", body="결정 본문", kind="decision",
                decision={"chosen": "PostgreSQL", "rationale": "검증된 선택"}, importance=0.70,
            ),
            idempotency_key="p03-dec",
        ).memory_id
        dec_hash = str(self.daemon.state_conn.execute(
            "SELECT content_hash FROM memory_state WHERE id = ?", (dec,)
        ).fetchone()["content_hash"])
        syn = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A", summary="보호할 합성", body="합성 본문", kind="synthesis",
                synthesis_sources=[{"source_id": dec, "source_hash": dec_hash}], importance=0.65,
            ),
            idempotency_key="p03-syn",
        ).memory_id
        atom = self._add("상한 초과 일반 기억", importance=0.20)
        # 결정·합성이 먼저 보호 큐잉되도록 last_confirmed_at을 정렬
        self.daemon.state_conn.execute(
            "UPDATE memory_state SET last_confirmed_at = 100 WHERE id IN (?, ?)", (dec, syn)
        )
        self.daemon.state_conn.commit()
        rep = self.daemon.run_gc_for_scope("project/A", active_limit=1, now_ts=2000000000)
        self.assertIn(atom, rep["archived_ids"])
        self.assertNotIn(dec, rep["archived_ids"])
        self.assertNotIn(syn, rep["archived_ids"])
        self.assertTrue(set(rep["queued_protected_ids"]) <= {dec, syn})
        rows = {
            str(r["id"]): str(r["status"])
            for r in self.daemon.state_conn.execute(
                "SELECT id, status FROM memory_state WHERE id IN (?, ?, ?)", (dec, syn, atom)
            ).fetchall()
        }
        self.assertEqual(rows[dec], "active")
        self.assertEqual(rows[syn], "active")

    def test_p09_pending_synthesis_is_not_duplicated(self) -> None:
        for i, (summary, rationale) in enumerate((
            ("DB는 PostgreSQL 16", "보안 경계를 지키면서 pgvector로 검색한다"),
            ("캐시는 Redis 7", "보안 경계 안에서 세션 캐시를 처리한다"),
            ("배포는 blue-green", "보안 경계를 유지하고 즉시 롤백한다"),
        )):
            self.daemon.tx.commit_add(
                MemoryDraft(
                    scope="project/A", summary=summary, body=summary, kind="decision",
                    decision={"chosen": summary, "rationale": rationale},
                ),
                idempotency_key=f"p09-src-{i}",
            )
        first = self.daemon.synthesize("project/A")
        self.assertEqual(first["status"], "queued_for_approval")
        second = self.daemon.synthesize("project/A")
        self.assertEqual(second["status"], "skipped")
        self.assertEqual(second["reason"], "PENDING_DUPLICATE")
        count = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM pending_revisions WHERE status='pending' AND action='ADD'"
        ).fetchone()["c"]
        self.assertEqual(count, 1)

    def test_p09_new_synthesis_supersedes_old_active_synthesis(self) -> None:
        for i, (summary, rationale) in enumerate((
            ("DB는 PostgreSQL 16", "보안 경계를 지키면서 pgvector로 검색한다"),
            ("캐시는 Redis 7", "보안 경계 안에서 세션 캐시를 처리한다"),
            ("배포는 blue-green", "보안 경계를 유지하고 즉시 롤백한다"),
        )):
            self.daemon.tx.commit_add(
                MemoryDraft(
                    scope="project/A", summary=summary, body=summary, kind="decision",
                    decision={"chosen": summary, "rationale": rationale},
                ),
                idempotency_key=f"p09-sup-{i}",
            )
        first_rev = self.daemon.synthesize("project/A")["revision_id"]
        syn1 = approve_pending_revision(
            self.daemon.tx, revision_id=first_rev, allowed_scopes={"project/A", "global/user"}
        )["memory_id"]
        src_id = self.daemon.state_conn.execute(
            "SELECT id FROM memory_state WHERE scope='project/A' AND kind='decision' ORDER BY created_at LIMIT 1"
        ).fetchone()["id"]
        self.daemon.tx.revise_memory(
            request_id="p09-revise-src",
            target_id=str(src_id),
            new_summary="DB는 PostgreSQL 17",
            new_body="버전 갱신",
            reason="최신화",
            allowed_scopes={"project/A", "global/user"},
        )
        second_rev = self.daemon.synthesize("project/A")["revision_id"]
        approved = approve_pending_revision(
            self.daemon.tx, revision_id=second_rev, allowed_scopes={"project/A", "global/user"}
        )
        self.assertIn(syn1, approved.get("superseded_ids", []))
        old_row = self.daemon.state_conn.execute(
            "SELECT status FROM memory_state WHERE id = ?", (syn1,)
        ).fetchone()
        self.assertEqual(old_row["status"], "superseded")
        edge = self.daemon.state_conn.execute(
            "SELECT 1 FROM memory_edges WHERE source_id = ? AND target_id = ? AND relation = 'supersedes'",
            (approved["memory_id"], syn1),
        ).fetchone()
        self.assertIsNotNone(edge)


class TestMCPStructuredErrors(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self.server = MemBridgeIPCServer(self.daemon, transport="tcp")
        self.server.start(background=True)

    def tearDown(self) -> None:
        self.server.stop()
        self.daemon.close()
        self.tmp.cleanup()

    @unittest.skipUnless(
        importlib.util.find_spec("mcp") is not None,
        "mcp optional dependency not installed (stdlib-only CI path)",
    )
    def test_mcp_forbidden_scope_is_structured_error(self) -> None:
        mcp = create_mcp_server(run_dir=self.paths.run_dir, project_id="A", agent_id="hermes")
        res = asyncio.run(mcp.call_tool("remember", {"content": "권한 밖 메모리", "scope": "project/secret"}))
        self.assertTrue(getattr(res, "is_error", getattr(res, "isError", False)))
        text = "".join(getattr(c, "text", "") for c in getattr(res, "content", []))
        data = json.loads(text)
        self.assertEqual(data["error_code"], "FORBIDDEN_SCOPE")
        self.assertEqual(data["status"], "error")

    @unittest.skipUnless(
        importlib.util.find_spec("mcp") is not None,
        "mcp optional dependency not installed (stdlib-only CI path)",
    )
    def test_mcp_conflict_is_structured_error(self) -> None:
        target = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="이미 폐기됨", body="본문", trust_level="agent_generated"),
            idempotency_key="p06-conflict",
        ).memory_id
        self.daemon.tx.retire_memory(
            request_id="p06-retire", target_id=target, reason="test",
            allowed_scopes={"project/A", "global/user"}, target_status="archived",
        )
        mcp = create_mcp_server(run_dir=self.paths.run_dir, project_id="A", agent_id="hermes")
        res = asyncio.run(mcp.call_tool("revise_memory", {
            "request_id": "p06-rev", "target_id": target, "new_summary": "새 요약",
            "new_body": "새 본문", "reason": "정정",
        }))
        self.assertTrue(getattr(res, "is_error", getattr(res, "isError", False)))
        text = "".join(getattr(c, "text", "") for c in getattr(res, "content", []))
        data = json.loads(text)
        self.assertEqual(data["error_code"], "CONFLICT_ALREADY_MODIFIED")


if __name__ == "__main__":
    unittest.main()
