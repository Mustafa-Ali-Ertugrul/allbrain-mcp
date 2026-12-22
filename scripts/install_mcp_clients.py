"""Install AllBrain into the major MCP-capable coding clients.

This script is a thin delegation layer.  All installation logic lives in
``src/allbrain/install/__init__.py``; this file exists so that the shell and
PowerShell wrappers (``install-mcp.sh``, ``install-mcp.ps1``) have a stable
entry point.  Nothing in this module is maintained independently: any change
to client configuration belongs in the package instead.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


def main() -> None:
    if shutil.which("uv") is None:
        raise SystemExit("uv was not found on PATH: https://docs.astral.sh/uv/")
    repo = Path(__file__).resolve().parents[1]
    command = [
        "uv",
        "run",
        "--project",
        str(repo),
        "python",
        "-c",
        "from allbrain.install import main; main()",
        *sys.argv[1:],
    ]
    raise SystemExit(subprocess.run(command, check=False).returncode)


if __name__ == "__main__":
    main()
