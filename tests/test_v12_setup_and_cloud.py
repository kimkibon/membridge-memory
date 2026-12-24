from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from membridge.cli.main import app as cli_app
from membridge.config import (
    EmbeddingConfig,
    JudgeConfig,
    MemBridgePaths,
    load_config,
)
from membridge.daemon.llm_judge import create_llm_judge
from membridge.retrieval.embeddings import create_embedding_provider
from membridge.setup_wizard import run_setup
from membridge.storage.state_db import connect_state_db


class _CloudMockHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        try:
            body = json.loads(raw)
        except Exception:
            body = {}
        self.server.requests.append(  # type: ignore[attr-defined]
            {
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            }
        )
        dim = self.server.dim  # type: ignore[attr-defined]
        if self.path.endswith("/embeddings"):
            payload = {"data": [{"embedding": [0.1] * dim}]}
        elif self.path.endswith(":embedContent"):
            payload = {"embedding": {"values": [0.2] * dim}}
        elif self.path.endswith("/chat/completions"):
            content = json.dumps(
                {
                    "candidates": [
                        {
                            "action": "ADD",
                            "summary": "클라우드 Judge 테스트 기억",
                            "body": "클라우드 Judge 테스트 기억 본문",
                            "kind": "atom",
                            "confidence": 0.9,
                            "importance": 0.6,
                        }
                    ]
                },
                ensure_ascii=False,
            )
            payload = {
                "choices": [{"message": {"content": content}}],
                "usage": {"total_tokens": 42},
            }
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TestV12SetupWizard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _cli(self, *args: str) -> tuple[int, dict | None, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_app(["--home", str(self.home), *args])
        text = buf.getvalue()
        try:
            data = json.loads(text)
        except Exception:
            data = None
        return rc, data, text

    def test_setup_none_heuristic_dry_run_write_and_force_backup(self) -> None:
        rc, data, _ = self._cli("setup", "--embedding", "none", "--judge", "heuristic", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "dry_run")
        self.assertIn("embedding:", data["config_preview"])
        self.assertFalse((self.home / "config.yaml").exists())

        rc, data, _ = self._cli("setup", "--embedding", "none", "--judge", "heuristic")
        self.assertEqual(rc, 0, msg=data)
        self.assertEqual(data["status"], "configured")
        cfg = load_config(home=self.home)
        self.assertEqual(cfg.embedding.provider, "none")
        self.assertEqual(cfg.judge.mode, "heuristic")
        self.assertEqual(cfg.taint.idle_ttl_seconds, 0.0)
        for sub in ("vault", "wal", "profiles", "run"):
            self.assertTrue((self.home / sub).is_dir())
        self.assertTrue(any(w["code"] == "EMBEDDING_DISABLED" for w in data["warnings"]))

        rc, err, _ = self._cli("setup", "--embedding", "ollama", "--judge", "host")
        self.assertEqual(rc, 2)
        self.assertEqual(err["error"], "CONFIG_EXISTS")

        rc, data, _ = self._cli(
            "setup", "--embedding", "ollama", "--judge", "host", "--force"
        )
        self.assertEqual(rc, 0, msg=data)
        self.assertIsNotNone(data["backup_file"])
        self.assertTrue(Path(data["backup_file"]).exists())
        cfg2 = load_config(home=self.home)
        self.assertEqual(cfg2.embedding.provider, "ollama")
        self.assertEqual(cfg2.embedding.model_id, "qwen3-embedding:0.6b")
        self.assertEqual(cfg2.embedding.dim, 1024)
        self.assertEqual(cfg2.judge.mode, "host")
        self.assertTrue(any(w["code"] == "HOST_JUDGE_REQUIRES_AGENT" for w in data["warnings"]))

    def test_setup_cloud_selections_never_store_or_print_key_values(self) -> None:
        fake_key = "sk-test-value-must-not-appear-123456"
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": fake_key}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            rc, data, text = self._cli(
                "setup", "--embedding", "openai", "--judge", "gemini"
            )
        self.assertEqual(rc, 0, msg=text)
        self.assertNotIn(fake_key, text)
        raw_cfg = (self.home / "config.yaml").read_text(encoding="utf-8")
        self.assertNotIn(fake_key, raw_cfg)
        self.assertEqual(data["embedding"]["provider"], "openai")
        self.assertEqual(data["embedding"]["api_key_env"], "OPENAI_API_KEY")
        self.assertEqual(data["embedding"]["base_url"], "https://api.openai.com/v1")
        self.assertEqual(data["embedding"]["dim"], 3072)
        self.assertEqual(data["embedding"]["model_id"], "text-embedding-3-large")
        self.assertEqual(data["judge"]["provider"], "gemini")
        self.assertEqual(data["judge"]["model_id"], "gemini-4-neon")
        self.assertEqual(data["judge"]["api_key_env"], "GEMINI_API_KEY")
        self.assertEqual(data["judge"]["base_url"], "https://generativelanguage.googleapis.com/v1beta/openai")
        codes = {(w["code"], w.get("component")) for w in data["warnings"]}
        self.assertIn(("API_KEY_ENV_NOT_SET", "judge"), codes)

        cfg = load_config(home=self.home)
        self.assertEqual(cfg.embedding.provider, "openai")
        self.assertEqual(cfg.embedding.api_key_env, "OPENAI_API_KEY")
        self.assertEqual(cfg.judge.provider, "gemini")
        self.assertEqual(cfg.judge.api_key_env, "GEMINI_API_KEY")
        self.assertEqual(cfg.judge.model_id, "gemini-4-neon")
        self.assertNotIn(fake_key, json.dumps(data, ensure_ascii=False))

    def test_setup_custom_default_models_override_presets(self) -> None:
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-dummy"}, clear=False):
            rc, data, _ = self._cli(
                "setup",
                "--embedding", "openai",
                "--embedding-model", "text-embedding-3-large",
                "--embedding-dim", "1536",
                "--judge", "gemini",
                "--judge-model", "gemini-4-carbon",
                "--daily-token-limit", "123456",
            )
        self.assertEqual(rc, 0, msg=data)
        cfg = load_config(home=self.home)
        self.assertEqual(cfg.embedding.provider, "openai")
        self.assertEqual(cfg.embedding.model_id, "text-embedding-3-large")
        self.assertEqual(cfg.embedding.dim, 1536)
        self.assertEqual(cfg.judge.provider, "gemini")
        self.assertEqual(cfg.judge.model_id, "gemini-4-carbon")
        self.assertEqual(cfg.judge.daily_token_limit, 123456)

    def test_setup_interactive_defaults_and_invalid_selection(self) -> None:
        answers = iter(["", ""])
        out = io.StringIO()
        rc, data = run_setup(
            self.home,
            interactive=True,
            input_fn=lambda: next(answers),
            out=out,
        )
        self.assertEqual(rc, 0, msg=data)
        self.assertEqual(data["status"], "configured")
        self.assertEqual(data["embedding"]["provider"], "none")
        self.assertEqual(data["judge"]["mode"], "heuristic")
        self.assertIn("1) 임베딩", out.getvalue())
        self.assertIn("2) LLM Judge", out.getvalue())

        rc_err, data_err = run_setup(
            self.home,
            embedding="nope",  # type: ignore[arg-type]
            judge="heuristic",
            force=True,
            interactive=False,
        )
        self.assertEqual(rc_err, 2)
        self.assertEqual(data_err["error"], "INVALID_SETUP")

        rc_none, data_none = run_setup(self.home, interactive=False)
        self.assertEqual(rc_none, 2)
        self.assertEqual(data_none["error"], "SETUP_CHOICES_REQUIRED")

        rc_no_key, data_no_key = run_setup(
            self.home,
            embedding="openai",
            judge="heuristic",
            embedding_api_key_env="",
            force=True,
            interactive=False,
        )
        self.assertEqual(rc_no_key, 2)
        self.assertEqual(data_no_key["error"], "INVALID_SETUP")

    def test_init_token_quiet_omits_token_value(self) -> None:
        rc, data, text = self._cli("init-token", "--quiet")
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "created")
        self.assertNotIn("token", data)
        self.assertEqual(set(data.keys()), {"status", "token_file"})
        actual = (self.home / "admin.token").read_text(encoding="utf-8").strip()
        self.assertTrue(actual)
        self.assertNotIn(actual, text)


class TestV12CloudProviders(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _CloudMockHandler)
        self.server.requests = []  # type: ignore[attr-defined]
        self.server.dim = 4  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.state = connect_state_db(self.home / "state.db")

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.state.close()
        self.tmp.cleanup()

    def _record(self, text: str = "테스트 기억") -> dict:
        return {
            "event_id": "evt_cloud_test",
            "session_id": "sess_cloud",
            "scope": "global/user",
            "role": "user",
            "tainted": False,
            "event_time": int(time.time()),
            "text": text,
        }

    def test_openai_cloud_embeddings_and_judge_endpoints_auth_and_parse(self) -> None:
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-openai-dummy-value"}, clear=False):
            emb_cfg = EmbeddingConfig(
                provider="openai",
                model_id="text-embedding-3-small",
                dim=4,
                base_url=f"{self.base}/v1",
                api_key_env="OPENAI_API_KEY",
                timeout_seconds=5,
            )
            provider = create_embedding_provider(emb_cfg)
            vector = provider.embed("안녕 세상")
            self.assertIsNotNone(vector)
            self.assertEqual(len(vector or b""), 4 * 4)

            judge_cfg = JudgeConfig(
                mode="openai_compatible",
                provider="openai",
                model_id="gpt-4o-mini",
                base_url=f"{self.base}/v1",
                api_key_env="OPENAI_API_KEY",
                timeout_seconds=5,
                daily_token_limit=100000,
                max_retries=0,
            )
            judge = create_llm_judge(judge_cfg, self.state)
            self.assertIsNotNone(judge)
            candidates = judge(self._record())  # type: ignore[misc]
        self.assertEqual(candidates[0].action, "ADD")
        self.assertEqual(candidates[0].summary, "클라우드 Judge 테스트 기억")
        self.assertEqual([r["path"] for r in self.server.requests], ["/v1/embeddings", "/v1/chat/completions"])
        emb_req, judge_req = self.server.requests
        self.assertEqual(emb_req["headers"].get("authorization"), "Bearer sk-openai-dummy-value")
        self.assertEqual(emb_req["body"].get("dimensions"), 4)
        self.assertEqual(judge_req["headers"].get("authorization"), "Bearer sk-openai-dummy-value")
        used = self.state.execute(
            "SELECT value FROM daemon_meta WHERE key LIKE 'judge_tokens:%'"
        ).fetchone()
        self.assertEqual(int(used[0]), 42)

        # default cloud endpoints / env names
        j = create_llm_judge(
            JudgeConfig(mode="openai_compatible", provider="openai", model_id="gpt-4o-mini", base_url=""),
            self.state,
        )
        self.assertEqual(j._endpoint(), "https://api.openai.com/v1/chat/completions")  # type: ignore[union-attr]
        self.assertEqual(j._api_key_env(), "OPENAI_API_KEY")  # type: ignore[union-attr]
        p = create_embedding_provider(
            EmbeddingConfig(provider="openai", model_id="text-embedding-3-small", dim=1536, base_url="http://127.0.0.1:11434")
        )
        self.assertEqual(getattr(p, "base_url", ""), "https://api.openai.com/v1")

    def test_gemini_cloud_embeddings_and_judge_endpoints_auth_and_parse(self) -> None:
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "gem-dummy-value"}, clear=False):
            emb_cfg = EmbeddingConfig(
                provider="gemini",
                model_id="gemini-embedding-001",
                dim=4,
                base_url=f"{self.base}/v1beta",
                api_key_env="GEMINI_API_KEY",
                timeout_seconds=5,
            )
            provider = create_embedding_provider(emb_cfg)
            vector = provider.embed("안녕 세상")
            self.assertIsNotNone(vector)
            self.assertEqual(len(vector or b""), 4 * 4)

            # mode alias gemini must resolve provider/key env in load_config
            (self.home / "config.yaml").write_text(
                "judge:\n  mode: gemini\n  model_id: gemini-2.5-flash\n  base_url: "
                f"\"{self.base}/v1beta/openai\"\n  api_key_env: GEMINI_API_KEY\n"
                "  timeout_seconds: 5\n  max_retries: 0\n",
                encoding="utf-8",
            )
            loaded = load_config(home=self.home)
            self.assertEqual(loaded.judge.provider, "gemini")
            self.assertEqual(loaded.judge.api_key_env, "GEMINI_API_KEY")
            judge = create_llm_judge(loaded.judge, self.state)
            self.assertIsNotNone(judge)
            candidates = judge(self._record())  # type: ignore[misc]
        self.assertEqual(candidates[0].action, "ADD")
        self.assertEqual(
            [r["path"] for r in self.server.requests],
            ["/v1beta/models/gemini-embedding-001:embedContent", "/v1beta/openai/chat/completions"],
        )
        emb_req, judge_req = self.server.requests
        self.assertEqual(emb_req["headers"].get("x-goog-api-key"), "gem-dummy-value")
        self.assertEqual(emb_req["body"].get("outputDimensionality"), 4)
        self.assertEqual(judge_req["headers"].get("authorization"), "Bearer gem-dummy-value")

        # mode alias defaults: config without explicit base_url/provider resolves Google endpoints
        (self.home / "config2.yaml").write_text(
            "judge:\n  mode: gemini\n  model_id: gemini-2.5-flash\n", encoding="utf-8"
        )
        loaded2 = load_config(config_file=self.home / "config2.yaml")
        self.assertEqual(loaded2.judge.provider, "gemini")
        self.assertEqual(loaded2.judge.api_key_env, "GEMINI_API_KEY")
        j = create_llm_judge(loaded2.judge, self.state)
        self.assertEqual(
            j._endpoint(),  # type: ignore[union-attr]
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        )
        self.assertEqual(j._api_key_env(), "GEMINI_API_KEY")  # type: ignore[union-attr]
        p = create_embedding_provider(
            EmbeddingConfig(provider="gemini", model_id="gemini-embedding-001", dim=768, base_url="http://127.0.0.1:11434")
        )
        self.assertEqual(
            getattr(p, "base_url", ""), "https://generativelanguage.googleapis.com/v1beta"
        )


if __name__ == "__main__":
    unittest.main()
