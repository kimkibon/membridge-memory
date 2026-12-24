#!/usr/bin/env python3
"""MemBridge local notes connector (stdlib only).

Watches a local markdown/text notes folder (e.g. an Obsidian vault) and ingests new or
changed files through `membridge ingest --source note --author self --source-ref <file:hash>`.

Dedupe is enforced twice: a lightweight local state file skips unchanged files, and
MemBridge's own `ingest_sources(source, source_ref)` (plus WAL idempotency key) rejects
duplicates even if the state file is lost or two connectors run concurrently.
Secrets in notes are masked by MemBridge's Pre-WAL sanitizer on ingest.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

DEFAULT_EXTENSIONS = (".md", ".markdown", ".txt")


def _blob(path: Path) -> bytes:
    return path.read_bytes()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def iter_note_files(folder: Path, extensions: tuple[str, ...] = DEFAULT_EXTENSIONS) -> list[Path]:
    if not folder.exists():
        return []
    exts = tuple(e.lower() for e in extensions)
    files: list[Path] = []
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            if name.startswith("."):
                continue
            p = Path(root) / name
            if p.suffix.lower() in exts and p.is_file():
                files.append(p)
    return sorted(files)


def source_ref_for(path: Path, folder: Optional[Path] = None) -> str:
    """Stable dedupe reference: file:<sha256>. content hash 기반이라 이동/이름변경에도 중복 방지."""
    return f"file:{sha256_file(path)}"


def default_membridge_cmd() -> list[str]:
    env = os.environ.get("MEMBRIDGE_CMD")
    if env:
        return shlex.split(env)
    exe = shutil.which("membridge")
    if exe:
        return [exe]
    return [sys.executable, "-m", "membridge.cli.main"]


def build_ingest_cmd(
    *,
    membridge_cmd: list[str],
    home: Path,
    file_path: Path,
    source_ref: str,
    source: str = "note",
    author: str = "self",
    scope: str = "global/user",
) -> list[str]:
    return [
        *membridge_cmd,
        "--home",
        str(home),
        "ingest",
        "--source",
        source,
        "--author",
        author,
        "--source-ref",
        source_ref,
        "--scope",
        scope,
        "--file",
        str(file_path),
    ]


def invoke_ingest(
    cmd: list[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: int = 120,
) -> dict[str, Any]:
    proc = runner(cmd, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    try:
        parsed = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError:
        parsed = {"status": "error", "error": "INVALID_INGEST_OUTPUT", "stdout": stdout[:500]}
    if proc.returncode != 0 or parsed.get("error"):
        parsed.setdefault("status", "error")
        parsed.setdefault("returncode", proc.returncode)
        if stderr:
            parsed.setdefault("stderr", stderr[:500])
    return parsed


def load_state(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        files = data.get("files") if isinstance(data, dict) else {}
        if isinstance(files, dict):
            return {str(k): str(v) for k, v in files.items()}
    except Exception:
        pass
    return {}


def save_state(path: Path, state: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps({"version": 1, "updated_at": int(time.time()), "files": state}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(path)


def run_once(
    folder: Path,
    *,
    home: Path,
    state_file: Path,
    scope: str = "global/user",
    source: str = "note",
    author: str = "self",
    extensions: tuple[str, ...] = DEFAULT_EXTENSIONS,
    membridge_cmd: Optional[list[str]] = None,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    cmd_base = membridge_cmd or default_membridge_cmd()
    state = load_state(state_file)
    files = iter_note_files(folder, extensions)
    ingested: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    unchanged = 0
    errors: list[dict[str, Any]] = []
    changed_state = False
    for path in files:
        key = str(path.resolve())
        try:
            digest = sha256_file(path)
        except OSError as exc:
            errors.append({"file": key, "error": str(exc)})
            continue
        if state.get(key) == digest:
            unchanged += 1
            continue
        source_ref = f"file:{digest}"
        cmd = build_ingest_cmd(
            membridge_cmd=cmd_base,
            home=home,
            file_path=path,
            source_ref=source_ref,
            source=source,
            author=author,
            scope=scope,
        )
        if dry_run:
            ingested.append({"file": key, "source_ref": source_ref, "dry_run": True, "cmd": cmd})
            continue
        try:
            res = invoke_ingest(cmd, runner=runner)
        except Exception as exc:
            errors.append({"file": key, "source_ref": source_ref, "error": str(exc)})
            continue
        status = str(res.get("status", "error"))
        if status == "ingested":
            ingested.append({"file": key, "source_ref": source_ref, "memory_id": res.get("memory_id")})
            state[key] = digest
            changed_state = True
        elif status == "skipped_duplicate":
            duplicates.append({"file": key, "source_ref": source_ref, "memory_id": res.get("memory_id")})
            state[key] = digest
            changed_state = True
        else:
            errors.append({"file": key, "source_ref": source_ref, "error": res.get("error") or res.get("message") or status})
    if changed_state and not dry_run:
        save_state(state_file, state)
    return {
        "folder": str(folder),
        "files_seen": len(files),
        "unchanged": unchanged,
        "ingested": ingested,
        "duplicates": duplicates,
        "errors": errors,
        "state_file": str(state_file),
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="MemBridge local notes/markdown connector (stdlib only)")
    ap.add_argument("--folder", required=True, help="Notes folder or Obsidian vault path")
    ap.add_argument("--home", default=os.environ.get("MEMBRIDGE_HOME", str(Path.home() / ".membridge")))
    ap.add_argument("--scope", default="global/user")
    ap.add_argument("--source", default="note")
    ap.add_argument("--author", default="self", choices=("self", "external"))
    ap.add_argument("--extensions", default=",".join(DEFAULT_EXTENSIONS), help="Comma-separated extensions")
    ap.add_argument("--state-file", default=None)
    ap.add_argument("--membridge-cmd", default=None, help="Override membridge executable (shell-like string)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--interval", type=float, default=0.0, help="Repeat scan every N seconds (0 = once)")
    args = ap.parse_args(argv)
    folder = Path(args.folder).expanduser()
    home = Path(args.home).expanduser()
    state_file = (
        Path(args.state_file).expanduser()
        if args.state_file
        else home / "connectors" / "watch_notes_state.json"
    )
    extensions = tuple(e.strip() for e in args.extensions.split(",") if e.strip())
    membridge_cmd = shlex.split(args.membridge_cmd) if args.membridge_cmd else None
    while True:
        summary = run_once(
            folder,
            home=home,
            state_file=state_file,
            scope=args.scope,
            source=args.source,
            author=args.author,
            extensions=extensions,
            membridge_cmd=membridge_cmd,
            dry_run=bool(args.dry_run),
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        if args.interval <= 0:
            return 1 if summary["errors"] else 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
