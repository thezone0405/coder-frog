"""Each gate check run for real (pytest, ruff, mypy, import-linter, radon, pytest-bdd)
against the throwaway sample project from conftest.py."""

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

import gates
import proc
import workspace
from harness_config import ProjectLayout

Build = Callable[..., Path]


def ctx_for(root: Path, **options: object) -> gates.Context:
    return gates.Context(
        layout=ProjectLayout(root=root, package="sample_pkg"),
        report_dir=root / ".frog-dev" / "scratch" / "reports",
        options=gates.Options(**options),  # type: ignore[arg-type]
    )


# --- unit ----------------------------------------------------------------------


def test_unit_passes(sample_project: Build) -> None:
    result = gates.check_unit(ctx_for(sample_project()))
    assert result.passed, result.summary
    assert result.figures["tests"] == 3
    assert result.figures["failed"] == 0
    assert result.summary.endswith("-> PASS")


def test_unit_reports_failures(sample_project: Build) -> None:
    root = sample_project(
        {"tests/unit/test_more.py": "def test_wrong() -> None:\n    assert 1 == 2\n"}
    )
    result = gates.check_unit(ctx_for(root))
    assert not result.passed
    assert result.figures["failed"] == 1
    assert len(result.findings) == 1
    assert result.findings[0]["test"].endswith("::test_wrong")
    assert "assert 1 == 2" in result.findings[0]["message"]


def test_unit_with_no_test_folders(sample_project: Build) -> None:
    root = sample_project({"tests/unit/test_core.py": None})
    assert not (root / "tests" / "unit").exists()
    result = gates.check_unit(ctx_for(root))
    assert not result.passed
    assert "exist yet" in result.summary
    assert result.commands == []


def test_unit_with_zero_tests_collected(sample_project: Build) -> None:
    root = sample_project({"tests/unit/test_core.py": "# no tests yet\n"})
    result = gates.check_unit(ctx_for(root))
    assert not result.passed
    assert result.figures["tests"] == 0
    assert "no tests collected" in result.summary


def test_stale_report_is_never_read(sample_project: Build) -> None:
    root = sample_project()
    ctx = ctx_for(root)
    stale = ctx.report_dir / "unit.xml"
    stale.parent.mkdir(parents=True)
    stale.write_text('<testsuite tests="99" failures="0" errors="0" skipped="0"/>')
    result = gates.check_unit(ctx)
    assert result.figures["tests"] == 3


# --- lint ----------------------------------------------------------------------


def test_lint_passes_on_clean_code(sample_project: Build) -> None:
    result = gates.check_lint(ctx_for(sample_project()))
    assert result.passed, result.summary + str(result.findings)
    assert result.figures["unformatted"] == 0
    assert result.figures["contracts_kept"] == 1


def test_lint_reports_each_tool(sample_project: Build) -> None:
    root = sample_project(
        {
            "src/sample_pkg/core.py": (
                "import os\n\nfrom sample_pkg import adapters\n\n\n"
                "def classify(n: int) -> str:\n    return n\n"
            ),
        }
    )
    result = gates.check_lint(ctx_for(root))
    assert not result.passed
    assert result.figures["ruff_issues"] >= 1  # unused `os`
    assert result.figures["mypy_errors"] >= 1  # returns int, declared str
    assert result.figures["contracts_broken"] == 1  # core imports adapters
    tools = {f["tool"] for f in result.findings}
    assert tools == {"ruff", "mypy", "import-linter"}


def test_lint_fails_on_unformatted_code(sample_project: Build) -> None:
    from sample_data import SAMPLE_CORE

    root = sample_project({"src/sample_pkg/core.py": SAMPLE_CORE + "\n\nX=1\n"})
    result = gates.check_lint(ctx_for(root))
    assert not result.passed
    assert result.figures["unformatted"] == 1
    assert result.figures["ruff_issues"] == 0
    (finding,) = [f for f in result.findings if f["tool"] == "ruff format"]
    assert finding["file"] == "src/sample_pkg/core.py"
    assert finding["message"] == "File would be reformatted"
    assert "1 unformatted" in result.summary


def test_lint_without_package(sample_project: Build, tmp_path: Path) -> None:
    root = sample_project()
    result = gates.check_lint(
        ctx_for(root).__class__(
            layout=ProjectLayout(root=root, package="missing_pkg"), report_dir=tmp_path / "r"
        )
    )
    assert not result.passed
    assert "doesn't exist yet" in result.summary


# --- crap ----------------------------------------------------------------------


def test_crap_passes_when_covered(sample_project: Build) -> None:
    root = sample_project()
    result = gates.check_crap(ctx_for(root))
    assert result.passed, result.summary
    assert result.figures["functions"] == 1
    assert result.figures["max_crap"] == 3.0  # complexity 3, fully covered
    assert result.figures["report"] == ".frog-dev/scratch/reports/crap-report.json"
    report = json.loads((root / result.figures["report"]).read_text("utf-8"))
    assert report["summary"]["totalFunctions"] == 1
    assert report["functions"][0]["crap"] == {"value": 3.0, "riskLevel": "low"}
    assert report["functions"][0]["uncovered"] == {"lines": [], "branches": []}


def test_crap_fails_complex_untested_code(sample_project: Build) -> None:
    extra = (
        "\n\ndef grade(n: int) -> str:\n"
        "    if n > 90:\n        return 'a'\n"
        "    if n > 80:\n        return 'b'\n"
        "    if n > 70:\n        return 'c'\n"
        "    return 'f'\n"
    )
    from sample_data import SAMPLE_CORE

    root = sample_project({"src/sample_pkg/core.py": SAMPLE_CORE + extra})
    result = gates.check_crap(ctx_for(root))
    assert not result.passed
    assert [f["name"] for f in result.findings] == ["grade"]
    finding = result.findings[0]
    assert finding["crap"] == 20.0  # 4^2 * 1 + 4
    assert finding["risk_level"] == "moderate"
    assert finding["coverage_percent"] == 0.0
    assert finding["uncovered_lines"] == [f"{finding['line'] + 1}-{finding['end_line']}"]
    assert len(finding["uncovered_branches"]) == 6  # three ifs, two ways each
    assert finding["to_pass"] == {
        "minCoveragePercentAtThisComplexity": 42.8,
        "maxComplexityAtThisCoverage": 2,
    }
    assert result.figures["crap_load"] == 13.0


# --- coverage ------------------------------------------------------------------

ADAPTER_TEST = """from sample_pkg.adapters import classify


def test_adapter_reexports() -> None:
    assert classify(2) == "positive"
"""

STUBS = """from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence


class Port(Protocol):
    def get(self, items: "Sequence[int]") -> int: ...
"""

PORTS_TEST = """import sample_pkg.ports


def test_imports() -> None:
    assert sample_pkg.ports.Port
"""

HALF_TEST = """from sample_pkg.core import half


def test_half() -> None:
    assert half(1) == 1
"""


def test_coverage_passes_at_100_percent(sample_project: Build) -> None:
    root = sample_project(
        {
            "tests/unit/test_adapters.py": ADAPTER_TEST,
            # Protocol stubs and TYPE_CHECKING imports never run and don't count.
            "src/sample_pkg/ports.py": STUBS,
            "tests/unit/test_ports.py": PORTS_TEST,
        }
    )
    result = gates.check_coverage(ctx_for(root))
    assert result.passed, result.summary + str(result.findings)
    assert result.figures["percent_covered"] == 100.0
    assert result.figures["coverage_min"] == 100.0
    assert result.findings == []


def test_coverage_lists_what_isnt_covered(sample_project: Build) -> None:
    root = sample_project()  # nothing imports adapters.py
    result = gates.check_coverage(ctx_for(root))
    assert not result.passed
    assert result.figures["missing_lines"] == 2
    assert result.findings == [
        {
            "file": "src/sample_pkg/adapters.py",
            "percent_covered": 0.0,
            "missing_lines": ["1", "3"],
            "missing_branches": [],
        }
    ]
    assert "-> FAIL" in result.summary


def test_pragma_no_cover_does_not_hide_code(sample_project: Build) -> None:
    from sample_data import SAMPLE_CORE

    hidden = "\n\ndef hidden() -> int:  # pragma: no cover\n    return 2\n"
    partial = (
        "\n\ndef half(n: int) -> int:\n"
        "    if n > 0:  # pragma: no branch\n        return 1\n    return 0\n"
    )
    root = sample_project(
        {
            "src/sample_pkg/core.py": SAMPLE_CORE + hidden + partial,
            "tests/unit/test_adapters.py": ADAPTER_TEST,
            "tests/unit/test_half.py": HALF_TEST,
        }
    )
    result = gates.check_coverage(ctx_for(root))
    assert not result.passed
    (finding,) = result.findings
    assert finding["file"] == "src/sample_pkg/core.py"
    assert len(finding["missing_lines"]) == 2  # hidden's body and half's `return 0`
    assert len(finding["missing_branches"]) == 1  # the `if` never taken false


def test_coverage_without_unit_tests(sample_project: Build) -> None:
    root = sample_project({"tests/unit/test_core.py": None})
    result = gates.check_coverage(ctx_for(root))
    assert not result.passed
    assert "exist yet" in result.summary
    assert result.commands == []


def test_cleaner_gate_includes_coverage() -> None:
    assert gates.STAGE_CHECKS["cleaner"] == ("lint", "crap", "coverage", "unit")


def test_every_stage_gate_includes_lint_and_unit() -> None:
    for stage, checks in gates.STAGE_CHECKS.items():
        assert checks[0] == "lint", stage
        assert checks[-1] == "unit", stage


FEATURE = """Feature: Classify
  Scenario: Negative numbers
    Given the number -1
    Then it is "negative"

  Scenario: Zero
    Given the number 0
    Then it is "zero"
"""

STEPS = """\
from pytest_bdd import given, parsers, scenario, then

from sample_pkg.core import classify


@scenario("classify.feature", "Negative numbers")
def test_negative() -> None:
    pass
{extra}

@given(parsers.parse("the number {{n:d}}"), target_fixture="number")
def number(n: int) -> int:
    return n


@then(parsers.parse('it is "{{label}}"'))
def it_is(number: int, label: str) -> None:
    assert classify(number) == label
"""

ZERO_BOUND = """

@scenario("classify.feature", "Zero")
def test_zero() -> None:
    pass
"""


def test_bdd_passes_when_every_scenario_is_bound(sample_project: Build) -> None:
    root = sample_project(
        {
            "specs/features/classify.feature": FEATURE,
            "tests/acceptance/test_classify.py": STEPS.format(extra=ZERO_BOUND),
        }
    )
    result = gates.check_bdd(ctx_for(root))
    assert result.passed, result.summary + str(result.findings)
    assert result.figures["passed"] == 2


def test_bdd_reports_unbound_scenarios(sample_project: Build) -> None:
    root = sample_project(
        {
            "specs/features/classify.feature": FEATURE,
            "tests/acceptance/test_classify.py": STEPS.format(extra=""),
        }
    )
    result = gates.check_bdd(ctx_for(root))
    assert not result.passed
    assert result.figures["unbound"] == 1
    assert result.findings == [
        {
            "feature": "specs/features/classify.feature",
            "scenario": "Zero",
            "line": 6,
            "status": "not bound to a test",
        }
    ]
    report = json.loads((root / result.figures["report"]).read_text("utf-8"))
    assert [s["status"] for s in report["scenarios"]] == ["passed", "not bound to a test"]


def test_bdd_reports_failing_scenarios(sample_project: Build) -> None:
    broken = FEATURE.replace('it is "zero"', 'it is "positive"')
    root = sample_project(
        {
            "specs/features/classify.feature": broken,
            "tests/acceptance/test_classify.py": STEPS.format(extra=ZERO_BOUND),
        }
    )
    result = gates.check_bdd(ctx_for(root))
    assert not result.passed
    assert result.figures["failing"] == 1
    (failing,) = result.findings
    assert failing["scenario"] == "Zero"
    assert failing["line"] == 6
    assert failing["status"] == "failed"
    assert failing["test"] == "tests/acceptance/test_classify.py::test_zero"
    assert failing["passed_steps"] == ["Given the number 0"]
    assert failing["failed_step"] == 'Then it is "positive" (line 8)'
    assert failing["error"].startswith("AssertionError: assert 'zero' == 'positive'")
    assert failing["location"] == "tests/acceptance/test_classify.py:23"  # the assert in it_is
    assert "site-packages" not in failing["traceback"]
    assert "_pytest" not in failing["traceback"]
    assert str(root) not in failing["traceback"]


def test_bdd_without_acceptance_tests(sample_project: Build) -> None:
    root = sample_project({"specs/features/classify.feature": FEATURE})
    result = gates.check_bdd(ctx_for(root))
    assert not result.passed
    assert result.figures["unbound"] == 2
    assert result.commands == []


def test_bdd_without_features(sample_project: Build) -> None:
    result = gates.check_bdd(ctx_for(sample_project()))
    assert not result.passed
    assert "no .feature files" in result.summary


# --- mutation scope -------------------------------------------------------------


@pytest.fixture
def git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty.gitconfig"
    empty.write_text("")
    for key, value in {
        "GIT_CONFIG_GLOBAL": str(empty),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }.items():
        monkeypatch.setenv(key, value)


def committed(root: Path) -> str:
    workspace.git(root, "init", "-q", "-b", "main")
    workspace.git(root, "add", "-A")
    workspace.git(root, "commit", "-q", "-m", "base")
    return workspace.git(root, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.usefixtures("git_env")
def test_changed_source_files(sample_project: Build) -> None:
    root = sample_project()
    base = committed(root)
    layout = ProjectLayout(root=root, package="sample_pkg")
    assert gates.changed_source_files(layout, base) == []
    (root / "src/sample_pkg/core.py").write_text("X = 1\n")
    (root / "src/sample_pkg/new.py").write_text("Y = 2\n")
    (root / "src/sample_pkg/notes.txt").write_text("not python\n")
    assert gates.changed_source_files(layout, base) == [
        "src/sample_pkg/core.py",
        "src/sample_pkg/new.py",
    ]


@pytest.mark.usefixtures("git_env")
def test_changed_scope_with_nothing_changed_is_a_pass(sample_project: Build) -> None:
    root = sample_project()
    base = committed(root)
    result = gates.check_mutation(ctx_for(root, mutation_scope="changed", base=base))
    assert result.passed
    assert result.figures["nothing_in_scope"] is True
    assert result.commands == []


def test_changed_scope_needs_a_base(sample_project: Build) -> None:
    with pytest.raises(gates.UsageError):
        gates.check_mutation(ctx_for(sample_project(), mutation_scope="changed"))


# --- mutation for real (WSL on Windows), opt-in: slow -------------------------------

needs_mutmut = pytest.mark.skipif(
    os.environ.get("FROG_DEV_MUTATION_TESTS") != "1",
    reason="set FROG_DEV_MUTATION_TESTS=1 to run mutmut for real (slow; WSL on Windows)",
)


@needs_mutmut
def test_mutation_full_scope_all_killed(sample_project: Build) -> None:
    result = gates.check_mutation(ctx_for(sample_project()))
    assert result.passed, result.summary + str(result.findings)
    assert result.figures["mutants"] >= 1
    assert result.figures["surviving"] == 0


@needs_mutmut
def test_mutation_counts_untested_code_as_surviving(sample_project: Build) -> None:
    from sample_data import SAMPLE_CORE

    extra = "\n\ndef double(n: int) -> int:\n    return n * 2\n"
    root = sample_project({"src/sample_pkg/core.py": SAMPLE_CORE + extra})
    result = gates.check_mutation(ctx_for(root))
    assert not result.passed
    assert result.figures["surviving"] >= 1
    (double,) = [f for f in result.findings if f.get("function") == "sample_pkg.core.double"]
    assert double["tests_reaching_it"] == []
    assert double["mutants"][0]["status"] == "no tests"
    assert "return n * 2" in double["mutants"][0]["diff"]
    assert double["mutants"][0]["line"] == 10
    assert result.figures["report"].endswith("mutation-report.json")


@needs_mutmut
@pytest.mark.usefixtures("git_env")
def test_mutation_changed_scope_only_mutates_changed_files(sample_project: Build) -> None:
    root = sample_project(
        {"src/sample_pkg/other.py": "def triple(n: int) -> int:\n    return n * 3\n"}
    )
    base = committed(root)
    core = root / "src/sample_pkg/core.py"
    core.write_text(core.read_text() + "\n\ndef half(n: int) -> float:\n    return n / 2\n")
    result = gates.check_mutation(ctx_for(root, mutation_scope="changed", base=base))
    assert result.figures["files"] == ["src/sample_pkg/core.py"]
    functions = [f["function"] for f in result.findings if "function" in f]
    assert all(name.startswith("sample_pkg.core.") for name in functions)
    assert "sample_pkg.other.triple" not in functions


def test_proc_is_windows_flag_matches_platform() -> None:
    assert (os.name == "nt") == proc.IS_WINDOWS
