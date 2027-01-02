"""GitPython import must survive a hanging git without leaking environment changes or processes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

import allbrain

_SRC = str(Path(allbrain.__file__).resolve().parents[1])
_IMPORT_TIMEOUT_SECONDS = 15


def _clean_env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    (home / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)
    (home / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("ALLBRAIN_", "GIT_PYTHON_")) or key in {"PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"}:
            env.pop(key, None)
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "APPDATA": str(home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(home / "AppData" / "Local"),
            "ALLBRAIN_ALLOWED_PROJECT_ROOTS": str(tmp_path),
            "PYTHONPATH": _SRC,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )
    return env


def _path_without_git() -> str:
    names = ("git.exe", "git.cmd", "git.bat") if os.name == "nt" else ("git",)
    kept: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry and any((Path(entry) / name).is_file() for name in names):
            continue
        if entry:
            kept.append(entry)
    return os.pathsep.join(kept)


def _pid_alive(pid: int) -> bool:
    try:
        process = psutil.Process(pid)
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _wait_dead(pids: list[int], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and any(_pid_alive(pid) for pid in pids):
        time.sleep(0.05)
    assert not any(_pid_alive(pid) for pid in pids), f"child processes still alive: {pids}"


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    try:
        parent = psutil.Process(proc.pid)
        children = parent.children(recursive=True)
    except psutil.NoSuchProcess:
        children = []
    for child in children:
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
    proc.kill()


def _hanging_git_env(tmp_path: Path, env: dict[str, str]) -> tuple[dict[str, str], Path, Path]:
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    marker = tmp_path / "git-calls.txt"
    child_pids = tmp_path / "child-pids.txt"
    if os.name == "nt":
        script = fakebin / "git.cmd"
        script.write_text(
            "@echo off\r\n"
            'echo called>>"%ALLBRAIN_TEST_GIT_MARKER%"\r\n'
            '"%ALLBRAIN_TEST_PYTHON%" -c "import os,time; '
            "open(os.environ['ALLBRAIN_TEST_CHILD_PIDS'],'w').write(str(os.getpid())); time.sleep(60)\"\r\n",
            encoding="utf-8",
        )
        env = {
            **env,
            "GIT_PYTHON_GIT_EXECUTABLE": str(script),
            "ALLBRAIN_TEST_GIT_MARKER": str(marker),
            "ALLBRAIN_TEST_CHILD_PIDS": str(child_pids),
            "ALLBRAIN_TEST_PYTHON": sys.executable,
        }
    else:
        script = fakebin / "git"
        script.write_text(
            "#!/bin/sh\n"
            'echo called >> "$ALLBRAIN_TEST_GIT_MARKER"\n'
            "sleep 60 &\n"
            'echo $! >> "$ALLBRAIN_TEST_CHILD_PIDS"\n'
            'echo $$ >> "$ALLBRAIN_TEST_CHILD_PIDS"\n'
            "wait\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        env = {
            **env,
            "PATH": f"{fakebin}{os.pathsep}{env.get('PATH', '')}",
            "ALLBRAIN_TEST_GIT_MARKER": str(marker),
            "ALLBRAIN_TEST_CHILD_PIDS": str(child_pids),
        }
    return env, marker, child_pids


def _import_report_code() -> str:
    return (
        "import json, os\n"
        "from allbrain.domains.memory.gitbrain import parser\n"
        "print(json.dumps({"
        "'refresh': os.environ.get('GIT_PYTHON_REFRESH'), "
        "'exe': os.environ.get('GIT_PYTHON_GIT_EXECUTABLE')}))\n"
    )


def _report(proc: subprocess.CompletedProcess[str]) -> dict[str, object]:
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_import_finishes_with_hanging_git_and_leaves_no_process_or_environment_change(tmp_path: Path) -> None:
    env, marker, child_pids = _hanging_git_env(tmp_path, _clean_env(tmp_path))
    expected = {"refresh": None, "exe": env.get("GIT_PYTHON_GIT_EXECUTABLE")}
    proc = subprocess.Popen(
        [sys.executable, "-c", _import_report_code()],
        env=env,
        cwd=str(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=_IMPORT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        proc.communicate(timeout=5)
        pytest.fail("importing the gitbrain parser hung on a hanging git executable")
    assert proc.returncode == 0, stderr
    assert json.loads(stdout.strip().splitlines()[-1]) == expected
    assert marker.read_text(encoding="utf-8").count("called") == 1
    pids = [int(line) for line in child_pids.read_text(encoding="utf-8").split() if line.strip()]
    assert pids
    _wait_dead(pids)


def test_import_respects_configured_git_executable_without_leaking_environment(tmp_path: Path) -> None:
    env = _clean_env(tmp_path)
    env["PATH"] = _path_without_git()
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    marker = tmp_path / "git-calls.txt"
    if os.name == "nt":
        script = fakebin / "git.cmd"
        script.write_text(
            '@echo off\r\necho called>>"%ALLBRAIN_TEST_GIT_MARKER%"\r\necho git version 2.40.0\r\n',
            encoding="utf-8",
        )
    else:
        script = fakebin / "git"
        script.write_text(
            '#!/bin/sh\necho called >> "$ALLBRAIN_TEST_GIT_MARKER"\necho "git version 2.40.0"\n',
            encoding="utf-8",
        )
        script.chmod(0o755)
    env["GIT_PYTHON_GIT_EXECUTABLE"] = str(script)
    env["ALLBRAIN_TEST_GIT_MARKER"] = str(marker)
    code = (
        "import json, os\n"
        "from allbrain.domains.memory.gitbrain import parser\n"
        "from git import Git\n"
        "print(json.dumps({"
        "'refresh': os.environ.get('GIT_PYTHON_REFRESH'), "
        "'exe': os.environ.get('GIT_PYTHON_GIT_EXECUTABLE'), "
        "'git_class': Git.GIT_PYTHON_GIT_EXECUTABLE}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    data = _report(proc)
    assert data == {"refresh": None, "exe": str(script), "git_class": str(script)}
    assert marker.read_text(encoding="utf-8").count("called") >= 1


def test_import_with_normal_git_leaves_no_gitpython_environment_changes(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", _import_report_code()],
        env=_clean_env(tmp_path),
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert _report(proc) == {"refresh": None, "exe": None}


def test_import_without_git_on_path_finishes_and_leaves_environment_clean(tmp_path: Path) -> None:
    env = _clean_env(tmp_path)
    env["PATH"] = _path_without_git()
    proc = subprocess.run(
        [sys.executable, "-c", _import_report_code()],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert _report(proc) == {"refresh": None, "exe": None}
    assert "Traceback" not in proc.stderr
