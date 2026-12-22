"""Golden vectors for the canonical project key (migration 0013).

The key is a pure function of the path string: Unicode NFC, forward-slash
separators, no trailing separators, case preserved.  No host OS, environment
or filesystem access is involved, so the same input yields the same key on
SQLite, PostgreSQL and every platform.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from allbrain.storage.project_repository import _compute_project_key

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "allbrain"
    / "storage"
    / "migrations"
    / "versions"
    / "0013_canonical_key.py"
)


def _load_migration_key_function():
    """Load the migration-local ``_compute_canonical_key`` without importing app helpers."""
    spec = importlib.util.spec_from_file_location("migration_0013_canonical_key", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._compute_canonical_key


@pytest.fixture
def migration_key():
    return _load_migration_key_function()


GOLDEN_VECTORS = [
    # (input path, expected key)
    ("C:/Users/Ali/project", "C:/Users/Ali/project"),
    ("C:\\Users\\Ali\\project", "C:/Users/Ali/project"),
    ("C:\\Users\\Ali\\project\\", "C:/Users/Ali/project"),
    ("/home/ali/project/", "/home/ali/project"),
    ("/home/ali/project//", "/home/ali/project"),
    ("/", "/"),
    ("//server/share/", "//server/share"),
    ("café", "café"),
    ("cafe\u0301", "café"),  # NFD -> NFC
    ("Ma\u0301s-tst", "Más-tst"),  # combining mark precomposed by NFC
    ("rel/project", "rel/project"),
]


def test_migration_key_golden_vectors(migration_key):
    for input_path, expected in GOLDEN_VECTORS:
        assert migration_key(input_path) == expected, input_path


def test_app_key_matches_migration_key(migration_key):
    """The app helper must be bit-identical to the frozen migration logic."""
    for input_path, expected in GOLDEN_VECTORS:
        assert _compute_project_key(input_path) == migration_key(input_path) == expected, input_path


def test_empty_key_is_invalid(migration_key):
    """An empty path yields an empty key, which the migration rejects before DDL."""
    assert migration_key("") == ""
    assert migration_key(None) == ""
    assert _compute_project_key("") == ""
    assert _compute_project_key(None) == ""


def test_key_is_case_sensitive():
    """Binary uniqueness: case variants are distinct keys (resolved by alias lookup)."""
    migration_key = _load_migration_key_function()
    assert migration_key("C:/Foo") == "C:/Foo"
    assert migration_key("c:/foo") == "c:/foo"
    assert migration_key("C:/Foo") != migration_key("c:/foo")
