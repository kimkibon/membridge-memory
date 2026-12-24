#!/usr/bin/env python3
"""MemBridge daemon login auto-start helper (Windows / macOS / Linux, stdlib only).

Usage:
  python scripts/service_setup.py install
  python scripts/service_setup.py status
  python scripts/service_setup.py uninstall
  python scripts/service_setup.py install --dry-run --platform linux --user-home /tmp/u --home /tmp/u/.membridge

Platforms:
  - Windows: Startup folder wrapper (.cmd) by default, or Task Scheduler (--windows-method schtasks)
  - macOS: ~/Library/LaunchAgents/com.membridge.daemon.plist (launchctl)
  - Linux: ~/.config/systemd/user/membridge.service (systemctl --user)
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

TASK_NAME = "MemBridgeDaemon"
SERVICE_NAME = "membridge.service"
PLIST_LABEL = "com.membridge.daemon"


def detect_platform(name: str = "auto") -> str:
    n = (name or "auto").strip().lower()
    if n in ("windows", "win32", "nt"):
        return "windows"
    if n in ("macos", "darwin", "mac", "osx"):
        return "macos"
    if n in ("linux", "posix"):
        return "linux"
    if n == "auto":
        if sys.platform.startswith("win"):
            return "windows"
        if sys.platform == "darwin":
            return "macos"
        return "linux"
    raise ValueError(f"unsupported platform: {name}")


def quote_arg(arg: str) -> str:
    if any(ch.isspace() for ch in arg) or '"' in arg:
        return '"' + arg.replace('"', '\\"') + '"'
    return arg


def service_file_path(platform: str, user_home: Path, *, windows_method: str = "startup") -> Path:
    if platform == "linux":
        return user_home / ".config" / "systemd" / "user" / SERVICE_NAME
    if platform == "macos":
        return user_home / "Library" / "LaunchAgents" / f"{PLIST_LABEL}.plist"
    if windows_method == "schtasks":
        return Path("")  # no file; scheduled task only
    return (
        user_home
        / "AppData"
        / "Roaming"
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
        / "membridge-daemon.cmd"
    )


def build_service_content(platform: str, membridged: str, home: Path, *, windows_method: str = "startup") -> str:
    if platform == "linux":
        exec_line = " ".join(quote_arg(a) for a in (membridged, "--home", str(home)))
        return (
            "[Unit]\n"
            "Description=MemBridge local memory daemon\n"
            "After=default.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"ExecStart={exec_line}\n"
            "Restart=on-failure\n"
            "RestartSec=3\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
    if platform == "macos":
        args = "\n".join(
            f"        <string>{_xml_escape(a)}</string>" for a in (membridged, "--home", str(home))
        )
        log_dir = str(home / "logs")
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n'
            "<dict>\n"
            "    <key>Label</key>\n"
            f"    <string>{PLIST_LABEL}</string>\n"
            "    <key>ProgramArguments</key>\n"
            "    <array>\n"
            f"{args}\n"
            "    </array>\n"
            "    <key>RunAtLoad</key>\n"
            "    <true/>\n"
            "    <key>KeepAlive</key>\n"
            "    <true/>\n"
            "    <key>StandardOutPath</key>\n"
            f"    <string>{_xml_escape(log_dir)}/launchd.out.log</string>\n"
            "    <key>StandardErrorPath</key>\n"
            f"    <string>{_xml_escape(log_dir)}/launchd.err.log</string>\n"
            "</dict>\n"
            "</plist>\n"
        )
    # windows
    if windows_method == "schtasks":
        return ""
    return (
        "@echo off\r\n"
        f'start "" {quote_arg(membridged)} --home {quote_arg(str(home))}\r\n'
    )


def _xml_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def planned_commands(
    platform: str,
    action: str,
    membridged: str,
    home: Path,
    user_home: Path,
    *,
    windows_method: str = "startup",
) -> list[list[str]]:
    path = service_file_path(platform, user_home, windows_method=windows_method)
    if action == "install":
        if platform == "linux":
            return [
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", SERVICE_NAME],
            ]
        if platform == "macos":
            return [["launchctl", "load", "-w", str(path)]]
        if windows_method == "schtasks":
            tr = f'"{membridged}" --home "{home}"'
            return [["schtasks", "/Create", "/SC", "ONLOGON", "/TN", TASK_NAME, "/TR", tr, "/F"]]
        return []
    if action == "uninstall":
        if platform == "linux":
            return [
                ["systemctl", "--user", "disable", "--now", SERVICE_NAME],
                ["systemctl", "--user", "daemon-reload"],
            ]
        if platform == "macos":
            return [["launchctl", "unload", "-w", str(path)]]
        if windows_method == "schtasks":
            return [["schtasks", "/Delete", "/TN", TASK_NAME, "/F"]]
        return []
    # status
    if platform == "linux":
        return [["systemctl", "--user", "is-active", SERVICE_NAME]]
    if platform == "macos":
        return [["launchctl", "list", PLIST_LABEL]]
    if windows_method == "schtasks":
        return [["schtasks", "/Query", "/TN", TASK_NAME]]
    return []


def run_setup(
    command: str,
    *,
    platform: str = "auto",
    home: Optional[Path] = None,
    user_home: Optional[Path] = None,
    membridged: Optional[str] = None,
    windows_method: str = "startup",
    dry_run: bool = False,
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    plat = detect_platform(platform)
    user_home = (user_home or Path.home()).expanduser()
    home = (home or (user_home / ".membridge")).expanduser()
    membridged = membridged or os.environ.get("MEMBRIDGE_BIN") or shutil.which("membridged") or "membridged"
    if windows_method not in ("startup", "schtasks"):
        raise ValueError("windows_method must be 'startup' or 'schtasks'")
    path = service_file_path(plat, user_home, windows_method=windows_method)
    content = build_service_content(plat, membridged, home, windows_method=windows_method) if str(path) not in ("", ".") else ""
    commands = planned_commands(plat, command, membridged, home, user_home, windows_method=windows_method)
    result: dict[str, Any] = {
        "command": command,
        "platform": plat,
        "home": str(home),
        "user_home": str(user_home),
        "membridged": membridged,
        "service_file": None if str(path) in ("", ".") else str(path),
        "content": content or None,
        "commands": commands,
        "dry_run": bool(dry_run),
        "planned_only": True,
    }
    if dry_run:
        return result
    result["planned_only"] = False
    if command in ("install", "uninstall"):
        if command == "install":
            if content and result["service_file"]:
                p = Path(result["service_file"])
                p.parent.mkdir(parents=True, exist_ok=True)
                if plat == "windows":
                    p.write_text(content, encoding="utf-8", newline="")
                else:
                    p.write_text(content, encoding="utf-8")
                    if plat == "macos":
                        (home / "logs").mkdir(parents=True, exist_ok=True)
        for cmd in commands:
            if command == "uninstall" and plat in ("linux", "macos"):
                pass
            try:
                proc = runner(cmd, capture_output=True, text=True, timeout=30)
                if proc.returncode != 0 and cmd[0] in ("systemctl", "launchctl", "schtasks"):
                    result.setdefault("warnings", []).append(
                        {"cmd": cmd, "returncode": proc.returncode, "stderr": (proc.stderr or "")[:300]}
                    )
            except Exception as exc:
                result.setdefault("warnings", []).append({"cmd": cmd, "error": str(exc)})
        if command == "uninstall" and result["service_file"]:
            p = Path(result["service_file"])
            if p.exists():
                p.unlink()
        result["installed"] = (
            bool(result["service_file"]) and Path(result["service_file"]).exists()
            if command == "install"
            else False
        )
    elif command == "status":
        installed = bool(result["service_file"]) and Path(result["service_file"]).exists()
        if plat == "windows" and windows_method == "schtasks":
            try:
                proc = runner(commands[0], capture_output=True, text=True, timeout=15)
                installed = proc.returncode == 0
            except Exception:
                installed = False
        result["installed"] = installed
        if commands:
            try:
                proc = runner(commands[0], capture_output=True, text=True, timeout=15)
                result["probe"] = {
                    "cmd": commands[0],
                    "returncode": proc.returncode,
                    "stdout": (proc.stdout or "").strip()[:500],
                    "stderr": (proc.stderr or "").strip()[:300],
                }
            except Exception as exc:
                result["probe"] = {"cmd": commands[0], "error": str(exc)}
    return result


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Install/uninstall/login-auto-start MemBridge daemon service")
    ap.add_argument("command", choices=("install", "uninstall", "status"))
    ap.add_argument("--platform", default="auto", choices=("auto", "windows", "macos", "linux"))
    ap.add_argument("--home", default=None, help="MemBridge home directory (default: ~/.membridge)")
    ap.add_argument("--user-home", default=None, help="User home directory for service files/logs")
    ap.add_argument("--membridged", default=None, help="Path to membridged executable")
    ap.add_argument("--windows-method", default="startup", choices=("startup", "schtasks"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    try:
        res = run_setup(
            args.command,
            platform=args.platform,
            home=Path(args.home) if args.home else None,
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


if __name__ == "__main__":
    raise SystemExit(main())
