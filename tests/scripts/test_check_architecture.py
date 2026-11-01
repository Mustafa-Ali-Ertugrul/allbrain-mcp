"""Test check_architecture.py script logic."""

import subprocess
import sys

from scripts.check_architecture import _imports


def test_python_utf8_bom_is_accepted(tmp_path) -> None:
    source = tmp_path / "module.py"
    source.write_bytes(b"\xef\xbb\xbfimport os\n")
    parsed = _imports(source)
    assert parsed is not None
    assert parsed[0] == [(1, "os")]


def test_check_architecture_script_passes() -> None:
    res = subprocess.run(
        [sys.executable, "scripts/check_architecture.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, (
        f"Expected 0 exit code, got {res.returncode}:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    )
    assert "OK: architecture import boundaries passed" in res.stdout
