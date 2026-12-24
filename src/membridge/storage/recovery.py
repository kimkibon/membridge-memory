from __future__ import annotations

import datetime as dt
import hmac
import json
import os
import time
from pathlib import Path
from typing import Any, Optional

from membridge.config import MemBridgePaths, load_config
from membridge.decision import compose_index_body, normalize_decision
from membridge.daemon.transactions import TransactionManager
from membridge.models import MemoryDraft
from membridge.retrieval.embeddings import EmbeddingProvider, create_embedding_provider
from membridge.security.pre_wal import sanitize_for_wal
from membridge.storage.index_db import connect_index_db, move_to_archive_index, upsert_active_memory
from membridge.storage.snapshot import compact_events, snapshot_checksum, state_snapshot_path
from membridge.storage.state_db import connect_state_db, event_checksum
from membridge.storage.vault import (
    init_vault,
    load_edge_ledger,
    load_tombstone_sidecars,
    parse_vault_markdown,
    sha256_file,
)


def _iso_to_epoch(val: Any, fallback: int) -> int:
    if val is None:
        return fallback
    if isinstance(val, (int, float)):
        return int(val)
    try:
        parsed = dt.datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return int(parsed.timestamp())
    except Exception:
        return fallback


def rebuild_state_from_vault_and_events(
    paths: MemBridgePaths,
    *,
    embedding_dim: Optional[int] = None,
    embedding_model_id: Optional[str] = None,
    embedding_provider: Optional[EmbeddingProvider] = None,
) -> dict[str, Any]:
    """Ch.1 §5: state.db 유실 시 Vault(*.md) + state_events.jsonl을 재생해 state.db와 index.db를 복원한다.

    임베딩 설정은 ~/.membridge/config.yaml(없으면 패키지 기본값)의 embedding 섹션을 따른다.
    """
    paths.ensure_dirs()
    init_vault(paths.vault_dir)

    cfg = load_config(home=paths.home)
    dim = embedding_dim if embedding_dim is not None else cfg.embedding.dim
    model_id = embedding_model_id if embedding_model_id is not None else cfg.embedding.model_id
    provider = embedding_provider or create_embedding_provider(cfg.embedding)

    new_state_path = paths.state_db_path.with_suffix(".rebuild.db")
    new_index_path = paths.index_db_path.with_suffix(".rebuild.db")
    for p in (new_state_path, new_index_path):
        if p.exists():
            p.unlink()

    state_conn = connect_state_db(new_state_path)
    index_conn, vec_loaded = connect_index_db(
        new_index_path,
        embedding_dim=dim,
        model_id=model_id,
        require_vec=False,
    )

    now_ts = int(time.time())
    scanned = 0
    bodies: dict[str, str] = {}
    superseded_targets: set[str] = set()

    for sub in ("atoms", "decisions", "mocs", "synthesis", "skills"):
        sub_dir = paths.vault_dir / sub
        if not sub_dir.exists():
            continue
        for md_file in sorted(sub_dir.rglob("*.md")):
            meta, body = parse_vault_markdown(md_file)
            mid = str(meta.get("id") or md_file.stem)
            logical_id = str(meta.get("logical_id") or mid)
            revision = int(meta.get("revision") or 1)
            kind = str(meta.get("kind") or "atom")
            atom_type = meta.get("type")
            scope = str(meta.get("scope") or "global/user")
            summary = str(meta.get("summary") or (body.splitlines()[0] if body.splitlines() else mid))
            fm_decision: dict[str, Any] = {}
            if kind == "decision" and isinstance(meta.get("decision"), dict):
                try:
                    fm_decision = normalize_decision(meta.get("decision"))
                except ValueError:
                    fm_decision = {}
            created_at = _iso_to_epoch(meta.get("created_at"), now_ts)
            event_time = _iso_to_epoch(meta.get("event_time"), created_at)
            valid_from = _iso_to_epoch(meta.get("valid_from"), created_at)
            valid_until = (
                _iso_to_epoch(meta.get("valid_until"), now_ts)
                if meta.get("valid_until") is not None
                else None
            )
            supersedes = meta.get("supersedes") or []
            moc_refs = meta.get("moc_refs") or []
            edges = meta.get("edges") or []
            # P1-2: frontmatter의 거버넌스 메타(있으면)를 기본값 대신 사용한다. 구버전 Vault 파일은 기본값 유지.
            fm_status = str(meta.get("status") or "active")
            if fm_status not in ("active", "superseded", "expired", "archived", "draft", "needs_review"):
                fm_status = "active"
            fm_trust = str(meta.get("trust_level") or "user_direct")
            if fm_trust not in (
                "user_direct",
                "user_requested_revision",
                "agent_generated",
                "external_untrusted",
            ):
                fm_trust = "user_direct"
            try:
                fm_importance = max(0.0, min(1.0, float(meta.get("importance", 0.5))))
            except (TypeError, ValueError):
                fm_importance = 0.5
            fm_pinned = 1 if meta.get("pinned") else 0
            fm_taint = meta.get("taint_flags") or []
            if not isinstance(fm_taint, list):
                fm_taint = []
            rel_path = md_file.relative_to(paths.vault_dir).as_posix()
            c_hash = sha256_file(md_file)

            state_conn.execute(
                """
                INSERT OR REPLACE INTO memory_state(
                    id, logical_id, revision, kind, type, scope, summary, status, is_stale,
                    trust_level, taint_flags_json, pinned, importance, created_at, event_time,
                    valid_from, valid_until, last_confirmed_at, source_path, content_hash,
                    verified_hash, integrity_status, supersedes_json, decision_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ok', ?, ?, ?)
                """,
                (
                    mid,
                    logical_id,
                    revision,
                    kind,
                    atom_type,
                    scope,
                    summary,
                    fm_status,
                    fm_trust,
                    json.dumps(fm_taint, ensure_ascii=False),
                    fm_pinned,
                    fm_importance,
                    created_at,
                    event_time,
                    valid_from,
                    valid_until,
                    created_at,
                    rel_path,
                    c_hash,
                    c_hash,
                    json.dumps(supersedes, ensure_ascii=False),
                    json.dumps(fm_decision, ensure_ascii=False),
                    created_at,
                ),
            )
            for moc_id in moc_refs:
                state_conn.execute(
                    "INSERT OR IGNORE INTO memory_moc(moc_logical_id, memory_id) VALUES (?, ?)",
                    (str(moc_id), mid),
                )
            for old_id in supersedes:
                superseded_targets.add(str(old_id))
                state_conn.execute(
                    "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                    "VALUES (?, ?, 'supersedes', NULL)",
                    (mid, str(old_id)),
                )
                state_conn.execute(
                    "UPDATE memory_state SET status = 'superseded' WHERE id = ?",
                    (str(old_id),),
                )
            for e in edges:
                if isinstance(e, dict) and "target_id" in e and "relation" in e:
                    state_conn.execute(
                        "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                        "VALUES (?, ?, ?, ?)",
                        (mid, str(e["target_id"]), str(e["relation"]), e.get("reason")),
                    )
            fm_syn_sources = meta.get("synthesis_sources") or []
            if kind == "synthesis" and isinstance(fm_syn_sources, list):
                for item in fm_syn_sources:
                    if isinstance(item, dict) and item.get("source_id"):
                        src_id = str(item["source_id"])
                        state_conn.execute(
                            "INSERT OR REPLACE INTO synthesis_sources("
                            "synthesis_id, source_id, source_hash_at_build, is_stale) "
                            "VALUES (?, ?, ?, 0)",
                            (mid, src_id, str(item.get("source_hash") or "")),
                        )
                        state_conn.execute(
                            "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                            "VALUES (?, ?, 'derived_from', 'synthesis source')",
                            (mid, src_id),
                        )
            bodies[mid] = body
            scanned += 1

    # 파일 스캔 정렬 순서와 무관하게 supersedes 대상은 항상 superseded로 확정(이전 리비전 active 부활 방지)
    for tid in superseded_targets:
        state_conn.execute(
            "UPDATE memory_state SET status = 'superseded' WHERE id = ? AND status = 'active'",
            (tid,),
        )

    # v0.7: state_snapshot.json 적용 (v0.6 순서 역전 버그 수정: 스냅샷 → 사이드카 → 원장 → 이벤트)
    snapshot_applied = False
    snapshot_corrupt = False
    snap_path = state_snapshot_path(paths)
    if snap_path.exists():
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            if isinstance(snap, dict) and str(snap.get("schema_version")) == "2":
                _expected_ck = snap.get("checksum")
                if not isinstance(_expected_ck, str) or not hmac.compare_digest(
                    _expected_ck, snapshot_checksum(snap)
                ):
                    raise ValueError("snapshot checksum mismatch")
            else:
                # v0.10(3차 점검): schema 1(체크섬 없음)은 다운그레이드 우회이므로 거부하고 이벤트 폴백
                raise ValueError("snapshot schema missing/unsupported (strict schema 2 required)")
            if isinstance(snap, dict):
                for mid, m in (snap.get("memories") or {}).items():
                    if not isinstance(m, dict):
                        continue
                    exists = state_conn.execute(
                        "SELECT 1 FROM memory_state WHERE id = ?", (str(mid),)
                    ).fetchone()
                    if exists is None:
                        continue
                    state_conn.execute(
                        "UPDATE memory_state SET status = ?, trust_level = ?, importance = ?, "
                        "pinned = ?, taint_flags_json = ?, is_stale = ?, confirm_count = ?, "
                        "last_confirmed_at = ?, updated_at = ?, access_count = ?, last_accessed_at = ?, "
                        "decision_json = COALESCE(?, decision_json) "
                        "WHERE id = ?",
                        (
                            str(m.get("status", "active")),
                            str(m.get("trust_level", "user_direct")),
                            float(m.get("importance", 0.5)),
                            int(m.get("pinned", 0)),
                            json.dumps(m.get("taint_flags") or [], ensure_ascii=False),
                            int(m.get("is_stale", 0)),
                            int(m.get("confirm_count", 0)),
                            m.get("last_confirmed_at"),
                            int(m.get("updated_at") or now_ts),
                            int(m.get("access_count", 0)),
                            m.get("last_accessed_at"),
                            str(m.get("decision_json")) if isinstance(m.get("decision_json"), str) else None,
                            str(mid),
                        ),
                    )
                for t in snap.get("tombstones") or []:
                    if isinstance(t, list) and len(t) >= 6:
                        state_conn.execute(
                            "INSERT OR REPLACE INTO tombstones(id, scope, content_hash, reason, "
                            "purged_artifacts_json, deleted_at) VALUES (?, ?, ?, ?, ?, ?)",
                            (str(t[0]), str(t[1]), t[2], str(t[3]), str(t[4]), int(t[5])),
                        )
                for pc in snap.get("profile_changes") or []:
                    if isinstance(pc, list) and len(pc) >= 3:
                        state_conn.execute(
                            "INSERT OR REPLACE INTO profile_changes(version, memory_id, changed_at) "
                            "VALUES (?, ?, ?)",
                            (int(pc[0]), str(pc[1]), int(pc[2])),
                        )
                for e in snap.get("edges") or []:
                    if isinstance(e, list) and len(e) >= 3:
                        src_ok = state_conn.execute(
                            "SELECT 1 FROM memory_state WHERE id = ?", (str(e[0]),)
                        ).fetchone()
                        if src_ok is not None:
                            state_conn.execute(
                                "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                                "VALUES (?, ?, ?, ?)",
                                (str(e[0]), str(e[1]), str(e[2]), e[3] if len(e) > 3 else None),
                            )
                for ss in snap.get("synthesis_sources") or []:
                    if isinstance(ss, list) and len(ss) >= 4:
                        syn_ok = state_conn.execute(
                            "SELECT 1 FROM memory_state WHERE id = ?", (str(ss[0]),)
                        ).fetchone()
                        if syn_ok is not None:
                            state_conn.execute(
                                "INSERT OR REPLACE INTO synthesis_sources("
                                "synthesis_id, source_id, source_hash_at_build, is_stale) "
                                "VALUES (?, ?, ?, ?)",
                                (str(ss[0]), str(ss[1]), str(ss[2]), int(ss[3])),
                            )
                snapshot_applied = True
            else:
                snapshot_corrupt = True
        except Exception:
            snapshot_applied = False
            snapshot_corrupt = True

    # v0.7: tombstone 사이드카 적용 — 스냅샷 이후에 적용해야 오래된 스냅샷이 archived를 active로 덮지 않는다
    sidecars_applied = 0
    for sc in load_tombstone_sidecars(paths.vault_dir):
        mid = str(sc.get("id"))
        status = str(sc.get("status"))
        ts = int(sc.get("retired_at") or now_ts)
        row = state_conn.execute(
            "SELECT scope, content_hash FROM memory_state WHERE id = ?", (mid,)
        ).fetchone()
        if row is None:
            continue
        state_conn.execute(
            "UPDATE memory_state SET status = ?, updated_at = ? WHERE id = ?",
            (status, ts, mid),
        )
        state_conn.execute(
            "INSERT OR REPLACE INTO tombstones(id, scope, content_hash, reason, deleted_at) "
            "VALUES (?, ?, ?, 'retired', ?)",
            (mid, str(row["scope"]), row["content_hash"], ts),
        )
        sidecars_applied += 1

    # v0.7: vault/_edges.jsonl 원장 적용 (NOOP 부착 등 Vault frontmatter에 없는 엣지 감사·복구)
    ledger_edges_applied = 0
    for le in load_edge_ledger(paths.vault_dir):
        src, tid = str(le.get("source_id", "")), str(le.get("target_id", ""))
        rel = str(le.get("relation", ""))
        if not src or not tid or rel not in ("contradicts", "derived_from", "depends_on"):
            continue
        if state_conn.execute("SELECT 1 FROM memory_state WHERE id = ?", (src,)).fetchone() is None:
            continue
        if state_conn.execute("SELECT 1 FROM memory_state WHERE id = ?", (tid,)).fetchone() is None:
            continue
        cur = state_conn.execute(
            "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) VALUES (?, ?, ?, ?)",
            (src, tid, rel, le.get("reason")),
        )
        if cur.rowcount == 1:
            ledger_edges_applied += 1

    events_replayed = 0
    events_skipped = 0
    events_checksum_failed = 0
    events_legacy_lines = 0
    max_profile_ver = int(snap.get("profile_version", 0)) if snapshot_applied else 0
    # v0.7: 스냅샷이 적용되지 않았으면(손상/누락) 아카이브 이벤트를 시간순으로 재생해 폴백
    event_files: list[Path] = []
    if not snapshot_applied:
        def _archive_key(p: Path) -> tuple[int, int]:
            rest = p.name[len("state_events.") : -len(".jsonl")]
            parts = rest.split("_")
            try:
                return (int(parts[0]), int(parts[1]) if len(parts) > 1 else 0)
            except ValueError:
                return (0, 0)

        event_files.extend(sorted(paths.home.glob("state_events.*.jsonl"), key=_archive_key))
    if paths.state_events_path.exists():
        event_files.append(paths.state_events_path)
    event_entries: list[tuple[str, bool]] = []
    for evf in event_files:
        try:
            lines = evf.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        is_current_evfile = evf == paths.state_events_path
        event_entries.extend((ln, is_current_evfile) for ln in lines)
    events_files_replayed = len(event_files)
    if event_entries:
        for line, is_current_evfile in event_entries:
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
                if not isinstance(ev, dict):
                    raise ValueError("event line is not a JSON object")
            except Exception:
                # 손상/트렁케이트된 줄 하나로 전체 복구가 중단되지 않도록 건너뛰고 집계
                events_skipped += 1
                continue
            # v0.6 체크섬 검증 (체크섬 없는 구버전 줄은 레거시로 수용)
            if "checksum" in ev:
                expected = ev.get("checksum")
                if not isinstance(expected, str) or not hmac.compare_digest(expected, event_checksum(ev)):
                    events_checksum_failed += 1
                    events_skipped += 1
                    continue
            else:
                # v0.8: 스냅샷이 존재하는 홈의 현재 이벤트 파일은 모두 체크섬 형식이어야 한다
                # (체크섬 키를 지우는 다운그레이드 우회 차단). 아카이브 폴백의 레거시 줄은 계속 수용.
                if is_current_evfile and snap_path.exists():
                    events_checksum_failed += 1
                    events_skipped += 1
                    continue
                events_legacy_lines += 1
            ev_type = str(ev.get("event_type", ""))
            mid = str(ev.get("id", ""))
            fields = ev.get("fields") or {}
            ts = int(ev.get("ts") or now_ts)

            if ev_type == "CREATE":
                if "trust_level" in fields:
                    state_conn.execute(
                        "UPDATE memory_state SET trust_level = ?, updated_at = ? WHERE id = ?",
                        (str(fields["trust_level"]), ts, mid),
                    )
                if "importance" in fields:
                    state_conn.execute(
                        "UPDATE memory_state SET importance = ?, updated_at = ? WHERE id = ?",
                        (float(fields["importance"]), ts, mid),
                    )
                if "taint_flags" in fields:
                    state_conn.execute(
                        "UPDATE memory_state SET taint_flags_json = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(fields["taint_flags"], ensure_ascii=False), ts, mid),
                    )
            elif ev_type == "SUPERSEDE":
                old_id = fields.get("old_id")
                if old_id:
                    state_conn.execute(
                        "UPDATE memory_state SET status = 'superseded', updated_at = ? WHERE id = ?",
                        (ts, str(old_id)),
                    )
                if "trust_level" in fields:
                    state_conn.execute(
                        "UPDATE memory_state SET trust_level = ?, updated_at = ? WHERE id = ?",
                        (str(fields["trust_level"]), ts, mid),
                    )
                if "importance" in fields:
                    state_conn.execute(
                        "UPDATE memory_state SET importance = ?, updated_at = ? WHERE id = ?",
                        (float(fields["importance"]), ts, mid),
                    )
                if "pinned" in fields:
                    state_conn.execute(
                        "UPDATE memory_state SET pinned = ?, updated_at = ? WHERE id = ?",
                        (int(fields["pinned"]), ts, mid),
                    )
                if "taint_flags" in fields:
                    state_conn.execute(
                        "UPDATE memory_state SET taint_flags_json = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(fields["taint_flags"], ensure_ascii=False), ts, mid),
                    )
            elif ev_type == "STATUS_CHANGE":
                new_status = fields.get("status")
                if new_status:
                    state_conn.execute(
                        "UPDATE memory_state SET status = ?, updated_at = ? WHERE id = ?",
                        (str(new_status), ts, mid),
                    )
                    if new_status in ("archived", "expired"):
                        row = state_conn.execute(
                            "SELECT scope, content_hash FROM memory_state WHERE id = ?", (mid,)
                        ).fetchone()
                        if row is not None:
                            state_conn.execute(
                                "INSERT OR REPLACE INTO tombstones(id, scope, content_hash, reason, deleted_at) "
                                "VALUES (?, ?, ?, 'retired', ?)",
                                (mid, row["scope"], row["content_hash"], ts),
                            )
            elif ev_type == "PIN_CHANGE":
                pinned = int(fields.get("pinned", 0))
                state_conn.execute(
                    "UPDATE memory_state SET pinned = ?, updated_at = ? WHERE id = ?",
                    (pinned, ts, mid),
                )
            elif ev_type == "EDGE_ADD":
                for e in fields.get("edges") or []:
                    if isinstance(e, dict) and e.get("target_id") and e.get("relation"):
                        src_ok = state_conn.execute(
                            "SELECT 1 FROM memory_state WHERE id = ?", (mid,)
                        ).fetchone()
                        if src_ok is not None:
                            state_conn.execute(
                                "INSERT OR IGNORE INTO memory_edges(source_id, target_id, relation, reason) "
                                "VALUES (?, ?, ?, ?)",
                                (mid, str(e["target_id"]), str(e["relation"]), e.get("reason")),
                            )
            elif ev_type == "PURGE":
                state_conn.execute("DELETE FROM memory_edges WHERE target_id = ?", (mid,))
                state_conn.execute("DELETE FROM memory_state WHERE id = ?", (mid,))
                state_conn.execute(
                    "INSERT OR REPLACE INTO tombstones(id, scope, content_hash, reason, purged_artifacts_json, deleted_at) "
                    "VALUES (?, ?, NULL, 'purged', ?, ?)",
                    (mid, str(fields.get("scope", "unknown")), json.dumps(fields.get("purged_artifacts", [])), ts),
                )

            # P2: profile_changes 원래 버전 번호를 그대로 복원해 클라이언트 changed_pinned_ids 누락 방지
            if "profile_version" in fields:
                p_ver = int(fields["profile_version"])
                max_profile_ver = max(max_profile_ver, p_ver)
                state_conn.execute(
                    "INSERT OR REPLACE INTO profile_changes(version, memory_id, changed_at) VALUES (?, ?, ?)",
                    (p_ver, mid, ts),
                )
            elif ev_type == "PIN_CHANGE":
                state_conn.execute(
                    "INSERT INTO profile_changes(memory_id, changed_at) VALUES (?, ?)",
                    (mid, ts),
                )
            events_replayed += 1

    # v0.7: purge된 타깃을 가리키는 dangling edge 정리 (Vault frontmatter/원장/스냅샷 잔존분 포함)
    state_conn.execute(
        "DELETE FROM memory_edges WHERE target_id NOT IN (SELECT id FROM memory_state)"
    )
    state_conn.execute(
        "DELETE FROM memory_edges WHERE source_id NOT IN (SELECT id FROM memory_state)"
    )

    row_ver = state_conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM profile_changes").fetchone()
    restored_ver = max(max_profile_ver, int(row_ver["v"]) if row_ver is not None else 0)
    state_conn.execute(
        "INSERT INTO daemon_meta(key, value) VALUES ('profile_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(restored_ver),),
    )

    active_count = 0
    archive_count = 0
    for r in state_conn.execute("SELECT * FROM memory_state").fetchall():
        mid = str(r["id"])
        body = compose_index_body(bodies.get(mid, ""), json.loads(str(r["decision_json"] or "{}")))
        if r["status"] == "active" and r["integrity_status"] == "ok":
            emb = (
                provider.embed(f"{r['summary']}\n{body}".strip()) if vec_loaded else None
            )
            upsert_active_memory(
                index_conn,
                memory_id=mid,
                logical_id=str(r["logical_id"]),
                kind=str(r["kind"]),
                atom_type=r["type"],
                scope=str(r["scope"]),
                is_stale=int(r["is_stale"]),
                summary=str(r["summary"]),
                body_text=body,
                content_hash=str(r["content_hash"]),
                updated_at=int(r["updated_at"]),
                vec_loaded=vec_loaded,
                embedding=emb,
            )
            active_count += 1
        elif r["status"] in ("superseded", "expired", "archived"):
            move_to_archive_index(
                index_conn,
                memory_id=mid,
                scope=str(r["scope"]),
                status=str(r["status"]),
                summary=str(r["summary"]),
                body_text=body,
                event_time=int(r["event_time"]),
                vec_loaded=vec_loaded,
            )
            archive_count += 1

    state_conn.close()
    index_conn.close()

    for base_db, new_db in ((paths.state_db_path, new_state_path), (paths.index_db_path, new_index_path)):
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(base_db) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.replace(new_db, base_db)

    # v0.6: 복구 완료 후 스냅샷 생성 + 이벤트 로테이션(아카이브 보존)
    compaction: dict[str, Any] = {"snapshot_written": False, "rotated": False, "archived_to": None}
    try:
        comp_conn = connect_state_db(paths.state_db_path)
        try:
            compaction = compact_events(paths, comp_conn, force=True, now_ts=now_ts)
        finally:
            comp_conn.close()
    except Exception:
        pass

    return {
        "status": "rebuilt",
        "vault_files_scanned": scanned,
        "sidecars_applied": sidecars_applied,
        "ledger_edges_applied": ledger_edges_applied,
        "snapshot_applied": snapshot_applied,
        "snapshot_corrupt": snapshot_corrupt,
        "events_files_replayed": events_files_replayed,
        "events_replayed": events_replayed,
        "active_indexed": active_count,
        "archive_indexed": archive_count,
        "profile_version": restored_ver,
        "events_skipped": events_skipped,
        "events_checksum_failed": events_checksum_failed,
        "events_legacy_lines": events_legacy_lines,
        "compaction": compaction,
        "embedding_model_id": model_id,
        "embedding_dim": dim,
        "vec_loaded": vec_loaded,
    }


def list_quarantined_files(paths: MemBridgePaths) -> list[str]:
    q_dir = paths.vault_dir / "_quarantine"
    if not q_dir.exists():
        return []
    return sorted(p.name for p in q_dir.glob("*.md"))


def import_quarantined_file(
    tx: TransactionManager,
    *,
    filename: str,
    default_scope: str = "global/user",
) -> dict[str, Any]:
    """vault/_quarantine/<filename>을 Pre-WAL 정제·마스킹 후 정상 기억으로 가져오기(import)."""
    q_path = tx.paths.vault_dir / "_quarantine" / filename
    if not q_path.exists():
        return {"status": "not_found", "filename": filename}

    meta, body = parse_vault_markdown(q_path)
    scope = str(meta.get("scope") or default_scope)
    raw_summary = str(meta.get("summary") or (body.splitlines()[0] if body.splitlines() else q_path.stem))
    kind = str(meta.get("kind") or "atom")
    atom_type = meta.get("type") or ("semantic" if kind == "atom" else None)
    decision_raw = meta.get("decision") if kind == "decision" else None

    clean_summary, masked_s = sanitize_for_wal(raw_summary)
    clean_body, masked_b = sanitize_for_wal(body or raw_summary)

    draft = MemoryDraft(
        scope=scope,
        summary=clean_summary,
        body=clean_body,
        kind=kind,  # type: ignore[arg-type]
        atom_type=atom_type,  # type: ignore[arg-type]
        trust_level="user_direct",
        decision=decision_raw if isinstance(decision_raw, dict) else None,
    )
    res = tx.commit_add(
        draft,
        idempotency_key=f"quarantine_import:{filename}:{sha256_file(q_path)}",
        source_channel="cli",
    )
    q_path.unlink()
    return {
        "status": "imported",
        "filename": filename,
        "memory_id": res.memory_id,
        "scope": scope,
        "masked_kinds": sorted(set(masked_s + masked_b)),
    }


def discard_quarantined_file(paths: MemBridgePaths, *, filename: str) -> dict[str, Any]:
    q_path = paths.vault_dir / "_quarantine" / filename
    if not q_path.exists():
        return {"status": "not_found", "filename": filename}
    q_path.unlink()
    return {"status": "discarded", "filename": filename}
