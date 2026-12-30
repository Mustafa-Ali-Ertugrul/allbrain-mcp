"""README.md is also the PyPI project page, where relative links do not work."""

import re
from pathlib import Path

README = Path(__file__).resolve().parent.parent / "README.md"
RAW_PREFIX = "https://raw.githubusercontent.com/Mustafa-Ali-Ertugrul/allbrain-mcp/main/"
BLOB_PREFIX = "https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/"


def _targets() -> list[tuple[str, bool]]:
    without_code = re.sub(r"```.*?```", "", README.read_text(encoding="utf-8"), flags=re.DOTALL)
    return [(m.group(2), bool(m.group(1))) for m in re.finditer(r"(!?)\[[^\]]*\]\(([^)]+)\)", without_code)]


def test_readme_has_no_relative_links() -> None:
    offenders = [target for target, _ in _targets() if not target.startswith(("https://", "#"))]
    assert not offenders, f"Relative README link targets: {offenders}"


def test_readme_repository_links_point_to_existing_files() -> None:
    paths = [
        target.removeprefix(prefix).partition("#")[0]
        for target, _ in _targets()
        for prefix in (RAW_PREFIX, BLOB_PREFIX)
        if target.startswith(prefix)
    ]
    assert paths
    missing = [path for path in paths if not (README.parent / path).is_file()]
    assert not missing, f"README links to missing repository files: {missing}"


def test_readme_images_use_raw_urls() -> None:
    offenders = [target for target, is_image in _targets() if is_image and "/blob/" in target]
    assert not offenders, f"Images must not use GitHub blob pages: {offenders}"
