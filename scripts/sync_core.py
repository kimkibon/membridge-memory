from __future__ import annotations

"""core/membridge 단일 소스를 각 배포 패키지로 vendoring 복사/검증한다.

사용:
    python scripts/sync_core.py          # core -> packages/*/src/membridge 복사(고아 코어 파일 정리 포함)
    python scripts/sync_core.py --check  # vendored 사본이 core와 동일하고 고아 파일이 없는지 검증(불일치 시 exit 1)

각 패키지 루트의 `.vendored_core_manifest.json`에 이전에 vendoring한 파일 목록을 저장해,
core에서 삭제/개명된 파일이 패키지에 남지 않도록 한다.
"""
import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
CORE = REPO / "core" / "membridge"
TARGETS = [
    REPO / "packages" / "membridge-full" / "src" / "membridge",
    REPO / "packages" / "membridge-lite" / "src" / "membridge",
]
MANIFEST_NAME = ".vendored_core_manifest.json"
# Full 전용 파일(코어 소유 디렉토리 안에 있지만 패키지 고유)
PACKAGE_OWNED_REL = {"daemon/ipc.py", "daemon/server.py"}
CORE_OWNED_DIRS = ("storage", "retrieval", "security")


def core_files() -> list[Path]:
    return sorted(
        p
        for p in CORE.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix in (".py", ".yaml", ".md")
    )


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest_path(package_root: Path) -> Path:
    return package_root / MANIFEST_NAME


def package_root_for(target: Path) -> Path:
    return target.parents[1]


def load_manifest(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        files = data.get("files") if isinstance(data, dict) else None
        return {str(k): str(v) for k, v in files.items()} if isinstance(files, dict) else {}
    except Exception:
        return {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    files = core_files()
    core_rel = {p.relative_to(CORE).as_posix() for p in files}
    core_hashes = {p.relative_to(CORE).as_posix(): sha256(p) for p in files}
    mismatches: list[str] = []

    for target in TARGETS:
        if not target.exists():
            mismatches.append(f"missing package src dir: {target}")
            continue
        pkg_root = package_root_for(target)
        mpath = manifest_path(pkg_root)
        prev_manifest = load_manifest(mpath)

        if args.check:
            for rel, h in core_hashes.items():
                dst = target / rel
                if not dst.exists():
                    mismatches.append(f"missing vendored file: {dst.relative_to(REPO)}")
                elif sha256(dst) != h:
                    mismatches.append(f"vendored drift: {dst.relative_to(REPO)}")
            for rel in sorted(set(prev_manifest) - core_rel):
                if (target / rel).exists():
                    mismatches.append(f"stale vendored file (orphan): {(target / rel).relative_to(REPO)}")
            for rel in sorted(core_rel - set(prev_manifest)):
                mismatches.append(f"unmanifested core file: {rel}")
            # manifest 해시도 최신인지 확인
            for rel, h in prev_manifest.items():
                if rel in core_hashes and core_hashes[rel] != h:
                    mismatches.append(f"manifest drift: {rel}")
            # 코어 소유 디렉토리에 매니페스트 밖 파일이 남아 있으면 고아로 간주
            for sub in CORE_OWNED_DIRS:
                d = target / sub
                if not d.exists():
                    continue
                for f in d.rglob("*"):
                    if f.is_file() and f.suffix in (".py", ".yaml"):
                        rel = f.relative_to(target).as_posix()
                        if rel not in core_rel:
                            mismatches.append(f"untracked file in core-owned dir: {f.relative_to(REPO)}")
            d = target / "daemon"
            if d.exists():
                for f in d.glob("*.py"):
                    rel = f.relative_to(target).as_posix()
                    if rel not in core_rel and rel not in PACKAGE_OWNED_REL:
                        mismatches.append(f"untracked file in daemon dir: {f.relative_to(REPO)}")
            continue

        # sync mode: 이전 manifest에 있었지만 지금 core에 없는 파일 삭제
        for rel in sorted(set(prev_manifest) - core_rel):
            orphan = target / rel
            if orphan.exists():
                orphan.unlink()
        for p in files:
            rel = p.relative_to(CORE)
            dst = target / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
        mpath.write_text(
            json.dumps({"files": core_hashes}, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        print(f"synced {len(files)} core files -> {target.relative_to(REPO)}")

    if args.check:
        if mismatches:
            print("VENDORING CHECK FAILED:")
            for m in mismatches:
                print("  -", m)
            return 1
        print(f"vendoring OK ({len(files)} core files x {len(TARGETS)} packages)")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
