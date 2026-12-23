from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

from membridge.config import MemBridgePaths
from membridge.daemon.core import MemBridgeDaemon
from membridge.daemon.lockfile import DaemonLockError, ExclusiveFileLock
from membridge.daemon.profile_renderer import render_core_profile
from membridge.security.gate import expire_stale_pending


def main() -> None:
    import argparse
    from membridge.daemon.ipc import MemBridgeIPCServer

    parser = argparse.ArgumentParser(prog="membridged", description="MemBridge single-writer daemon")
    parser.add_argument("--home", default=os.environ.get("MEMBRIDGE_HOME", "~/.membridge"))
    parser.add_argument("--transport", choices=("auto", "unix", "tcp"), default=None)
    parser.add_argument("--once", action="store_true", help="Run reconciliation, WAL flush, GC and exit")
    args = parser.parse_args()

    home = Path(args.home).expanduser()
    paths = MemBridgePaths(home)

    # v0.8: 어떤 쓰기(복구·WAL·GC·스냅샷)보다 먼저 writer 락을 획득한다.
    # --once도 동일하게 락을 거쳐 다른 상주 데몬과 동시에 상태를 만지지 않도록 보장한다.
    lock = ExclusiveFileLock(paths.run_dir / "membridged.lock")
    try:
        lock.acquire()
    except DaemonLockError:
        print(
            json.dumps(
                {
                    "error": "DAEMON_ALREADY_RUNNING",
                    "message": f"Another membridged instance already holds {paths.run_dir / 'membridged.lock'}",
                    "hint": "The existing daemon keeps serving; point clients at it (run/ endpoint files are unchanged).",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        raise SystemExit(1)

    try:
        daemon = MemBridgeDaemon(paths)
        try:
            report = daemon.reconcile_on_startup()
            wal_report = daemon.flush_wal()
            gc_report = daemon.run_gc_all_scopes()
            render_core_profile(
                daemon.paths,
                daemon.state_conn,
                project_id="default",
                global_pinned_budget=daemon.config.profile.global_pinned_budget,
                project_pinned_budget=daemon.config.profile.project_pinned_budget,
                snapshot_budget=daemon.config.profile.snapshot_budget,
                total_token_budget=daemon.config.profile.total_token_budget,
            )
            print("membridged startup:", {"reconcile": report, "wal": wal_report, "gc": gc_report})
            if args.once:
                return

            transport = args.transport or daemon.config.ipc.transport
            server = MemBridgeIPCServer(daemon, transport=transport, lock=lock)
            stop_bg = threading.Event()

            def _maintenance_loop() -> None:
                wal_int = max(5, daemon.config.judge.wal_flush_interval_seconds)
                gc_int = max(30, daemon.config.gc.interval_seconds)
                last_wal = time.monotonic()
                last_gc = time.monotonic()
                while not stop_bg.wait(timeout=5.0):
                    now = time.monotonic()
                    if now - last_wal >= wal_int:
                        try:
                            with server._write_lock:
                                daemon.flush_wal()
                        except Exception as exc:
                            # P0-2: 유지보수 스레드가 예외로 죽어 WAL/GC가 영구 정지하지 않게 한다.
                            print(f"membridged maintenance wal_flush failed: {exc!r}", file=sys.stderr)
                        last_wal = now
                    if now - last_gc >= gc_int:
                        try:
                            with server._write_lock:
                                daemon.run_gc_all_scopes()
                                expire_stale_pending(daemon.state_conn)
                                daemon.compact_events(force=False)
                        except Exception as exc:
                            print(f"membridged maintenance gc failed: {exc!r}", file=sys.stderr)
                        last_gc = now

            bg_thread = threading.Thread(target=_maintenance_loop, daemon=True)
            bg_thread.start()
            try:
                server.start(background=False)
            except KeyboardInterrupt:
                pass
            finally:
                stop_bg.set()
                server.stop()
        finally:
            daemon.close()
    finally:
        lock.release()
