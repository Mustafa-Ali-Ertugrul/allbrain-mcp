"""Lightweight pure-stdlib Python AST symbol extractor.

Extracts top-level classes (with methods), top-level functions, and imports
from Python source files without external dependencies or infrastructure imports.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

_PYTHON_SUFFIXES = frozenset({".py", ".pyi"})


def _empty_result(
    file_path: str,
    *,
    truncated: bool = False,
    error: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "file_path": file_path,
        "classes": [],
        "functions": [],
        "imports": [],
        "truncated": truncated,
    }
    if error is not None:
        result["error"] = error
    return result


def _extract_class(node: ast.ClassDef) -> dict[str, Any]:
    methods = [
        {
            "name": child.name,
            "lineno": child.lineno,
            "is_async": isinstance(child, ast.AsyncFunctionDef),
        }
        for child in node.body
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    return {
        "name": node.name,
        "lineno": node.lineno,
        "methods": methods,
    }


def _extract_imports(tree: ast.Module) -> list[str]:
    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            if node.module:
                imports.add(f"{prefix}{node.module}")
            else:
                for alias in node.names:
                    imports.add(f"{prefix}{alias.name}")
    return sorted(imports)


def _read_bounded_source(path: Path, max_bytes: int) -> tuple[str, bool]:
    limit = max(0, int(max_bytes))
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    truncated = len(raw) > limit
    if truncated:
        raw = raw[:limit]
    return raw.decode("utf-8-sig", errors="replace"), truncated


def _parse_source(source: str, filename: str, *, truncated: bool) -> ast.Module:
    try:
        return ast.parse(source, filename=filename)
    except SyntaxError:
        if not truncated:
            raise
        cut = source.rfind("\n")
        if cut <= 0:
            raise
        return ast.parse(source[:cut], filename=filename)


def extract_python_symbols(file_path: str | Path, *, max_bytes: int = 256 * 1024) -> dict[str, Any]:
    """Extract classes, methods, functions, and imports from a Python source file.

    Returns an empty structure with an ``"error"`` key for non-Python files,
    unreadable files, or syntax errors.
    """
    path = Path(file_path)
    path_str = str(path)
    if path.suffix.lower() not in _PYTHON_SUFFIXES:
        return _empty_result(path_str, error=f"not a Python file: {path.suffix or 'no extension'}")

    try:
        source, truncated = _read_bounded_source(path, max_bytes)
    except OSError as exc:
        return _empty_result(path_str, error=str(exc))

    try:
        tree = _parse_source(source, path_str, truncated=truncated)
    except (SyntaxError, ValueError) as exc:
        return _empty_result(path_str, truncated=truncated, error=str(exc))

    classes = [_extract_class(node) for node in tree.body if isinstance(node, ast.ClassDef)]
    functions = [
        {
            "name": node.name,
            "lineno": node.lineno,
            "is_async": isinstance(node, ast.AsyncFunctionDef),
        }
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    return {
        "file_path": path_str,
        "classes": classes,
        "functions": functions,
        "imports": _extract_imports(tree),
        "truncated": truncated,
    }
