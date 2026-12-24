from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Iterable, Optional

from membridge.config import MemBridgePaths, ProfileConfig
from membridge.security.pre_wal import escape_context_tags
from membridge.storage.vault import scope_to_slug


def estimate_tokens(text: str) -> int:
    """보수적 토큰 추정기 (한/영 혼합 기준 문자 2.5자당 ~1토큰)."""
    if not text:
        return 0
    return max(1, int(len(text) / 2.5) + 1)


def _fit_lines_to_budget(lines: list[str], token_budget: int) -> list[str]:
    selected: list[str] = []
    used = 0
    for line in lines:
        cost = estimate_tokens(line)
        if used + cost > token_budget:
            break
        selected.append(line)
        used += cost
    return selected


def get_profile_version(state_conn: sqlite3.Connection) -> int:
    row = state_conn.execute(
        "SELECT value FROM daemon_meta WHERE key = 'profile_version'"
    ).fetchone()
    return int(row["value"]) if row is not None else 0


def get_changed_pinned_since(state_conn: sqlite3.Connection, since_version: int) -> list[str]:
    rows = state_conn.execute(
        "SELECT DISTINCT memory_id FROM profile_changes WHERE version > ? ORDER BY version ASC",
        (since_version,),
    ).fetchall()
    return [str(r["memory_id"]) for r in rows]


def render_core_profile(
    paths: MemBridgePaths,
    state_conn: sqlite3.Connection,
    *,
    project_id: str,
    global_pinned_budget: int = 250,
    project_pinned_budget: int = 400,
    snapshot_budget: int = 400,
    synthesis_budget: int = 300,
    total_token_budget: Optional[int] = None,
) -> Path:
    """~/.membridge/profiles/<project_slug>/CORE_PROFILE.md 분할 예산 렌더링 (Ch.5 §2).

    total_token_budget이 주어지면 고정 헤더/전역·프로젝트 핀을 제외한 잔여 예산으로
    스냅샷 예산을 추가 제한해 전체 프로필이 총 예산을 넘지 않도록 한다.
    """
    project_scope = f"project/{project_id}"
    slug = scope_to_slug(project_id)
    out_dir = paths.profiles_dir / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "CORE_PROFILE.md"

    profile_version = get_profile_version(state_conn)
    pending_cnt = int(
        state_conn.execute(
            "SELECT COUNT(*) AS c FROM pending_revisions WHERE status = 'pending'"
        ).fetchone()["c"]
    )
    tampered_cnt = int(
        state_conn.execute(
            "SELECT COUNT(*) AS c FROM memory_state WHERE integrity_status != 'ok'"
        ).fetchone()["c"]
    )
    quarantine_dir = paths.vault_dir / "_quarantine"
    quarantine_cnt = len(list(quarantine_dir.glob("*.md"))) if quarantine_dir.exists() else 0

    g_rows = state_conn.execute(
        """
        SELECT id, summary FROM memory_state
        WHERE scope = 'global/user' AND status = 'active' AND integrity_status = 'ok' AND pinned = 1
          AND trust_level != 'external_untrusted'
          AND (taint_flags_json IS NULL OR TRIM(taint_flags_json) IN ('[]', '', 'null'))
        ORDER BY importance DESC, updated_at DESC
        """
    ).fetchall()
    g_lines = [f"- [{r['id']}] {escape_context_tags(str(r['summary']))}" for r in g_rows]
    g_fitted = _fit_lines_to_budget(g_lines, global_pinned_budget)

    p_rows = state_conn.execute(
        """
        SELECT id, summary FROM memory_state
        WHERE scope = ? AND status = 'active' AND integrity_status = 'ok' AND pinned = 1
          AND trust_level != 'external_untrusted'
          AND (taint_flags_json IS NULL OR TRIM(taint_flags_json) IN ('[]', '', 'null'))
        ORDER BY importance DESC, updated_at DESC
        """,
        (project_scope,),
    ).fetchall()
    p_lines = [f"- [{r['id']}] {escape_context_tags(str(r['summary']))}" for r in p_rows]
    p_fitted = _fit_lines_to_budget(p_lines, project_pinned_budget)

    syn_rows = state_conn.execute(
        """
        SELECT id, summary, is_stale FROM memory_state
        WHERE kind = 'synthesis' AND scope IN (?, 'global/user')
          AND status = 'active' AND integrity_status = 'ok'
          AND trust_level != 'external_untrusted'
          AND (taint_flags_json IS NULL OR TRIM(taint_flags_json) IN ('[]', '', 'null'))
        ORDER BY is_stale ASC, importance DESC, updated_at DESC
        LIMIT 5
        """,
        (project_scope,),
    ).fetchall()
    syn_lines = [
        f"- {'(stale) ' if int(r['is_stale']) else ''}[{r['id']}] "
        f"{escape_context_tags(str(r['summary']))}"
        for r in syn_rows
    ]
    syn_fitted = _fit_lines_to_budget(syn_lines, synthesis_budget)

    snap_rows = state_conn.execute(
        """
        SELECT id, kind, summary FROM memory_state
        WHERE scope = ? AND status = 'active' AND integrity_status = 'ok' AND pinned = 0
          AND trust_level != 'external_untrusted'
          AND (taint_flags_json IS NULL OR TRIM(taint_flags_json) IN ('[]', '', 'null'))
        ORDER BY CASE WHEN kind = 'moc' THEN 0 ELSE 1 END, importance DESC, updated_at DESC
        LIMIT 10
        """,
        (project_scope,),
    ).fetchall()
    s_lines = [
        f"- ({r['kind']}) [{r['id']}] {escape_context_tags(str(r['summary']))}" for r in snap_rows
    ]
    effective_snapshot_budget = snapshot_budget
    if total_token_budget is not None:
        fixed_cost = (
            estimate_tokens(f"# MemBridge Core Profile (profile_version={profile_version})")
            + estimate_tokens(
                f"> Scope: `global/user` + `{project_scope}` | Rule: Always prefer newer Pull (MCP) results over this snapshot."
            )
            + estimate_tokens("## Global Pinned")
            + estimate_tokens("## Project Pinned")
            + estimate_tokens("## Judgment Criteria (synthesis)")
            + estimate_tokens("## Project Snapshot")
        )
        used_pinned = sum(estimate_tokens(line) for line in g_fitted) + sum(
            estimate_tokens(line) for line in p_fitted
        ) + sum(estimate_tokens(line) for line in syn_fitted)
        remaining = total_token_budget - fixed_cost - used_pinned
        effective_snapshot_budget = max(0, min(snapshot_budget, remaining))
    s_fitted = _fit_lines_to_budget(s_lines, effective_snapshot_budget)

    alerts: list[str] = []
    if tampered_cnt > 0:
        alerts.append(f"INTEGRITY_ALERT: {tampered_cnt} tampered/missing files blocked.")
    if quarantine_cnt > 0:
        alerts.append(f"QUARANTINE_ALERT: {quarantine_cnt} unregistered files in vault/_quarantine/.")
    if pending_cnt > 0:
        alerts.append(f"PENDING_REVISIONS: {pending_cnt} items awaiting approval.")

    sections = [
        f"# MemBridge Core Profile (profile_version={profile_version})",
        f"> Scope: `global/user` + `{project_scope}` | Rule: Always prefer newer Pull (MCP) results over this snapshot.",
    ]
    if alerts:
        sections.append("\n## Alerts\n" + "\n".join(f"- {a}" for a in alerts))
    sections.append(
        "\n## Global Pinned\n" + ("\n".join(g_fitted) if g_fitted else "- (none)")
    )
    sections.append(
        "\n## Project Pinned\n" + ("\n".join(p_fitted) if p_fitted else "- (none)")
    )
    sections.append(
        "\n## Judgment Criteria (synthesis)\n"
        + ("\n".join(syn_fitted) if syn_fitted else "- (none)")
    )
    sections.append(
        "\n## Project Snapshot\n" + ("\n".join(s_fitted) if s_fitted else "- (none)")
    )

    content = "\n".join(sections).rstrip() + "\n"
    tmp_path = out_dir / f".CORE_PROFILE.{os.getpid()}.tmp"
    with open(tmp_path, "wb") as f:
        f.write(content.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, out_path)
    return out_path


def render_affected_profiles(
    paths: MemBridgePaths,
    state_conn: sqlite3.Connection,
    *,
    scopes: Iterable[str],
    profile_cfg: Optional[ProfileConfig] = None,
) -> list[Path]:
    """변경된 스코프(project/<id> 또는 global/user)에 연관된 모든 프로젝트 CORE_PROFILE.md를 갱신한다."""
    cfg = profile_cfg or ProfileConfig()
    scope_set = set(scopes)
    project_ids: set[str] = set()

    for sc in scope_set:
        if sc.startswith("project/"):
            project_ids.add(sc[len("project/") :])

    if "global/user" in scope_set:
        # 전역 변경은 모든 프로젝트 프로필에 반영된다
        rows = state_conn.execute(
            "SELECT DISTINCT scope FROM memory_state WHERE scope LIKE 'project/%'"
        ).fetchall()
        for r in rows:
            sc = str(r["scope"])
            if sc.startswith("project/"):
                project_ids.add(sc[len("project/") :])
        if not project_ids:
            project_ids.add("default")
    elif not project_ids:
        # cycle 4: domain/* · agent/* 변경은 프로젝트 프로필과 무관하다.
        # (기존 동작은 모든 project/* 프로필을 다시 렌더해 assistant 세션에 타 프로젝트
        #  프로필 경로가 노출되는 문제가 있었다 — 도메인 스코프만으로는 프로필을 렌더하지 않는다.)
        return []

    rendered: list[Path] = []
    for pid in sorted(project_ids):
        rendered.append(
            render_core_profile(
                paths,
                state_conn,
                project_id=pid,
                global_pinned_budget=cfg.global_pinned_budget,
                project_pinned_budget=cfg.project_pinned_budget,
                snapshot_budget=cfg.snapshot_budget,
                total_token_budget=cfg.total_token_budget,
            )
        )
    return rendered
