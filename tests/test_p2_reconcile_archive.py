from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.models import MemoryDraft
from membridge.retrieval.search import search_archive


class TestReconcileArchiveIndex(unittest.TestCase):
    """P2: 부팅 reconcile이 아카이브 색인 누락/고아를 대사해야 한다."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def _retired(self) -> str:
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="폐기된 결정: MySQL 사용", body="MySQL 5.7을 쓰기로 했던 결정"),
            idempotency_key="arch_1",
        )
        self.daemon.tx.retire_memory(
            request_id="arch_ret_1",
            target_id=m.memory_id,
            reason="테스트",
            allowed_scopes={"global/user", "project/A"},
        )
        return m.memory_id

    def test_missing_archive_doc_is_restored_on_reconcile(self) -> None:
        mid = self._retired()
        # 상태 커밋 후 색인 이동 전 크래시 시나리오: archive_docs에서만 제거
        self.daemon.tx.index_conn.execute("DELETE FROM archive_docs WHERE id = ?", (mid,))
        self.daemon.tx.index_conn.commit()
        hits = search_archive(
            self.daemon.tx.index_conn, query="MySQL 결정", allowed_scopes={"project/A"}
        )
        self.assertEqual(hits, [])

        report = self.daemon.reconcile_on_startup()
        self.assertEqual(report["archive_index_upserted"], 1)
        hits2 = search_archive(
            self.daemon.tx.index_conn, query="MySQL 결정", allowed_scopes={"project/A"}
        )
        self.assertEqual([str(h["id"]) for h in hits2], [mid])

    def test_orphan_archive_doc_is_removed_on_reconcile(self) -> None:
        self.daemon.tx.index_conn.execute(
            "INSERT INTO archive_docs(id, scope, status, summary, summary_tokens, body_tokens, event_time) "
            "VALUES ('mem_ORPHAN', 'project/A', 'archived', '고아 문서', '고아 문서', '고아 문서', 1)"
        )
        self.daemon.tx.index_conn.commit()
        report = self.daemon.reconcile_on_startup()
        self.assertEqual(report["archive_index_removed"], 1)
        row = self.daemon.tx.index_conn.execute(
            "SELECT COUNT(*) AS c FROM archive_docs WHERE id = 'mem_ORPHAN'"
        ).fetchone()
        self.assertEqual(row["c"], 0)


if __name__ == "__main__":
    unittest.main()
