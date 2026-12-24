from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from membridge.cli.main import app as cli_app
from membridge.config import MemBridgePaths, load_config
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.models import MemoryDraft
from membridge.security.gate import approve_pending_revision
from membridge.storage.recovery import rebuild_state_from_vault_and_events
from membridge.synthesis import collect_synthesis_sources

SCOPE = "project/A"

DECISIONS = [
    (
        "DB는 PostgreSQL 16 + pgvector로 결정",
        {
            "chosen": "PostgreSQL 16 + pgvector",
            "rationale": "보안 경계를 지키면서 pgvector로 검색을 처리한다",
            "alternatives": [{"option": "MySQL", "why_not": "보안 감사와 벡터 검색이 약함"}],
            "revisit_if": ["비용이 오르면 재검토"],
        },
    ),
    (
        "캐시는 Redis 7로 결정",
        {
            "chosen": "Redis 7",
            "rationale": "보안 경계 안에서 세션 캐시를 처리한다",
            "alternatives": [{"option": "Memcached", "why_not": "보안 정책이 약함"}],
            "revisit_if": ["비용이 오르면 재검토"],
        },
    ),
    (
        "배포는 blue-green으로 결정",
        {
            "chosen": "blue-green",
            "rationale": "보안 경계를 유지하고 즉시 롤백을 위해 블루그린 배포를 쓴다",
            "alternatives": [{"option": "canary", "why_not": "보안 트래픽 분할 인프라 부족"}],
            "revisit_if": ["비용이 오르면 재검토"],
        },
    ),
]


class _Base(unittest.TestCase):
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

    def _seed(self, decisions=DECISIONS, scope: str = SCOPE, **draft_kw) -> list[str]:
        ids: list[str] = []
        for i, (summary, dec) in enumerate(decisions):
            res = self.daemon.tx.commit_add(
                MemoryDraft(
                    scope=scope,
                    summary=summary,
                    body=f"본문 {summary}",
                    kind="decision",
                    decision=dec,
                    **draft_kw,
                ),
                idempotency_key=f"seed-{scope}-{i}",
            )
            ids.append(res.memory_id)
        return ids


class TestHeuristicSynthesis(_Base):
    def test_preview_sources_criteria_and_eligibility(self) -> None:
        ids = self._seed()
        # external_untrusted, tainted, 사전/사전 외 종류는 소스에서 제외되어야 한다
        self.daemon.tx.commit_add(
            MemoryDraft(
                scope=SCOPE,
                summary="외부 제안 결정",
                body="본문",
                kind="decision",
                trust_level="external_untrusted",
                decision={"chosen": "외부", "rationale": "보안 경계 비용"},
            ),
            idempotency_key="ext-seed",
        )
        self.daemon.tx.commit_add(
            MemoryDraft(
                scope=SCOPE,
                summary="오염된 결정",
                body="본문",
                kind="decision",
                taint_flags=["prompt_injection"],
                decision={"chosen": "오염", "rationale": "보안 경계 비용"},
            ),
            idempotency_key="taint-seed",
        )

        res = self.daemon.synthesize(SCOPE, dry_run=True)
        self.assertEqual(res["status"], "preview")
        self.assertEqual(res["synthesizer"], "heuristic")
        self.assertEqual(res["source_count"], 3)
        self.assertEqual({s["id"] for s in res["sources"]}, set(ids))
        candidate = res["candidate"]
        self.assertTrue(candidate["summary"].startswith("판단 기준 패턴"))
        self.assertIn("보안", candidate["criteria"])
        self.assertIn("비용", candidate["criteria"])
        for mid in ids:
            self.assertIn(mid, candidate["body"])

    def test_not_enough_sources_and_no_pattern(self) -> None:
        one = self._seed(DECISIONS[:1])
        res = self.daemon.synthesize(SCOPE)
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "NOT_ENOUGH_SOURCES")
        self.assertEqual(res["source_count"], 1)

        # 반복 기준어가 전혀 없는 결정 2건 → NO_PATTERN
        scope2 = "project/B"
        self.daemon.tx.commit_add(
            MemoryDraft(
                scope=scope2, summary="알파", body="x", kind="decision",
                decision={"chosen": "알파선택", "rationale": "고유한문장하나"},
            ),
            idempotency_key="b1",
        )
        self.daemon.tx.commit_add(
            MemoryDraft(
                scope=scope2, summary="베타", body="x", kind="decision",
                decision={"chosen": "베타선택", "rationale": "완전히다른말둘"},
            ),
            idempotency_key="b2",
        )
        res2 = self.daemon.synthesize(scope2)
        self.assertEqual(res2["status"], "skipped")
        self.assertIn(res2["reason"], ("NO_PATTERN",))
        self.assertEqual(self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM pending_revisions").fetchone()["c"], 0)
        self.assertEqual(len(one), 1)


class TestSynthesisApprovalAndLifecycle(_Base):
    def test_queue_approve_commits_with_traceability_and_profile(self) -> None:
        ids = self._seed()
        queued = self.daemon.synthesize(SCOPE)
        self.assertEqual(queued["status"], "queued_for_approval")
        self.assertEqual(queued["tier"], "batch_digest")
        rev_id = queued["revision_id"]
        prow = self.daemon.state_conn.execute(
            "SELECT tier, action, status FROM pending_revisions WHERE revision_id = ?", (rev_id,)
        ).fetchone()
        self.assertEqual((prow["tier"], prow["action"], prow["status"]), ("batch_digest", "ADD", "pending"))

        approved = approve_pending_revision(
            self.daemon.tx, revision_id=rev_id, allowed_scopes={SCOPE, "global/user"}
        )
        self.assertEqual(approved["status"], "approved")
        syn_id = approved["memory_id"]
        self.assertTrue(syn_id.startswith("syn_"))
        row = self.daemon.state_conn.execute(
            "SELECT kind, type, summary, trust_level FROM memory_state WHERE id = ?", (syn_id,)
        ).fetchone()
        self.assertEqual(row["kind"], "synthesis")
        self.assertIsNone(row["type"])
        self.assertEqual(row["trust_level"], "user_direct")
        self.assertEqual(row["summary"], queued["candidate"]["summary"])

        src_rows = self.daemon.state_conn.execute(
            "SELECT source_id, source_hash_at_build FROM synthesis_sources WHERE synthesis_id = ?",
            (syn_id,),
        ).fetchall()
        self.assertEqual(len(src_rows), 3)
        src_hashes = {
            str(r["id"]): str(r["content_hash"])
            for r in self.daemon.state_conn.execute(
                "SELECT id, content_hash FROM memory_state WHERE kind = 'decision'"
            ).fetchall()
        }
        for r in src_rows:
            self.assertEqual(str(r["source_hash_at_build"]), src_hashes[str(r["source_id"])])
        edges = self.daemon.state_conn.execute(
            "SELECT target_id, relation FROM memory_edges WHERE source_id = ?", (syn_id,)
        ).fetchall()
        self.assertEqual({(str(e["target_id"]), str(e["relation"])) for e in edges},
                         {(mid, "derived_from") for mid in ids})

        # vault frontmatter에 소스와 해시가 남는다
        from membridge.storage.vault import parse_vault_markdown

        vpath = self.paths.vault_dir / str(row["source_path"]) if "source_path" in row.keys() else None
        vrow = self.daemon.state_conn.execute(
            "SELECT source_path FROM memory_state WHERE id = ?", (syn_id,)
        ).fetchone()
        meta, _ = parse_vault_markdown(self.paths.vault_dir / str(vrow["source_path"]))
        self.assertEqual(len(meta["synthesis_sources"]), 3)
        self.assertEqual({s["source_id"] for s in meta["synthesis_sources"]}, set(ids))

        # 프로필에 합성 섹션이 반영된다
        self.daemon.refresh_profiles([SCOPE])
        prof_path = next(self.daemon.paths.profiles_dir.rglob("CORE_PROFILE.md"))
        text = prof_path.read_text(encoding="utf-8")
        self.assertIn("## Judgment Criteria (synthesis)", text)
        self.assertIn(queued["candidate"]["summary"], text)

        # 같은 소스 집합이면 재합성 스킵(UP_TO_DATE)
        again = self.daemon.synthesize(SCOPE)
        self.assertEqual(again["status"], "skipped")
        self.assertEqual(again["reason"], "UP_TO_DATE")
        self.assertEqual(again["synthesis_id"], syn_id)

    def test_source_change_before_approval_expires_revision(self) -> None:
        ids = self._seed()
        queued = self.daemon.synthesize(SCOPE)
        rev_id = queued["revision_id"]
        # 승인 전에 소스 결정 하나를 revise → 기존 해시가 사라져 승인 시 STALE_REVISION
        old_source = self.daemon.state_conn.execute(
            "SELECT logical_id, scope FROM memory_state WHERE id = ?", (ids[0],)
        ).fetchone()
        self.daemon.tx.revise_memory(
            request_id="rev-src-1",
            target_id=ids[0],
            new_summary="DB는 PostgreSQL 17로 개정",
            new_body="본문 개정",
            reason="버전 갱신",
            allowed_scopes={SCOPE, "global/user"},
        )
        res = approve_pending_revision(
            self.daemon.tx, revision_id=rev_id, allowed_scopes={SCOPE, "global/user"}
        )
        self.assertEqual(res["status"], "STALE_REVISION")
        prow = self.daemon.state_conn.execute(
            "SELECT status FROM pending_revisions WHERE revision_id = ?", (rev_id,)
        ).fetchone()
        self.assertEqual(prow["status"], "expired")

    def test_commit_validation_errors(self) -> None:
        ids = self._seed()
        hash_row = self.daemon.state_conn.execute(
            "SELECT content_hash FROM memory_state WHERE id = ?", (ids[0],)
        ).fetchone()
        with self.assertRaises(ValueError):
            self.daemon.tx.commit_add(
                MemoryDraft(scope=SCOPE, summary="소스 없는 합성", body="x", kind="synthesis"),
                idempotency_key="bad-syn-1",
            )
        with self.assertRaises(ValueError) as ctx:
            self.daemon.tx.commit_add(
                MemoryDraft(
                    scope=SCOPE, summary="해시 불일치 합성", body="x", kind="synthesis",
                    synthesis_sources=[{"source_id": ids[0], "source_hash": "deadbeef"}],
                ),
                idempotency_key="bad-syn-2",
            )
        self.assertIn("SYNTHESIS_SOURCE_STALE", str(ctx.exception))
        with self.assertRaises(ValueError):
            self.daemon.tx.commit_add(
                MemoryDraft(
                    scope=SCOPE, summary="원자에 소스", body="x",
                    synthesis_sources=[{"source_id": ids[0], "source_hash": str(hash_row["content_hash"])}],
                ),
                idempotency_key="bad-syn-3",
            )
        # 합성을 합성 소스로 쓰는 것은 거부
        first = approve_pending_revision(
            self.daemon.tx,
            revision_id=self.daemon.synthesize(SCOPE)["revision_id"],
            allowed_scopes={SCOPE, "global/user"},
        )["memory_id"]
        first_hash = self.daemon.state_conn.execute(
            "SELECT content_hash FROM memory_state WHERE id = ?", (first,)
        ).fetchone()["content_hash"]
        with self.assertRaises(ValueError) as ctx2:
            self.daemon.tx.commit_add(
                MemoryDraft(
                    scope=SCOPE, summary="합성의 합성", body="x", kind="synthesis",
                    synthesis_sources=[{"source_id": first, "source_hash": str(first_hash)}],
                ),
                idempotency_key="bad-syn-4",
            )
        self.assertIn("SYNTHESIS_SOURCE_INVALID", str(ctx2.exception))

    def test_source_revision_purge_marks_synthesis_stale_and_updates_profile(self) -> None:
        ids = self._seed()
        queued = self.daemon.synthesize(SCOPE)
        syn_id = approve_pending_revision(
            self.daemon.tx, revision_id=queued["revision_id"], allowed_scopes={SCOPE, "global/user"}
        )["memory_id"]
        self.daemon.refresh_profiles([SCOPE])

        self.daemon.tx.revise_memory(
            request_id="rev-src-stale",
            target_id=ids[0],
            new_summary="DB는 PostgreSQL 17로 개정",
            new_body="본문 개정",
            reason="갱신",
            allowed_scopes={SCOPE, "global/user"},
        )
        syn_row = self.daemon.state_conn.execute(
            "SELECT is_stale FROM memory_state WHERE id = ?", (syn_id,)
        ).fetchone()
        self.assertEqual(int(syn_row["is_stale"]), 1)
        stale_flags = self.daemon.state_conn.execute(
            "SELECT is_stale FROM synthesis_sources WHERE synthesis_id = ? AND source_id = ?",
            (syn_id, ids[0]),
        ).fetchone()
        self.assertEqual(int(stale_flags["is_stale"]), 1)

        self.daemon.refresh_profiles([SCOPE])
        text = next(self.daemon.paths.profiles_dir.rglob("CORE_PROFILE.md")).read_text(encoding="utf-8")
        self.assertIn("(stale)", text)

        # 소스 purge → 링크(row)는 삭제, 합성은 stale 유지
        self.daemon.tx.purge_memory(ids[1])
        left = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM synthesis_sources WHERE synthesis_id = ?", (syn_id,)
        ).fetchone()["c"]
        self.assertEqual(left, 2)
        syn_row2 = self.daemon.state_conn.execute(
            "SELECT is_stale FROM memory_state WHERE id = ?", (syn_id,)
        ).fetchone()
        self.assertEqual(int(syn_row2["is_stale"]), 1)

    def test_rebuild_from_vault_restores_synthesis_sources(self) -> None:
        ids = self._seed()
        queued = self.daemon.synthesize(SCOPE)
        syn_id = approve_pending_revision(
            self.daemon.tx, revision_id=queued["revision_id"], allowed_scopes={SCOPE, "global/user"}
        )["memory_id"]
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
        rep = rebuild_state_from_vault_and_events(self.paths)
        self.assertEqual(rep["status"], "rebuilt")
        self.daemon = MemBridgeDaemon(self.paths)
        row = self.daemon.state_conn.execute(
            "SELECT kind, is_stale FROM memory_state WHERE id = ?", (syn_id,)
        ).fetchone()
        self.assertEqual(row["kind"], "synthesis")
        srcs = self.daemon.state_conn.execute(
            "SELECT source_id FROM synthesis_sources WHERE synthesis_id = ?", (syn_id,)
        ).fetchall()
        self.assertEqual({str(r["source_id"]) for r in srcs}, set(ids))
        edges = self.daemon.state_conn.execute(
            "SELECT COUNT(*) AS c FROM memory_edges WHERE source_id = ? AND relation = 'derived_from'",
            (syn_id,),
        ).fetchone()["c"]
        self.assertEqual(edges, 3)


class _MockSynthServer:
    def __init__(self, responses: list[tuple[int, dict]]) -> None:
        self.responses = responses
        self.calls: list[dict] = []
        self._i = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode("utf-8")
                outer.calls.append(json.loads(raw))
                code, payload = outer.responses[min(outer._i, len(outer.responses) - 1)]
                outer._i += 1
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        return False

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/v1"


class TestLLMSynthesis(_Base):
    def _llm_daemon(self, base_url: str, *, max_retries: int = 0, limit: int = 100000):
        self.daemon.close()
        cfg = load_config(home=self.paths.home)
        cfg.judge.mode = "openai_compatible"
        cfg.judge.provider = "openai_compatible"
        cfg.judge.base_url = base_url
        cfg.judge.model_id = "mock-synth"
        cfg.judge.max_retries = max_retries
        cfg.judge.timeout_seconds = 3
        cfg.judge.daily_token_limit = limit
        cfg.judge.api_key_env = ""
        self.daemon = MemBridgeDaemon(self.paths, config=cfg)
        return self.daemon

    def test_llm_synthesis_success_payload_and_parse(self) -> None:
        self._seed()
        content = json.dumps(
            {
                "summary": "보안 경계와 비용을 최우선으로 판단한다",
                "body": "- [dec_x] 보안 경계 우선\n- 비용 기준 고정",
                "criteria": ["보안 경계", "비용"],
            },
            ensure_ascii=False,
        )
        with _MockSynthServer(
            [(200, {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 31}})]
        ) as srv:
            daemon = self._llm_daemon(srv.base_url)
            res = daemon.synthesize(SCOPE, dry_run=True)
            self.assertEqual(res["status"], "preview")
            self.assertEqual(res["synthesizer"], "llm")
            self.assertEqual(res["candidate"]["criteria"], ["보안 경계", "비용"])
            self.assertEqual(res["source_count"], 3)
            self.assertEqual(len(srv.calls), 1)
            payload = json.loads(srv.calls[0]["messages"][1]["content"])
            self.assertEqual(payload["scope"], SCOPE)
            self.assertEqual({d["id"] for d in payload["decisions"]},
                             {s["id"] for s in collect_synthesis_sources(daemon.state_conn, SCOPE)})

    def test_llm_failure_defers_without_heuristic_fallback(self) -> None:
        self._seed()
        with _MockSynthServer([(500, {"error": "down"})]) as srv:
            daemon = self._llm_daemon(srv.base_url)
            res = daemon.synthesize(SCOPE)
            self.assertEqual(res["status"], "deferred")
            self.assertTrue(res["reason"].startswith("SYNTHESIS_CALL_FAILED"))
            self.assertNotIn("candidate", res)
            self.assertEqual(self.daemon.state_conn.execute(
                "SELECT COUNT(*) AS c FROM memory_state WHERE kind = 'synthesis'").fetchone()["c"], 0)
            self.assertEqual(self.daemon.state_conn.execute(
                "SELECT COUNT(*) AS c FROM pending_revisions").fetchone()["c"], 0)

    def test_llm_invalid_output_and_budget_exhausted_defer(self) -> None:
        self._seed()
        with _MockSynthServer(
            [(200, {"choices": [{"message": {"content": "not json"}}], "usage": {"total_tokens": 9}})]
        ) as srv:
            daemon = self._llm_daemon(srv.base_url, limit=1000)
            res = daemon.synthesize(SCOPE)
            self.assertEqual(res["status"], "deferred")
            self.assertTrue(res["reason"].startswith("SYNTHESIS_PARSE_FAILED"))

            # 예산 소진 → 서버 호출 없이 deferred
            calls_before = len(srv.calls)
            daemon.state_conn.execute(
                "INSERT INTO daemon_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("judge_tokens:" + __import__("time").strftime("%Y-%m-%d"), "999999"),
            )
            res2 = daemon.synthesize(SCOPE)
            self.assertEqual(res2["status"], "deferred")
            self.assertEqual(res2["reason"], "JUDGE_BUDGET_EXCEEDED")
            self.assertEqual(len(srv.calls), calls_before)


class TestSynthesisCliAndIpc(_Base):
    def _write_token(self, token: str = "tok-123") -> None:
        (self.home_path / "admin.token").write_text(token, encoding="utf-8")

    @property
    def home_path(self) -> Path:
        return self.paths.home

    def test_cli_synthesize_requires_token_previews_queues_and_approves(self) -> None:
        self._seed()
        self._write_token()
        # 토큰 없으면 거절
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_app(["--home", str(self.home_path), "synthesize", "--scope", SCOPE, "--dry-run"])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(buf.getvalue())["error"], "APPROVE_TOKEN_REQUIRED")

        # 데몬을 내리고 오프라인 CLI 경로로 실행
        self.daemon.close()

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_app([
                "--home", str(self.home_path), "--approve-token", "tok-123",
                "synthesize", "--scope", SCOPE, "--dry-run",
            ])
        self.assertEqual(rc, 0)
        preview = json.loads(buf.getvalue())
        self.assertEqual(preview["status"], "preview")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_app([
                "--home", str(self.home_path), "--approve-token", "tok-123",
                "synthesize", "--scope", SCOPE,
            ])
        self.assertEqual(rc, 0)
        queued = json.loads(buf.getvalue())
        self.assertEqual(queued["status"], "queued_for_approval")
        rev_id = queued["revision_id"]

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_app([
                "--home", str(self.home_path), "--approve-token", "tok-123",
                "approve", rev_id, "--scope", SCOPE,
            ])
        self.assertEqual(rc, 0)
        approved = json.loads(buf.getvalue())
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["action"], "ADD")
        self.assertIn("rendered_profiles", approved)

        self.daemon = MemBridgeDaemon(self.paths)
        row = self.daemon.state_conn.execute(
            "SELECT kind, summary FROM memory_state WHERE id = ?", (approved["memory_id"],)
        ).fetchone()
        self.assertEqual(row["kind"], "synthesis")
        text = next(self.daemon.paths.profiles_dir.rglob("CORE_PROFILE.md")).read_text(encoding="utf-8")
        self.assertIn("## Judgment Criteria (synthesis)", text)
        self.assertIn(str(row["summary"]), text)

    def test_ipc_admin_synthesize_requires_token(self) -> None:
        self._seed()
        self._write_token()
        server = MemBridgeIPCServer(self.daemon, transport="tcp")
        server.start(background=True)
        try:
            client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
            with self.assertRaises(PermissionError):
                client.call("admin_synthesize", {"scope": SCOPE, "dry_run": True}, timeout=5.0)
            res = client.call(
                "admin_synthesize",
                {"admin_token": "tok-123", "scope": SCOPE, "dry_run": True},
                timeout=5.0,
            )
            self.assertEqual(res["status"], "preview")
            self.assertEqual(res["synthesizer"], "heuristic")
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
