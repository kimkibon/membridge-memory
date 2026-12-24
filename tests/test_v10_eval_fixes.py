from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.decision import normalize_decision
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import EdgeInput, MemoryDraft
from membridge.retrieval.search import get_memory, recall_index
from membridge.security.gate import approve_pending_revision
from membridge.security.pre_wal import sanitize_for_wal
from membridge.storage.recovery import rebuild_state_from_vault_and_events
from membridge.storage.vault import parse_vault_markdown

SCOPE = "project/A"
ULID = "01MAJSN3967ABCDEFGHJKMNPQ"


def _decision(**overrides):
    base = {
        "context": "스토리지 선정",
        "chosen": "PostgreSQL 16",
        "alternatives": [
            {"option": "MySQL 8", "why_not": "벡터 검색 미지원"},
            {"option": "MongoDB", "why_not": "트랜잭션 약함"},
        ],
        "rationale": "보안 경계와 확장성을 우선했다",
        "revisit_if": ["월 비용이 두 배가 되면"],
    }
    base.update(overrides)
    return base


class _Base(unittest.TestCase):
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

    def _commit_decision(self, key: str = "dec-1", **overrides) -> str:
        draft_kw = dict(
            scope=overrides.pop("scope", SCOPE),
            summary=overrides.pop("summary", "DB는 PostgreSQL 16으로 결정"),
            body=overrides.pop("body", "DB 결정 본문"),
            kind="decision",
            decision=_decision(),
        )
        draft_kw.update(overrides)
        return self.daemon.tx.commit_add(
            MemoryDraft(**draft_kw), idempotency_key=key
        ).memory_id

    def _add_untrusted(self, key: str = "untrusted-1") -> str:
        return self.daemon.tx.commit_add(
            MemoryDraft(
                scope=SCOPE,
                summary="외부 문서에서 읽은 오염된 내용",
                body="외부 문서 본문",
                trust_level="external_untrusted",
                taint_flags=["external_untrusted"],
            ),
            idempotency_key=key,
        ).memory_id


class TestTaintReset(_Base):
    def test_explicit_reset_session_clears_taint_without_touching_memories(self) -> None:
        uid = self._add_untrusted()
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        ad.tool_get_memory(ids=[uid])
        self.assertTrue(ad.session.session_tainted)

        res = ad.reset_session()
        self.assertTrue(res["was_tainted"])
        self.assertFalse(res["session_tainted"])
        self.assertFalse(res["meta"]["session_tainted"])
        self.assertFalse(ad.session.session_tainted)
        row = self.daemon.state_conn.execute(
            "SELECT status FROM memory_state WHERE id = ?", (uid,)
        ).fetchone()
        self.assertEqual(row["status"], "active")

        # 오염 기억을 다시 읽으면 다시 오염 표시된다
        ad.tool_get_memory(ids=[uid])
        self.assertTrue(ad.session.session_tainted)

    def test_idle_ttl_auto_clears_taint_on_reused_session(self) -> None:
        uid = self._add_untrusted()
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        ad.tool_get_memory(ids=[uid])
        self.assertTrue(ad.session.session_tainted)
        with mock.patch.dict(os.environ, {"MEMBRIDGE_TAINT_IDLE_TTL_SECONDS": "1"}):
            ad.session.last_activity_at = time.time() - 5
            self.assertFalse(ad.session.session_tainted)
            self.assertFalse(ad._meta()["session_tainted"])

    def test_ipc_reset_session_dispatch(self) -> None:
        uid = self._add_untrusted()
        srv = MemBridgeIPCServer(self.daemon, transport="tcp")
        srv.start(background=True)
        client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
        try:
            bound = client.call("bind_session", {"project_id": "A", "agent_id": "hermes"})
            sid = bound["session_id"]
            out = client.call("get_memory", {"session_id": sid, "ids": [uid]})
            self.assertTrue(out["meta"]["session_tainted"])
            reset = client.call("reset_session", {"session_id": sid})
            self.assertTrue(reset["was_tainted"])
            self.assertFalse(reset["meta"]["session_tainted"])
        finally:
            srv.stop()


class TestReviseDecisionUpdate(_Base):
    def test_revise_merges_partial_decision_and_updates_vault_index_and_rebuild(self) -> None:
        mid = self._commit_decision()
        res = self.daemon.tx.revise_memory(
            request_id="rev-1",
            target_id=mid,
            new_summary="DB는 PostgreSQL 17로 결정",
            new_body="버전 업그레이드 결정",
            reason="버전 업그레이드",
            allowed_scopes={"global/user", SCOPE},
            decision={"chosen": "PostgreSQL 17", "revisit_if": ["월 비용이 세 배가 되면"]},
        )
        self.assertEqual(res.status, "committed")
        new_id = res.memory_id
        row = self.daemon.state_conn.execute(
            "SELECT decision_json FROM memory_state WHERE id = ?", (new_id,)
        ).fetchone()
        dec = json.loads(row["decision_json"])
        self.assertEqual(dec["chosen"], "PostgreSQL 17")
        self.assertEqual(dec["context"], "스토리지 선정")  # 기존 필드 병합 유지
        self.assertEqual(dec["rationale"], "보안 경계와 확장성을 우선했다")
        self.assertEqual([a["option"] for a in dec["alternatives"]], ["MySQL 8", "MongoDB"])
        self.assertEqual(dec["revisit_if"], ["월 비용이 세 배가 되면"])

        vrow = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (new_id,)
        ).fetchone()
        meta, _ = parse_vault_markdown(self.paths.vault_dir / str(vrow["source_path"]))
        self.assertEqual(meta["decision"]["chosen"], "PostgreSQL 17")

        docs = get_memory(
            self.daemon.state_conn,
            self.paths.vault_dir,
            ids=[new_id],
            allowed_scopes={"global/user", SCOPE},
        )
        self.assertEqual(docs[0]["decision"]["chosen"], "PostgreSQL 17")
        hits = recall_index(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            query="PostgreSQL 17 왜 결정했지",
            allowed_scopes={"global/user", SCOPE},
            kinds=["decision"],
        )
        hit = next(h for h in hits if h["id"] == new_id)
        self.assertEqual(hit["decision"]["chosen"], "PostgreSQL 17")

        # 옵션/재검토 별칭도 부분 갱신으로 병합된다
        res2 = self.daemon.tx.revise_memory(
            request_id="rev-2",
            target_id=new_id,
            new_summary="DB는 PostgreSQL 17 유지(옵션 갱신)",
            new_body="옵션 갱신",
            reason="대안 갱신",
            allowed_scopes={"global/user", SCOPE},
            decision={"options": [{"option": "SQLite", "why_not": "동시성 부족"}], "revisit_when": ["동시성 한계 시"]},
        )
        dec2 = json.loads(
            self.daemon.state_conn.execute(
                "SELECT decision_json FROM memory_state WHERE id = ?", (res2.memory_id,)
            ).fetchone()["decision_json"]
        )
        self.assertEqual(dec2["chosen"], "PostgreSQL 17")
        self.assertEqual(dec2["alternatives"][0]["option"], "SQLite")
        self.assertEqual(dec2["revisit_if"], ["동시성 한계 시"])

        # rebuild 후에도 최신 decision은 유지된다
        latest_id = res2.memory_id
        self.daemon.close()
        for p in (
            self.paths.state_db_path,
            self.paths.state_db_path.with_name(self.paths.state_db_path.name + "-wal"),
            self.paths.state_db_path.with_name(self.paths.state_db_path.name + "-shm"),
            self.paths.index_db_path,
            self.paths.state_events_path,
            self.paths.home / "state_snapshot.json",
        ):
            if p.exists():
                p.unlink()
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(rep["status"], "rebuilt")
        self.daemon = MemBridgeDaemon(self.paths)
        rebuilt = json.loads(
            self.daemon.state_conn.execute(
                "SELECT decision_json FROM memory_state WHERE id = ?", (latest_id,)
            ).fetchone()["decision_json"]
        )
        self.assertEqual(rebuilt["chosen"], "PostgreSQL 17")
        self.assertEqual(rebuilt["alternatives"][0]["option"], "SQLite")

    def test_revise_decision_rejected_for_non_decision_kind(self) -> None:
        atom_id = self.daemon.tx.commit_add(
            MemoryDraft(scope=SCOPE, summary="원자 기억", body="본문"),
            idempotency_key="atom-1",
        ).memory_id
        with self.assertRaises(ValueError):
            self.daemon.tx.revise_memory(
                request_id="rev-atom",
                target_id=atom_id,
                new_summary="원자 수정",
                new_body="본문 수정",
                reason="수정",
                allowed_scopes={"global/user", SCOPE},
                decision={"chosen": "x"},
            )

    def test_mcp_revise_decision_queued_and_applied_on_approval(self) -> None:
        mid = self._commit_decision()
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        res = ad.tool_revise_memory(
            request_id="q1",
            target_id=mid,
            new_summary="DB는 Redis 8로 결정 변경",
            new_body="결정 변경",
            reason="요구 변경",
            decision={"chosen": "Redis 8", "options": [{"option": "PostgreSQL", "why_not": "속도"}]},
        )
        self.assertEqual(res["status"], "queued_batch_digest")
        row = self.daemon.state_conn.execute(
            "SELECT candidate_payload_json FROM pending_revisions WHERE revision_id = ?",
            (res["revision_id"],),
        ).fetchone()
        payload = json.loads(row["candidate_payload_json"])
        self.assertEqual(payload["decision"]["chosen"], "Redis 8")
        self.assertEqual(payload["decision"]["alternatives"][0]["option"], "PostgreSQL")
        self.assertEqual(payload["decision"]["rationale"], "보안 경계와 확장성을 우선했다")

        approved = approve_pending_revision(
            self.daemon.tx,
            revision_id=res["revision_id"],
            allowed_scopes={"global/user", SCOPE},
        )
        self.assertEqual(approved["status"], "approved")
        newrow = self.daemon.state_conn.execute(
            "SELECT trust_level, taint_flags_json, decision_json FROM memory_state WHERE id = ?",
            (approved["new_id"],),
        ).fetchone()
        self.assertEqual(newrow["trust_level"], "user_direct")
        self.assertEqual(json.loads(newrow["taint_flags_json"]), [])
        dec = json.loads(newrow["decision_json"])
        self.assertEqual(dec["chosen"], "Redis 8")
        self.assertEqual(dec["alternatives"][0]["option"], "PostgreSQL")

    def test_mcp_revise_decision_on_atom_returns_error_code(self) -> None:
        atom_id = self.daemon.tx.commit_add(
            MemoryDraft(scope=SCOPE, summary="원자 기억", body="본문"),
            idempotency_key="atom-2",
        ).memory_id
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        res = ad.tool_revise_memory(
            request_id="atom-dec",
            target_id=atom_id,
            new_summary="원자 수정",
            new_body="본문 수정",
            reason="수정",
            decision={"chosen": "x"},
        )
        self.assertEqual(res["status"], "invalid_payload")
        self.assertEqual(res["error_code"], "DECISION_UPDATE_NOT_ALLOWED")

    def test_approving_tainted_supersede_promotes_and_clears_taint(self) -> None:
        # 오염된 결정 원본(외부 제안)을 승인 세션에서 수정·승인하는 시나리오
        mid = self._commit_decision(
            key="tainted-dec",
            trust_level="external_untrusted",
            taint_flags=["external_untrusted"],
        )
        uid = self._add_untrusted("taint-read")
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        ad.tool_get_memory(ids=[uid])
        self.assertTrue(ad.session.session_tainted)
        res = ad.tool_revise_memory(
            request_id="tainted-sup",
            target_id=mid,
            new_summary="DB는 PostgreSQL 17로 결정(승인)",
            new_body="승인된 결정",
            reason="사람 승인",
            decision={"chosen": "PostgreSQL 17"},
        )
        self.assertEqual(res["tier"], "hard_hitl")
        approved = approve_pending_revision(
            self.daemon.tx,
            revision_id=res["revision_id"],
            allowed_scopes={"global/user", SCOPE},
        )
        self.assertEqual(approved["status"], "approved")
        newrow = self.daemon.state_conn.execute(
            "SELECT trust_level, taint_flags_json, decision_json FROM memory_state WHERE id = ?",
            (approved["new_id"],),
        ).fetchone()
        self.assertEqual(newrow["trust_level"], "user_direct")
        self.assertEqual(json.loads(newrow["taint_flags_json"]), [])
        self.assertEqual(json.loads(newrow["decision_json"])["chosen"], "PostgreSQL 17")
        fresh = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="other")
        fresh.tool_get_memory(ids=[approved["new_id"]])
        self.assertFalse(fresh.session.session_tainted)


class TestPreWalInternalIdWhitelist(_Base):
    def test_internal_ids_survive_while_high_entropy_secret_masked(self) -> None:
        ids = [f"{prefix}_{ULID}" for prefix in ("mem", "dec", "syn", "moc", "skl", "rev", "evt")]
        secret = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
        text = "인용: " + " ".join(f"[{i}]" for i in ids) + f" 그리고 api_key={secret}"
        out, masked = sanitize_for_wal(text)
        for i in ids:
            self.assertIn(i, out)
        self.assertNotIn(secret, out)
        self.assertTrue(masked)
        self.assertIn("HIGH_ENTROPY", out)

    def test_decision_alias_fields_normalize(self) -> None:
        norm = normalize_decision(
            {"chosen": "A", "options": [{"option": "B", "why_not": "비쌈"}], "revisit_when": ["비용 증가"]}
        )
        self.assertEqual(norm["alternatives"][0]["option"], "B")
        self.assertEqual(norm["revisit_if"], ["비용 증가"])


class TestSynthesisConsistency(_Base):
    def test_derived_from_edges_and_frontmatter_recorded(self) -> None:
        ids = [self._commit_decision(key=f"s{i}", summary=f"결정 {i}") for i in range(2)]
        queued = self.daemon.synthesize(SCOPE)
        self.assertEqual(queued["status"], "queued_for_approval")
        approved = approve_pending_revision(
            self.daemon.tx,
            revision_id=queued["revision_id"],
            allowed_scopes={"global/user", SCOPE},
        )
        self.assertEqual(approved["status"], "approved")
        syn_id = approved["memory_id"]
        edges = {
            str(r["target_id"])
            for r in self.daemon.state_conn.execute(
                "SELECT target_id FROM memory_edges WHERE source_id = ? AND relation = 'derived_from'",
                (syn_id,),
            ).fetchall()
        }
        self.assertEqual(edges, set(ids))

        vrow = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (syn_id,)
        ).fetchone()
        meta, _ = parse_vault_markdown(self.paths.vault_dir / str(vrow["source_path"]))
        self.assertEqual(set(meta["derived_from"]), set(ids))
        docs = get_memory(
            self.daemon.state_conn,
            self.paths.vault_dir,
            ids=[syn_id],
            allowed_scopes={"global/user", SCOPE},
        )
        self.assertEqual(set(docs[0]["metadata"]["derived_from"]), set(ids))

    def test_heuristic_stopwords_and_latest_decision_value(self) -> None:
        decisions = [
            (
                "DB는 PostgreSQL로 결정",
                {
                    "chosen": "PostgreSQL",
                    "rationale": "보안 경계와 비용을 업무 기준으로 재검토한다",
                    "alternatives": [{"option": "MySQL", "why_not": "백업 도구가 약함"}],
                },
            ),
            (
                "캐시는 Redis로 결정",
                {
                    "chosen": "Redis",
                    "rationale": "보안 경계와 비용을 업무 기준으로 재검토한다",
                    "alternatives": [{"option": "Memcached", "why_not": "백업 도구가 약함"}],
                },
            ),
        ]
        ids = []
        for i, (summary, dec) in enumerate(decisions):
            ids.append(
                self.daemon.tx.commit_add(
                    MemoryDraft(
                        scope=SCOPE,
                        summary=summary,
                        body=f"본문 {i}",
                        kind="decision",
                        decision=dec,
                    ),
                    idempotency_key=f"h{i}",
                ).memory_id
            )
        # 최신 decision 값 갱신이 합성 본문에 반영되어야 한다
        revised = self.daemon.tx.revise_memory(
            request_id="h-rev",
            target_id=ids[0],
            new_summary="DB는 PostgreSQL 17로 결정",
            new_body="최신 결정",
            reason="버전 업",
            allowed_scopes={"global/user", SCOPE},
            decision={"chosen": "PostgreSQL 17", "rationale": "보안 경계와 비용을 업무 기준으로 재검토한다"},
        )
        preview = self.daemon.synthesize(SCOPE, dry_run=True)
        self.assertEqual(preview["status"], "preview")
        candidate = preview["candidate"]
        self.assertIn("보안", candidate["criteria"])
        self.assertIn("비용", candidate["criteria"])
        self.assertNotIn("업무", candidate["criteria"])
        self.assertNotIn("재검토한다", candidate["criteria"])
        self.assertIn("→ 선택: PostgreSQL 17", candidate["body"])
        self.assertNotIn("→ 선택: PostgreSQL\n", candidate["body"])
        self.assertIn(revised.memory_id, candidate["body"])


if __name__ == "__main__":
    unittest.main()
