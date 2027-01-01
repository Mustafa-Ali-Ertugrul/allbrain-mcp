"""install-mcp.ps1 forwards -Hooks, -Portable and -ToolProfile to the installer."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "install-mcp.ps1"
POWERSHELL = shutil.which("powershell.exe") if sys.platform == "win32" else None

pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="requires Windows PowerShell 5.1")

STUB = "\r\n".join(
    [
        "@echo off",
        ":loop",
        'if "%~1"=="" goto end',
        'echo %~1>>"%STUB_OUT%"',
        "shift",
        "goto loop",
        ":end",
        "exit /b 0",
        "",
    ]
)


def _run_ps1(tmp_path: Path, args: list[str], *, with_uv: bool = True) -> list[str]:
    stubs = tmp_path / f"stubs-{with_uv}"
    stubs.mkdir()
    (stubs / "python.cmd").write_text(STUB, encoding="ascii")
    if with_uv:
        (stubs / "uv.cmd").write_text(STUB, encoding="ascii")
    # A copy, because "echo" writes a checkout path with non-ASCII letters in the console code page.
    script = tmp_path / "repo" / "scripts" / SCRIPT.name
    script.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, script)
    output = tmp_path / f"argv-{with_uv}.txt"
    env = os.environ.copy()
    env["PATH"] = str(stubs) + os.pathsep + r"C:\Windows\System32"
    env["STUB_OUT"] = str(output)
    result = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return output.read_text(encoding="utf-8", errors="replace").splitlines()


def test_ps1_forwards_hooks_portable_and_tool_profile(tmp_path: Path) -> None:
    argv = _run_ps1(tmp_path, ["-Claude", "-Hooks", "-Portable", "-ToolProfile", "coding"])

    entry = str(tmp_path / "repo" / "scripts" / "install_mcp_clients.py")
    assert argv == [
        "run",
        "--project",
        str(tmp_path / "repo"),
        "python",
        entry,
        "claude",
        "--hooks",
        "--portable",
        "--tool-profile",
        "coding",
    ]


def test_ps1_without_new_switches_keeps_original_argv(tmp_path: Path) -> None:
    argv = _run_ps1(tmp_path, ["-Claude"])

    assert argv[-1] == "claude"
    assert "--hooks" not in argv
    assert "--portable" not in argv
    assert "--tool-profile" not in argv


def test_ps1_python_fallback_forwards_new_switches(tmp_path: Path) -> None:
    argv = _run_ps1(tmp_path, ["-Claude", "-Hooks", "-Portable", "-ToolProfile", "coding"], with_uv=False)

    entry = str(tmp_path / "repo" / "scripts" / "install_mcp_clients.py")
    assert argv == [entry, "claude", "--hooks", "--portable", "--tool-profile", "coding"]
