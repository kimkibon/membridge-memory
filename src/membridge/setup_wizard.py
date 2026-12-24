"""First-run setup wizard for MemBridge search/embedding/Judge choices.

All choices are explicit and privacy-preserving:
- FTS-only (no embedding) is the default.
- Local or cloud embeddings can be selected.
- Heuristic/host/local-LLM/cloud-LLM Judge can be selected.
- Cloud credentials are referenced by environment variable NAME only; secret values are never
  prompted for, written to config.yaml, or printed.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Optional, TextIO

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None

DEFAULT_OLLAMA_BASE = "http://127.0.0.1:11434"
DEFAULT_DAILY_TOKEN_LIMIT = 200000

EMBEDDING_PRESETS: dict[str, dict[str, Any]] = {
    "none": {
        "label": "임베딩 사용 안 함 — FTS 키워드 검색만 (기본, 비용 0, 로컬)",
        "provider": "none",
        "model_id": "default",
        "dim": 1024,
        "base_url": DEFAULT_OLLAMA_BASE,
        "api_key_env": "",
        "timeout_seconds": 15,
    },
    "ollama": {
        "label": "로컬 Ollama 임베딩 (기본 qwen3-embedding:0.6b, 데이터 로컬 유지)",
        "provider": "ollama",
        "model_id": "qwen3-embedding:0.6b",
        "dim": 1024,
        "base_url": DEFAULT_OLLAMA_BASE,
        "api_key_env": "",
        "timeout_seconds": 60,
    },
    "openai": {
        "label": "클라우드 OpenAI 임베딩 (기본 text-embedding-3-large, 기억 텍스트가 OpenAI API로 전송됨)",
        "provider": "openai",
        "model_id": "text-embedding-3-large",
        "dim": 3072,
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "timeout_seconds": 30,
    },
    "gemini": {
        "label": "클라우드 Gemini 임베딩 (기본 gemini-embedding-2, 기억 텍스트가 Google API로 전송됨)",
        "provider": "gemini",
        "model_id": "gemini-embedding-2",
        "dim": 3072,
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "api_key_env": "GEMINI_API_KEY",
        "timeout_seconds": 30,
    },
}

JUDGE_PRESETS: dict[str, dict[str, Any]] = {
    "heuristic": {
        "label": "heuristic — 로컬 규칙 판정 (기본, 외부 호출 없음; agent 저장은 승인 대기)",
        "mode": "heuristic",
        "provider": "openai_compatible",
        "model_id": "",
        "base_url": "http://127.0.0.1:11434/v1",
        "api_key_env": "OPENAI_API_KEY",
        "timeout_seconds": 30,
    },
    "host": {
        "label": "host — 에이전트(LLM)가 직접 판정 제출 (MemBridge API 키 불필요; 에이전트 상시 연결 필요)",
        "mode": "host",
        "provider": "openai_compatible",
        "model_id": "",
        "base_url": "http://127.0.0.1:11434/v1",
        "api_key_env": "OPENAI_API_KEY",
        "timeout_seconds": 30,
    },
    "ollama": {
        "label": "로컬 Ollama LLM Judge + 합성 (기본 qwen3.5:4b, 데이터 로컬 유지)",
        "mode": "openai_compatible",
        "provider": "ollama",
        "model_id": "qwen3.5:4b",
        "base_url": DEFAULT_OLLAMA_BASE,
        "api_key_env": "",
        "timeout_seconds": 60,
    },
    "openai": {
        "label": "클라우드 OpenAI LLM Judge + 합성 (기본 gpt-6.2-sol, 마스킹된 기억 텍스트가 OpenAI API로 전송됨)",
        "mode": "openai_compatible",
        "provider": "openai",
        "model_id": "gpt-6.2-sol",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "timeout_seconds": 60,
    },
    "gemini": {
        "label": "클라우드 Gemini LLM Judge + 합성 (기본 gemini-4-neon, 마스킹된 기억 텍스트가 Google API로 전송됨)",
        "mode": "openai_compatible",
        "provider": "gemini",
        "model_id": "gemini-4-neon",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_key_env": "GEMINI_API_KEY",
        "timeout_seconds": 60,
    },
}

# Suggestions shown by the interactive wizard; any model id can still be typed via
# --embedding-model / --judge-model or the prompt. Updated December 2026.
EMBEDDING_MODEL_SUGGESTIONS: dict[str, tuple[str, ...]] = {
    "ollama": ("qwen3-embedding:0.6b", "qwen3-embedding:4b", "qwen3-embedding:8b", "bge-m3"),
    "openai": ("text-embedding-3-large", "text-embedding-3-small"),
    "gemini": ("gemini-embedding-2", "gemini-embedding-001"),
}
JUDGE_MODEL_SUGGESTIONS: dict[str, tuple[str, ...]] = {
    "ollama": ("qwen3.5:4b", "qwen3.5:9b", "qwen3:8b", "qwen2.5:7b"),
    "openai": ("gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-sol", "gpt-5.6-terra"),
    "gemini": ("gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-helium"),
}


class SetupError(ValueError):
    def __init__(self, code: str, message: str, hint: Optional[str] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


def _emit(out: TextIO, text: str = "") -> None:
    out.write(text + "\n")
    out.flush()


def _ask_choice(
    out: TextIO,
    input_fn: Callable[[], str],
    title: str,
    options: list[tuple[str, str]],
    *,
    default_key: str,
) -> str:
    _emit(out, title)
    for idx, (key, desc) in enumerate(options, start=1):
        _emit(out, f"  {idx}) {desc}")
    keys = [k for k, _ in options]
    default_idx = keys.index(default_key) + 1
    while True:
        out.write(f"선택 [기본 {default_idx}]: ")
        out.flush()
        raw = input_fn().strip()
        if not raw:
            return default_key
        if raw in keys:
            return raw
        try:
            i = int(raw)
            if 1 <= i <= len(options):
                return keys[i - 1]
        except ValueError:
            pass
        _emit(out, "잘못된 선택입니다. 번호를 다시 입력하세요.")


def _ask_text(
    out: TextIO,
    input_fn: Callable[[], str],
    label: str,
    default: str,
) -> str:
    out.write(f"{label} [{default}]: ")
    out.flush()
    raw = input_fn().strip()
    return raw if raw else default


def _ask_int(out: TextIO, input_fn: Callable[[], str], label: str, default: int) -> int:
    while True:
        raw = _ask_text(out, input_fn, label, str(default))
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
        _emit(out, "양의 정수를 입력하세요.")


def _validate_url(value: str, label: str) -> str:
    value = str(value).strip()
    if not value.startswith(("http://", "https://")):
        raise SetupError("INVALID_SETUP", f"{label} URL은 http:// 또는 https://로 시작해야 합니다.")
    return value.rstrip("/")


def _default_value(key: str) -> Optional[str]:
    if os.environ.get(key):
        return key
    return None


def _backup_path(config_file: Path) -> Path:
    import time

    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = config_file.with_name(f"{config_file.name}.bak.{stamp}")
    n = 1
    while candidate.exists():
        candidate = config_file.with_name(f"{config_file.name}.bak.{stamp}.{n}")
        n += 1
    return candidate


def _render_config_text(
    existing_text: Optional[str],
    embedding: dict[str, Any],
    judge: dict[str, Any],
) -> str:
    """Preserve unknown top-level keys when PyYAML is available; otherwise write canonical sections."""
    if yaml is not None and existing_text:
        try:
            data = yaml.safe_load(existing_text)
        except Exception:
            data = {}
        if isinstance(data, dict):
            data["embedding"] = dict(embedding)
            data["judge"] = dict(judge)
            taint = data.get("taint") if isinstance(data.get("taint"), dict) else {}
            taint["idle_ttl_seconds"] = 0
            data["taint"] = taint
            return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    if yaml is not None:
        return yaml.safe_dump(
            {"embedding": embedding, "judge": judge, "taint": {"idle_ttl_seconds": 0}},
            allow_unicode=True,
            sort_keys=False,
        )
    # stdlib-only fallback when PyYAML is not installed
    def q(v: Any) -> str:
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        return json.dumps(str(v), ensure_ascii=False)

    lines = ["embedding:"]
    for k in embedding:
        lines.append(f"  {k}: {q(embedding[k])}")
    lines.append("judge:")
    for k in judge:
        lines.append(f"  {k}: {q(judge[k])}")
    lines.extend(["taint:", "  idle_ttl_seconds: 0", ""])
    return "\n".join(lines)


def run_setup(
    home: Path,
    *,
    embedding: Optional[str] = None,
    judge: Optional[str] = None,
    embedding_model: Optional[str] = None,
    embedding_dim: Optional[int] = None,
    embedding_base_url: Optional[str] = None,
    embedding_api_key_env: Optional[str] = None,
    judge_model: Optional[str] = None,
    judge_base_url: Optional[str] = None,
    judge_api_key_env: Optional[str] = None,
    daily_token_limit: Optional[int] = None,
    force: bool = False,
    dry_run: bool = False,
    interactive: Optional[bool] = None,
    input_fn: Optional[Callable[[], str]] = None,
    out: Optional[TextIO] = None,
) -> tuple[int, dict[str, Any]]:
    """Resolve choices, validate, and write ``<home>/config.yaml``.

    Returns ``(exit_code, result_dict)``. Interactive prompts are written to ``out``; final summary
    is returned as JSON-serializable dict. Secret values are never accepted or emitted.
    """
    import sys

    out_stream = out if out is not None else sys.stdout
    read_line = input_fn if input_fn is not None else sys.stdin.readline
    home = Path(home).expanduser()
    config_file = home / "config.yaml"

    try:
        if interactive is None:
            # Flags imply non-interactive mode. With no flags, prompt only on a real terminal.
            interactive = (
                embedding is None
                and judge is None
                and (input_fn is not None or bool(getattr(sys.stdin, "isatty", lambda: False)()))
            )

        if not interactive and embedding is None and judge is None:
            raise SetupError(
                "SETUP_CHOICES_REQUIRED",
                "비대화형 setup에는 --embedding 과 --judge 선택이 필요합니다.",
                "--embedding none|ollama|openai|gemini --judge heuristic|host|ollama|openai|gemini",
            )

        if config_file.exists() and not dry_run and not force:
            if not interactive:
                raise SetupError(
                    "CONFIG_EXISTS",
                    f"{config_file} 가 이미 존재합니다.",
                    "--force 로 백업 후 덮어쓰기 하거나 --dry-run으로 계획만 확인하세요.",
                )
            _emit(out_stream, f"기존 설정 파일이 있습니다: {config_file}")
            out_stream.write("덮어쓸까요? 기존 파일은 백업됩니다. [y/N]: ")
            out_stream.flush()
            if read_line().strip().lower() not in ("y", "yes"):
                return 0, {
                    "status": "cancelled",
                    "home": str(home),
                    "config_file": str(config_file),
                    "message": "기존 설정을 유지했습니다.",
                }

        if interactive:
            _emit(out_stream, "MemBridge 초기 설정을 시작합니다. (Enter = 기본값)")
            _emit(out_stream, "※ API 키 '값'은 절대 입력하지 마세요. 환경변수 이름만 지정합니다.")
            if embedding is None:
                embedding = _ask_choice(
                    out_stream,
                    read_line,
                    "1) 임베딩(벡터 검색) 방식 선택:",
                    [(k, v["label"]) for k, v in EMBEDDING_PRESETS.items()],
                    default_key="none",
                )
            if judge is None:
                judge = _ask_choice(
                    out_stream,
                    read_line,
                    "2) LLM Judge(기억 추출/합성) 방식 선택:",
                    [(k, v["label"]) for k, v in JUDGE_PRESETS.items()],
                    default_key="heuristic",
                )

        embedding = (embedding or "none").strip().lower()
        judge = (judge or "heuristic").strip().lower()
        if embedding not in EMBEDDING_PRESETS:
            raise SetupError("INVALID_SETUP", f"지원하지 않는 임베딩 선택: {embedding}")
        if judge not in JUDGE_PRESETS:
            raise SetupError("INVALID_SETUP", f"지원하지 않는 Judge 선택: {judge}")

        emb = dict(EMBEDDING_PRESETS[embedding])
        emb.pop("label", None)
        jdg = dict(JUDGE_PRESETS[judge])
        jdg.pop("label", None)

        # Apply non-interactive overrides first (also usable interactively as defaults below).
        if embedding_model is not None:
            emb["model_id"] = embedding_model.strip()
        if embedding_dim is not None:
            emb["dim"] = int(embedding_dim)
        if embedding_base_url is not None:
            emb["base_url"] = embedding_base_url.strip()
        if embedding_api_key_env is not None:
            emb["api_key_env"] = embedding_api_key_env.strip()

        if judge_model is not None:
            jdg["model_id"] = judge_model.strip()
        if judge_base_url is not None:
            jdg["base_url"] = judge_base_url.strip()
        if judge_api_key_env is not None:
            jdg["api_key_env"] = judge_api_key_env.strip()
        if daily_token_limit is not None:
            jdg["daily_token_limit"] = int(daily_token_limit)
        else:
            jdg["daily_token_limit"] = DEFAULT_DAILY_TOKEN_LIMIT

        if interactive:
            useful_embedding = embedding != "none"
            if useful_embedding:
                _emit(
                    out_stream,
                    f"  추천 모델: {', '.join(EMBEDDING_MODEL_SUGGESTIONS.get(embedding, ()))}",
                )
                emb["model_id"] = _ask_text(out_stream, read_line, "임베딩 모델 ID", emb["model_id"])
                emb["dim"] = _ask_int(out_stream, read_line, "임베딩 차원(dim)", int(emb["dim"]))
                emb["base_url"] = _ask_text(out_stream, read_line, "임베딩 base_url", emb["base_url"])
                if embedding in ("openai", "gemini"):
                    emb["api_key_env"] = _ask_text(
                        out_stream, read_line, "임베딩 API 키 환경변수 '이름'", emb["api_key_env"]
                    )
            if judge in ("ollama", "openai", "gemini"):
                _emit(
                    out_stream,
                    f"  추천 모델: {', '.join(JUDGE_MODEL_SUGGESTIONS.get(judge, ()))}",
                )
                jdg["model_id"] = _ask_text(out_stream, read_line, "Judge 모델 ID", jdg["model_id"])
                jdg["base_url"] = _ask_text(out_stream, read_line, "Judge base_url", jdg["base_url"])
                if judge in ("openai", "gemini"):
                    jdg["api_key_env"] = _ask_text(
                        out_stream, read_line, "Judge API 키 환경변수 '이름'", jdg["api_key_env"]
                    )
                jdg["daily_token_limit"] = _ask_int(
                    out_stream, read_line, "Judge 일일 토큰 한도", int(jdg["daily_token_limit"])
                )

        # Normalize and validate selected config values (empty/inactive sections stay inert).
        emb_provider = str(emb.get("provider", "none")).lower()
        emb["provider"] = emb_provider
        if emb_provider == "none":
            emb["model_id"] = emb.get("model_id") or "default"
            emb["dim"] = int(emb.get("dim") or 1024)
            emb["api_key_env"] = ""
        else:
            if not str(emb.get("model_id") or "").strip():
                raise SetupError("INVALID_SETUP", "임베딩 model_id가 비어 있습니다.")
            if int(emb.get("dim") or 0) <= 0:
                raise SetupError("INVALID_SETUP", "임베딩 dim은 양의 정수여야 합니다.", "예: --embedding-dim 1024")
            emb["base_url"] = _validate_url(str(emb.get("base_url") or ""), "임베딩")
            if emb_provider in ("openai", "gemini") and not str(emb.get("api_key_env") or "").strip():
                raise SetupError(
                    "INVALID_SETUP",
                    f"{emb_provider} 임베딩은 api_key_env 환경변수 이름이 필요합니다.",
                    "--embedding-api-key-env OPENAI_API_KEY (값이 아니라 변수 이름)",
                )
        emb["timeout_seconds"] = int(emb.get("timeout_seconds") or 15)

        jdg_mode = str(jdg.get("mode", "heuristic")).lower()
        jdg["mode"] = jdg_mode
        judge_active_llm = jdg_mode == "openai_compatible"
        if judge_active_llm:
            jdg_provider = str(jdg.get("provider", "openai_compatible")).lower()
            jdg["provider"] = jdg_provider
            if not str(jdg.get("model_id") or "").strip():
                raise SetupError("INVALID_SETUP", "Judge model_id가 비어 있습니다.", "예: --judge-model gpt-6.2-sol")
            jdg["base_url"] = _validate_url(str(jdg.get("base_url") or ""), "Judge")
            if jdg_provider in ("openai", "gemini") and not str(jdg.get("api_key_env") or "").strip():
                raise SetupError(
                    "INVALID_SETUP",
                    f"{jdg_provider} Judge는 api_key_env 환경변수 이름이 필요합니다.",
                    "--judge-api-key-env OPENAI_API_KEY (값이 아니라 변수 이름)",
                )
            if jdg_provider == "ollama":
                jdg["api_key_env"] = ""
        else:
            # heuristic / host: no external Judge call; keep documented defaults inert.
            jdg["provider"] = "openai_compatible"
            jdg["model_id"] = ""
            jdg["base_url"] = "http://127.0.0.1:11434/v1"
            jdg["api_key_env"] = "OPENAI_API_KEY"
        jdg["timeout_seconds"] = int(jdg.get("timeout_seconds") or 30)
        jdg["max_retries"] = int(jdg.get("max_retries") or 2)
        jdg["wal_flush_interval_seconds"] = int(jdg.get("wal_flush_interval_seconds") or 60)
        jdg["daily_token_limit"] = int(jdg.get("daily_token_limit") or DEFAULT_DAILY_TOKEN_LIMIT)

        warnings: list[dict[str, Any]] = []

        def check_cloud_key(component: str, cfg: dict[str, Any], provider_key: str) -> None:
            if str(cfg.get(provider_key, "")).lower() in ("openai", "gemini"):
                env_name = str(cfg.get("api_key_env") or "").strip()
                if env_name and not os.environ.get(env_name):
                    warnings.append(
                        {
                            "code": "API_KEY_ENV_NOT_SET",
                            "component": component,
                            "env": env_name,
                            "message": f"{env_name} 환경변수가 설정되지 않았습니다. 값이 아니라 변수 이름만 config에 저장됩니다.",
                        }
                    )

        check_cloud_key("embedding", emb, "provider")
        check_cloud_key("judge", jdg, "provider")
        if judge == "host":
            warnings.append(
                {
                    "code": "HOST_JUDGE_REQUIRES_AGENT",
                    "message": "host Judge는 에이전트가 list_judge_queue/submit_judgments를 호출해야 처리됩니다.",
                }
            )
        if embedding == "none":
            warnings.append(
                {
                    "code": "EMBEDDING_DISABLED",
                    "message": "임베딩 없이 FTS 키워드 검색만 사용합니다. 필요하면 나중에 membridge setup로 변경할 수 있습니다.",
                }
            )

        existing_text = config_file.read_text(encoding="utf-8") if config_file.exists() else None
        backup_file: Optional[Path] = None
        if config_file.exists() and not dry_run and force:
            backup_file = _backup_path(config_file)
        config_text = _render_config_text(existing_text, emb, jdg)

        next_steps = [
            f"membridge --home {home} verify",
            f"membridge --home {home} reconcile",
            f"membridge --home {home} init-token --quiet   # admin.token 파일 생성(값은 출력하지 않음)",
        ]
        if embedding != "none":
            next_steps.append(f"membridge --home {home} reindex")
        next_steps.extend(
            [
                f"membridged --home {home}",
                "에이전트 MCP 설정에 membridge-mcp (--home ... --mode assistant --domains ...) 연결",
            ]
        )

        result: dict[str, Any] = {
            "status": "dry_run" if dry_run else "configured",
            "home": str(home),
            "config_file": str(config_file),
            "backup_file": str(backup_file) if backup_file else None,
            "embedding": emb,
            "judge": jdg,
            "taint": {"idle_ttl_seconds": 0},
            "warnings": warnings,
            "next_steps": next_steps,
        }
        if dry_run:
            result["config_preview"] = config_text
            return 0, result

        home.mkdir(parents=True, exist_ok=True)
        if backup_file is not None:
            shutil.copy2(config_file, backup_file)
        # Ensure standard home directories exist for a clean first run.
        for sub in ("vault", "wal", "profiles", "run"):
            (home / sub).mkdir(parents=True, exist_ok=True)
        config_file.write_text(config_text, encoding="utf-8")
        return 0, result
    except SetupError as exc:
        err: dict[str, Any] = {"error": exc.code, "message": exc.message}
        if exc.hint:
            err["hint"] = exc.hint
        return 2, err
    except OSError as exc:
        return 2, {"error": "SETUP_IO_ERROR", "message": str(exc)}
