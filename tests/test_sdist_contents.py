"""Test sdist contents (B4)."""

import re
import subprocess
import tarfile
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def sdist_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    build_dir = tmp_path_factory.mktemp("sdist")
    result = subprocess.run(
        ["uv", "build", "--sdist", "--offline", "--out-dir", str(build_dir)],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"uv build failed: {result.stderr}")

    sdist_files = list(build_dir.glob("*.tar.gz"))
    if len(sdist_files) != 1:
        raise RuntimeError(f"Expected exactly one sdist file, found {len(sdist_files)}: {sdist_files}")
    return sdist_files[0]


def test_sdist_no_node_modules(sdist_file: Path) -> None:
    with tarfile.open(sdist_file, "r:gz") as tar:
        for member in tar.getmembers():
            assert "node_modules" not in member.name, f"sdist contains node_modules: {member.name}"


def test_sdist_no_db_files(sdist_file: Path) -> None:
    with tarfile.open(sdist_file, "r:gz") as tar:
        for member in tar.getmembers():
            assert not member.name.endswith(".db"), f"sdist contains .db file: {member.name}"
            assert not member.name.endswith(".db-shm"), f"sdist contains .db-shm file: {member.name}"
            assert not member.name.endswith(".db-wal"), f"sdist contains .db-wal file: {member.name}"


def test_sdist_contains_required_files(sdist_file: Path) -> None:
    with tarfile.open(sdist_file, "r:gz") as tar:
        names = [member.name for member in tar.getmembers()]
        assert any("README.md" in name for name in names), "sdist missing README.md"
        assert any("LICENSE" in name for name in names), "sdist missing LICENSE"
        assert any("pyproject.toml" in name for name in names), "sdist missing pyproject.toml"
        assert any("src/allbrain/__init__.py" in name for name in names), "sdist missing allbrain package"


def test_sdist_size(sdist_file: Path) -> None:
    size_mb = sdist_file.stat().st_size / (1024 * 1024)
    assert size_mb < 5.0, f"sdist too large: {size_mb:.2f} MB (max 5MB)"


def test_sdist_ships_only_user_docs(sdist_file: Path) -> None:
    expected_docs = {
        "docs/ARCHITECTURE.md",
        "docs/agent-quickstart.md",
        "docs/agent-tracing.md",
        "docs/community-examples.md",
        "docs/custom-agent-integration.md",
        "docs/data-lifecycle.md",
        "docs/database_scaling_policy.md",
        "docs/package-maturity.md",
        "docs/setup.md",
        "docs/two-agent-pilot.md",
        "docs/uninstall.md",
        "docs/upgrade.md",
    }
    with tarfile.open(sdist_file, "r:gz") as tar:
        file_names = {member.name.split("/", 1)[1] for member in tar.getmembers() if member.isfile()}
    docs = {name for name in file_names if name.startswith("docs/") and not name.startswith("docs/images/")}
    assert docs == expected_docs
    assert any(name.startswith("docs/images/") for name in file_names)


def test_sdist_has_no_personal_paths(sdist_file: Path) -> None:
    personal_path = re.compile(rb"[A-Za-z]:[\\/]+Users[\\/]+Ali\b", re.IGNORECASE)
    with tarfile.open(sdist_file, "r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            extracted = tar.extractfile(member)
            assert extracted is not None, member.name
            assert not personal_path.search(extracted.read()), f"sdist contains personal path: {member.name}"


def test_sdist_keeps_workspace_member(sdist_file: Path) -> None:
    required = {
        "packages/allbrain-sdk/pyproject.toml",
        "packages/allbrain-sdk/src/allbrain_sdk/__init__.py",
    }
    with tarfile.open(sdist_file, "r:gz") as tar:
        names = {member.name.split("/", 1)[1] for member in tar.getmembers() if member.isfile()}
    assert required <= names, f"sdist missing workspace files: {sorted(required - names)}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
