"""Dependency floors pinned by security advisories."""

import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).parent.parent / "pyproject.toml"


def _runtime_dependency_specs() -> dict[str, str]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    specs: dict[str, str] = {}
    for entry in data["project"]["dependencies"]:
        name, _, specifier = entry.partition(">=")
        specs[name.strip().lower()] = f">={specifier.replace(' ', '')}"
    return specs


def test_fastmcp_floor_blocks_ghsa_7xgj_8392_5q4r() -> None:
    assert _runtime_dependency_specs()["fastmcp"] == ">=3.4.10,<3.5"


def test_fastmcp_floor_stays_minor_bounded() -> None:
    specifier = _runtime_dependency_specs()["fastmcp"]

    assert ">=3.4.10" in specifier
    assert specifier.endswith(",<3.5")
