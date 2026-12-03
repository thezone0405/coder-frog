"""The mutation report for the Hardener (README finding F8, CLAUDE.md §2.3).

`mutmut results` gives each mutant's status and `mutmut show` its diff. mutmut
also records, in its `mutants/` folder, where each mutant sits in the source
(`mutants/<file>.meta`, `source_span_by_key`) and which tests ran each
function (`mutants/mutmut-stats.json`, `tests_by_mangled_function_name`).
Those two files are mutmut internals, not a public format: they're read as
extra detail only, and the report still works when they're missing or change.

Pure functions plus two small file readers; standard library only.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KILLED = frozenset({"killed", "timeout", "caught by type check"})
SURVIVED = frozenset({"survived", "no tests"})  # "no tests": no test even runs the code
UNRESOLVED = frozenset({"suspicious", "segfault", "not checked", "check was interrupted by user"})
IGNORED = frozenset({"skipped"})  # excluded by configuration
STATUSES = KILLED | SURVIVED | UNRESOLVED | IGNORED

STATUS_MEANING = {
    "killed": "a test failed with the mutation in place: the change is caught",
    "timeout": (
        "the tests ran too long with the mutation (e.g. it made a loop endless): counted as caught"
    ),
    "caught by type check": "mypy rejected the mutated code: counted as caught",
    "survived": (
        "tests ran this code and still passed with the mutation: add or strengthen an "
        "assertion that the changed behaviour would break"
    ),
    "no tests": (
        "no test runs this function at all: write a test that calls it and checks its result"
    ),
    "suspicious": "the tests took unusually long but didn't time out: rerun this mutant",
    "segfault": "the test process crashed: rerun this mutant",
    "not checked": "mutmut never ran this mutant (an interrupted run): rerun it",
    "check was interrupted by user": "the run was interrupted: rerun this mutant",
    "skipped": "excluded by configuration",
}

_MUTANT_SUFFIX = re.compile(r"__mutmut_(\d+)$")


def natural_key(name: str) -> tuple[Any, ...]:
    """`x__mutmut_2` sorts before `x__mutmut_10`."""
    return tuple(int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name))


def function_key(mutant: str) -> str:
    """`pkg.mod.x_f__mutmut_3` -> `pkg.mod.x_f` (mutmut's key for the function)."""
    return _MUTANT_SUFFIX.sub("", mutant)


def readable_function(mutant_or_key: str) -> str:
    """`pkg.mod.x_f__mutmut_3` -> `pkg.mod.f`; `pkg.mod.xǁKǁm__mutmut_1` -> `pkg.mod.K.m`."""
    module, _, mangled = function_key(mutant_or_key).rpartition(".")
    if mangled.startswith("xǁ"):
        name = ".".join(p for p in mangled[1:].split("ǁ") if p)
    elif mangled.startswith("x_"):
        name = mangled[2:]
    else:
        name = mangled
    return f"{module}.{name}" if module else name


@dataclass(frozen=True)
class Location:
    file: str  # repo-relative source path
    line: int
    column: int
    end_line: int
    end_column: int


def read_locations(mutants_dir: Path) -> dict[str, Location]:
    """{mutant: where it sits in the source} from `mutants/**/*.py.meta`."""
    locations: dict[str, Location] = {}
    if not mutants_dir.is_dir():
        return locations
    for meta in sorted(mutants_dir.rglob("*.py.meta")):
        try:
            spans = json.loads(meta.read_text("utf-8")).get("source_span_by_key", {})
        except (OSError, ValueError, AttributeError):
            continue
        source = meta.relative_to(mutants_dir).as_posix().removesuffix(".meta")
        for name, span in spans.items():
            if isinstance(span, list) and len(span) == 4:
                locations[name] = Location(source, *(int(n) for n in span))
    return locations


def read_tests_by_function(mutants_dir: Path) -> dict[str, list[str]] | None:
    """{function key: test ids that ran it}, or None when mutmut's stats aren't readable."""
    try:
        stats = json.loads((mutants_dir / "mutmut-stats.json").read_text("utf-8"))
        tests = stats["tests_by_mangled_function_name"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {str(k): sorted(str(t) for t in v) for k, v in tests.items()}


def split_shows(output: str, marker: str) -> dict[str, str]:
    """Output of several `mutmut show` runs, each preceded by `<marker><name>`, by mutant."""
    diffs: dict[str, str] = {}
    name: str | None = None
    lines: list[str] = []
    for line in [*output.splitlines(), f"{marker}"]:
        if line.startswith(marker):
            if name:
                diffs[name] = "\n".join(lines).strip()
            name, lines = line[len(marker) :].strip(), []
        elif name is not None:
            lines.append(line)
    return diffs


def _mutant_entry(
    name: str, status: str, location: Location | None, diff: str | None
) -> dict[str, Any]:
    entry: dict[str, Any] = {"mutant": name, "status": status}
    if location is not None:
        entry["line"] = location.line
        entry["column"] = location.column
        entry["endLine"] = location.end_line
        entry["endColumn"] = location.end_column
    if diff is not None:
        entry["diff"] = diff
    return entry


def _file_of(names: Iterable[str], locations: dict[str, Location]) -> str | None:
    files = sorted({locations[n].file for n in names if n in locations})
    return files[0] if files else None


def report(
    statuses: dict[str, str],
    *,
    scope: str,
    survivors_max: int,
    locations: dict[str, Location],
    tests_by_function: dict[str, list[str]] | None,
    diffs: dict[str, str],
) -> dict[str, Any]:
    """The full mutation report: every mutant in scope, grouped by function.

    Deterministic: no timestamps; functions sorted by file then name, mutants
    in natural order.
    """
    counts = Counter(statuses.values())
    killed = sum(counts[s] for s in KILLED)
    surviving = sum(counts[s] for s in SURVIVED)
    unresolved = sum(counts[s] for s in UNRESOLVED)
    checked = len(statuses) - sum(counts[s] for s in IGNORED)

    by_function: dict[str, list[str]] = {}
    for name in statuses:
        by_function.setdefault(function_key(name), []).append(name)

    functions = []
    for key, names in by_function.items():
        names.sort(key=natural_key)
        open_names = [n for n in names if statuses[n] in SURVIVED | UNRESOLVED]
        functions.append(
            {
                "function": readable_function(key),
                "file": _file_of(names, locations),
                "tests": None if tests_by_function is None else tests_by_function.get(key, []),
                "mutants": len(names),
                "killed": sum(1 for n in names if statuses[n] in KILLED),
                "open": len(open_names),
                "details": [
                    _mutant_entry(
                        n,
                        statuses[n],
                        locations.get(n),
                        diffs.get(n) if statuses[n] not in KILLED | IGNORED else None,
                    )
                    for n in names
                ],
            }
        )
    functions.sort(key=lambda f: (f["file"] or "", f["function"]))

    return {
        "tool": "mutmut 3 (via frog-dev gates)",
        "scope": scope,
        "config": {"survivorsMax": survivors_max},
        "summary": {
            "totalMutants": len(statuses),
            "killed": killed,
            "surviving": surviving,
            "unresolved": unresolved,
            "byStatus": dict(sorted(counts.items())),
            "mutationScorePercent": round(100 * killed / checked, 2) if checked else 0.0,
            "files": len({f["file"] for f in functions if f["file"]}),
            "functionsWithOpenMutants": sum(1 for f in functions if f["open"]),
        },
        "testsSource": None if tests_by_function is None else "mutants/mutmut-stats.json",
        "statusMeaning": {s: STATUS_MEANING[s] for s in sorted(counts)},
        "functions": functions,
    }


def findings(full: dict[str, Any]) -> list[dict[str, Any]]:
    """The agent's part: functions with surviving or unresolved mutants, most open first.

    Each one says where it is, which tests already reach it, what each open
    mutant changed and what its status means.
    """
    result = []
    for fn in full["functions"]:
        open_details = [d for d in fn["details"] if d["status"] in SURVIVED | UNRESOLVED]
        if not open_details:
            continue
        result.append(
            {
                "function": fn["function"],
                "file": fn["file"],
                "tests_reaching_it": fn["tests"],
                "open_mutants": len(open_details),
                "of_mutants": fn["mutants"],
                "status_meaning": {
                    s: STATUS_MEANING[s] for s in sorted({d["status"] for d in open_details})
                },
                "mutants": open_details,
            }
        )
    result.sort(key=lambda f: (-f["open_mutants"], f["file"] or "", f["function"]))
    return result
