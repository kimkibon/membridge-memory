from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None


def init_vault(vault_dir: Path) -> None:
    """Vault 디렉토리 구조와 LF 강제용 .gitattributes를 초기화한다."""
    for sub in ("atoms", "decisions", "mocs", "synthesis", "skills", ".staging", "_quarantine", "_tombstones"):
        (vault_dir / sub).mkdir(parents=True, exist_ok=True)

    gitattributes = vault_dir / ".gitattributes"
    if not gitattributes.exists():
        gitattributes.write_text("* -text\n", encoding="utf-8", newline="\n")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def scope_to_slug(scope: str) -> str:
    """서로 다른 스코프가 같은 디렉터리로 충돌하지 않도록 8자리 해시 서픽스를 부여한다."""
    normalized = scope.strip("/")
    base = re.sub(r"[^0-9A-Za-z._-]+", "_", normalized) or "root"
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:8]
    return f"{base}__{digest}"


def build_relative_path(
    memory_id: str,
    logical_id: str,
    revision: int,
    kind: str,
    scope: str,
    created_at_epoch: int,
) -> str:
    slug = scope_to_slug(scope)
    ts = dt.datetime.fromtimestamp(created_at_epoch, tz=dt.timezone.utc)
    if kind == "atom":
        return f"atoms/{slug}/{ts.year:04d}/{ts.month:02d}/{memory_id}.md"
    if kind == "decision":
        return f"decisions/{slug}/{ts.year:04d}/{ts.month:02d}/{memory_id}.md"
    if kind == "moc":
        return f"mocs/{slug}/moc_{logical_id}_r{revision}.md"
    if kind == "synthesis":
        return f"synthesis/{slug}/{memory_id}.md"
    if kind == "procedural":
        return f"skills/{slug}/{logical_id}/r{revision}/SKILL.md"
    raise ValueError(f"Unsupported kind: {kind}")


def _dump_frontmatter_fallback(frontmatter: dict[str, Any]) -> str:
    lines: list[str] = []
    for k, v in frontmatter.items():
        if v is None:
            lines.append(f"{k}: null")
        elif isinstance(v, (bool, int, float)):
            lines.append(f"{k}: {json.dumps(v)}")
        else:
            lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
    return "\n".join(lines)


def _parse_frontmatter_fallback(fm_text: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for line in fm_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if v == "null" or v == "":
            data[k] = None
        else:
            try:
                data[k] = json.loads(v)
            except Exception:
                data[k] = v.strip('"').strip("'")
    return data


def parse_vault_markdown(path: Path) -> tuple[dict[str, Any], str]:
    """Vault .md 파일에서 YAML frontmatter와 순수 Markdown 본문을 분리한다."""
    raw = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    if not raw.startswith("---\n"):
        return {}, raw
    parts = raw.split("\n---\n", 1)
    if len(parts) != 2:
        return {}, raw
    fm_text = parts[0][4:]
    body = parts[1].lstrip("\n")
    if yaml is not None:
        meta = yaml.safe_load(fm_text) or {}
    else:
        meta = _parse_frontmatter_fallback(fm_text)
    return (meta if isinstance(meta, dict) else {}), body


def render_markdown(frontmatter: dict[str, Any], body: str) -> str:
    if yaml is not None:
        fm_yaml = yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False).strip()
    else:
        fm_yaml = _dump_frontmatter_fallback(frontmatter)
    body_norm = body.replace("\r\n", "\n").rstrip("\n")
    return f"---\n{fm_yaml}\n---\n\n{body_norm}\n"


def atomic_write_md(vault_dir: Path, target_rel_path: str, content: str) -> tuple[Path, str]:
    """임시 파일에 LF로 기록 -> fsync -> 원자적 replace 후 (경로, sha256) 반환."""
    target = vault_dir / target_rel_path
    target.parent.mkdir(parents=True, exist_ok=True)

    staging_dir = vault_dir / ".staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    staging = staging_dir / f"{target.name}.{os.getpid()}.tmp"
    normalized = content.replace("\r\n", "\n").encode("utf-8")

    with open(staging, "wb") as f:
        f.write(normalized)
        f.flush()
        os.fsync(f.fileno())

    os.replace(staging, target)
    return target, hashlib.sha256(normalized).hexdigest()


# ── v0.6 tombstone 사이드카 (archived/expired 상태 복원용) ──

TAS_SIDECAR_SCHEMA_VERSION = "1"


def tombstone_sidecar_dir(vault_dir: Path) -> Path:
    return vault_dir / "_tombstones"


def tombstone_sidecar_path(vault_dir: Path, memory_id: str) -> Path:
    return tombstone_sidecar_dir(vault_dir) / f"{memory_id}.json"


def write_tombstone_sidecar(
    vault_dir: Path,
    *,
    memory_id: str,
    scope: str,
    status: str,
    reason: str,
    content_hash: str,
    retired_at: int,
) -> Path:
    """archived/expired 상태 사이드카를 원자적으로 기록한다 (tmp+fsync+replace)."""
    target_dir = tombstone_sidecar_dir(vault_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": TAS_SIDECAR_SCHEMA_VERSION,
        "id": memory_id,
        "scope": scope,
        "status": status,
        "reason": reason,
        "content_hash": content_hash,
        "retired_at": int(retired_at),
    }
    dest = tombstone_sidecar_path(vault_dir, memory_id)
    tmp = dest.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    return dest


def delete_tombstone_sidecar(vault_dir: Path, memory_id: str) -> bool:
    p = tombstone_sidecar_path(vault_dir, memory_id)
    if p.exists():
        p.unlink()
        return True
    return False


def load_tombstone_sidecars(vault_dir: Path) -> list[dict[str, Any]]:
    """사이드카를 읽어 dict 리스트로 반환(손상 파일은 건너뜀)."""
    tdir = tombstone_sidecar_dir(vault_dir)
    if not tdir.exists():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(tdir.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("id") and data.get("status") in ("archived", "expired"):
                out.append(data)
        except Exception:
            continue
    return out


# ── v0.7 edge 원장 (vault/_edges.jsonl) ──

EDGE_LEDGER_SCHEMA_VERSION = "1"


def edges_ledger_path(vault_dir: Path) -> Path:
    return vault_dir / "_edges.jsonl"


def append_edge_ledger(vault_dir: Path, entries: list[dict[str, Any]]) -> int:
    """기존 메모리에 부착된 엣지(예: NOOP attach)를 Vault 감사 원장에 추가 기록한다."""
    if not entries:
        return 0
    path = edges_ledger_path(vault_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open(path, "a", encoding="utf-8") as f:
        for e in entries:
            rec = {
                "schema_version": EDGE_LEDGER_SCHEMA_VERSION,
                "source_id": str(e.get("source_id", "")),
                "target_id": str(e.get("target_id", "")),
                "relation": str(e.get("relation", "")),
                "reason": e.get("reason"),
                "added_at": int(e.get("added_at", 0)),
            }
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            written += 1
        f.flush()
        os.fsync(f.fileno())
    return written


def load_edge_ledger(vault_dir: Path) -> list[dict[str, Any]]:
    path = edges_ledger_path(vault_dir)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if isinstance(rec, dict):
                    out.append(rec)
            except Exception:
                continue
    except OSError:
        return []
    return out


def prune_edge_ledger(vault_dir: Path, *, memory_id: str) -> bool:
    """purge된 메모리를 참조하는 원장 줄을 제거한다(원자적 재작성)."""
    path = edges_ledger_path(vault_dir)
    if not path.exists():
        return False
    kept: list[str] = []
    changed = False
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:
                changed = True
                continue
            if str(rec.get("source_id", "")) == memory_id or str(rec.get("target_id", "")) == memory_id:
                changed = True
                continue
            kept.append(line)
    except OSError:
        return False
    if not changed:
        return False
    tmp = path.with_suffix(".jsonl.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        if kept:
            f.write("\n".join(kept) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return True
