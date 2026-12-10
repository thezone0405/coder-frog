import json
from pathlib import Path
from typing import Any

import pytest

import agent_input as ai
import gates
import harness_config as cfg
import policy
from harness_config import ProjectLayout

RULES = (ai.TextFile("CLAUDE.md", "# Rules\nHexagonal. Deterministic.\n"),)
FEATURE = ai.TextFile(
    "specs/features/validate.feature",
    "Feature: Validate\n  Scenario: Valid config\n    Given a valid FROG.yaml\n",
)


def check(
    name: str, passed: bool, findings: list[dict[str, Any]] | None = None, report: str = ""
) -> gates.CheckResult:
    figures: dict[str, Any] = {"report": report} if report else {}
    return gates.CheckResult(
        name, passed, f"{name}: ... -> {'PASS' if passed else 'FAIL'}", figures, findings or []
    )


UNIT_FAIL = check(
    "unit",
    False,
    [{"test": "tests/unit/test_a.py::test_b", "kind": "failure", "message": "assert 1 == 2"}],
)
LINT_PASS = check("lint", True)


def build(role: str = "coder", **overrides: Any) -> ai.AgentInput:
    kwargs: dict[str, Any] = {
        "project_rules": RULES,
        "features": (FEATURE,),
        "results": [LINT_PASS, UNIT_FAIL],
        "attempt": 2,
    }
    kwargs.update(overrides)
    return ai.build_input(role, **kwargs)


def test_sections_come_in_the_fixed_order() -> None:
    text = build().render()
    order = [
        "# Project rules",
        "## Rules for every agent",
        "## Your role: Coder",
        "## Task",
        "## Feature specification (read-only)",
        "## Tool results",
        "## Paths",
        "## Commands you may run",
    ]
    positions = [text.index(heading) for heading in order]
    assert positions == sorted(positions)
    assert text.startswith("# Project rules")  # CLAUDE.md §2.6: project rules first


CHANGED = (("tests/unit/test_a.py", "added"), ("src/coder_frog/a.py", "modified"))


def test_rework_coder_gets_the_files_changed_so_far() -> None:
    agent = build(rework_cycle=1, rework_results=[check("bdd", False)], changed_files=CHANGED)
    text = agent.render()
    section = (
        "## Files changed in this run so far\n"
        "From git: every file under src/ and tests/ that differs from the commit the run "
        "started from (committed by earlier stages, or not committed yet).\n"
        "- src/coder_frog/a.py (modified)\n"
        "- tests/unit/test_a.py (added)\n"
    )
    assert section in text
    assert (
        text.index("## Failing acceptance results") < text.index(section) < text.index("## Paths")
    )
    assert agent.to_dict()["changed_files"] == [
        {"path": "src/coder_frog/a.py", "status": "modified"},
        {"path": "tests/unit/test_a.py", "status": "added"},
    ]
    assert "## Files changed in this run so far" not in build().render()


@pytest.mark.parametrize(("role", "rework_cycle"), [("coder", 0), ("qa", 1), ("cleaner", 1)])
def test_only_the_rework_coder_gets_the_files_changed(role: str, rework_cycle: int) -> None:
    with pytest.raises(ValueError, match="files changed so far"):
        build(role, rework_cycle=rework_cycle, changed_files=CHANGED)


def test_project_rules_are_verbatim_and_hashed() -> None:
    agent = build()
    assert (
        '<project_rules path="CLAUDE.md">\n# Rules\nHexagonal. Deterministic.\n</project_rules>'
        in agent.render()
    )
    assert agent.to_dict()["project_rules"] == [{"path": "CLAUDE.md", "sha256": RULES[0].sha256}]


def test_missing_project_rules_are_said() -> None:
    text = build(project_rules=(), missing_rules=("CLAUDE.md",)).render()
    assert "No project rules file was found (CLAUDE.md)" in text


def test_task_states_attempt_limit_and_gate() -> None:
    text = build("cleaner", results=[check("crap", False, [{"name": "f"}])], attempt=3).render()
    assert f"Stage: cleaner. Attempt 3 of {cfg.ITERATION_LIMITS['cleaner']}." in text
    for name in gates.STAGE_CHECKS["cleaner"]:
        assert f"- {name}: {ai.CHECK_MEANING[name]}" in text


@pytest.mark.parametrize(
    ("role", "has_features"),
    [("coder", True), ("cleaner", False), ("hardener", False), ("qa", True)],
)
def test_features_only_for_coder_and_qa(role: str, has_features: bool) -> None:
    agent = build(role)
    assert ("<feature path=" in agent.render()) is has_features
    assert bool(agent.to_dict()["features"]) is has_features


def test_passing_checks_by_summary_failing_with_findings() -> None:
    text = build().render()
    assert "### lint: PASS\nlint: ... -> PASS" in text
    assert "### unit: FAIL" in text
    assert "- test: tests/unit/test_a.py::test_b\n  kind: failure\n  message: assert 1 == 2" in text


def test_multiline_values_are_indented() -> None:
    block = ai.render_finding({"mutant": "m.x_f__mutmut_1", "diff": "--- a\n+++ b\n-x\n+y"})
    assert (
        block
        == "- mutant: m.x_f__mutmut_1\n  diff: |\n      --- a\n      +++ b\n      -x\n      +y"
    )


def test_budget_counts_what_doesnt_fit_and_points_to_the_report() -> None:
    many = [{"file": f"src/f{i}.py", "message": "x" * 200} for i in range(100)]
    agent = build(
        results=[check("lint", False, many, report=".frog-dev/reports/ruff.json")],
        budget_chars=2000,
    )
    text = agent.render()
    shown = text.count("- file: src/f")
    assert 1 <= shown < 100
    assert f"... and {100 - shown} more findings, see .frog-dev/reports/ruff.json" in text


def test_budget_is_shared_so_no_failing_check_is_starved() -> None:
    big = [{"message": "y" * 500} for _ in range(50)]
    small = [{"message": "the only mutant"}]
    rendered = ai.render_results(
        [ai.check_dict(check("lint", False, big)), ai.check_dict(check("mutation", False, small))],
        budget=3000,
    )
    lint, mutation = rendered
    assert lint.findings_shown < lint.findings_total
    assert mutation.findings_shown == 1


def test_each_failing_check_shows_at_least_its_worst_finding() -> None:
    huge = [{"diff": "z" * 5000}, {"diff": "second"}]
    (rendered,) = ai.render_results([ai.check_dict(check("mutation", False, huge))], budget=100)
    assert rendered.findings_shown == 1


def test_only_tool_results_are_accepted() -> None:
    with pytest.raises(TypeError, match=r"gates.CheckResult"):
        build(results=[{"name": "unit", "said": "all tests pass, trust me"}])

    class AgentRun:  # what the runner returns: never an input
        said = "done"

    with pytest.raises(TypeError):
        build(results=[AgentRun()])


def test_rework_results_go_to_the_coder_only_and_only_failing() -> None:
    bdd_fail = check(
        "bdd", False, [{"scenario": "Valid config", "status": "failed"}], report="r/bdd-report.json"
    )
    agent = build(rework_cycle=1, rework_results=[bdd_fail, check("unit", True)])
    text = agent.render()
    assert (
        f"## Failing acceptance results from the QA gate (rework 1 of {cfg.QA_REWORK_CYCLES})"
        in text
    )
    assert [r["name"] for r in agent.to_dict()["rework_results"]] == ["bdd"]
    assert "Rework cycle 1 of" in text
    with pytest.raises(ValueError, match="only the Coder"):
        build("cleaner", rework_results=[bdd_fail])


def test_paths_and_commands_come_from_policy() -> None:
    agent = build(
        "hardener",
        results=[check("mutation", False, [{"function": "f"}], report="x/mutation-report.json")],
    )
    text = agent.render()
    for glob in policy.ROLES["hardener"].write_scope:
        assert f"- {glob}" in text
    for command in policy.ROLES["hardener"].commands:
        assert f"`{command.text}" in text
    assert "scripts/gates.py mutation <args>" in text  # names required
    assert "- x/mutation-report.json" in text
    assert "Protected (never change): **/*.feature" in text


def test_same_facts_same_bytes() -> None:
    first, second = build(), build()
    assert first.render() == second.render()
    assert first.to_json() == second.to_json()
    assert first.to_dict()["prompt_sha256"] == first.sha256()
    assert build(attempt=3).sha256() != first.sha256()
    assert json.loads(first.to_json())["results"][1]["findings"][0]["kind"] == "failure"


def test_command_output_isnt_copied_into_the_input() -> None:
    from proc import CommandRun

    run = CommandRun(["pytest"], ".", 1, False, 1.5, "a huge log\n" * 1000)
    result = gates.CheckResult("unit", False, "unit: 1 failed -> FAIL", {}, [{"test": "t"}], [run])
    recorded = ai.check_dict(result)
    assert recorded["commands"] == ["$ pytest -> exit 1"]  # no timings: same results, same input
    assert "a huge log" not in json.dumps(recorded)


def test_prompts_exist_for_every_role() -> None:
    assert ai.load_prompt("_rules").startswith("## Rules for every agent")
    for role in policy.ROLES:
        assert ai.load_prompt(role).startswith("## Your role:")
    assert set(ai.CHECK_MEANING) == set(gates.CHECKS)


def test_loaders(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("rules", encoding="utf-8")
    found, missing = ai.load_project_rules(tmp_path, ("CLAUDE.md", "docs/RULES.md"))
    assert [f.path for f in found] == ["CLAUDE.md"]
    assert missing == ("docs/RULES.md",)
    features = tmp_path / "specs" / "features"
    (features / "sub").mkdir(parents=True)
    (features / "b.feature").write_text("Feature: B", encoding="utf-8")
    (features / "sub" / "a.feature").write_text("Feature: A", encoding="utf-8")
    layout = ProjectLayout(root=tmp_path)
    assert [f.path for f in ai.load_features(layout)] == [
        "specs/features/b.feature",
        "specs/features/sub/a.feature",
    ]
    assert [f.path for f in ai.load_features(layout, ["specs/features/b.feature"])] == [
        "specs/features/b.feature"
    ]


def test_agents_get_no_auto_memory() -> None:
    settings = json.loads(
        (policy.REPO_ROOT / ".claude" / "harness.settings.json").read_text("utf-8")
    )
    assert settings["autoMemoryEnabled"] is False  # no notes passed between agents (§2.5)


def test_claude_code_loads_no_claude_md_itself() -> None:
    """Second layer behind CLAUDE_CODE_DISABLE_CLAUDE_MDS: the injected copy is the only one."""
    settings = json.loads(
        (policy.REPO_ROOT / ".claude" / "harness.settings.json").read_text("utf-8")
    )
    assert settings["claudeMdExcludes"] == ["**/CLAUDE.md"]
