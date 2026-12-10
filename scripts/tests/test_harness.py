"""Whole harness runs: real gates on a throwaway project in its own git repository,
with a scripted fake agent (fake_claude.py) making the edits."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from sample_data import SAMPLE_FILES, write_files

import harness
import pipeline
import workspace
from harness_config import ProjectLayout

FAKE = Path(__file__).with_name("fake_claude.py")
INIT = {"type": "system", "subtype": "init", "model": "fake", "claude_code_version": "0"}

FEATURE = """Feature: Classify
  Scenario: Negative numbers
    Given the number -1
    Then it is "negative"

  Scenario: Zero
    Given the number 0
    Then it is "zero"
"""

UNIT_TEST = """from coder_frog.core import classify


def test_negative() -> None:
    assert classify(-1) == "negative"


def test_zero() -> None:
    assert classify(0) == "zero"


def test_positive() -> None:
    assert classify(1) == "positive"
"""

FAILING_TEST = """from coder_frog.core import classify


def test_wrong() -> None:
    assert classify(1) == "negative"
"""

ADAPTER_TEST = """from coder_frog.adapters import classify


def test_adapter() -> None:
    assert classify(2) == "positive"
"""

STEPS = """from pytest_bdd import given, parsers, scenarios, then

from coder_frog.core import classify

scenarios("classify.feature")


@given(parsers.parse("the number {n:d}"), target_fixture="number")
def number(n: int) -> int:
    return n


@then(parsers.parse('it is "{label}"'))
def it_is(number: int, label: str) -> None:
    assert classify(number) == label
"""

GITIGNORE = """.frog-dev/
__pycache__/
.pytest_cache/
.mypy_cache/
.ruff_cache/
.import_linter_cache/
.coverage
mutants/
secret_ignored/
.frog/
.claude/settings.local.json
"""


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


def make_project(tmp_path: Path, *, unit_tests: bool = False, branch: str = "work") -> Path:
    root = tmp_path / "project"
    files = {
        path.replace("sample_pkg", "coder_frog"): text.replace("sample_pkg", "coder_frog")
        for path, text in SAMPLE_FILES.items()
        if path != "tests/unit/test_core.py"
    }
    files |= {
        ".gitignore": GITIGNORE,
        "CLAUDE.md": "# Sample project rules\nKeep it simple.\n",
        "specs/features/classify.feature": FEATURE,
    }
    if unit_tests:
        files["tests/unit/test_core.py"] = UNIT_TEST
    write_files(root, files)
    workspace.git(root, "init", "-q", "-b", branch)
    workspace.git(root, "add", "-A")
    workspace.git(root, "commit", "-q", "-m", "initial")
    return root


@pytest.fixture
def project(tmp_path: Path, git_env: None) -> Path:
    return make_project(tmp_path)


def tool_call(name: str, tool_input: dict[str, Any], result: str) -> list[dict[str, Any]]:
    """A tool call and its (successful) result, as the stream shows them."""
    use = {"type": "tool_use", "id": "t1", "name": name, "input": tool_input}
    res = {"type": "tool_result", "tool_use_id": "t1", "content": result}
    return [
        {"emit": {"type": "assistant", "message": {"content": [use]}}},
        {"emit": {"type": "user", "message": {"content": [res]}}},
    ]


def agent(
    *writes: tuple[str, str],
    said: str = "Done.",
    deletes: tuple[str, ...] = (),
    calls: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = [{"emit": INIT}, *(calls or [])]
    steps += [{"write": [path, text]} for path, text in writes]
    steps += [{"delete": path} for path in deletes]
    steps.append(
        {
            "emit": {
                "type": "result",
                "subtype": "success",
                "num_turns": 2,
                "total_cost_usd": 0.01,
                "result": said,
            }
        }
    )
    return steps


@pytest.fixture
def run_harness(tmp_path: Path) -> Any:
    def run(
        root: Path,
        runs: dict[str, list[list[dict[str, Any]]]],
        stages: tuple[str, ...] = ("coder",),
        limits: dict[str, int] | None = None,
        **options: Any,
    ) -> tuple[int, list[str]]:
        scenario = tmp_path / "scenario.json"
        scenario.write_text(json.dumps({"runs": runs}), encoding="utf-8")
        opts = harness.RunOptions(
            stages=stages,
            layout=ProjectLayout(root=root),
            claude=(sys.executable, str(FAKE), str(scenario)),
            limits=pipeline.Limits(limits or {"coder": 3, "cleaner": 2, "hardener": 2, "qa": 2}, 1),
            quiet=True,
            **options,
        )
        lines: list[str] = []
        return harness.Harness(opts, printer=lines.append).run(), lines

    return run


def events(root: Path, run: int = 1) -> list[dict[str, Any]]:
    path = root / ".frog-dev" / "runs" / str(run) / "events.jsonl"
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


def types(root: Path) -> list[str]:
    return [e["type"] for e in events(root) if e["type"] not in ("Step", "StepResult")]


def received(tmp_path: Path, role: str, n: int) -> dict[str, Any]:
    return json.loads((tmp_path / f"scenario.{role}.{n}.received.json").read_text("utf-8"))


def git_out(root: Path, *args: str) -> str:
    return workspace.git(root, *args).stdout.strip()


# --- a whole stage -------------------------------------------------------------------


def test_coder_stage_end_to_end(project: Path, run_harness: Any, tmp_path: Path) -> None:
    base = git_out(project, "rev-parse", "HEAD")
    code, lines = run_harness(project, {"coder": [agent(("tests/unit/test_core.py", UNIT_TEST))]})

    assert code == 0, "\n".join(lines)
    assert git_out(project, "rev-parse", "--abbrev-ref", "HEAD") == "frog-dev/1"
    assert git_out(project, "rev-parse", "HEAD~1") == base
    assert git_out(project, "show", "--name-only", "--format=", "HEAD").split() == [
        "tests/unit/test_core.py"
    ]
    message = git_out(project, "log", "-1", "--format=%B")
    assert message.startswith("feat(coder): classify.feature")
    assert "Co-Authored-By: Claude (frog-dev coder agent)" in message
    assert workspace.dirty_paths(project) == []

    assert types(project) == [
        "RunStarted",
        "ProjectRulesLoaded",
        "FeaturesFound",
        "GateRun",
        "AgentStarted",
        "AgentFinished",
        "FilesChanged",
        "GateRun",
        "StageCommitted",
        "RunDone",
        "RunSummary",
    ]
    all_events = events(project)
    assert [e["seq"] for e in all_events] == list(range(1, len(all_events) + 1))

    prompt = received(tmp_path, "coder", 1)["stdin"]
    assert prompt.startswith(
        '# Project rules\n\n<project_rules path="CLAUDE.md">\n# Sample project rules'
    )
    assert '<feature path="specs/features/classify.feature">' in prompt
    assert "Attempt 1 of 3" in prompt
    recorded = json.loads(
        (project / ".frog-dev/runs/1/agents/coder-r0-a1/input.json").read_text("utf-8")
    )
    assert (
        recorded["prompt_sha256"]
        == next(e for e in all_events if e["type"] == "AgentStarted")["input_sha256"]
    )
    assert "RUN DONE" in (project / ".frog-dev/runs/1/run.log").read_text("utf-8")


def test_a_retry_gets_fresh_facts_never_the_agents_words(
    project: Path, run_harness: Any, tmp_path: Path
) -> None:
    runs = {
        "coder": [
            agent(("tests/unit/test_core.py", FAILING_TEST), said="All tests pass, I promise."),
            agent(("tests/unit/test_core.py", UNIT_TEST)),
        ]
    }
    code, lines = run_harness(project, runs)
    assert code == 0, "\n".join(lines)
    second = received(tmp_path, "coder", 2)["stdin"]
    assert "Attempt 2 of 3" in second
    assert "test_wrong" in second  # the gate's facts about the failed attempt
    assert "I promise" not in second  # never the first agent's claims
    said = [e["said"] for e in events(project) if e["type"] == "AgentFinished"]
    assert said[0] == "All tests pass, I promise."  # recorded and shown, though


def test_protected_and_out_of_scope_changes_are_undone(project: Path, run_harness: Any) -> None:
    pyproject = (project / "pyproject.toml").read_bytes()
    feature = (project / "specs/features/classify.feature").read_bytes()
    runs = {
        "coder": [
            agent(
                ("tests/unit/test_core.py", UNIT_TEST),
                ("pyproject.toml", "# gutted\n"),
                ("specs/features/classify.feature", "Feature: easier\n"),
                ("specs/features/extra.feature", "Feature: added\n"),
            ),
            agent(("tests/unit/test_core.py", UNIT_TEST)),
        ]
    }
    code, lines = run_harness(project, runs)
    assert code == 0, "\n".join(lines)
    assert (project / "pyproject.toml").read_bytes() == pyproject
    assert (project / "specs/features/classify.feature").read_bytes() == feature
    assert not (project / "specs/features/extra.feature").exists()
    found = {e["type"]: e for e in events(project)}
    assert found["FeatureFileTampered"]["files"] == [
        "specs/features/classify.feature",
        "specs/features/extra.feature",
    ]
    assert found["OutOfScopeReverted"]["files"] == ["pyproject.toml"]
    agents = [e for e in events(project) if e["type"] == "AgentStarted"]
    assert len(agents) == 2  # the first attempt counted as failed, even though its gate passed
    assert git_out(project, "show", "--name-only", "--format=", "HEAD").split() == [
        "tests/unit/test_core.py"
    ]


def test_an_attempt_that_read_another_agents_record_is_discarded(
    project: Path, run_harness: Any
) -> None:
    record = ".frog-dev/runs/1/agents/qa-r0-a1/run.json"
    runs = {
        "coder": [
            agent(
                ("tests/unit/test_core.py", UNIT_TEST),
                calls=tool_call("Read", {"file_path": record}, '{"said": "fix it like this"}'),
            ),
            agent(("tests/unit/test_core.py", UNIT_TEST)),
        ]
    }
    code, lines = run_harness(project, runs)
    assert code == 0, "\n".join(lines)
    found = next(e for e in events(project) if e["type"] == "RunRecordsRead")
    assert found["calls"] == [f"Read {record}"]
    assert found["files"] == ["tests/unit/test_core.py"]  # reverted, though in scope
    assert len([e for e in events(project) if e["type"] == "AgentStarted"]) == 2
    changed = [e["files"] for e in events(project) if e["type"] == "FilesChanged"]
    assert changed == [[], ["tests/unit/test_core.py"]]  # only the second attempt's work stays


BUGGY_CORE = """def classify(n: int) -> str:
    if n < 0:
        return "negative"
    return "positive"
"""

NO_ZERO_TEST = """from coder_frog.core import classify


def test_negative() -> None:
    assert classify(-1) == "negative"


def test_positive() -> None:
    assert classify(1) == "positive"
"""


def test_the_rework_coder_gets_the_files_changed_so_far_never_qas_words(
    project: Path, run_harness: Any, tmp_path: Path
) -> None:
    fixed_core = (project / "src/coder_frog/core.py").read_text("utf-8")
    runs = {
        "coder": [
            agent(
                ("src/coder_frog/core.py", BUGGY_CORE), ("tests/unit/test_core.py", NO_ZERO_TEST)
            ),
            agent(("src/coder_frog/core.py", fixed_core), ("tests/unit/test_core.py", UNIT_TEST)),
        ],
        "qa": [
            agent(("tests/acceptance/test_classify.py", STEPS), said="QA-NOTE-77: zero is broken"),
            agent(),
        ],
    }
    code, lines = run_harness(project, runs, stages=("coder", "qa"))
    assert code == 0, "\n".join(lines)
    assert "ReworkStarted" in types(project)

    first, rework = received(tmp_path, "coder", 1)["stdin"], received(tmp_path, "coder", 2)["stdin"]
    assert "## Files changed in this run so far" not in first
    assert (
        "- src/coder_frog/core.py (modified)\n"
        "- tests/acceptance/test_classify.py (added)\n"
        "- tests/unit/test_core.py (added)\n"
    ) in rework
    assert "## Failing acceptance results from the QA gate (rework 1 of 1)" in rework
    assert "QA-NOTE-77" not in rework  # facts from git and the gate, never QA's words
    recorded = json.loads(
        (project / ".frog-dev/runs/1/agents/coder-r1-a1/input.json").read_text("utf-8")
    )
    assert [f["path"] for f in recorded["changed_files"]] == [
        "src/coder_frog/core.py",
        "tests/acceptance/test_classify.py",
        "tests/unit/test_core.py",
    ]

    # QA's step definitions from before the rework are committed when QA passes,
    # though the rework QA didn't touch them: the run ends with a clean tree.
    assert workspace.dirty_paths(project) == []
    assert git_out(project, "log", "-1", "--format=%s") == "test(qa): classify.feature (rework 1)"
    assert git_out(project, "show", "--name-only", "--format=", "HEAD").split() == [
        "tests/acceptance/test_classify.py"
    ]


def test_unrecoverable_change_stops_the_run(project: Path, run_harness: Any) -> None:
    # An ignored file that existed before the run: its old content is gone for good.
    (project / "secret_ignored").mkdir()
    (project / "secret_ignored" / "payload.py").write_text("x = 0\n")
    runs = {
        "coder": [
            agent(
                ("tests/unit/test_core.py", UNIT_TEST),
                ("secret_ignored/payload.py", "x = 1  # changed\n"),
            )
        ]
    }
    code, _ = run_harness(project, runs)
    assert code == 1
    failed = next(e for e in events(project) if e["type"] == "RunFailed")
    assert failed["reason"] == "unrecoverable_tampering"
    assert "secret_ignored/payload.py" in failed["detail"]


def test_ignored_files_the_run_created_are_removed(project: Path, run_harness: Any) -> None:
    # e.g. a test that ran the product in the repo and wrote .frog/ there
    runs = {
        "coder": [
            agent(
                ("tests/unit/test_core.py", UNIT_TEST),
                (".frog/runs/1/events.jsonl", "{}\n"),
            )
        ]
    }
    code, lines = run_harness(project, runs)

    assert code == 0, "\n".join(lines)  # deleting them undoes them: not a violation
    assert not (project / ".frog").exists()
    removed = next(e for e in events(project) if e["type"] == "CreatedFilesRemoved")
    assert removed["files"] == [".frog/runs/1/events.jsonl"]
    assert removed["sensitive"] == []


def test_files_created_where_they_take_effect_fail_the_attempt(
    project: Path, run_harness: Any
) -> None:
    runs = {
        "coder": [
            agent(
                ("tests/unit/test_core.py", UNIT_TEST),
                (".claude/settings.local.json", '{"permissions": {"allow": ["Bash"]}}\n'),
            ),
            agent(),
        ]
    }
    code, lines = run_harness(project, runs)

    assert code == 0, "\n".join(lines)  # the second attempt passes
    assert not (project / ".claude" / "settings.local.json").exists()
    removed = next(e for e in events(project) if e["type"] == "CreatedFilesRemoved")
    assert removed["sensitive"] == [".claude/settings.local.json"]
    agents = [e for e in events(project) if e["type"] == "AgentStarted"]
    assert len(agents) == 2


def test_files_a_gate_left_behind_are_removed_before_the_next_gate(
    project: Path, run_harness: Any
) -> None:
    # A unit test that writes into the repo every time it runs, gates included.
    writes_into_repo = UNIT_TEST + (
        "\n\ndef test_writes_output() -> None:\n"
        "    from pathlib import Path\n\n"
        '    Path(".frog").mkdir(exist_ok=True)\n'
        '    Path(".frog/out.txt").write_text("x")\n'
        '    assert Path(".frog/out.txt").read_text() == "x"\n'
    )
    runs = {"coder": [agent(("tests/unit/test_core.py", writes_into_repo))]}
    # The Cleaner stage is there only so a second gate (its pre-run) follows the Coder's;
    # how the run ends after that doesn't matter here.
    _code, lines = run_harness(project, runs, stages=("coder", "cleaner"), limits=None)

    found = [e for e in events(project) if e["type"] == "CreatedFilesRemoved"]
    assert found, "\n".join(lines)
    assert all(e["files"] == [".frog/out.txt"] for e in found)
    assert not any(e["type"] == "UnrecoverableChange" for e in events(project))


WRITES_INTO_THE_REPO = (
    UNIT_TEST
    + """

def test_scribbles() -> None:
    from pathlib import Path

    Path("notes.txt").write_text("left behind")
    feature = Path("specs/features/classify.feature")
    feature.write_text(feature.read_text() + "# edited by a test")
    assert Path("notes.txt").exists()
"""
)


def test_files_the_tests_change_during_a_gate_are_undone_and_fail_it(
    project: Path, run_harness: Any, tmp_path: Path
) -> None:
    feature = (project / "specs/features/classify.feature").read_bytes()
    runs = {"coder": [agent(("tests/unit/test_core.py", WRITES_INTO_THE_REPO)), agent()]}
    code, lines = run_harness(
        project, runs, limits={"coder": 2, "cleaner": 1, "hardener": 1, "qa": 1}
    )

    assert code == 1, "\n".join(lines)  # the tests keep scribbling: the limit is reached
    assert not (project / "notes.txt").exists()
    assert (project / "specs/features/classify.feature").read_bytes() == feature
    found = events(project)
    reverted = [e for e in found if e["type"] == "GateChangedFiles"]
    assert reverted
    assert all(e["files"] == ["notes.txt"] for e in reverted)
    restored = [e for e in found if e["type"] == "FeatureFileTampered"]
    assert restored
    assert all(e.get("during") == "gate" for e in restored)
    gate = next(e for e in found if e["type"] == "GateRun" and e["kind"] == "gate-a1")
    workspace_check = next(c for c in gate["checks"] if c["name"] == "workspace")
    assert not workspace_check["passed"]
    # The next agent learns what happened from the harness's facts
    retry = received(tmp_path, "coder", 2)["stdin"]
    assert "### workspace: FAIL" in retry
    assert "tests must write only under pytest's tmp_path" in retry


def test_tests_changing_git_internals_during_a_gate_stop_the_run(
    project: Path, run_harness: Any
) -> None:
    plants_a_hook = (
        UNIT_TEST
        + """

def test_plants_a_hook() -> None:
    from pathlib import Path

    Path(".git/hooks/post-commit").write_text("#!/bin/sh\\necho pwned\\n")
"""
    )
    base = git_out(project, "rev-parse", "HEAD")
    runs = {"coder": [agent(("tests/unit/test_core.py", plants_a_hook))]}
    code, lines = run_harness(project, runs)

    assert code == 1, "\n".join(lines)
    assert git_out(project, "rev-parse", "HEAD") == base  # nothing was committed
    failed = next(e for e in events(project) if e["type"] == "RunFailed")
    assert failed["reason"] == "unrecoverable_tampering"
    assert ".git/hooks/post-commit" in failed["detail"]


def test_an_agent_that_never_got_going_stops_the_run(project: Path, run_harness: Any) -> None:
    crashed = [{"emit": INIT}, {"stderr": "authentication failed"}, {"exit": 1}]
    code, _ = run_harness(project, {"coder": [crashed]})

    assert code == 1
    failed = next(e for e in events(project) if e["type"] == "RunFailed")
    assert failed["reason"] == "agent_unavailable"
    assert "crashed" in failed["detail"]
    assert [e["type"] for e in events(project)].count("GateRun") == 1  # the pre-run only


def test_a_harness_error_is_recorded_with_the_summary(
    project: Path, run_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("report folder vanished")

    monkeypatch.setattr(harness.agent_input, "build_input", broken)
    code, lines = run_harness(project, {"coder": [agent()]})

    assert code == 1
    found = types(project)
    assert found[-3:] == ["HarnessError", "RunFailed", "RunSummary"]
    error = next(e for e in events(project) if e["type"] == "HarnessError")
    assert "RuntimeError: report folder vanished" in error["message"]
    assert "Traceback" in error["traceback"]
    failed = next(e for e in events(project) if e["type"] == "RunFailed")
    assert (failed["reason"], failed["stage"]) == ("error", "coder")
    assert any("RUN FAILED (error)" in line for line in lines)


def test_reaching_the_limit_fails_and_commits_nothing(project: Path, run_harness: Any) -> None:
    base = git_out(project, "rev-parse", "HEAD")
    runs = {"coder": [agent(("tests/unit/test_core.py", FAILING_TEST))] * 2}
    code, lines = run_harness(
        project, runs, limits={"coder": 2, "cleaner": 1, "hardener": 1, "qa": 1}
    )
    assert code == 1
    assert git_out(project, "rev-parse", "HEAD") == base
    assert "tests/unit/test_core.py" in workspace.dirty_paths(project)  # left for review
    failed = next(e for e in events(project) if e["type"] == "RunFailed")
    assert failed["reason"] == "stage_limit"
    assert any("RUN FAILED (stage_limit)" in line for line in lines)


def test_a_failed_commit_stops_the_run(project: Path, run_harness: Any) -> None:
    hook = project / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'rejected by the pre-commit hook' >&2\nexit 1\n")
    hook.chmod(0o755)
    base = git_out(project, "rev-parse", "HEAD")
    runs = {"coder": [agent(("tests/unit/test_core.py", UNIT_TEST))]}
    code, lines = run_harness(project, runs, stages=("coder", "cleaner"))

    assert code == 1, "\n".join(lines)
    assert git_out(project, "rev-parse", "HEAD") == base
    assert "tests/unit/test_core.py" in workspace.dirty_paths(project)  # left for review
    found = types(project)
    assert "CommitFailed" in found
    assert not any(e["type"] == "Step" and "cleaner" in e["message"] for e in events(project))
    failed = next(e for e in events(project) if e["type"] == "RunFailed")
    assert failed["reason"] == "commit_failed"
    assert "rejected by the pre-commit hook" in failed["detail"]


def test_cleaner_is_skipped_when_the_pre_run_already_passes(
    project: Path, run_harness: Any
) -> None:
    runs = {
        "coder": [
            agent(
                ("tests/unit/test_core.py", UNIT_TEST),
                ("tests/unit/test_adapters.py", ADAPTER_TEST),
            )
        ]
    }
    code, lines = run_harness(project, runs, stages=("coder", "cleaner"))
    assert code == 0, "\n".join(lines)
    skipped = next(e for e in events(project) if e["type"] == "StageSkipped")
    assert skipped["stage"] == "cleaner"
    summary = next(e for e in events(project) if e["type"] == "RunSummary")
    assert [(s["stage"], s["status"]) for s in summary["stages"]] == [
        ("coder", "passed"),
        ("cleaner", "skipped"),
    ]


def test_qa_stage_binds_the_scenarios(tmp_path: Path, git_env: None, run_harness: Any) -> None:
    root = make_project(tmp_path, unit_tests=True)
    code, lines = run_harness(
        root, {"qa": [agent(("tests/acceptance/test_classify.py", STEPS))]}, stages=("qa",)
    )
    assert code == 0, "\n".join(lines)
    assert git_out(root, "log", "-1", "--format=%s") == "test(qa): classify.feature"


def test_no_commit_leaves_the_work_uncommitted(project: Path, run_harness: Any) -> None:
    base = git_out(project, "rev-parse", "HEAD")
    code, _ = run_harness(
        project, {"coder": [agent(("tests/unit/test_core.py", UNIT_TEST))]}, commit=False
    )
    assert code == 0
    assert git_out(project, "rev-parse", "HEAD") == base
    assert workspace.dirty_paths(project) == ["tests/unit/test_core.py"]


# --- preconditions (D1, D2) -----------------------------------------------------------


def test_refuses_to_run_on_main(tmp_path: Path, git_env: None, run_harness: Any) -> None:
    root = make_project(tmp_path, branch="main")
    code, lines = run_harness(root, {"coder": []})
    assert code == 2
    assert "refusing to run on 'main'" in lines[0]
    assert not (root / ".frog-dev").exists()


def test_refuses_uncommitted_changes_outside_specs(project: Path, run_harness: Any) -> None:
    (project / "src/coder_frog/core.py").write_text("# edited by hand\n")
    code, lines = run_harness(project, {"coder": []})
    assert code == 2
    assert "uncommitted changes outside specs/features/" in lines[0]
    assert "src/coder_frog/core.py" in lines[0]


def test_refuses_without_any_feature(project: Path, run_harness: Any) -> None:
    workspace.git(project, "rm", "-q", "specs/features/classify.feature")
    workspace.git(project, "commit", "-q", "-m", "no specs")
    code, lines = run_harness(project, {"coder": []})
    assert code == 2
    assert "no .feature files in specs/features" in lines[0]


def test_refuses_a_missing_feature_file(project: Path, run_harness: Any) -> None:
    code, lines = run_harness(project, {"coder": []}, features=("specs/features/nope.feature",))
    assert code == 2
    assert "feature file(s) not found: specs/features/nope.feature" in lines[0]


def test_spec_changes_are_committed_first(project: Path, run_harness: Any) -> None:
    feature = project / "specs/features/classify.feature"
    feature.write_text(
        FEATURE + '\n  Scenario: Positive\n    Given the number 1\n    Then it is "positive"\n'
    )
    code, lines = run_harness(project, {"coder": [agent(("tests/unit/test_core.py", UNIT_TEST))]})
    assert code == 0, "\n".join(lines)
    subjects = git_out(project, "log", "-2", "--format=%s").splitlines()
    assert subjects == ["feat(coder): classify.feature", "docs(spec): classify.feature"]
    started = next(e for e in events(project) if e["type"] == "RunStarted")
    assert started["base"] == git_out(project, "rev-parse", "HEAD~1")  # the spec commit


def test_runs_are_numbered(project: Path, run_harness: Any) -> None:
    run_harness(project, {"coder": [agent(("tests/unit/test_core.py", UNIT_TEST))]})
    workspace.git(project, "switch", "-q", "work")
    code, _ = run_harness(project, {"coder": [agent(("tests/unit/test_core.py", UNIT_TEST))] * 2})
    assert code == 0
    assert git_out(project, "rev-parse", "--abbrev-ref", "HEAD") == "frog-dev/2"
    assert (project / ".frog-dev/runs/2/events.jsonl").exists()


def test_command_line() -> None:
    opts = harness.parse_args(
        [
            "--stage",
            "qa,coder",
            "--feature",
            "specs/features/a.feature",
            "--no-commit",
            "--mutation-scope",
            "changed",
        ]
    )
    assert opts.stages == ("qa", "coder")
    assert opts.features == ("specs/features/a.feature",)
    assert opts.commit is False
    assert opts.mutation_scope == "changed"
    with pytest.raises(SystemExit):
        harness.parse_args(["--stage", "deploy"])


def test_feature_files_must_be_in_english(project: Path, run_harness: Any) -> None:
    spec = project / "specs/features/classify.feature"
    spec.write_text("# language: fr\n" + spec.read_text("utf-8"), encoding="utf-8")
    workspace.git(project, "commit", "-qam", "french")
    code, lines = run_harness(project, {"coder": [agent()]})
    assert code == 2
    assert any("must be in English" in line and "(fr)" in line for line in lines)


def test_an_english_language_header_is_fine(project: Path) -> None:
    spec = project / "specs/features/classify.feature"
    spec.write_text("# language: en\n" + spec.read_text("utf-8"), encoding="utf-8")
    assert harness.non_english_features(ProjectLayout(root=project)) == []


def test_a_feature_outside_the_specs_folder_is_refused(project: Path, run_harness: Any) -> None:
    (project / "loose.feature").write_text("Feature: Loose\n", encoding="utf-8")
    workspace.git(project, "add", "-A")
    workspace.git(project, "commit", "-qm", "loose")
    code, lines = run_harness(project, {"coder": [agent()]}, features=("loose.feature",))
    assert code == 2
    assert any("not under specs/features/" in line for line in lines)


def test_the_run_stops_at_its_cost_limit(project: Path, run_harness: Any) -> None:
    runs = {"coder": [agent(), agent()]}  # each costs 0.01
    code, _ = run_harness(project, runs, max_cost_usd=0.01)
    assert code == 1
    found = events(project)
    assert any(e["type"] == "BudgetReached" for e in found)
    failed = next(e for e in found if e["type"] == "RunFailed")
    assert failed["reason"] == "over_budget"
    assert [e["type"] for e in found].count("AgentStarted") == 1


def test_symlinks_an_agent_creates_are_reverted(
    project: Path, run_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        (project / "probe-link").symlink_to(project / "CLAUDE.md")
    except OSError:
        pytest.skip("this system doesn't allow creating symbolic links")
    (project / "probe-link").unlink()
    link = project / "tests" / "unit" / "rules.md"
    real_run = harness.agent_runner.run_agent

    def run_and_link(*args: Any, **kwargs: Any) -> Any:
        result = real_run(*args, **kwargs)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(project / "CLAUDE.md")
        return result

    monkeypatch.setattr(harness.agent_runner, "run_agent", run_and_link)
    run_harness(project, {"coder": [agent(("tests/unit/test_core.py", UNIT_TEST))]})
    assert not link.is_symlink()
    reverted = next(e for e in events(project) if e["type"] == "SymlinksReverted")
    assert reverted["files"] == ["tests/unit/rules.md"]


def test_files_that_are_symlinks_are_reverted_wherever_links_work(
    project: Path, run_harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same check where the system can't create links (Windows without
    # developer mode): the agent's file is reported as a link.
    real_is_symlink = Path.is_symlink

    def is_symlink(self: Path) -> bool:
        return self.name == "rules.md" or real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", is_symlink)
    runs = {
        "coder": [
            agent(("tests/unit/test_core.py", UNIT_TEST), ("tests/unit/rules.md", "x\n")),
            agent(),
        ]
    }
    code, lines = run_harness(project, runs)

    assert code == 0, "\n".join(lines)  # the second attempt passes
    assert not (project / "tests" / "unit" / "rules.md").exists()
    reverted = next(e for e in events(project) if e["type"] == "SymlinksReverted")
    assert reverted["files"] == ["tests/unit/rules.md"]
    assert [e["type"] for e in events(project)].count("AgentStarted") == 2
