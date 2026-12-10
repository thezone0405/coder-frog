import json
from pathlib import Path
from xml.sax.saxutils import escape

import bdd_report as br

ROOT = Path("C:/work/repo") if Path("C:/").exists() else Path("/work/repo")
PATHS = br.Paths(ROOT, (("C:/py/venv", "<venv>"),))


def test_expected_scenarios_have_lines_and_ignore_examples_tables() -> None:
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
    assert br.expected_scenarios(text) == [("First", 4), ("Second <n>", 6), ("Third", 11)]


def test_feature_key_accepts_both_uri_forms() -> None:
    assert br.feature_key("specs\\features\\a\\run.feature", "specs/features") == "a/run.feature"
    assert br.feature_key("features/run.feature", "specs/features") == "run.feature"


def _step(keyword: str, name: str, line: int, status: str, error: str = "") -> dict[str, object]:
    result: dict[str, object] = {"status": status}
    if error:
        result["error_message"] = error
    return {"keyword": keyword + " ", "name": name, "line": line, "result": result}


CUCUMBER = json.dumps(
    [
        {
            "uri": "features/run.feature",
            "elements": [
                {"id": "test_ok", "name": "Ok", "steps": [_step("Given", "x", 3, "passed")]},
                {
                    "id": "test_bad",
                    "name": "Bad",
                    "steps": [
                        _step("Given", "x", 6, "passed"),
                        _step("Then", "y", 7, "failed", "boom"),
                        _step("And", "z", 8, "skipped"),
                    ],
                },
                {"id": "test_out[1]", "name": "Out", "steps": [_step("Given", "1", 10, "passed")]},
                {"id": "test_out[2]", "name": "Out", "steps": [_step("Given", "2", 10, "failed")]},
                {
                    "id": "test_old",
                    "name": "Renamed since",
                    "steps": [_step("Given", "x", 1, "passed")],
                },
                {"type": "background", "name": "", "steps": []},
            ],
        }
    ]
)

TRACEBACK = f"""fixturefunc = <function it_is at 0x01>

    def call_fixture_func(fixturefunc, request, kwargs):
>       fixture_result = fixturefunc(**kwargs)

C:/py/venv/Lib/site-packages/_pytest/fixtures.py:1074:
_ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _ _

number = -1, label = 'positive'

    def it_is(number: int, label: str) -> None:
>       assert classify(number) == label
E       AssertionError: assert 'negative' == 'positive'

{ROOT}/tests/acceptance/test_run.py:18: AssertionError"""

JUNIT = f"""<testsuites><testsuite tests="6" failures="2" errors="1">
<testcase classname="tests.acceptance.test_run" name="test_ok"/>
<testcase classname="tests.acceptance.test_run" name="test_bad">
  <failure message="AssertionError: assert 'negative' == 'positive'">{escape(TRACEBACK)}</failure>
</testcase>
<testcase classname="tests.acceptance.test_run" name="test_out[1]"/>
<testcase classname="tests.acceptance.test_run" name="test_out[2]">
  <failure message="assert 2 == 1">E   assert 2 == 1

tests/acceptance/test_run.py:30: AssertionError</failure>
</testcase>
<testcase classname="tests.acceptance.test_run" name="test_old"/>
<testcase classname="tests.acceptance.test_broken" name="">
  <error message="collection failure">E   ImportError: cannot import name 'gone'

tests/acceptance/test_broken.py:1: ImportError</error>
</testcase>
</testsuite></testsuites>"""

EXPECTED = [
    ("run.feature", "Ok", 2),
    ("run.feature", "Bad", 5),
    ("run.feature", "Out", 9),
    ("run.feature", "Missing", 12),
]


def _report() -> dict[str, object]:
    return br.report(
        EXPECTED,
        br.parse_cucumber(CUCUMBER, "specs/features"),
        br.junit_cases(JUNIT),
        features_dir="specs/features",
        paths=PATHS,
        exit_code=1,
    )


def test_parse_cucumber_keeps_every_run_and_step() -> None:
    runs = br.parse_cucumber(CUCUMBER, "specs/features")
    bad = runs[("run.feature", "Bad")][0]
    assert bad.test_name == "test_bad"
    assert bad.status == "failed"
    assert bad.failed_step == br.Step("Then", "y", 7, "failed")
    assert bad.error_message == "boom"
    assert [r.status for r in runs[("run.feature", "Out")]] == ["passed", "failed"]


def test_junit_cases_and_test_ids() -> None:
    cases = br.junit_cases(JUNIT)
    bad = next(c for c in cases if c.name == "test_bad")
    assert bad.kind == "failure"
    assert bad.test_id == "tests/acceptance/test_run.py::test_bad"
    assert bad.message.startswith("AssertionError")


def test_trim_traceback_keeps_project_frames_only() -> None:
    where, frames = br.trim_traceback(TRACEBACK, PATHS)
    assert where == "tests/acceptance/test_run.py:18"
    assert "assert classify(number) == label" in frames
    assert "_pytest" not in frames
    assert "call_fixture_func" not in frames
    assert str(ROOT) not in frames


def test_trim_traceback_falls_back_to_the_last_frame() -> None:
    text = "E   boom\n\nC:/py/venv/Lib/site-packages/lib.py:3: RuntimeError"
    where, frames = br.trim_traceback(text, PATHS)
    assert where == "<venv>/Lib/site-packages/lib.py:3"
    assert "E   boom" in frames


def test_short_error_without_a_junit_message() -> None:
    assert br.short_error(None, "x\nE   first\nE   second\nfile.py:1: E") == "first\nsecond"
    assert br.short_error(None, "") == ""


def test_report_per_scenario() -> None:
    full = _report()
    scenarios = {s["scenario"]: s for s in full["scenarios"]}  # type: ignore[attr-defined]
    assert scenarios["Ok"]["status"] == "passed"
    assert scenarios["Missing"]["status"] == br.UNBOUND
    assert scenarios["Missing"]["line"] == 12
    bad_run = scenarios["Bad"]["runs"][0]
    assert bad_run["test"] == "tests/acceptance/test_run.py::test_bad"
    assert bad_run["failedStep"] == "Then y (line 7)"
    assert bad_run["error"] == "AssertionError: assert 'negative' == 'positive'"
    assert bad_run["location"] == "tests/acceptance/test_run.py:18"
    assert [s["status"] for s in bad_run["steps"]] == ["passed", "failed", "skipped"]
    assert scenarios["Out"]["status"] == "failed"  # one failing example fails the outline
    assert full["summary"] == {
        "scenarios": 4,
        "passed": 1,
        "failing": 2,
        "unbound": 1,
        "otherProblems": 2,
        "junitFailures": 2,
        "junitErrors": 1,
        "exitCode": 1,
    }


def test_report_lists_problems_outside_the_scenarios() -> None:
    other = _report()["otherProblems"]
    assert other == [
        {
            "feature": "run.feature",
            "scenario": "Renamed since",
            "status": br.NOT_IN_FEATURES,
            "tests": ["test_old"],
        },
        {
            "test": "tests/acceptance/test_broken.py::",
            "status": "error",
            "error": "collection failure",
            "location": "tests/acceptance/test_broken.py:1",
            "traceback": "E   ImportError: cannot import name 'gone'\n\n"
            "tests/acceptance/test_broken.py:1: ImportError",
        },
    ]


def test_findings_failing_first_then_unbound_then_other() -> None:
    found = br.findings(_report())
    assert [(f.get("scenario"), f["status"]) for f in found] == [
        ("Bad", "failed"),
        ("Out", "failed"),
        ("Missing", br.UNBOUND),
        ("Renamed since", br.NOT_IN_FEATURES),
        (None, "error"),
    ]
    bad = found[0]
    assert bad["feature"] == "specs/features/run.feature"
    assert bad["line"] == 5
    assert bad["passed_steps"] == ["Given x"]
    out = found[1]
    assert out["test"] == "tests/acceptance/test_run.py::test_out[2]"
    assert out["location"] == "tests/acceptance/test_run.py:30"


def test_report_is_deterministic() -> None:
    again = br.report(
        list(reversed(EXPECTED)),
        br.parse_cucumber(CUCUMBER, "specs/features"),
        list(reversed(br.junit_cases(JUNIT))),
        features_dir="specs/features",
        paths=PATHS,
        exit_code=1,
    )
    assert json.dumps(again, sort_keys=True) == json.dumps(_report(), sort_keys=True)


def test_scenarios_passing_without_the_product_become_other_problems() -> None:
    full = {
        "summary": {"scenarios": 2, "passed": 2, "otherProblems": 0},
        "scenarios": [
            {
                "feature": "a.feature",
                "featurePath": "specs/features/a.feature",
                "scenario": "One",
                "line": 2,
                "status": "passed",
                "runs": [{"test": "tests/acceptance/test_a.py::test_one"}],
            },
            {
                "feature": "a.feature",
                "featurePath": "specs/features/a.feature",
                "scenario": "Two",
                "line": 5,
                "status": "passed",
                "runs": [{"test": "tests/acceptance/test_a.py::test_two"}],
            },
        ],
        "otherProblems": [],
    }
    marked = br.mark_passing_without_product(full, {("a.feature", "Two")})
    assert marked["summary"]["otherProblems"] == 1
    assert marked["summary"]["passesWithoutProduct"] == 1
    assert [(o["scenario"], o["status"]) for o in marked["otherProblems"]] == [
        ("Two", br.PASSES_WITHOUT_PRODUCT)
    ]
    assert full["otherProblems"] == []  # the input is left as it was
