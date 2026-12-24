from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths, load_config
from membridge.daemon.consolidator import coerce_candidates
from membridge.daemon.core import MemBridgeDaemon
from membridge.decision import normalize_decision
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.retrieval.search import get_memory, recall_index, search_archive
from membridge.security.gate import append_wal_event, approve_pending_revision
from membridge.storage.recovery import rebuild_state_from_vault_and_events
from membridge.storage.state_db import connect_state_db
from membridge.storage.vault import parse_vault_markdown

PG_DECISION = {
    "context": "신규 서비스의 주 데이터베이스를 고르는 상황",
    "chosen": "PostgreSQL 16 + pgvector",
    "alternatives": [
        {"option": "MySQL 8", "why_not": "벡터 검색 지원이 약함"},
        {"option": "MongoDB", "why_not": "관계형 정합성이 필요함"},
    ],
    "rationale": "pgvector 확장으로 임베딩 검색과 트랜잭션을 한 저장소에서 처리한다",
    "revisit_if": ["pgvector 성능이 요구 수준에 못 미치면"],
}


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self.adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")

    def tearDown(self) -> None:
        try:
            self.daemon.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def _commit_decision(self, **overrides) -> str:
        return self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="데이터베이스는 PostgreSQL 16으로 결정",
                body="주 데이터베이스 선정 회의 내용",
                kind="decision",
                decision=dict(PG_DECISION),
                **overrides,
            ),
            idempotency_key="dec_seed",
            source_channel="cli",
        ).memory_id


class TestDecisionCommitAndRetrieval(_Case):
    def test_commit_decision_writes_vault_state_and_index(self) -> None:
        mid = self._commit_decision()
        self.assertTrue(mid.startswith("dec_"))
        row = self.daemon.state_conn.execute(
            "SELECT kind, type, decision_json, source_path FROM memory_state WHERE id = ?", (mid,)
        ).fetchone()
        self.assertEqual(row["kind"], "decision")
        self.assertIsNone(row["type"])
        stored = json.loads(row["decision_json"])
        self.assertEqual(stored["chosen"], "PostgreSQL 16 + pgvector")
        self.assertEqual(stored["schema_version"], 1)
        self.assertTrue(str(row["source_path"]).startswith("decisions/"))

        meta, body = parse_vault_markdown(self.paths.vault_dir / str(row["source_path"]))
        self.assertEqual(meta["kind"], "decision")
        self.assertEqual(meta["decision"]["chosen"], "PostgreSQL 16 + pgvector")
        self.assertEqual(meta["decision"]["alternatives"][0]["option"], "MySQL 8")
        self.assertIn("주 데이터베이스 선정", body)

        hits = recall_index(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            query="데이터베이스 왜 PostgreSQL로 정했지?",
            allowed_scopes={"project/A"},
        )
        self.assertEqual(hits[0]["id"], mid)
        self.assertEqual(hits[0]["kind"], "decision")
        self.assertEqual(hits[0]["decision"]["chosen"], "PostgreSQL 16 + pgvector")

        docs = get_memory(
            self.daemon.state_conn,
            self.paths.vault_dir,
            ids=[mid],
            allowed_scopes={"project/A"},
        )
        self.assertEqual(docs[0]["kind"], "decision")
        self.assertEqual(docs[0]["decision"]["alternatives"][1]["option"], "MongoDB")

    def test_decision_fields_are_searchable(self) -> None:
        mid = self._commit_decision()
        conn = self.daemon.tx.index_conn
        for query in ("MySQL 왜 버렸지", "pgvector 성능 재검토 조건", "MongoDB 대안"):
            hits = recall_index(
                self.daemon.state_conn, conn, query=query, allowed_scopes={"project/A"}
            )
            self.assertIn(mid, [h["id"] for h in hits], msg=query)

    def test_kind_filter_decision_only(self) -> None:
        mid = self._commit_decision()
        atom = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="PostgreSQL 설치는 Ansible로", body="설치 자동화"),
            idempotency_key="atom_seed",
        ).memory_id
        hits = recall_index(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            query="PostgreSQL",
            allowed_scopes={"project/A"},
            kinds=["decision"],
        )
        ids = [h["id"] for h in hits]
        self.assertIn(mid, ids)
        self.assertNotIn(atom, ids)

    def test_validation_and_secret_masking(self) -> None:
        with self.assertRaises(ValueError):
            self.daemon.tx.commit_add(
                MemoryDraft(scope="project/A", summary="결정인데 페이로드 없음", body="x", kind="decision"),
                idempotency_key="bad1",
            )
        with self.assertRaises(ValueError):
            self.daemon.tx.commit_add(
                MemoryDraft(scope="project/A", summary="원자에 결정 페이로드", body="x", decision=PG_DECISION),
                idempotency_key="bad2",
            )
        with self.assertRaises(ValueError):
            normalize_decision({"context": "선택 없음"})
        norm = normalize_decision(
            {"chosen": "토큰 sk-abcdefghijklmnopqrstuvwxyz123456 을 헤더로", "rationale": "r"}
        )
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz123456", norm["chosen"])
        self.assertIn("REDACTED", norm["chosen"])


class TestDecisionAdaptersAndJudge(_Case):
    def test_mcp_remember_decision_commits_with_user_role(self) -> None:
        res = self.adapter.tool_remember(
            role="user",
            content="데이터베이스는 PostgreSQL 16으로 결정했다",
            kind="decision",
            decision=PG_DECISION,
            flush=True,
        )
        self.assertEqual(res["my_status"], "committed")
        row = self.daemon.state_conn.execute(
            "SELECT kind, decision_json FROM memory_state WHERE id = ?", (res["my_memory_id"],)
        ).fetchone()
        self.assertEqual(row["kind"], "decision")
        self.assertEqual(json.loads(row["decision_json"])["chosen"], "PostgreSQL 16 + pgvector")

    def test_mcp_remember_decision_validation_errors(self) -> None:
        missing = self.adapter.tool_remember(
            role="user", content="x", kind="decision", decision=None, flush=False
        )
        self.assertEqual(missing["error_code"], "DECISION_REQUIRED")
        invalid = self.adapter.tool_remember(
            role="user", content="x", kind="decision", decision={"context": "선택 없음"}, flush=False
        )
        self.assertEqual(invalid["error_code"], "INVALID_DECISION")
        not_allowed = self.adapter.tool_remember(
            role="user", content="x", decision=PG_DECISION, flush=False
        )
        self.assertEqual(not_allowed["error_code"], "DECISION_NOT_ALLOWED")
        bad_kind = self.adapter.tool_remember(
            role="user", content="x", kind="moc", flush=False
        )
        self.assertEqual(bad_kind["error_code"], "INVALID_KIND")

    def test_agent_role_decision_queues_and_approve_creates_decision(self) -> None:
        res = self.adapter.tool_remember(
            role="agent",
            content="에이전트가 추출한 데이터베이스 결정 후보",
            kind="decision",
            decision=PG_DECISION,
            force=True,
            flush=True,
        )
        self.assertEqual(res["my_status"], "queued_for_approval")
        approved = approve_pending_revision(
            self.daemon.tx,
            revision_id=res["my_revision_id"],
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual(approved["status"], "approved")
        row = self.daemon.state_conn.execute(
            "SELECT kind, decision_json, trust_level FROM memory_state WHERE id = ?",
            (approved["memory_id"],),
        ).fetchone()
        self.assertEqual(row["kind"], "decision")
        self.assertEqual(json.loads(row["decision_json"])["chosen"], "PostgreSQL 16 + pgvector")
        self.assertEqual(row["trust_level"], "user_direct")

    def test_coerce_candidates_parses_and_validates_decision(self) -> None:
        record = {"edges": []}
        cands = coerce_candidates(
            [
                {
                    "action": "ADD",
                    "summary": "DB 결정",
                    "body": "본문",
                    "confidence": 0.9,
                    "kind": "decision",
                    "decision": {
                        "chosen": "A",
                        "alternatives": [{"option": "B", "why_not": "비쌈"}],
                        "revisit_if": ["비용이 2배 오르면"],
                    },
                },
                {"action": "ADD", "summary": "깨진 결정", "body": "x", "kind": "decision", "decision": {}},
            ],
            record,
        )
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].kind, "decision")
        self.assertEqual(cands[0].decision["chosen"], "A")
        with self.assertRaises(ValueError):
            coerce_candidates(
                [{"action": "ADD", "summary": "s", "body": "b", "kind": "decision", "decision": {"x": 1}}],
                record,
            )

    def test_host_judge_submitted_decision_candidate_is_committed(self) -> None:
        cfg = load_config(home=self.paths.home)
        cfg.judge.mode = "host"
        self.daemon.close()
        self.daemon = MemBridgeDaemon(self.paths, config=cfg)
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        rec = append_wal_event(
            self.paths,
            session_id=adapter.session.session_id,
            scope="project/A",
            role="user",
            tainted=False,
            text="결정: DB는 PostgreSQL 16으로 간다",
            kind="decision",
            decision=PG_DECISION,
        )
        rep = self.daemon.flush_wal()
        self.assertEqual(rep["judge_enqueued"], 1)
        submitted = self.daemon.consolidator.submit_judgment(
            rec["event_id"],
            [
                {
                    "action": "ADD",
                    "summary": "DB는 PostgreSQL 16으로 결정",
                    "body": "결정 배경 본문",
                    "confidence": 0.92,
                    "kind": "decision",
                    "decision": PG_DECISION,
                }
            ],
        )
        self.assertEqual(len(submitted["report"]["committed_ids"]), 1)
        mid = submitted["report"]["committed_ids"][0]
        row = self.daemon.state_conn.execute(
            "SELECT kind, decision_json FROM memory_state WHERE id = ?", (mid,)
        ).fetchone()
        self.assertEqual(row["kind"], "decision")
        self.assertEqual(json.loads(row["decision_json"])["chosen"], "PostgreSQL 16 + pgvector")


class TestDecisionLifecycleAndRecovery(_Case):
    def test_revise_decision_carries_payload_and_archives_old(self) -> None:
        mid = self._commit_decision()
        res = self.daemon.tx.revise_memory(
            request_id="rev_dec_1",
            target_id=mid,
            new_summary="데이터베이스는 PostgreSQL 17로 개정",
            new_body="업그레이드 결정",
            reason="버전 갱신",
            allowed_scopes={"global/user", "project/A"},
        )
        new_row = self.daemon.state_conn.execute(
            "SELECT kind, decision_json FROM memory_state WHERE id = ?", (res.memory_id,)
        ).fetchone()
        self.assertEqual(new_row["kind"], "decision")
        self.assertEqual(json.loads(new_row["decision_json"])["chosen"], "PostgreSQL 16 + pgvector")
        hits = recall_index(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            query="PostgreSQL 버전 결정",
            allowed_scopes={"project/A"},
        )
        self.assertEqual([h["id"] for h in hits][:1], [res.memory_id])
        archived = search_archive(
            self.daemon.tx.index_conn, query="MySQL 왜 버렸지", allowed_scopes={"project/A"}
        )
        self.assertIn(mid, [str(h["id"]) for h in archived])

    def test_retire_and_purge_decision(self) -> None:
        mid = self._commit_decision()
        self.daemon.tx.retire_memory(
            request_id="ret_dec_1",
            target_id=mid,
            reason="더 이상 유효하지 않음",
            allowed_scopes={"global/user", "project/A"},
        )
        active = recall_index(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            query="PostgreSQL 결정",
            allowed_scopes={"project/A"},
        )
        self.assertNotIn(mid, [h["id"] for h in active])
        archived = search_archive(
            self.daemon.tx.index_conn, query="pgvector 성능 재검토", allowed_scopes={"project/A"}
        )
        self.assertIn(mid, [str(h["id"]) for h in archived])

        out = self.daemon.tx.purge_memory(mid)
        self.assertEqual(out["stage"], "done")
        left = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM memory_state WHERE id = ?", (mid,)
        ).fetchone()
        self.assertEqual(left["c"], 0)

    def test_rebuild_from_vault_restores_decision_payload(self) -> None:
        mid = self._commit_decision()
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
        report = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(report["status"], "rebuilt")
        self.daemon = MemBridgeDaemon(self.paths)
        row = self.daemon.state_conn.execute(
            "SELECT kind, decision_json FROM memory_state WHERE id = ?", (mid,)
        ).fetchone()
        self.assertEqual(row["kind"], "decision")
        self.assertEqual(json.loads(row["decision_json"])["chosen"], "PostgreSQL 16 + pgvector")
        hits = recall_index(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            query="MySQL 왜 버렸지",
            allowed_scopes={"project/A"},
        )
        self.assertIn(mid, [h["id"] for h in hits])


class TestStateSchemaV4Migration(unittest.TestCase):
    OLD_V4_STATE_DDL = """
    CREATE TABLE memory_state (
        id TEXT PRIMARY KEY,
        logical_id TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        kind TEXT NOT NULL CHECK(kind IN ('atom', 'moc', 'synthesis', 'procedural')),
        type TEXT,
        scope TEXT NOT NULL,
        summary TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN (
            'active', 'superseded', 'expired', 'archived', 'draft', 'needs_review'
        )),
        is_stale INTEGER NOT NULL DEFAULT 0 CHECK(is_stale IN (0, 1)),
        trust_level TEXT NOT NULL CHECK(trust_level IN (
            'user_direct', 'user_requested_revision', 'agent_generated', 'external_untrusted'
        )),
        taint_flags_json TEXT NOT NULL DEFAULT '[]',
        pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1)),
        importance REAL NOT NULL DEFAULT 0.5 CHECK(importance BETWEEN 0.0 AND 1.0),
        access_count INTEGER NOT NULL DEFAULT 0,
        confirm_count INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        event_time INTEGER NOT NULL,
        valid_from INTEGER,
        valid_until INTEGER,
        last_accessed_at INTEGER,
        last_confirmed_at INTEGER,
        source_path TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        verified_hash TEXT NOT NULL,
        integrity_status TEXT NOT NULL DEFAULT 'ok' CHECK(integrity_status IN (
            'ok', 'hash_mismatch', 'missing_file', 'parse_error'
        )),
        supersedes_json TEXT NOT NULL DEFAULT '[]',
        updated_at INTEGER NOT NULL
    );
    CREATE TABLE memory_edges (
        source_id TEXT NOT NULL,
        target_id TEXT NOT NULL,
        relation TEXT NOT NULL CHECK(relation IN ('supersedes', 'derived_from', 'contradicts', 'depends_on')),
        reason TEXT,
        PRIMARY KEY (source_id, target_id, relation),
        FOREIGN KEY (source_id) REFERENCES memory_state(id) ON DELETE CASCADE
    );
    PRAGMA user_version = 4;
    """

    def test_v4_database_migrates_to_v5_preserving_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.db"
            old = sqlite3.connect(str(db_path))
            old.executescript(self.OLD_V4_STATE_DDL)
            old.execute(
                """
                INSERT INTO memory_state(
                    id, logical_id, revision, kind, type, scope, summary, status, is_stale,
                    trust_level, taint_flags_json, pinned, importance, created_at, event_time,
                    valid_from, valid_until, last_confirmed_at, source_path, content_hash,
                    verified_hash, integrity_status, supersedes_json, updated_at
                ) VALUES ('mem_OLD1','mem_OLD1',1,'atom','semantic','project/A','기존 원자',
                          'active',0,'user_direct','[]',0,0.5,1,1,1,NULL,1,'atoms/x.md','h','h','ok','[]',1)
                """
            )
            old.execute(
                "INSERT INTO memory_edges(source_id, target_id, relation) VALUES ('mem_OLD1','mem_OLD1','derived_from')"
            )
            old.commit()
            old.close()

            conn = connect_state_db(db_path)
            try:
                cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(memory_state)").fetchall()}
                self.assertIn("decision_json", cols)
                ver = conn.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(ver, 6)
                tables = {
                    str(r["name"])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                self.assertIn("deferred_judge", tables)
                row = conn.execute(
                    "SELECT summary, kind, decision_json FROM memory_state WHERE id = 'mem_OLD1'"
                ).fetchone()
                self.assertEqual(row["summary"], "기존 원자")
                self.assertEqual(row["kind"], "atom")
                self.assertEqual(row["decision_json"], "{}")
                # CHECK 제약이 decision을 허용하는지 확인
                conn.execute(
                    """
                    INSERT INTO memory_state(
                        id, logical_id, revision, kind, type, scope, summary, status, is_stale,
                        trust_level, taint_flags_json, pinned, importance, created_at, event_time,
                        valid_from, valid_until, last_confirmed_at, source_path, content_hash,
                        verified_hash, integrity_status, supersedes_json, decision_json, updated_at
                    ) VALUES ('dec_NEW1','dec_NEW1',1,'decision',NULL,'project/A','새 결정','active',0,
                              'user_direct','[]',0,0.5,2,2,2,NULL,2,'decisions/x.md','h','h','ok','[]',
                              '{"chosen":"A"}',2)
                    """
                )
                # 인덱스가 마이그레이션 후에도 존재하는지
                idx = {
                    str(r["name"])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='memory_state'"
                    ).fetchall()
                }
                self.assertIn("idx_state_scope_status", idx)
                # 외래키 무결성
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
