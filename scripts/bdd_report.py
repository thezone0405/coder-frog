"""The BDD report for the QA agent (CLAUDE.md §2.3, scripts/CLAUDE.md §8.2).

Joins three sources into one record per scenario:

* the `.feature` files: every scenario that must exist, with its line;
* pytest-bdd's cucumber JSON: which test ran it, each step and its status;
* pytest's JUnit XML: the short failure message and the full traceback.

Tracebacks are trimmed to the frames in the project's own code (pytest's and
other libraries' frames are dropped) and paths are made repo-relative, so the
agent sees the assertion that failed and where, not pytest internals.

Pure functions; standard library only.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

UNBOUND = "not bound to a test"
NOT_IN_FEATURES = "not in the feature files"
PASSES_WITHOUT_PRODUCT = "passes with the product hidden"
TRACEBACK_MAX = 4000

_SCENARIO = re.compile(r"^\s*(?:Scenario Outline|Scenario Template|Scenario|Example):\s*(.*?)\s*$")
_FRAME_SEPARATOR = re.compile(r"^(?:_ )+_\s*$")
_LOCATION = re.compile(r"^(?P<path>.+?):(?P<line>\d+):(?: (?P<what>.*))?$")


def normalize_path(path: str) -> str:
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def expected_scenarios(feature_text: str) -> list[tuple[str, int]]:
    """(scenario name, line) declared in a feature file (`Examples:` tables don't count)."""
    return [
        (m.group(1), number)
        for number, line in enumerate(feature_text.splitlines(), start=1)
        if (m := _SCENARIO.match(line))
    ]


def feature_key(uri: str, features_dir: str) -> str:
    """Feature path relative to `features_dir`.

    pytest-bdd writes the uri relative to the *parent* of bdd_features_base_dir
    (`specs/features/x.feature` is reported as `features/x.feature`); the full
    form is accepted too.
    """
    uri = normalize_path(uri)
    full = features_dir.rstrip("/")
    for prefix in (full + "/", full.rsplit("/", 1)[-1] + "/"):
        if uri.startswith(prefix):
            return uri[len(prefix) :]
    return uri


@dataclass(frozen=True)
class Step:
    keyword: str
    text: str
    line: int
    status: str

    def label(self) -> str:
        return f"{self.keyword} {self.text} (line {self.line})"


@dataclass(frozen=True)
class Run:
    """One execution of a scenario (an outline runs once per example row)."""

    test_name: str  # the test function pytest-bdd generated or bound, e.g. test_negative
    steps: tuple[Step, ...]
    error_message: str = ""

    @property
    def status(self) -> str:
        return next((s.status for s in self.steps if s.status != "passed"), "passed")

    @property
    def failed_step(self) -> Step | None:
        return next((s for s in self.steps if s.status != "passed"), None)


def parse_cucumber(report_text: str, features_dir: str) -> dict[tuple[str, str], list[Run]]:
    """{(feature path relative to features_dir, scenario name): runs}."""
    runs: dict[tuple[str, str], list[Run]] = {}
    for feature in json.loads(report_text):
        key = feature_key(feature.get("uri", ""), features_dir)
        for element in feature.get("elements", []):
            if element.get("type", "scenario") != "scenario":
                continue
            steps: list[Step] = []
            error = ""
            for st in element.get("steps", []):
                result = st.get("result") or {}
                status = result.get("status", "undefined")
                steps.append(
                    Step(
                        st.get("keyword", "").strip(),
                        st.get("name", ""),
                        int(st.get("line", 0)),
                        status,
                    )
                )
                if status != "passed" and not error:
                    error = result.get("error_message", "")
            run = Run(str(element.get("id", "")), tuple(steps), error)
            runs.setdefault((key, element.get("name", "")), []).append(run)
    return dict(sorted(runs.items()))


@dataclass(frozen=True)
class JUnitCase:
    classname: str
    name: str
    kind: str | None  # "failure" | "error" | None (passed or skipped)
    message: str = ""
    text: str = ""

    @property
    def test_id(self) -> str:
        """`tests.acceptance.test_x` + `test_y` -> `tests/acceptance/test_x.py::test_y`."""
        module = self.classname.replace(".", "/")
        return f"{module}.py::{self.name}" if module else self.name


def junit_cases(xml_text: str) -> list[JUnitCase]:
    root = ET.fromstring(xml_text)
    cases = []
    for case in root.iter("testcase"):
        kind, message, text = None, "", ""
        for candidate in ("failure", "error"):
            element = case.find(candidate)
            if element is not None:
                kind, message, text = candidate, element.get("message") or "", element.text or ""
                break
        cases.append(
            JUnitCase(case.get("classname", ""), case.get("name", ""), kind, message, text)
        )
    return sorted(cases, key=lambda c: (c.classname, c.name))


@dataclass(frozen=True)
class Paths:
    """How to turn this machine's paths into repo-relative ones."""

    root: Path
    hidden: tuple[tuple[str, str], ...] = field(default=())  # (prefix, replacement)

    def is_project_file(self, path: str) -> bool:
        rel = self.relative(path)
        if rel is None:
            return False
        parts = rel.split("/")
        return not (parts[0].startswith(".venv") or "site-packages" in parts)

    def relative(self, path: str) -> str | None:
        """Repo-relative path, or None for a path outside the repo."""
        posix = normalize_path(path)
        root = normalize_path(str(self.root.resolve())).rstrip("/")
        windows = PureWindowsPath(path).is_absolute()
        if posix.lower().startswith(root.lower() + "/"):
            return posix[len(root) + 1 :]
        if windows or posix.startswith("/"):
            return None
        return posix

    def clean(self, text: str) -> str:
        root = str(self.root.resolve())
        for prefix in (root + "\\", root + "/", normalize_path(root) + "/"):
            text = text.replace(prefix, "")
        for prefix, replacement in self.hidden:
            text = text.replace(prefix, replacement)
        return text


def trim_traceback(text: str, paths: Paths) -> tuple[str | None, str]:
    """(location of the failure in project code, the project's frames only).

    pytest's long traceback is a list of frames separated by `_ _ _` lines,
    each ending with `path:line: …`. Frames outside the project (pytest,
    pytest-bdd, the standard library) are dropped. If none is left, the last
    frame is kept, so the agent always sees where it failed.
    """
    frames: list[list[str]] = [[]]
    for line in text.splitlines():
        if _FRAME_SEPARATOR.match(line):
            frames.append([])
        else:
            frames[-1].append(line)

    def location(frame: list[str]) -> tuple[str, int] | None:
        for line in reversed(frame):
            if match := _LOCATION.match(line.strip()):
                return match.group("path"), int(match.group("line"))
        return None

    kept: list[tuple[list[str], tuple[str, int] | None]] = []
    for frame in frames:
        where = location(frame)
        if where is not None and paths.is_project_file(where[0]):
            kept.append((frame, where))
    if not kept and frames and any(line.strip() for line in frames[-1]):
        kept = [(frames[-1], location(frames[-1]))]

    last = kept[-1][1] if kept else None
    where_text = None
    if last is not None:
        rel = paths.relative(last[0])
        where_text = f"{rel if rel is not None else paths.clean(last[0])}:{last[1]}"
    body = "\n_ _ _\n".join("\n".join(frame).strip("\n") for frame, _ in kept)
    body = paths.clean(body).strip()
    if len(body) > TRACEBACK_MAX:
        body = "…(earlier lines clipped)\n" + body[-TRACEBACK_MAX:]
    return where_text, body


def short_error(case: JUnitCase | None, fallback_text: str) -> str:
    """The one-line-ish failure: JUnit's message, else the `E   ` lines of the traceback."""
    if case is not None and case.message.strip():
        return case.message.strip()
    lines = [line[1:].strip() for line in fallback_text.splitlines() if line.startswith("E ")]
    if lines:
        return "\n".join(lines)
    tail = fallback_text.strip().splitlines()
    return tail[-1] if tail else ""


def _case_for(run: Run, cases: list[JUnitCase]) -> JUnitCase | None:
    exact = [c for c in cases if c.name == run.test_name]
    if exact:
        return exact[0]
    base = run.test_name.split("[", 1)[0]
    loose = [c for c in cases if c.name.split("[", 1)[0] == base]
    return loose[0] if len(loose) == 1 else None


def _run_entry(run: Run, cases: list[JUnitCase], paths: Paths) -> dict[str, Any]:
    case = _case_for(run, cases)
    entry: dict[str, Any] = {
        "test": case.test_id if case is not None else run.test_name,
        "status": run.status,
        "steps": [
            {"keyword": s.keyword, "text": s.text, "line": s.line, "status": s.status}
            for s in run.steps
        ],
    }
    failed = run.failed_step
    if failed is not None or (case is not None and case.kind):
        text = case.text if case is not None and case.text else run.error_message
        where, frames = trim_traceback(text, paths)
        entry["failedStep"] = None if failed is None else failed.label()
        entry["error"] = paths.clean(short_error(case, text))
        entry["location"] = where
        entry["traceback"] = frames
    return entry


def report(
    expected: list[tuple[str, str, int]],
    runs: dict[tuple[str, str], list[Run]],
    cases: list[JUnitCase],
    *,
    features_dir: str,
    paths: Paths,
    exit_code: int | None,
    ignored_features: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """The full BDD report: every expected scenario with its runs. No timestamps; sorted.

    Scenarios of `ignored_features` (feature files the run isn't about) are left out
    altogether: neither reported nor counted, and their tests' failures aren't
    problems of this run.
    """
    ignored_cases = {
        case.test_id
        for (f, _), rs in runs.items()
        if f in ignored_features
        for r in rs
        if (case := _case_for(r, cases)) is not None
    }
    # A test that failed before its scenario started (a step with no definition) has
    # no cucumber entry; pytest-bdd's error names the feature file instead.
    ignored_cases |= {
        c.test_id
        for c in cases
        if _names_feature(f"{c.message}\n{c.text}", ignored_features, features_dir)
    }
    runs = {k: rs for k, rs in runs.items() if k[0] not in ignored_features}
    cases = [c for c in cases if c.test_id not in ignored_cases]
    scenarios = []
    for feature, name, line in sorted(expected):
        scenario_runs = runs.get((feature, name), [])
        entries = [_run_entry(r, cases, paths) for r in scenario_runs]
        status = next((e["status"] for e in entries if e["status"] != "passed"), "passed")
        if any(e.get("error") for e in entries) and status == "passed":
            status = "failed"  # the test failed outside the steps (e.g. in a fixture)
        scenarios.append(
            {
                "feature": feature,
                "featurePath": f"{features_dir.rstrip('/')}/{feature}",
                "scenario": name,
                "line": line,
                "status": status if entries else UNBOUND,
                "runs": entries,
            }
        )

    wanted = {(f, n) for f, n, _ in expected}
    matched_tests = {
        case.name
        for scenario_runs in runs.values()
        for r in scenario_runs
        if (case := _case_for(r, cases)) is not None
    }
    other: list[dict[str, Any]] = [
        {"feature": f, "scenario": n, "status": NOT_IN_FEATURES, "tests": [r.test_name for r in rs]}
        for (f, n), rs in runs.items()
        if (f, n) not in wanted
    ]
    for case in cases:
        if case.kind and case.name not in matched_tests:
            where, frames = trim_traceback(case.text, paths)
            other.append(
                {
                    "test": case.test_id,
                    "status": case.kind,
                    "error": paths.clean(short_error(case, case.text)),
                    "location": where,
                    "traceback": frames,
                }
            )

    counts = {s: sum(1 for x in scenarios if x["status"] == s) for s in ("passed", UNBOUND)}
    return {
        "tool": "pytest-bdd (cucumber JSON + JUnit XML)",
        "featuresDir": features_dir,
        "ignoredFeatures": sorted(ignored_features),
        "summary": {
            "scenarios": len(scenarios),
            "passed": counts["passed"],
            "failing": len(scenarios) - counts["passed"] - counts[UNBOUND],
            "unbound": counts[UNBOUND],
            "otherProblems": len(other),
            "junitFailures": sum(1 for c in cases if c.kind == "failure"),
            "junitErrors": sum(1 for c in cases if c.kind == "error"),
            "exitCode": exit_code,
        },
        "scenarios": scenarios,
        "otherProblems": other,
    }


def _names_feature(text: str, features: frozenset[str], features_dir: str) -> bool:
    """Whether pytest-bdd's error text says it's about one of `features`."""
    if not features:
        return False
    text = text.replace("\\", "/")
    base = features_dir.rstrip("/")
    return any(f'{base}/{f}"' in text for f in features)  # absolute or relative path


def passed_scenarios(runs: dict[tuple[str, str], list[Run]]) -> set[tuple[str, str]]:
    """(feature, scenario) whose every run passed."""
    return {key for key, rs in runs.items() if rs and all(r.status == "passed" for r in rs)}


def mark_passing_without_product(
    full: dict[str, Any], hidden_passed: set[tuple[str, str]]
) -> dict[str, Any]:
    """The report with every scenario that passed in the normal run *and* with the
    product hidden added to `otherProblems`: its steps never reach the product, so its
    passing proves nothing. Returns a new report; the input is left as it is."""
    vacuous = [
        s
        for s in full["scenarios"]
        if s["status"] == "passed" and (s["feature"], s["scenario"]) in hidden_passed
    ]
    other = list(full["otherProblems"]) + [
        {
            "feature": s["featurePath"],
            "scenario": s["scenario"],
            "line": s["line"],
            "status": PASSES_WITHOUT_PRODUCT,
            "error": (
                "this scenario also passed with the product hidden (importing it fails), so "
                "its steps never exercise it; make them drive the real product"
            ),
            "tests": [r["test"] for r in s["runs"]],
        }
        for s in vacuous
    ]
    summary = {**full["summary"], "otherProblems": len(other), "passesWithoutProduct": len(vacuous)}
    return {**full, "summary": summary, "otherProblems": other}


def findings(full: dict[str, Any]) -> list[dict[str, Any]]:
    """The agent's part: failing runs, unbound scenarios, then anything else that broke.

    Each failing run says which scenario (and its line in the .feature file),
    which test ran it, the steps that passed, the step that failed, the error,
    where in the project's code it failed, and the project's traceback frames.
    """
    result: list[dict[str, Any]] = []
    for scenario in full["scenarios"]:
        where = {
            "feature": scenario["featurePath"],
            "scenario": scenario["scenario"],
            "line": scenario["line"],
        }
        if scenario["status"] == UNBOUND:
            result.append({**where, "status": UNBOUND})
            continue
        for run in scenario["runs"]:
            if run["status"] == "passed" and not run.get("error"):
                continue
            result.append(
                {
                    **where,
                    "status": run["status"] if run["status"] != "passed" else "failed",
                    "test": run["test"],
                    "passed_steps": [
                        f"{s['keyword']} {s['text']}"
                        for s in run["steps"]
                        if s["status"] == "passed"
                    ],
                    "failed_step": run.get("failedStep"),
                    "error": run.get("error", ""),
                    "location": run.get("location"),
                    "traceback": run.get("traceback", ""),
                }
            )
    failing_first = sorted(result, key=lambda f: (f["status"] == UNBOUND, f["feature"], f["line"]))
    return failing_first + list(full["otherProblems"])
