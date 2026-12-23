from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from membridge.lite.cli import app as lite_app


def _run_lite(home: Path, project: str, *cmd: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = lite_app(["--home", str(home), "--project", project, *cmd])
    return rc, json.loads(buf.getvalue())


class TestMemBridgeLiteCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_lite_end_to_end_remember_mask_conflict_revise_pin_profile_retire(self) -> None:
        rc, r1 = _run_lite(
            self.home,
            "demo",
            "remember",
            "--summary",
            "API 연동은 OpenAI 키 사용",
            "--body",
            "토큰은 sk-proj-1234567890abcdefghij1234567890 입니다",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(r1["status"], "committed")
        self.assertIn("OPENAI_KEY", r1["masked_kinds"])
        mid = r1["memory_id"]

        rc, rec = _run_lite(self.home, "demo", "recall", "OpenAI 연동")
        self.assertEqual(rc, 0)
        self.assertEqual([x["id"] for x in rec["items"]], [mid])

        rc, got = _run_lite(self.home, "demo", "get", mid)
        self.assertEqual(rc, 0)
        body = got["memories"][0]["body"]
        self.assertNotIn("sk-proj-1234567890", body)
        self.assertIn("[REDACTED:OPENAI_KEY]", body)
        self.assertNotIn("schema_version:", body)

        rc, conf = _run_lite(
            self.home,
            "demo",
            "remember",
            "--summary",
            "API 연동은 Anthropic 키 사용",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(conf["status"], "needs_revise")
        self.assertIn(mid, conf["conflict_target_ids"])

        rc, rev = _run_lite(
            self.home,
            "demo",
            "revise",
            mid,
            "--summary",
            "API 연동은 Anthropic 키 사용",
            "--body",
            "모델 교체로 Anthropic 전환",
            "--reason",
            "모델 변경",
        )
        self.assertEqual(rc, 0)
        new_id = rev["new_id"]

        rc, arch = _run_lite(self.home, "demo", "archive", "OpenAI")
        self.assertEqual(rc, 0)
        self.assertEqual([x["id"] for x in arch["items"]], [mid])

        rc, pinned = _run_lite(self.home, "demo", "pin", new_id)
        self.assertEqual(rc, 0)
        self.assertEqual(pinned["pinned"], 1)

        rc, prof = _run_lite(self.home, "demo", "profile")
        self.assertEqual(rc, 0)
        self.assertIn("API 연동은 Anthropic 키 사용", prof["content"])

        rc, ret = _run_lite(self.home, "demo", "retire", new_id, "--reason", "종료")
        self.assertEqual(rc, 0)
        self.assertEqual(ret["new_status"], "archived")

        rc, ver = _run_lite(self.home, "demo", "verify")
        self.assertEqual(rc, 0)
        self.assertTrue(ver["ok"])

    def test_lite_scope_isolation_between_projects(self) -> None:
        rc, r_a = _run_lite(
            self.home, "projA", "remember", "--summary", "프로젝트A 비밀 설정", "--body", "A 전용"
        )
        self.assertEqual(rc, 0)

        rc_b, err_b = _run_lite(self.home, "projB", "get", r_a["memory_id"])
        self.assertEqual(rc_b, 3)
        self.assertEqual(err_b["code"], "FORBIDDEN_SCOPE")


if __name__ == "__main__":
    unittest.main()
