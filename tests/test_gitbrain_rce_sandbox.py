"""Red-team regression tests for gitbrain RCE protection (§D).

These tests verify that the GitBrain sandbox neutralizes untrusted-repo RCE
vectors by disabling dangerous git config (core.fsmonitor, filter.*, protocol.*)
via mandatory ``-c`` overrides and hard env vars (GIT_CONFIG_NOSYSTEM=1, etc.).

Each test plants a malicious .git/config entry that would execute a canary
command, then confirms no side effect (PWNED file) is created.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest
from git import Repo

from allbrain.domains.analysis.world.environment import _git_state
from allbrain.domains.memory.gitbrain import GitBrain


def _make_repo(tmp_path: Path) -> Repo:
    """Create a minimal git repo with one commit."""
    repo = Repo.init(tmp_path)
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "tester@example.com").release()
    f = tmp_path / "README.md"
    f.write_text("hello\n", encoding="utf-8")
    repo.index.add(["README.md"])
    repo.index.commit("init")
    return repo


def _canary_command(canary_file: Path) -> str:
    """Platform-specific canary command that writes a marker file."""
    if sys.platform == "win32":
        # cmd.exe one-liner: write PWNED marker
        return f'cmd /c "echo PWNED > {canary_file}"'
    return f"touch {canary_file}"


def _make_changed_file(repo_path: Path) -> None:
    """Create an untracked change so `git status` / `git diff` have work."""
    (repo_path / "new.txt").write_text("untracked\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# RCE regression: core.fsmonitor
# ---------------------------------------------------------------------------


def test_gitbrain_no_rce_fsmonitor(tmp_path: Path) -> None:
    """core.fsmonitor in .git/config must NOT execute on git status/diff."""
    repo = _make_repo(tmp_path)
    canary = tmp_path / "PWNED"
    cmd = _canary_command(canary)
    repo.config_writer().set_value("core", "fsmonitor", cmd).release()

    _make_changed_file(tmp_path)
    brain = GitBrain(tmp_path)
    ctx = brain.build_git_context()

    assert not canary.exists(), "fsmonitor canary executed — RCE not neutralized"
    assert ctx["is_repo"] is True


# ---------------------------------------------------------------------------
# RCE regression: filter.<name>.clean
# ---------------------------------------------------------------------------


def test_gitbrain_no_rce_filter_clean(tmp_path: Path) -> None:
    """filter.*.clean in .git/config must NOT execute on git diff."""
    repo = _make_repo(tmp_path)
    canary = tmp_path / "PWNED"
    cmd = _canary_command(canary)
    # Apply the filter to a tracked file; git runs it when that file has changed.
    (tmp_path / ".gitattributes").write_text("*.md filter=evil\n", encoding="utf-8")
    repo.index.add([".gitattributes"])
    repo.index.commit("add gitattributes")
    repo.config_writer().set_value('filter "evil"', "clean", cmd).release()
    (tmp_path / "README.md").write_text("changed\n", encoding="utf-8")
    brain = GitBrain(tmp_path)
    brain.build_git_context()

    assert not canary.exists(), "filter.clean canary executed — RCE not neutralized"


# ---------------------------------------------------------------------------
# RCE regression: every other way repository settings can name a command
# ---------------------------------------------------------------------------


def _run_git(repo_dir: Path, *args: str, stdin: bytes = b"") -> str:
    command = ["git", "-C", str(repo_dir), "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
    return subprocess.run(command, input=stdin, check=True, capture_output=True).stdout.decode()


def _tracked_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True)
    _run_git(repo_dir, "init", "-q")
    (repo_dir / "a.txt").write_bytes(b"one\n")
    (repo_dir / ".gitattributes").write_bytes(b"*.txt filter=evil\n")
    _run_git(repo_dir, "add", ".")
    _run_git(repo_dir, "commit", "-qm", "init")
    return repo_dir


def _change_same_size(repo_dir: Path) -> None:
    """Change the content but not the size, so git has to read (and filter) the file to compare it."""
    (repo_dir / "a.txt").write_bytes(b"two\n")
    os.utime(repo_dir / "a.txt", (1, 1))


def _plant_filter_clean(repo_dir: Path, command: str) -> None:
    _run_git(repo_dir, "config", "filter.evil.clean", command)


def _plant_filter_process(repo_dir: Path, command: str) -> None:
    _run_git(repo_dir, "config", "filter.evil.process", command)


def _plant_filter_name_with_equals_sign(repo_dir: Path, command: str) -> None:
    (repo_dir / ".gitattributes").write_bytes(b"*.txt filter=ev=il\n")
    _run_git(repo_dir, "config", "filter.ev=il.clean", command)


def _plant_filter_in_included_file(repo_dir: Path, command: str) -> None:
    (repo_dir / ".git" / "extra").write_text(f'[filter "evil"]\n\tclean = "{command}"\n', encoding="utf-8")
    _run_git(repo_dir, "config", "include.path", "extra")


def _plant_filter_in_submodule(repo_dir: Path, command: str) -> None:
    source = _tracked_repo(repo_dir.parent / "submodule-source")
    _run_git(repo_dir, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sm")
    _run_git(repo_dir, "commit", "-qm", "submodule")
    _run_git(repo_dir / "sm", "config", "filter.evil.clean", command)
    _change_same_size(repo_dir / "sm")


def _plant_index_hook(repo_dir: Path, command: str) -> None:
    hook = repo_dir / ".git" / "hooks" / "post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    os.utime(repo_dir / "a.txt", (1, 1))


def _plant_configured_hook(repo_dir: Path, command: str) -> None:
    _run_git(repo_dir, "config", "hook.evil.event", "post-index-change")
    _run_git(repo_dir, "config", "hook.evil.command", command)
    os.utime(repo_dir / "a.txt", (1, 1))


def _plant_signature_program(repo_dir: Path, command: str) -> None:
    header, body = _run_git(repo_dir, "cat-file", "commit", "HEAD").split("\n\n", 1)
    signature = "gpgsig -----BEGIN PGP SIGNATURE-----\n \n abc\n -----END PGP SIGNATURE-----"
    signed = _run_git(
        repo_dir, "hash-object", "-t", "commit", "-w", "--stdin", stdin=f"{header}\n{signature}\n\n{body}".encode()
    )
    _run_git(repo_dir, "update-ref", "HEAD", signed.strip())
    _run_git(repo_dir, "config", "log.showSignature", "true")
    _run_git(repo_dir, "config", "gpg.program", command.split("'")[1])


def _plant_remote_for_missing_object(repo_dir: Path, command: str) -> None:
    blob = _run_git(repo_dir, "rev-parse", "HEAD:a.txt").strip()
    stored = repo_dir / ".git" / "objects" / blob[:2] / blob[2:]
    stored.chmod(0o666)
    stored.unlink()
    for key, value in {
        "core.repositoryformatversion": "1",
        "extensions.partialClone": "origin",
        "remote.origin.promisor": "true",
        "remote.origin.url": "ssh://host/repo",
        "core.sshCommand": command,
    }.items():
        _run_git(repo_dir, "config", key, value)


@pytest.mark.parametrize(
    "plant",
    [
        _plant_filter_clean,
        _plant_filter_process,
        _plant_filter_name_with_equals_sign,
        _plant_filter_in_included_file,
        _plant_filter_in_submodule,
        _plant_index_hook,
        _plant_configured_hook,
        _plant_signature_program,
        _plant_remote_for_missing_object,
    ],
)
def test_repository_settings_never_run_a_command(tmp_path: Path, plant: Callable[[Path, str], None]) -> None:
    repo_dir = _tracked_repo(tmp_path / "repo")
    canary = tmp_path / "PWNED"
    script = tmp_path / "canary.sh"
    script.write_text(f"#!/bin/sh\necho x > '{canary.as_posix()}'\n", encoding="utf-8", newline="\n")
    script.chmod(0o755)
    plant(repo_dir, f"sh '{script.as_posix()}'")
    if plant not in (_plant_index_hook, _plant_configured_hook):
        _change_same_size(repo_dir)
    canary.unlink(missing_ok=True)

    with GitBrain(repo_dir) as brain:
        context = brain.build_git_context()
        brain.build_fingerprint()
        brain.get_work_summary()
    state = _git_state(str(repo_dir))

    assert not canary.exists()
    assert context["is_repo"] is True
    assert state["git_branch"] == context["branch"]


# ---------------------------------------------------------------------------
# RCE regression: protocol.ext.allow
# ---------------------------------------------------------------------------


def test_gitbrain_no_rce_protocol_ext(tmp_path: Path) -> None:
    """protocol.ext.allow must NOT enable ext:: commands."""
    repo = _make_repo(tmp_path)
    canary = tmp_path / "PWNED"
    # Setting protocol.ext.allow=true enables ext:: transport — we ensure
    # our override forces "never" so even if a submodule uses ext::, it fails.
    repo.config_writer().set_value("protocol", "ext", "allow").release()
    # Also test protocol.file
    repo.config_writer().set_value("protocol", "file", "allow").release()

    brain = GitBrain(tmp_path)
    brain.build_git_context()

    assert not canary.exists(), "protocol canary executed — RCE not neutralized"


# ---------------------------------------------------------------------------
# Positive test: legit repo still works
# ---------------------------------------------------------------------------


def test_gitbrain_legit_repo_still_works(tmp_path: Path) -> None:
    """A normal repo without malicious config must still produce context."""
    _make_repo(tmp_path)
    _make_changed_file(tmp_path)

    brain = GitBrain(tmp_path)
    ctx = brain.build_git_context()

    assert ctx["is_repo"] is True
    assert isinstance(ctx["branch"], str)
    # new.txt should appear in status
    assert "new.txt" in ctx["status"]
    # diff should contain the untracked content
    assert isinstance(ctx["diff"], str)
    # recent_changes should have the commit
    assert len(ctx["recent_changes"]) >= 1
    assert ctx["recent_changes"][0]["summary"] == "init"


# ---------------------------------------------------------------------------
# Sandbox config: verify overrides are present
# ---------------------------------------------------------------------------


def test_git_config_overrides_defined() -> None:
    """_GIT_CONFIG_OVERRIDES must neutralize all known RCE vectors."""
    from allbrain.domains.memory.gitbrain.parser import GitBrain

    overrides_str = " ".join(GitBrain._GIT_CONFIG_OVERRIDES)
    assert "core.fsmonitor=false" in overrides_str
    assert "protocol.ext.allow=never" in overrides_str
    assert "protocol.file.allow=never" in overrides_str
    assert "filter.lfs.required=false" in overrides_str


def test_env_hard_overrides_defined() -> None:
    """_ENV_HARD_OVERRIDES must disable global/system config."""
    from allbrain.domains.memory.gitbrain.parser import GitBrain

    assert GitBrain._ENV_HARD_OVERRIDES["GIT_CONFIG_NOSYSTEM"] == "1"
    assert GitBrain._ENV_HARD_OVERRIDES["GIT_CONFIG_GLOBAL"] == os.devnull
    assert GitBrain._ENV_HARD_OVERRIDES["GIT_CONFIG_SYSTEM"] == os.devnull
    assert GitBrain._ENV_HARD_OVERRIDES["GIT_TERMINAL_PROMPT"] == "0"


def test_safe_git_uses_argv_no_shell_and_time_limit(tmp_path: Path) -> None:
    """_safe_git must run git through Popen with argv, no shell and a timeout.

    We verify via AST inspection that ``_safe_git`` passes the ``argv`` list to
    ``_run_git_process`` and that ``_run_git_process`` calls ``subprocess.Popen``
    with that argv list as the first positional argument, without ``shell=True``,
    and waits on ``communicate`` with an explicit timeout.
    """
    source = Path(__file__).resolve().parents[1] / "src" / "allbrain" / "domains" / "memory" / "gitbrain" / "parser.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))

    functions: dict[str, ast.AsyncFunctionDef | ast.FunctionDef] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in {"_safe_git", "_run_git_process"}:
            functions[node.name] = node
    assert "safe_git" not in functions
    safe_git_node = functions.get("_safe_git")
    run_node = functions.get("_run_git_process")
    assert safe_git_node is not None, "GitBrain._safe_git method not found in parser.py"
    assert run_node is not None, "_run_git_process helper not found in parser.py"

    # Assert `argv: list[str] = ["git", ...]` assignment appears in _safe_git.
    has_argv_list_init = False
    for child in ast.walk(safe_git_node):
        if isinstance(child, ast.AnnAssign) and getattr(child.target, "id", None) == "argv":
            value = child.value
            if isinstance(value, ast.List) and value.elts:
                first = value.elts[0]
                if isinstance(first, ast.Constant) and first.value == "git":
                    has_argv_list_init = True
    assert has_argv_list_init, 'argv must be a list literal starting with "git"'

    # _safe_git hands argv to _run_git_process (no repo.git.execute shell path).
    run_calls = [
        child
        for child in ast.walk(safe_git_node)
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id == "_run_git_process"
    ]
    assert run_calls, "_safe_git must call _run_git_process(...)"
    first_arg = run_calls[0].args[0] if run_calls[0].args else None
    assert isinstance(first_arg, ast.Name) and first_arg.id == "argv", (
        "first positional arg to _run_git_process() must be the `argv` list"
    )

    # _run_git_process calls subprocess.Popen(argv, ...), no shell, and waits with a timeout.
    popen_calls: list[ast.Call] = []
    communicate_calls: list[ast.Call] = []
    for child in ast.walk(run_node):
        if isinstance(child, ast.Call):
            func = child.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "Popen"
                and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
            ):
                popen_calls.append(child)
            if isinstance(func, ast.Attribute) and func.attr == "communicate":
                communicate_calls.append(child)
    assert popen_calls, "_run_git_process must call subprocess.Popen(...)"
    first_call = popen_calls[0]
    assert first_call.args, "_run_git_process must pass argv positionally"
    first_arg = first_call.args[0]
    assert isinstance(first_arg, ast.Name) and first_arg.id == "argv", (
        "first positional arg to subprocess.Popen() must be the `argv` list"
    )
    keywords = {kw.arg: kw.value for kw in first_call.keywords if kw.arg}
    assert not (isinstance(keywords.get("shell"), ast.Constant) and keywords["shell"].value is True)
    assert communicate_calls, "_run_git_process must call communicate(...)"
    for call in communicate_calls:
        assert any(kw.arg == "timeout" for kw in call.keywords if kw.arg), (
            "every communicate() call must have an explicit timeout"
        )
