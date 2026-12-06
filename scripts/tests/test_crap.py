import pytest

import crap

RADON = {
    "src\\pkg\\mod.py": [
        {
            "type": "function",
            "name": "f",
            "lineno": 1,
            "endline": 6,
            "complexity": 3,
            "closures": [],
        },
        {
            "type": "class",
            "name": "K",
            "lineno": 8,
            "endline": 14,
            "complexity": 2,
            "methods": [
                {
                    "type": "method",
                    "classname": "K",
                    "name": "m",
                    "lineno": 9,
                    "endline": 14,
                    "complexity": 1,
                    "closures": [
                        {
                            "type": "function",
                            "name": "inner",
                            "lineno": 10,
                            "endline": 11,
                            "complexity": 1,
                            "closures": [],
                        }
                    ],
                },
            ],
        },
        {
            "type": "method",
            "classname": "K",
            "name": "m",
            "lineno": 9,
            "endline": 14,
            "complexity": 1,
            "closures": [
                {
                    "type": "function",
                    "name": "inner",
                    "lineno": 10,
                    "endline": 11,
                    "complexity": 1,
                    "closures": [],
                }
            ],
        },
    ],
    "src/pkg/broken.py": {"error": "invalid syntax"},
}


def test_crap_formula() -> None:
    assert crap.crap_score(1, 1.0) == 1.0
    assert crap.crap_score(3, 0.0) == 12.0  # 9 * 1 + 3
    assert crap.crap_score(4, 0.5) == 6.0  # 16 * 0.125 + 4


def test_functions_from_radon_counts_methods_once() -> None:
    functions = crap.functions_from_radon(RADON)
    assert functions == {
        "src/pkg/mod.py": [
            ("f", 1, 6, 3),
            ("K.m", 9, 14, 1),
            ("K.m.inner", 10, 11, 1),
        ]
    }
    assert crap.radon_errors(RADON) == {"src/pkg/broken.py": "invalid syntax"}


def test_function_coverage_counts_lines_and_branches() -> None:
    cov = crap.FileCoverage(
        executed_lines=frozenset({1, 2, 3}),
        missing_lines=frozenset({5}),
        executed_arcs=((2, 3),),
        missing_arcs=((2, 5), (20, 21)),
    )
    # body lines 2,3 + arc (2,3) executed = 3; line 5 + arc (2,5) missing = 2.
    # Line 1 is the `def`, which runs on import, so it isn't counted.
    assert crap.function_coverage(cov, 1, 6) == pytest.approx(3 / 5)
    assert crap.function_coverage(cov, 30, 40) == 1.0  # nothing to cover
    assert crap.function_coverage(None, 1, 6) == 0.0  # file never imported


def test_untested_function_is_zero_covered_despite_its_def_line_running() -> None:
    cov = crap.FileCoverage(frozenset({1}), frozenset({2, 3}), (), ())
    assert crap.function_coverage(cov, 1, 3) == 0.0


def test_one_line_function_uses_its_def_line() -> None:
    called = crap.FileCoverage(frozenset({1}), frozenset(), (), ())
    assert crap.function_coverage(called, 1, 1) == 1.0
    never_imported_line = crap.FileCoverage(frozenset(), frozenset({1}), (), ())
    assert crap.function_coverage(never_imported_line, 1, 1) == 0.0


def test_score_joins_radon_and_coverage() -> None:
    coverage = {
        "files": {
            "src/pkg/mod.py": {
                "executed_lines": [1, 2, 3, 4, 5, 6],
                "missing_lines": [9, 10, 11, 12],
                "executed_branches": [],
                "missing_branches": [],
            }
        }
    }
    scores = crap.score(RADON, coverage)
    assert [(s.name, s.coverage, s.crap) for s in scores] == [
        ("f", 1.0, 3.0),
        ("K.m", 0.0, 2.0),
        ("K.m.inner", 0.0, 2.0),
    ]


def test_score_without_coverage_assumes_zero() -> None:
    scores = crap.score(RADON, None)
    assert scores[0].name == "f"
    assert scores[0].crap == 12.0


# --- the report -------------------------------------------------------------------


def test_body_coverage_lists_what_never_ran() -> None:
    cov = crap.FileCoverage(
        executed_lines=frozenset({1, 2, 3}),
        missing_lines=frozenset({4, 5, 6, 9}),
        executed_arcs=((2, 3),),
        missing_arcs=((2, 4), (3, -1), (9, 10)),
    )
    body = crap.body_coverage(cov, 1, 6)
    assert body is not None
    assert body.missing_lines == (4, 5, 6)
    assert body.missing_branches == ((2, 4), (3, -1))
    assert crap.line_ranges(body.missing_lines) == ["4-6"]
    assert crap.branch_labels(body.missing_branches) == ["2->4", "3->exit"]
    assert crap.body_coverage(None, 1, 6) is None


def test_line_ranges() -> None:
    assert crap.line_ranges((9, 3, 4, 5, 11, 12)) == ["3-5", "9", "11-12"]
    assert crap.line_ranges(()) == []


@pytest.mark.parametrize(
    ("value", "level"),
    [
        (1.0, "low"),
        (5.0, "low"),
        (5.01, "acceptable"),
        (7.0, "acceptable"),
        (7.01, "moderate"),
        (30.0, "moderate"),
        (30.01, "high"),
    ],
)
def test_risk_levels_end_acceptable_at_the_threshold(value: float, level: str) -> None:
    assert crap.risk_level(value, 7.0) == level


def test_what_it_takes_to_pass() -> None:
    needed = crap.min_coverage_to_pass(4, 7.0)
    assert needed == pytest.approx(0.428)
    assert needed is not None
    assert crap.crap_score(4, needed) <= 7.0
    assert crap.crap_score(4, needed - 0.001) > 7.0
    assert crap.min_coverage_to_pass(7, 7.0) == 1.0
    assert crap.min_coverage_to_pass(8, 7.0) is None  # no coverage gets complexity 8 under 7
    assert crap.max_complexity_to_pass(0.0, 7.0) == 2  # 2^2 + 2 = 6
    assert crap.max_complexity_to_pass(1.0, 7.0) == 7


def _score(file: str, name: str, line: int, cc: int, cov: float) -> crap.FunctionScore:
    return crap.FunctionScore(file, name, line, line + 3, cc, cov, crap.crap_score(cc, cov))


def test_report_summary_and_entries() -> None:
    scores = [
        _score("src/a.py", "ok", 1, 1, 1.0),  # 1.0 low
        _score("src/a.py", "meh", 10, 6, 1.0),  # 6.0 acceptable
        _score("src/b.py", "bad", 1, 4, 0.0),  # 20.0 moderate
        _score("src/b.py", "awful", 20, 6, 0.0),  # 42.0 high
    ]
    report = crap.report(scores, 7.0, coverage_data=True, errors={"src/c.py": "boom"})
    summary = report["summary"]
    assert summary["totalFunctions"] == 4
    assert summary["totalFiles"] == 2
    assert summary["exceedingThreshold"] == 2
    assert summary["exceedingPercent"] == 50.0
    assert summary["averageCrap"] == 17.25
    assert summary["medianCrap"] == 13.0
    assert summary["maxCrap"] == {"value": 42.0, "riskLevel": "high"}
    assert summary["worstFunction"]["qualifiedName"] == "awful"
    assert summary["distribution"] == {"low": 1, "acceptable": 1, "moderate": 1, "high": 1}
    assert summary["crapLoad"] == 48.0  # (20 - 7) + (42 - 7)
    assert report["errors"] == [{"filePath": "src/c.py", "message": "boom"}]

    entries = {e["identity"]["qualifiedName"]: e for e in report["functions"]}
    assert entries["bad"]["exceeds"] is True
    assert entries["bad"]["toPass"] == {
        "minCoveragePercentAtThisComplexity": 42.8,
        "maxComplexityAtThisCoverage": 2,
    }
    assert entries["awful"]["toPass"]["minCoveragePercentAtThisComplexity"] == pytest.approx(69.8)
    assert "toPass" not in entries["ok"]
    assert entries["ok"]["identity"]["span"] == {"startLine": 1, "endLine": 4}


def test_report_is_deterministic_and_handles_no_functions() -> None:
    empty = crap.report([], 7.0, coverage_data=False)
    assert empty["summary"]["maxCrap"] is None
    assert empty["summary"]["worstFunction"] is None
    assert empty["summary"]["averageCrap"] == 0.0
    scores = [_score("src/b.py", "x", 5, 3, 0.5), _score("src/a.py", "y", 1, 2, 0.0)]
    first = crap.report(scores, 7.0, coverage_data=True)
    second = crap.report(list(reversed(scores)), 7.0, coverage_data=True)
    assert first == second
    assert [e["identity"]["filePath"] for e in first["functions"]] == ["src/a.py", "src/b.py"]
