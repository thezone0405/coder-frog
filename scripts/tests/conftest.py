import sys
from collections.abc import Callable
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS.parent), str(TESTS)]  # scripts/ and scripts/tests/

from sample_data import SAMPLE_FILES, write_files  # noqa: E402


@pytest.fixture
def sample_project(tmp_path: Path) -> Callable[..., Path]:
    """Builds the sample project; `files` adds or overrides files (None deletes one)."""

    def build(files: dict[str, str | None] | None = None) -> Path:
        root = tmp_path / "sample"
        merged: dict[str, str | None] = {**SAMPLE_FILES, **(files or {})}
        write_files(root, {k: v for k, v in merged.items() if v is not None})
        return root.resolve()

    return build
