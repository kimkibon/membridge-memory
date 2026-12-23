from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.models import MemoryDraft
from membridge.storage.recovery import rebuild_state_from_vault_and_events
from membridge.storage.vault import parse_vault_markdown


class TestVaultGovernanceMetadata(unittest.TestCase):
    """P1-2: 거버넌스 메타(trust/importance/taint)가 Vault frontmatter에 기록되고 복구에 쓰여야 한다."""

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

    def _source_meta(self, memory_id: str) -> dict:
        row = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (memory_id,)
        ).fetchone()
        meta, _ = parse_vault_markdown(self.paths.vault_dir / str(row["source_path"]))
        return meta

    def _wipe_derived_state(self) -> None:
        """Vault만 남기고 state.db/index.db/스냅샷/이벤트를 제거한다."""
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

    def test_frontmatter_records_governance_metadata(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="외부 문서에서 읽은 규칙",
                body="본문",
                trust_level="agent_generated",
                importance=0.82,
                taint_flags=["web", "untrusted"],
            ),
            idempotency_key="vg_1",
        )
        meta = self._source_meta(m.memory_id)
        self.assertEqual(meta.get("trust_level"), "agent_generated")
        self.assertAlmostEqual(float(meta.get("importance")), 0.82, places=3)
        self.assertEqual(meta.get("taint_flags"), ["web", "untrusted"])
        self.assertEqual(meta.get("status"), "active")
        self.assertEqual(meta.get("pinned"), 0)

    def test_rebuild_restores_governance_from_vault_only(self) -> None:
        m = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="Vault만 남았을 때 복원될 기억",
                body="본문",
                trust_level="external_untrusted",
                importance=0.77,
                taint_flags=["web"],
            ),
            idempotency_key="vg_2",
        )
        memory_id = m.memory_id
        self._wipe_derived_state()

        report = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(report["status"], "rebuilt")

        self.daemon = MemBridgeDaemon(self.paths)
        row = self.daemon.state_conn.execute(
            "SELECT status, trust_level, importance, taint_flags_json, pinned "
            "FROM memory_state WHERE id = ?",
            (memory_id,),
        ).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["trust_level"], "external_untrusted")
        self.assertAlmostEqual(float(row["importance"]), 0.77, places=3)
        self.assertEqual(str(row["taint_flags_json"]), '["web"]')
        self.assertEqual(row["pinned"], 0)

    def test_revision_frontmatter_carries_taint_and_importance(self) -> None:
        m1 = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/A",
                summary="수정 전 기억",
                body="본문 v1",
                trust_level="agent_generated",
                importance=0.7,
                taint_flags=["web"],
            ),
            idempotency_key="vg_3",
        )
        res = self.daemon.tx.revise_memory(
            request_id="vg_rev_1",
            target_id=m1.memory_id,
            new_summary="수정 후 기억",
            new_body="본문 v2",
            reason="내용 갱신",
            allowed_scopes={"global/user", "project/A"},
            trust_level="agent_generated",
        )
        meta = self._source_meta(res.memory_id)
        self.assertEqual(meta.get("trust_level"), "agent_generated")
        self.assertAlmostEqual(float(meta.get("importance")), 0.7, places=3)
        self.assertEqual(meta.get("taint_flags"), ["web"])
        self.assertEqual(meta.get("supersedes"), [m1.memory_id])

    def test_legacy_vault_file_without_governance_fields_uses_defaults(self) -> None:
        legacy_dir = self.paths.vault_dir / "atoms" / "project_A__legacy" / "2026" / "01"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        legacy_path = legacy_dir / "mem_LEGACY0001.md"
        legacy_path.write_text(
            "---\n"
            "id: mem_LEGACY0001\n"
            "logical_id: mem_LEGACY0001\n"
            "revision: 1\n"
            "kind: atom\n"
            "scope: project/A\n"
            "created_at: '2026-01-01T00:00:00+00:00'\n"
            "event_time: '2026-01-01T00:00:00+00:00'\n"
            "summary: 구버전 Vault 파일\n"
            "---\n\n구버전 본문\n",
            encoding="utf-8",
        )
        self._wipe_derived_state()

        report = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(report["status"], "rebuilt")
        self.daemon = MemBridgeDaemon(self.paths)
        row = self.daemon.state_conn.execute(
            "SELECT status, trust_level, importance, taint_flags_json, pinned "
            "FROM memory_state WHERE id = ?",
            ("mem_LEGACY0001",),
        ).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["trust_level"], "user_direct")
        self.assertAlmostEqual(float(row["importance"]), 0.5, places=3)
        self.assertEqual(str(row["taint_flags_json"]), "[]")
        self.assertEqual(row["pinned"], 0)


if __name__ == "__main__":
    unittest.main()
