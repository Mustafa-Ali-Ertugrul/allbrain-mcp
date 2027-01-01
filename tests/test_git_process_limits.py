"""Time limits, process-tree cleanup, line endings and folder checks for git subprocesses."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from git.exc import GitCommandError

from allbrain.domains.memory.gitbrain import parser as parser_module
from allbrain.domains.memory.gitbrain.parser import GitBrain, _run_git_process
from allbrain.server import lifecycle as lifecycle_module
from allbrain.server.lifecycle import create_lifespan
from allbrain.server.lifecycle_session import ensure_session_started, record_git_changes
from tests._helpers import make_context


def _init_repo(path: Path, message: str = "init") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "t@example.invalid"], check=True, capture_output=True
    )
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Tester"], check=True, capture_output=True)
    (path / "file.txt").write_text("start\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "file.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", message], check=True, capture_output=True)
    return path


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill_test_process(pid: int) -> None:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x0001, False, pid)
        if handle:
            kernel32.TerminateProcess(handle, 1)
            kernel32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _wait_dead(pids: list[int], timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and any(_pid_alive(pid) for pid in pids):
        time.sleep(0.05)
    assert not any(_pid_alive(pid) for pid in pids)


def test_git_alias_long_running_child_ends_at_the_time_limit(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    limit = 0.8
    if os.name == "nt":
        python = sys.executable.replace("\\", "/")
        pid_path = str(pid_file).replace("\\", "/")
        alias = (
            f"!\"{python}\" -c \"import os, time; open('{pid_path}', 'w').write(str(os.getpid())); time.sleep(4.0)\""
        )
    else:
        alias = f"!sh -c 'echo $$ > \"{pid_file}\"; sleep 4'"
    started = time.perf_counter()
    with pytest.raises(GitCommandError):
        _run_git_process(
            ["git", "-c", f"alias.slow={alias}", "slow"],
            cwd=str(tmp_path),
            env=os.environ.copy(),
            timeout=limit,
        )
    elapsed = time.perf_counter() - started
    pids = [int(pid_file.read_text(encoding="utf-8").strip())] if pid_file.exists() else []
    try:
        assert elapsed < limit + 2.0, f"waited {elapsed:.2f}s for a child that outlived the time limit"
        assert pids, "the alias child never wrote its pid"
        _wait_dead(pids)
    finally:
        for pid in pids:
            if _pid_alive(pid):
                _kill_test_process(pid)


def test_hanging_repository_keeps_record_git_changes_within_its_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(tmp_path, central_audit_enabled=True)
    _init_repo(Path(context.project_path))
    session = ensure_session_started(context)
    original_run = parser_module._run_git_process

    def hanging_git(argv, *, cwd, env, timeout=None):
        return original_run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=cwd,
            env=env,
            timeout=timeout,
        )

    monkeypatch.setattr(parser_module, "_run_git_process", hanging_git)
    monkeypatch.setattr(parser_module, "GIT_COMMAND_TIMEOUT_SECONDS", 0.6)
    started = time.perf_counter()
    record_git_changes(context, session, confidence="medium")
    elapsed = time.perf_counter() - started
    assert elapsed < 0.6 + 1.5, f"record_git_changes took {elapsed:.2f}s with a 0.6s budget"

    monkeypatch.setattr(parser_module, "_run_git_process", original_run)
    fresh = record_git_changes(context, session, confidence="medium")
    assert fresh["is_repo"] is True
    assert fresh["head"] is not None


def test_shutdown_closes_session_with_one_summary_when_every_git_command_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    context = make_context(tmp_path, central_audit_enabled=True)
    _init_repo(Path(context.project_path))
    session = ensure_session_started(context)
    original_run = parser_module._run_git_process

    def hanging_git(argv, *, cwd, env, timeout=None):
        return original_run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=cwd,
            env=env,
            timeout=timeout,
        )

    monkeypatch.setattr(parser_module, "_run_git_process", hanging_git)
    monkeypatch.setattr(parser_module, "GIT_COMMAND_TIMEOUT_SECONDS", 0.7)
    monkeypatch.setattr(lifecycle_module, "SHUTDOWN_TIMEOUT_SECONDS", 3.0, raising=False)
    caplog.set_level(logging.ERROR, logger="allbrain.server.lifecycle")

    async def run() -> float:
        lifespan = create_lifespan(context)
        started = time.perf_counter()
        async with lifespan(None):
            pass
        return time.perf_counter() - started

    elapsed = asyncio.run(run())
    sessions = context.repository.list_sessions(project_path=context.project_path)
    events = context.repository.list_session_events(session.id or 0)
    summaries = [event for event in events if event.type == "session_summary"]
    assert sessions[0].status == "closed"
    assert sessions[0].close_reason == "stdio_eof"
    assert len(summaries) == 1
    assert not any("did not finish" in record.getMessage() for record in caplog.records)
    assert elapsed < 3.0


def test_missing_project_folder_raises_instead_of_reading_the_current_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _init_repo(tmp_path / "project", message="project commit")
    other = _init_repo(tmp_path / "other", message="unrelated commit")
    brain = GitBrain(project)
    try:
        assert brain._safe_git("log", "-1", "--format=%s") == "project commit"
        assert brain.repo is not None
        brain.repo.close()
        project.rename(tmp_path / "project-moved")
        monkeypatch.chdir(other)
        with pytest.raises(GitCommandError):
            brain._safe_git("log", "-1", "--format=%s")
    finally:
        brain.close()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"hello\n", "hello"),
        (b"hello\r\n", "hello"),
        (b"hello\n\n", "hello\n"),
        (b"hello\r\n\r\n", "hello\r\n"),
        (b"hello", "hello"),
        (b"", ""),
    ],
)
def test_safe_git_strips_one_trailing_line_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: bytes, expected: str
) -> None:
    project = _init_repo(tmp_path / "project")
    brain = GitBrain(project)
    brain._command_overrides = {}
    monkeypatch.setattr(
        parser_module,
        "_run_git_process",
        lambda argv, *, cwd, env, timeout=None: subprocess.CompletedProcess(argv, 0, raw, b""),
    )
    try:
        assert brain._safe_git("status") == expected
    finally:
        brain.close()


def test_crlf_diff_keeps_no_trailing_carriage_return_and_decodes_non_utf8(tmp_path: Path) -> None:
    project = _init_repo(tmp_path / "project")
    target = project / "file.txt"
    target.write_bytes(b"line1\r\n")
    subprocess.run(["git", "-C", str(project), "add", "file.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(project), "commit", "-q", "-m", "crlf"], check=True, capture_output=True)
    target.write_bytes(b"line1\r\ncaf\xe9 \xfc\xf6\xe7\r\n")
    with GitBrain(project) as brain:
        out = brain._safe_git("diff", "--no-ext-diff", "--no-textconv")
    assert "\ufffd" in out
    assert not out.endswith("\r")


def test_safe_git_nonzero_exit_raises_with_stripped_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _init_repo(tmp_path / "project")
    brain = GitBrain(project)
    brain._command_overrides = {}
    monkeypatch.setattr(
        parser_module,
        "_run_git_process",
        lambda argv, *, cwd, env, timeout=None: subprocess.CompletedProcess(argv, 3, b"out\r\n", b"bad\r\n"),
    )
    try:
        with pytest.raises(GitCommandError) as caught:
            brain._safe_git("status")
    finally:
        brain.close()
    assert caught.value.status == 3
    assert "out" in str(caught.value)
    assert "bad" in str(caught.value)
    assert "\r" not in str(caught.value)


def test_run_git_process_returns_normal_and_non_utf8_output(tmp_path: Path) -> None:
    normal = _run_git_process(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'out\\n'); sys.stderr.buffer.write(b'err\\r\\n')"],
        cwd=str(tmp_path),
        env=os.environ.copy(),
    )
    assert normal.returncode == 0
    assert normal.stdout == b"out\n"
    assert normal.stderr == b"err\r\n"

    non_utf8 = _run_git_process(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'ok\\xff\\n')"],
        cwd=str(tmp_path),
        env=os.environ.copy(),
    )
    assert non_utf8.returncode == 0
    assert non_utf8.stdout == b"ok\xff\n"


def test_run_git_process_handles_large_stdout_and_stderr(tmp_path: Path) -> None:
    size = 3 * 1024 * 1024
    code = f"import sys; sys.stdout.buffer.write(b'o' * {size}); sys.stderr.buffer.write(b'e' * {size})"
    completed = _run_git_process(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        env=os.environ.copy(),
        timeout=20,
    )
    assert completed.returncode == 0
    assert len(completed.stdout) == size
    assert len(completed.stderr) == size
    assert completed.stdout[:1] == b"o"
    assert completed.stderr[-1:] == b"e"


def test_run_git_process_keeps_nonzero_exit_code_and_stderr(tmp_path: Path) -> None:
    completed = _run_git_process(
        [sys.executable, "-c", "import sys; sys.stderr.write('bad'); sys.exit(3)"],
        cwd=str(tmp_path),
        env=os.environ.copy(),
    )
    assert completed.returncode == 3
    assert completed.stderr == b"bad"


def test_interrupted_wait_ends_the_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    class InterruptingPopen(real_popen):
        def communicate(self, input=None, timeout=None):
            raise KeyboardInterrupt

    def factory(*args, **kwargs):
        process = InterruptingPopen(*args, **kwargs)
        created.append(process)
        return process

    monkeypatch.setattr(parser_module.subprocess, "Popen", factory)
    with pytest.raises(KeyboardInterrupt):
        _run_git_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=str(tmp_path),
            env=os.environ.copy(),
            timeout=5,
        )
    assert len(created) == 1
    assert created[0].wait(timeout=2) is not None


def test_successful_git_command_leaves_background_child_running(tmp_path: Path) -> None:
    pid_file = tmp_path / "background.pid"
    script = tmp_path / "parent.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(20)'],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        ")\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(0.2)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    started = time.perf_counter()
    completed = _run_git_process([sys.executable, str(script)], cwd=str(tmp_path), env=os.environ.copy(), timeout=5)
    elapsed = time.perf_counter() - started
    assert completed.returncode == 0
    assert elapsed < 2.0
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        assert _pid_alive(pid), "a successful command's background child was ended"
    finally:
        if _pid_alive(pid):
            _kill_test_process(pid)


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects only")
def test_time_limit_ends_child_tree_inside_an_existing_job(tmp_path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    outer = kernel32.CreateJobObjectW(None, None)
    assert outer
    assert kernel32.AssignProcessToJobObject(outer, kernel32.GetCurrentProcess())

    pid_file = tmp_path / "child.pid"
    script = tmp_path / "parent.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "time.sleep(0.2)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4.0)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "child.wait()\n",
        encoding="utf-8",
    )
    limit = 1.2
    started = time.perf_counter()
    try:
        with pytest.raises(GitCommandError):
            _run_git_process([sys.executable, str(script)], cwd=str(tmp_path), env=os.environ.copy(), timeout=limit)
        elapsed = time.perf_counter() - started
        pids = [int(pid_file.read_text(encoding="utf-8").strip())] if pid_file.exists() else []
        try:
            assert elapsed < limit + 2.0, f"nested job timeout waited {elapsed:.2f}s"
            assert pids, "the child never wrote its pid"
            _wait_dead(pids)
        finally:
            for pid in pids:
                if _pid_alive(pid):
                    _kill_test_process(pid)
    finally:
        kernel32.CloseHandle(outer)
