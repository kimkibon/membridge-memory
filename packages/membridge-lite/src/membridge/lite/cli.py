from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

from membridge.config import MemBridgePaths
from membridge.daemon.lockfile import DaemonLockError, ExclusiveFileLock
from membridge.daemon.profile_renderer import render_core_profile
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.transactions import ConflictError, ScopeForbiddenError, new_ulid
from membridge.models import MemoryDraft
from membridge.retrieval.search import (
    find_conflict_candidates,
    get_memory,
    recall_index,
    search_archive,
)
from membridge.security.pre_wal import sanitize_for_wal


def _allowed_scopes(project_id: str, agent_id: str) -> set[str]:
    return {"global/user", f"project/{project_id}", f"agent/{agent_id}"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="membridge-lite",
        description="MemBridge Lite CLI (daemon-less local memory interface for agent skills)",
    )
    parser.add_argument("--home", default=os.environ.get("MEMBRIDGE_HOME", "~/.membridge"))
    parser.add_argument("--project", default=os.environ.get("MEMBRIDGE_PROJECT", Path.cwd().name))
    parser.add_argument("--agent", default=os.environ.get("MEMBRIDGE_AGENT", "lite"))
    parser.add_argument(
        "--approve-token",
        default=None,
        help="Admin token required for purge/pin when the home carries admin.token (Full-mode home)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_recall = sub.add_parser("recall", help="Step 1: Search active memories (pre-filtered RRF + contradicts)")
    p_recall.add_argument("query")
    p_recall.add_argument("--limit", type=int, default=10)
    p_recall.add_argument("--kind", action="append", default=None)

    p_get = sub.add_parser("get", help="Step 2: Load full body for specific memory IDs")
    p_get.add_argument("ids", nargs="+")

    p_rem = sub.add_parser("remember", help="Add a new memory (masked via Pre-WAL; checks conflicts first)")
    p_rem.add_argument("--summary", required=True)
    p_rem.add_argument("--body", default=None)
    p_rem.add_argument("--scope", default=None, help="Defaults to project/<project>; use global/user for global")
    p_rem.add_argument("--importance", type=float, default=0.5)
    p_rem.add_argument("--valid-until", type=int, default=None)
    p_rem.add_argument("--force", action="store_true", help="Commit even if similar active memories exist")

    p_rev = sub.add_parser("revise", help="Supersede an existing active memory")
    p_rev.add_argument("target_id")
    p_rev.add_argument("--summary", required=True)
    p_rev.add_argument("--body", required=True)
    p_rev.add_argument("--reason", default="updated via membridge-lite")
    p_rev.add_argument("--request-id", default=None)
    p_rev.add_argument("--valid-until", type=int, default=None)

    p_ret = sub.add_parser("retire", help="Archive or expire an active memory")
    p_ret.add_argument("target_id")
    p_ret.add_argument("--reason", default="retired via membridge-lite")
    p_ret.add_argument("--status", choices=("archived", "expired"), default="archived")
    p_ret.add_argument("--request-id", default=None)

    p_arch = sub.add_parser("archive", help="Search archived/superseded/expired memories")
    p_arch.add_argument("query")
    p_arch.add_argument("--limit", type=int, default=5)
    p_arch.add_argument("--no-superseded", action="store_true")

    p_pin = sub.add_parser("pin", help="Pin or unpin a memory and refresh CORE_PROFILE.md")
    p_pin.add_argument("memory_id")
    p_pin.add_argument("--unpin", action="store_true")

    sub.add_parser("profile", help="Render CORE_PROFILE.md and print its path and contents")
    sub.add_parser("verify", help="Verify Vault file integrity without overwriting originals")
    sub.add_parser("gc", help="Run expiration and active-limit GC for active project and global scopes")

    p_purge = sub.add_parser("purge", help="Cascading delete of a memory ID (zero residual bytes)")
    p_purge.add_argument("memory_id")

    return parser


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def app(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    home = Path(args.home).expanduser()
    paths = MemBridgePaths(home)
    scopes = _allowed_scopes(args.project, args.agent)

    # Full 홈(admin.token 존재)에서는 고위험 명령에 동일한 승인 토큰을 요구해 Lite 우회를 차단
    if args.command in ("purge", "pin"):
        token_file = home / "admin.token"
        if token_file.exists():
            expected = token_file.read_text(encoding="utf-8").strip()
            provided = (args.approve_token or "").strip()
            if not expected or not provided or not hmac.compare_digest(provided, expected):
                _print_json(
                    {
                        "status": "error",
                        "code": "APPROVE_TOKEN_REQUIRED",
                        "hint": "admin.token exists (Full-mode home): pass --approve-token for purge/pin.",
                    }
                )
                return 2

    # I3/I7: 데몬 또는 다른 Lite 호출과의 동시 쓰기 방지 — 동일 writer 락을 획득(최대 5초 대기)
    lock = ExclusiveFileLock(paths.run_dir / "membridged.lock")
    try:
        lock.acquire(timeout=5.0)
    except DaemonLockError:
        _print_json(
            {
                "status": "error",
                "code": "DAEMON_RUNNING",
                "hint": "membridged or another membridge-lite holds the writer lock. Stop the daemon or retry.",
            }
        )
        return 5

    daemon: Optional[MemBridgeDaemon] = None
    try:
        daemon = MemBridgeDaemon(paths)
        if args.command == "recall":
            items = recall_index(
                daemon.state_conn,
                daemon.tx.index_conn,
                query=args.query,
                allowed_scopes=scopes,
                kinds=args.kind,
                limit=args.limit,
                vec_loaded=daemon.tx.vec_loaded,
                embedding_provider=daemon.embedding_provider,
            )
            _print_json({"status": "ok", "items": items})
            return 0

        if args.command == "get":
            docs = get_memory(
                daemon.state_conn,
                paths.vault_dir,
                ids=args.ids,
                allowed_scopes=scopes,
                index_conn=daemon.tx.index_conn,
                vec_loaded=daemon.tx.vec_loaded,
            )
            _print_json({"status": "ok", "memories": docs})
            return 0

        if args.command == "remember":
            target_scope = args.scope or f"project/{args.project}"
            if target_scope not in scopes:
                raise ScopeForbiddenError(f"FORBIDDEN_SCOPE: {target_scope}")

            clean_summary, masked_s = sanitize_for_wal(args.summary)
            raw_body = args.body if args.body is not None else args.summary
            clean_body, masked_b = sanitize_for_wal(raw_body)

            if not args.force:
                conflicts = find_conflict_candidates(
                    daemon.tx.index_conn,
                    content=clean_summary,
                    allowed_scopes=scopes,
                    limit=3,
                )
                if conflicts:
                    _print_json(
                        {
                            "status": "needs_revise",
                            "conflict_target_ids": [c["id"] for c in conflicts],
                            "conflicts": conflicts,
                            "hint": "Use `membridge-lite revise <target_id>` or retry with --force.",
                        }
                    )
                    return 0

            idem_hash = hashlib.sha256(f"{target_scope}:{clean_summary}:{clean_body}".encode("utf-8")).hexdigest()[:16]
            res = daemon.tx.commit_add(
                MemoryDraft(
                    scope=target_scope,
                    summary=clean_summary,
                    body=clean_body,
                    trust_level="user_direct",
                    importance=args.importance,
                    valid_until=args.valid_until,
                ),
                idempotency_key=f"lite_add:{idem_hash}",
                source_channel="cli",
            )
            _print_json(
                {
                    "status": res.status,
                    "memory_id": res.memory_id,
                    "idempotent_replay": res.idempotent_replay,
                    "masked_kinds": sorted(set(masked_s + masked_b)),
                }
            )
            return 0

        if args.command == "revise":
            clean_summary, masked_s = sanitize_for_wal(args.summary)
            clean_body, masked_b = sanitize_for_wal(args.body)
            req_id = args.request_id or f"lite_rev_{new_ulid()}"
            res = daemon.tx.revise_memory(
                request_id=req_id,
                target_id=args.target_id,
                new_summary=clean_summary,
                new_body=clean_body,
                reason=args.reason,
                allowed_scopes=scopes,
                trust_level="user_requested_revision",
                valid_until=args.valid_until,
                source_channel="cli",
            )
            _print_json(
                {
                    "status": res.status,
                    "old_id": args.target_id,
                    "new_id": res.memory_id,
                    "idempotent_replay": res.idempotent_replay,
                    "masked_kinds": sorted(set(masked_s + masked_b)),
                }
            )
            return 0

        if args.command == "retire":
            req_id = args.request_id or f"lite_ret_{new_ulid()}"
            res = daemon.tx.retire_memory(
                request_id=req_id,
                target_id=args.target_id,
                reason=args.reason,
                allowed_scopes=scopes,
                target_status=args.status,
                source_channel="cli",
            )
            _print_json({"status": "ok", "id": res.memory_id, "new_status": res.status})
            return 0

        if args.command == "archive":
            items = search_archive(
                daemon.tx.index_conn,
                query=args.query,
                allowed_scopes=scopes,
                include_superseded=not args.no_superseded,
                limit=args.limit,
            )
            _print_json({"status": "ok", "items": items})
            return 0

        if args.command == "pin":
            res = daemon.set_pinned(args.memory_id, not args.unpin)
            profile_path = render_core_profile(
                paths,
                daemon.state_conn,
                project_id=args.project,
                global_pinned_budget=daemon.config.profile.global_pinned_budget,
                project_pinned_budget=daemon.config.profile.project_pinned_budget,
                snapshot_budget=daemon.config.profile.snapshot_budget,
                total_token_budget=daemon.config.profile.total_token_budget,
            )
            _print_json({**res, "profile_path": str(profile_path)})
            return 0

        if args.command == "profile":
            profile_path = render_core_profile(
                paths,
                daemon.state_conn,
                project_id=args.project,
                global_pinned_budget=daemon.config.profile.global_pinned_budget,
                project_pinned_budget=daemon.config.profile.project_pinned_budget,
                snapshot_budget=daemon.config.profile.snapshot_budget,
                total_token_budget=daemon.config.profile.total_token_budget,
            )
            _print_json(
                {
                    "status": "ok",
                    "profile_path": str(profile_path),
                    "content": profile_path.read_text(encoding="utf-8"),
                }
            )
            return 0

        if args.command == "verify":
            _print_json(daemon.verify_vault())
            return 0

        if args.command == "gc":
            _print_json(
                {
                    "global": daemon.run_gc_for_scope("global/user"),
                    "project": daemon.run_gc_for_scope(f"project/{args.project}"),
                }
            )
            return 0

        if args.command == "purge":
            _print_json(daemon.tx.purge_memory(args.memory_id))
            return 0

    except ScopeForbiddenError as exc:
        _print_json({"status": "error", "code": "FORBIDDEN_SCOPE", "message": str(exc)})
        return 3
    except ConflictError as exc:
        _print_json({"status": "error", "code": "CONFLICT", "message": str(exc)})
        return 4
    except sqlite3.OperationalError as exc:
        _print_json({"status": "error", "code": "DB_BUSY", "message": str(exc)[:200]})
        return 6
    finally:
        if daemon is not None:
            daemon.close()
        lock.release()
    return 1


if __name__ == "__main__":
    raise SystemExit(app())
