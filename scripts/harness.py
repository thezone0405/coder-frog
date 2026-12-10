"""The internal development harness: runs Coder -> Cleaner -> Hardener -> QA on this
repository (scripts/CLAUDE.md; section E).

    python scripts/harness.py --feature specs/features/validate.feature
    python scripts/harness.py --stage coder,cleaner --no-commit
    python scripts/harness.py --mutation-scope changed

Every decision comes from `pipeline.next_step`, a pure function of tool facts.
This module only carries the steps out: gates (gates.py), agents
(agent_runner.py) with inputs built from facts (agent_input.py), the workspace
checks and commits (workspace.py). Everything is shown live and recorded under
`.frog-dev/runs/<n>/`: events.jsonl (every step and result, in order), run.log
(what the console showed), each agent's input, prompt and transcript, and each
gate's reports.

Exit code: 0 done, 1 the run failed (needs human review), 2 refused to start.
Standard library only.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import re
import sys
import traceback
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import agent_input
import agent_runner
import gates
import harness_config as cfg
import pipeline
import policy
import workspace
from harness_config import ProjectLayout

Printer = Callable[[str], None]


class RefusedError(Exception):
    """A precondition failed: the run doesn't start (exit 2)."""


@dataclass(frozen=True)
class RunOptions:
    stages: tuple[str, ...] = pipeline.STAGES
    features: tuple[str, ...] | None = None  # None: every feature under the features folder
    commit: bool = True
    mutation_scope: str = "full"
    quiet: bool = False  # don't stream command output to the console (the logs stay complete)
    layout: ProjectLayout = field(default_factory=ProjectLayout)
    claude: tuple[str, ...] | None = None  # the agent command; None: Claude Code on PATH
    limits: pipeline.Limits = field(
        default_factory=lambda: pipeline.Limits(cfg.ITERATION_LIMITS, cfg.QA_REWORK_CYCLES)
    )
    max_cost_usd: float = cfg.RUN_BUDGET_USD  # all agents together; reaching it stops the run


# --- Recording -------------------------------------------------------------------


class Recorder:
    """events.jsonl (source of truth) and run.log (what the console shows).

    Every event gets a sequence number; the wall-clock time is kept for people
    to read and is never used for a decision.
    """

    def __init__(self, run_dir: Path, printer: Printer) -> None:
        self.run_dir = run_dir
        self.seq = 0
        self._print = printer
        self._events = (run_dir / "events.jsonl").open("a", encoding="utf-8")
        self._log = (run_dir / "run.log").open("a", encoding="utf-8")

    def show(self, text: str) -> None:
        self._print(text)
        self._log.write(text + "\n")
        self._log.flush()

    def event(self, event_type: str, message: str, **data: Any) -> None:
        self.seq += 1
        record = {
            "seq": self.seq,
            "type": event_type,
            "message": message,
            **data,
            "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        }
        self._events.write(json.dumps(record, sort_keys=True, default=str) + "\n")
        self._events.flush()
        self.show(message)

    def close(self) -> None:
        self._events.close()
        self._log.close()


def step_record(step: pipeline.Step | pipeline.Result) -> dict[str, Any]:
    return {"kind": type(step).__name__, **dataclasses.asdict(step)}


# --- Read-only files (§2.3, §2.6) ---------------------------------------------------


@dataclass(frozen=True)
class ReadOnlyFiles:
    """Every .feature file and every CLAUDE.md, with their bytes, to detect and undo
    any change an agent makes to them."""

    files: dict[str, bytes]

    @staticmethod
    def listing(root: Path) -> list[str]:
        out = workspace.git(root, "ls-files", "-z", "-co", "--exclude-standard").stdout
        return sorted(
            p
            for p in out.split("\0")
            if p
            and (p.endswith(".feature") or p.split("/")[-1] == "CLAUDE.md")
            and (root / p).is_file()
        )

    @classmethod
    def capture(cls, root: Path) -> ReadOnlyFiles:
        return cls({p: (root / p).read_bytes() for p in cls.listing(root)})

    def changed(self, root: Path) -> list[str]:
        now = set(self.listing(root))
        changed = {p for p in now if p not in self.files}  # added
        changed |= {p for p in self.files if p not in now}  # deleted
        changed |= {p for p in self.files if p in now and (root / p).read_bytes() != self.files[p]}
        return sorted(changed)

    def restore(self, root: Path, paths: Sequence[str]) -> None:
        for rel in paths:
            target = root / rel
            if rel in self.files:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(self.files[rel])
            else:
                target.unlink(missing_ok=True)


# --- Preconditions -----------------------------------------------------------------


def current_branch(root: Path) -> str:
    return workspace.git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def next_run_number(root: Path) -> int:
    numbers = [0]
    runs = root / cfg.RUNS_DIR
    if runs.is_dir():
        numbers += [int(p.name) for p in runs.iterdir() if p.name.isdigit()]
    branches = workspace.git(
        root, "branch", "--list", "--format=%(refname:short)", f"{cfg.RUN_BRANCH_PREFIX}*"
    ).stdout.split()
    numbers += [
        int(b[len(cfg.RUN_BRANCH_PREFIX) :])
        for b in branches
        if b[len(cfg.RUN_BRANCH_PREFIX) :].isdigit()
    ]
    return max(numbers) + 1


def check_preconditions(opts: RunOptions) -> list[str]:
    """Uncommitted spec changes (to commit first); raises RefusedError for anything else."""
    root = opts.layout.root
    if workspace.git(root, "rev-parse", "--git-dir").returncode != 0:
        raise RefusedError(f"{root} isn't a git repository")
    branch = current_branch(root)
    if branch in cfg.PROTECTED_BRANCHES or branch == "HEAD":
        raise RefusedError(
            f"refusing to run on {branch!r} (D1): switch to a working branch first; "
            f"the run then commits on its own {cfg.RUN_BRANCH_PREFIX}<n> branch"
        )
    specs = opts.layout.features_dir.rstrip("/") + "/"
    dirty = workspace.dirty_paths(root)
    outside = [p for p in dirty if not p.startswith(specs)]
    if outside:
        raise RefusedError(
            f"refusing to start with uncommitted changes outside {specs} (D2): {', '.join(outside)}"
        )
    if opts.features is not None:
        missing = [f for f in opts.features if not opts.layout.path(f).is_file()]
        if missing:
            raise RefusedError(f"feature file(s) not found: {', '.join(missing)}")
        outside = [f for f in opts.features if not f.startswith(specs)]
        if outside:
            raise RefusedError(f"feature file(s) not under {specs}: {', '.join(outside)}")
    elif not agent_input.load_features(opts.layout):
        raise RefusedError(
            f"no .feature files in {opts.layout.features_dir}: write a spec first, "
            "the agents build what the features specify"
        )
    if foreign := non_english_features(opts.layout):
        raise RefusedError(
            "feature files must be in English (no `# language:` header other than en): "
            + ", ".join(foreign)
        )
    if opts.claude is None and agent_runner.find_claude() is None:
        raise RefusedError("Claude Code (`claude`) isn't on PATH")
    if "hardener" in opts.stages:
        ctx = gates.Context(opts.layout, opts.layout.path(cfg.SCRATCH_REPORT_DIR))
        if problem := gates.mutation_environment_problem(ctx):
            raise RefusedError(f"the Hardener stage can't run mutation tests: {problem}")
    return [p for p in dirty if p.startswith(specs)]


_LANGUAGE = re.compile(r"^\s*#\s*language\s*:\s*(\S+)\s*$")


def non_english_features(layout: ProjectLayout) -> list[str]:
    """Feature files whose `# language:` header names anything but English, as
    `path (language)`. Specs are written in English only: the harness's own scenario
    parsing knows only the English keywords."""
    found: list[str] = []
    for spec in agent_input.load_features(layout):
        for line in spec.text.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                break  # the header ends at the first line that isn't a comment
            match = _LANGUAGE.match(line)
            if match and match.group(1) != "en":
                found.append(f"{spec.path} ({match.group(1)})")
    return found


# --- The run -------------------------------------------------------------------------


@dataclass
class StageRecord:
    stage: str
    status: str = "not run"  # passed | skipped | failed | not run
    attempts: int = 0
    gates: list[str] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)


def gate_facts(result: gates.GateResult) -> pipeline.GateFacts:
    bdd = next((c for c in result.checks if c.name == "bdd"), None)
    figures = bdd.figures if bdd is not None else {}
    workspace_check = next((c for c in result.checks if c.name == "workspace"), None)
    unrecoverable = workspace_check is not None and bool(
        workspace_check.figures.get("unrecoverable")
    )
    return pipeline.GateFacts(
        passed=result.passed,
        failed_checks=tuple(c.name for c in result.checks if not c.passed),
        bdd_failing=int(figures.get("failing", 0)),
        bdd_unbound=int(figures.get("unbound", 0)),
        bdd_other=int(figures.get("other_problems", 0)),
        unrecoverable=unrecoverable,
        detail=workspace_check.summary if unrecoverable and workspace_check else "",
    )


class Harness:
    def __init__(self, opts: RunOptions, printer: Printer = print) -> None:
        self.opts = opts
        self.root = opts.layout.root
        self.printer = printer
        self.run_number = 0
        self.run_rel = ""
        self.base = ""
        self.rules: tuple[agent_input.TextFile, ...] = ()
        self.missing_rules: tuple[str, ...] = ()
        self.features: tuple[agent_input.TextFile, ...] = ()
        self.last_results: list[gates.CheckResult] = []
        self.rework_results: list[gates.CheckResult] = []
        self.stage_snapshot: workspace.Snapshot | None = None
        self.attempt_snapshot: workspace.Snapshot | None = None
        self.agent_dir: Path | None = None
        self.read_only: ReadOnlyFiles | None = None
        self.records: dict[str, StageRecord] = {}
        self.cost_usd = 0.0
        self.rec: Recorder | None = None
        # Git-ignored files at the start of the run. A change to one of these can't be
        # undone; any other ignored file was created during the run and is removed.
        self.baseline_ignored: frozenset[str] = frozenset()
        self.current_stage: str | None = None

    @property
    def r(self) -> Recorder:
        assert self.rec is not None
        return self.rec

    # -- start ------------------------------------------------------------------------

    def run(self) -> int:
        try:
            spec_changes = check_preconditions(self.opts)
        except RefusedError as exc:
            self.printer(f"frog-dev: {exc}")
            return 2
        self.run_number = next_run_number(self.root)
        self.run_rel = f"{cfg.RUNS_DIR}/{self.run_number}"
        run_dir = self.root / self.run_rel
        run_dir.mkdir(parents=True, exist_ok=True)
        self.rec = Recorder(run_dir, self.printer)
        try:
            return self._run(spec_changes)
        except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - recorded, never swallowed
            return self._crashed(exc)
        finally:
            self.r.close()

    def _crashed(self, exc: BaseException) -> int:
        """The harness itself failed or was interrupted: record why, with the traceback,
        and end the run like any other failure (RunFailed, summary, exit 1)."""
        interrupted = isinstance(exc, KeyboardInterrupt)
        detail = "interrupted (Ctrl+C)" if interrupted else f"{type(exc).__name__}: {exc}"
        self.r.event(
            "HarnessError",
            f"harness {'interrupted' if interrupted else 'error'}: {detail}",
            stage=self.current_stage,
            traceback=traceback.format_exc(),
        )
        reason = "interrupted" if interrupted else "error"
        return self._finish(pipeline.Fail(reason, self.current_stage, detail))

    def _run(self, spec_changes: list[str]) -> int:
        branch = f"{cfg.RUN_BRANCH_PREFIX}{self.run_number}"
        switched = workspace.git(self.root, "switch", "-c", branch)
        if switched.returncode != 0:
            self.r.event("RunFailed", f"couldn't create branch {branch}: {switched.stderr.strip()}")
            return 1
        if spec_changes and self.opts.commit:
            names = ", ".join(Path(p).name for p in spec_changes)
            done = workspace.commit_paths(self.root, spec_changes, f"docs(spec): {names}")
            if not done.committed:
                self.r.event(
                    "RunFailed",
                    f"RUN FAILED (commit_failed): couldn't commit the spec changes first: "
                    f"{done.output.strip()}",
                    reason="commit_failed",
                    files=spec_changes,
                )
                return 1
            self.r.event(
                "SpecCommitted",
                f"committed spec changes first: {', '.join(spec_changes)} "
                f"({done.sha or done.output})",
                files=spec_changes,
                sha=done.sha,
            )
        self.base = workspace.git(self.root, "rev-parse", "HEAD").stdout.strip()
        self.rules, self.missing_rules = agent_input.load_project_rules(self.root)
        self.features = agent_input.load_features(self.opts.layout, self.opts.features)
        # Read-only files as the run found them (after the spec commit): every agent and
        # every gate is checked against this, never against a later state.
        self.read_only = ReadOnlyFiles.capture(self.root)
        self.records = {
            s: StageRecord(s) for s in pipeline.start(self.opts.stages, self.opts.limits).stages
        }
        self.r.event(
            "RunStarted",
            f"run {self.run_number} on {branch} from {self.base[:12]}: "
            f"stages {', '.join(self.records)}; mutation scope {self.opts.mutation_scope}; "
            f"commits {'on' if self.opts.commit else 'off'}",
            run=self.run_number,
            branch=branch,
            base=self.base,
            stages=list(self.records),
            features=[{"path": f.path, "sha256": f.sha256} for f in self.features],
            project_rules=[{"path": r.path, "sha256": r.sha256} for r in self.rules],
            limits={
                "iterations": dict(self.opts.limits.iterations),
                "rework_cycles": self.opts.limits.rework_cycles,
            },
            thresholds={
                "crap_max": cfg.CRAP_MAX,
                "coverage_min": cfg.COVERAGE_MIN_PERCENT,
                "mutation_survivors_max": cfg.MUTATION_SURVIVORS_MAX,
            },
            mutation_scope=self.opts.mutation_scope,
            model=cfg.AGENT_MODEL,
            max_turns=cfg.MAX_TURNS,
        )
        for rules in self.rules:
            self.r.event(
                "ProjectRulesLoaded",
                f"project rules: {rules.path} ({rules.sha256[:12]})",
                path=rules.path,
            )
        for missing in self.missing_rules:
            self.r.event("ProjectRulesMissing", f"project rules missing: {missing}", path=missing)
        self.r.event(
            "FeaturesFound",
            "features: " + (", ".join(f.path for f in self.features) or "none"),
            features=[f.path for f in self.features],
        )
        workspace.purge_tool_caches(self.root)  # mutants/ too: a run starts clean
        self.baseline_ignored = frozenset(
            workspace.ignored_files(self.root, exclude=(self.run_rel,))
        )

        state = pipeline.start(self.opts.stages, self.opts.limits)
        while not isinstance(state.step, pipeline.Done | pipeline.Fail):
            self.current_stage = state.stage
            self.r.event("Step", f"-- {self._describe(state.step)}", step=step_record(state.step))
            result = self._execute(state.step)
            self.r.event(
                "StepResult", f"   {self._describe_result(result)}", result=step_record(result)
            )
            state = pipeline.next_step(state, result)
        return self._finish(state.step)

    # -- steps --------------------------------------------------------------------------

    def _execute(self, step: pipeline.Step) -> pipeline.Result:
        match step:
            case pipeline.PreRun(stage=stage):
                return self._pre_run(stage)
            case pipeline.Skip(stage=stage, reason=reason):
                self.records[stage].status = "skipped"
                self.r.event("StageSkipped", f"{stage}: skipped, {reason}", stage=stage)
                return pipeline.SkipDone()
            case pipeline.RunAgent():
                return self._run_agent(step)
            case pipeline.CheckWorkspace(stage=stage):
                return self._check_workspace(stage)
            case pipeline.Gate(stage=stage, attempt=attempt, after_violation=after):
                return self._gate(stage, attempt, after)
            case pipeline.Commit(stage=stage, rework_cycle=cycle):
                return self._commit(stage, cycle)
            case pipeline.Rework(cycle=cycle):
                self.r.event(
                    "ReworkStarted",
                    f"rework {cycle}/{self.opts.limits.rework_cycles}: back to the Coder "
                    "with the failing acceptance results",
                    cycle=cycle,
                )
                for record in self.records.values():
                    record.status = "not run"
                return pipeline.ReworkStarted()
        raise ValueError(f"no executor for {step}")

    def _purge(self) -> None:
        """Before every gate: tool caches (mutants/ kept) and the git-ignored files the
        run created (e.g. a test that wrote `.frog/` into the repo), so each gate starts
        from the same state."""
        workspace.purge_tool_caches(self.root, keep=("mutants",))
        created = self._created_ignored(workspace.ignored_files(self.root, exclude=(self.run_rel,)))
        if created:
            workspace.remove_files(self.root, created)
            self.r.event(
                "CreatedFilesRemoved",
                f"removed {len(created)} git-ignored file(s) created during the run, so the "
                f"gate starts clean: {', '.join(created)}",
                stage=self.current_stage,
                files=created,
                sensitive=[],
            )

    def _created_ignored(self, paths: Iterable[str]) -> list[str]:
        """The git-ignored `paths` that didn't exist when the run started."""
        return sorted(p for p in paths if p not in self.baseline_ignored)

    def _run_gate(self, stage: str, kind: str) -> gates.GateResult:
        self._purge()
        before = workspace.snapshot(self.root, exclude=(self.run_rel,))
        report_dir = self.root / self.run_rel / "reports" / f"{self.r.seq + 1:04d}-{stage}-{kind}"
        ctx = gates.Context(
            layout=self.opts.layout,
            report_dir=report_dir,
            options=gates.Options(
                mutation_scope=self.opts.mutation_scope,
                base=self.base,
                features=self.opts.features,
            ),
            on_line=None if self.opts.quiet else (lambda line: self.printer(f"      {line}")),
            on_event=lambda line: self.r.show(f"    {line}"),
        )
        result = gates.run_stage(stage, ctx)
        # A gate runs the agents' tests: whatever they changed is checked like an agent's work.
        after = self._check_after_gate(stage, before)
        if after is not None:
            result = gates.GateResult(result.stage, [*result.checks, after])
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / "gate.json").write_text(
            json.dumps(result.to_dict(), indent=2, sort_keys=True), encoding="utf-8"
        )
        self.r.event(
            "GateRun",
            f"{stage} {kind}: {'PASS' if result.passed else 'FAIL'}",
            stage=stage,
            kind=kind,
            passed=result.passed,
            checks=[
                {"name": c.name, "passed": c.passed, "summary": c.summary, "figures": c.figures}
                for c in result.checks
            ],
            report_dir=report_dir.relative_to(self.root).as_posix(),
        )
        for check in result.checks:
            self.r.show(f"    {check.summary}")
        return result

    def _check_after_gate(self, stage: str, before: workspace.Snapshot) -> gates.CheckResult | None:
        """What the tests changed while a gate ran, undone where it can be.

        Returns a failing `workspace` check (added to the gate's result, so the gate
        fails and the next agent sees what was undone), or None if nothing changed.
        Git-ignored files the run created are removed without failing anything, as
        after an agent (M2).
        """
        assert self.read_only is not None
        changes = workspace.changed_since(self.root, before, exclude=(self.run_rel,))
        created = self._created_ignored(changes.ignored)
        existing = [p for p in changes.ignored if p not in created]
        if existing or changes.git_internals:
            files = existing + changes.git_internals
            detail = (
                f"{stage}: the tests changed file(s) that can't be restored while the gate ran: "
                + ", ".join(files)
            )
            self.r.event(
                "UnrecoverableChange",
                detail,
                stage=stage,
                ignored=existing,
                git_internals=changes.git_internals,
                during="gate",
            )
            return gates.CheckResult(
                "workspace",
                False,
                f"workspace: {detail} -> FAIL",
                {"unrecoverable": True, "files": files},
                [
                    {"file": f, "message": "changed while the gate ran; can't be restored"}
                    for f in files
                ],
            )
        if created:
            workspace.remove_files(self.root, [p for p in created if (self.root / p).exists()])
            self.r.event(
                "CreatedFilesRemoved",
                f"{stage}: removed git-ignored file(s) the tests created while the gate ran: "
                + ", ".join(created),
                stage=stage,
                files=created,
                sensitive=[],
                during="gate",
            )
        read_only = self.read_only.changed(self.root)
        if read_only:
            self.read_only.restore(self.root, read_only)
            self.r.event(
                "FeatureFileTampered",
                f"{stage}: the tests changed read-only file(s) while the gate ran, restored: "
                + ", ".join(read_only),
                stage=stage,
                files=read_only,
                during="gate",
            )
        reverted = [p for p in changes.files if p not in read_only]
        if reverted:
            workspace.restore(self.root, reverted, before)
            self.r.event(
                "GateChangedFiles",
                f"{stage}: the tests changed file(s) while the gate ran, reverted: "
                + ", ".join(reverted),
                stage=stage,
                files=reverted,
            )
        if not (read_only or reverted):
            return None
        findings = [
            {"file": p, "message": "read-only; the tests changed it while the gate ran (restored)"}
            for p in read_only
        ] + [
            {
                "file": p,
                "message": "the tests changed it while the gate ran (reverted); tests must "
                "write only under pytest's tmp_path",
            }
            for p in reverted
        ]
        return gates.CheckResult(
            "workspace",
            False,
            f"workspace: the tests changed {len(read_only) + len(reverted)} file(s) while the "
            "gate ran, now undone -> FAIL",
            {"reverted": reverted, "read_only_restored": read_only},
            findings,
        )

    def _pre_run(self, stage: str) -> pipeline.Result:
        if stage == "hardener":
            # mutmut reuses the results it stored in mutants/. They're kept between
            # this stage's attempts only: tests and code may have changed since an
            # earlier Hardener stage (Cleaner, rework), so a stored "killed" could be stale.
            workspace.purge_tool_caches(self.root)
            self.r.event(
                "MutantsCleared",
                "hardener: cleared mutants/ so the pre-run starts from fresh mutation results",
                stage=stage,
            )
        self.stage_snapshot = workspace.snapshot(self.root, exclude=(self.run_rel,))
        result = self._run_gate(stage, "pre-run")
        self.last_results = list(result.checks)
        return pipeline.PreRunDone(gate_facts(result))

    def _run_agent(self, step: pipeline.RunAgent) -> pipeline.Result:
        stage = step.stage
        record = self.records[stage]
        record.attempts += 1
        rework_coder = stage == "coder" and step.rework_cycle > 0
        layout = self.opts.layout
        built = agent_input.build_input(
            stage,
            project_rules=self.rules,
            missing_rules=self.missing_rules,
            features=self.features,
            results=self.last_results,
            attempt=step.attempt,
            rework_cycle=step.rework_cycle,
            rework_results=self.rework_results if rework_coder else [],
            # Facts from git, so the rework Coder starts from the run's work, not a search.
            changed_files=(
                workspace.changed_since_commit(
                    self.root, self.base, (layout.src_dir, layout.tests_dir)
                )
                if rework_coder
                else []
            ),
            attempt_limit=self.opts.limits.iterations[stage],
            rework_limit=self.opts.limits.rework_cycles,
        )
        agent_dir = (
            self.root / self.run_rel / "agents" / f"{stage}-r{step.rework_cycle}-a{step.attempt}"
        )
        agent_dir.mkdir(parents=True, exist_ok=True)
        self.agent_dir = agent_dir
        (agent_dir / "input.json").write_text(built.to_json(), encoding="utf-8")
        self.r.event(
            "AgentStarted",
            f"{stage} {step.attempt}/{self.opts.limits.iterations[stage]}"
            + (f" (rework {step.rework_cycle})" if step.rework_cycle else "")
            + f": input {built.sha256()[:12]}, {len(built.render()):,} chars"
            + (f", {len(built.changed_files)} changed files listed" if built.changed_files else ""),
            stage=stage,
            attempt=step.attempt,
            rework_cycle=step.rework_cycle,
            input_sha256=built.sha256(),
            input_file=(agent_dir / "input.json").relative_to(self.root).as_posix(),
        )
        self.attempt_snapshot = workspace.snapshot(self.root, exclude=(self.run_rel,))
        run = agent_runner.run_agent(
            policy.ROLES[stage],
            built.render(),
            record_dir=agent_dir,
            cwd=self.root,
            claude=self.opts.claude,
            on_event=lambda line: self.r.show(f"  | {line}"),
        )
        self.cost_usd += run.cost_usd or 0.0
        tool_calls = sum(run.tool_calls.values())
        over_budget = self.cost_usd >= self.opts.max_cost_usd
        self.r.event(
            "AgentFinished",
            f"{stage}: agent {run.status()}"
            + (f"; said: {run.said.strip()[:300]}" if run.said.strip() else ""),
            stage=stage,
            outcome=run.outcome,
            timeout_kind=run.timeout_kind,
            num_turns=run.num_turns,
            cost_usd=run.cost_usd,
            said=run.said,  # recorded and shown; never decides anything, never passed on
            claimed_edits=run.claimed_edits,
            tool_calls=tool_calls,
        )
        if over_budget:
            self.r.event(
                "BudgetReached",
                f"agent cost ${self.cost_usd:.2f} has reached the run's limit "
                f"(${self.opts.max_cost_usd:.2f}, --max-cost-usd)",
                cost_usd=round(self.cost_usd, 4),
                max_cost_usd=self.opts.max_cost_usd,
            )
        return pipeline.AgentDone(
            run.outcome, tool_calls=tool_calls, detail=run.status(), over_budget=over_budget
        )

    def _check_workspace(self, stage: str) -> pipeline.Result:
        assert self.read_only is not None
        assert self.attempt_snapshot is not None
        role = policy.ROLES[stage]
        changes = workspace.changed_since(self.root, self.attempt_snapshot, exclude=(self.run_rel,))
        problems: list[str] = []
        created = self._created_ignored(changes.ignored)
        existing = [p for p in changes.ignored if p not in created]
        if existing or changes.git_internals:
            detail = "changed and can't be restored: " + ", ".join(existing + changes.git_internals)
            self.r.event(
                "UnrecoverableChange",
                f"{stage}: {detail}",
                stage=stage,
                ignored=existing,
                git_internals=changes.git_internals,
            )
            return pipeline.WorkspaceChecked(clean=False, unrecoverable=True, detail=detail)
        if created:
            # Created during the run, so deleting them restores the run's starting state.
            workspace.remove_files(self.root, [p for p in created if (self.root / p).exists()])
            sensitive = [p for p in created if policy.matches_any(p, policy.SENSITIVE_IGNORED)]
            self.r.event(
                "CreatedFilesRemoved",
                f"{stage}: removed git-ignored file(s) created during the run: {', '.join(created)}"
                + (f" (where they take effect: {', '.join(sensitive)})" if sensitive else ""),
                stage=stage,
                files=created,
                sensitive=sensitive,
            )
            if sensitive:
                problems.append("created files in the virtualenv or Claude Code's settings")

        tampered = self.read_only.changed(self.root)
        if tampered:
            self.read_only.restore(self.root, tampered)
            self.r.event(
                "FeatureFileTampered",
                f"{stage}: changed read-only file(s), restored: {', '.join(tampered)}",
                stage=stage,
                files=tampered,
            )
            problems.append("read-only files changed")
        out_of_scope = [
            p for p in changes.files if not policy.may_write(role, p) and p not in tampered
        ]
        if out_of_scope:
            workspace.restore(self.root, out_of_scope, self.attempt_snapshot)
            self.r.event(
                "OutOfScopeReverted",
                f"{stage}: changed file(s) outside its scope, reverted: {', '.join(out_of_scope)}",
                stage=stage,
                files=out_of_scope,
            )
            problems.append("out-of-scope changes")
        kept = [p for p in changes.files if p not in out_of_scope and p not in tampered]
        # A symlink can point anywhere, including at protected files: never kept.
        links = [p for p in kept if (self.root / p).is_symlink()]
        if links:
            workspace.restore(self.root, links, self.attempt_snapshot)
            self.r.event(
                "SymlinksReverted",
                f"{stage}: created symbolic link(s), reverted: {', '.join(links)}",
                stage=stage,
                files=links,
            )
            problems.append("symbolic links")
            kept = [p for p in kept if p not in links]
        transcript = self.agent_dir / "transcript.jsonl" if self.agent_dir else None
        reads = (
            agent_runner.run_record_reads(transcript, self.root)
            if transcript is not None and transcript.is_file()
            else []
        )
        if reads:
            # Its work may rest on another agent's words: none of it is kept.
            workspace.restore(self.root, kept, self.attempt_snapshot)
            self.r.event(
                "RunRecordsRead",
                f"{stage}: reached other agents' run records ({'; '.join(reads)}); attempt "
                f"discarded, its changes reverted: {', '.join(kept) or 'none'}",
                stage=stage,
                calls=reads,
                files=kept,
            )
            problems.append("reached other agents' run records")
            kept = []
        self.r.event(
            "FilesChanged",
            f"{stage}: files changed (from the diff): {', '.join(kept) or 'none'}",
            stage=stage,
            files=kept,
        )
        return pipeline.WorkspaceChecked(clean=not problems, detail="; ".join(problems))

    def _gate(self, stage: str, attempt: int, after_violation: bool) -> pipeline.Result:
        result = self._run_gate(stage, f"gate-a{attempt}")
        self.last_results = list(result.checks)
        self.records[stage].gates.append(
            f"attempt {attempt}: {'PASS' if result.passed else 'FAIL'}"
            + (" (attempt void: it changed files it may not change)" if after_violation else "")
        )
        if stage == "qa" and not result.passed:
            self.rework_results = list(result.checks)
        return pipeline.GateDone(gate_facts(result))

    def _commit(self, stage: str, cycle: int) -> pipeline.Result:
        assert self.stage_snapshot is not None
        record = self.records[stage]
        record.status = "passed"
        changes = workspace.changed_since(self.root, self.stage_snapshot, exclude=(self.run_rel,))
        role = policy.ROLES[stage]
        # Uncommitted files only this stage may write are its own work from an earlier
        # cycle, since a run starts from a clean tree: QA's step definitions from before
        # a rework, which it had no reason to touch again.
        earlier = [p for p in workspace.dirty_paths(self.root) if policy.sole_writer(p) == stage]
        files = sorted({p for p in changes.files if policy.may_write(role, p)} | set(earlier))
        record.files = files
        if not files:
            self.r.event(
                "StageNotCommitted",
                f"{stage}: passed, no files changed, nothing to commit",
                stage=stage,
            )
            return pipeline.CommitDone()
        if not self.opts.commit:
            self.r.event(
                "StageNotCommitted",
                f"{stage}: passed; --no-commit, {len(files)} file(s) left uncommitted",
                stage=stage,
                files=files,
            )
            return pipeline.CommitDone()
        message = self._commit_message(stage, cycle)
        done = workspace.commit_paths(self.root, files, message)
        if done.committed and done.sha:
            record.commits.append(done.sha)
            self.r.event(
                "StageCommitted",
                f"{stage}: committed {done.sha[:12]} ({len(files)} file(s))",
                stage=stage,
                sha=done.sha,
                files=files,
            )
            return pipeline.CommitDone()
        detail = f"commit failed, files left uncommitted: {done.output.strip()}"
        self.r.event("CommitFailed", f"{stage}: {detail}", stage=stage, files=files)
        return pipeline.CommitDone(ok=False, detail=f"{stage}: {detail}")

    def _commit_message(self, stage: str, cycle: int) -> str:
        names = ", ".join(Path(f.path).name for f in self.features) or "harness run"
        subject = f"{cfg.COMMIT_TYPES[stage]}({stage}): {names}" + (
            f" (rework {cycle})" if cycle else ""
        )
        body = [
            f"frog-dev run {self.run_number}, {stage} stage, "
            f"attempt {self.records[stage].attempts}."
        ]
        body += [f"- {c.summary}" for c in self.last_results]
        return "\n".join([subject, "", *body, "", cfg.COMMIT_TRAILER.format(role=stage)])

    # -- end --------------------------------------------------------------------------

    def _finish(self, step: pipeline.Step) -> int:
        if isinstance(step, pipeline.Fail):
            if step.stage:
                self.records[step.stage].status = "failed"
            self.r.event(
                "RunFailed",
                f"RUN FAILED ({step.reason}): {step.detail}. "
                "Changes are left uncommitted for review.",
                reason=step.reason,
                stage=step.stage,
                detail=step.detail,
            )
        else:
            self.r.event("RunDone", "RUN DONE: every stage passed or was skipped")
        self.r.show("")
        self.r.show(f"Summary of run {self.run_number} ({self.run_rel}):")
        for record in self.records.values():
            commits = ", ".join(c[:12] for c in record.commits) or "-"
            self.r.show(
                f"  {record.stage:<9} {record.status:<8} "
                f"attempts {record.attempts}  commits {commits}"
            )
            for gate in record.gates:
                self.r.show(f"            {gate}")
        self.r.show(f"  agent cost: ${self.cost_usd:.2f}")
        self.r.event(
            "RunSummary",
            "",
            stages=[dataclasses.asdict(r) for r in self.records.values()],
            cost_usd=round(self.cost_usd, 4),
            status="failed" if isinstance(step, pipeline.Fail) else "done",
        )
        return 1 if isinstance(step, pipeline.Fail) else 0

    # -- display ----------------------------------------------------------------------

    def _describe(self, step: pipeline.Step) -> str:
        match step:
            case pipeline.PreRun(stage=stage):
                return f"{stage}: pre-run"
            case pipeline.RunAgent(stage=stage, attempt=attempt):
                return f"{stage}: agent, attempt {attempt}/{self.opts.limits.iterations[stage]}"
            case pipeline.CheckWorkspace(stage=stage):
                return f"{stage}: check the workspace"
            case pipeline.Gate(stage=stage, after_violation=after):
                return f"{stage}: gate" + (
                    " (for the facts; this attempt has failed)" if after else ""
                )
            case pipeline.Commit(stage=stage):
                return f"{stage}: commit"
            case pipeline.Skip(stage=stage):
                return f"{stage}: skip"
            case pipeline.Rework(cycle=cycle):
                return f"rework {cycle}"
        return type(step).__name__

    @staticmethod
    def _describe_result(result: pipeline.Result) -> str:
        match result:
            case pipeline.PreRunDone(gate=g) | pipeline.GateDone(gate=g):
                return "passed" if g.passed else f"failed: {', '.join(g.failed_checks)}"
            case pipeline.AgentDone(outcome=outcome):
                return f"agent {outcome}"
            case pipeline.CommitDone(ok=False, detail=detail):
                return detail
            case pipeline.WorkspaceChecked(clean=clean, detail=detail):
                return "workspace clean" if clean else f"workspace: {detail}"
        return "done"


# --- Command line ------------------------------------------------------------------


def parse_args(argv: Sequence[str] | None = None) -> RunOptions:
    parser = argparse.ArgumentParser(prog="harness.py", description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--feature",
        action="append",
        dest="features",
        help="feature file (repeatable); default: all",
    )
    parser.add_argument(
        "--stage", help=f"comma-separated stages to run, from {','.join(pipeline.STAGES)}"
    )
    parser.add_argument("--no-commit", action="store_true", help="don't commit passed stages")
    parser.add_argument("--mutation-scope", choices=["full", "changed"], default="full")
    parser.add_argument(
        "--quiet", action="store_true", help="don't stream command output (logs stay complete)"
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=cfg.RUN_BUDGET_USD,
        help=f"stop the run once its agents have cost this much (default {cfg.RUN_BUDGET_USD:g})",
    )
    args = parser.parse_args(argv)
    stages = tuple(s.strip() for s in args.stage.split(",")) if args.stage else pipeline.STAGES
    unknown = [s for s in stages if s not in pipeline.STAGES]
    if unknown:
        parser.error(f"unknown stage(s): {', '.join(unknown)}")
    features = tuple(Path(f).as_posix() for f in args.features) if args.features else None
    return RunOptions(
        stages=stages,
        features=features,
        commit=not args.no_commit,
        mutation_scope=args.mutation_scope,
        quiet=args.quiet,
        max_cost_usd=args.max_cost_usd,
    )


def main(argv: Sequence[str] | None = None) -> int:
    return Harness(parse_args(argv), printer=lambda line: print(line, flush=True)).run()


if __name__ == "__main__":
    sys.exit(main())
