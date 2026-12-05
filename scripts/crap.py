"""CRAP scores from radon complexity and coverage.py data (README finding F8).

    CRAP(f) = complexity(f)^2 * (1 - coverage(f))^3 + complexity(f)

There's no standard CRAP tool for Python, so the harness computes it from two
reports it already produces: `radon cc -j` (cyclomatic complexity per
function) and coverage.py's JSON report (executed and missing lines and
branches). Pure functions, standard library only.

Coverage of a function counts the statements and branch arcs that start
inside its line range, `(executed statements + executed arcs) / (all
statements + all arcs)`, the same ratio coverage.py uses for its totals. A
function whose file never appears in the coverage report counts as 0%
covered. Nested functions are scored on their own; their lines also count
towards the enclosing function.

`report()` turns the scores into the full JSON report (the record, shaped
like crap4ts's): config, summary statistics, risk levels, and per function
its span, uncovered lines and branches, and what it would take to pass.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import asdict, dataclass
from typing import Any

# Risk levels by CRAP value. "acceptable" ends at the gate threshold, so a
# function exceeds the threshold exactly when its level is moderate or high.
# 30 is the classic crap4j limit.
LOW_MAX = 5.0
MODERATE_MAX = 30.0
RISK_LEVELS = ("low", "acceptable", "moderate", "high")


@dataclass(frozen=True)
class FunctionScore:
    file: str
    name: str
    line: int
    end_line: int
    complexity: int
    coverage: float  # 0.0 to 1.0
    crap: float
    missing_lines: tuple[int, ...] = ()  # body lines that never ran
    missing_branches: tuple[tuple[int, int], ...] = ()  # (from, to); to < 0 = exit

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_path(path: str) -> str:
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def crap_score(complexity: int, coverage: float) -> float:
    return round(complexity**2 * (1.0 - coverage) ** 3 + complexity, 2)


def _walk_functions(
    blocks: list[dict[str, Any]], prefix: str, out: set[tuple[str, int, int, int]]
) -> None:
    for block in blocks:
        if block.get("type") == "class":
            continue  # its methods are also listed as top-level "method" blocks
        owner = f"{block['classname']}." if block.get("classname") else ""
        name = f"{prefix}{owner}{block['name']}"
        out.add((name, int(block["lineno"]), int(block["endline"]), int(block["complexity"])))
        _walk_functions(block.get("closures", []), f"{name}.", out)


def functions_from_radon(radon: dict[str, Any]) -> dict[str, list[tuple[str, int, int, int]]]:
    """{file: [(qualified name, first line, last line, complexity)]} from `radon cc -j`.

    radon lists every method twice: inside its class block and again as a
    top-level "method" block carrying `classname`. Only the top-level blocks
    (and their closures) are used, de-duplicated.
    """
    result: dict[str, list[tuple[str, int, int, int]]] = {}
    for file, blocks in radon.items():
        if not isinstance(blocks, list):  # radon reports parse errors as {"error": "..."}
            continue
        found: set[tuple[str, int, int, int]] = set()
        _walk_functions(blocks, "", found)
        result[normalize_path(file)] = sorted(found, key=lambda f: (f[1], f[0]))
    return result


def radon_errors(radon: dict[str, Any]) -> dict[str, str]:
    """Files radon couldn't analyse, with its error message."""
    return {
        normalize_path(f): str(v.get("error", v)) for f, v in radon.items() if isinstance(v, dict)
    }


@dataclass(frozen=True)
class FileCoverage:
    executed_lines: frozenset[int]
    missing_lines: frozenset[int]
    executed_arcs: tuple[tuple[int, int], ...]
    missing_arcs: tuple[tuple[int, int], ...]


def coverage_by_file(coverage: dict[str, Any] | None) -> dict[str, FileCoverage]:
    if not coverage:
        return {}
    result: dict[str, FileCoverage] = {}
    for file, data in coverage.get("files", {}).items():
        result[normalize_path(file)] = FileCoverage(
            executed_lines=frozenset(data.get("executed_lines", [])),
            missing_lines=frozenset(data.get("missing_lines", [])),
            executed_arcs=tuple((int(a[0]), int(a[1])) for a in data.get("executed_branches", [])),
            missing_arcs=tuple((int(a[0]), int(a[1])) for a in data.get("missing_branches", [])),
        )
    return result


@dataclass(frozen=True)
class BodyCoverage:
    executed: int
    missing: int
    missing_lines: tuple[int, ...]
    missing_branches: tuple[tuple[int, int], ...]

    @property
    def ratio(self) -> float:
        total = self.executed + self.missing
        return 1.0 if total == 0 else self.executed / total


def body_coverage(cov: FileCoverage | None, first: int, last: int) -> BodyCoverage | None:
    """What ran inside the function's body; None when its file has no coverage data.

    The `def` line itself is left out: it runs when the module is imported,
    whether or not the function is ever called. A one-line function has no
    other line, so there the `def` line is used.
    """
    if cov is None:
        return None
    body_start = (
        first + 1
        if any(first < n <= last for n in cov.executed_lines | cov.missing_lines)
        else first
    )

    def inside(line: int) -> bool:
        return body_start <= line <= last

    missing_lines = tuple(sorted(n for n in cov.missing_lines if inside(n)))
    missing_arcs = tuple(sorted(a for a in cov.missing_arcs if inside(a[0])))
    executed = sum(1 for n in cov.executed_lines if inside(n))
    executed += sum(1 for a in cov.executed_arcs if inside(a[0]))
    return BodyCoverage(
        executed, len(missing_lines) + len(missing_arcs), missing_lines, missing_arcs
    )


def function_coverage(cov: FileCoverage | None, first: int, last: int) -> float:
    """Share of the function's body that ran (0.0 when its file has no coverage data)."""
    body = body_coverage(cov, first, last)
    return 0.0 if body is None else body.ratio


def score(radon: dict[str, Any], coverage: dict[str, Any] | None) -> list[FunctionScore]:
    """Every function's CRAP score, sorted by file, line, name."""
    covered = coverage_by_file(coverage)
    scores: list[FunctionScore] = []
    for file, functions in functions_from_radon(radon).items():
        for name, first, last, complexity in functions:
            body = body_coverage(covered.get(file), first, last)
            cov = 0.0 if body is None else body.ratio
            scores.append(
                FunctionScore(
                    file=file,
                    name=name,
                    line=first,
                    end_line=last,
                    complexity=complexity,
                    coverage=round(cov, 4),
                    crap=crap_score(complexity, cov),
                    missing_lines=() if body is None else body.missing_lines,
                    missing_branches=() if body is None else body.missing_branches,
                )
            )
    return sorted(scores, key=lambda s: (s.file, s.line, s.name))


# --- The report --------------------------------------------------------------------


def risk_level(crap: float, threshold: float) -> str:
    if crap <= LOW_MAX:
        return "low"
    if crap <= threshold:
        return "acceptable"
    return "moderate" if crap <= MODERATE_MAX else "high"


def line_ranges(lines: tuple[int, ...]) -> list[str]:
    """(3, 4, 5, 9) -> ["3-5", "9"]."""
    spans: list[list[int]] = []
    for n in sorted(lines):
        if spans and n == spans[-1][1] + 1:
            spans[-1][1] = n
        else:
            spans.append([n, n])
    return [str(a) if a == b else f"{a}-{b}" for a, b in spans]


def branch_labels(arcs: tuple[tuple[int, int], ...]) -> list[str]:
    """(5, 7) -> "5->7"; a negative target means leaving the function: "5->exit"."""
    return [f"{a}->{'exit' if b < 0 else b}" for a, b in arcs]


def min_coverage_to_pass(complexity: int, threshold: float) -> float | None:
    """Lowest coverage (0-1, rounded up to 0.1%) that passes; None if no coverage can."""
    if complexity > threshold:
        return None
    needed = 1.0 - float(((threshold - complexity) / complexity**2) ** (1 / 3))
    pct = math.ceil(max(needed, 0.0) * 1000 - 1e-9) / 1000
    while pct < 1.0 and crap_score(complexity, pct) > threshold:  # rounding guard
        pct = round(pct + 0.001, 3)
    return pct


def max_complexity_to_pass(coverage: float, threshold: float) -> int:
    """Highest complexity that passes at this coverage (at least 1)."""
    c = 1
    while crap_score(c + 1, coverage) <= threshold:
        c += 1
    return c


def _identity(s: FunctionScore) -> dict[str, Any]:
    return {
        "filePath": s.file,
        "qualifiedName": s.name,
        "span": {"startLine": s.line, "endLine": s.end_line},
    }


def function_entry(s: FunctionScore, threshold: float) -> dict[str, Any]:
    exceeds = s.crap > threshold
    entry: dict[str, Any] = {
        "identity": _identity(s),
        "cyclomaticComplexity": s.complexity,
        "coveragePercent": round(s.coverage * 100, 2),
        "crap": {"value": s.crap, "riskLevel": risk_level(s.crap, threshold)},
        "threshold": threshold,
        "exceeds": exceeds,
        "uncovered": {
            "lines": line_ranges(s.missing_lines),
            "branches": branch_labels(s.missing_branches),
        },
    }
    if exceeds:
        needed = min_coverage_to_pass(s.complexity, threshold)
        entry["toPass"] = {
            "minCoveragePercentAtThisComplexity": (
                None if needed is None else round(needed * 100, 1)
            ),
            "maxComplexityAtThisCoverage": max_complexity_to_pass(s.coverage, threshold),
        }
    return entry


def worst_first(scores: list[FunctionScore]) -> list[FunctionScore]:
    return sorted(scores, key=lambda s: (-s.crap, s.file, s.line, s.name))


def report(
    scores: list[FunctionScore],
    threshold: float,
    *,
    coverage_data: bool,
    errors: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The full CRAP report. Deterministic: no timestamps, functions sorted by file and line."""
    values = [s.crap for s in scores]
    exceeding = [s for s in scores if s.crap > threshold]
    worst = worst_first(scores)[0] if scores else None
    levels = [risk_level(v, threshold) for v in values]
    return {
        "tool": "frog-dev crap (radon + coverage.py)",
        "formula": "CC^2 * (1 - coverage)^3 + CC",
        "config": {
            "threshold": threshold,
            "riskLevels": {
                "low": f"crap <= {LOW_MAX:g}",
                "acceptable": f"crap <= threshold ({threshold:g})",
                "moderate": f"crap <= {MODERATE_MAX:g}",
                "high": f"crap > {MODERATE_MAX:g}",
            },
            "coverage": "statements + branch arcs in the body; the def line is excluded",
        },
        "coverageData": coverage_data,
        "summary": {
            "totalFunctions": len(scores),
            "totalFiles": len({s.file for s in scores}),
            "exceedingThreshold": len(exceeding),
            "exceedingPercent": round(100 * len(exceeding) / len(scores), 2) if scores else 0.0,
            "averageCrap": round(statistics.fmean(values), 2) if values else 0.0,
            "medianCrap": round(statistics.median(values), 2) if values else 0.0,
            "maxCrap": (
                None
                if worst is None
                else {"value": worst.crap, "riskLevel": risk_level(worst.crap, threshold)}
            ),
            "worstFunction": None if worst is None else _identity(worst),
            "distribution": {level: levels.count(level) for level in RISK_LEVELS},
            "crapLoad": round(sum(s.crap - threshold for s in exceeding), 2),
        },
        "errors": [{"filePath": f, "message": m} for f, m in sorted((errors or {}).items())],
        "functions": [
            function_entry(s, threshold)
            for s in sorted(scores, key=lambda s: (s.file, s.line, s.name))
        ],
    }
