from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from membridge.cli.main import app as cli_app
from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.ipc import MemBridgeIPCServer
from membridge.evaluation import (
    EvalCase,
    evaluate_dataset,
    load_eval_dataset,
)
from membridge.mcp.stdio_server import create_mcp_server
from membridge.models import MemoryDraft

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "hooks"
SCOPE = "project/A"


class TestToolAnnotations(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self.server = MemBridgeIPCServer(self.daemon, transport="tcp")
        self.server.start(background=True)

    def tearDown(self) -> None:
        try:
            self.server.stop()
        finally:
            self.daemon.close()
            self.tmp.cleanup()

    @unittest.skipUnless(
        importlib.util.find_spec("mcp") is not None,
        "mcp optional dependency not installed (stdlib-only CI path)",
    )
    def test_mcp_tool_annotations(self) -> None:
        mcp = create_mcp_server(
            run_dir=self.paths.run_dir, project_id="A", agent_id="tester"
        )
        tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
        expected_names = {
            "recall_index", "get_memory", "remember", "revise_memory", "retire_memory",
            "finalize_turn", "reset_session", "list_pending", "list_judge_queue",
            "submit_judgments", "search_archive",
        }
        self.assertEqual(set(tools), expected_names)

        read_only_tools = ("recall_index", "get_memory", "list_pending", "search_archive", "list_judge_queue")
        for name in read_only_tools:
            ann = tools[name].annotations
            self.assertIsNotNone(ann, f"{name} missing annotations")
            self.assertTrue(ann.read_only_hint, name)
            self.assertTrue(ann.idempotent_hint, name)
            self.assertFalse(ann.destructive_hint, name)
            self.assertFalse(ann.open_world_hint, name)

        ann = tools["remember"].annotations
        self.assertFalse(ann.read_only_hint)
        self.assertFalse(ann.destructive_hint)
        self.assertFalse(ann.idempotent_hint)
        self.assertFalse(ann.open_world_hint)

        for name in ("revise_memory", "retire_memory"):
            ann = tools[name].annotations
            self.assertFalse(ann.read_only_hint, name)
            self.assertTrue(ann.destructive_hint, name)
            self.assertTrue(ann.idempotent_hint, name)
            self.assertFalse(ann.open_world_hint, name)

        ann = tools["reset_session"].annotations
        self.assertFalse(ann.read_only_hint)
        self.assertFalse(ann.destructive_hint)
        self.assertTrue(ann.idempotent_hint)
        self.assertFalse(ann.open_world_hint)


class TestEvalDatasetAndMetrics(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self.scope = SCOPE
        self.m1 = self.daemon.tx.commit_add(
            MemoryDraft(
                scope=SCOPE,
                summary="주말 업무 원칙: 주말에는 연락 받지 않는다",
                body="워라밸 최우선 원칙",
            ),
            idempotency_key="e1",
        ).memory_id
        self.m2 = self.daemon.tx.commit_add(
            MemoryDraft(
                scope=SCOPE,
                summary="결제 게이트웨이는 페이브릿지로 결정",
                body="토스페이는 수수료가 높아 제외",
                kind="decision",
                decision={"chosen": "페이브릿지", "rationale": "수수료와 정산 속도"},
            ),
            idempotency_key="e2",
        ).memory_id
        self.old = self.daemon.tx.commit_add(
            MemoryDraft(
                scope=SCOPE,
                summary="예전 배포 방식은 FTP 업로드였음",
                body="초기 배포 방식",
            ),
            idempotency_key="e3",
        ).memory_id
        self.daemon.tx.retire_memory(
            request_id="retire-old",
            target_id=self.old,
            reason="새 배포 방식으로 대체",
            allowed_scopes={SCOPE, "global/user"},
            target_status="archived",
        )

    def tearDown(self) -> None:
        self.daemon.close()
        self.tmp.cleanup()

    def _write(self, name: str, content: str) -> Path:
        p = Path(self.tmp.name) / name
        p.write_text(content, encoding="utf-8")
        return p

    def test_load_dataset_json_object_array_and_jsonl(self) -> None:
        p1 = self._write(
            "cases.json",
            json.dumps({"queries": [{"query": "q1", "expected_keywords": ["a"]}]}),
        )
        c1 = load_eval_dataset(p1)
        self.assertEqual(len(c1), 1)
        self.assertEqual(c1[0].expected_keywords, ["a"])

        p2 = self._write(
            "cases_array.json",
            json.dumps([{"query": "q2", "expected_ids": ["mem_x"], "scope": SCOPE}]),
        )
        c2 = load_eval_dataset(p2)
        self.assertEqual(c2[0].expected_ids, ["mem_x"])
        self.assertEqual(c2[0].scope, SCOPE)

        p3 = self._write(
            "cases.jsonl",
            '{"query": "q3", "expected_keywords": "키워드"}\n'
            '{"query": "q4", "expected_ids": ["mem_y"]}\n',
        )
        c3 = load_eval_dataset(p3)
        self.assertEqual([c.query for c in c3], ["q3", "q4"])
        self.assertEqual(c3[0].expected_keywords, ["키워드"])

        bad = self._write("bad.json", json.dumps([{"query": "q", "expected_ids": []}]))
        with self.assertRaises(ValueError):
            load_eval_dataset(bad)
        empty = self._write("empty.json", "")
        with self.assertRaises(ValueError):
            load_eval_dataset(empty)

    def test_evaluate_metrics_active_and_archive(self) -> None:
        cases = [
            EvalCase(query="주말 업무 원칙", expected_ids=[], expected_keywords=["주말", "워라밸"], scope=SCOPE),
            EvalCase(query="결제 게이트웨이 왜 페이브릿지", expected_ids=[self.m2], expected_keywords=[], scope=SCOPE),
            EvalCase(query="존재하지 않는 질의 zzz", expected_ids=["mem_missing"], expected_keywords=[], scope=SCOPE),
        ]
        res = evaluate_dataset(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            self.paths.vault_dir,
            cases=cases,
            sources=("active", "archive"),
            limit=10,
            vec_loaded=self.daemon.tx.vec_loaded,
            verbose=True,
        )
        self.assertEqual(res["queries"], 3)
        active = res["sources"]["active"]
        self.assertEqual(active["n"], 3)
        self.assertAlmostEqual(active["hit_at_1"], 2 / 3, places=3)
        self.assertAlmostEqual(active["hit_at_5"], 2 / 3, places=3)
        self.assertAlmostEqual(active["mrr"], 2 / 3, places=3)
        self.assertEqual(len(active["misses"]), 1)
        det = [d for d in res["details"] if d["source"] == "active"]
        self.assertEqual(det[0]["matched_by"], "keyword")
        self.assertEqual(det[1]["matched_by"], "id")
        self.assertIsNone(det[2]["rank"])

        archive = res["sources"]["archive"]
        self.assertEqual(archive["n"], 3)
        # archive는 active 질의에 매칭되지 않으므로 0이어야 한다 (격리 검증)
        self.assertEqual(archive["hit_at_5"], 0.0)

        arch_res = evaluate_dataset(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            self.paths.vault_dir,
            cases=[
                EvalCase(query="예전 배포 FTP", expected_ids=[], expected_keywords=["FTP"], scope=SCOPE)
            ],
            sources=("archive",),
            verbose=True,
        )
        self.assertEqual(arch_res["sources"]["archive"]["hit_at_1"], 1.0)
        self.assertEqual(arch_res["details"][0]["matched_id"], self.old)

    def test_scope_filter_is_enforced_in_eval(self) -> None:
        res = evaluate_dataset(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            self.paths.vault_dir,
            cases=[
                EvalCase(query="주말 업무 원칙", expected_ids=[], expected_keywords=["주말"], scope="project/other")
            ],
            sources=("active",),
        )
        self.assertEqual(res["sources"]["active"]["hit_at_5"], 0.0)


class TestEvalCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name) / "home")
        self.daemon = MemBridgeDaemon(self.paths)
        self.mid = self.daemon.tx.commit_add(
            MemoryDraft(
                scope=SCOPE,
                summary="주말 업무 원칙: 주말에는 연락 받지 않는다",
                body="워라밸 최우선",
            ),
            idempotency_key="cli-e1",
        ).memory_id
        self.dataset = Path(self.tmp.name) / "dataset.json"
        self.dataset.write_text(
            json.dumps(
                [
                    {
                        "query": "주말 업무 원칙",
                        "expected_ids": [self.mid],
                        "scope": SCOPE,
                    }
                ]
            ),
            encoding="utf-8",
        )
        self.servers: list[MemBridgeIPCServer] = []

    def tearDown(self) -> None:
        for srv in self.servers:
            try:
                srv.stop()
            except Exception:
                pass
        try:
            self.daemon.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, dict]:
        buf = StringIO()
        with redirect_stdout(buf):
            code = cli_app(argv)
        return code, json.loads(buf.getvalue())

    def test_cli_eval_offline_and_thresholds(self) -> None:
        self.daemon.close()
        code, out = self._run_cli(
            ["--home", str(self.paths.home), "eval", str(self.dataset), "--source", "active", "--verbose"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["status"], "pass")
        self.assertEqual(out["sources"]["active"]["hit_at_1"], 1.0)
        self.assertEqual(out["details"][0]["rank"], 1)

        code2, out2 = self._run_cli(
            [
                "--home", str(self.paths.home), "eval", str(self.dataset),
                "--source", "active", "--min-hit5", "1.1",
            ]
        )
        self.assertEqual(code2, 1)
        self.assertEqual(out2["status"], "fail")

        bad = Path(self.tmp.name) / "bad.json"
        bad.write_text("[]", encoding="utf-8")
        code3, out3 = self._run_cli(["--home", str(self.paths.home), "eval", str(bad)])
        self.assertEqual(code3, 2)
        self.assertEqual(out3["error"], "EVAL_DATASET_ERROR")

    def test_cli_eval_delegates_to_running_daemon(self) -> None:
        srv = MemBridgeIPCServer(self.daemon, transport="tcp")
        srv.start(background=True)
        self.servers.append(srv)
        # 데몬 IPC eval_dataset은 admin_token 검증을 거친다
        (self.paths.home / "admin.token").write_text("eval-admin-token", encoding="utf-8")
        code_no_token, out_no_token = self._run_cli(
            ["--home", str(self.paths.home), "eval", str(self.dataset), "--source", "active"]
        )
        self.assertEqual(code_no_token, 2)
        self.assertEqual(out_no_token["error"], "ADMIN_TOKEN_REQUIRED")
        code, out = self._run_cli(
            [
                "--home", str(self.paths.home), "eval", str(self.dataset),
                "--source", "active", "--approve-token", "eval-admin-token",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(out["sources"]["active"]["hit_at_1"], 1.0)


class TestHookExamples(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self.daemon.tx.commit_add(
            MemoryDraft(
                scope="project/hooktest",
                summary="투자 원칙: 지수 ETF 적립식만",
                body="레버리지와 코인은 절대 금지한다는 본문",
            ),
            idempotency_key="hook-1",
        )
        self.server = MemBridgeIPCServer(self.daemon, transport="tcp")
        self.server.start(background=True)

    def tearDown(self) -> None:
        self.server.stop()
        self.daemon.close()
        self.tmp.cleanup()

    def _run_hook(self, script: str, args: list[str], stdin: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(HOOKS / script), *args],
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            env={**os.environ, "PYTHONIOENCODING": "cp1252"},
        )

    def test_prompt_recall_hook_injects_summaries_only_on_cues(self) -> None:
        p = self._run_hook(
            "prompt_recall_hook.py",
            ["--home", str(self.paths.home), "--project", "hooktest", "--json"],
            json.dumps({"prompt": "예전에 정한 투자 원칙 기억나?"}),
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data.get("cue"), "예전에")
        self.assertGreaterEqual(len(data["injected"]), 1)
        joined = json.dumps(data, ensure_ascii=False)
        self.assertIn("지수 ETF", joined)
        # 2-step Pull: 본문은 자동 주입하지 않는다
        self.assertNotIn("레버리지와 코인은 절대 금지", joined)
        self.assertLessEqual(len(data["injected"]), 3)

        # 단서가 없으면 아무것도 주입하지 않고 데몬에도 접속하지 않는다
        p2 = self._run_hook(
            "prompt_recall_hook.py",
            ["--home", str(self.paths.home), "--project", "hooktest", "--json"],
            json.dumps({"prompt": "오늘 점심 메뉴 뭐가 좋을까"}),
        )
        self.assertEqual(p2.returncode, 0)
        self.assertEqual(json.loads(p2.stdout), {"injected": [], "reason": "no_cue"})

        # 마크다운 출력 모드
        p3 = self._run_hook(
            "prompt_recall_hook.py",
            ["--home", str(self.paths.home), "--project", "hooktest"],
            json.dumps({"prompt": "우리 투자 원칙 다시 알려줘"}),
        )
        self.assertEqual(p3.returncode, 0)
        self.assertIn("## MemBridge Recall Hints", p3.stdout)
        self.assertIn("투자 원칙: 지수 ETF 적립식만", p3.stdout)

    def test_prompt_recall_hook_graceful_when_daemon_down(self) -> None:
        self.server.stop()
        p = self._run_hook(
            "prompt_recall_hook.py",
            ["--home", str(self.paths.home), "--project", "hooktest", "--json"],
            json.dumps({"prompt": "예전에 정한 원칙 기억나?"}),
        )
        self.assertEqual(p.returncode, 0)
        data = json.loads(p.stdout)
        self.assertEqual(data["injected"], [])
        self.assertIn("error", data)
        # tearDown에서 server.stop()을 다시 호출해도 안전하도록 새로 시작하지 않음

    def test_pre_compact_hook_reminds_without_writing(self) -> None:
        transcript = {
            "transcript": (
                "이번 분기부터 주말 업무 연락은 받지 않기로 결정했어.\n"
                "오늘 점심 뭐 먹지?\n"
                "앞으로 보고는 결론부터 3줄로 해줘.\n"
                "결정했어: 결제 게이트웨이는 페이브릿지.\n"
            )
        }
        before = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM memory_state WHERE scope = 'project/hooktest'"
        ).fetchone()["c"]
        p = self._run_hook(
            "pre_compact_hook.py", ["--json"], json.dumps(transcript)
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertEqual(data["count"], 3)
        self.assertTrue(any("주말 업무 연락" in r for r in data["reminders"]))
        self.assertTrue(any("3줄" in r for r in data["reminders"]))
        self.assertTrue(any("페이브릿지" in r for r in data["reminders"]))
        self.assertFalse(any("점심" in r for r in data["reminders"]))
        # 훅은 기억을 쓰지 않는다
        after = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM memory_state WHERE scope = 'project/hooktest'"
        ).fetchone()["c"]
        self.assertEqual(before, after)

        p2 = self._run_hook("pre_compact_hook.py", [], "그냥 잡담입니다.\n질문일까?")
        self.assertEqual(p2.returncode, 0)
        self.assertIn("## MemBridge Pre-Compact Reminder", p2.stdout)
        self.assertIn("감지되지 않았습니다", p2.stdout)


if __name__ == "__main__":
    unittest.main()
