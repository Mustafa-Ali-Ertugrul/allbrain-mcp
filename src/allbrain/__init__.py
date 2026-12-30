"""AllBrain MCP core package."""

import os

__all__ = ["__version__"]

__version__ = "1.2.1"

if os.name == "nt":
    # Windows looks for a program in the current folder before PATH, and that folder is
    # the user's repository: a planted git.exe would run instead of git.
    os.environ["NODEFAULTCURRENTDIRECTORYINEXEPATH"] = "1"
