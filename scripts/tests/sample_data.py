"""A throwaway project for exercising the gates against real tool output.

Test data for the harness, written into a temp folder by the `sample_project`
fixture (conftest.py). It's not coder-frog.
"""

import json
import tomllib
from pathlib import Path

from policy import REPO_ROOT

SAMPLE_PYPROJECT = """\
[tool.pytest.ini_options]
pythonpath = ["src"]
addopts = ["--import-mode=importlib"]
bdd_features_base_dir = "specs/features"

[tool.coverage.run]
source = ["sample_pkg"]
branch = true
relative_files = true

[tool.coverage.report]
exclude_lines = {exclude_lines}
partial_branches = {partial_branches}

[tool.mypy]
strict = true
files = ["src/sample_pkg"]
mypy_path = "src"

[tool.ruff]
target-version = "py312"

[tool.importlinter]
root_packages = ["sample_pkg"]

[[tool.importlinter.contracts]]
name = "core does not import adapters"
type = "forbidden"
source_modules = ["sample_pkg.core"]
forbidden_modules = ["sample_pkg.adapters"]

[tool.mutmut]
source_paths = ["src/sample_pkg/"]
pytest_add_cli_args_test_selection = ["tests/unit/"]
"""

# The coverage exclusions come from the real pyproject.toml, so the sample
# project tests exactly what the harness enforces (no pragma escape hatch).
_REAL_REPORT = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text("utf-8"))["tool"]["coverage"][
    "report"
]
SAMPLE_PYPROJECT = SAMPLE_PYPROJECT.replace(
    "{exclude_lines}", json.dumps(_REAL_REPORT["exclude_lines"])
).replace("{partial_branches}", json.dumps(_REAL_REPORT["partial_branches"]))

SAMPLE_CORE = """\
def classify(n: int) -> str:
    if n < 0:
        return "negative"
    if n == 0:
        return "zero"
    return "positive"
"""

SAMPLE_ADAPTERS = """\
from sample_pkg.core import classify

__all__ = ["classify"]
"""

SAMPLE_TEST = """\
from sample_pkg.core import classify


def test_negative() -> None:
    assert classify(-1) == "negative"


def test_zero() -> None:
    assert classify(0) == "zero"


def test_positive() -> None:
    assert classify(1) == "positive"
"""

SAMPLE_FILES: dict[str, str] = {
    "pyproject.toml": SAMPLE_PYPROJECT,
    "src/sample_pkg/__init__.py": "",
    "src/sample_pkg/core.py": SAMPLE_CORE,
    "src/sample_pkg/adapters.py": SAMPLE_ADAPTERS,
    "tests/unit/test_core.py": SAMPLE_TEST,
}


def write_files(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
