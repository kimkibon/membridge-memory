from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.server import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.retrieval.search import recall_index, search_archive
from membridge.security.gate import append_wal_event


class _DaemonCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def _add(self, summary: str, body: str, scope: str = "project/A") -> str:
        return self.daemon.tx.commit_add(
            MemoryDraft(scope=scope, summary=summary, body=body),
            idempotency_key=f"k:{summary[:32]}",
            source_channel="cli",
        ).memory_id


class TestQuestionStyleRecall(_DaemonCase):
    """P0-1: 질문형/자연어 질의가 FTS5 암묵적 AND 때문에 0건이 되지 않아야 한다."""

    def setUp(self) -> None:
        super().setUp()
        self.tomcat = self._add(
            "Tomcat(톰캣) 9.0.123 배포는 run_plugin_10100.sh 스크립트로 실행",
            "Tomcat(톰캣) 9.0.123 배포는 pipeline/tools/run_plugin_10100.sh 가 WAR를 다시 빌드한다.",
        )
        self.frontend = self._add(
            "Frontend is built with Vite and React 19",
            "The frontend is a Vite project on React 19 and builds into dist.",
        )
        self.retired = self._add(
            "오래된 결정: PostgreSQL 사용",
            "PostgreSQL 15를 쓰기로 했던 오래된 결정이다.",
        )
        self.daemon.tx.retire_memory(
            request_id="req_retire_old",
            target_id=self.retired,
            reason="테스트용 폐기",
            allowed_scopes={"project/A"},
        )

    def _recall(self, query: str) -> list[str]:
        return [
            item["id"]
            for item in recall_index(
                self.daemon.state_conn,
                self.daemon.tx.index_conn,
                query=query,
                allowed_scopes={"project/A"},
                limit=10,
            )
        ]

    def test_korean_question_query_recalls_target(self) -> None:
        self.assertIn(self.tomcat, self._recall("톰캣 배포 스크립트는 어디에 있어?"))

    def test_english_question_query_recalls_target(self) -> None:
        self.assertIn(self.frontend, self._recall("How is the frontend built?"))

    def test_multi_term_query_with_unknown_word_still_recalls(self) -> None:
        # 기존 AND 질의에서는 문서에 없는 단어 하나 때문에 결과가 0건이 되었다
        self.assertIn(self.tomcat, self._recall("Tomcat 배포 스크립트 알려줘"))

    def test_all_stopword_query_falls_back_to_raw_tokens(self) -> None:
        mid = self._add("이 작업은 어떻게 하나요 라고 묻는 예시", "어떻게 하나요 질문 예시 본문")
        # "어떻게 하나요?"는 전부 질의측 불용어 → 원본 토큰 폴백으로 문서를 찾아야 한다
        self.assertIn(mid, self._recall("어떻게 하나요?"))

    def test_archive_search_relaxed_for_question_query(self) -> None:
        hits = search_archive(
            self.daemon.tx.index_conn,
            query="오래된 결정 PostgreSQL 뭐였지",
            allowed_scopes={"project/A"},
        )
        self.assertIn(self.retired, [str(h["id"]) for h in hits])

    def test_unknown_topic_still_returns_nothing(self) -> None:
        self.assertEqual(self._recall("macOS Xcode signing certificate"), [])


class TestWalCorruptLineIsolation(_DaemonCase):
    """P0-2: 손상/잘린 WAL 줄 하나가 flush와 유지보수를 영구 정지시키지 않아야 한다."""

    def _wal_file(self) -> Path:
        return self.paths.wal_dir / "stm_queue.jsonl"

    def test_truncated_tail_line_is_quarantined_and_later_events_commit(self) -> None:
        append_wal_event(
            self.paths,
            session_id="s1",
            scope="project/A",
            role="user",
            tainted=False,
            text="첫 번째 정상 기억 내용입니다",
        )
        wal = self._wal_file()
        with open(wal, "ab") as f:
            f.write(b'{"event_id":"evt_bad","text":"trunc')  # 개행 없는 잘린 꼬리 줄

        rep = self.daemon.flush_wal()
        self.assertEqual(len(rep["committed_ids"]), 1)
        self.assertEqual(rep["corrupt_lines"], 1)

        corrupt = self.paths.wal_dir / "stm_queue.corrupt.jsonl"
        self.assertTrue(corrupt.exists())
        self.assertIn("evt_bad", corrupt.read_text(encoding="utf-8"))

        # 재시도해도 같은 줄에서 다시 예외가 나면 안 된다
        rep2 = self.daemon.flush_wal()
        self.assertEqual(rep2["corrupt_lines"], 0)
        self.assertEqual(rep2["processed_events"], 0)

        # 손상 줄 이후의 새 이벤트는 정상 커밋되어야 한다(개행 보정 확인)
        append_wal_event(
            self.paths,
            session_id="s1",
            scope="project/A",
            role="user",
            tainted=False,
            text="복구 후 새 기억 내용입니다",
        )
        rep3 = self.daemon.flush_wal()
        self.assertEqual(len(rep3["committed_ids"]), 1)
        row = self.daemon.state_conn.execute(
            "SELECT summary FROM memory_state WHERE id = ?", (rep3["committed_ids"][0],)
        ).fetchone()
        self.assertEqual(row["summary"], "복구 후 새 기억 내용입니다")

    def test_non_object_json_line_is_quarantined_without_losing_next_line(self) -> None:
        wal = self._wal_file()
        wal.parent.mkdir(parents=True, exist_ok=True)
        with open(wal, "a", encoding="utf-8") as f:
            f.write(json.dumps(["not", "an", "object"]) + "\n")
        append_wal_event(
            self.paths,
            session_id="s1",
            scope="project/A",
            role="user",
            tainted=False,
            text="객체가 아닌 줄 뒤의 정상 기억",
        )

        rep = self.daemon.flush_wal()
        self.assertEqual(rep["corrupt_lines"], 1)
        self.assertEqual(len(rep["committed_ids"]), 1)


class TestRememberRoleDefault(_DaemonCase):
    """P0-3: MCP remember 기본값은 에이전트이고, 사용자 발화를 옮길 때만 role='user'다."""

    def test_default_role_is_agent_and_queues_batch_digest(self) -> None:
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        res = ad.tool_remember(content="에이전트가 스스로 저장한 사실 데이터베이스 규칙", flush=True)
        self.assertEqual(res["my_status"], "queued_for_approval")
        self.assertIsNone(res["my_memory_id"])
        self.assertIsNotNone(res["my_revision_id"])

        rev = self.daemon.state_conn.execute(
            "SELECT tier, action, status FROM pending_revisions WHERE revision_id = ?",
            (res["my_revision_id"],),
        ).fetchone()
        self.assertEqual(rev["tier"], "batch_digest")
        self.assertEqual(rev["action"], "ADD")
        self.assertEqual(rev["status"], "pending")

        wal_rec = json.loads(
            (self.paths.wal_dir / "stm_queue.jsonl").read_text(encoding="utf-8").splitlines()[-1]
        )
        self.assertEqual(wal_rec["role"], "agent")
        # 자동 커밋되지 않았으므로 활성 기억(검색 결과)에 없어야 한다
        hits = ad.tool_recall_index(query="에이전트가 스스로 저장한 사실")["items"]
        self.assertEqual(hits, [])

    def test_explicit_user_role_commits_as_user_direct(self) -> None:
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        res = ad.tool_remember(
            content="사용자가 말한 사실 데이터베이스 규칙",
            flush=True,
            role="user",
        )
        self.assertEqual(res["my_status"], "committed")
        row = self.daemon.state_conn.execute(
            "SELECT trust_level FROM memory_state WHERE id = ?", (res["my_memory_id"],)
        ).fetchone()
        self.assertEqual(row["trust_level"], "user_direct")

    def test_unexpected_role_value_is_normalized_to_agent(self) -> None:
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        res = ad.tool_remember(content="알 수 없는 역할 값으로 저장 시도", flush=True, role="system")
        self.assertEqual(res["my_status"], "queued_for_approval")


if __name__ == "__main__":
    unittest.main()
