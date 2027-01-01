from __future__ import annotations

import gc
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from membridge.config import MemBridgePaths
from membridge.daemon.ipc import MemBridgeIPCClient, MemBridgeIPCServer
from membridge.daemon.lockfile import ExclusiveFileLock
from membridge.daemon.server import MemBridgeDaemon


def _unix_socket_path_bytes(path: Path) -> int:
    return len(os.fsencode(str(path)))


class _DeadTCPPort:
    """Bound but never-listened TCP port: connect attempts fail immediately."""

    def __enter__(self) -> int:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        return int(self._sock.getsockname()[1])

    def __exit__(self, exc_type, exc, tb) -> None:
        self._sock.close()


class _RecordingTCPListener:
    """Listening TCP socket that accepts, records, and immediately closes connections."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self.port = int(self._listener.getsockname()[1])
        self.connections = 0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> "_RecordingTCPListener":
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        try:
            self._listener.settimeout(0.05)
            while not self._stop.is_set():
                try:
                    conn, _ = self._listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with self._lock:
                    self.connections += 1
                try:
                    conn.close()
                except OSError:
                    pass
        finally:
            try:
                self._listener.close()
            except OSError:
                pass


class _PartialResponseServer:
    """Raw TCP peer that sends half a JSON line then stalls."""

    def __init__(self, *, delay_before_partial: float) -> None:
        self.delay_before_partial = delay_before_partial
        self._stop = threading.Event()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self.port = int(self._listener.getsockname()[1])
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        conn = None
        try:
            self._listener.settimeout(5.0)
            conn, _ = self._listener.accept()
            conn.settimeout(2.0)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            if self._stop.wait(self.delay_before_partial):
                return
            conn.sendall(b'{"jsonrpc":"2.0","id":1,"result":')
            self._stop.wait(1.5)
        except OSError:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


class _IPCTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = MemBridgePaths(Path(self.tmp.name))
        self.daemon = MemBridgeDaemon(self.paths)
        self._servers: list[MemBridgeIPCServer] = []

    def tearDown(self) -> None:
        for server in reversed(self._servers):
            server.stop()
        self.daemon.close()
        self.tmp.cleanup()

    def _start_server(self, **kwargs) -> MemBridgeIPCServer:
        server = MemBridgeIPCServer(self.daemon, **kwargs)
        self._servers.append(server)
        server.start(background=True)
        return server


class TestClientRecovery(_IPCTestCase):
    def test_same_client_reconnects_ten_tcp_restart_cycles_with_next_call_verified(self) -> None:
        server = self._start_server(transport="tcp")
        client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for cycle in range(10):
                result = client.call("verify", {}, timeout=1.0)
                self.assertIn("ok", result, msg=f"cycle {cycle}: {result}")
                server.stop()
                server = self._start_server(transport="tcp")
            final = client.call("ping", timeout=1.0)
            self.assertEqual(final["status"], "ok")
            self.assertEqual(final["transport"], "tcp")
            gc.collect()

        socket_warnings = [
            str(w.message)
            for w in caught
            if issubclass(w.category, ResourceWarning) and "socket" in str(w.message).lower()
        ]
        self.assertEqual(socket_warnings, [])

    def test_retry_refreshes_changed_tcp_endpoint_before_trying_cached_stale_port(self) -> None:
        server = self._start_server(transport="tcp")
        with _DeadTCPPort() as dead_port:
            client = MemBridgeIPCClient(run_dir=self.paths.run_dir)
            client.tcp_port = dead_port
            client.socket_path = None
            client.auth_token = "stale-token"
            started = time.monotonic()
            result = client.call("ping", timeout=1.0)
            elapsed = time.monotonic() - started
        self.assertEqual(result["status"], "ok")
        self.assertLess(elapsed, 0.5)

    def test_single_timeout_covers_presend_retries_and_read(self) -> None:
        stale_port = self.paths.run_dir / "membridged.port"
        stale_token = self.paths.run_dir / "membridged.token"
        servers: list[MemBridgeIPCServer] = []
        errors: list[Exception] = []
        dispatched = threading.Event()

        with _DeadTCPPort() as dead_port:
            stale_port.write_text(f"{dead_port}\n", encoding="utf-8")
            stale_token.write_text("stale-token\n", encoding="utf-8")
            client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)

            def delayed_slow_server() -> None:
                time.sleep(0.2)
                try:
                    srv = MemBridgeIPCServer(self.daemon, transport="tcp")
                    original = srv._dispatch

                    def slow_dispatch(method, params):
                        if method == "ping":
                            dispatched.set()
                            time.sleep(0.4)
                        return original(method, params)

                    srv._dispatch = slow_dispatch
                    srv.start(background=True)
                    servers.append(srv)
                except Exception as exc:  # pragma: no cover - surfaced in assertion
                    errors.append(exc)

            thread = threading.Thread(target=delayed_slow_server, daemon=True)
            thread.start()
            started = time.monotonic()
            try:
                with self.assertRaises(TimeoutError):
                    client.call("ping", timeout=0.5)
                elapsed = time.monotonic() - started
            finally:
                thread.join(timeout=2.0)
                for srv in servers:
                    with srv._conn_lock:
                        threads = list(srv._conn_threads)
                    for conn_thread in threads:
                        conn_thread.join(timeout=2.0)
                    srv.stop()

        self.assertEqual(errors, [])
        self.assertTrue(dispatched.is_set(), "delayed server ping dispatch was never reached")
        self.assertLess(elapsed, 0.8)

    def test_slow_discovery_connect_attempt_is_capped_and_retries_changed_endpoint(self) -> None:
        server = self._start_server(transport="tcp")
        port_path = self.paths.run_dir / "membridged.port"
        token_path = self.paths.run_dir / "membridged.token"
        with _DeadTCPPort() as dead_port:
            port_path.write_text(f"{dead_port}\n", encoding="utf-8")
            token_path.write_text("stale-token\n", encoding="utf-8")
            client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
            original_connect = client._connect
            seen_timeouts: list[float] = []

            def slow_first_connect(timeout: float) -> socket.socket:
                seen_timeouts.append(timeout)
                if len(seen_timeouts) == 1:
                    time.sleep(timeout)
                    port_path.write_text(f"{server.tcp_port}\n", encoding="utf-8")
                    token_path.write_text(f"{server.auth_token}\n", encoding="utf-8")
                    raise ConnectionRefusedError("simulated slow pre-send refusal")
                return original_connect(timeout)

            client._connect = slow_first_connect
            started = time.monotonic()
            result = client.call("ping", timeout=0.5)
            elapsed = time.monotonic() - started

        self.assertLessEqual(seen_timeouts[0], 0.11)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["transport"], "tcp")
        self.assertLess(elapsed, 0.5)

    def test_incomplete_run_dir_metadata_never_uses_cached_stale_port_or_empty_token(self) -> None:
        live = self._start_server(transport="tcp")
        port_path = self.paths.run_dir / "membridged.port"
        token_path = self.paths.run_dir / "membridged.token"
        errors: list[Exception] = []
        with _RecordingTCPListener() as stale:
            port_path.write_text(f"{stale.port}\n", encoding="utf-8")
            token_path.write_text("stale-token\n", encoding="utf-8")
            client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
            port_path.unlink()
            token_path.unlink()

            def publish_endpoint() -> None:
                try:
                    time.sleep(0.10)
                    port_path.write_text(f"{live.tcp_port}\n", encoding="utf-8")
                    time.sleep(0.15)
                    token_path.write_text(f"{live.auth_token}\n", encoding="utf-8")
                except Exception as exc:  # pragma: no cover - surfaced in assertion
                    errors.append(exc)

            publisher = threading.Thread(target=publish_endpoint, daemon=True)
            publisher.start()
            try:
                started = time.monotonic()
                result = client.call("ping", timeout=1.0)
                elapsed = time.monotonic() - started
            finally:
                publisher.join(timeout=2.0)

        self.assertEqual(errors, [])
        self.assertEqual(stale.connections, 0)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["transport"], "tcp")
        self.assertGreaterEqual(elapsed, 0.20)
        self.assertLess(elapsed, 0.9)

    def test_partial_utf8_at_eof_does_not_escape_server_thread(self) -> None:
        server = self._start_server(transport="tcp")
        exceptions: list[BaseException] = []
        original_hook = threading.excepthook

        def capture(args: threading.ExceptHookArgs) -> None:
            if args.exc_value is not None:
                exceptions.append(args.exc_value)

        done = threading.Event()
        workers: list[threading.Thread] = []
        original_serve_connection = server._serve_connection

        def tracking_serve_connection(conn: socket.socket) -> None:
            workers.append(threading.current_thread())
            try:
                original_serve_connection(conn)
            finally:
                done.set()

        server._serve_connection = tracking_serve_connection
        threading.excepthook = capture
        try:
            raw = socket.create_connection(("127.0.0.1", server.tcp_port), timeout=2.0)
            try:
                raw.sendall(
                    b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"s":"\xe2\x82'
                )
            finally:
                raw.close()
            self.assertTrue(done.wait(2.0), "connection handler did not finish")
            for worker in workers:
                worker.join(timeout=2.0)
            time.sleep(0.05)
        finally:
            threading.excepthook = original_hook
        self.assertEqual(exceptions, [])
        client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
        self.assertEqual(client.call("ping", timeout=2.0)["status"], "ok")

    def test_partial_reads_respect_single_total_timeout(self) -> None:
        raw = _PartialResponseServer(delay_before_partial=0.3)
        raw.start()
        try:
            client = MemBridgeIPCClient(tcp_port=raw.port, auth_token="unused")
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                client.call("ping", timeout=0.5)
            elapsed = time.monotonic() - started
        finally:
            raw.stop()
        self.assertGreaterEqual(elapsed, 0.35)
        self.assertLess(elapsed, 0.65)

    def test_read_timeout_does_not_replay_possibly_sent_mutation_and_server_recovers(self) -> None:
        server = self._start_server(transport="tcp")
        client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
        bound = client.call("bind_session", {"project_id": "A", "agent_id": "hermes"})
        calls = 0
        original = server._dispatch

        def slow_dispatch(method, params):
            nonlocal calls
            if method == "remember":
                calls += 1
                time.sleep(0.25)
            return original(method, params)

        server._dispatch = slow_dispatch
        with self.assertRaises(TimeoutError):
            client.call(
                "remember",
                {
                    "session_id": bound["session_id"],
                    "content": "timeout must not replay a mutating request",
                    "flush": True,
                },
                timeout=0.05,
            )
        time.sleep(0.30)
        self.assertEqual(calls, 1)
        self.assertEqual(client.call("ping", timeout=2.0)["status"], "ok")

    def test_authorization_error_is_not_retried_and_does_not_leak_token(self) -> None:
        server = self._start_server(transport="tcp")
        bad_token = "not-the-real-token"
        client = MemBridgeIPCClient(tcp_port=server.tcp_port, auth_token=bad_token)
        connections = 0
        original_connect = client._connect

        def counting_connect(timeout: float) -> socket.socket:
            nonlocal connections
            connections += 1
            return original_connect(timeout)

        client._connect = counting_connect
        with self.assertRaises(PermissionError) as raised:
            client.call("ping", timeout=2.0)
        self.assertEqual(connections, 1)
        self.assertNotIn(bad_token, str(raised.exception))
        client.auth_token = server.auth_token
        self.assertEqual(client.call("ping", timeout=2.0)["status"], "ok")

    def test_failed_connect_closes_socket_without_socket_resource_warning(self) -> None:
        with _DeadTCPPort() as dead_port:
            client = MemBridgeIPCClient(tcp_port=dead_port, auth_token="unused")

            def attempt() -> None:
                with self.assertRaises(ConnectionError):
                    client.call("ping", timeout=0.12)

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                attempt()
                gc.collect()

        socket_warnings = [
            str(w.message)
            for w in caught
            if issubclass(w.category, ResourceWarning) and "socket" in str(w.message).lower()
        ]
        self.assertEqual(socket_warnings, [])

    def test_explicit_endpoint_is_preserved_even_when_run_dir_has_live_server(self) -> None:
        self._start_server(transport="tcp")
        with _DeadTCPPort() as dead_port:
            client = MemBridgeIPCClient(
                tcp_port=dead_port,
                auth_token="explicit-token",
                run_dir=self.paths.run_dir,
            )
            with self.assertRaises(ConnectionError):
                client.call("ping", timeout=0.15)

    def test_abrupt_client_disconnect_leaves_server_healthy(self) -> None:
        server = self._start_server(transport="tcp")
        for payload in (
            b'{"jsonrpc":"2.0","id":1,"method":"pi',
            b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}\n',
        ):
            raw = socket.create_connection(("127.0.0.1", server.tcp_port), timeout=2.0)
            try:
                raw.sendall(payload)
            finally:
                raw.close()
        time.sleep(0.05)
        client = MemBridgeIPCClient.from_run_dir(self.paths.run_dir)
        self.assertEqual(client.call("ping", timeout=2.0)["status"], "ok")


class _FailingBindSocket:
    def __init__(self) -> None:
        self.closed = False

    def setsockopt(self, *args) -> None:
        pass

    def bind(self, addr) -> None:
        raise OSError("simulated bind failure")

    def close(self) -> None:
        self.closed = True


class TestStartupAndPaths(_IPCTestCase):
    def test_failed_tcp_start_closes_socket_releases_lock_and_leaves_no_files(self) -> None:
        fake = _FailingBindSocket()
        server = MemBridgeIPCServer(self.daemon, transport="tcp")
        with mock.patch("membridge.daemon.ipc.socket.socket", return_value=fake):
            with self.assertRaises(OSError):
                server.start(background=True)
        self.assertTrue(fake.closed)
        self.assertFalse(server.port_path.exists())
        self.assertFalse(server.token_path.exists())
        lock = ExclusiveFileLock(self.paths.run_dir / "membridged.lock")
        try:
            lock.acquire()
        finally:
            lock.release()
        server.stop()

    def _make_long_home(self) -> MemBridgePaths:
        long_home = Path(self.tmp.name)
        for _ in range(6):
            long_home = long_home / ("segment_" + "x" * 20)
        long_home.mkdir(parents=True, exist_ok=True)
        paths = MemBridgePaths(long_home)
        return paths

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name != "nt", "Unix domain sockets only")
    def test_auto_transport_uses_authenticated_tcp_for_overlong_unix_path(self) -> None:
        paths = self._make_long_home()
        socket_path = paths.run_dir / "membridged.sock"
        self.assertGreater(_unix_socket_path_bytes(socket_path), 107)
        daemon = MemBridgeDaemon(paths)
        try:
            server = MemBridgeIPCServer(daemon, transport="auto")
            server.start(background=True)
            try:
                self.assertEqual(server.transport, "tcp")
                self.assertIsNotNone(server.tcp_port)
                self.assertIsNotNone(server.auth_token)
                self.assertFalse(socket_path.exists())
                self.assertTrue(server.port_path.exists())
                self.assertTrue(server.token_path.exists())
                self.assertEqual(stat.S_IMODE(os.stat(server.token_path).st_mode), 0o600)
                ping = MemBridgeIPCClient.from_run_dir(paths.run_dir).call("ping", timeout=2.0)
                self.assertEqual(ping["status"], "ok")
                self.assertEqual(ping["transport"], "tcp")
                bad = MemBridgeIPCClient(
                    tcp_port=server.tcp_port, auth_token="wrong-token"
                )
                with self.assertRaises(PermissionError):
                    bad.call("ping", timeout=2.0)
            finally:
                server.stop()
            self.assertFalse(server.port_path.exists())
            self.assertFalse(server.token_path.exists())
            self.assertFalse(socket_path.exists())
        finally:
            daemon.close()

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name != "nt", "Unix domain sockets only")
    def test_explicit_overlong_unix_path_fails_early_without_lock_or_socket_residue(self) -> None:
        paths = self._make_long_home()
        socket_path = paths.run_dir / "membridged.sock"
        self.assertGreater(_unix_socket_path_bytes(socket_path), 107)
        daemon = MemBridgeDaemon(paths)
        try:
            server = MemBridgeIPCServer(daemon, transport="unix")
            with self.assertRaises(RuntimeError) as raised:
                server.start(background=True)
            message = str(raised.exception).lower()
            self.assertIn("too long", message)
            self.assertIn("tcp", message)
            self.assertFalse(socket_path.exists())
            self.assertFalse((paths.run_dir / "membridged.lock").exists())
            lock = ExclusiveFileLock(paths.run_dir / "membridged.lock")
            try:
                lock.acquire()
            finally:
                lock.release()
            server.stop()
        finally:
            daemon.close()


if __name__ == "__main__":
    unittest.main()
