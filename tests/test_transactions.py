from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from membridge.config import MemBridgePaths
from membridge.daemon.transactions import ConflictError, ScopeForbiddenError, TransactionManager
from membridge.models import MemoryDraft
from membridge.storage.index_db import connect_index_db
from membridge.storage.state_db import connect_state_db
from membridge.storage.tokenizer import tokenize_ko_en
from membridge.storage.vault import init_vault


class TestMemBridgeTransactions(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.paths.ensure_dirs()
        init_vault(self.paths.vault_dir)
        self.state_conn = connect_state_db(self.paths.state_db_path)
        self.index_conn, self.vec_loaded = connect_index_db(self.paths.index_db_path)
        self.tx = TransactionManager(
            self.paths, self.state_conn, self.index_conn, vec_loaded=self.vec_loaded
        )

    def tearDown(self) -> None:
        self.tx.index_conn.close()
        self.state_conn.close()
        self.tmp.cleanup()

    def test_add_idempotent_and_korean_fts(self) -> None:
        draft = MemoryDraft(
            scope="project/membridge",
            summary="메인 저장소는 SQLite WAL 모드를 사용한다",
            body="색인은 재생성 가능하며 원본 저장소를 직접 편집하지 않는다.",
        )
        r1 = self.tx.commit_add(draft, idempotency_key="evt_1:hash_a")
        r2 = self.tx.commit_add(draft, idempotency_key="evt_1:hash_a")
        self.assertEqual(r1.memory_id, r2.memory_id)
        self.assertTrue(r2.idempotent_replay)

        q = tokenize_ko_en("색인 저장소")
        hits = self.tx.index_conn.execute(
            "SELECT m.id FROM active_fts f JOIN active_memories m ON m.doc_rowid = f.rowid "
            "WHERE active_fts MATCH ?",
            (q,),
        ).fetchall()
        self.assertEqual([h["id"] for h in hits], [r1.memory_id])

    def test_revise_scope_guard_and_retry_protection(self) -> None:
        r1 = self.tx.commit_add(
            MemoryDraft(scope="project/A", summary="DB는 PostgreSQL", body="PostgreSQL 사용"),
            idempotency_key="evt_2:a",
        )
        with self.assertRaises(ScopeForbiddenError):
            self.tx.revise_memory(
                request_id="req_1",
                target_id=r1.memory_id,
                new_summary="DB는 MySQL",
                new_body="MySQL로 변경",
                reason="교체",
                allowed_scopes={"global/user", "project/B"},
            )

        rev1 = self.tx.revise_memory(
            request_id="req_2",
            target_id=r1.memory_id,
            new_summary="DB는 MySQL",
            new_body="MySQL로 변경",
            reason="교체",
            allowed_scopes={"global/user", "project/A"},
        )
        rev2 = self.tx.revise_memory(
            request_id="req_2",
            target_id=r1.memory_id,
            new_summary="DB는 MySQL",
            new_body="MySQL로 변경",
            reason="교체",
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual(rev1.memory_id, rev2.memory_id)
        self.assertTrue(rev2.idempotent_replay)

        with self.assertRaises(ConflictError):
            self.tx.revise_memory(
                request_id="req_3",
                target_id=r1.memory_id,
                new_summary="DB는 SQLite",
                new_body="SQLite로 변경",
                reason="충돌 테스트",
                allowed_scopes={"global/user", "project/A"},
            )

    def test_retire_moves_to_archive_and_records_tombstone(self) -> None:
        r1 = self.tx.commit_add(
            MemoryDraft(scope="project/A", summary="임시 규칙", body="테스트용 임시 규칙"),
            idempotency_key="evt_retire:1",
        )
        ret = self.tx.retire_memory(
            request_id="req_ret_1",
            target_id=r1.memory_id,
            reason="종료됨",
            allowed_scopes={"global/user", "project/A"},
        )
        self.assertEqual(ret.status, "archived")
        active_cnt = self.tx.index_conn.execute(
            "SELECT COUNT(*) AS c FROM active_memories WHERE id = ?", (r1.memory_id,)
        ).fetchone()["c"]
        archive_cnt = self.tx.index_conn.execute(
            "SELECT COUNT(*) AS c FROM archive_docs WHERE id = ?", (r1.memory_id,)
        ).fetchone()["c"]
        tomb = self.state_conn.execute(
            "SELECT reason FROM tombstones WHERE id = ?", (r1.memory_id,)
        ).fetchone()
        self.assertEqual(active_cnt, 0)
        self.assertEqual(archive_cnt, 1)
        self.assertEqual(tomb["reason"], "retired")

    def test_purge_removes_secret_bytes_from_index_and_state(self) -> None:
        secret = "SECRET_TOKEN_XYZ_99887766"
        r1 = self.tx.commit_add(
            MemoryDraft(scope="project/A", summary="민감 정보 테스트", body=f"키: {secret}"),
            idempotency_key="evt_3:secret",
        )
        res = self.tx.purge_memory(r1.memory_id)
        self.assertEqual(res["stage"], "done")

        self.tx.index_conn.close()
        self.state_conn.close()
        self.assertNotIn(secret.encode("utf-8"), self.paths.state_db_path.read_bytes())
        self.assertNotIn(secret.encode("utf-8"), self.paths.index_db_path.read_bytes())

        self.state_conn = connect_state_db(self.paths.state_db_path)
        self.tx.index_conn, _ = connect_index_db(self.paths.index_db_path)


if __name__ == "__main__":
    unittest.main()
