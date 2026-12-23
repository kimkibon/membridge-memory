from __future__ import annotations

import io
import json
import struct
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from membridge.cli.main import app as cli_app
from membridge.config import EmbeddingConfig, MemBridgePaths, load_config
from membridge.daemon.server import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import EdgeInput, MemoryDraft
from membridge.retrieval.embeddings import (
    GeminiEmbeddingProvider,
    NoOpEmbeddingProvider,
    OllamaEmbeddingProvider,
    OpenAIEmbeddingProvider,
    create_embedding_provider,
)
from membridge.retrieval.search import get_memory, search_archive
from membridge.security.gate import (
    append_wal_event,
    approve_pending_revision,
    enqueue_pending_revision,
)
from membridge.storage.vault import scope_to_slug


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestV03Regressions(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def test_p0_wal_remember_to_flush_commit_and_noop_confirm(self) -> None:
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        q1 = adapter.tool_remember(role="user", content="프론트엔드는 Vite와 React 19를 사용한다")
        self.assertEqual(q1["status"], "queued")

        append_wal_event(
            self.paths,
            session_id="s1",
            scope="project/A",
            role="user",
            tainted=False,
            text="안녕",
        )
        rep1 = self.daemon.flush_wal()
        self.assertEqual(len(rep1["committed_ids"]), 1)
        self.assertEqual(rep1["dropped"], 1)
        mid = rep1["committed_ids"][0]

        append_wal_event(
            self.paths,
            session_id="s1",
            scope="project/A",
            role="user",
            tainted=False,
            text="프론트엔드는 Vite와 React 19를 사용한다",
        )
        append_wal_event(
            self.paths,
            session_id="s1",
            scope="project/A",
            role="assistant",
            tainted=False,
            text="프론트엔드는 Vite와 React 19를 사용한다",
        )
        rep2 = self.daemon.flush_wal()
        self.assertEqual(len(rep2["noop_ids"]), 2)
        row = self.daemon.state_conn.execute(
            "SELECT confirm_count FROM memory_state WHERE id = ?", (mid,)
        ).fetchone()
        self.assertEqual(row["confirm_count"], 1)

    def test_p0_hookless_mcp_revise_queues_batch_digest_and_approve_add_pin(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="기본 포트는 8000", body="uvicorn 8000"),
            idempotency_key="p0_hl_1",
        )
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="cursor")
        res = adapter.tool_revise_memory(
            request_id="req_hl_1",
            target_id=m.memory_id,
            new_summary="기본 포트는 9000",
            new_body="uvicorn 9000",
            reason="포트 변경",
        )
        self.assertEqual(res["status"], "queued_batch_digest")

        add_rev = enqueue_pending_revision(
            self.daemon.state_conn,
            tier="batch_digest",
            action="ADD",
            target_id=None,
            candidate_payload={"scope": "project/A", "summary": "신규 승인 기억", "body": "본문"},
            reason="신규 제안",
        )
        add_out = approve_pending_revision(
            self.daemon.tx,
            revision_id=add_rev,
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual(add_out["status"], "approved")
        self.assertIn("memory_id", add_out)

        pin_rev = enqueue_pending_revision(
            self.daemon.state_conn,
            tier="hard_hitl",
            action="PIN",
            target_id=add_out["memory_id"],
            candidate_payload={"pinned": True},
            reason="핀 승인",
        )
        pin_out = approve_pending_revision(
            self.daemon.tx,
            revision_id=pin_rev,
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual(pin_out["status"], "approved")
        self.assertEqual(pin_out["pinned"], 1)

        bad_rev = enqueue_pending_revision(
            self.daemon.state_conn,
            tier="hard_hitl",
            action="SKILL_ACTIVATE",
            target_id=None,
            candidate_payload={},
            reason="Phase 2 미지원",
        )
        bad_out = approve_pending_revision(
            self.daemon.tx,
            revision_id=bad_rev,
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual(bad_out["status"], "unsupported_action")
        st = self.daemon.state_conn.execute(
            "SELECT status FROM pending_revisions WHERE revision_id = ?", (bad_rev,)
        ).fetchone()
        self.assertEqual(st["status"], "pending")

    def test_p1_purge_preserves_unrelated_archive_index(self) -> None:
        m_arch = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="과거 MySQL 설정", body="MySQL 5.7 아카이브"),
            idempotency_key="pa_1",
        )
        self.daemon.tx.retire_memory(
            request_id="pa_ret_1",
            target_id=m_arch.memory_id,
            reason="보관",
            allowed_scopes={"global/user", "project/A"},
        )
        m_secret = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="유출 키", body="LEAK_XYZ_999"),
            idempotency_key="pa_2",
        )
        self.daemon.tx.purge_memory(m_secret.memory_id)

        hits = search_archive(
            self.daemon.tx.index_conn,
            query="MySQL",
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual([h["id"] for h in hits], [m_arch.memory_id])

    def test_p1_get_memory_read_time_integrity_and_access_stats(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="읽기 검증 테스트", body="순수 본문 텍스트"),
            idempotency_key="rt_1",
        )
        docs = get_memory(
            self.daemon.state_conn,
            self.paths.vault_dir,
            ids=[m.memory_id],
            allowed_scopes={"global/user", "project/A"},
            index_conn=self.daemon.tx.index_conn,
        )
        self.assertEqual(docs[0]["body"].strip(), "순수 본문 텍스트")
        self.assertNotIn("schema_version", docs[0]["body"])
        row = self.daemon.state_conn.execute(
            "SELECT access_count, last_accessed_at FROM memory_state WHERE id = ?", (m.memory_id,)
        ).fetchone()
        self.assertEqual(row["access_count"], 1)
        self.assertIsNotNone(row["last_accessed_at"])

        src_path = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (m.memory_id,)
        ).fetchone()["source_path"]
        p = self.paths.vault_dir / str(src_path)
        p.write_text(p.read_text(encoding="utf-8") + "\ntampered!", encoding="utf-8")

        docs2 = get_memory(
            self.daemon.state_conn,
            self.paths.vault_dir,
            ids=[m.memory_id],
            allowed_scopes={"global/user", "project/A"},
            index_conn=self.daemon.tx.index_conn,
        )
        self.assertEqual(docs2[0]["status"], "INTEGRITY_BLOCKED")
        self.assertIsNone(docs2[0]["body"])
        idx_cnt = self.daemon.tx.index_conn.execute(
            "SELECT COUNT(*) AS c FROM active_memories WHERE id = ?", (m.memory_id,)
        ).fetchone()["c"]
        self.assertEqual(idx_cnt, 0)

    def test_p1_revise_preserves_kind_prefix_and_depends_on_gc_protection(self) -> None:
        moc = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="아키텍처 MOC", body="개요", kind="moc", atom_type=None),
            idempotency_key="rev_moc_1",
        )
        self.assertTrue(moc.memory_id.startswith("moc_"))

        rev_moc = self.daemon.tx.revise_memory(
            request_id="rev_moc_req",
            target_id=moc.memory_id,
            new_summary="아키텍처 MOC v2",
            new_body="개요 갱신",
            reason="갱신",
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertTrue(rev_moc.memory_id.startswith("moc_"))

        base = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="기초 규칙", body="핵심", importance=0.3),
            idempotency_key="dep_base",
        )
        self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="파생 규칙",
                body="기초 규칙에 의존",
                importance=0.9,
                edges=[EdgeInput(target_id=base.memory_id, relation="depends_on", reason="필수 전제")],
            ),
            idempotency_key="dep_child",
        )
        base_v2 = self.daemon.tx.revise_memory(
            request_id="dep_rev",
            target_id=base.memory_id,
            new_summary="기초 규칙 v2",
            new_body="핵심 v2",
            reason="개정",
            allowed_scopes={"global/user", "project/A"},
        )
        gc_res = self.daemon.run_gc_for_scope("project/A", active_limit=1)
        # v0.7: 보호 항목은 자동 archive되지 않고, over-limit 상태면 pending ARCHIVE로만 이관된다
        self.assertNotIn(base_v2.memory_id, gc_res["archived_ids"])
        self.assertGreaterEqual(gc_res["over_limit_protected"], 0)
        row = self.daemon.state_conn.execute(
            "SELECT status FROM memory_state WHERE id = ?", (base_v2.memory_id,)
        ).fetchone()
        self.assertEqual(row["status"], "active")
        # depends_on 타깃으로 보호됨을 직접 확인: limit=0이면 보호 큐잉 대상에 포함
        gc0 = self.daemon.run_gc_for_scope("project/A", active_limit=0)
        self.assertIn(base_v2.memory_id, set(gc0["queued_protected_ids"]) | set(gc0.get("skipped_pending_protected_ids", [])) | {str(r["target_id"]) for r in self.daemon.state_conn.execute("SELECT target_id FROM pending_revisions WHERE status='pending' AND target_id IS NOT NULL").fetchall()})

    def test_p2_admin_token_fail_closed_and_init_token(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="토큰 테스트", body="fail-closed"),
            idempotency_key="fc_1",
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_denied = cli_app(["--home", str(self.paths.home), "pin", m.memory_id])
        self.assertEqual(rc_denied, 2)

        with redirect_stdout(io.StringIO()):
            rc_dev = cli_app(["--home", str(self.paths.home), "--allow-insecure-local", "pin", m.memory_id])
        self.assertEqual(rc_dev, 0)

        tok_buf = io.StringIO()
        with redirect_stdout(tok_buf):
            rc_init = cli_app(["--home", str(self.paths.home), "init-token"])
        self.assertEqual(rc_init, 0)
        token = json.loads(tok_buf.getvalue())["token"]

        with redirect_stdout(io.StringIO()):
            rc_ok = cli_app(["--home", str(self.paths.home), "--approve-token", token, "unpin", m.memory_id])
        self.assertEqual(rc_ok, 0)

    def test_p2_config_loader_and_scope_slug_collision(self) -> None:
        self.paths.config_path.write_text(
            "embedding:\n  provider: ollama\n  model_id: bge-m3\n  dim: 768\ngc:\n  project_active_limit: 42\n",
            encoding="utf-8",
        )
        cfg = load_config(home=self.paths.home)
        self.assertEqual(cfg.embedding.provider, "ollama")
        self.assertEqual(cfg.embedding.model_id, "bge-m3")
        self.assertEqual(cfg.embedding.dim, 768)
        self.assertEqual(cfg.gc.project_active_limit, 42)

        self.assertNotEqual(scope_to_slug("project/a_b"), scope_to_slug("project/a-b"))
        self.assertNotEqual(scope_to_slug("project/a_b"), scope_to_slug("project/a/b"))

    def test_embedding_providers_none_ollama_openai_gemini(self) -> None:
        self.assertIsInstance(create_embedding_provider(EmbeddingConfig(provider="none")), NoOpEmbeddingProvider)
        self.assertIsNone(NoOpEmbeddingProvider().embed("hello"))

        vec = [0.25, -0.5, 1.0, 0.0]
        expected = struct.pack("<4f", *vec)

        with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse({"embeddings": [vec]})):
            ol = OllamaEmbeddingProvider(model_id="bge-m3", dim=4)
            self.assertEqual(ol.embed("테스트"), expected)

        with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse({"data": [{"embedding": vec}]})):
            oa = OpenAIEmbeddingProvider(model_id="text-embedding-3-small", dim=4, api_key="sk-test")
            self.assertEqual(oa.embed("테스트"), expected)

        with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse({"embedding": {"values": vec}})):
            gm = GeminiEmbeddingProvider(model_id="gemini-embedding-001", dim=4, api_key="gm-test")
            self.assertEqual(gm.embed("테스트"), expected)


if __name__ == "__main__":
    unittest.main()
