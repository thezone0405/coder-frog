"""The pipeline's decision table, and that the same results always give the same steps."""

import pytest

import pipeline as p

LIMITS = p.Limits(iterations={"coder": 3, "cleaner": 2, "hardener": 2, "qa": 2}, rework_cycles=2)
PASS = p.GateFacts(passed=True)


def fail(*checks: str, **bdd: int) -> p.GateFacts:
    return p.GateFacts(passed=False, failed_checks=checks, **bdd)


CLEAN = p.WorkspaceChecked(clean=True)
AGENT = p.AgentDone("finished")


def play(results: list[p.Result], stages: tuple[str, ...] = p.STAGES) -> list[p.Step]:
    state = p.start(stages, LIMITS)
    steps = [state.step]
    for result in results:
        state = p.next_step(state, result)
        steps.append(state.step)
    return steps


def attempt(gate: p.GateFacts, workspace: p.WorkspaceChecked = CLEAN) -> list[p.Result]:
    return [AGENT, workspace, p.GateDone(gate)]


HAPPY = [
    p.PreRunDone(fail("unit")),
    *attempt(PASS),
    p.CommitDone(),
    p.PreRunDone(fail("crap")),
    *attempt(PASS),
    p.CommitDone(),
    p.PreRunDone(PASS),
    p.SkipDone(),
    p.PreRunDone(fail("bdd", bdd_unbound=1)),
    *attempt(PASS),
    p.CommitDone(),
]


def test_happy_path() -> None:
    steps = play(HAPPY)
    assert steps == [
        p.PreRun("coder"),
        p.RunAgent("coder", 1, 0),
        p.CheckWorkspace("coder", 1),
        p.Gate("coder", 1),
        p.Commit("coder", 0),
        p.PreRun("cleaner"),
        p.RunAgent("cleaner", 1, 0),
        p.CheckWorkspace("cleaner", 1),
        p.Gate("cleaner", 1),
        p.Commit("cleaner", 0),
        p.PreRun("hardener"),
        p.Skip("hardener", "the pre-run already passes the gate"),
        p.PreRun("qa"),
        p.RunAgent("qa", 1, 0),
        p.CheckWorkspace("qa", 1),
        p.Gate("qa", 1),
        p.Commit("qa", 0),
        p.Done(),
    ]


def test_same_results_same_steps() -> None:
    assert play(HAPPY) == play(list(HAPPY))


def test_coder_and_qa_are_never_skipped() -> None:
    assert play([p.PreRunDone(PASS)])[-1] == p.RunAgent("coder", 1, 0)
    assert play([p.PreRunDone(PASS)], stages=("qa",))[-1] == p.RunAgent("qa", 1, 0)
    assert play([p.PreRunDone(PASS)], stages=("cleaner",))[-1] == p.Skip(
        "cleaner", "the pre-run already passes the gate"
    )


def test_gate_failure_retries_with_a_new_agent_until_the_limit() -> None:
    results = [
        p.PreRunDone(fail("unit")),
        *attempt(fail("unit")),
        *attempt(fail("lint")),
        *attempt(fail("unit")),
    ]
    steps = play(results, stages=("coder",))
    assert [s for s in steps if isinstance(s, p.RunAgent)] == [
        p.RunAgent("coder", 1, 0),
        p.RunAgent("coder", 2, 0),
        p.RunAgent("coder", 3, 0),
    ]
    last = steps[-1]
    assert isinstance(last, p.Fail)
    assert last.reason == "stage_limit"
    assert "3/3 attempts" in last.detail


def test_the_agents_outcome_doesnt_change_the_decision() -> None:
    for outcome in ("finished", "max_turns", "timed_out", "crashed"):
        steps = play([p.PreRunDone(fail("unit")), p.AgentDone(outcome)], stages=("coder",))
        assert steps[-1] == p.CheckWorkspace("coder", 1)  # the gate decides, always


@pytest.mark.parametrize(
    "done",
    [
        p.AgentDone("could_not_start", detail="could not start: claude not found"),
        p.AgentDone("crashed", tool_calls=0, detail="crashed in 2s"),
        p.AgentDone("failed", tool_calls=0, detail="failed, 0 turns in 1s"),
    ],
)
def test_an_agent_that_never_got_going_stops_the_run(done: p.AgentDone) -> None:
    steps = play([p.PreRunDone(fail("unit")), done], stages=("coder",))
    assert steps[-1] == p.Fail(
        "agent_unavailable", "coder", f"coder: the agent never got going ({done.detail})"
    )


@pytest.mark.parametrize(
    "done",
    [p.AgentDone("crashed", tool_calls=3), p.AgentDone("timed_out", tool_calls=0)],
)
def test_an_agent_that_did_work_is_an_attempt_however_it_ended(done: p.AgentDone) -> None:
    steps = play([p.PreRunDone(fail("unit")), done], stages=("coder",))
    assert steps[-1] == p.CheckWorkspace("coder", 1)


def test_violation_fails_the_attempt_even_if_the_gate_passes() -> None:
    violation = p.WorkspaceChecked(clean=False, detail="README.md restored")
    steps = play([p.PreRunDone(fail("unit")), *attempt(PASS, violation)], stages=("coder",))
    assert steps[-2] == p.Gate("coder", 1, after_violation=True)  # facts for the next agent
    assert steps[-1] == p.RunAgent("coder", 2, 0)


def test_unrecoverable_tampering_stops_the_run() -> None:
    bad = p.WorkspaceChecked(
        clean=False, unrecoverable=True, detail=".git/hooks/pre-commit changed"
    )
    steps = play([p.PreRunDone(fail("unit")), AGENT, bad], stages=("coder",))
    assert steps[-1] == p.Fail("unrecoverable_tampering", "coder", ".git/hooks/pre-commit changed")


@pytest.mark.parametrize("where", ["pre-run", "gate"])
def test_tests_changing_what_cant_be_restored_stop_the_run(where: str) -> None:
    bad = p.GateFacts(
        passed=False,
        failed_checks=("workspace",),
        unrecoverable=True,
        detail="workspace: .git/hooks/post-commit changed",
    )
    results: list[p.Result] = (
        [p.PreRunDone(bad)] if where == "pre-run" else [p.PreRunDone(fail("unit")), AGENT, CLEAN]
    )
    if where == "gate":
        results.append(p.GateDone(bad))
    steps = play(results, stages=("coder",))
    assert steps[-1] == p.Fail(
        "unrecoverable_tampering", "coder", "workspace: .git/hooks/post-commit changed"
    )


def test_tests_writing_into_the_repo_during_the_qa_gate_are_qas_to_fix() -> None:
    assert p.qa_owns(fail("workspace"))
    assert not p.qa_owns(fail("bdd", bdd_failing=1))


def test_a_failed_commit_stops_the_run() -> None:
    failed = p.CommitDone(ok=False, detail="coder: commit failed: hook rejected it")
    steps = play([p.PreRunDone(fail("unit")), *attempt(PASS), failed])
    assert steps[-1] == p.Fail("commit_failed", "coder", "coder: commit failed: hook rejected it")


def test_qa_fixes_its_own_problems() -> None:
    to_qa = [p.PreRunDone(fail("bdd", bdd_unbound=2))]
    for gate in (fail("bdd", bdd_unbound=1), fail("bdd", bdd_other=1), fail("lint")):
        steps = play([*to_qa, *attempt(gate)], stages=("qa",))
        assert steps[-1] == p.RunAgent("qa", 2, 0)


def test_qa_behaviour_failure_sends_the_work_back_to_the_coder() -> None:
    qa_reached = [
        p.PreRunDone(fail("unit")),
        *attempt(PASS),
        p.CommitDone(),
        p.PreRunDone(fail("bdd", bdd_unbound=1)),
    ]
    behaviour = fail("bdd", bdd_failing=1)
    steps = play([*qa_reached, *attempt(behaviour), p.ReworkStarted()], stages=("coder", "qa"))
    assert steps[-2] == p.Rework(1)
    assert steps[-1] == p.PreRun("coder")

    # The new cycle starts from fresh counters and runs every later stage again.
    second = [
        p.PreRunDone(fail("unit")),
        *attempt(PASS),
        p.CommitDone(),
        p.PreRunDone(fail("bdd", bdd_failing=1)),
    ]
    steps = play(
        [*qa_reached, *attempt(behaviour), p.ReworkStarted(), *second], stages=("coder", "qa")
    )
    assert p.RunAgent("coder", 1, 1) in steps
    assert steps[-1] == p.RunAgent("qa", 1, 1)
    assert p.Commit("coder", 1) in steps


def test_rework_is_bounded() -> None:
    behaviour = fail("bdd", bdd_failing=1)
    cycle = [
        p.PreRunDone(fail("unit")),
        *attempt(PASS),
        p.CommitDone(),
        p.PreRunDone(behaviour),
        *attempt(behaviour),
    ]
    results = [*cycle, p.ReworkStarted(), *cycle, p.ReworkStarted(), *cycle]
    steps = play(results, stages=("coder", "qa"))
    assert [s for s in steps if isinstance(s, p.Rework)] == [p.Rework(1), p.Rework(2)]
    last = steps[-1]
    assert isinstance(last, p.Fail)
    assert last.reason == "rework_limit"


def test_no_rework_without_a_coder_stage() -> None:
    steps = play(
        [p.PreRunDone(fail("bdd", bdd_failing=1)), *attempt(fail("bdd", bdd_failing=1))],
        stages=("qa",),
    )
    last = steps[-1]
    assert isinstance(last, p.Fail)
    assert last.reason == "rework_unavailable"


def test_failing_unit_tests_in_the_qa_gate_are_rework() -> None:
    assert not p.qa_owns(fail("unit"))
    assert p.qa_owns(fail("lint", "bdd"))


def test_stage_selection_keeps_pipeline_order() -> None:
    assert p.start(("qa", "coder"), LIMITS).stages == ("coder", "qa")
    with pytest.raises(ValueError, match="stages"):
        p.start(("deploy",), LIMITS)
    with pytest.raises(ValueError, match="stages"):
        p.start((), LIMITS)


def test_out_of_order_results_are_rejected() -> None:
    state = p.start(("coder",), LIMITS)
    with pytest.raises(ValueError, match="doesn't follow"):
        p.next_step(state, p.CommitDone())


def test_failing_unit_tests_in_the_qa_gate_are_always_rework() -> None:
    # QA can't change the code or the unit tests, whatever else failed
    assert not p.qa_owns(fail("unit", "bdd", bdd_unbound=1))
    assert not p.qa_owns(fail("unit", "lint"))


def test_a_bdd_failure_no_scenario_accounts_for_is_qas() -> None:
    assert p.qa_owns(fail("bdd"))  # e.g. pytest's exit code only
    assert not p.qa_owns(fail("bdd", bdd_failing=2))


def test_reaching_the_runs_cost_limit_stops_it() -> None:
    done = p.AgentDone("finished", tool_calls=4, over_budget=True)
    steps = play([p.PreRunDone(fail("unit")), done], stages=("coder",))
    assert steps[-1] == p.Fail(
        "over_budget", "coder", "coder: the run's agent cost limit is reached"
    )
