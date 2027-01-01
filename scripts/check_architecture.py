#!/usr/bin/env python3
"""Fail-closed import-boundary checks for architectural layers."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

EXEMPT_ROOTS = {"api", "cli", "server", "storage", "ui"}
INFRASTRUCTURE_PREFIXES = ("allbrain.server", "allbrain.storage")
CONTEXTS = frozenset({"analysis", "collaboration", "governance", "learning", "memory", "reasoning"})
BASELINE_PATH = Path(__file__).resolve().with_name("architecture_edge_baseline.txt")


def _imports(path: Path) -> tuple[list[tuple[int, str]], ast.Module] | None:
    try:
        source = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        print(f"ERROR: Failed to read {path}: {exc}", file=sys.stderr)
        return None
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        print(f"ERROR: Failed to parse {path}: {exc}", file=sys.stderr)
        return None
    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imports.append((node.lineno, node.module))
        elif isinstance(node, ast.Import):
            imports.extend((node.lineno, alias.name) for alias in node.names)
    return imports, tree


def _module_name(pkg: Path, path: Path) -> str:
    rel = path.relative_to(pkg).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def load_edge_baseline(path: Path = BASELINE_PATH) -> frozenset[tuple[str, str]]:
    if not path.is_file():
        return frozenset()
    entries: set[tuple[str, str]] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "|" not in line:
            continue
        source, target = line.split("|", 1)
        entries.add((source.strip(), target.strip()))
    return frozenset(entries)


def cross_context_edges(root: Path) -> set[tuple[str, int, str, str]]:
    src = root / "src"
    pkg = src / "allbrain"
    edges: set[tuple[str, int, str, str]] = set()
    for path in sorted(pkg.rglob("*.py")):
        rel = path.relative_to(pkg)
        if len(rel.parts) < 3 or rel.parts[0] != "domains" or rel.parts[1] not in CONTEXTS:
            continue
        from_context = rel.parts[1]
        mod = _module_name(pkg, path)
        try:
            tree = ast.parse(path.read_text("utf-8-sig"))
        except (OSError, UnicodeError, SyntaxError):
            continue
        for node in ast.walk(tree):
            targets: list[str] = []
            if isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = (
                        ("allbrain." + mod).split(".")
                        if path.name == "__init__.py"
                        else ("allbrain." + mod).split(".")[:-1]
                    )
                    parts = parts[: len(parts) - node.level + 1]
                    base = ".".join(parts + ([base] if base else []))
                targets = [base] + [base + "." + a.name for a in node.names]
            elif isinstance(node, ast.Import):
                targets = [a.name for a in node.names]
            else:
                continue
            for raw_target in targets:
                target = raw_target
                while (
                    target
                    and not (src / (target.replace(".", "/") + ".py")).exists()
                    and not (src / target.replace(".", "/") / "__init__.py").exists()
                ):
                    target = target.rpartition(".")[0]
                if not target:
                    fallback_parts = raw_target.split(".")
                    if (
                        len(fallback_parts) >= 3
                        and fallback_parts[0] == "allbrain"
                        and fallback_parts[1] == "domains"
                        and fallback_parts[2] in CONTEXTS
                        and fallback_parts[2] != from_context
                    ):
                        edges.add((mod, node.lineno, raw_target, fallback_parts[2]))
                    continue
                tp = src / (target.replace(".", "/") + ".py")
                troot = src / target.replace(".", "/") / "__init__.py"
                tpath = tp if tp.exists() else troot
                trel = tpath.relative_to(pkg)
                if (
                    len(trel.parts) >= 3
                    and trel.parts[0] == "domains"
                    and trel.parts[1] in CONTEXTS
                    and trel.parts[1] != from_context
                ):
                    edges.add((mod, node.lineno, target, trel.parts[1]))
    return edges


def main() -> int:
    root = Path("src/allbrain")
    failures: list[str] = []
    scan_ok = True
    for path in sorted(root.rglob("*.py")):
        parsed = _imports(path)
        if parsed is None:
            scan_ok = False
            continue
        imports, tree = parsed
        relative = path.relative_to(root)
        package_root = relative.parts[0]
        if package_root == "domains" and len(relative.parts) > 2:
            package_root = relative.parts[2]
        if relative.parts[:3] == ("server", "tools", path.name) and path.name != "decorators.py":
            for node in tree.body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.endswith("_impl"):
                    continue
                decorated = any(
                    isinstance(decorator, ast.Name) and decorator.id == "handle_tool_errors"
                    for decorator in node.decorator_list
                )
                if not decorated:
                    failures.append(f"{relative.as_posix()}:{node.lineno} tool {node.name} must use handle_tool_errors")
        for lineno, imported in imports:
            if package_root == "storage" and imported.startswith("allbrain.server"):
                failures.append(f"{relative.as_posix()}:{lineno} imports forbidden {imported}")
                continue
            if not imported.startswith(INFRASTRUCTURE_PREFIXES):
                continue
            if package_root == "runtime_core" or package_root not in EXEMPT_ROOTS:
                failures.append(f"{relative.as_posix()}:{lineno} imports forbidden {imported}")

    if not root.is_dir():
        print(f"ERROR: package root missing: {root}", file=sys.stderr)
        return 1
    baseline = load_edge_baseline()
    edges = cross_context_edges(Path("."))
    current = {(mod, target) for mod, _lineno, target, _ctx in edges}
    for mod, lineno, target, to_ctx in sorted(edges):
        if (mod, target) not in baseline:
            failures.append(
                f"{mod}:{lineno} imports {target} ({to_ctx}): new cross-context edge; "
                "move shared code to core/ or document it in the baseline"
            )
    for mod, target in sorted(baseline - current):
        failures.append(f"baseline edge no longer exists; remove it: {mod}|{target}")

    for failure in failures:
        print(f"ERROR: {failure}", file=sys.stderr)
    if not scan_ok or failures:
        return 1
    print("OK: architecture import boundaries passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
