from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

from membridge.config import MemBridgePaths

WAL_FILENAME = "stm_queue.jsonl"
WAL_STREAM_NAME = "stm_queue"
WAL_ROTATE_DEFAULT_BYTES = 1_048_576


def scrub_wal_events(
    paths: MemBridgePaths,
    event_ids: set[str],
    *,
    state_conn: Optional[sqlite3.Connection] = None,
) -> dict[str, Any]:
    """P1: purge된 기억을 만든 WAL 이벤트의 원문을 WAL과 judge_queue에서 제거한다.

    - `wal/stm_queue.jsonl`: event_id가 일치하는 줄을 원자적으로 재작성한다. 이미 소비된
      (wal_offsets 이전) 줄이 지워진 만큼 `last_byte_offset`을 보정해 미소비 줄이 다시
      처리되지 않게 한다.
    - `judge_queue`(state.db): event_id가 일치하는 대기 레코드의 원문 payload를 삭제한다.

    단일 작성자(데몬 write lock 또는 오프라인 CLI) 문맥에서 호출해야 한다.
    """
    result: dict[str, Any] = {
        "wal_lines_removed": 0,
        "judge_rows_removed": 0,
        "deferred_rows_removed": 0,
        "offset_adjusted": False,
    }
    if not event_ids:
        return result

    wal_file = paths.wal_dir / WAL_FILENAME
    old_offset = 0
    if state_conn is not None:
        try:
            row = state_conn.execute(
                "SELECT last_byte_offset FROM wal_offsets WHERE stream_name = ?",
                (WAL_STREAM_NAME,),
            ).fetchone()
            if row is not None:
                old_offset = int(row["last_byte_offset"] if hasattr(row, "keys") else row[0])
        except sqlite3.Error:
            old_offset = 0

    if wal_file.exists():
        raw = wal_file.read_bytes()
        kept: list[bytes] = []
        removed_before_offset = 0
        pos = 0
        for line in raw.splitlines(keepends=True):
            end = pos + len(line)
            matched = False
            try:
                rec = json.loads(line.decode("utf-8", errors="replace"))
                matched = isinstance(rec, dict) and str(rec.get("event_id", "")) in event_ids
            except Exception:
                matched = False
            if matched:
                result["wal_lines_removed"] += 1
                if end <= old_offset:
                    removed_before_offset += len(line)
            else:
                kept.append(line)
            pos = end

        if result["wal_lines_removed"]:
            new_bytes = b"".join(kept)
            tmp = wal_file.with_name(wal_file.name + ".scrub.tmp")
            with open(tmp, "wb") as f:
                f.write(new_bytes)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, wal_file)
            if state_conn is not None and old_offset > 0:
                new_offset = min(max(0, old_offset - removed_before_offset), len(new_bytes))
                state_conn.execute(
                    "UPDATE wal_offsets SET last_byte_offset = ? WHERE stream_name = ?",
                    (new_offset, WAL_STREAM_NAME),
                )
                result["offset_adjusted"] = True

    if state_conn is not None:
        try:
            rows = state_conn.execute("SELECT event_id FROM judge_queue").fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            eid = str(row["event_id"] if hasattr(row, "keys") else row[0])
            if eid in event_ids:
                state_conn.execute("DELETE FROM judge_queue WHERE event_id = ?", (eid,))
                result["judge_rows_removed"] += 1
        # cycle 2: 보류 대기열에도 purge 대상 이벤트 원문이 남지 않게 한다
        try:
            drows = state_conn.execute("SELECT event_id FROM deferred_judge").fetchall()
        except sqlite3.Error:
            drows = []
        for row in drows:
            eid = str(row["event_id"] if hasattr(row, "keys") else row[0])
            if eid in event_ids:
                state_conn.execute("DELETE FROM deferred_judge WHERE event_id = ?", (eid,))
                result["deferred_rows_removed"] += 1
    return result


def wal_file_size(paths: MemBridgePaths) -> int:
    path: Path = paths.wal_dir / WAL_FILENAME
    try:
        return path.stat().st_size
    except OSError:
        return 0
