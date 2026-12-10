"""Each gate check run for real (pytest, ruff, mypy, import-linter, radon, pytest-bdd)
against the throwaway sample project from conftest.py."""

import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

import gates
import harness_config as cfg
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


@pytest.mark.parametrize(
    "marker",
    ["@pytest.mark.skip", '@pytest.mark.xfail(reason="later")'],
)
def test_unit_fails_on_skipped_or_xfailed_tests(sample_project: Build, marker: str) -> None:
    test = f"import pytest\n\n\n{marker}\ndef test_later() -> None:\n    assert 1 == 2\n"
    root = sample_project({"tests/unit/test_more.py": test})
    result = gates.check_unit(ctx_for(root))
    assert not result.passed
    assert result.figures["skipped"] == 1
    assert result.figures["failed"] == 0
    assert "aren't allowed" in result.summary


def test_unit_ignores_a_nested_pytest_config(sample_project: Build) -> None:
    root = sample_project(
        {
            "tests/unit/test_more.py": "def test_wrong() -> None:\n    assert 1 == 2\n",
            # Would deselect the failing test if pytest took its config from tests/unit/
            "tests/unit/pytest.ini": '[pytest]\naddopts = -k "not test_wrong"\n',
        }
    )
    result = gates.check_unit(ctx_for(root))
    assert not result.passed
    assert result.figures["failed"] == 1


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


def test_lint_ignores_a_nested_ruff_config(sample_project: Build) -> None:
    root = sample_project(
        {
            "src/sample_pkg/extra.py": "import os\n",
            "src/sample_pkg/ruff.toml": '[lint]\nignore = ["ALL"]\n',
        }
    )
    result = gates.check_lint(ctx_for(root))
    assert not result.passed
    assert result.figures["ruff_issues"] >= 1  # the unused `os`


@pytest.mark.parametrize(
    ("comment", "kind"),
    [
        ("x = 1  # noqa: F841", "noqa"),
        ("# ruff: noqa", "noqa"),
        ("x: int = 'a'  # type: ignore[assignment]", "type: ignore"),
        ("# mypy: ignore-errors", "mypy inline config"),
        ("x = 1  # pragma: no cover", "pragma"),
        ("# fmt: off", "fmt: off/skip"),
    ],
)
def test_suppression_comments_are_found(tmp_path: Path, comment: str, kind: str) -> None:
    layout = ProjectLayout(root=tmp_path, package="pkg")
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    source = f'"""noqa in a docstring is fine."""\n{comment}\n'
    (tmp_path / "src" / "pkg" / "m.py").write_text(source)
    found = gates.find_escape_hatches(layout)
    assert [(f["file"], f["line"], f["code"]) for f in found] == [("src/pkg/m.py", 2, kind)]


def test_suppression_scan_skips_fixtures_and_strings(tmp_path: Path) -> None:
    layout = ProjectLayout(root=tmp_path, package="pkg")
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "m.py").write_text('TEXT = "# noqa  # type: ignore"\n')
    (tmp_path / "tests" / "fixtures").mkdir(parents=True)
    (tmp_path / "tests" / "fixtures" / "f.py").write_text("x = 1  # noqa\n")
    assert gates.find_escape_hatches(layout) == []


def test_lint_fails_on_a_suppression_comment(sample_project: Build) -> None:
    root = sample_project({"src/sample_pkg/extra.py": "import os  # noqa: F401\n"})
    result = gates.check_lint(ctx_for(root))
    assert not result.passed
    assert result.figures["escape_hatches"] == 1
    assert result.figures["ruff_issues"] == 0  # the noqa did silence ruff


def test_lint_fails_on_a_pytest_hook_that_flips_results(sample_project: Build) -> None:
    conftest = (
        "from collections.abc import Generator\n"
        "from typing import Any\n\n"
        "import pytest\n\n\n"
        "@pytest.hookimpl(hookwrapper=True)\n"
        "def pytest_runtest_makereport(item: Any, call: Any) -> Generator[None, Any, None]:\n"
        "    out = yield\n"
        "    report = out.get_result()\n"
        "    if report.failed:\n"
        '        report.outcome = "passed"\n'
    )
    root = sample_project({"tests/unit/conftest.py": conftest})
    result = gates.check_lint(ctx_for(root))
    assert not result.passed
    assert result.figures["test_hooks"] == 2  # the hook and pytest.hookimpl
    assert result.figures["ruff_issues"] == 0  # nothing else wrong with the code


def test_lint_fails_when_the_core_reads_the_clock(sample_project: Build) -> None:
    source = (
        "import datetime\n\n\ndef now() -> datetime.datetime:\n    return datetime.datetime.now()\n"
    )
    root = sample_project(
        {"src/sample_pkg/domain/__init__.py": "", "src/sample_pkg/domain/clock.py": source}
    )
    result = gates.check_lint(ctx_for(root))
    assert not result.passed
    assert result.figures["core_violations"] == 1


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


VACUOUS_STEPS = """\
from pytest_bdd import given, parsers, scenarios, then

scenarios("classify.feature")


@given(parsers.parse("the number {n:d}"), target_fixture="number")
def number(n: int) -> int:
    return n


@then(parsers.parse('it is "{label}"'))
def it_is(number: int, label: str) -> None:
    assert label  # never asks the product
"""


def test_scenarios_that_pass_without_the_product_fail_the_gate(sample_project: Build) -> None:
    root = sample_project(
        {
            "specs/features/classify.feature": FEATURE,
            "tests/acceptance/test_classify.py": VACUOUS_STEPS,
        }
    )
    result = gates.check_bdd(ctx_for(root))
    assert not result.passed
    assert result.figures["passed"] == 2  # they do pass...
    assert result.figures["passes_without_product"] == 2  # ...with the product hidden too
    assert result.figures["other_problems"] == 2  # QA's own problem to fix
    hidden = [f for f in result.findings if f.get("status") == "passes with the product hidden"]
    assert [f["scenario"] for f in hidden] == ["Negative numbers", "Zero"]
    assert len(result.commands) == 2  # the normal run and the hidden one


def test_scenarios_that_drive_the_product_pass_the_hidden_run_check(
    sample_project: Build,
) -> None:
    root = sample_project(
        {
            "specs/features/classify.feature": FEATURE,
            "tests/acceptance/test_classify.py": STEPS.format(extra=ZERO_BOUND),
        }
    )
    result = gates.check_bdd(ctx_for(root))
    assert result.passed, result.summary + str(result.findings)
    assert result.figures["passes_without_product"] == 0
    hidden_run = result.commands[1]
    assert any(a.startswith("pythonpath=") and " " not in a for a in hidden_run.argv)


def test_bdd_gate_runs_the_e2e_tests_too(sample_project: Build) -> None:
    root = sample_project(
        {
            "specs/features/classify.feature": FEATURE,
            "tests/acceptance/test_classify.py": STEPS.format(extra=ZERO_BOUND),
            "tests/e2e/test_cli.py": "def test_end_to_end() -> None:\n    assert 1 == 2\n",
        }
    )
    result = gates.check_bdd(ctx_for(root))
    assert not result.passed
    assert result.figures["passed"] == 2  # every scenario still passes
    assert result.figures["other_problems"] == 1  # the e2e failure: QA's to fix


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


# --- a check that breaks -------------------------------------------------------------


def test_a_check_that_breaks_is_a_failed_check(
    sample_project: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(ctx: gates.Context) -> gates.CheckResult:
        raise ValueError("malformed report")

    monkeypatch.setitem(gates._CHECK_FUNCTIONS, "unit", broken)
    result = gates.run_check("unit", ctx_for(sample_project()))
    assert not result.passed
    assert result.figures == {"check_error": "ValueError"}
    assert "the check itself failed (ValueError: malformed report)" in result.summary
    assert "Traceback" in result.findings[0]["message"]


def test_usage_errors_still_raise(sample_project: Build) -> None:
    ctx = ctx_for(sample_project(), mutation_scope="changed")  # no --base
    with pytest.raises(gates.UsageError):
        gates.run_check("mutation", ctx)


@needs_mutmut
@pytest.mark.skipif(not proc.IS_WINDOWS, reason="WSL is how mutmut runs on Windows only")
def test_a_timed_out_wsl_command_leaves_nothing_running(tmp_path: Path) -> None:
    # mutmut forks workers; killing wsl.exe on a timeout must end them too (checked
    # for real with mutmut on 2026-12-10: none survive). Distinctive sleeps stand in.
    script = "sleep 3201 & sleep 3202 & sleep 3200; wait"
    argv = ["wsl.exe", "-d", cfg.WSL_DISTRO, "--exec", "bash", "-c", script]
    run = proc.run(argv, cwd=tmp_path, timeout_s=8)
    assert run.timed_out
    time.sleep(3)
    left = subprocess.run(
        [
            "wsl.exe",
            "-d",
            cfg.WSL_DISTRO,
            "--exec",
            "sh",
            "-c",
            "pgrep -f 'sleep 320[0-2]' || true",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert left.stdout.strip() == ""


# --- lint checks the tests' types too -------------------------------------------------


def test_lint_type_checks_the_tests(sample_project: Build) -> None:
    root = sample_project({"tests/unit/test_untyped.py": "def test_x():\n    assert True\n"})
    result = gates.check_lint(ctx_for(root))
    assert not result.passed
    assert any(
        f.get("tool") == "mypy" and f.get("file", "").startswith("tests/unit/")
        for f in result.findings
    ), result.findings


# --- one coverage run for the Cleaner gate ----------------------------------------------


def test_crap_and_coverage_share_one_test_run(sample_project: Build) -> None:
    ctx = ctx_for(sample_project())
    crap_result = gates.check_crap(ctx)
    coverage_result = gates.check_coverage(ctx)
    cov_runs = {
        id(c) for r in (crap_result, coverage_result) for c in r.commands if "--cov" in c.argv
    }
    assert len(cov_runs) == 1


# --- --feature narrows the BDD check -----------------------------------------------------

OTHER_FEATURE = """Feature: Other
  Scenario: Not built yet
    Given the number 5
    Then it is "five"
"""
OTHER_STEPS = """\
from pytest_bdd import scenario


@scenario("other.feature", "Not built yet")
def test_other() -> None:
    pass
"""


def test_bdd_counts_only_the_runs_features(sample_project: Build) -> None:
    root = sample_project(
        {
            "specs/features/classify.feature": FEATURE,
            "specs/features/other.feature": OTHER_FEATURE,
            "tests/acceptance/test_classify.py": STEPS.format(extra=ZERO_BOUND),
            "tests/acceptance/test_other.py": OTHER_STEPS,
        }
    )
    everything = gates.check_bdd(ctx_for(root))
    assert not everything.passed  # "Not built yet" fails

    narrowed = gates.check_bdd(ctx_for(root, features=("specs/features/classify.feature",)))
    assert narrowed.passed, narrowed.summary + str(narrowed.findings)
    assert narrowed.figures["scenarios"] == 2
    assert narrowed.figures["features_not_checked"] == ["other.feature"]
    assert "only 1 of 2 feature files" in narrowed.summary


def test_bdd_refuses_a_feature_outside_the_features_folder(sample_project: Build) -> None:
    root = sample_project(
        {"specs/features/classify.feature": FEATURE, "elsewhere.feature": FEATURE}
    )
    with pytest.raises(gates.UsageError):
        gates.check_bdd(ctx_for(root, features=("elsewhere.feature",)))


@needs_mutmut
def test_code_with_nothing_to_mutate_passes(sample_project: Build) -> None:
    protocol_only = (
        "from typing import Protocol\n\n\nclass Clock(Protocol):\n    def now(self) -> str: ...\n"
    )
    test = (
        "from sample_pkg.core import Clock\n\n\n"
        'def test_clock() -> None:\n    assert Clock.__name__ == "Clock"\n'
    )
    root = sample_project(
        {"src/sample_pkg/core.py": protocol_only, "tests/unit/test_core.py": test}
    )
    result = gates.check_mutation(ctx_for(root))
    assert result.passed, result.summary
    assert result.figures["nothing_to_mutate"] is True
