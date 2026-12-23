from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from membridge.cli.main import app as cli_app
from membridge.config import MemBridgePaths
from membridge.daemon.ipc import MemBridgeIPCServer
from membridge.daemon.server import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.retrieval.search import search_archive
from membridge.storage.index_db import connect_index_db, move_to_archive_index
from membridge.storage.recovery import import_quarantined_file, rebuild_state_from_vault_and_events
from membridge.storage.vault import scope_to_slug


class TestV031ProbeFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def test_p1_1_archive_korean_only_summary_and_au_trigger_and_migration(self) -> None:
        """P1-1: 본문에 영문만 있고 요약에만 한글이 있어도 archive 검색이 동작하며, UPDATE 트리거·마이그레이션도 정상."""
        m = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="가나다라마바사 전용표제어",
                body="english only body without hangul",
            ),
            idempotency_key="p1_1_k1",
        )
        self.daemon.tx.retire_memory(
            request_id="p1_1_ret1",
            target_id=m.memory_id,
            reason="archive test",
            allowed_scopes={"global/user", "project/A"},
        )
        hits = search_archive(
            self.daemon.tx.index_conn,
            query="가나다라마바사",
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual([h["id"] for h in hits], [m.memory_id])

        # ON CONFLICT(id) DO UPDATE 시 trg_archive_docs_au 트리거로 FTS 즉시 갱신 확인
        move_to_archive_index(
            self.daemon.tx.index_conn,
            memory_id=m.memory_id,
            scope="project/A",
            status="archived",
            summary="아자차카타파하 갱신표제어",
            body_text="english only",
            event_time=1700000000,
        )
        old_hits = search_archive(
            self.daemon.tx.index_conn,
            query="가나다라마바사",
            allowed_scopes={"global/user", "project/A"},
        )
        new_hits = search_archive(
            self.daemon.tx.index_conn,
            query="아자차카타파하",
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual(old_hits, [])
        self.assertEqual([h["id"] for h in new_hits], [m.memory_id])

        # 구버전(v0.3) archive_docs 스키마(summary_tokens 없음) 자동 마이그레이션 검증
        legacy_db = self.paths.home / "legacy_index.db"
        raw_conn = sqlite3.connect(str(legacy_db))
        raw_conn.executescript(
            """
            CREATE TABLE archive_docs (
                doc_rowid INTEGER PRIMARY KEY,
                id TEXT NOT NULL UNIQUE,
                scope TEXT NOT NULL,
                status TEXT NOT NULL,
                summary TEXT NOT NULL,
                body_tokens TEXT NOT NULL,
                event_time INTEGER NOT NULL
            );
            INSERT INTO archive_docs(id, scope, status, summary, body_tokens, event_time)
            VALUES ('mem_LEGACY1', 'project/A', 'archived', '한글레거시요약 테스트', 'english', 1700000000);
            """
        )
        raw_conn.close()

        mig_conn, _ = connect_index_db(legacy_db)
        try:
            mig_hits = search_archive(
                mig_conn,
                query="한글레거시요약",
                allowed_scopes={"project/A"},
            )
            self.assertEqual([h["id"] for h in mig_hits], ["mem_LEGACY1"])
        finally:
            mig_conn.close()

    def test_p1_2_remember_no_false_positive_on_common_verbs_plus_force_and_flush(self) -> None:
        """P1-2 프로브 실측 재현: '사용' 하나 겹친다고 무관한 기억들이 needs_revise에 걸리지 않으며, force/flush 지원."""
        self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="데이터베이스는 SQLite WAL 사용",
                body="SQLite WAL 모드",
            ),
            idempotency_key="p1_2_base",
        )
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")

        # 프로브의 3가지 무관한 문장 모두 오탐 없이 정상 저장(flush=True로 즉시 read-your-writes 검증)
        for text in (
            "사용자 인증은 JWT 토큰을 사용한다",
            "캐시는 Redis 7 사용",
            "빌드 도구는 hatchling 사용",
        ):
            resp = adapter.tool_remember(role="user", content=text, flush=True)
            self.assertEqual(resp["status"], "committed", msg=f"False conflict on: {text} -> {resp}")
            self.assertEqual(len(resp["committed_ids"]), 1)

        # 방금 flush=True로 저장한 기억이 즉시 recall_index에서 조회됨 (read-your-writes)
        rec = adapter.tool_recall_index(query="Redis 캐시")
        self.assertEqual(len(rec["items"]), 1)

        # 진짜 같은 주제의 충돌("데이터베이스는 PostgreSQL 사용")은 정확히 needs_revise로 잡힘
        real_conf = adapter.tool_remember(role="user", content="데이터베이스는 PostgreSQL 사용")
        self.assertEqual(real_conf["status"], "needs_revise")

        # 에이전트가 독립 사실이라 판단해 force=True를 주면 정상 저장됨
        forced = adapter.tool_remember(role="user", content="보조 분석 데이터베이스는 DuckDB 사용", force=True, flush=True)
        self.assertEqual(forced["status"], "committed")

    def test_p1_3_short_facts_preserved_while_greetings_dropped(self) -> None:
        """P1-3 프로브 실측 재현: 'Vue', 'CSS', '리액트', '집 임대'는 보존되고 '안녕', 'ㅇㅋ', '?'만 드롭."""
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        short_facts = ["Vue", "CSS", "리액트", "집 임대"]
        for fact in short_facts:
            res = adapter.tool_remember(role="user", content=fact, force=True, flush=True)
            self.assertEqual(res["status"], "committed", msg=f"Short fact dropped: {fact}")

        for trivial in ("안녕", "ㅇㅋ", "ok", "?"):
            res = adapter.tool_remember(role="user", content=trivial, force=True, flush=True)
            self.assertEqual(res["status"], "flushed")
            self.assertEqual(res["committed_ids"], [])

    def test_p2_server_side_taint_propagation_and_profile_auto_render_and_cli_ipc_delegation(self) -> None:
        # 1) external_untrusted 기억을 get_memory로 읽으면 서버가 자동으로 session_tainted=True 마킹
        untrusted = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="외부 웹 스크래핑 메모",
                body="외부 출처 데이터",
                trust_level="external_untrusted",
                taint_flags=["web_fetch"],
            ),
            idempotency_key="p2_unt_1",
        )
        adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        self.assertFalse(adapter.session.session_tainted)
        got = adapter.tool_get_memory(ids=[untrusted.memory_id])
        self.assertTrue(adapter.session.session_tainted)
        self.assertTrue(got["meta"]["session_tainted"])

        # 2) Full 모드 set_pinned 호출 시 해당 프로젝트 CORE_PROFILE.md가 즉시 자동 갱신됨
        pin_target = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="자동 렌더링 확인용 핀 규칙", body="본문"),
            idempotency_key="p2_pin_1",
        )
        pin_res = self.daemon.set_pinned(pin_target.memory_id, True)
        prof_file = self.paths.profiles_dir / scope_to_slug("A") / "CORE_PROFILE.md"
        self.assertTrue(prof_file.exists())
        self.assertIn("자동 렌더링 확인용 핀 규칙", prof_file.read_text(encoding="utf-8"))
        self.assertIn(str(prof_file), pin_res["rendered_profiles"])

        # 3) 데몬 실행 중일 때 CLI flush-wal이 IPC로 안전하게 위임됨 (+ 오염 세션은 hard_hitl 격리, 클린 세션은 자동 커밋)
        clean_adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="clean_agent")
        server = MemBridgeIPCServer(self.daemon, transport="tcp")
        server.start(background=True)
        try:
            adapter.tool_remember(role="user", content="오염된 세션에서 저장 시도한 문장", force=True, flush=False)
            clean_adapter.tool_remember(role="user", content="클린 세션에서 CLI IPC 위임 테스트 문장", force=True, flush=False)
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_app(["--home", str(self.paths.home), "flush-wal"])
            self.assertEqual(rc, 0)
            rep = json.loads(out.getvalue())
            self.assertEqual(len(rep["queued_revisions"]), 1)  # tainted -> hard_hitl
            self.assertEqual(len(rep["committed_ids"]), 1)     # clean -> auto committed
        finally:
            server.stop()

    def test_p2_quarantine_import_sanitizes_secrets_and_rebuild_keeps_profile_version_numbers(self) -> None:
        q_file = self.paths.vault_dir / "_quarantine/leaked.md"
        q_file.write_text(
            "---\nscope: project/A\nsummary: 키 유출 파일\n---\n\n키: sk-proj-999988887777666655554444\n",
            encoding="utf-8",
        )
        imp = import_quarantined_file(self.daemon.tx, filename="leaked.md")
        self.assertEqual(imp["status"], "imported")
        self.assertIn("OPENAI_KEY", imp["masked_kinds"])

        # profile_changes 버전 번호 보존 테스트 (버전 1, 2 생성 후 버전 1 행이 없더라도 번호 유지)
        m1 = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="핀1", body="1"), idempotency_key="pv_1"
        )
        m2 = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="핀2", body="2"), idempotency_key="pv_2"
        )
        self.daemon.set_pinned(m1.memory_id, True)  # version 1
        self.daemon.set_pinned(m2.memory_id, True)  # version 2
        self.daemon.tx.purge_memory(m1.memory_id)   # version 3 (unpins/purges m1)

        self.daemon.close()
        self.paths.state_db_path.unlink()
        self.paths.index_db_path.unlink()

        rb = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(rb["profile_version"], 3)
        self.daemon = MemBridgeDaemon(self.paths)
        vers = [
            int(r["version"])
            for r in self.daemon.state_conn.execute("SELECT version FROM profile_changes ORDER BY version").fetchall()
        ]
        self.assertEqual(vers, [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
