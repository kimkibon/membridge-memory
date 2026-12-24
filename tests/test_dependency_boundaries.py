from __future__ import annotations

import ast
import pathlib
import unittest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "membridge"
FORBIDDEN = ("membridge.mcp", "membridge.daemon.ipc")
# Full 완성 후 Lite(daemon-less)를 다시 파생할 수 있도록 코어 계층은 mcp/ipc를 모른다.
CORE_TARGETS = [
    SRC / "storage",
    SRC / "retrieval",
    SRC / "security",
    SRC / "models.py",
    SRC / "config.py",
    SRC / "daemon" / "core.py",
    SRC / "daemon" / "transactions.py",
    SRC / "daemon" / "consolidator.py",
    SRC / "daemon" / "llm_judge.py",
    SRC / "decision.py",
    SRC / "synthesis.py",
]


def _imported_modules(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
        elif isinstance(node, ast.Import):
            mods.update(alias.name for alias in node.names)
    return mods


class TestDependencyBoundaries(unittest.TestCase):
    def test_core_layers_do_not_import_mcp_or_ipc(self) -> None:
        violations: list[str] = []
        files: list[pathlib.Path] = []
        for target in CORE_TARGETS:
            if not target.exists():
                continue
            files.extend([target] if target.is_file() else sorted(target.rglob("*.py")))
        for f in files:
            for mod in _imported_modules(f):
                if any(mod == fb or mod.startswith(fb + ".") for fb in FORBIDDEN):
                    violations.append(f"{f.relative_to(SRC)} -> {mod}")
        self.assertEqual(violations, [])

    def test_core_layers_do_not_import_cli_or_ingest(self) -> None:
        # ingest/cli는 코어 위에 올라가는 계층이다(역방향 import 금지).
        violations: list[str] = []
        for target in (SRC / "storage", SRC / "retrieval", SRC / "security", SRC / "daemon" / "core.py",
                       SRC / "daemon" / "transactions.py"):
            files = [target] if target.is_file() else sorted(target.rglob("*.py"))
            for f in files:
                for mod in _imported_modules(f):
                    if mod in ("membridge.cli", "membridge.ingest") or mod.startswith(("membridge.cli.", "membridge.ingest.")):
                        violations.append(f"{f.relative_to(SRC)} -> {mod}")
        self.assertEqual(violations, [])


if __name__ == "__main__":
    unittest.main()
