from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
from pathlib import Path
from typing import Any, Optional

from membridge.config import MemBridgePaths
from membridge.daemon.ipc import DaemonLockError, ExclusiveFileLock, MemBridgeIPCClient
from membridge.daemon.core import MemBridgeDaemon
from membridge.security.gate import approve_pending_revision
from membridge.storage.recovery import (
    discard_quarantined_file,
    import_quarantined_file,
    list_quarantined_files,
    rebuild_state_from_vault_and_events,
)


def _verify_approve_token(
    home: Path,
    provided: Optional[str],
    *,
    allow_insecure_local: bool = False,
) -> bool:
    """Fail-closed 상수시간 승인 토큰 검증 (~/.membridge/admin.token)."""
    token_file = home / "admin.token"
    if not token_file.exists():
        return allow_insecure_local
    expected = token_file.read_text(encoding="utf-8").strip()
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.strip(), expected)


def _try_delegate_to_daemon(
    paths: MemBridgePaths,
    rpc_method: str,
    params: Optional[dict[str, Any]] = None,
    *,
    timeout: float = 30.0,
    raise_rpc_errors: bool = False,
) -> Optional[Any]:
    """데몬이 실행 중이면 IPC로 위임해 _write_lock 직렬화를 보장한다 (느린 작업 대비 timeout 30s).

    raise_rpc_errors=True이면 연결 실패(데몬 없음/죽음)는 None으로 폴백하되,
    데몬이 응답한 RPC 오류(PermissionError/ScopeForbiddenError/ConflictError/RuntimeError)는 그대로 전파한다.
    """
    sock_exists = (paths.run_dir / "membridged.sock").exists()
    port_exists = (paths.run_dir / "membridged.port").exists()
    if not sock_exists and not port_exists:
        return None
    try:
        client = MemBridgeIPCClient.from_run_dir(paths.run_dir)
        return client.call(rpc_method, params or {}, timeout=timeout)
    except PermissionError:
        # 주의: PermissionError는 OSError 하위 클래스이므로 연결 실패보다 먼저 처리해야 한다
        if raise_rpc_errors:
            raise
        return None
    except ConnectionError:
        return None
    except OSError:
        return None
    except Exception:
        if raise_rpc_errors:
            raise
        return None


def _eval_exit_code(result: dict[str, Any], args: argparse.Namespace) -> int:
    failed = False
    for stats in (result.get("sources") or {}).values():
        if int(stats.get("n", 0)) == 0:
            continue
        if args.min_hit5 is not None and float(stats.get("hit_at_5", 0.0)) < float(args.min_hit5):
            failed = True
        if args.min_mrr is not None and float(stats.get("mrr", 0.0)) < float(args.min_mrr):
            failed = True
    result["status"] = "fail" if failed else "pass"
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="membridge", description="MemBridge Admin CLI")
    parser.add_argument("--home", default=os.environ.get("MEMBRIDGE_HOME", "~/.membridge"))
    parser.add_argument("--approve-token", default=None)
    parser.add_argument(
        "--allow-insecure-local",
        action="store_true",
        help="Allow high-risk commands without admin.token on trusted local dev machines",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-token", help="Generate ~/.membridge/admin.token (0600)")
    sub.add_parser("verify", help="Verify Vault file integrity without overwriting originals")
    sub.add_parser("reconcile", help="Run startup reconciliation (quarantine unregistered files)")
    p_flush = sub.add_parser("flush-wal", help="Consume wal/stm_queue.jsonl and commit/queue memories")
    p_flush.add_argument(
        "--retry-deferred",
        action="store_true",
        help="Re-judge records parked in deferred_judge (LLM judge failure/budget/defer)",
    )
    p_flush.add_argument("--limit", type=int, default=50, help="Max deferred records to retry")
    sub.add_parser("gc", help="Run expiration and active-limit GC across all scopes")
    sub.add_parser("rebuild-state", help="Rebuild state.db and index.db from Vault + state_events.jsonl")
    p_reindex = sub.add_parser("reindex", help="Rebuild index.db with the current embedding provider/model (daemon stopped)")
    p_reindex.add_argument("--dry-run", action="store_true", help="Report what would be re-embedded without changing anything")

    p_purge = sub.add_parser("purge", help="Cascading delete of a memory ID")
    p_purge.add_argument("memory_id")

    p_pin = sub.add_parser("pin", help="Pin a memory to CORE_PROFILE.md")
    p_pin.add_argument("memory_id")

    p_unpin = sub.add_parser("unpin", help="Unpin a memory from CORE_PROFILE.md")
    p_unpin.add_argument("memory_id")

    p_approve = sub.add_parser("approve", help="Approve a pending revision")
    p_approve.add_argument("revision_id")
    p_approve.add_argument("--scope", required=True, help="Permitted project scope e.g. project/membridge")

    p_syn = sub.add_parser(
        "synthesize",
        help="Synthesize recurring judgment criteria (kind=synthesis) from decisions; queues for approval",
    )
    p_syn.add_argument("--scope", required=True, help="Scope to synthesize e.g. project/membridge")
    p_syn.add_argument("--dry-run", action="store_true", help="Preview the synthesis candidate without queuing")
    p_syn.add_argument("--limit", type=int, default=0, help="Max decision sources (default 12)")

    p_eval = sub.add_parser(
        "eval",
        help="Evaluate retrieval quality (Hit@1/Hit@5/MRR) on a JSON/JSONL dataset",
    )
    p_eval.add_argument("dataset", help="Path to JSON or JSONL evaluation dataset")
    p_eval.add_argument(
        "--source",
        choices=("active", "archive", "both"),
        default="active",
        help="Evaluate active recall_index (default), search_archive, or both",
    )
    p_eval.add_argument("--limit", type=int, default=10, help="Max candidates per query (min 5)")
    p_eval.add_argument("--min-hit5", type=float, default=None, help="Exit 1 if Hit@5 is below this")
    p_eval.add_argument("--min-mrr", type=float, default=None, help="Exit 1 if MRR is below this")
    p_eval.add_argument("--verbose", action="store_true", help="Include per-query detail rows")

    p_quar = sub.add_parser("quarantine", help="Manage unregistered files in vault/_quarantine/")
    q_sub = p_quar.add_subparsers(dest="q_action", required=True)
    q_sub.add_parser("list", help="List quarantined files")
    q_imp = q_sub.add_parser("import", help="Import a quarantined file into MemBridge")
    q_imp.add_argument("filename")
    q_imp.add_argument("--scope", default="global/user")
    q_disc = q_sub.add_parser("discard", help="Discard a quarantined file")
    q_disc.add_argument("filename")

    return parser


def app(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    home = Path(args.home).expanduser()
    paths = MemBridgePaths(home)

    if args.command == "init-token":
        home.mkdir(parents=True, exist_ok=True)
        token_file = home / "admin.token"
        token = secrets.token_hex(24)
        token_file.write_text(token + "\n", encoding="utf-8")
        if os.name != "nt":
            os.chmod(token_file, 0o600)
        print(json.dumps({"status": "created", "token_file": str(token_file), "token": token}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "quarantine" and args.q_action in ("list", "discard"):
        if args.q_action == "list":
            print(json.dumps({"files": list_quarantined_files(paths)}, ensure_ascii=False, indent=2))
            return 0
        res = discard_quarantined_file(paths, filename=args.filename)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["status"] == "discarded" else 1

    # P1: 검색 품질 회귀 평가 `membridge eval <dataset>` — 데몬이 있으면 IPC로 위임하고,
    # 없으면 아래 오프라인 경로(파일 락 + 데몬 코어)에서 실행한다.
    eval_cases: list[Any] = []
    eval_sources: tuple[str, ...] = ()
    if args.command == "eval":
        from membridge.evaluation import load_eval_dataset

        try:
            eval_cases = load_eval_dataset(Path(args.dataset))
        except Exception as exc:
            print(
                json.dumps(
                    {"error": "EVAL_DATASET_ERROR", "message": str(exc)},
                    ensure_ascii=False,
                )
            )
            return 2
        eval_sources = (
            ("active",)
            if args.source == "active"
            else ("archive",)
            if args.source == "archive"
            else ("active", "archive")
        )
        try:
            delegated = _try_delegate_to_daemon(
                paths,
                "eval_dataset",
                {
                    "cases": [
                        {
                            "query": c.query,
                            "expected_ids": c.expected_ids,
                            "expected_keywords": c.expected_keywords,
                            "scope": c.scope,
                            "kinds": c.kinds,
                            "include_superseded": c.include_superseded,
                        }
                        for c in eval_cases
                    ],
                    "sources": list(eval_sources),
                    "limit": int(args.limit),
                    "verbose": bool(args.verbose),
                },
                timeout=60.0,
                raise_rpc_errors=True,
            )
        except Exception as exc:
            print(
                json.dumps(
                    {"error": "IPC_RPC_FAILED", "message": str(exc)}, ensure_ascii=False
                )
            )
            return 1
        if delegated is not None:
            res = dict(delegated)
            res["dataset"] = str(Path(args.dataset))
            code = _eval_exit_code(res, args)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return code

    # P2 동시성 보호: verify / flush-wal / gc는 실행 중인 membridged가 있으면 IPC로 위임
    ipc_map = {"verify": "verify", "flush-wal": "flush_wal", "gc": "run_gc"}
    if args.command == "flush-wal" and getattr(args, "retry_deferred", False):
        delegated = _try_delegate_to_daemon(
            paths, "flush_wal", {"retry_deferred": True, "limit": int(args.limit)}
        )
        if delegated is not None:
            print(json.dumps(delegated, ensure_ascii=False, indent=2))
            return 0
    elif args.command in ipc_map:
        delegated = _try_delegate_to_daemon(paths, ipc_map[args.command])
        if delegated is not None:
            print(json.dumps(delegated, ensure_ascii=False, indent=2))
            return 0
    if args.command in ("purge", "pin", "unpin", "approve", "synthesize"):
        if not _verify_approve_token(
            home,
            args.approve_token,
            allow_insecure_local=args.allow_insecure_local,
        ):
            print(
                json.dumps(
                    {
                        "error": "APPROVE_TOKEN_REQUIRED",
                        "hint": "Run `membridge init-token` and pass --approve-token <TOKEN> (or --allow-insecure-local for dev).",
                    },
                    ensure_ascii=False,
                )
            )
            return 2

    # v0.8(P1-1): 상주 데몬이 있으면 고위험 관리자 명령도 admin token 인증 RPC로 무중단 위임한다.
    if args.command in ("purge", "pin", "unpin", "approve", "synthesize"):
        admin_params: dict[str, Any] = {"admin_token": args.approve_token}
        if args.command == "synthesize":
            admin_params["scope"] = args.scope
            admin_params["dry_run"] = bool(args.dry_run)
            admin_params["limit"] = int(args.limit)
            rpc_name = "admin_synthesize"
        elif args.command == "purge":
            admin_params["memory_id"] = args.memory_id
            rpc_name = "admin_purge"
        elif args.command in ("pin", "unpin"):
            admin_params["memory_id"] = args.memory_id
            rpc_name = "admin_pin" if args.command == "pin" else "admin_unpin"
        else:
            admin_params["revision_id"] = args.revision_id
            admin_params["scope"] = args.scope
            rpc_name = "admin_approve"
        try:
            delegated = _try_delegate_to_daemon(
                paths, rpc_name, admin_params, raise_rpc_errors=True
            )
        except PermissionError as exc:
            print(
                json.dumps(
                    {
                        "error": "ADMIN_TOKEN_REQUIRED" if "ADMIN_TOKEN" in str(exc) else "IPC_AUTH_FAILED",
                        "message": str(exc),
                        "hint": "The daemon validates ~/.membridge/admin.token; run `membridge init-token` or pass the matching --approve-token.",
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        except Exception as exc:
            print(
                json.dumps(
                    {"error": "IPC_RPC_FAILED", "message": str(exc)},
                    ensure_ascii=False,
                )
            )
            return 1
        if delegated is not None:
            print(json.dumps(delegated, ensure_ascii=False, indent=2))
            return 0

    # 데몬 미실행 상태에서 직접 DB를 열 때는 파일 락을 시도해 동시 CLI 레이스를 방지.
    # 락이 이미 잡혀 있다면 데몬이 살아있다는 뜻이므로(위임 실패/미지원 명령 포함) 직접 쓰지 않고 명확히 거부한다.
    file_lock = ExclusiveFileLock(paths.run_dir / "membridged.lock")
    try:
        file_lock.acquire()
    except DaemonLockError:
        print(
            json.dumps(
                {
                    "error": "DAEMON_RUNNING",
                    "hint": (
                        "membridged is holding the writer lock. Stop the daemon first for "
                        "'rebuild-state/reindex/quarantine import', or use the IPC-delegated commands "
                        "(verify/flush-wal/gc/pin/unpin/purge/approve with --approve-token)."
                    ),
                },
                ensure_ascii=False,
            )
        )
        return 5

    try:
        if args.command == "rebuild-state":
            res = rebuild_state_from_vault_and_events(paths)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        daemon = MemBridgeDaemon(paths)
        try:
            if args.command == "eval":
                from membridge.evaluation import evaluate_dataset

                res = evaluate_dataset(
                    daemon.state_conn,
                    daemon.tx.index_conn,
                    daemon.paths.vault_dir,
                    cases=eval_cases,
                    sources=eval_sources,
                    limit=int(args.limit),
                    vec_loaded=daemon.tx.vec_loaded,
                    embedding_provider=daemon.embedding_provider,
                    verbose=bool(args.verbose),
                )
                res["dataset"] = str(Path(args.dataset))
                code = _eval_exit_code(res, args)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return code
            if args.command == "reindex":
                res = daemon.reindex_embeddings(dry_run=bool(args.dry_run))
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0 if res.get("status") in ("reindexed", "dry_run", "skipped") else 1
            if args.command == "verify":
                print(json.dumps(daemon.verify_vault(), ensure_ascii=False, indent=2))
                return 0
            if args.command == "reconcile":
                print(json.dumps(daemon.reconcile_on_startup(), ensure_ascii=False, indent=2))
                return 0
            if args.command == "flush-wal":
                if getattr(args, "retry_deferred", False):
                    res = daemon.retry_deferred(limit=int(args.limit))
                else:
                    res = daemon.flush_wal()
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.command == "gc":
                print(json.dumps(daemon.run_gc_all_scopes(), ensure_ascii=False, indent=2))
                return 0
            if args.command == "quarantine" and args.q_action == "import":
                res = import_quarantined_file(daemon.tx, filename=args.filename, default_scope=args.scope)
                daemon.refresh_profiles([str(res.get("scope", args.scope))])
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0 if res["status"] == "imported" else 1
            if args.command == "purge":
                res = daemon.tx.purge_memory(args.memory_id)
                sc = str(res.get("scope", ""))
                if sc and sc != "unknown":
                    res["rendered_profiles"] = daemon.refresh_profiles([sc])
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.command == "pin":
                print(json.dumps(daemon.set_pinned(args.memory_id, True), ensure_ascii=False, indent=2))
                return 0
            if args.command == "unpin":
                print(json.dumps(daemon.set_pinned(args.memory_id, False), ensure_ascii=False, indent=2))
                return 0
            if args.command == "synthesize":
                res = daemon.synthesize(
                    args.scope, dry_run=bool(args.dry_run), limit=int(args.limit)
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.command == "approve":
                res = approve_pending_revision(
                    daemon.tx,
                    revision_id=args.revision_id,
                    allowed_scopes={"global/user", args.scope},
                )
                sc = str(res.get("scope") or args.scope)
                if res.get("status") == "approved":
                    res["rendered_profiles"] = daemon.refresh_profiles([sc])
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
        finally:
            daemon.close()
    finally:
        file_lock.release()
    return 1


if __name__ == "__main__":
    raise SystemExit(app())
