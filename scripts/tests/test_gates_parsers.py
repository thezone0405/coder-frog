"""Gate parsers against tool output shaped like the real thing."""

import json
from pathlib import Path

import pytest

import gates
import proc
from harness_config import ProjectLayout

JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="1" failures="1" skipped="1" tests="5">
  <testcase classname="tests.unit.test_a" name="test_ok"/>
  <testcase classname="tests.unit.test_a" name="test_bad">
    <failure message="assert 1 == 2">trace</failure>
  </testcase>
  <testcase classname="tests.unit.test_b" name="test_boom">
    <error message="fixture crashed"/>
  </testcase>
  <testcase classname="tests.unit.test_b" name="test_skip"><skipped message="later"/></testcase>
  <testcase classname="tests.unit.test_b" name="test_ok2"/>
</testsuite></testsuites>"""


def test_parse_junit() -> None:
    j = gates.parse_junit(JUNIT)
    assert (j.tests, j.failures, j.errors, j.skipped) == (5, 1, 1, 1)
    assert j.problems == [
        {"test": "tests.unit.test_a::test_bad", "kind": "failure", "message": "assert 1 == 2"},
        {"test": "tests.unit.test_b::test_boom", "kind": "error", "message": "fixture crashed"},
    ]


def test_parse_ruff_makes_paths_relative(tmp_path: Path) -> None:
    report = json.dumps(
        [
            {
                "code": "F401",
                "message": "unused",
                "filename": str(tmp_path / "src" / "b.py"),
                "location": {"row": 3, "column": 1},
            },
            {
                "code": "E501",
                "message": "long",
                "filename": str(tmp_path / "src" / "a.py"),
                "location": {"row": 9, "column": 101},
            },
        ]
    )
    issues = gates.parse_ruff(report, tmp_path)
    assert [(i["file"], i["line"], i["code"]) for i in issues] == [
        ("src/a.py", 9, "E501"),
        ("src/b.py", 3, "F401"),
    ]


def test_parse_mypy_keeps_errors_only() -> None:
    output = "\n".join(
        [
            json.dumps(
                {
                    "file": "src\\p\\m.py",
                    "line": 3,
                    "column": 1,
                    "message": "bad",
                    "code": "return-value",
                    "severity": "error",
                }
            ),
            json.dumps(
                {
                    "file": "src\\p\\m.py",
                    "line": 3,
                    "column": 1,
                    "message": "see here",
                    "code": None,
                    "severity": "note",
                }
            ),
            "Success: no issues found",
        ]
    )
    assert gates.parse_mypy(output) == [
        {
            "tool": "mypy",
            "file": "src/p/m.py",
            "line": 3,
            "column": 1,
            "code": "return-value",
            "message": "bad",
        }
    ]


def test_parse_import_linter() -> None:
    output = (
        "Layers KEPT\nCore is sync BROKEN\nNo adapters BROKEN\n\nContracts: 1 kept, 2 broken.\n"
    )
    assert gates.parse_import_linter(output) == (1, 2, ["Core is sync", "No adapters"])
    assert gates.parse_import_linter("Could not find package 'x'") is None


def test_parse_mutmut_results() -> None:
    output = (
        "Warning: something\n"
        "    pkg.calc.x_add__mutmut_1: killed\n"
        "    pkg.calc.xǁKǁm__mutmut_2: no tests\n"
        "    pkg.calc.x_add__mutmut_2: survived\n"
        "    pkg.calc.x_odd__mutmut_1: weird status\n"
    )
    assert gates.parse_mutmut_results(output) == {
        "pkg.calc.x_add__mutmut_1": "killed",
        "pkg.calc.x_add__mutmut_2": "survived",
        "pkg.calc.xǁKǁm__mutmut_2": "no tests",
    }


def test_module_for() -> None:
    layout = ProjectLayout(package="coder_frog")
    assert gates.module_for("src/coder_frog/a/b.py", layout) == "coder_frog.a.b"
    assert gates.module_for("src/coder_frog/a/__init__.py", layout) == "coder_frog.a"
    assert gates.module_for("src/coder_frog/__init__.py", layout) == "coder_frog"


@pytest.mark.skipif(not proc.IS_WINDOWS, reason="drive-letter paths are Windows-only")
def test_wsl_path() -> None:
    assert gates.wsl_path(Path("C:/Users/My PC/repo")) == "/mnt/c/Users/My PC/repo"


def test_expected_scenarios_ignores_examples_tables() -> None:
    text = """Feature: F
  Background:
    Given setup
  Scenario: First
    Given a
  Scenario Outline: Second <n>
    Given <n>
    Examples:
      | n |
      | 1 |
  Example: Third
"""
    assert gates.expected_scenarios(text) == ["First", "Second <n>", "Third"]


def test_parse_cucumber() -> None:
    report = json.dumps(
        [
            {
                "uri": "specs\\features\\run.feature",
                "elements": [
                    {
                        "type": "scenario",
                        "name": "Ok",
                        "steps": [
                            {"keyword": "Given ", "name": "x", "result": {"status": "passed"}}
                        ],
                    },
                    {
                        "type": "scenario",
                        "name": "Bad",
                        "steps": [
                            {"keyword": "Given ", "name": "x", "result": {"status": "passed"}},
                            {
                                "keyword": "Then ",
                                "name": "y",
                                "result": {"status": "failed", "error_message": "boom"},
                            },
                        ],
                    },
                    {
                        "type": "scenario",
                        "name": "Outline",
                        "steps": [
                            {"keyword": "Given ", "name": "1", "result": {"status": "passed"}}
                        ],
                    },
                    {
                        "type": "scenario",
                        "name": "Outline",
                        "steps": [
                            {"keyword": "Given ", "name": "2", "result": {"status": "failed"}}
                        ],
                    },
                ],
            }
        ]
    )
    results = gates.parse_cucumber(report, "specs/features")
    assert results[("run.feature", "Ok")].status == "passed"
    # pytest-bdd's own form: relative to the parent of the features folder
    short = gates.parse_cucumber(report.replace("specs\\\\features", "features"), "specs/features")
    assert ("run.feature", "Ok") in short
    assert results[("run.feature", "Bad")] == gates.ScenarioResult("failed", "Then y", "boom")
    assert results[("run.feature", "Outline")].status == "failed"
