import json
from pathlib import Path

import mutation_report as mr


def test_natural_order() -> None:
    names = ["m.x_f__mutmut_10", "m.x_f__mutmut_2", "m.x_f__mutmut_1"]
    assert sorted(names, key=mr.natural_key) == [
        "m.x_f__mutmut_1",
        "m.x_f__mutmut_2",
        "m.x_f__mutmut_10",
    ]


def test_function_names() -> None:
    assert mr.function_key("pkg.mod.x_f__mutmut_3") == "pkg.mod.x_f"
    assert mr.readable_function("pkg.mod.x_f__mutmut_3") == "pkg.mod.f"
    assert mr.readable_function("pkg.mod.xǁKlassǁrun__mutmut_1") == "pkg.mod.Klass.run"
    assert mr.readable_function("pkg.mod.x_private_helper") == "pkg.mod.private_helper"


def _write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_reads_locations_and_tests(tmp_path: Path) -> None:
    mutants = tmp_path / "mutants"
    _write(
        mutants / "src/pkg/mod.py.meta",
        {"source_span_by_key": {"pkg.mod.x_f__mutmut_1": [2, 8, 2, 12], "bad": [1]}},
    )
    (mutants / "src/pkg/broken.py.meta").write_text("not json", encoding="utf-8")
    _write(
        mutants / "mutmut-stats.json",
        {"tests_by_mangled_function_name": {"pkg.mod.x_f": ["tests/b.py::t", "tests/a.py::t"]}},
    )
    locations = mr.read_locations(mutants)
    assert locations == {"pkg.mod.x_f__mutmut_1": mr.Location("src/pkg/mod.py", 2, 8, 2, 12)}
    assert mr.read_tests_by_function(mutants) == {"pkg.mod.x_f": ["tests/a.py::t", "tests/b.py::t"]}


def test_missing_mutmut_internals_are_tolerated(tmp_path: Path) -> None:
    assert mr.read_locations(tmp_path / "mutants") == {}
    assert mr.read_tests_by_function(tmp_path / "mutants") is None
    _write(tmp_path / "mutants" / "mutmut-stats.json", {"renamed_in_a_later_version": {}})
    assert mr.read_tests_by_function(tmp_path / "mutants") is None


def test_split_shows() -> None:
    marker = "=====m: "
    output = f"{marker}a\n--- x\n+++ x\n-1\n+2\n{marker}b\n# b: survived\n"
    assert mr.split_shows(output, marker) == {"a": "--- x\n+++ x\n-1\n+2", "b": "# b: survived"}


STATUSES = {
    "pkg.mod.x_f__mutmut_1": "killed",
    "pkg.mod.x_f__mutmut_2": "survived",
    "pkg.mod.x_f__mutmut_10": "survived",
    "pkg.mod.x_g__mutmut_1": "no tests",
    "pkg.mod.x_h__mutmut_1": "killed",
    "pkg.mod.x_h__mutmut_2": "suspicious",
    "pkg.mod.x_k__mutmut_1": "skipped",
}
LOCATIONS = {
    name: mr.Location("src/pkg/mod.py", i + 1, 4, i + 1, 9) for i, name in enumerate(STATUSES)
}
TESTS = {"pkg.mod.x_f": ["tests/unit/test_mod.py::test_f"], "pkg.mod.x_h": ["tests/unit/t.py::h"]}
DIFFS = {name: f"diff of {name}" for name in STATUSES}


def _report(tests: dict[str, list[str]] | None = TESTS) -> dict[str, object]:
    return mr.report(
        STATUSES,
        scope="full",
        survivors_max=0,
        locations=LOCATIONS,
        tests_by_function=tests,
        diffs=DIFFS,
    )


def test_report_summary() -> None:
    full = _report()
    assert full["summary"] == {
        "totalMutants": 7,
        "killed": 2,
        "surviving": 3,
        "unresolved": 1,
        "byStatus": {"killed": 2, "no tests": 1, "skipped": 1, "survived": 2, "suspicious": 1},
        "mutationScorePercent": 33.33,  # 2 killed of 6 checked (skipped doesn't count)
        "files": 1,
        "functionsWithOpenMutants": 3,
    }
    assert set(full["statusMeaning"]) == {"killed", "no tests", "skipped", "survived", "suspicious"}  # type: ignore[arg-type]


def test_report_groups_by_function_with_diffs_only_for_open_mutants() -> None:
    functions = {f["function"]: f for f in _report()["functions"]}  # type: ignore[attr-defined]
    f = functions["pkg.mod.f"]
    assert [d["mutant"] for d in f["details"]] == [
        "pkg.mod.x_f__mutmut_1",
        "pkg.mod.x_f__mutmut_2",
        "pkg.mod.x_f__mutmut_10",
    ]
    killed, survived, _ = f["details"]
    assert "diff" not in killed
    assert survived["diff"] == "diff of pkg.mod.x_f__mutmut_2"
    assert survived["line"] == 2
    assert f["tests"] == ["tests/unit/test_mod.py::test_f"]
    assert functions["pkg.mod.g"]["tests"] == []  # stats readable, nothing runs it
    assert "diff" not in functions["pkg.mod.k"]["details"][0]  # skipped


def test_report_without_mutmut_stats_says_tests_are_unknown() -> None:
    full = _report(tests=None)
    assert full["testsSource"] is None
    assert all(f["tests"] is None for f in full["functions"])  # type: ignore[attr-defined]


def test_findings_hold_only_open_mutants_most_first() -> None:
    found = mr.findings(_report())
    assert [f["function"] for f in found] == ["pkg.mod.f", "pkg.mod.g", "pkg.mod.h"]
    f = found[0]
    assert f["open_mutants"] == 2
    assert f["of_mutants"] == 3
    assert [m["status"] for m in f["mutants"]] == ["survived", "survived"]
    assert f["tests_reaching_it"] == ["tests/unit/test_mod.py::test_f"]
    assert list(f["status_meaning"]) == ["survived"]
    assert found[2]["mutants"][0]["status"] == "suspicious"


def test_report_is_deterministic() -> None:
    reordered = dict(reversed(list(STATUSES.items())))
    again = mr.report(
        reordered,
        scope="full",
        survivors_max=0,
        locations=LOCATIONS,
        tests_by_function=TESTS,
        diffs=DIFFS,
    )
    assert json.dumps(again, sort_keys=True) == json.dumps(_report(), sort_keys=True)
