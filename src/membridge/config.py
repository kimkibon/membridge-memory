from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None


@dataclass(frozen=True)
class MemBridgePaths:
    home: Path

    @property
    def vault_dir(self) -> Path:
        return self.home / "vault"

    @property
    def state_db_path(self) -> Path:
        return self.home / "state.db"

    @property
    def state_events_path(self) -> Path:
        return self.home / "state_events.jsonl"

    @property
    def index_db_path(self) -> Path:
        return self.home / "index.db"

    @property
    def wal_dir(self) -> Path:
        return self.home / "wal"

    @property
    def profiles_dir(self) -> Path:
        return self.home / "profiles"

    @property
    def run_dir(self) -> Path:
        return self.home / "run"

    @property
    def config_path(self) -> Path:
        return self.home / "config.yaml"

    def ensure_dirs(self) -> None:
        for p in (self.home, self.vault_dir, self.wal_dir, self.profiles_dir, self.run_dir):
            p.mkdir(parents=True, exist_ok=True)


@dataclass
class EmbeddingConfig:
    provider: str = "none"  # none | ollama | openai | gemini
    model_id: str = "default"
    dim: int = 1024
    base_url: str = "http://127.0.0.1:11434"
    api_key_env: str = ""
    timeout_seconds: int = 15


@dataclass
class ProfileConfig:
    total_token_budget: int = 1200
    global_pinned_budget: int = 250
    project_pinned_budget: int = 400
    snapshot_budget: int = 400


@dataclass
class GCConfig:
    project_active_limit: int = 1000
    global_active_limit: int = 500
    protect_importance_threshold: float = 0.8
    protect_kinds: list[str] = field(default_factory=lambda: ["decision", "synthesis"])
    interval_seconds: int = 300


@dataclass
class JudgeConfig:
    mode: str = "heuristic"  # heuristic | host | openai_compatible (ollama/openai/gemini aliases)
    provider: str = "openai_compatible"  # openai_compatible | ollama | openai | gemini
    daily_token_limit: int = 500000
    timeout_seconds: int = 30
    max_retries: int = 2
    wal_flush_interval_seconds: int = 60
    wal_rotate_bytes: int = 1048576
    base_url: str = "http://127.0.0.1:11434/v1"
    model_id: str = ""
    api_key_env: str = "OPENAI_API_KEY"


@dataclass
class TaintConfig:
    # 메모리 컨텍스트 잔존 위험 때문에 기본 비활성(0). 표준 경로는 새 대화의 reset_session.
    idle_ttl_seconds: float = 0.0


@dataclass
class IPCConfig:
    transport: str = "auto"  # auto | unix | tcp


@dataclass
class MemBridgeConfig:
    home_dir: str = "~/.membridge"
    ipc: IPCConfig = field(default_factory=IPCConfig)
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    profile: ProfileConfig = field(default_factory=ProfileConfig)
    gc: GCConfig = field(default_factory=GCConfig)
    judge: JudgeConfig = field(default_factory=JudgeConfig)
    taint: TaintConfig = field(default_factory=TaintConfig)
    auto_commit_on_session_end: bool = False


def _parse_scalar(val: str) -> Any:
    val = val.strip()
    if val in ("null", "~", ""):
        return None
    if val.lower() == "true":
        return True
    if val.lower() == "false":
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    try:
        if "." in val:
            return float(val)
        return int(val)
    except ValueError:
        try:
            return json.loads(val)
        except Exception:
            return val


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """PyYAML 미설치 환경에서도 2단계 중첩 YAML 설정을 파싱하는 경량 폴백."""
    root: dict[str, Any] = {}
    current_section: Optional[dict[str, Any]] = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if ":" not in stripped:
            continue
        key, rest = stripped.split(":", 1)
        key = key.strip()
        rest = rest.strip()
        if indent == 0:
            if rest == "":
                section: dict[str, Any] = {}
                root[key] = section
                current_section = section
            else:
                root[key] = _parse_scalar(rest)
                current_section = None
        elif current_section is not None:
            current_section[key] = _parse_scalar(rest)
    return root


def _load_yaml_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    if yaml is not None:
        loaded = yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {}
    return _parse_simple_yaml(text)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


_PROVIDER_KEY_ENV = {
    "openai": "OPENAI_API_KEY",
    "openai_compatible": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "ollama": "",
}


def _resolve_judge_key_env(configured: str, provider: str) -> str:
    """provider 별 기본 API 키 환경변수 이름을 적용한다.

    default.yaml의 api_key_env(OPENAI_API_KEY)가 그대로 남아 있으면 provider 기본값을 우선한다.
    """
    if provider not in ("gemini", "ollama"):
        return configured
    if not configured or configured == "OPENAI_API_KEY":
        return _PROVIDER_KEY_ENV[provider]
    return configured


def _effective_judge_provider(judge_d: dict[str, Any]) -> str:
    """Resolve provider for status/key-env, honoring mode aliases (ollama/openai/gemini)."""
    mode = str(judge_d.get("mode", "heuristic")).strip().lower()
    provider = (
        str(judge_d.get("provider", "openai_compatible")).strip().lower() or "openai_compatible"
    )
    if mode in ("ollama", "openai", "gemini"):
        return mode
    return provider


def load_config(home: Optional[Path] = None, config_file: Optional[Path] = None) -> MemBridgeConfig:
    """패키지 내장 default.yaml (또는 repo config/default.yaml) -> ~/.membridge/config.yaml -> config_file 병합."""
    bundled_yaml = Path(__file__).resolve().parent / "default.yaml"
    repo_yaml = Path(__file__).resolve().parents[2] / "config" / "default.yaml"
    default_yaml = bundled_yaml if bundled_yaml.exists() else repo_yaml
    data = _load_yaml_file(default_yaml)
    if home is not None:
        data = _deep_merge(data, _load_yaml_file(home / "config.yaml"))
    if config_file is not None:
        data = _deep_merge(data, _load_yaml_file(config_file))

    ipc_d = data.get("ipc") or {}
    emb_d = data.get("embedding") or {}
    prof_d = data.get("profile") or {}
    gc_d = data.get("gc") or {}
    judge_d = data.get("judge") or {}
    taint_d = data.get("taint") or {}
    git_d = data.get("git") or {}

    return MemBridgeConfig(
        home_dir=str(data.get("home_dir", "~/.membridge")),
        ipc=IPCConfig(transport=str(ipc_d.get("transport", "auto"))),
        embedding=EmbeddingConfig(
            provider=str(emb_d.get("provider", "none")),
            model_id=str(emb_d.get("model_id", "default")),
            dim=int(emb_d.get("dim", 1024)),
            base_url=str(emb_d.get("base_url", "http://127.0.0.1:11434")),
            api_key_env=str(emb_d.get("api_key_env", "")),
            timeout_seconds=int(emb_d.get("timeout_seconds", 15)),
        ),
        profile=ProfileConfig(
            total_token_budget=int(prof_d.get("total_token_budget", 1200)),
            global_pinned_budget=int(prof_d.get("global_pinned_budget", 250)),
            project_pinned_budget=int(prof_d.get("project_pinned_budget", 400)),
            snapshot_budget=int(prof_d.get("snapshot_budget", 400)),
        ),
        gc=GCConfig(
            project_active_limit=int(gc_d.get("project_active_limit", 1000)),
            global_active_limit=int(gc_d.get("global_active_limit", 500)),
            protect_importance_threshold=float(gc_d.get("protect_importance_threshold", 0.8)),
            protect_kinds=[
                str(k).strip().lower()
                for k in (gc_d.get("protect_kinds", ["decision", "synthesis"]) or [])
                if str(k).strip()
            ],
            interval_seconds=int(gc_d.get("interval_seconds", 300)),
        ),
        judge=JudgeConfig(
            mode=str(judge_d.get("mode", "heuristic")).strip().lower() or "heuristic",
            provider=_effective_judge_provider(judge_d),
            daily_token_limit=int(judge_d.get("daily_token_limit", 500000)),
            timeout_seconds=int(judge_d.get("timeout_seconds", 30)),
            max_retries=int(judge_d.get("max_retries", 2)),
            wal_flush_interval_seconds=int(judge_d.get("wal_flush_interval_seconds", 60)),
            wal_rotate_bytes=int(judge_d.get("wal_rotate_bytes", 1048576)),
            base_url=str(judge_d.get("base_url", "http://127.0.0.1:11434/v1")),
            model_id=str(judge_d.get("model_id", "")),
            api_key_env=_resolve_judge_key_env(
                str(judge_d.get("api_key_env", "OPENAI_API_KEY")),
                _effective_judge_provider(judge_d),
            ),
        ),
        taint=TaintConfig(
            idle_ttl_seconds=float(taint_d.get("idle_ttl_seconds", 0.0)),
        ),
        auto_commit_on_session_end=bool(git_d.get("auto_commit_on_session_end", False)),
    )
