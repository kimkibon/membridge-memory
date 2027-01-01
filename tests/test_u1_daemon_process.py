import gc
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.ipc import MemBridgeIPCClient
from membridge.mcp.stdio_server import make_session_caller


def _child_env(user: Path, tmp: Path) -> dict:
    env = {}
    for key in (
        "PATH",
        "SYSTEMROOT",
        "SystemRoot",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "LD_LIBRARY_PATH",
        "DYLD_LIBRARY_PATH",
    ):
        value = os.environ.get(key)
        if value:
            env[key] = value
    pythonpath = os.environ.get("PYTHONPATH")
    if pythonpath:
        entries = [
            os.path.abspath(entry)
            for entry in pythonpath.split(os.pathsep)
            if entry
        ]
        if entries:
            env["PYTHONPATH"] = os.pathsep.join(entries)
    env.update(
        {
            "HOME": str(user),
            "USERPROFILE": str(user),
            "TMPDIR": str(tmp),
            "TMP": str(tmp),
            "TEMP": str(tmp),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )
    return env


def _read_endpoint(run_dir: Path):
    try:
        port = int((run_dir / "membridged.port").read_text(encoding="utf-8").strip())
        token = (run_dir / "membridged.token").read_text(encoding="utf-8").strip()
    except (OSError, ValueError, UnicodeError):
        return None
    if not 0 < port < 65536 or not token:
        return None
    return port, token


def _probe(port: int, token: str, timeout: float = 0.5) -> bool:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "ping",
        "params": {},
        "auth_token": token,
    }
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf and len(buf) < 65536:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
        response = json.loads(buf.split(b"\n", 1)[0].decode("utf-8")) if buf else {}
    except (OSError, ValueError, UnicodeError):
        return False
    result = response.get("result")
    return (
        "error" not in response
        and isinstance(result, dict)
        and result.get("status") == "ok"
        and result.get("transport") == "tcp"
    )


def _wait_ready(proc: subprocess.Popen, run_dir: Path, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return None
        endpoint = _read_endpoint(run_dir)
        if endpoint is not None and _probe(*endpoint):
            return endpoint
        time.sleep(0.05)
    return None


class TestDaemonProcess(unittest.TestCase):
    def _spawn(self, root: Path, home: Path, env: dict, index: int):
        command = [
            sys.executable,
            "-B",
            "-W",
            "always::ResourceWarning",
            "-c",
            "from membridge.daemon.server import main; main()",
            "--home",
            str(home),
            "--transport",
            "tcp",
        ]
        stderr_path = root / f"daemon-{index}.stderr"
        with open(root / f"daemon-{index}.stdout", "wb") as out, open(
            stderr_path, "wb"
        ) as err:
            proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                env=env,
                cwd=str(root),
            )
        return proc, stderr_path

    def _stop(self, proc) -> None:
        if proc is None:
            return
        if proc.poll() is None:
            try:
                if os.name == "nt":
                    proc.terminate()
                else:
                    proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
        for action, timeout in ((None, 4.0), ("terminate", 3.0), ("kill", 2.0)):
            if action == "terminate":
                proc.terminate()
            elif action == "kill":
                proc.kill()
            try:
                proc.wait(timeout=timeout)
                return
            except subprocess.TimeoutExpired:
                continue
        self.fail("daemon process was not reaped")

    def _ping(self, client, message: str) -> None:
        result = client.call("ping", timeout=5.0)
        self.assertIsInstance(result, dict, message)
        self.assertEqual(result.get("status"), "ok", message)
        self.assertEqual(result.get("transport"), "tcp", message)

    def _read(self, caller, message: str) -> None:
        result = caller("list_pending", {"limit": 5})
        self.assertIsInstance(result, dict, message)
        self.assertIn("pending", result, message)

    def _close_checks(self, proc, client, port: int, token: str, cycle: int) -> None:
        self.assertIsNone(
            proc.poll(), f"cycle {cycle}: daemon exited before close tests"
        )
        self.assertTrue(
            _probe(port, token, timeout=2.0),
            f"cycle {cycle}: graceful authenticated ping failed",
        )
        self.assertIsNone(
            proc.poll(), f"cycle {cycle}: daemon exited after graceful close"
        )
        self._ping(client, f"cycle {cycle}: RPC after graceful close")
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(b'{"jsonrpc":"2.0","id":2,"method":"pi')
            linger = (
                struct.pack("HH", 1, 0)
                if os.name == "nt"
                else struct.pack("ii", 1, 0)
            )
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        time.sleep(0.02)
        self.assertIsNone(
            proc.poll(), f"cycle {cycle}: daemon exited after abrupt close"
        )
        self._ping(client, f"cycle {cycle}: RPC after abrupt close")

    def test_tcp_process_restart_recovery_and_partial_clients(self) -> None:
        with tempfile.TemporaryDirectory(prefix="u1-proc-") as temp:
            root = Path(temp)
            home = root / "home"
            user = root / "user"
            child_tmp = root / "tmp"
            user.mkdir()
            child_tmp.mkdir()
            env = _child_env(user, child_tmp)
            run_dir = MemBridgePaths(home).run_dir
            bind = {
                "project_id": "u1-proc",
                "agent_id": "proc",
                "mode": "project",
                "domains": [],
                "supports_turn_hooks": False,
            }
            children = []
            stderr_paths = []
            active = None
            ports_changed = False
            previous_session = None
            previous_port = None
            previous_token = None
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                try:
                    proc, err_path = self._spawn(root, home, env, 0)
                    children.append(proc)
                    stderr_paths.append(err_path)
                    active = proc
                    endpoint = _wait_ready(proc, run_dir)
                    self.assertIsNotNone(endpoint, "initial daemon not ready")
                    previous_port, previous_token = endpoint
                    client = MemBridgeIPCClient.from_run_dir(run_dir)
                    raw_call = client.call

                    def bounded(method, params=None, *, timeout=5.0):
                        return raw_call(method, params, timeout=timeout)

                    client.call = bounded
                    caller, state = make_session_caller(client, dict(bind))
                    previous_session = state.get("session_id")
                    self.assertTrue(previous_session, "initial session id")
                    self._stop(active)
                    active = None
                    for cycle in range(1, 11):
                        proc, err_path = self._spawn(root, home, env, cycle)
                        children.append(proc)
                        stderr_paths.append(err_path)
                        active = proc
                        endpoint = _wait_ready(proc, run_dir)
                        self.assertIsNotNone(
                            endpoint, f"cycle {cycle}: daemon not ready"
                        )
                        port, token = endpoint
                        ports_changed = ports_changed or port != previous_port
                        self.assertTrue(
                            token != previous_token,
                            f"cycle {cycle}: endpoint credentials did not rotate",
                        )
                        previous_port = port
                        previous_token = token
                        self._ping(client, f"cycle {cycle}: first ping")
                        self._read(caller, f"cycle {cycle}: session read")
                        current_session = state.get("session_id")
                        self.assertTrue(
                            current_session
                            and current_session != previous_session,
                            f"cycle {cycle}: session did not rebind",
                        )
                        previous_session = current_session
                        self._close_checks(proc, client, port, token, cycle)
                        self._stop(active)
                        active = None
                    self.assertTrue(
                        ports_changed, "port did not change across restarts"
                    )
                finally:
                    self._stop(active)
                    for proc in children:
                        if proc.poll() is None:
                            self._stop(proc)
                    gc.collect()
                for index, path in enumerate(stderr_paths):
                    stderr_text = path.read_text(encoding="utf-8")
                    self.assertNotIn(
                        "ResourceWarning",
                        stderr_text,
                        f"daemon {index}: child ResourceWarning detected",
                    )
                    self.assertNotIn(
                        "Exception in thread",
                        stderr_text,
                        f"daemon {index}: uncaught thread exception detected",
                    )
            socket_warnings = [
                w
                for w in caught
                if issubclass(w.category, ResourceWarning)
                and "socket" in str(w.message).lower()
            ]
            self.assertEqual(
                len(socket_warnings), 0, "parent socket ResourceWarning detected"
            )


if __name__ == "__main__":
    unittest.main()
