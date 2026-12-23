from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from membridge.config import MemBridgePaths, load_config
from membridge.daemon.core import MemBridgeDaemon
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.security.gate import append_wal_event, approve_pending_revision


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self.adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def _wal_path(self) -> Path:
        return self.paths.wal_dir / "stm_queue.jsonl"

    def _wal_text(self) -> str:
        p = self._wal_path()
        return p.read_text(encoding="utf-8") if p.exists() else ""


class TestPurgeScrubsWal(_Case):
    """P1: purge된 기억을 만든 WAL 원문/judge_queue 레코드가 잔존하지 않아야 한다."""

    MARKER = "PURGE_TARGET_MARKER_9f3a1c7e"

    def test_purge_removes_source_wal_line_and_keeps_unflushed_tail(self) -> None:
        res = self.adapter.tool_remember(
            role="user", content=f"{self.MARKER} 비밀스러운 내용입니다", flush=True
        )
        self.assertEqual(res["my_status"], "committed")
        memory_id = res["my_memory_id"]
        other = self.adapter.tool_remember(
            role="user", content="남아 있어야 하는 다른 기억입니다", flush=True
        )
        self.assertEqual(other["my_status"], "committed")

        # purge 시점에 아직 소비되지 않은 WAL 꼬리 이벤트 (offset 보정 검증용)
        unflushed = append_wal_event(
            self.paths,
            session_id="s1",
            scope="project/A",
            role="user",
            tainted=False,
            text="purge 이후에 소비되어야 하는 미소비 이벤트",
        )
        self.assertIn(self.MARKER, self._wal_text())

        out = self.daemon.tx.purge_memory(memory_id)
        self.assertEqual(out["stage"], "done")
        self.assertIn("wal_scrub", out)
        self.assertEqual(out["wal_scrub"]["wal_lines_removed"], 1)

        wal_text = self._wal_text()
        self.assertNotIn(self.MARKER, wal_text)                      # 삭제 대상 원문 제거
        self.assertIn("남아 있어야 하는 다른 기억", wal_text)            # 다른 기억 원문 보존
        self.assertIn(unflushed["event_id"], wal_text)               # 미소비 이벤트 보존

        # offset이 보정되어 미소비 이벤트가 정확히 한 번 커밋되어야 한다
        rep = self.daemon.flush_wal()
        self.assertEqual(rep["corrupt_lines"], 0)
        self.assertEqual(len(rep["committed_ids"]), 1)
        row = self.daemon.state_conn.execute(
            "SELECT summary FROM memory_state WHERE id = ?", (rep["committed_ids"][0],)
        ).fetchone()
        self.assertEqual(row["summary"], "purge 이후에 소비되어야 하는 미소비 이벤트")

    def test_purge_removes_judge_queue_record_for_committed_event(self) -> None:
        res = self.adapter.tool_remember(
            role="user", content=f"{self.MARKER} judge queue 대기 원문", flush=True
        )
        event_id = res["queued_id"]
        self.daemon.state_conn.execute(
            "INSERT INTO judge_queue(event_id, record_json, enqueued_at) VALUES (?, ?, 1)",
            (event_id, json.dumps({"event_id": event_id, "text": self.MARKER}, ensure_ascii=False)),
        )

        out = self.daemon.tx.purge_memory(res["my_memory_id"])
        self.assertEqual(out["wal_scrub"]["judge_rows_removed"], 1)
        left = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM judge_queue WHERE event_id = ?", (event_id,)
        ).fetchone()
        self.assertEqual(left["c"], 0)

    def test_approved_agent_memory_purge_scrubs_its_wal_line(self) -> None:
        # 기본 role='agent' → batch_digest 대기 → 승인 커밋 경로에서도 source_event_id가 원장에 남아야 한다
        res = self.adapter.tool_remember(
            content=f"{self.MARKER} 에이전트가 제안하고 승인된 기억", flush=True
        )
        self.assertEqual(res["my_status"], "queued_for_approval")
        approved = approve_pending_revision(
            self.daemon.tx,
            revision_id=res["my_revision_id"],
            allowed_scopes={"project/A"},
        )
        self.assertEqual(approved["status"], "approved")
        memory_id = approved["memory_id"]

        out = self.daemon.tx.purge_memory(memory_id)
        self.assertEqual(out["wal_scrub"]["wal_lines_removed"], 1)
        self.assertNotIn(self.MARKER, self._wal_text())


class TestWalRotation(unittest.TestCase):
    """P1: 소비 완료된 WAL이 임계 크기를 넘으면 회전하고, 이후 append/flush가 계속 동작해야 한다."""

    def _make(self, rotate_bytes: int) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        cfg = load_config(home=self.paths.home)
        cfg.judge.wal_rotate_bytes = rotate_bytes
        self.daemon = MemBridgeDaemon(self.paths, config=cfg)
        self.adapter = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def test_rotates_when_consumed_wal_exceeds_threshold(self) -> None:
        self._make(rotate_bytes=256)
        res = self.adapter.tool_remember(
            role="user", content="회전 대상 기억 " + ("가" * 400), flush=True
        )
        self.assertEqual(res["my_status"], "committed")
        wal = self.paths.wal_dir / "stm_queue.jsonl"
        self.assertLess(wal.stat().st_size, 256)
        self.assertGreaterEqual(wal.stat().st_size, 0)
        rep = self.daemon.flush_wal()
        self.assertFalse(rep["wal_rotated"])

        # 회전 후에도 다음 이벤트 append/flush가 정상 동작해야 한다
        res2 = self.adapter.tool_remember(
            role="user", content="회전 이후 새 결제 정책은 카드 승인 두 단계다", flush=True
        )
        self.assertEqual(res2["my_status"], "committed")

    def test_rotation_reported_in_flush_report(self) -> None:
        self._make(rotate_bytes=256)
        append_wal_event(
            self.paths,
            session_id="s1",
            scope="project/A",
            role="user",
            tainted=False,
            text="회전 임계 초과용 긴 기억 " + ("나" * 400),
        )
        self.assertGreater((self.paths.wal_dir / "stm_queue.jsonl").stat().st_size, 256)
        rep = self.daemon.flush_wal()
        self.assertEqual(len(rep["committed_ids"]), 1)
        self.assertTrue(rep["wal_rotated"])
        self.assertEqual((self.paths.wal_dir / "stm_queue.jsonl").stat().st_size, 0)
        row = self.daemon.state_conn.execute(
            "SELECT last_byte_offset FROM wal_offsets WHERE stream_name = 'stm_queue'"
        ).fetchone()
        self.assertEqual(row["last_byte_offset"], 0)

    def test_zero_threshold_disables_rotation(self) -> None:
        self._make(rotate_bytes=0)
        append_wal_event(
            self.paths,
            session_id="s1",
            scope="project/A",
            role="user",
            tainted=False,
            text="회전 비활성 기억 " + ("다" * 400),
        )
        rep = self.daemon.flush_wal()
        self.assertEqual(len(rep["committed_ids"]), 1)
        self.assertFalse(rep["wal_rotated"])
        self.assertGreater((self.paths.wal_dir / "stm_queue.jsonl").stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
