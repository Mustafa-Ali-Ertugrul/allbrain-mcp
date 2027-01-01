from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from allbrain.models.schemas import UserInputError
from allbrain.security.input_guard import validate_relative_project_path
from allbrain.server.tools.collaboration import (
    claim_paths_impl,
    list_locks_impl,
    release_paths_impl,
)
from allbrain.server.tools.memory import get_file_history_impl
from tests._helpers import make_context

INVALID_PATHS = [
    "../secret.py",
    "../../Windows/System32/drivers/etc/hosts",
    "src/../../etc/passwd",
    "/etc/passwd",
    "C:/Windows/win.ini",
    "C:\\Windows\\win.ini",
    "\\\\server\\share\\file",
    "~/secret",
    "a\x00b",
    "",
    "   ",
    "~",
    "/",
    "./",
]

VALID_LOCK_CASES = [
    ("src/app.py", "src/app.py"),
    ("src\\auth\\", "src/auth"),
    ("src/**", "src/**"),
    ("src/*.py", "src/*.py"),
    ("*", "*"),
    (".", "."),
]


@pytest.mark.parametrize("bad_path", INVALID_PATHS)
def test_validate_relative_project_path_rejects_traversal_and_absolute(bad_path: str) -> None:
    with pytest.raises(UserInputError):
        validate_relative_project_path(bad_path)


@pytest.mark.parametrize(("raw", "expected"), VALID_LOCK_CASES)
def test_validate_relative_project_path_accepts_valid_paths_and_globs(raw: str, expected: str) -> None:
    assert validate_relative_project_path(raw) == expected


@pytest.mark.parametrize("bad_path", [p for p in INVALID_PATHS if p not in {"", "   "}])
def test_collab_and_file_history_tools_reject_traversal_paths(tmp_path: Path, bad_path: str) -> None:
    context = make_context(tmp_path)
    expected_code = "validation_error" if "\x00" in bad_path else "user_input_error"

    claim = claim_paths_impl(context, paths=[bad_path])
    assert claim.ok is False
    assert claim.error_code == expected_code
    assert claim.data is None

    release = release_paths_impl(context, paths=[bad_path])
    assert release.ok is False
    assert release.error_code == expected_code
    assert release.data is None

    locks = list_locks_impl(context, path_prefix=bad_path)
    assert locks.ok is False
    assert locks.error_code == expected_code
    assert locks.data is None

    hist = get_file_history_impl(context, path=bad_path)
    assert hist.ok is False
    assert hist.error_code == expected_code
    assert hist.data is None


def test_collab_repository_rejects_null_byte_and_empty_paths(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for bad in ("a\x00b", "", "   "):
        with pytest.raises(UserInputError):
            context.repository.collab.claim_paths(context.project_path, paths=[bad], owner_agent="alice")
        with pytest.raises(UserInputError):
            context.repository.collab.release_paths(context.project_path, owner_agent="alice", paths=[bad])
    with pytest.raises(UserInputError):
        context.repository.collab.list_active_locks(context.project_path, path_prefix="a\x00b")
    with pytest.raises(UserInputError):
        context.repository.collab.list_active_locks(context.project_path, path_prefix="   ")


def test_collab_and_file_history_accept_valid_relative_paths_and_globs(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    project_dir = Path(context.project_path)
    (project_dir / "src").mkdir(parents=True, exist_ok=True)
    (project_dir / "src" / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")

    for raw, expected in [("src/app.py", "src/app.py"), ("src\\auth\\", "src/auth"), ("src/**", "src/**"), ("*", "*")]:
        claim = claim_paths_impl(context, paths=[raw])
        assert claim.ok, claim.error
        assert claim.data["acquired"][0]["path_pattern"] == expected

        listed = list_locks_impl(context, path_prefix=raw)
        assert listed.ok, listed.error
        assert listed.data["count"] >= 1

        released = release_paths_impl(context, paths=[raw])
        assert released.ok, released.error
        assert released.data["released_count"] >= 1

    hist = get_file_history_impl(context, path="src/app.py", include_symbols=True)
    assert hist.ok, hist.error
    assert hist.data["path"] == "src/app.py"
    assert hist.data["symbols"] is not None


def test_get_file_history_blocks_symlink_escape(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    project_dir = Path(context.project_path)
    outside = tmp_path / "outside_secret.py"
    outside.write_text("SECRET = 'leak'\n", encoding="utf-8")
    link_path = project_dir / "escape.py"

    try:
        os.symlink(outside, link_path)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation unavailable in this environment: {exc}")

    res = get_file_history_impl(context, path="escape.py", include_symbols=True)
    assert res.ok is False
    assert res.error_code == "user_input_error"
    assert res.data is None


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist only on Windows")
def test_get_file_history_blocks_junction_escape(tmp_path: Path) -> None:
    import _winapi

    context = make_context(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("SECRET = 'leak'\n", encoding="utf-8")
    # Unlike a symlink, a junction needs no privilege.
    _winapi.CreateJunction(str(outside), str(Path(context.project_path) / "escape"))

    res = get_file_history_impl(context, path="escape/secret.py", include_symbols=True)
    assert res.ok is False
    assert res.error_code == "user_input_error"
    assert res.data is None


def test_get_file_history_rejects_when_safe_project_file_returns_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from allbrain.server.tools import memory as memory_tools

    context = make_context(tmp_path)
    monkeypatch.setattr(memory_tools, "_safe_project_file", lambda _proj, _rel: None)

    res = get_file_history_impl(context, path="src/app.py", include_symbols=True)
    assert res.ok is False
    assert res.error_code == "user_input_error"
    assert "outside project root" in (res.error or "")
    assert res.data is None


def test_candidate_lock_paths_handles_absolute_relative_and_out_of_project(tmp_path: Path) -> None:
    from allbrain.cli import _hooks as cli_hooks
    from allbrain.cli import main as cli_main

    project = tmp_path / "proj"
    (project / "src").mkdir(parents=True)
    target = project / "src" / "parser.py"
    target.write_text("x = 1\n", encoding="utf-8")

    assert cli_hooks._candidate_lock_paths(str(target), project) == ["src/parser.py"]
    assert cli_hooks._candidate_lock_paths("src\\parser.py", project) == ["src/parser.py"]
    assert cli_hooks._candidate_lock_paths("/etc/passwd", project) == []
    assert cli_hooks._candidate_lock_paths("C:\\Windows\\win.ini", project) == []
    assert cli_hooks._candidate_lock_paths("../../secret.py", project) == []
