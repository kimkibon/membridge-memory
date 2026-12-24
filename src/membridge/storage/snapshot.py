from __future__ import annotations

"""v0.6 이벤트 스냅샷·로테이션 (state_snapshot.json + state_events.<epoch>.jsonl 아카이브).

작성자(데몬/CLI)가 writer lock을 보유한 상태에서 호출하는 것을 전제로 한다.
v0.9: 스냅샷 파일에 sha256 체크섬을 기록(verify_snapshot으로 능동 검증)하고,
profile_changes는 최근 PROFILE_CHANGES_MAX_ROWS행만 보존한다.
"""
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from membridge.config import MemBridgePaths
from membridge.storage.state_db import PROFILE_CHANGES_MAX_ROWS

SNAPSHOT_SCHEMA_VERSION = "2"
EVENT_ROTATE_THRESHOLD = 1000


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def snapshot_checksum(data: dict[str, Any]) -> str:
    body = {k: v for k, v in data.items() if k != "checksum"}
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def state_snapshot_path(paths: MemBridgePaths) -> Path:
    return paths.home / "state_snapshot.json"


def build_state_snapshot(state_conn: Any, *, now_ts: int | None = None) -> dict[str, Any]:
    ts = now_ts if now_ts is not None else int(time.time())
    pv_row = state_conn.execute(
        "SELECT value FROM daemon_meta WHERE key = 'profile_version'"
    ).fetchone()
    profile_version = int(pv_row["value"]) if pv_row is not None else 0

    memories: dict[str, dict[str, Any]] = {}
    for r in state_conn.execute(
        "SELECT id, status, trust_level, importance, pinned, taint_flags_json, is_stale, "
        "confirm_count, last_confirmed_at, updated_at, access_count, last_accessed_at, decision_json "
        "FROM memory_state"
    ).fetchall():
        memories[str(r["id"])] = {
            "status": str(r["status"]),
            "trust_level": str(r["trust_level"]),
            "importance": float(r["importance"]),
            "pinned": int(r["pinned"]),
            "taint_flags": json.loads(str(r["taint_flags_json"] or "[]")),
            "is_stale": int(r["is_stale"]),
            "confirm_count": int(r["confirm_count"]),
            "last_confirmed_at": r["last_confirmed_at"],
            "updated_at": int(r["updated_at"]),
            "access_count": int(r["access_count"]),
            "last_accessed_at": r["last_accessed_at"],
            "decision_json": str(r["decision_json"] or "{}"),
        }

    tombstones = [
        [
            str(r["id"]),
            str(r["scope"]),
            r["content_hash"],
            str(r["reason"]),
            str(r["purged_artifacts_json"] or "[]"),
            int(r["deleted_at"]),
        ]
        for r in state_conn.execute("SELECT * FROM tombstones").fetchall()
    ]
    pc_rows = state_conn.execute(
        "SELECT version, memory_id, changed_at FROM profile_changes "
        "ORDER BY version DESC LIMIT ?",
        (PROFILE_CHANGES_MAX_ROWS,),
    ).fetchall()
    profile_changes = [
        [int(r["version"]), str(r["memory_id"]), int(r["changed_at"])]
        for r in sorted(pc_rows, key=lambda r: int(r["version"]))
    ]
    edges = [
        [str(r["source_id"]), str(r["target_id"]), str(r["relation"]), r["reason"]]
        for r in state_conn.execute("SELECT * FROM memory_edges").fetchall()
    ]
    synthesis_sources = [
        [str(r["synthesis_id"]), str(r["source_id"]), str(r["source_hash_at_build"]), int(r["is_stale"])]
        for r in state_conn.execute("SELECT * FROM synthesis_sources").fetchall()
    ]
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "created_at": ts,
        "profile_version": profile_version,
        "memories": memories,
        "tombstones": tombstones,
        "profile_changes": profile_changes,
        "edges": edges,
        "synthesis_sources": synthesis_sources,
    }


def write_state_snapshot(paths: MemBridgePaths, state_conn: Any, *, now_ts: int | None = None) -> Path:
    data = build_state_snapshot(state_conn, now_ts=now_ts)
    data["checksum"] = snapshot_checksum(data)
    dest = state_snapshot_path(paths)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, sort_keys=True))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    return dest


def verify_snapshot(paths: MemBridgePaths) -> dict[str, Any]:
    """스냅샷 파일 존재/파싱/체크섬을 능동 검증한다(파일 없음은 정상으로 간주)."""
    path = state_snapshot_path(paths)
    if not path.exists():
        return {"exists": False, "ok": True, "reason": None, "schema_version": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"exists": True, "ok": False, "reason": f"PARSE_ERROR: {exc}", "schema_version": None}
    if not isinstance(data, dict):
        return {"exists": True, "ok": False, "reason": "NOT_AN_OBJECT", "schema_version": None}
    version = str(data.get("schema_version"))
    if version == "1":
        # v0.10(3차 점검): 체크섬 없는 schema 1은 다운그레이드 우회 경로이므로 수용하지 않는다
        return {
            "exists": True,
            "ok": False,
            "reason": "LEGACY_UNVERIFIED_SCHEMA",
            "schema_version": version,
        }
    if version != "2":
        return {"exists": True, "ok": False, "reason": "UNSUPPORTED_SCHEMA", "schema_version": version}
    expected = data.get("checksum")
    if not isinstance(expected, str):
        return {"exists": True, "ok": False, "reason": "MISSING_CHECKSUM", "schema_version": version}
    if expected != snapshot_checksum(data):
        return {"exists": True, "ok": False, "reason": "CHECKSUM_MISMATCH", "schema_version": version}
    return {"exists": True, "ok": True, "reason": None, "schema_version": version}


def count_event_lines(events_path: Path) -> int:
    if not events_path.exists():
        return 0
    n = 0
    with open(events_path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                n += 1
    return n


def compact_events(
    paths: MemBridgePaths,
    state_conn: Any,
    *,
    force: bool = False,
    threshold: int = EVENT_ROTATE_THRESHOLD,
    rotate: bool = True,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """스냅샷을 원자적으로 기록하고, force이거나 이벤트가 threshold 줄 이상이면(rotate=True) 이벤트 파일을 로테이션한다."""
    ts = now_ts if now_ts is not None else int(time.time())
    events_path = paths.state_events_path
    lines = count_event_lines(events_path)
    if not force and lines < threshold:
        return {
            "snapshot_written": False,
            "lines": lines,
            "rotated": False,
            "archived_to": None,
        }
    write_state_snapshot(paths, state_conn, now_ts=ts)
    rotated = False
    archived_to: str | None = None
    if rotate and lines > 0 and events_path.exists():
        archive = paths.home / f"state_events.{ts}.jsonl"
        n = 1
        while archive.exists():
            archive = paths.home / f"state_events.{ts}_{n}.jsonl"
            n += 1
        os.replace(events_path, archive)
        events_path.parent.mkdir(parents=True, exist_ok=True)
        with open(events_path, "w", encoding="utf-8") as f:
            f.flush()
            os.fsync(f.fileno())
        rotated = True
        archived_to = str(archive)
    return {
        "snapshot_written": True,
        "lines": lines,
        "rotated": rotated,
        "archived_to": archived_to,
    }
