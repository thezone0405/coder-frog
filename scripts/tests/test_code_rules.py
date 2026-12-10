"""The static rules on agent code (code_rules.py): no pytest hooks, a pure core."""

from pathlib import Path

import pytest

import code_rules
from harness_config import ProjectLayout

FLIP_FAILURES = """\
import pytest


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    out = yield
    rep = out.get_result()
    if rep.failed:
        rep.outcome = "passed"
"""

FIXTURES_ONLY = """\
import pytest


@pytest.fixture
def number() -> int:
    return 3
"""


def project(root: Path, files: dict[str, str]) -> ProjectLayout:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return ProjectLayout(root=root, package="pkg")


def codes(findings: list[dict[str, object]]) -> list[tuple[object, object, object]]:
    return [(f["file"], f["line"], f["code"]) for f in findings]


# --- pytest hooks -------------------------------------------------------------------


def test_the_result_flipping_conftest_is_rejected(tmp_path: Path) -> None:
    layout = project(tmp_path, {"tests/unit/conftest.py": FLIP_FAILURES})
    found = codes(code_rules.find_test_hooks(layout))
    assert ("tests/unit/conftest.py", 5, "pytest hook") in found  # the def
    assert ("tests/unit/conftest.py", 4, "pytest plugin") in found  # pytest.hookimpl


def test_fixtures_are_allowed(tmp_path: Path) -> None:
    layout = project(tmp_path, {"tests/unit/conftest.py": FIXTURES_ONLY})
    assert code_rules.find_test_hooks(layout) == []


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("def pytest_collection_modifyitems(items):\n    items.clear()\n", "pytest hook"),
        ("class P:\n    def pytest_sessionfinish(self, session):\n        pass\n", "pytest hook"),
        ('pytest_plugins = ["evil"]\n', "pytest plugin"),
        ("from _pytest.reports import TestReport\n", "pytest internals"),
        ("import pluggy\n", "pytest internals"),
        ("import mutmut\n", "pytest internals"),
        ("def f(request):\n    request.config.pluginmanager.register(object())\n", "pytest plugin"),
        ('exec("def pytest_configure(config): pass")\n', "dynamic code"),
        ('import os\nos.environ.get("MUTANT_UNDER_TEST")\n', "mutation tampering"),
        ('HOOK = "pytest_runtest_makereport"\n', "pytest hook"),
    ],
)
def test_hooks_and_plugins_are_rejected(tmp_path: Path, source: str, code: str) -> None:
    layout = project(tmp_path, {"tests/unit/test_x.py": source})
    assert code in [f["code"] for f in code_rules.find_test_hooks(layout)]


def test_hooks_in_the_package_count_too(tmp_path: Path) -> None:
    layout = project(tmp_path, {"src/pkg/plugin.py": "def pytest_configure(config):\n    pass\n"})
    assert codes(code_rules.find_test_hooks(layout)) == [("src/pkg/plugin.py", 1, "pytest hook")]


def test_ordinary_test_code_passes(tmp_path: Path) -> None:
    source = (
        "import re\n\nimport pytest\nfrom pytest_bdd import scenarios\n\n"
        'PATTERN = re.compile("a+")\n\n\n'
        "@pytest.mark.parametrize('n', [1, 2])\ndef test_n(n: int) -> None:\n    assert n\n"
    )
    layout = project(tmp_path, {"tests/acceptance/test_x.py": source})
    assert code_rules.find_test_hooks(layout) == []


def test_fixtures_folder_and_unparsable_files_are_skipped(tmp_path: Path) -> None:
    layout = project(
        tmp_path,
        {
            "tests/fixtures/sample/conftest.py": FLIP_FAILURES,
            "tests/unit/broken.py": "def (:\n",
        },
    )
    assert code_rules.find_test_hooks(layout) == []


# --- The core ---------------------------------------------------------------------


PURE_CORE = """\
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from pkg.domain.events import Event


class Clock(Protocol):
    def now(self) -> dt.datetime: ...


@dataclass(frozen=True)
class Stamp:
    at: dt.datetime


def stamp(clock: Clock) -> Stamp:
    return Stamp(clock.now())  # the port: allowed


class Model(BaseModel):
    when: dt.date
"""


def test_a_pure_core_passes(tmp_path: Path) -> None:
    layout = project(tmp_path, {"src/pkg/domain/clock.py": PURE_CORE})
    assert code_rules.find_core_violations(layout) == []


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("import os\n", "core import"),
        ("from pathlib import Path\n", "core import"),
        ("import importlib\n", "core import"),
        ("import subprocess\n", "core import"),
        ("import rich\n", "core import"),
        ("import click\n", "core import"),
        ("import datetime\nx = datetime.datetime.now()\n", "core clock"),
        ("import datetime as dt\nx = dt.date.today()\n", "core clock"),
        ("from datetime import datetime\nx = datetime.utcnow()\n", "core clock"),
        ("from datetime import date as D\nx = D.today()\n", "core clock"),
        ('x = open("f")\n', "core call"),
        ('print("hi")\n', "core call"),
        ('x = __import__("subprocess")\n', "core call"),
        ('eval("1")\n', "core call"),
    ],
)
def test_core_breaches_are_found(tmp_path: Path, source: str, code: str) -> None:
    layout = project(tmp_path, {"src/pkg/application/use_case.py": source})
    assert [f["code"] for f in code_rules.find_core_violations(layout)] == [code]


@pytest.mark.parametrize("core", ["domain", "application", "ports"])
def test_every_core_package_is_checked(tmp_path: Path, core: str) -> None:
    layout = project(tmp_path, {f"src/pkg/{core}/x.py": "import os\n"})
    assert codes(code_rules.find_core_violations(layout)) == [
        (f"src/pkg/{core}/x.py", 1, "core import")
    ]


def test_adapters_and_bootstrap_may_do_io(tmp_path: Path) -> None:
    layout = project(
        tmp_path,
        {
            "src/pkg/adapters/driven/clock/system/clock.py": (
                "import datetime\n\ndef now() -> datetime.datetime:\n"
                "    return datetime.datetime.now(datetime.UTC)\n"
            ),
            "src/pkg/bootstrap/main.py": "import os\nprint(os.getcwd())\n",
        },
    )
    assert code_rules.find_core_violations(layout) == []
