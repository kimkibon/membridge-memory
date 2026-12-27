from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Any, Optional

from membridge.daemon.profile_renderer import render_core_profile
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.transactions import ConflictError, ScopeForbiddenError
from membridge.mcp.adapter import MemBridgeMCPAdapter
from membridge.security.gate import approve_pending_revision, reject_pending_revision, finalize_turn_mutations

from membridge.daemon.lockfile import DaemonLockError, ExclusiveFileLock


class IPCConnectError(ConnectionError):
    """Connection was not established before any request was sent."""


def _supports_unix_socket() -> bool:
    return hasattr(socket, "AF_UNIX") and os.name != "nt"


class MemBridgeIPCServer:
    """단일 작성자 JSON-RPC 서버 (Unix: 0600 UDS / Windows·TCP: 127.0.0.1 + 세션 인증 토큰)."""

    MAX_IPC_SESSIONS = 256
    """v0.9(R4): 세션 레지스트리 상한(초과 시 LRU 세션 축출, stdio 어댑터는 재바인딩으로 복구)."""
    CONNECTION_IDLE_TIMEOUT = 30.0
    """P1: 유휴 IPC 연결이 스레드를 영구 점유하지 않도록 소켓 read 타임아웃(초)을 건다."""

    def __init__(
        self,
        daemon: MemBridgeDaemon,
        *,
        socket_path: Optional[Path] = None,
        transport: str = "auto",
        lock: Optional[ExclusiveFileLock] = None,
        max_sessions: int = MAX_IPC_SESSIONS,
    ) -> None:
        self.daemon = daemon
        self.run_dir = daemon.paths.run_dir
        self.socket_path = socket_path or (self.run_dir / "membridged.sock")
        self.port_path = self.run_dir / "membridged.port"
        self.token_path = self.run_dir / "membridged.token"
        self._owns_lock = lock is None
        self.lock = lock or ExclusiveFileLock(self.run_dir / "membridged.lock")

        if transport == "auto":
            self.transport = "unix" if _supports_unix_socket() else "tcp"
        else:
            self.transport = transport

        self.tcp_port: Optional[int] = None
        self.auth_token: Optional[str] = None
        self._sock: Optional[socket.socket] = None
        self._bound = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._write_lock = threading.Lock()
        self._sessions: dict[str, MemBridgeMCPAdapter] = {}
        self._session_last_used: dict[str, float] = {}
        self._max_sessions = max(1, int(max_sessions))
        self._conn_lock = threading.Lock()
        self._active_conns: set[socket.socket] = set()
        self._conn_threads: set[threading.Thread] = set()

    def start(self, *, background: bool = True) -> None:
        if self._owns_lock:
            self.lock.acquire()
        self.run_dir.mkdir(parents=True, exist_ok=True)

        if self.transport == "unix":
            if not hasattr(socket, "AF_UNIX"):
                if self._owns_lock:
                    self.lock.release()
                raise RuntimeError("AF_UNIX is not supported on this platform; use transport='tcp' or 'auto'.")
            if self.socket_path.exists():
                self.socket_path.unlink()
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
        elif self.transport == "tcp":
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            self.tcp_port = int(srv.getsockname()[1])
            self.auth_token = secrets.token_hex(32)
            self.port_path.write_text(str(self.tcp_port) + "\n", encoding="utf-8")
            self.token_path.write_text(self.auth_token + "\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(self.token_path, 0o600)
        else:
            if self._owns_lock:
                self.lock.release()
            raise ValueError(f"Unsupported transport: {self.transport}")

        srv.listen(32)
        srv.settimeout(0.2)
        self._sock = srv
        self._bound = True

        if background:
            self._thread = threading.Thread(target=self._serve_loop, daemon=True)
            self._thread.start()
        else:
            self._serve_loop()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
        # P1: 유휴 클라이언트 소켓이 stop()을 막지 않도록 활성 연결을 먼저 닫는다
        with self._conn_lock:
            active = list(self._active_conns)
            self._active_conns.clear()
        for c in active:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                c.close()
            except OSError:
                pass
        # 락 획득/바인딩에 성공한 인스턴스만 런타임 파일을 지워 경합 패자가 승자의 파일을 삭제하지 않도록 보호
        if self._bound:
            for p in (self.socket_path, self.port_path, self.token_path):
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
            self._bound = False
        if self._owns_lock:
            self.lock.release()

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stop_event.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            # P1: 연결마다 스레드를 띄워 한 클라이언트가 붙잡고 있어도 데몬 전체가 막히지 않게 한다.
            # 쓰기 직렬화는 기존 _write_lock이 그대로 담당한다(단일 작성자 불변식 유지).
            self._spawn_connection(conn)

    def _spawn_connection(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(float(self.CONNECTION_IDLE_TIMEOUT))
        except OSError:
            pass
        th = threading.Thread(target=self._serve_connection, args=(conn,), daemon=True)
        with self._conn_lock:
            self._active_conns.add(conn)
            self._conn_threads.add(th)
        th.start()

    def _serve_connection(self, conn: socket.socket) -> None:
        try:
            with conn:
                self._handle_connection(conn)
        except OSError:
            pass
        finally:
            with self._conn_lock:
                self._active_conns.discard(conn)
                self._conn_threads.discard(threading.current_thread())

    def _handle_connection(self, conn: socket.socket) -> None:
        reader = conn.makefile("r", encoding="utf-8")
        writer = conn.makefile("w", encoding="utf-8")
        try:
            for line in reader:
                if not line.strip():
                    continue
                req_id = None
                try:
                    req = json.loads(line)
                    req_id = req.get("id")
                    if self.transport == "tcp":
                        provided = str(req.get("auth_token", ""))
                        if not self.auth_token or not hmac.compare_digest(provided, self.auth_token):
                            raise PermissionError("IPC_AUTH_FAILED")
                    method = str(req.get("method", ""))
                    params = req.get("params") or {}
                    with self._write_lock:
                        result = self._dispatch(method, params)
                    resp = {"jsonrpc": "2.0", "id": req_id, "result": result}
                except ScopeForbiddenError as exc:
                    resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": 403, "message": str(exc)}}
                except PermissionError as exc:
                    resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": 401, "message": str(exc)}}
                except ConflictError as exc:
                    resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": 409, "message": str(exc)}}
                except Exception as exc:
                    resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": 500, "message": str(exc)}}
                try:
                    writer.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    writer.flush()
                except OSError:
                    break
        except (socket.timeout, TimeoutError, OSError):
            # 유휴 타임아웃 또는 클라이언트 단절: 연결만 정리하고 스레드를 종료한다
            return
        finally:
            for f in (reader, writer):
                try:
                    f.close()
                except OSError:
                    pass

    def _require_admin(self, params: dict[str, Any]) -> None:
        """무중단 관리자 RPC 인증: ~/.membridge/admin.token과 상수시간 비교(파일 없으면 fail-closed)."""
        token_path = self.daemon.paths.home / "admin.token"
        expected = token_path.read_text(encoding="utf-8").strip() if token_path.exists() else ""
        provided = str(params.get("admin_token", "") or "").strip()
        if not expected or not provided or not hmac.compare_digest(provided, expected):
            raise PermissionError("ADMIN_TOKEN_REQUIRED")

    def _get_adapter(self, session_id: str) -> MemBridgeMCPAdapter:
        adapter = self._sessions.get(session_id)
        if adapter is None:
            raise ValueError(f"Unbound session: {session_id}")
        self._session_last_used[session_id] = time.monotonic()
        return adapter

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "ping":
            return {"status": "ok", "transport": self.transport}
        if method == "verify":
            return self.daemon.verify_vault()
        if method == "flush_wal":
            if bool(params.get("retry_deferred", False)):
                return self.daemon.retry_deferred(limit=int(params.get("limit", 50)))
            return self.daemon.flush_wal()
        if method == "ingest":
            from membridge.ingest import IngestItem, ingest_item

            item = IngestItem.from_params(params)
            res = ingest_item(self.daemon, item)
            if res.get("status") == "ingested" and res.get("scope"):
                res["rendered_profiles"] = self.daemon.refresh_profiles([str(res["scope"])])
            return res
        if method == "run_gc":
            return self.daemon.run_gc_all_scopes()
        if method == "status":
            return {
                **self.daemon.status(),
                "daemon": {
                    "running": True,
                    "transport": self.transport,
                    "tcp_port": self.tcp_port,
                    "socket_path": str(self.socket_path) if self.transport == "unix" else None,
                },
            }
        if method in (
            "admin_pin",
            "admin_unpin",
            "admin_purge",
            "admin_approve",
            "admin_reject",
            "admin_synthesize",
        ):
            self._require_admin(params)
            if method in ("admin_pin", "admin_unpin"):
                return self.daemon.set_pinned(
                    str(params["memory_id"]), method == "admin_pin"
                )
            if method == "admin_synthesize":
                return self.daemon.synthesize(
                    str(params["scope"]),
                    dry_run=bool(params.get("dry_run", False)),
                    limit=int(params.get("limit", 0) or 0),
                )
            if method == "admin_purge":
                res = self.daemon.tx.purge_memory(str(params["memory_id"]))
                sc = str(res.get("scope", ""))
                if sc and sc != "unknown":
                    res["rendered_profiles"] = self.daemon.refresh_profiles([sc])
                return res
            if method == "admin_reject":
                rev_id = str(params["revision_id"])
                scope_param = params.get("scope")
                allowed = {"global/user", str(scope_param)} if scope_param else None
                return reject_pending_revision(
                    self.daemon.tx,
                    revision_id=rev_id,
                    allowed_scopes=allowed,
                    reason=str(params.get("reason", "rejected by operator")),
                )
            rev_id = str(params["revision_id"])
            scope = str(params["scope"])
            res = approve_pending_revision(
                self.daemon.tx,
                revision_id=rev_id,
                allowed_scopes={"global/user", scope},
            )
            sc = str(res.get("scope") or scope)
            if res.get("status") == "approved":
                res["rendered_profiles"] = self.daemon.refresh_profiles([sc])
            return res
        if method == "bind_session":
            project_id = str(params["project_id"])
            agent_id = str(params.get("agent_id", "default"))
            supports_turn_hooks = bool(params.get("supports_turn_hooks", False))
            mode = str(params.get("mode", "project"))
            domains = params.get("domains")
            adapter = MemBridgeMCPAdapter(
                self.daemon,
                project_id=project_id,
                agent_id=agent_id,
                mode=mode,
                domains=domains,
                supports_turn_hooks=supports_turn_hooks,
            )
            # v0.9(R4): 상한 초과 시 가장 오래 사용되지 않은 세션부터 축출
            if len(self._sessions) >= self._max_sessions:
                excess = len(self._sessions) - self._max_sessions + 1
                victims = sorted(self._session_last_used.items(), key=lambda kv: kv[1])[:excess]
                for sid, _ in victims:
                    self._sessions.pop(sid, None)
                    self._session_last_used.pop(sid, None)
            self._sessions[adapter.session.session_id] = adapter
            self._session_last_used[adapter.session.session_id] = time.monotonic()
            prof_path = render_core_profile(
                self.daemon.paths,
                self.daemon.state_conn,
                project_id=project_id,
                global_pinned_budget=self.daemon.config.profile.global_pinned_budget,
                project_pinned_budget=self.daemon.config.profile.project_pinned_budget,
                snapshot_budget=self.daemon.config.profile.snapshot_budget,
                total_token_budget=self.daemon.config.profile.total_token_budget,
            )
            return {
                "session_id": adapter.session.session_id,
                "allowed_scopes": sorted(adapter.session.allowed_scopes),
                "mode": adapter.session.mode,
                "domains": list(adapter.session.domains),
                "supports_turn_hooks": supports_turn_hooks,
                "profile_path": str(prof_path),
            }

        if method == "eval_dataset":
            # 전체 스코프(스코프 생략 시 홈 전체) 평가는 데몬 IPC에서 admin_token 검증을 거친다.
            self._require_admin(params)
            from membridge.evaluation import evaluate_dataset

            return evaluate_dataset(
                self.daemon.state_conn,
                self.daemon.tx.index_conn,
                self.daemon.paths.vault_dir,
                cases=params.get("cases") or [],
                sources=tuple(params.get("sources") or ("active",)),
                limit=int(params.get("limit", 10)),
                vec_loaded=self.daemon.tx.vec_loaded,
                embedding_provider=self.daemon.embedding_provider,
                verbose=bool(params.get("verbose", False)),
                include_untrusted=bool(params.get("include_untrusted", False)),
            )

        session_id = str(params["session_id"])
        adapter = self._get_adapter(session_id)

        if method == "recall_index":
            return adapter.tool_recall_index(
                query=str(params["query"]),
                kinds=params.get("kinds"),
                limit=int(params.get("limit", 10)),
                include_untrusted=bool(params.get("include_untrusted", False)),
            )
        if method == "get_memory":
            return adapter.tool_get_memory(ids=list(params["ids"]))
        if method == "remember":
            return adapter.tool_remember(
                content=str(params["content"]),
                event_time=params.get("event_time"),
                valid_until=params.get("valid_until"),
                force=bool(params.get("force", False)),
                flush=bool(params.get("flush", False)),
                edges=params.get("edges"),
                scope=params.get("scope"),
                role=str(params.get("role", "agent")),
                kind=str(params.get("kind", "atom")),
                decision=params.get("decision"),
            )
        if method == "revise_memory":
            return adapter.tool_revise_memory(
                request_id=str(params["request_id"]),
                target_id=str(params["target_id"]),
                new_summary=str(params["new_summary"]),
                new_body=str(params["new_body"]),
                reason=str(params["reason"]),
                valid_until=params.get("valid_until"),
                edges=params.get("edges"),
                decision=params.get("decision"),
            )
        if method == "reset_session":
            return adapter.reset_session()
        if method == "retire_memory":
            return adapter.tool_retire_memory(
                request_id=str(params["request_id"]),
                target_id=str(params["target_id"]),
                reason=str(params["reason"]),
                target_status=str(params.get("target_status", "archived")),
            )
        if method == "list_pending":
            return adapter.tool_list_pending(
                tier=params.get("tier"),
                limit=int(params.get("limit", 20)),
            )
        if method == "list_judge_queue":
            return adapter.tool_list_judge_queue(limit=int(params.get("limit", 10)))
        if method == "submit_judgments":
            return adapter.tool_submit_judgments(items=params.get("items"))
        if method == "search_archive":
            return adapter.tool_search_archive(
                query=str(params["query"]),
                include_superseded=bool(params.get("include_superseded", True)),
                limit=int(params.get("limit", 5)),
                include_untrusted=bool(params.get("include_untrusted", False)),
            )
        if method == "finalize_turn":
            tainted = bool(params.get("tainted", False))
            if tainted:
                adapter.session.session_tainted = True
            outcomes = finalize_turn_mutations(
                self.daemon.tx,
                session_id=session_id,
                allowed_scopes=adapter.session.allowed_scopes,
                session_tainted=adapter.session.session_tainted,
                user_utterance=params.get("user_utterance"),
                user_event_id=params.get("user_event_id"),
            )
            if outcomes:
                self.daemon.refresh_profiles([adapter.session.project_scope])
            return outcomes
        raise ValueError(f"Unknown RPC method: {method}")


class MemBridgeIPCClient:
    """크로스플랫폼 JSON-RPC 클라이언트 (UDS 또는 127.0.0.1 TCP + 인증 토큰, 지수 백오프 재접속)."""

    def __init__(
        self,
        socket_path: Optional[Path] = None,
        *,
        tcp_port: Optional[int] = None,
        auth_token: Optional[str] = None,
        run_dir: Optional[Path] = None,
    ) -> None:
        self.socket_path = socket_path
        self.tcp_port = tcp_port
        self.auth_token = auth_token
        self.run_dir = run_dir
        self._req_seq = 0

    @classmethod
    def from_run_dir(cls, run_dir: Path) -> "MemBridgeIPCClient":
        client = cls(run_dir=run_dir)
        client._refresh_endpoint(run_dir)
        return client

    def _refresh_endpoint(self, run_dir: Optional[Path] = None) -> bool:
        """run/ 디렉터리의 현재 포트/토큰/소켓을 다시 읽는다(데몬 재시작 후 자동 재연결용)."""
        rd = run_dir or self.run_dir
        if rd is None:
            return False
        sock_path = rd / "membridged.sock"
        port_path = rd / "membridged.port"
        token_path = rd / "membridged.token"
        if _supports_unix_socket() and sock_path.exists():
            self.socket_path = sock_path
            self.tcp_port = None
            self.auth_token = None
            return True
        if port_path.exists():
            try:
                port = int(port_path.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                return False
            token = token_path.read_text(encoding="utf-8").strip() if token_path.exists() else ""
            self.tcp_port = port
            self.socket_path = None
            self.auth_token = token
            return True
        if sock_path.exists():
            self.socket_path = sock_path
            self.tcp_port = None
            return True
        return False

    def _connect(self, timeout: float) -> socket.socket:
        if self.tcp_port is not None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(("127.0.0.1", self.tcp_port))
            return sock
        if self.socket_path is not None and hasattr(socket, "AF_UNIX"):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(str(self.socket_path))
            return sock
        raise ConnectionError("No valid IPC endpoint configured")

    def call(self, method: str, params: Optional[dict[str, Any]] = None, *, timeout: float = 60.0) -> Any:
        try:
            return self._call_once(method, params, timeout=timeout)
        except PermissionError:
            raise
        except IPCConnectError:
            # 데몬이 재시작되어 포트/소켓이 바뀐 경우: 연결 성립 전 실패에만
            # run/ 디렉터리를 다시 읽고 1회 재시도한다. 응답 대기 타임아웃
            # (TimeoutError)은 쓰기 요청이 이미 서버에 도달했을 수 있으므로
            # 재전송하지 않는다.
            if self.run_dir is not None and self._refresh_endpoint():
                return self._call_once(method, params, timeout=timeout)
            raise

    def _call_once(
        self, method: str, params: Optional[dict[str, Any]] = None, *, timeout: float = 60.0
    ) -> Any:
        deadline = time.monotonic() + timeout
        delay = 0.05
        last_err: Optional[Exception] = None

        while time.monotonic() < deadline:
            try:
                sock = self._connect(timeout)
                break
            except OSError as exc:
                last_err = exc
                time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
                delay = min(delay * 2, 0.4)
        else:
            raise IPCConnectError(f"Could not connect to membridged: {last_err}")

        self._req_seq += 1
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._req_seq,
            "method": method,
            "params": params or {},
        }
        if self.auth_token is not None:
            payload["auth_token"] = self.auth_token
        with sock:
            sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            line = sock.makefile("r", encoding="utf-8").readline()
        if not line:
            raise ConnectionError("Empty response from membridged")
        resp = json.loads(line)
        if "error" in resp:
            code = resp["error"].get("code")
            msg = resp["error"].get("message", "RPC error")
            if code == 401:
                raise PermissionError(msg)
            if code == 403:
                raise ScopeForbiddenError(msg)
            if code == 409:
                raise ConflictError(msg)
            raise RuntimeError(f"IPC error ({code}): {msg}")
        return resp.get("result")
