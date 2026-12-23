from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.lockfile import ExclusiveFileLock
from membridge.lite.cli import app as lite_app
from membridge.models import MemoryDraft


class TestLiteAuditFixes(unittest.TestCase):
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

    def _lite(self, *argv: str) -> tuple[int, dict]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = lite_app(["--home", str(self.paths.home), "--project", "A", *argv])
        return rc, json.loads(buf.getvalue())

    # I3: Lite가 데몬 락을 우회하지 못하며, Full 홈 고위험 명령은 토큰 필요
    def test_lite_blocks_when_daemon_lock_held_and_requires_token_on_full_home(self) -> None:
        # Full 홈으로 간주되도록 admin.token 배치
        token = "top-secret-lite-token"
        (self.paths.home / "admin.token").write_text(token + "\n", encoding="utf-8")
        m = self.daemon.tx.commit_add(
            MemoryDraft(scope="project/A", summary="핀 대상 기억", body="b"), idempotency_key="l1"
        )
        # Lite는 별도 프로세스처럼 동작하므로 테스트 데몬 연결을 닫아 둔다 (Windows 파일 공유 충돌 방지)
        self.daemon.close()
        # 데몬 락 점유 상태에서 Lite 호출 -> DAEMON_RUNNING
        lock = ExclusiveFileLock(self.paths.run_dir / "membridged.lock")
        lock.acquire()
        try:
            rc, out = self._lite("recall", "핀")
            self.assertEqual(rc, 5, msg=str(out))
            self.assertEqual(out["code"], "DAEMON_RUNNING")
        finally:
            lock.release()

        # 락이 없어도 admin.token이 있는 홈에서는 purge/pin에 토큰 요구
        rc, out = self._lite("pin", m.memory_id)
        self.assertEqual(rc, 2)
        self.assertEqual(out["code"], "APPROVE_TOKEN_REQUIRED")
        rc, out = self._lite("--approve-token", token, "pin", m.memory_id)
        self.assertEqual(rc, 0, msg=str(out))
        # 토큰 없이 purge 시도 -> 거부, 데이터 유지
        rc, out = self._lite("purge", m.memory_id)
        self.assertEqual(rc, 2)
        self.daemon = MemBridgeDaemon(self.paths)
        row = self.daemon.state_conn.execute(
            "SELECT status FROM memory_state WHERE id = ?", (m.memory_id,)
        ).fetchone()
        self.assertEqual(row["status"], "active")
        self.daemon.close()
        # 토큰을 주면 통과
        rc, out = self._lite("--approve-token", token, "purge", m.memory_id)
        self.assertEqual(rc, 0, msg=str(out))
        self.assertEqual(out["stage"], "done")
        self.daemon = MemBridgeDaemon(self.paths)



if __name__ == "__main__":
    unittest.main()
