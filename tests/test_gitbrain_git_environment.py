"""GitBrain starts git without the process credentials and still reads status, diff and fingerprint."""

from __future__ import annotations

from pathlib import Path

import pytest

from allbrain.domains.memory.gitbrain import parser
from allbrain.domains.memory.gitbrain.parser import GitBrain
from tests._server_process_helpers import init_git_repo


def test_gitbrain_git_processes_receive_no_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    init_git_repo(project, dirty_file=True)
    secrets = {
        "GITHUB_TOKEN": "ghp_" + "x" * 36,
        "GIT_ASKPASS": str(tmp_path / "askpass.sh"),
        "MY_API_SECRET": "SecretValue_9421",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    seen: list[dict[str, str]] = []
    original = parser._run_git_process

    def spy(argv, *, cwd, env, timeout=None):
        seen.append(dict(env))
        return original(argv, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(parser, "_run_git_process", spy)
    brain = GitBrain(project)
    try:
        context = brain.build_git_context(include_diff=True)
        fingerprint = brain.build_fingerprint()
    finally:
        brain.close()
    assert seen, "GitBrain must start git processes"
    for env in seen:
        assert not set(secrets).intersection(env), "a git process received a credential variable"
        assert not any(value in env.values() for value in secrets.values())
    assert context["is_repo"] is True
    assert "a.txt" in context["files"]
    assert context["diff"]
    assert fingerprint["is_repo"] is True
    assert fingerprint["head"]
    assert "a.txt" in fingerprint["files"]
