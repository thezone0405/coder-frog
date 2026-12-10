"""Settings for the internal harness (scripts/CLAUDE.md §8.6, harness-todos.md decisions).

One place for thresholds, timeouts and the layout of the project being built.
Standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from policy import REPO_ROOT

# --- Gate thresholds -----------------------------------------------------------

CRAP_MAX = 7.0
COVERAGE_MIN_PERCENT = 100.0  # line + branch coverage of the package by the unit tests
MUTATION_SURVIVORS_MAX = 0

# --- Command timeouts (seconds) -------------------------------------------------
# Generous on purpose: they stop a hung tool, not a slow one (D6).

COMMAND_TIMEOUTS_S: dict[str, int] = {
    "unit": 10 * 60,
    "lint": 10 * 60,
    "crap": 15 * 60,
    "coverage": 15 * 60,
    "mutation": 90 * 60,
    "mutation-results": 10 * 60,
    "bdd": 20 * 60,
}

# --- Agents (D3, D6) ------------------------------------------------------------

AGENT_MODEL = "sonnet"
# Built-in tools an agent has at all; what it may do with them is set per role in policy.py.
AGENT_TOOLS = ("Read", "Glob", "Grep", "Edit", "Write", "Bash")
MAX_TURNS: dict[str, int] = {"coder": 30, "cleaner": 25, "hardener": 20, "qa": 20}
# Cost caps in US dollars: per agent run (Claude Code's --max-budget-usd), and for all of
# a run's agents together (the harness stops the run once it's reached; --max-cost-usd).
AGENT_BUDGET_USD: dict[str, float] = {"coder": 10.0, "cleaner": 8.0, "hardener": 8.0, "qa": 8.0}
RUN_BUDGET_USD = 60.0


@dataclass(frozen=True)
class AgentTimeouts:
    """Stop a stuck agent, not a slow one (D6).

    idle_s: no output at all while no tool call or hook is running.
    tool_call_s: one tool call (or hook) running, measured from its start.
    overall_s: the whole agent run, as a last resort.
    """

    idle_s: float
    tool_call_s: float
    overall_s: float


AGENT_TIMEOUTS: dict[str, AgentTimeouts] = {
    "coder": AgentTimeouts(idle_s=10 * 60, tool_call_s=15 * 60, overall_s=60 * 60),
    "cleaner": AgentTimeouts(idle_s=10 * 60, tool_call_s=15 * 60, overall_s=60 * 60),
    "hardener": AgentTimeouts(idle_s=10 * 60, tool_call_s=45 * 60, overall_s=120 * 60),
    "qa": AgentTimeouts(idle_s=10 * 60, tool_call_s=15 * 60, overall_s=60 * 60),
}
# Claude Code's own Bash timeout is set this much below the tool-call limit, so a long
# command ends with a timeout message to the agent before the harness has to kill it.
BASH_TIMEOUT_MARGIN_S = 60
# Iteration limits (D4): agent runs per stage, in total; a stage's count resets on rework.
ITERATION_LIMITS: dict[str, int] = {"coder": 7, "cleaner": 5, "hardener": 5, "qa": 5}
QA_REWORK_CYCLES = 5

# --- Runs and commits (scripts/CLAUDE.md §8.4, D1, D2) ------------------------------

PROTECTED_BRANCHES = ("main",)  # the harness refuses to run on these (D1)
RUN_BRANCH_PREFIX = "frog-dev/"  # each run commits on frog-dev/<n>
RUNS_DIR = ".frog-dev/runs"  # .frog-dev/runs/<n>/: events, log, inputs, transcripts, reports
COMMIT_TYPES = {"coder": "feat", "cleaner": "refactor", "hardener": "test", "qa": "test"}
COMMIT_TRAILER = "Co-Authored-By: Claude (frog-dev {role} agent) <noreply@anthropic.com>"

# --- Agent inputs (section D) -----------------------------------------------------

# Read once per run and put first in every agent input (CLAUDE.md §2.6).
PROJECT_RULES_PATHS = ("CLAUDE.md",)
# Size of the tool-results part of an input, in characters. Findings past it are
# counted and pointed to in the full report on disk, never silently dropped.
AGENT_INPUT_BUDGET_CHARS: dict[str, int] = {
    "coder": 60_000,
    "cleaner": 60_000,
    "hardener": 80_000,  # diffs take room
    "qa": 60_000,
}

# The Stop hook runs the unit check; this must match "timeout" in .claude/harness.settings.json.
STOP_HOOK_TIMEOUT_S = 11 * 60


WSL_DISTRO = "Ubuntu"
WSL_VENV = ".venvs/coder-frog"  # relative to the WSL user's home; see scripts/wsl_setup.sh
WSL_LOCK_STAMP = ".poetry-lock.sha256"  # inside WSL_VENV

# --- Where gate reports go ------------------------------------------------------

# Agents run gates too; their reports land here. It's a tool cache (policy.py):
# tolerated by the post-run diff and deleted before every harness gate.
SCRATCH_REPORT_DIR = ".frog-dev/scratch/reports"


@dataclass(frozen=True)
class ProjectLayout:
    """Where things live in the project the harness is building."""

    root: Path = REPO_ROOT
    package: str = "coder_frog"
    src_dir: str = "src"
    tests_dir: str = "tests"
    unit_test_dirs: tuple[str, ...] = ("tests/unit", "tests/contract", "tests/replay")
    acceptance_dir: str = "tests/acceptance"
    e2e_dir: str = "tests/e2e"  # run by the QA gate with the acceptance tests
    features_dir: str = "specs/features"
    config_file: str = "pyproject.toml"  # passed explicitly to pytest and ruff
    lint_exclude: tuple[str, ...] = ("tests/fixtures",)  # as ruff's extend-exclude
    # The core's subpackages (CLAUDE.md §4.3): pure, sync, I/O only through ports.
    core_packages: tuple[str, ...] = ("domain", "application", "ports")

    @property
    def package_dir(self) -> str:
        return f"{self.src_dir}/{self.package}"

    def path(self, rel: str) -> Path:
        return self.root / rel

    def existing_unit_test_dirs(self) -> list[str]:
        return [d for d in self.unit_test_dirs if self.path(d).is_dir()]
