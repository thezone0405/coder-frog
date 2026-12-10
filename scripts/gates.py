"""Gate checks for the internal harness (CLAUDE.md §2.4, scripts/CLAUDE.md §8.3 layer 4).

Each check runs real tools, reads their reports (not only exit codes) and
returns the figures it decided on. The harness calls these functions to
pre-run and judge every stage; agents run the same checks from the command
line to see where they stand. Agents can't edit this file (scripts/** is
protected), so they can't change what a gate checks.

    python scripts/gates.py unit | lint | crap | coverage | mutation | bdd
    python scripts/gates.py coder | cleaner | hardener | qa
    python scripts/gates.py mutation <mutant name> ...     # targeted mutation run
    python scripts/gates.py hardener --mutation-scope changed --base <commit>

Exit code: 0 pass, 1 fail, 2 usage error. Every report is deleted before its
command runs, so a missing report is a failure, never stale data.
Standard library only.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
import shlex
import sys
import tokenize
import traceback
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import bdd_report
import code_rules
import crap
import harness_config as cfg
import mutation_report
import proc
import workspace
from harness_config import ProjectLayout
from policy import REPO_ROOT
from proc import CommandRun

CHECKS = ("unit", "lint", "crap", "coverage", "mutation", "bdd")
STAGE_CHECKS: dict[str, tuple[str, ...]] = {
    "coder": ("lint", "unit"),
    "cleaner": ("lint", "crap", "coverage", "unit"),
    "hardener": ("lint", "mutation", "unit"),
    "qa": ("lint", "bdd", "unit"),
}

# What mutmut 3 prints (and exits 1 with) when it found nothing to mutate.
NO_MUTANTS_MESSAGE = "could not find any test case for any mutant"

# mutmut statuses (mutmut/stats.py) grouped by what they mean for the gate.
MUTMUT_STATUSES = mutation_report.STATUSES

LineSink = Callable[[str], None]


class UsageError(Exception):
    """Bad options (e.g. --mutation-scope changed without --base)."""


def verdict(ok: bool) -> str:
    return "PASS" if ok else "FAIL"


def clip(text: str, limit: int = 1500) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + " …(clipped)"


# --- Results -------------------------------------------------------------------


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    summary: str
    figures: dict[str, Any] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)
    commands: list[CommandRun] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "summary": self.summary,
            "figures": self.figures,
            "findings": self.findings,
            "commands": [c.to_dict() for c in self.commands],
        }


@dataclass(frozen=True)
class GateResult:
    stage: str
    checks: list[CheckResult]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    @property
    def summary(self) -> str:
        lines = [f"{self.stage} gate: {verdict(self.passed)}"]
        lines += [f"  {c.summary}" for c in self.checks]
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "passed": self.passed,
            "checks": [c.to_dict() for c in self.checks],
        }


# --- Context ---------------------------------------------------------------------


@dataclass(frozen=True)
class Options:
    mutation_scope: str = "full"  # "full" | "changed" (D7)
    base: str | None = None  # commit the run started from; needed for "changed"
    mutant_names: tuple[str, ...] = ()  # targeted run; overrides the scope
    # Feature files the run is about (repo-relative); None: all. The BDD check counts
    # only their scenarios, so a run on one feature isn't failed by the others.
    features: tuple[str, ...] | None = None


@dataclass
class Context:
    layout: ProjectLayout
    report_dir: Path
    options: Options = field(default_factory=Options)
    on_line: LineSink | None = None  # live command output (display only)
    on_event: LineSink | None = None  # "$ command" / "-> exit 0" lines (display only)
    # One coverage run per gate, shared by the crap and coverage checks: nothing changes
    # the code between them (checks run one after another, no agent in between).
    coverage_run: tuple[CommandRun, dict[str, Any] | None] | None = field(
        default=None, init=False, repr=False
    )

    def report(self, name: str) -> Path:
        """A fresh report path: the old file is deleted so it can't be read by mistake."""
        path = self.report_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        return path

    def run(
        self, argv: list[str], timeout_key: str, env_extra: dict[str, str] | None = None
    ) -> CommandRun:
        if self.on_event:
            self.on_event(f"$ {shlex.join(argv)}")
        result = proc.run(
            argv,
            cwd=self.layout.root,
            timeout_s=cfg.COMMAND_TIMEOUTS_S[timeout_key],
            env=proc.command_env(env_extra),
            on_line=self.on_line,
        )
        if self.on_event:
            self.on_event(f"  -> {result.status()}")
        return result


def _broken_tool(name: str, run: CommandRun, tool: str) -> CheckResult | None:
    """A failing result if `tool` couldn't start or timed out, else None."""
    if run.error or run.timed_out:
        return CheckResult(
            name,
            False,
            f"{name}: {tool} {run.outcome()} -> FAIL",
            {"tool_failed": tool},
            [{"tool": tool, "message": clip(run.error or run.output)}],
            [run],
        )
    return None


def _missing_package(name: str, layout: ProjectLayout) -> CheckResult | None:
    if layout.path(layout.package_dir).is_dir():
        return None
    return CheckResult(
        name,
        False,
        f"{name}: {layout.package_dir} doesn't exist yet -> FAIL",
        {"package_exists": False},
    )


def _pytest(layout: ProjectLayout) -> list[str]:
    """pytest with the root config named explicitly. pytest otherwise takes its config
    from the folder it's given and upwards, so a nested pytest.ini would win."""
    return [
        sys.executable,
        "-m",
        "pytest",
        "-c",
        layout.config_file,
        "--rootdir",
        ".",
        "-q",
        "-p",
        "no:cacheprovider",
    ]


# --- unit ------------------------------------------------------------------------


@dataclass(frozen=True)
class JUnit:
    tests: int
    failures: int
    errors: int
    skipped: int
    problems: list[dict[str, Any]]


def parse_junit(xml_text: str) -> JUnit:
    root = ET.fromstring(xml_text)
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    tests = failures = errors = skipped = 0
    problems: list[dict[str, Any]] = []
    for suite in suites:
        tests += int(suite.get("tests", 0))
        failures += int(suite.get("failures", 0))
        errors += int(suite.get("errors", 0))
        skipped += int(suite.get("skipped", suite.get("skips", 0)))
        for case in suite.iter("testcase"):
            for kind in ("failure", "error"):
                element = case.find(kind)
                if element is not None:
                    problems.append(
                        {
                            "test": f"{case.get('classname', '')}::{case.get('name', '')}",
                            "kind": kind,
                            "message": clip(element.get("message") or element.text or ""),
                        }
                    )
    problems.sort(key=lambda p: (p["test"], p["kind"]))
    return JUnit(tests, failures, errors, skipped, problems)


def check_unit(ctx: Context) -> CheckResult:
    layout = ctx.layout
    dirs = layout.existing_unit_test_dirs()
    if not dirs:
        wanted = ", ".join(layout.unit_test_dirs)
        return CheckResult(
            "unit",
            False,
            f"unit: 0 tests (none of {wanted} exist yet) -> FAIL",
            {"tests": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0},
        )
    report = ctx.report("unit.xml")
    run = ctx.run([*_pytest(layout), f"--junitxml={report}", *dirs], "unit")
    if broken := _broken_tool("unit", run, "pytest"):
        return broken
    if not report.is_file():
        return CheckResult(
            "unit",
            False,
            f"unit: pytest wrote no report ({run.outcome()}) -> FAIL",
            {"exit_code": run.exit_code},
            [{"tool": "pytest", "message": clip(run.output)}],
            [run],
        )
    junit = parse_junit(report.read_text("utf-8"))
    executed = junit.tests - junit.skipped
    passed = executed - junit.failures - junit.errors
    # A skipped or xfailed test is one that doesn't run: never a pass (both are
    # "skipped" in JUnit). The rules forbid them; this enforces it.
    ok = (
        run.exit_code == 0
        and junit.failures == 0
        and junit.errors == 0
        and junit.skipped == 0
        and executed >= 1
    )
    note = " (no tests collected)" if executed == 0 else ""
    if junit.skipped:
        note += " (skipped and xfailed tests aren't allowed)"
    return CheckResult(
        "unit",
        ok,
        f"unit: {executed} run, {passed} passed, {junit.failures} failed, {junit.errors} errors, "
        f"{junit.skipped} skipped{note} -> {verdict(ok)}",
        {
            "tests": executed,
            "passed": passed,
            "failed": junit.failures,
            "errors": junit.errors,
            "skipped": junit.skipped,
            "exit_code": run.exit_code,
        },
        junit.problems,
        [run],
    )


# --- lint ------------------------------------------------------------------------


def parse_ruff(report_text: str, root: Path, tool: str = "ruff") -> list[dict[str, Any]]:
    """`ruff check` / `ruff format --check` JSON (same shape); paths made repo-relative."""
    issues = []
    for item in json.loads(report_text):
        file = Path(item.get("filename", ""))
        rel = (
            file.relative_to(root).as_posix()
            if file.is_absolute() and file.is_relative_to(root)
            else crap.normalize_path(str(file))
        )
        location = item.get("location") or {}
        issues.append(
            {
                "tool": tool,
                "file": rel,
                "line": location.get("row", 0),
                "column": location.get("column", 0),
                "code": item.get("code") or "",
                "message": item.get("message", ""),
            }
        )
    return sorted(issues, key=lambda i: (i["file"], i["line"], i["column"], i["code"]))


def parse_mypy(output: str) -> list[dict[str, Any]]:
    """mypy `--output json` prints one JSON object per line."""
    errors = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        item = json.loads(line)
        if item.get("severity") != "error":
            continue
        errors.append(
            {
                "tool": "mypy",
                "file": crap.normalize_path(item.get("file", "")),
                "line": item.get("line", 0),
                "column": item.get("column", 0),
                "code": item.get("code") or "",
                "message": item.get("message", ""),
            }
        )
    return sorted(errors, key=lambda e: (e["file"], e["line"], e["column"], e["code"]))


_CONTRACTS = re.compile(r"Contracts:\s*(\d+) kept,\s*(\d+) broken")
_BROKEN = re.compile(r"^(.*\S)\s+BROKEN\s*$", re.MULTILINE)


def parse_import_linter(output: str) -> tuple[int, int, list[str]] | None:
    """(kept, broken, broken contract names), or None if lint-imports didn't get that far."""
    match = _CONTRACTS.search(output)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), sorted(_BROKEN.findall(output))


# Comments that switch a check off for a line or a file. The rules forbid them all;
# `# pragma: no cover` already has no effect (pyproject.toml), but it's no less a bypass.
ESCAPE_HATCHES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Also matches the file-wide forms that ruff and flake8 accept.
    ("noqa", re.compile(r"\bnoqa\b", re.IGNORECASE)),
    ("type: ignore", re.compile(r"\btype:\s*ignore\b")),
    ("mypy inline config", re.compile(r"^#\s*mypy:")),  # e.g. `# mypy: ignore-errors`
    ("pragma", re.compile(r"\bpragma:")),
    ("fmt: off/skip", re.compile(r"\bfmt:\s*(off|skip)\b")),
)


def find_escape_hatches(layout: ProjectLayout) -> list[dict[str, Any]]:
    """Suppression comments in the code the lint check covers (comments only, read with
    `tokenize`, so a string that mentions `noqa` doesn't count). Sorted by file, line."""
    found: list[dict[str, Any]] = []
    for path in code_rules.python_files(layout):
        rel = path.relative_to(layout.root).as_posix()
        try:
            with path.open("rb") as handle:
                comments = [
                    (t.start[0], t.string)
                    for t in tokenize.tokenize(handle.readline)
                    if t.type == tokenize.COMMENT
                ]
        except (tokenize.TokenError, SyntaxError, UnicodeDecodeError):
            continue  # ruff reports a file it can't parse
        for line, text in comments:
            for kind, pattern in ESCAPE_HATCHES:
                if pattern.search(text):
                    found.append(
                        {
                            "tool": "escape-hatch",
                            "file": rel,
                            "line": line,
                            "code": kind,
                            "message": f"suppression comments aren't allowed: {text.strip()}",
                        }
                    )
                    break
    return found


def check_lint(ctx: Context) -> CheckResult:
    layout = ctx.layout
    if missing := _missing_package("lint", layout):
        return missing
    targets = [layout.package_dir]
    if layout.path(layout.tests_dir).is_dir():
        targets.append(layout.tests_dir)
    runs: list[CommandRun] = []
    findings: list[dict[str, Any]] = []
    problems: list[str] = []  # tools that didn't produce a usable result

    ruff_report = ctx.report("ruff.json")
    ruff_run = ctx.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--no-cache",
            "--config",
            layout.config_file,
            "--output-format",
            "json",
            f"--output-file={ruff_report}",
            *targets,
        ],
        "lint",
    )
    runs.append(ruff_run)
    ruff_issues: list[dict[str, Any]] = []
    if ruff_report.is_file() and not ruff_run.timed_out:
        ruff_issues = parse_ruff(ruff_report.read_text("utf-8"), layout.root)
        findings += ruff_issues
    else:
        problems.append(f"ruff {ruff_run.outcome()}")

    # `ruff format --check` has no --output-file; its JSON goes to stdout.
    format_run = ctx.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "format",
            "--check",
            "--no-cache",
            "--config",
            layout.config_file,
            "--output-format",
            "json",
            *targets,
        ],
        "lint",
    )
    runs.append(format_run)
    ctx.report("ruff-format.json").write_text(format_run.output, encoding="utf-8")
    unformatted: list[dict[str, Any]] = []
    try:
        unformatted = parse_ruff(format_run.output, layout.root, "ruff format")
    except json.JSONDecodeError:
        problems.append(f"ruff format {format_run.outcome()}")
        findings.append({"tool": "ruff format", "message": clip(format_run.output)})
    else:
        findings += unformatted

    mypy_run = ctx.run(
        # The tests too (strict, as the code they test); fixtures are excluded in pyproject.toml.
        [sys.executable, "-m", "mypy", "--no-incremental", "--output", "json", *targets],
        "lint",
    )
    runs.append(mypy_run)
    ctx.report("mypy.jsonl").write_text(mypy_run.output, encoding="utf-8")
    mypy_errors: list[dict[str, Any]] = []
    mypy_problem = ""
    if mypy_run.exit_code in (0, 1):
        mypy_errors = parse_mypy(mypy_run.output)
        findings += mypy_errors
        if mypy_run.exit_code == 1 and not mypy_errors:
            mypy_problem = "mypy failed without reporting errors"
    else:
        mypy_problem = f"mypy {mypy_run.outcome()}"
    if mypy_problem:
        problems.append(mypy_problem)
        findings.append({"tool": "mypy", "message": clip(mypy_run.output)})

    il_run = ctx.run(
        [proc.venv_tool("lint-imports"), "--no-cache"],
        "lint",
        env_extra={"PYTHONPATH": str(layout.path(layout.src_dir))},
    )
    runs.append(il_run)
    ctx.report("import-linter.txt").write_text(il_run.output, encoding="utf-8")
    contracts = parse_import_linter(il_run.output)
    kept = broken = 0
    if contracts is None:
        problems.append(f"import-linter {il_run.outcome()}")
        findings.append({"tool": "import-linter", "message": clip(il_run.output)})
    else:
        kept, broken, names = contracts
        findings += [{"tool": "import-linter", "contract": n, "status": "BROKEN"} for n in names]
        if broken:
            findings.append({"tool": "import-linter", "message": clip(il_run.output, 4000)})

    # Static rules on what the agents wrote (code_rules.py): no suppression comments,
    # no pytest hooks (they can rewrite results), and a pure core.
    hatches = find_escape_hatches(layout)
    hooks = code_rules.find_test_hooks(layout)
    core = code_rules.find_core_violations(layout)
    findings += hatches + hooks + core

    ok = (
        not problems
        and not ruff_issues
        and not unformatted
        and not mypy_errors
        and broken == 0
        and not hatches
        and not hooks
        and not core
    )
    tool_note = f"; tool problems: {'; '.join(problems)}" if problems else ""
    return CheckResult(
        "lint",
        ok,
        f"lint: ruff {len(ruff_issues)} issues, {len(unformatted)} unformatted, "
        f"mypy {len(mypy_errors)} errors, "
        f"import-linter {kept} kept / {broken} broken, "
        f"{len(hatches)} suppression comments, {len(hooks)} pytest hooks, "
        f"{len(core)} core-rule breaches{tool_note} -> {verdict(ok)}",
        {
            "ruff_issues": len(ruff_issues),
            "unformatted": len(unformatted),
            "mypy_errors": len(mypy_errors),
            "contracts_kept": kept,
            "contracts_broken": broken,
            "escape_hatches": len(hatches),
            "test_hooks": len(hooks),
            "core_violations": len(core),
            "tool_problems": problems,
        },
        findings,
        runs,
    )


# --- crap ------------------------------------------------------------------------


def check_crap(ctx: Context) -> CheckResult:
    layout = ctx.layout
    if missing := _missing_package("crap", layout):
        return missing
    runs: list[CommandRun] = []

    coverage: dict[str, Any] | None = None
    if layout.existing_unit_test_dirs():
        cov_run, coverage = _run_coverage(ctx, "crap")
        runs.append(cov_run)
        if broken := _broken_tool("crap", cov_run, "pytest --cov"):
            return broken

    radon_run = ctx.run([sys.executable, "-m", "radon", "cc", "-j", layout.package_dir], "crap")
    runs.append(radon_run)
    if broken := _broken_tool("crap", radon_run, "radon"):
        return broken
    try:
        radon = json.loads(radon_run.output)
    except json.JSONDecodeError:
        return CheckResult(
            "crap",
            False,
            f"crap: radon output isn't JSON ({radon_run.outcome()}) -> FAIL",
            {"tool_failed": "radon"},
            [{"tool": "radon", "message": clip(radon_run.output)}],
            runs,
        )

    scores = crap.score(radon, coverage)
    errors = crap.radon_errors(radon)
    full = crap.report(scores, cfg.CRAP_MAX, coverage_data=coverage is not None, errors=errors)
    report_path = ctx.report("crap-report.json")
    report_path.write_text(json.dumps(full, indent=2, sort_keys=True), encoding="utf-8")
    summary = full["summary"]

    # The agent gets the offenders only, worst first; everything else is in the report file.
    over = [s for s in crap.worst_first(scores) if s.crap > cfg.CRAP_MAX]
    findings = [_crap_finding(crap.function_entry(s, cfg.CRAP_MAX)) for s in over]
    findings += [
        {"file": f, "message": f"radon couldn't analyse it: {e}"} for f, e in sorted(errors.items())
    ]
    max_crap = summary["maxCrap"]["value"] if summary["maxCrap"] else 0.0
    ok = not over and not errors
    coverage_note = "" if coverage is not None else " (no coverage data: no unit tests ran)"
    return CheckResult(
        "crap",
        ok,
        f"crap: {len(scores)} functions, max CRAP {max_crap:.2f} vs crap_max {cfg.CRAP_MAX:g}, "
        f"{len(over)} over, CRAP load {summary['crapLoad']:g}{coverage_note} -> {verdict(ok)}",
        {
            "functions": len(scores),
            "max_crap": max_crap,
            "crap_max": cfg.CRAP_MAX,
            "over_threshold": len(over),
            "crap_load": summary["crapLoad"],
            "average_crap": summary["averageCrap"],
            "median_crap": summary["medianCrap"],
            "distribution": summary["distribution"],
            "coverage_data": coverage is not None,
            "radon_errors": len(errors),
            "report": _display_path(report_path, ctx.layout.root),
        },
        findings,
        runs,
    )


def _crap_finding(entry: dict[str, Any]) -> dict[str, Any]:
    """One offender, flattened for an agent's input: where, why, and what would pass."""
    identity = entry["identity"]
    return {
        "file": identity["filePath"],
        "name": identity["qualifiedName"],
        "line": identity["span"]["startLine"],
        "end_line": identity["span"]["endLine"],
        "complexity": entry["cyclomaticComplexity"],
        "coverage_percent": entry["coveragePercent"],
        "crap": entry["crap"]["value"],
        "risk_level": entry["crap"]["riskLevel"],
        "crap_max": entry["threshold"],
        "uncovered_lines": entry["uncovered"]["lines"],
        "uncovered_branches": entry["uncovered"]["branches"],
        "to_pass": entry["toPass"],
    }


def _display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _run_coverage(ctx: Context, check: str) -> tuple[CommandRun, dict[str, Any] | None]:
    """pytest with line + branch coverage over the unit-test folders; the JSON report or
    None. Run once per context: the crap and coverage checks share it."""
    if ctx.coverage_run is not None:
        return ctx.coverage_run
    report = ctx.report("coverage.json")
    run = ctx.run(
        [
            *_pytest(ctx.layout),
            "--cov",
            "--cov-branch",
            f"--cov-report=json:{report}",
            "--cov-report=",
            *ctx.layout.existing_unit_test_dirs(),
        ],
        check,
    )
    data = json.loads(report.read_text("utf-8")) if report.is_file() else None
    ctx.coverage_run = (run, data)
    return run, data


# --- coverage --------------------------------------------------------------------


def check_coverage(ctx: Context) -> CheckResult:
    """Line + branch coverage of the whole package by the unit tests, against `coverage_min`.

    Files no test imports still count (coverage `source` is the package), and
    `# pragma: no cover` / `no branch` have no effect (pyproject.toml).
    """
    layout = ctx.layout
    if missing := _missing_package("coverage", layout):
        return missing
    minimum = cfg.COVERAGE_MIN_PERCENT
    dirs = layout.existing_unit_test_dirs()
    if not dirs:
        return CheckResult(
            "coverage",
            False,
            f"coverage: 0% vs coverage_min {minimum:g}% "
            f"(none of {', '.join(layout.unit_test_dirs)} exist yet) -> FAIL",
            {"coverage_min": minimum, "coverage_data": False},
        )
    run, data = _run_coverage(ctx, "coverage")
    if broken := _broken_tool("coverage", run, "pytest --cov"):
        return broken
    if data is None:
        return CheckResult(
            "coverage",
            False,
            f"coverage: pytest --cov wrote no report ({run.outcome()}) -> FAIL",
            {"coverage_min": minimum, "coverage_data": False},
            [{"tool": "pytest --cov", "message": clip(run.output)}],
            [run],
        )

    totals = data.get("totals", {})
    missing_lines = int(totals.get("missing_lines", 0))
    missing_branches = int(totals.get("missing_branches", 0))
    percent = float(totals.get("percent_covered", 0.0))
    complete = missing_lines == 0 and missing_branches == 0
    ok = complete if minimum >= 100 else percent >= minimum  # no float edge at 100%
    findings = _coverage_findings(data) if not ok else []
    return CheckResult(
        "coverage",
        ok,
        f"coverage: {percent:.2f}% vs coverage_min {minimum:g}% "
        f"({missing_lines} lines, {missing_branches} branches not covered, "
        f"{len(findings)} files) -> {verdict(ok)}",
        {
            "percent_covered": round(percent, 2),
            "coverage_min": minimum,
            "statements": int(totals.get("num_statements", 0)),
            "missing_lines": missing_lines,
            "branches": int(totals.get("num_branches", 0)),
            "missing_branches": missing_branches,
            "files_incomplete": len(findings),
            "coverage_data": True,
            "report": _display_path(ctx.report_dir / "coverage.json", layout.root),
        },
        findings,
        [run],
    )


def _coverage_findings(data: dict[str, Any]) -> list[dict[str, Any]]:
    """One finding per file that isn't fully covered, sorted by path."""
    findings: list[dict[str, Any]] = []
    for file, info in sorted((crap.normalize_path(f), i) for f, i in data.get("files", {}).items()):
        lines = tuple(sorted(int(n) for n in info.get("missing_lines", [])))
        arcs = tuple(sorted((int(a), int(b)) for a, b in info.get("missing_branches", [])))
        if not lines and not arcs:
            continue
        findings.append(
            {
                "file": file,
                "percent_covered": round(
                    float(info.get("summary", {}).get("percent_covered", 0)), 2
                ),
                "missing_lines": crap.line_ranges(lines),
                "missing_branches": crap.branch_labels(arcs),
            }
        )
    return findings


# --- mutation ------------------------------------------------------------------


def module_for(path: str, layout: ProjectLayout) -> str:
    """`src/coder_frog/a/b.py` -> `coder_frog.a.b` (`__init__.py` -> its package)."""
    rel = path[len(layout.src_dir) + 1 : -len(".py")]
    module = rel.replace("/", ".")
    return module.removesuffix(".__init__")


def changed_source_files(layout: ProjectLayout, base: str) -> list[str]:
    """Python files under the package that differ from `base` (working tree included)."""
    root, pkg = layout.root, layout.package_dir
    diff = workspace.git(root, "diff", "--name-only", "-z", base, "--", pkg)
    if diff.returncode != 0:
        raise UsageError(f"git diff against {base!r} failed: {diff.stderr.strip()}")
    untracked = workspace.git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", pkg)
    paths = {p for p in (diff.stdout + untracked.stdout).split("\0") if p}
    return sorted(p for p in paths if p.endswith(".py") and (root / p).is_file())


_RESULT_LINE = re.compile(r"^\s+(\S+): (.+?)\s*$")


def parse_mutmut_results(output: str) -> dict[str, str]:
    """{mutant name: status} from `mutmut results --all True`."""
    statuses: dict[str, str] = {}
    for line in output.splitlines():
        match = _RESULT_LINE.match(line)
        if match and match.group(2) in MUTMUT_STATUSES:
            statuses[match.group(1)] = match.group(2)
    return dict(sorted(statuses.items()))


def wsl_path(path: Path) -> str:
    resolved = str(path.resolve())
    drive, rest = resolved.split(":", 1)
    return f"/mnt/{drive.lower()}{rest.replace(chr(92), '/')}"


def _wsl_mutmut() -> str:
    """`mutmut` inside WSL with a pinned, explicit environment (a shell fragment)."""
    venv = f"$HOME/{cfg.WSL_VENV}"
    return (
        f'env -i HOME="$HOME" PATH="{venv}/bin:/usr/bin:/bin" PYTHONHASHSEED=0 '
        f'PYTHONUTF8=1 TZ=UTC LC_ALL=C.UTF-8 LANG=C.UTF-8 NO_COLOR=1 "{venv}/bin/mutmut"'
    )


def _wsl_script() -> str:
    return f'exec {_wsl_mutmut()} "$@"'


SHOW_MARKER = "=====frog-dev mutant: "
SHOW_BATCH = 200  # mutant names per call, well under Windows' command-line limit


def _wsl_argv(ctx: Context, script: str, *args: str) -> list[str]:
    return [
        "wsl.exe",
        "-d",
        cfg.WSL_DISTRO,
        "--cd",
        wsl_path(ctx.layout.root),
        "--exec",
        "bash",
        "-c",
        script,
        "mutmut",
        *args,
    ]


def _show_all(
    ctx: Context, prefix: list[str], names: list[str]
) -> tuple[list[CommandRun], dict[str, str]]:
    """`mutmut show` for every name: one call per batch in WSL, one per mutant natively."""
    runs: list[CommandRun] = []
    diffs: dict[str, str] = {}
    if proc.IS_WINDOWS:
        script = (
            f'for n in "$@"; do printf "%s%s\\n" "{SHOW_MARKER}" "$n"; '
            f'{_wsl_mutmut()} show "$n" 2>&1; done'
        )
        for start in range(0, len(names), SHOW_BATCH):
            run = ctx.run(
                _wsl_argv(ctx, script, *names[start : start + SHOW_BATCH]), "mutation-results"
            )
            runs.append(run)
            diffs.update(mutation_report.split_shows(run.output, SHOW_MARKER))
    else:
        for name in names:
            run = ctx.run([*prefix, "show", name], "mutation-results")
            runs.append(run)
            diffs[name] = run.output.strip()
    return runs, {n: clip(d, 3000) for n, d in diffs.items()}


def _mutmut_command(ctx: Context) -> tuple[list[str], list[CommandRun], str | None]:
    """(argv prefix for `mutmut`, commands run to check it, problem or None)."""
    if not proc.IS_WINDOWS:
        return [sys.executable, "-m", "mutmut"], [], None
    lock = REPO_ROOT / "poetry.lock"
    expected = hashlib.sha256(lock.read_bytes()).hexdigest()
    stamp = f'"$HOME/{cfg.WSL_VENV}/{cfg.WSL_LOCK_STAMP}"'
    check = ctx.run(
        ["wsl.exe", "-d", cfg.WSL_DISTRO, "--exec", "sh", "-c", f"cat {stamp}"], "mutation-results"
    )
    if check.output.strip() != expected:
        return (
            [],
            [check],
            (
                "the WSL virtualenv is missing or doesn't match poetry.lock; run "
                f'wsl.exe -d {cfg.WSL_DISTRO} --cd "{wsl_path(REPO_ROOT)}" '
                "--exec bash scripts/wsl_setup.sh"
            ),
        )
    return _wsl_argv(ctx, _wsl_script()), [check], None


def mutation_environment_problem(ctx: Context) -> str | None:
    """Why mutmut can't run here (e.g. the WSL virtualenv is out of date), or None."""
    _, _, problem = _mutmut_command(ctx)
    return problem


def _mutation_scope(ctx: Context) -> tuple[str, list[str], list[str]]:
    """(scope description, mutant patterns to run, source files in scope)."""
    names = list(ctx.options.mutant_names)
    if names:
        return f"targeted, {len(names)} mutant(s)", names, []
    if ctx.options.mutation_scope == "changed":
        if not ctx.options.base:
            raise UsageError("--mutation-scope changed needs --base <commit>")
        files = changed_source_files(ctx.layout, ctx.options.base)
        patterns = [f"{module_for(f, ctx.layout)}.x*" for f in files]
        return f"changed since {ctx.options.base[:12]}, {len(files)} file(s)", patterns, files
    return "full", [], []


def check_mutation(ctx: Context) -> CheckResult:
    layout = ctx.layout
    if missing := _missing_package("mutation", layout):
        return missing
    scope, patterns, files = _mutation_scope(ctx)
    if ctx.options.mutation_scope == "changed" and not ctx.options.mutant_names and not files:
        return CheckResult(
            "mutation",
            True,
            f"mutation (scope: {scope}): no source files changed -> nothing to mutate",
            {"scope": scope, "files": 0, "mutants": 0, "nothing_in_scope": True},
        )
    prefix, runs, problem = _mutmut_command(ctx)
    if problem:
        return CheckResult(
            "mutation", False, f"mutation: {problem} -> FAIL", {"scope": scope}, [], runs
        )

    mutmut_run = ctx.run([*prefix, "run", *patterns], "mutation")
    runs.append(mutmut_run)
    if broken := _broken_tool("mutation", mutmut_run, "mutmut run"):
        return CheckResult(
            broken.name, False, broken.summary, broken.figures, broken.findings, runs
        )
    results_run = ctx.run([*prefix, "results", "--all", "True"], "mutation-results")
    runs.append(results_run)
    ctx.report("mutation-results.txt").write_text(results_run.output, encoding="utf-8")
    statuses = parse_mutmut_results(results_run.output)
    in_scope = {
        name: status
        for name, status in statuses.items()
        if not patterns or any(fnmatch.fnmatchcase(name, p) for p in patterns)
    }
    survivors = [n for n, s in in_scope.items() if s in mutation_report.SURVIVED]
    unresolved = [n for n, s in in_scope.items() if s in mutation_report.UNRESOLVED]
    open_names = sorted(survivors + unresolved, key=mutation_report.natural_key)
    show_runs, diffs = _show_all(ctx, prefix, open_names) if open_names else ([], {})
    runs += show_runs

    mutants_dir = layout.root / "mutants"
    full = mutation_report.report(
        in_scope,
        scope=scope,
        survivors_max=cfg.MUTATION_SURVIVORS_MAX,
        locations=mutation_report.read_locations(mutants_dir),
        tests_by_function=mutation_report.read_tests_by_function(mutants_dir),
        diffs=diffs,
    )
    report_path = ctx.report("mutation-report.json")
    report_path.write_text(json.dumps(full, indent=2, sort_keys=True), encoding="utf-8")
    summary = full["summary"]
    findings = mutation_report.findings(full)

    total = len(in_scope)
    # No mutants at all over the whole package passes, as with `changed` scope, if
    # mutmut did look at the code (it copies the package into mutants/): code with
    # nothing to mutate isn't the Hardener's to fix. A targeted run must match.
    # mutmut then exits 1, saying no test covers any mutant (there are none).
    nothing_to_mutate = (
        total == 0
        and not ctx.options.mutant_names
        and (mutants_dir / layout.package_dir).is_dir()
        and (mutmut_run.exit_code == 0 or NO_MUTANTS_MESSAGE in mutmut_run.output)
    )
    ok = (
        (mutmut_run.exit_code == 0 or nothing_to_mutate)
        and results_run.exit_code == 0
        and (total >= 1 or nothing_to_mutate)
        and len(survivors) <= cfg.MUTATION_SURVIVORS_MAX
        and not unresolved
    )
    notes = []
    if mutmut_run.exit_code != 0 and not nothing_to_mutate:
        notes.append(f"mutmut run exit {mutmut_run.exit_code}")
        findings.append({"tool": "mutmut", "message": clip(mutmut_run.output, 4000)})
    if total == 0:
        notes.append("nothing to mutate" if nothing_to_mutate else "no mutants in scope")
    note = f" ({'; '.join(notes)})" if notes else ""
    return CheckResult(
        "mutation",
        ok,
        f"mutation (scope: {scope}): {total} mutants, {summary['killed']} killed, "
        f"{len(survivors)} surviving (max {cfg.MUTATION_SURVIVORS_MAX}), "
        f"{len(unresolved)} unresolved, score {summary['mutationScorePercent']:g}%{note} "
        f"-> {verdict(ok)}",
        {
            "scope": scope,
            "files": files,
            "mutants": total,
            "killed": summary["killed"],
            "surviving": len(survivors),
            "survivors_max": cfg.MUTATION_SURVIVORS_MAX,
            "unresolved": len(unresolved),
            "by_status": summary["byStatus"],
            "mutation_score": summary["mutationScorePercent"],
            "functions_with_open_mutants": summary["functionsWithOpenMutants"],
            "nothing_to_mutate": nothing_to_mutate,
            "report": _display_path(report_path, layout.root),
        },
        findings,
        runs,
    )


# --- bdd -------------------------------------------------------------------------


def _bdd_paths(layout: ProjectLayout) -> bdd_report.Paths:
    """Repo-relative paths in tracebacks; the interpreter's folders shown as placeholders."""
    hidden = [(str(Path(sys.prefix)), "<venv>"), (str(Path(sys.base_prefix)), "<python>")]
    return bdd_report.Paths(layout.root, tuple(sorted(hidden, key=lambda h: -len(h[0]))))


def check_bdd(ctx: Context) -> CheckResult:
    layout = ctx.layout
    features_root = layout.path(layout.features_dir)
    features = sorted(features_root.rglob("*.feature")) if features_root.is_dir() else []
    selected = _selected_features(ctx, features)
    ignored = frozenset(
        p.relative_to(features_root).as_posix() for p in features if p not in selected
    )
    features = selected
    if not features:
        return CheckResult(
            "bdd",
            False,
            f"bdd: no .feature files in {layout.features_dir} -> FAIL",
            {"scenarios": 0},
        )
    expected: list[tuple[str, str, int]] = []
    for path in features:
        key = path.relative_to(features_root).as_posix()
        seen: set[str] = set()
        for name, line in bdd_report.expected_scenarios(path.read_text("utf-8")):
            if name not in seen:  # a duplicated name is one scenario to pytest-bdd
                seen.add(name)
                expected.append((key, name, line))
    expected.sort()
    paths = _bdd_paths(layout)

    if not layout.path(layout.acceptance_dir).is_dir():
        full = bdd_report.report(
            expected, {}, [], features_dir=layout.features_dir, paths=paths, exit_code=None
        )
        report_path = ctx.report("bdd-report.json")
        report_path.write_text(json.dumps(full, indent=2, sort_keys=True), encoding="utf-8")
        return CheckResult(
            "bdd",
            False,
            f"bdd: 0/{len(expected)} scenarios bound "
            f"({layout.acceptance_dir} doesn't exist yet) -> FAIL",
            {
                "scenarios": len(expected),
                "passed": 0,
                "failing": 0,
                "unbound": len(expected),
                "report": _display_path(report_path, layout.root),
            },
            bdd_report.findings(full),
        )

    junit_report = ctx.report("bdd.xml")
    cucumber_report = ctx.report("bdd-cucumber.json")
    report_path = ctx.report("bdd-report.json")
    # End-to-end tests run with the acceptance tests: they're QA's too, and a failure
    # outside any scenario counts as one of QA's own problems (bdd_report).
    test_dirs = [layout.acceptance_dir]
    if layout.path(layout.e2e_dir).is_dir():
        test_dirs.append(layout.e2e_dir)
    run = ctx.run(
        [
            *_pytest(layout),
            f"--junitxml={junit_report}",
            f"--cucumberjson={cucumber_report}",
            *test_dirs,
        ],
        "bdd",
    )
    if broken := _broken_tool("bdd", run, "pytest"):
        return broken
    if not junit_report.is_file() or not cucumber_report.is_file():
        return CheckResult(
            "bdd",
            False,
            f"bdd: pytest wrote no report ({run.outcome()}) -> FAIL",
            {"exit_code": run.exit_code},
            [{"tool": "pytest", "message": clip(paths.clean(run.output), 4000)}],
            [run],
        )
    full = bdd_report.report(
        expected,
        bdd_report.parse_cucumber(cucumber_report.read_text("utf-8"), layout.features_dir),
        bdd_report.junit_cases(junit_report.read_text("utf-8")),
        features_dir=layout.features_dir,
        paths=paths,
        exit_code=run.exit_code,
        ignored_features=ignored,
    )
    runs = [run]
    if full["summary"]["passed"]:
        hidden_run, hidden_passed = _run_bdd_without_product(ctx, test_dirs)
        runs.append(hidden_run)
        full = bdd_report.mark_passing_without_product(full, hidden_passed)
    report_path.write_text(json.dumps(full, indent=2, sort_keys=True), encoding="utf-8")
    summary = full["summary"]
    # Narrowed to some features, pytest exits 1 for the others' failing tests; the
    # counts below then say whether any failure is in the run's own features.
    exit_ok = run.exit_code == 0 or (bool(ignored) and run.exit_code == 1)
    ok = (
        exit_ok
        and summary["passed"] >= 1
        and summary["failing"] == 0
        and summary["unbound"] == 0
        and summary["otherProblems"] == 0
        and summary["junitFailures"] == 0
        and summary["junitErrors"] == 0
    )
    other = f", {summary['otherProblems']} other problems" if summary["otherProblems"] else ""
    if ignored:
        other += f" (only {len(features)} of {len(features) + len(ignored)} feature files)"
    return CheckResult(
        "bdd",
        ok,
        f"bdd: {summary['passed']}/{summary['scenarios']} scenarios passed, "
        f"{summary['failing']} failing, {summary['unbound']} not bound to a test{other} "
        f"-> {verdict(ok)}",
        {
            "scenarios": summary["scenarios"],
            "passed": summary["passed"],
            "failing": summary["failing"],
            "unbound": summary["unbound"],
            "other_problems": summary["otherProblems"],
            "junit_failures": summary["junitFailures"],
            "junit_errors": summary["junitErrors"],
            "passes_without_product": summary.get("passesWithoutProduct", 0),
            "features_not_checked": sorted(ignored),
            "exit_code": run.exit_code,
            "report": _display_path(report_path, layout.root),
        },
        bdd_report.findings(full),
        runs,
    )


def _selected_features(ctx: Context, features: list[Path]) -> list[Path]:
    """The run's feature files among `features` (all of them when it names none)."""
    if ctx.options.features is None:
        return features
    known = {p.resolve(): p for p in features}
    wanted = {ctx.layout.path(f).resolve(): f for f in ctx.options.features}
    if outside := sorted(f for r, f in wanted.items() if r not in known):
        raise UsageError(
            f"feature file(s) not under {ctx.layout.features_dir}: {', '.join(outside)}"
        )
    return [p for p in features if p.resolve() in wanted]


def _run_bdd_without_product(
    ctx: Context, test_dirs: list[str]
) -> tuple[CommandRun, set[tuple[str, str]]]:
    """The acceptance tests again, with the product hidden: a stub package of the same
    name comes first on the path, in this process (pytest's `pythonpath`) and in any it
    starts (`PYTHONPATH`), and importing it fails. A scenario that still passes never
    reaches the product. (scenario keys that passed, the command run)"""
    layout = ctx.layout
    stub = ctx.report_dir / "hidden-product"
    package = stub / layout.package
    package.mkdir(parents=True, exist_ok=True)
    message = f"{layout.package} is hidden for this run (frog-dev gate)"
    (package / "__init__.py").write_text(
        f"raise ImportError({message!r})\n",
        encoding="utf-8",
    )
    cucumber = ctx.report("bdd-hidden-cucumber.json")
    run = ctx.run(
        [
            *_pytest(layout),
            "-o",
            # Relative to the rootdir: pytest splits this option on whitespace, and the
            # repository's own path may contain spaces.
            f"pythonpath={_display_path(stub, layout.root)}",
            f"--cucumberjson={cucumber}",
            *test_dirs,
        ],
        "bdd",
        env_extra={"PYTHONPATH": str(stub)},
    )
    if run.timed_out or not cucumber.is_file():
        return run, set()
    try:
        runs = bdd_report.parse_cucumber(cucumber.read_text("utf-8"), layout.features_dir)
    except ValueError:
        return run, set()
    return run, bdd_report.passed_scenarios(runs)


# --- Dispatch --------------------------------------------------------------------

_CHECK_FUNCTIONS: dict[str, Callable[[Context], CheckResult]] = {
    "unit": check_unit,
    "lint": check_lint,
    "crap": check_crap,
    "coverage": check_coverage,
    "mutation": check_mutation,
    "bdd": check_bdd,
}


def run_check(name: str, ctx: Context) -> CheckResult:
    """One check. If the check itself breaks (a malformed report, an unexpected tool
    output), that's a failed check with the error as its finding, never a crash that
    skips the rest of the gate. Usage errors still raise."""
    try:
        return _CHECK_FUNCTIONS[name](ctx)
    except UsageError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported as the check's result
        return CheckResult(
            name,
            False,
            f"{name}: the check itself failed ({type(exc).__name__}: {clip(str(exc), 200)}) "
            "-> FAIL",
            {"check_error": type(exc).__name__},
            [{"tool": "gates", "message": clip(traceback.format_exc(), 4000)}],
        )


def run_stage(stage: str, ctx: Context) -> GateResult:
    """Every check of the stage, in a fixed order. All run, even after a failure,
    so the next agent gets every fact."""
    return GateResult(stage, [run_check(name, ctx) for name in STAGE_CHECKS[stage]])


# --- Command line ----------------------------------------------------------------


def _format_finding(finding: dict[str, Any]) -> str:
    parts = []
    for key in ("tool", "file", "line", "feature", "scenario", "test", "mutant", "name", "code"):
        if key in finding and finding[key] not in ("", None):
            parts.append(f"{finding[key]}")
    for key in ("status", "crap", "message"):
        if key in finding and finding[key] not in ("", None):
            parts.append(f"{key}={str(finding[key]).splitlines()[0][:160]}")
    return " | ".join(parts)


def _print_check(result: CheckResult, limit: int = 25) -> None:
    print(result.summary)
    for finding in result.findings[:limit]:
        print(f"  - {_format_finding(finding)}")
    if len(result.findings) > limit:
        print(f"  … and {len(result.findings) - limit} more (full list with --json)")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="gates.py", description=__doc__.splitlines()[0])
    parser.add_argument("name", choices=[*CHECKS, *STAGE_CHECKS])
    parser.add_argument("mutants", nargs="*", help="mutant names to run (mutation only)")
    parser.add_argument("--mutation-scope", choices=["full", "changed"], default="full")
    parser.add_argument("--base", help="commit to compare against for --mutation-scope changed")
    parser.add_argument("--report-dir", default=cfg.SCRATCH_REPORT_DIR)
    parser.add_argument("--json", dest="json_out", help="write the full result as JSON here")
    parser.add_argument("--quiet", action="store_true", help="don't stream command output")
    args = parser.parse_args(argv)
    if args.mutants and args.name != "mutation":
        parser.error("mutant names are only accepted by 'mutation'")

    layout = ProjectLayout()
    ctx = Context(
        layout=layout,
        report_dir=layout.root / args.report_dir,
        options=Options(args.mutation_scope, args.base, tuple(args.mutants)),
        on_line=None if args.quiet else (lambda line: print(f"    | {line}", flush=True)),
        on_event=lambda line: print(line, flush=True),
    )
    try:
        if args.name in CHECKS:
            check = run_check(args.name, ctx)
            print()
            _print_check(check)
            passed, payload = check.passed, check.to_dict()
        else:
            gate = run_stage(args.name, ctx)
            print(f"\n{args.name} gate: {verdict(gate.passed)}")
            for check in gate.checks:
                _print_check(check)
            passed, payload = gate.passed, gate.to_dict()
    except UsageError as exc:
        parser.error(str(exc))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(payload, indent=2, sort_keys=True), "utf-8")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
