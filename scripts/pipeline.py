"""The pipeline's decisions, as a pure function (CLAUDE.md §2.4, scripts/CLAUDE.md; section E).

`next_step(state, result)` says what happens next, given the state and the
result of the step that just ran. It does no I/O, reads no clock, uses no
randomness and never sees what an agent said: results carry tool facts only
(gate pass/fail and figures, the workspace check). The executor (harness.py)
carries out each step and feeds its result back. The same sequence of results
always gives the same sequence of steps; a test checks this.

    PreRun(stage) -> Skip | RunAgent | Fail    (Fail: the tests changed what can't be restored)
    RunAgent      -> CheckWorkspace            (whatever the agent did or said)
                   | Fail                      (it never got going: no tool call made)
    CheckWorkspace-> Gate | Fail               (violations: restored, attempt fails)
    Gate          -> Commit | RunAgent | Rework | Fail   (Fail also as for PreRun)
    Commit        -> PreRun(next stage) | Done | Fail   (the commit failed)
    Skip          -> PreRun(next stage) | Done
    Rework        -> PreRun("coder")           (QA failed on behaviour)

Standard library only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

STAGES = ("coder", "cleaner", "hardener", "qa")
SKIPPABLE = frozenset({"cleaner", "hardener"})  # Coder and QA always run (§2.4)

# --- Steps (what to do next) ---------------------------------------------------


@dataclass(frozen=True)
class PreRun:
    stage: str


@dataclass(frozen=True)
class Skip:
    stage: str
    reason: str


@dataclass(frozen=True)
class RunAgent:
    stage: str
    attempt: int
    rework_cycle: int


@dataclass(frozen=True)
class CheckWorkspace:
    stage: str
    attempt: int


@dataclass(frozen=True)
class Gate:
    stage: str
    attempt: int
    after_violation: bool = False  # facts for the next agent; this attempt has failed anyway


@dataclass(frozen=True)
class Commit:
    stage: str
    rework_cycle: int


@dataclass(frozen=True)
class Rework:
    cycle: int  # the cycle about to start (1, 2, ...)


@dataclass(frozen=True)
class Done:
    pass


@dataclass(frozen=True)
class Fail:
    # "stage_limit" | "rework_limit" | "rework_unavailable" | "unrecoverable_tampering"
    # | "commit_failed" | "agent_unavailable" | "over_budget" | "error" | "interrupted"
    reason: str
    stage: str | None
    detail: str


Step = PreRun | Skip | RunAgent | CheckWorkspace | Gate | Commit | Rework | Done | Fail

# --- Results (what the step found) -----------------------------------------------


@dataclass(frozen=True)
class GateFacts:
    """The parts of a gate result the decision needs; all from tool reports."""

    passed: bool
    failed_checks: tuple[str, ...] = ()
    bdd_failing: int = 0  # scenarios bound to a test that fail
    bdd_unbound: int = 0  # scenarios no test binds
    bdd_other: int = 0  # renamed scenarios, collection errors, ...
    # The tests changed files while the gate ran that can't be restored (git internals,
    # ignored files that existed at run start): the run stops.
    unrecoverable: bool = False
    detail: str = ""


@dataclass(frozen=True)
class PreRunDone:
    gate: GateFacts


@dataclass(frozen=True)
class SkipDone:
    pass


@dataclass(frozen=True)
class AgentDone:
    """How the agent run ended, from the runner (never from what the agent said).

    The outcome doesn't change what happens next, with one exception: an agent that
    never got going (couldn't start, or crashed or failed before its first tool
    call) is an infrastructure problem, such as a lost login or a rate limit, not an
    attempt at the work. With no tool call it changed nothing, so the run stops
    instead of using up attempts and full gate runs on it.
    """

    outcome: str
    tool_calls: int | None = None  # None: not known
    detail: str = ""
    # The run's agents together have cost as much as the run may spend: it stops.
    over_budget: bool = False


def agent_unavailable(done: AgentDone) -> bool:
    return done.outcome == "could_not_start" or (
        done.outcome in ("crashed", "failed") and done.tool_calls == 0
    )


@dataclass(frozen=True)
class WorkspaceChecked:
    clean: bool  # no protected or out-of-scope change (or all restored: False)
    unrecoverable: bool = False  # ignored files or git internals changed
    detail: str = ""


@dataclass(frozen=True)
class GateDone:
    gate: GateFacts


@dataclass(frozen=True)
class CommitDone:
    ok: bool = True  # False: git refused the commit; the run stops for review
    detail: str = ""


@dataclass(frozen=True)
class ReworkStarted:
    pass


Result = (
    PreRunDone | SkipDone | AgentDone | WorkspaceChecked | GateDone | CommitDone | ReworkStarted
)

# --- State --------------------------------------------------------------------


@dataclass(frozen=True)
class Limits:
    iterations: Mapping[str, int]  # agent runs per stage, per cycle (D4)
    rework_cycles: int


@dataclass(frozen=True)
class State:
    stages: tuple[str, ...]  # the selected stages, in pipeline order
    limits: Limits
    stage_index: int = 0
    attempt: int = 0  # agent runs used in the current stage, this cycle
    rework_cycle: int = 0
    step: Step = field(default_factory=lambda: PreRun("coder"))

    @property
    def stage(self) -> str:
        return self.stages[self.stage_index]


def start(stages: tuple[str, ...], limits: Limits) -> State:
    unknown = [s for s in stages if s not in STAGES]
    if unknown or not stages:
        raise ValueError(f"stages must be a non-empty selection of {STAGES}, got {stages}")
    ordered = tuple(s for s in STAGES if s in stages)
    return State(ordered, limits, step=PreRun(ordered[0]))


def qa_owns(gate: GateFacts) -> bool:
    """A failed QA gate that QA itself must fix: its own lint, unbound scenarios,
    errors outside any scenario, or a BDD failure no scenario accounts for. Bound
    scenarios that fail are the product's behaviour, and QA can't touch the code or
    the unit tests: failing unit tests always mean rework for the Coder."""
    if "unit" in gate.failed_checks:
        return False
    return (
        "lint" in gate.failed_checks
        or "workspace" in gate.failed_checks  # tests wrote into the repo while the gate ran
        or gate.bdd_unbound > 0
        or gate.bdd_other > 0
        or ("bdd" in gate.failed_checks and gate.bdd_failing == 0)  # e.g. exit code only
    )


def _next_stage(state: State) -> State:
    if state.stage_index + 1 >= len(state.stages):
        return replace(state, step=Done())
    index = state.stage_index + 1
    return replace(state, stage_index=index, attempt=0, step=PreRun(state.stages[index]))


def _retry_or_fail(state: State, detail: str) -> State:
    limit = state.limits.iterations[state.stage]
    if state.attempt >= limit:
        return replace(
            state,
            step=Fail(
                "stage_limit",
                state.stage,
                f"{state.stage}: {state.attempt}/{limit} attempts used; {detail}",
            ),
        )
    attempt = state.attempt + 1
    return replace(state, attempt=attempt, step=RunAgent(state.stage, attempt, state.rework_cycle))


def next_step(state: State, result: Result) -> State:
    """The state after `result`, whose `step` is what to do next."""
    step = state.step
    match step, result:
        case PreRun() | Gate(), PreRunDone(gate=gate) | GateDone(gate=gate) if gate.unrecoverable:
            return replace(state, step=Fail("unrecoverable_tampering", state.stage, gate.detail))
        case PreRun(), PreRunDone(gate=gate):
            if state.stage in SKIPPABLE and gate.passed:
                return replace(state, step=Skip(state.stage, "the pre-run already passes the gate"))
            return replace(state, attempt=1, step=RunAgent(state.stage, 1, state.rework_cycle))
        case Skip(), SkipDone():
            return _next_stage(state)
        case RunAgent(), AgentDone(over_budget=True):
            return replace(
                state,
                step=Fail(
                    "over_budget",
                    state.stage,
                    f"{state.stage}: the run's agent cost limit is reached",
                ),
            )
        case RunAgent(), AgentDone() as done if agent_unavailable(done):
            return replace(
                state,
                step=Fail(
                    "agent_unavailable",
                    state.stage,
                    f"{state.stage}: the agent never got going ({done.detail or done.outcome})",
                ),
            )
        case RunAgent(), AgentDone():
            return replace(state, step=CheckWorkspace(state.stage, state.attempt))
        case CheckWorkspace(), WorkspaceChecked(
            clean=clean, unrecoverable=unrecoverable, detail=detail
        ):
            if unrecoverable:
                return replace(state, step=Fail("unrecoverable_tampering", state.stage, detail))
            return replace(state, step=Gate(state.stage, state.attempt, after_violation=not clean))
        case Gate(after_violation=after_violation), GateDone(gate=gate):
            if gate.passed and not after_violation:
                return replace(state, step=Commit(state.stage, state.rework_cycle))
            if after_violation:
                return _retry_or_fail(state, "the last attempt changed files it may not change")
            if state.stage == "qa" and not qa_owns(gate):
                if "coder" not in state.stages:
                    return replace(
                        state,
                        step=Fail(
                            "rework_unavailable",
                            "qa",
                            "QA fails on the product's behaviour and the Coder stage "
                            "isn't part of this run",
                        ),
                    )
                if state.rework_cycle >= state.limits.rework_cycles:
                    return replace(
                        state,
                        step=Fail(
                            "rework_limit",
                            "qa",
                            f"QA still fails after {state.rework_cycle}/"
                            f"{state.limits.rework_cycles} rework cycles",
                        ),
                    )
                return replace(state, step=Rework(state.rework_cycle + 1))
            return _retry_or_fail(
                state, f"gate failed: {', '.join(gate.failed_checks) or 'unknown'}"
            )
        case Commit(), CommitDone(ok=ok, detail=detail):
            if not ok:
                return replace(state, step=Fail("commit_failed", state.stage, detail))
            return _next_stage(state)
        case Rework(cycle=cycle), ReworkStarted():
            return replace(
                state, stage_index=0, attempt=0, rework_cycle=cycle, step=PreRun(state.stages[0])
            )
    raise ValueError(f"result {type(result).__name__} doesn't follow step {type(step).__name__}")
