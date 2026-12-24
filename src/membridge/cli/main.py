from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import sqlite3
import sys
from pathlib import Path
from typing import Any, Optional

from membridge.config import MemBridgePaths
from membridge.daemon.ipc import DaemonLockError, ExclusiveFileLock, MemBridgeIPCClient
from membridge.daemon.core import MemBridgeDaemon
from membridge.security.gate import approve_pending_revision, reject_pending_revision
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


def _endpoint_info(paths: MemBridgePaths, *, running: bool) -> dict[str, Any]:
    sock = paths.run_dir / "membridged.sock"
    port_path = paths.run_dir / "membridged.port"
    tcp_port: Optional[int] = None
    if port_path.exists():
        try:
            tcp_port = int(port_path.read_text(encoding="utf-8").strip())
        except Exception:
            tcp_port = None
    if sock.exists():
        transport = "unix"
    elif tcp_port is not None:
        transport = "tcp"
    else:
        transport = None
    return {
        "running": bool(running),
        "transport": transport,
        "tcp_port": tcp_port,
        "socket_path": str(sock) if sock.exists() else None,
    }


def _read_admin_token_file(home: Path) -> Optional[str]:
    token_file = home / "admin.token"
    if not token_file.exists():
        return None
    token = token_file.read_text(encoding="utf-8").strip()
    return token or None


def _load_pending_for_review(paths: MemBridgePaths) -> list[dict[str, Any]]:
    if not paths.state_db_path.exists():
        return []
    try:
        uri = paths.state_db_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                """
                SELECT p.revision_id, p.tier, p.action, p.target_id, p.reason,
                       p.candidate_payload_json, p.created_at,
                       COALESCE(
                           m.scope,
                           CASE WHEN json_valid(p.candidate_payload_json)
                                THEN json_extract(p.candidate_payload_json, '$.scope') END
                       ) AS scope
                FROM pending_revisions p
                LEFT JOIN memory_state m ON m.id = p.target_id
                WHERE p.status = 'pending'
                ORDER BY p.created_at ASC, p.revision_id ASC
                """
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        try:
            payload = json.loads(str(r["candidate_payload_json"] or "{}"))
        except Exception:
            payload = {}
        action = str(r["action"])
        summary = str(payload.get("new_summary") or payload.get("summary") or "")
        if not summary:
            summary = str(payload.get("reason") or r["reason"] or "")[:160]
        details: list[str] = []
        if action == "SUPERSEDE":
            if payload.get("new_body"):
                details.append(f"new_body({len(str(payload['new_body']))}자)")
            if isinstance(payload.get("decision"), dict):
                details.append("decision=" + str(payload["decision"].get("chosen", ""))[:120])
        else:
            if payload.get("summary"):
                details.append(f"summary={str(payload['summary'])[:120]}")
            if payload.get("body"):
                details.append(f"body({len(str(payload['body']))}자)")
            if isinstance(payload.get("decision"), dict):
                details.append("decision=" + str(payload["decision"].get("chosen", ""))[:120])
        if payload.get("trust_level"):
            details.append(f"trust={payload['trust_level']}")
        if payload.get("target_status"):
            details.append(f"target_status={payload['target_status']}")
        out.append(
            {
                "revision_id": str(r["revision_id"]),
                "tier": str(r["tier"]),
                "action": action,
                "target_id": str(r["target_id"]) if r["target_id"] else None,
                "scope": str(r["scope"] or payload.get("scope") or "global/user"),
                "reason": str(r["reason"] or ""),
                "summary": summary[:200],
                "details": ", ".join(details) if details else "-",
                "created_at": int(r["created_at"] or 0),
            }
        )
    return out


def _review_apply(
    paths: MemBridgePaths,
    *,
    action: str,
    row: dict[str, Any],
    token: str,
) -> dict[str, Any]:
    """TTY 확인 후 호출되는 승인/거절 실행(데몬 실행 중이면 admin IPC, 아니면 오프라인 락)."""
    if not _verify_approve_token(paths.home, token):
        return {"status": "error", "error": "ADMIN_TOKEN_REQUIRED", "revision_id": row["revision_id"]}
    method = "admin_approve" if action == "approve" else "admin_reject"
    params: dict[str, Any] = {
        "admin_token": token,
        "revision_id": row["revision_id"],
        "scope": row["scope"],
    }
    try:
        delegated = _try_delegate_to_daemon(paths, method, params, raise_rpc_errors=True)
    except PermissionError:
        return {"status": "error", "error": "ADMIN_TOKEN_REQUIRED", "revision_id": row["revision_id"]}
    except Exception as exc:
        return {"status": "error", "error": "IPC_RPC_FAILED", "message": str(exc)}
    if delegated is not None:
        return dict(delegated)

    file_lock = ExclusiveFileLock(paths.run_dir / "membridged.lock")
    try:
        file_lock.acquire()
    except DaemonLockError:
        return {"status": "error", "error": "DAEMON_RUNNING", "revision_id": row["revision_id"]}
    try:
        daemon = MemBridgeDaemon(paths)
        try:
            if action == "approve":
                res = approve_pending_revision(
                    daemon.tx,
                    revision_id=row["revision_id"],
                    allowed_scopes={"global/user", row["scope"]},
                )
                if res.get("status") == "approved":
                    sc = str(res.get("scope") or row["scope"])
                    res["rendered_profiles"] = daemon.refresh_profiles([sc])
                return res
            return reject_pending_revision(
                daemon.tx,
                revision_id=row["revision_id"],
                allowed_scopes={"global/user", row["scope"]},
                reason="rejected by operator (review)",
            )
        finally:
            daemon.close()
    finally:
        file_lock.release()


def run_review(
    paths: MemBridgePaths,
    *,
    approve_token: Optional[str] = None,
    stdin: Any = None,
    stdout: Any = None,
) -> int:
    """대화형 승인 리뷰(TTY 전용). 번호 선택 후 [a]pprove/[r]eject/[s]kip."""
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout

    def emit(line: str = "") -> None:
        stdout.write(line + "\n")
        stdout.flush()

    if not bool(getattr(stdin, "isatty", lambda: False)()):
        emit(json.dumps({"error": "REVIEW_REQUIRES_TTY", "hint": "membridge review는 대화형 터미널(TTY)에서만 실행됩니다."}, ensure_ascii=False))
        return 2
    token = approve_token
    while True:
        rows = _load_pending_for_review(paths)
        if not rows:
            emit("승인 대기 항목이 없습니다.")
            return 0
        emit(f"승인 대기 {len(rows)}건:")
        for i, r in enumerate(rows, start=1):
            emit(f"{i}. [{r['tier']}] {r['action']} scope={r['scope']} id={r['revision_id']}")
            emit(f"   요약: {r['summary']}")
            emit(f"   변경/사유: {r['details']} | reason={r['reason'][:160]}")
        stdout.write("번호 선택 (Enter=종료): ")
        stdout.flush()
        line = stdin.readline()
        if not line:
            return 0
        choice = line.strip()
        if not choice:
            return 0
        try:
            idx = int(choice)
            if idx < 1 or idx > len(rows):
                raise ValueError
        except ValueError:
            emit("잘못된 번호입니다.")
            continue
        row = rows[idx - 1]
        emit(
            f"선택: {row['revision_id']} action={row['action']} tier={row['tier']} scope={row['scope']}\n"
            f"  요약: {row['summary']}\n  변경/사유: {row['details']} | reason={row['reason']}"
        )
        stdout.write("[a]pprove / [r]eject / [s]kip: ")
        stdout.flush()
        ans_line = stdin.readline()
        if not ans_line:
            return 0
        ans = ans_line.strip().lower()
        if ans in ("", "s", "skip"):
            continue
        if ans in ("a", "approve"):
            action = "approve"
        elif ans in ("r", "reject"):
            action = "reject"
        else:
            emit("알 수 없는 선택입니다.")
            continue
        if not token:
            # 대화형 TTY에서 사용자가 직접 a/r을 입력한 시점에만 admin.token 자동 로드
            token = _read_admin_token_file(paths.home)
        if not token:
            emit(json.dumps({"status": "error", "error": "ADMIN_TOKEN_REQUIRED", "hint": "~/.membridge/admin.token 파일이 필요합니다."}, ensure_ascii=False))
            return 2
        res = _review_apply(paths, action=action, row=row, token=token)
        emit(json.dumps(res, ensure_ascii=False, indent=2))
        if res.get("status") == "error":
            return 2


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

    p_init = sub.add_parser("init-token", help="Generate ~/.membridge/admin.token (0600)")
    p_init.add_argument("--quiet", action="store_true", help="Do not print the token value (save to admin.token only)")
    p_setup = sub.add_parser(
        "setup",
        help="Configure embedding/search (none/ollama/openai/gemini) and Judge (heuristic/host/ollama/openai/gemini) choices",
    )
    p_setup.add_argument(
        "--embedding",
        choices=("none", "ollama", "openai", "gemini"),
        default=None,
        help="Embedding provider: none (FTS only), local ollama, cloud openai/gemini",
    )
    p_setup.add_argument(
        "--judge",
        choices=("heuristic", "host", "ollama", "openai", "gemini"),
        default=None,
        help="Judge mode: heuristic, host (agent judges), local ollama, cloud openai/gemini",
    )
    p_setup.add_argument("--embedding-model", default=None)
    p_setup.add_argument("--embedding-dim", type=int, default=None)
    p_setup.add_argument("--embedding-base-url", default=None)
    p_setup.add_argument("--embedding-api-key-env", default=None, help="Env var NAME (never the key value)")
    p_setup.add_argument("--judge-model", default=None)
    p_setup.add_argument("--judge-base-url", default=None)
    p_setup.add_argument("--judge-api-key-env", default=None, help="Env var NAME (never the key value)")
    p_setup.add_argument("--daily-token-limit", type=int, default=None)
    p_setup.add_argument("--force", action="store_true", help="Backup existing config.yaml and overwrite")
    p_setup.add_argument("--dry-run", action="store_true", help="Print selections/yaml without changing files")
    sub.add_parser("verify", help="Verify Vault file integrity without overwriting originals")
    sub.add_parser("reconcile", help="Run startup reconciliation (quarantine unregistered files)")
    p_flush = sub.add_parser("flush-wal", help="Consume wal/stm_queue.jsonl and commit/queue memories")
    p_flush.add_argument(
        "--retry-deferred",
        action="store_true",
        help="Re-judge records parked in deferred_judge (LLM judge failure/budget/defer)",
    )
    p_flush.add_argument("--limit", type=int, default=50, help="Max deferred records to retry")
    sub.add_parser("status", help="Show daemon endpoint, memory counts, providers, snapshot/integrity")
    sub.add_parser("review", help="Interactive TTY approval review for pending revisions")
    p_ingest = sub.add_parser("ingest", help="Ingest local notes/text with source_ref dedupe and Pre-WAL masking")
    p_ingest.add_argument("--source", default="note", help="Source connector name (e.g. note, mail)")
    p_ingest.add_argument("--author", default="self", choices=("self", "user", "external"), help="Origin classification")
    p_ingest.add_argument("--source-ref", required=True, help="Stable source reference for dedupe (e.g. file:<hash>)")
    p_ingest.add_argument("--scope", default="global/user", help="Target scope (default: global/user)")
    p_ingest.add_argument("--summary", default=None, help="Optional explicit summary")
    p_ingest.add_argument("--text", default=None, help="Inline content")
    p_ingest.add_argument("--file", dest="file_path", default=None, help="Read content from file")
    p_ingest.add_argument("content", nargs="?", default=None, help="Optional positional content")
    p_service = sub.add_parser("service", help="Install/login-auto-start/status membridged OS service")
    svc_sub = p_service.add_subparsers(dest="service_action", required=True)
    for svc_action in ("install", "uninstall", "status"):
        sp = svc_sub.add_parser(svc_action)
        sp.add_argument("--platform", default="auto", choices=("auto", "windows", "macos", "linux"))
        sp.add_argument("--user-home", default=None)
        sp.add_argument("--membridged", default=None)
        sp.add_argument("--windows-method", default="startup", choices=("startup", "schtasks"))
        sp.add_argument("--dry-run", action="store_true")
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
    p_eval.add_argument(
        "--include-untrusted",
        action="store_true",
        help="Also evaluate external_untrusted/tainted memories (default: excluded)",
    )
    p_eval.add_argument(
        "--approve-token",
        dest="eval_approve_token",
        default=None,
        help="Admin token for daemon IPC eval delegation (or use global --approve-token before command)",
    )

    p_quar = sub.add_parser("quarantine", help="Manage unregistered files in vault/_quarantine/")
    q_sub = p_quar.add_subparsers(dest="q_action", required=True)
    q_sub.add_parser("list", help="List quarantined files")
    q_imp = q_sub.add_parser("import", help="Import a quarantined file into MemBridge")
    q_imp.add_argument("filename")
    q_imp.add_argument("--scope", default="global/user")
    q_disc = q_sub.add_parser("discard", help="Discard a quarantined file")
    q_disc.add_argument("filename")

    return parser


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def app(argv: Optional[list[str]] = None) -> int:
    _configure_utf8_stdio()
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
        payload: dict[str, Any] = {"status": "created", "token_file": str(token_file)}
        if not bool(getattr(args, "quiet", False)):
            payload["token"] = token
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "setup":
        from membridge.setup_wizard import run_setup

        code, result = run_setup(
            paths.home,
            embedding=args.embedding,
            judge=args.judge,
            embedding_model=args.embedding_model,
            embedding_dim=args.embedding_dim,
            embedding_base_url=args.embedding_base_url,
            embedding_api_key_env=args.embedding_api_key_env,
            judge_model=args.judge_model,
            judge_base_url=args.judge_base_url,
            judge_api_key_env=args.judge_api_key_env,
            daily_token_limit=args.daily_token_limit,
            force=bool(args.force),
            dry_run=bool(args.dry_run),
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return code

    if args.command == "review":
        return run_review(paths, approve_token=args.approve_token)

    if args.command == "service":
        from membridge.service_setup import run_setup as run_service_setup

        try:
            res = run_service_setup(
                args.service_action,
                platform=args.platform,
                home=paths.home,
                user_home=Path(args.user_home) if args.user_home else None,
                membridged=args.membridged,
                windows_method=args.windows_method,
                dry_run=bool(args.dry_run),
            )
        except Exception as exc:
            print(json.dumps({"error": "SERVICE_SETUP_ERROR", "message": str(exc)}, ensure_ascii=False))
            return 2
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "status":
        try:
            delegated = _try_delegate_to_daemon(paths, "status", raise_rpc_errors=True)
        except Exception as exc:
            print(json.dumps({"error": "IPC_RPC_FAILED", "message": str(exc)}, ensure_ascii=False))
            return 1
        if delegated is not None:
            res = dict(delegated)
            res.setdefault("daemon", _endpoint_info(paths, running=True))
            res["daemon"]["running"] = True
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

    if args.command == "ingest":
        try:
            if args.file_path:
                raw_content = Path(args.file_path).read_text(encoding="utf-8-sig")
            elif args.text is not None:
                raw_content = args.text
            elif args.content is not None:
                raw_content = args.content
            else:
                raw_content = sys.stdin.read() if not getattr(sys.stdin, "isatty", lambda: False)() else ""
        except OSError as exc:
            print(json.dumps({"error": "INGEST_READ_ERROR", "message": str(exc)}, ensure_ascii=False))
            return 2
        ingest_params: dict[str, Any] = {
            "source": args.source,
            "author": args.author,
            "source_ref": args.source_ref,
            "scope": args.scope,
            "content": raw_content,
        }
        if args.summary is not None:
            ingest_params["summary"] = args.summary
        try:
            delegated = _try_delegate_to_daemon(paths, "ingest", ingest_params, raise_rpc_errors=True)
        except Exception as exc:
            print(json.dumps({"error": "INGEST_ERROR", "message": str(exc)}, ensure_ascii=False))
            return 2
        if delegated is not None:
            print(json.dumps(delegated, ensure_ascii=False, indent=2))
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
        from membridge.evaluation import load_eval_suite

        eval_corpus: Optional[dict[str, Any]] = None
        try:
            eval_cases, eval_corpus = load_eval_suite(Path(args.dataset))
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
        if eval_corpus is not None:
            # 코퍼스 내장 평가셋: 격리된 임시 홈에 시드 후 현재 config의 임베딩 provider로 평가(FTS vs hybrid 비교)
            from membridge.config import load_config
            from membridge.evaluation import run_corpus_eval

            try:
                cfg = load_config(home=paths.home)
                res = run_corpus_eval(
                    eval_corpus["memories"],
                    eval_cases,
                    config=cfg,
                    sources=eval_sources,
                    limit=int(args.limit),
                    verbose=bool(args.verbose),
                    include_untrusted=bool(args.include_untrusted),
                )
            except Exception as exc:
                print(
                    json.dumps(
                        {"error": "EVAL_CORPUS_ERROR", "message": str(exc)},
                        ensure_ascii=False,
                    )
                )
                return 2
            res["dataset"] = str(Path(args.dataset))
            res["dataset_name"] = eval_corpus.get("name")
            code = _eval_exit_code(res, args)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return code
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
                            "include_untrusted": bool(c.include_untrusted or args.include_untrusted),
                        }
                        for c in eval_cases
                    ],
                    "sources": list(eval_sources),
                    "limit": int(args.limit),
                    "verbose": bool(args.verbose),
                    "include_untrusted": bool(args.include_untrusted),
                    "admin_token": args.eval_approve_token or args.approve_token,
                },
                timeout=60.0,
                raise_rpc_errors=True,
            )
        except PermissionError as exc:
            print(
                json.dumps(
                    {
                        "error": "ADMIN_TOKEN_REQUIRED" if "ADMIN_TOKEN" in str(exc) else "IPC_AUTH_FAILED",
                        "message": str(exc),
                        "hint": "데몬 IPC eval은 admin token이 필요합니다. --approve-token <TOKEN>을 전달하거나 데몬을 중지하고 실행하세요.",
                    },
                    ensure_ascii=False,
                )
            )
            return 2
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
            if args.command == "status":
                res = daemon.status()
                res["daemon"] = _endpoint_info(paths, running=False)
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            if args.command == "ingest":
                from membridge.ingest import IngestItem, ingest_item

                try:
                    item = IngestItem.from_params(ingest_params)
                    res = ingest_item(daemon, item)
                except Exception as exc:
                    print(json.dumps({"error": "INGEST_ERROR", "message": str(exc)}, ensure_ascii=False))
                    return 2
                if res.get("status") == "ingested" and res.get("scope"):
                    res["rendered_profiles"] = daemon.refresh_profiles([str(res["scope"])])
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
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
                    include_untrusted=bool(args.include_untrusted),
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
