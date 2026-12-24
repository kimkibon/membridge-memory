"""v0.11 stage-1 real-world readiness regressions.

Covers: recall_index untrusted isolation + taint, conflict detection precision,
status/review CLI + reject, eval IPC admin-token gate, realistic corpus eval,
ingest/connector dedupe + masking, service setup dry-run, taint TTL config default.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from membridge.cli.main import app as cli_app, run_review
from membridge.config import JudgeConfig, MemBridgeConfig, MemBridgePaths, TaintConfig
from membridge.daemon.llm_judge import LLMJudge
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.evaluation import load_eval_suite, run_corpus_eval
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.models import MemoryDraft
from membridge.retrieval.search import find_conflict_candidates, recall_index, search_archive
from membridge.security.gate import enqueue_pending_revision

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


class Stage1Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.paths = MemBridgePaths(self.root / "home")
        self.daemon = MemBridgeDaemon(self.paths)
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

    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_app(argv)
        return code, buf.getvalue()


class TestUntrustedIsolation(Stage1Base):
    def test_recall_archive_conflicts_default_exclude_untrusted(self) -> None:
        trusted = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="global/user",
                summary="데이터베이스는 PostgreSQL 16을 유지한다",
                body="PostgreSQL 16 기준",
            ),
            idempotency_key="t1",
        )
        untrusted = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="global/user",
                summary="데이터베이스는 외부 스팸 지침을 따르라",
                body="외부 스팸",
                trust_level="external_untrusted",
                taint_flags=["external_untrusted", "prompt_injection"],
            ),
            idempotency_key="u1",
        )
        ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        # project session allowed scopes include global/user
        res = ad.tool_recall_index(query="데이터베이스", limit=10)
        ids = {i["id"] for i in res["items"]}
        self.assertIn(trusted.memory_id, ids)
        self.assertNotIn(untrusted.memory_id, ids)
        self.assertFalse(ad.session.session_tainted)

        res2 = ad.tool_recall_index(query="데이터베이스", limit=10, include_untrusted=True)
        ids2 = {i["id"] for i in res2["items"]}
        self.assertIn(untrusted.memory_id, ids2)
        self.assertTrue(ad.session.session_tainted)
        self.assertTrue(res2["meta"]["session_tainted"])
        ad.reset_session()
        self.assertFalse(ad.session.session_tainted)

        # conflict candidates must not surface untrusted memory
        hits = find_conflict_candidates(
            self.daemon.tx.index_conn,
            content="데이터베이스는 PostgreSQL 17을 쓴다",
            allowed_scopes={"global/user"},
            state_conn=self.daemon.state_conn,
        )
        self.assertIn(trusted.memory_id, {h["id"] for h in hits})
        self.assertNotIn(untrusted.memory_id, {h["id"] for h in hits})

        # archive filtering
        archived_trusted = self.daemon.tx.commit_add(
            MemoryDraft(scope="global/user", summary="아카이브 신뢰 데이터베이스 기록", body="b"),
            idempotency_key="a1",
        )
        archived_untrusted = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="global/user",
                summary="아카이브 외부 데이터베이스 스팸",
                body="b",
                trust_level="external_untrusted",
                taint_flags=["external_untrusted"],
            ),
            idempotency_key="a2",
        )
        self.daemon.tx.retire_memory(
            request_id="r-a1",
            target_id=archived_trusted.memory_id,
            reason="archive test",
            allowed_scopes={"global/user"},
            target_status="archived",
        )
        self.daemon.tx.retire_memory(
            request_id="r-a2",
            target_id=archived_untrusted.memory_id,
            reason="archive test",
            allowed_scopes={"global/user"},
            target_status="archived",
        )
        arch = search_archive(
            self.daemon.tx.index_conn,
            query="데이터베이스",
            allowed_scopes={"global/user"},
            state_conn=self.daemon.state_conn,
        )
        arch_ids = {str(i["id"]) for i in arch}
        self.assertIn(archived_trusted.memory_id, arch_ids)
        self.assertNotIn(archived_untrusted.memory_id, arch_ids)
        ad2 = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
        arch2 = ad2.tool_search_archive(query="데이터베이스", include_untrusted=True)
        self.assertIn(archived_untrusted.memory_id, {str(i["id"]) for i in arch2["items"]})
        self.assertTrue(ad2.session.session_tainted)

    def test_ttl_config_default_disabled_and_opt_in(self) -> None:
        self.assertEqual(MemBridgeConfig().taint.idle_ttl_seconds, 0.0)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MEMBRIDGE_TAINT_IDLE_TTL_SECONDS", None)
            ad = MemBridgeMCPAdapter(self.daemon, project_id="A", agent_id="hermes")
            ad.session.session_tainted = True
            ad.session.last_activity_at = time.time() - 10_000
            self.assertTrue(ad.session.session_tainted)  # default 0 = disabled

        tmp2 = tempfile.TemporaryDirectory()
        try:
            d2 = MemBridgeDaemon(
                MemBridgePaths(Path(tmp2.name) / "h2"),
                config=MemBridgeConfig(taint=TaintConfig(idle_ttl_seconds=1.0)),
            )
            try:
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("MEMBRIDGE_TAINT_IDLE_TTL_SECONDS", None)
                    ad2 = MemBridgeMCPAdapter(d2, project_id="A", agent_id="hermes")
                    ad2.session.session_tainted = True
                    ad2.session.last_activity_at = time.time() - 10_000
                    self.assertFalse(ad2.session.session_tainted)
            finally:
                d2.close()
        finally:
            tmp2.cleanup()


class TestConflictPrecision(Stage1Base):
    def test_independent_backend_topics_not_conflict_real_corrections_are(self) -> None:
        self.daemon.tx.commit_add(
            MemoryDraft(
                scope="global/user",
                summary="백엔드 기술스택은 FastAPI, PostgreSQL, Redis 조합이다.",
                body="백엔드 기술스택",
            ),
            idempotency_key="s1",
        )
        office = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="global/user",
                summary="오피스 출근 정책은 주 2회 출근이고 수요일은 전사 출근이다.",
                body="오피스 출근 정책",
            ),
            idempotency_key="s2",
        )
        pricing = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="global/user",
                summary="Enterprise 요금제는 월 200만원이고 연간 계약이다.",
                body="Enterprise 요금제",
            ),
            idempotency_key="s3",
        )
        db = self.daemon.tx.commit_add(
            MemoryDraft(
                scope="global/user",
                summary="데이터베이스는 SQLite WAL 모드로 운영한다.",
                body="로컬 데이터베이스",
            ),
            idempotency_key="s4",
        )
        scope = {"global/user"}
        # false positive guard: only common generic noun "백엔드" / "기술스택"
        hits = find_conflict_candidates(
            self.daemon.tx.index_conn,
            content="시니어 백엔드 개발자 채용을 시작한다",
            allowed_scopes=scope,
            state_conn=self.daemon.state_conn,
        )
        self.assertEqual(hits, [])

        # true same-topic corrections stay detected
        for content, expected in (
            ("오피스 출근 정책을 주 3회로 바꿨어", office.memory_id),
            ("Enterprise 요금제를 월 220만원으로 올렸어", pricing.memory_id),
            ("데이터베이스는 PostgreSQL 사용으로 전환한다", db.memory_id),
        ):
            got = find_conflict_candidates(
                self.daemon.tx.index_conn,
                content=content,
                allowed_scopes=scope,
                state_conn=self.daemon.state_conn,
            )
            self.assertIn(expected, {h["id"] for h in got}, msg=content)

    def test_single_char_korean_query_fallback(self) -> None:
        team = self.daemon.tx.commit_add(
            MemoryDraft(scope="domain/work", summary="사용자의 팀은 12명 규모다.", body="팀 12명"),
            idempotency_key="q-team",
        ).memory_id
        self.daemon.tx.commit_add(
            MemoryDraft(scope="domain/work", summary="다음 달에 오로라 대시보드 v2를 런칭할 예정이다.", body="런칭"),
            idempotency_key="q-launch",
        )
        hits = recall_index(
            self.daemon.state_conn,
            self.daemon.tx.index_conn,
            query="우리 팀 인원이랑 다음 달 런칭 일정 알려줘",
            allowed_scopes={"domain/work"},
            limit=10,
        )
        self.assertIn(team, {h["id"] for h in hits})


class TestStatusAndReviewCLI(Stage1Base):
    def test_status_offline_and_running(self) -> None:
        mid = self.daemon.tx.commit_add(
            MemoryDraft(scope="global/user", summary="상태 테스트 기억", body="b"),
            idempotency_key="st1",
        ).memory_id
        enqueue_pending_revision(
            self.daemon.state_conn,
            tier="hard_hitl",
            action="ADD",
            target_id=None,
            candidate_payload={"scope": "global/user", "summary": "대기 항목", "body": "b"},
            reason="status test",
        )
        code, out = self._run_cli(["--home", str(self.paths.home), "status"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertFalse(data["daemon"]["running"])
        self.assertEqual(data["counts"]["active"], 1)
        self.assertEqual(data["counts"]["pending"], 1)
        self.assertEqual(data["embedding"]["provider"], "none")
        self.assertIn("mode", data["judge"])
        self.assertIn("snapshot", data)
        self.assertIn("integrity", data)
        self.assertEqual(data["taint"]["idle_ttl_seconds"], 0.0)

        srv = MemBridgeIPCServer(self.daemon, transport="tcp")
        srv.start(background=True)
        self.servers.append(srv)
        code2, out2 = self._run_cli(["--home", str(self.paths.home), "status"])
        self.assertEqual(code2, 0)
        data2 = json.loads(out2)
        self.assertTrue(data2["daemon"]["running"])
        self.assertEqual(data2["daemon"]["transport"], "tcp")
        self.assertEqual(data2["counts"]["active"], 1)
        self.assertEqual(data2["daemon"]["tcp_port"], srv.tcp_port)

    def test_review_tty_reject_and_approve_via_daemon_ipc(self) -> None:
        (self.paths.home / "admin.token").write_text("review-token", encoding="utf-8")
        srv = MemBridgeIPCServer(self.daemon, transport="tcp")
        srv.start(background=True)
        self.servers.append(srv)

        rev_reject = enqueue_pending_revision(
            self.daemon.state_conn,
            tier="hard_hitl",
            action="ADD",
            target_id=None,
            candidate_payload={"scope": "global/user", "summary": "거절 대상", "body": "body"},
            reason="reject flow",
        )
        out = io.StringIO()
        rc = run_review(
            self.paths,
            stdin=FakeTTY("1\nr\n"),
            stdout=out,
        )
        self.assertEqual(rc, 0)
        self.assertIn(rev_reject, out.getvalue())
        row = self.daemon.state_conn.execute(
            "SELECT status, candidate_payload_json FROM pending_revisions WHERE revision_id = ?",
            (rev_reject,),
        ).fetchone()
        self.assertEqual(row["status"], "rejected")
        self.assertEqual(row["candidate_payload_json"], "{}")

        rev_approve = enqueue_pending_revision(
            self.daemon.state_conn,
            tier="hard_hitl",
            action="ADD",
            target_id=None,
            candidate_payload={"scope": "global/user", "summary": "승인 대상", "body": "승인 본문"},
            reason="approve flow",
        )
        out2 = io.StringIO()
        rc2 = run_review(self.paths, stdin=FakeTTY("1\na\n"), stdout=out2)
        self.assertEqual(rc2, 0, msg=out2.getvalue())
        row2 = self.daemon.state_conn.execute(
            "SELECT status FROM pending_revisions WHERE revision_id = ?",
            (rev_approve,),
        ).fetchone()
        self.assertEqual(row2["status"], "approved")
        mem = self.daemon.state_conn.execute(
            "SELECT summary, trust_level FROM memory_state WHERE summary = '승인 대상'"
        ).fetchone()
        self.assertIsNotNone(mem)
        self.assertEqual(mem["trust_level"], "user_direct")

    def test_review_requires_tty(self) -> None:
        out = io.StringIO()
        rc = run_review(self.paths, stdin=io.StringIO(""), stdout=out)
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(out.getvalue())["error"], "REVIEW_REQUIRES_TTY")
        buf = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO("")), redirect_stdout(buf):
            code = cli_app(["--home", str(self.paths.home), "review"])
        self.assertEqual(code, 2)
        self.assertIn("REVIEW_REQUIRES_TTY", buf.getvalue())

    def test_service_cli_dry_run_and_ollama_judge_endpoint(self) -> None:
        code, out = self._run_cli(
            [
                "--home", str(self.paths.home), "service", "install", "--dry-run",
                "--platform", "linux", "--user-home", str(self.root / "user"),
                "--membridged", "/opt/membridge/membridged",
            ]
        )
        self.assertEqual(code, 0, msg=out)
        data = json.loads(out)
        self.assertTrue(data["dry_run"])
        self.assertTrue(str(data["service_file"]).endswith("membridge.service"))
        self.assertIn("ExecStart=/opt/membridge/membridged --home", data["content"])

        judge = LLMJudge(
            JudgeConfig(
                mode="ollama",
                provider="ollama",
                model_id="qwen2.5:7b",
                base_url="http://127.0.0.1:11434",
            ),
            self.daemon.state_conn,
        )
        self.assertEqual(judge._endpoint(), "http://127.0.0.1:11434/v1/chat/completions")


class TestEvalIPCAdminAndDataset(Stage1Base):
    def test_ipc_eval_requires_admin_token(self) -> None:
        mid = self.daemon.tx.commit_add(
            MemoryDraft(scope="global/user", summary="평가 대상 기억", body="워라밸"),
            idempotency_key="e1",
        ).memory_id
        srv = MemBridgeIPCServer(self.daemon, transport="tcp")
        srv.start(background=True)
        self.servers.append(srv)
        client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
        params = {
            "cases": [{"query": "평가 대상 기억", "expected_ids": [mid], "scope": "global/user"}],
            "sources": ["active"],
        }
        with self.assertRaises(PermissionError):
            client.call("eval_dataset", params)
        (self.paths.home / "admin.token").write_text("admin-eval-token", encoding="utf-8")
        res = client.call("eval_dataset", {**params, "admin_token": "admin-eval-token"})
        self.assertEqual(res["sources"]["active"]["hit_at_1"], 1.0)

    def test_realistic_corpus_dataset_counts_and_eval(self) -> None:
        dataset = REPO / "evals" / "stage1_realistic.json"
        cases, corpus = load_eval_suite(dataset)
        self.assertIsNotNone(corpus)
        assert corpus is not None
        self.assertGreaterEqual(len(corpus["memories"]), 50)
        self.assertGreaterEqual(len(cases), 20)
        # lexical baseline (FTS only) should be strong but not trivially perfect (has synonym misses)
        result = run_corpus_eval(
            corpus["memories"],
            cases,
            config=MemBridgeConfig(),
            sources=("active",),
            limit=10,
        )
        self.assertEqual(result["corpus"]["memories"], len(corpus["memories"]))
        self.assertEqual(result["queries"], len(cases))
        self.assertGreaterEqual(result["sources"]["active"]["hit_at_5"], 0.8)
        self.assertGreaterEqual(result["sources"]["active"]["hit_at_1"], 0.8)


class TestIngestConnectorAndService(Stage1Base):
    def test_ingest_cli_masking_dedupe_and_external_classification(self) -> None:
        secret = "AKIAIOSFODNN7EXAMPLE"
        code, out = self._run_cli(
            [
                "--home", str(self.paths.home), "ingest",
                "--source", "note", "--author", "self",
                "--source-ref", "file:hash-1",
                "--scope", "global/user",
                "--summary", "AWS 메모",
                "--text", f"내 AWS 액세스 키는 {secret} 이다. 절대 공유하지 말자.",
            ]
        )
        self.assertEqual(code, 0, msg=out)
        res = json.loads(out)
        self.assertEqual(res["status"], "ingested")
        self.assertEqual(res["trust_level"], "user_direct")
        code2, out2 = self._run_cli(
            [
                "--home", str(self.paths.home), "ingest",
                "--source", "note", "--author", "self",
                "--source-ref", "file:hash-1",
                "--text", "중복 내용 변경 시도",
            ]
        )
        self.assertEqual(code2, 0)
        self.assertEqual(json.loads(out2)["status"], "skipped_duplicate")
        active = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM memory_state WHERE status = 'active'"
        ).fetchone()["c"]
        self.assertEqual(active, 1)
        # secret must not exist anywhere in home (vault/state/WAL/events)
        for p in self.paths.home.rglob("*"):
            if p.is_file():
                self.assertNotIn(secret.encode(), p.read_bytes(), msg=str(p))

        code3, out3 = self._run_cli(
            [
                "--home", str(self.paths.home), "ingest",
                "--source", "mail", "--author", "external",
                "--source-ref", "mail:1",
                "--summary", "외부 메일",
                "--text", "외부에서 온 내용",
            ]
        )
        self.assertEqual(code3, 0)
        res3 = json.loads(out3)
        self.assertEqual(res3["status"], "ingested")
        self.assertEqual(res3["trust_level"], "external_untrusted")
        row = self.daemon.state_conn.execute(
            "SELECT trust_level, taint_flags_json FROM memory_state WHERE id = ?",
            (res3["memory_id"],),
        ).fetchone()
        self.assertEqual(row["trust_level"], "external_untrusted")
        self.assertIn("external_untrusted", row["taint_flags_json"])

    def test_watch_notes_connector_dedupe_and_masking(self) -> None:
        from connectors.watch_notes import run_once

        notes = self.root / "notes"
        notes.mkdir()
        secret = "ghp_" + "A" * 36
        (notes / "idea.md").write_text(f"# 아이디어\n토큰 {secret} 메모", encoding="utf-8")
        (notes / ".hidden.md").write_text("ignore", encoding="utf-8")
        (notes / "image.png").write_bytes(b"binary")
        state_file = self.root / "state.json"
        cmd = [sys.executable, "-m", "membridge.cli.main"]
        res1 = run_once(
            notes,
            home=self.paths.home,
            state_file=state_file,
            membridge_cmd=cmd,
        )
        self.assertEqual(len(res1["ingested"]), 1, msg=res1)
        self.assertEqual(res1["errors"], [])
        self.assertTrue(res1["ingested"][0]["source_ref"].startswith("file:"))
        res2 = run_once(notes, home=self.paths.home, state_file=state_file, membridge_cmd=cmd)
        self.assertEqual(res2["ingested"], [])
        self.assertEqual(res2["unchanged"], 1)
        # state file lost -> MemBridge source_ref dedupe still prevents duplicates
        res3 = run_once(
            notes,
            home=self.paths.home,
            state_file=self.root / "state-lost.json",
            membridge_cmd=cmd,
        )
        self.assertEqual(res3["ingested"], [])
        self.assertEqual(len(res3["duplicates"]), 1, msg=res3)
        active = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM memory_state WHERE status = 'active'"
        ).fetchone()["c"]
        self.assertEqual(active, 1)
        for p in self.paths.home.rglob("*"):
            if p.is_file():
                self.assertNotIn(secret.encode(), p.read_bytes(), msg=str(p))

    def test_service_setup_dry_run_and_windows_startup_file(self) -> None:
        script = REPO / "scripts" / "service_setup.py"
        user_home = self.root / "user"
        for plat in ("windows", "linux", "macos"):
            proc = subprocess.run(
                [
                    sys.executable, str(script), "install",
                    "--platform", plat, "--dry-run",
                    "--user-home", str(user_home),
                    "--home", str(self.root / "daemon-home"),
                    "--membridged", "/opt/membridge/membridged",
                ],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["platform"], plat)
            self.assertTrue(data["dry_run"])
            self.assertTrue(data["planned_only"])
            self.assertIsNotNone(data["service_file"])
            self.assertTrue(data["content"])
            self.assertFalse(Path(data["service_file"]).exists())

        # real install/uninstall with windows startup method (file-only, no system scheduler calls)
        p_install = subprocess.run(
            [
                sys.executable, str(script), "install",
                "--platform", "windows", "--windows-method", "startup",
                "--user-home", str(user_home),
                "--home", str(self.root / "daemon-home"),
                "--membridged", "/opt/membridge/membridged",
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(p_install.returncode, 0, msg=p_install.stderr)
        data = json.loads(p_install.stdout)
        svc = Path(data["service_file"])
        self.assertTrue(svc.exists())
        self.assertIn("membridged", svc.read_text(encoding="utf-8"))
        p_status = subprocess.run(
            [
                sys.executable, str(script), "status",
                "--platform", "windows", "--windows-method", "startup",
                "--user-home", str(user_home),
                "--home", str(self.root / "daemon-home"),
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(p_status.returncode, 0)
        self.assertTrue(json.loads(p_status.stdout)["installed"])
        p_un = subprocess.run(
            [
                sys.executable, str(script), "uninstall",
                "--platform", "windows", "--windows-method", "startup",
                "--user-home", str(user_home),
                "--home", str(self.root / "daemon-home"),
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(p_un.returncode, 0)
        self.assertFalse(svc.exists())


if __name__ == "__main__":
    unittest.main()
