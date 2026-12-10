"""Build each agent's input from facts only (CLAUDE.md §2.5, §2.6; scripts/CLAUDE.md; section D).

An input is made of, in this fixed order:

1. the project rules (`CLAUDE.md`), read once per run, always first;
2. the shared rules and the role's instructions (`scripts/prompts/`);
3. the task: stage, attempt against its limit, rework cycle, what the gate checks;
4. the feature file(s), for the Coder and QA;
5. the harness's own tool results: every check's summary, and the findings of
   the failing ones within a size budget (the rest counted and pointed to in the
   full report on disk);
6. on rework, the failing acceptance results from the QA gate (Coder only);
7. on rework, the files changed so far in the run, from git (Coder only);
8. paths: write scope, protected paths, full reports;
9. the commands the agent may run.

Only harness-owned facts go in. Tool results must be `gates.CheckResult`
objects, so an agent's own output (an `AgentRun`, its final message or its
transcript) can't be passed in by mistake. The same facts always give the same
bytes: the input is recorded and hashed before the agent starts.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import gates
import harness_config as cfg
import policy
from harness_config import ProjectLayout

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
FEATURE_ROLES = frozenset({"coder", "qa"})

CHECK_MEANING = {
    "unit": "all unit tests pass (at least one test runs)",
    "lint": (
        "ruff check, ruff format --check, mypy --strict and import-linter report nothing, "
        "and the code has no suppression comments, no pytest hooks and no core-rule breaches"
    ),
    "crap": f"every function's CRAP score is at most {cfg.CRAP_MAX:g}",
    "coverage": f"{cfg.COVERAGE_MIN_PERCENT:g}% line and branch coverage of the package",
    "mutation": f"at most {cfg.MUTATION_SURVIVORS_MAX} surviving mutants, none unresolved",
    "bdd": "every scenario in the feature files is bound to a test and passes",
}


@dataclass(frozen=True)
class TextFile:
    path: str  # repo-relative, forward slashes
    text: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def load_project_rules(
    root: Path, paths: Sequence[str] = cfg.PROJECT_RULES_PATHS
) -> tuple[tuple[TextFile, ...], tuple[str, ...]]:
    """(rules files found, in the configured order; paths that are missing)."""
    found, missing = [], []
    for rel in paths:
        path = root / rel
        if path.is_file():
            found.append(TextFile(rel, path.read_text("utf-8")))
        else:
            missing.append(rel)
    return tuple(found), tuple(missing)


def load_features(
    layout: ProjectLayout, paths: Sequence[str] | None = None
) -> tuple[TextFile, ...]:
    """The given feature files, or every one under the features folder; sorted by path."""
    if paths is None:
        root = layout.path(layout.features_dir)
        files = sorted(root.rglob("*.feature")) if root.is_dir() else []
        paths = [f.relative_to(layout.root).as_posix() for f in files]
    return tuple(TextFile(rel, layout.path(rel).read_text("utf-8")) for rel in sorted(set(paths)))


def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / f"{name}.md").read_text("utf-8").strip()


# --- Rendering tool results --------------------------------------------------------


def _value(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def render_finding(finding: dict[str, Any]) -> str:
    """One finding as a readable block; multi-line values (diffs, tracebacks) indented."""
    lines: list[str] = []
    for key, value in finding.items():
        text = _value(value)
        if "\n" in text:
            lines.append(f"  {key}: |")
            lines.extend(f"      {line}" for line in text.splitlines())
        else:
            lines.append(f"  {key}: {text}")
    return "- " + "\n".join(lines)[2:]


@dataclass(frozen=True)
class RenderedCheck:
    name: str
    passed: bool
    text: str
    findings_total: int
    findings_shown: int


def _check_header(result: dict[str, Any]) -> list[str]:
    lines = [f"### {result['name']}: {'PASS' if result['passed'] else 'FAIL'}", result["summary"]]
    report = result.get("figures", {}).get("report")
    if report:
        lines.append(f"Full report: {report}")
    return lines


def render_results(results: Sequence[dict[str, Any]], budget: int) -> list[RenderedCheck]:
    """Every check's summary; the failing checks' findings within `budget` characters.

    The budget is shared fairly: each failing check gets an equal part of what's
    left, and what it doesn't use passes on to the next. Each failing check
    shows at least its first finding (they're sorted worst first). Findings
    that don't fit are counted, with where to find them.
    """
    failing = [r for r in results if not r["passed"] and r.get("findings")]
    remaining = budget
    rendered: list[RenderedCheck] = []
    failing_left = len(failing)
    for result in results:
        lines = _check_header(result)
        findings = result.get("findings", [])
        shown = 0
        if not result["passed"] and findings:
            share = remaining // max(failing_left, 1)
            used = 0
            lines.append(f"Findings ({len(findings)}):")
            for finding in findings:
                block = render_finding(finding)
                if shown and used + len(block) > share:
                    break
                lines.append(block)
                used += len(block) + 1
                shown += 1
            if shown < len(findings):
                where = result.get("figures", {}).get("report") or "the report files"
                lines.append(f"... and {len(findings) - shown} more findings, see {where}")
            remaining -= used
            failing_left -= 1
        rendered.append(
            RenderedCheck(result["name"], result["passed"], "\n".join(lines), len(findings), shown)
        )
    return rendered


def check_dict(result: gates.CheckResult) -> dict[str, Any]:
    """A check result as recorded in an input: the facts, plus each command and its status
    (not its output, which is in the run's records)."""
    if not isinstance(result, gates.CheckResult):
        raise TypeError(
            f"agent inputs take tool results (gates.CheckResult) only, not {type(result).__name__}"
        )
    return {
        "name": result.name,
        "passed": result.passed,
        "summary": result.summary,
        "figures": result.figures,
        "findings": result.findings,
        "commands": [f"$ {c.display} -> {c.outcome()}" for c in result.commands],
    }


# --- The input --------------------------------------------------------------------


@dataclass(frozen=True)
class AgentInput:
    role: str
    attempt: int
    attempt_limit: int
    rework_cycle: int
    rework_limit: int
    gate_checks: tuple[str, ...]
    project_rules: tuple[TextFile, ...]
    missing_rules: tuple[str, ...]
    features: tuple[TextFile, ...]
    results: tuple[dict[str, Any], ...]
    rework_results: tuple[dict[str, Any], ...]
    budget_chars: int
    write_scope: tuple[str, ...] = field(default=())
    commands: tuple[tuple[str, str], ...] = field(default=())  # (command, purpose)
    changed_files: tuple[tuple[str, str], ...] = field(default=())  # (path, status)

    def render(self) -> str:
        parts = [self._rules_section(), load_prompt("_rules"), load_prompt(self.role)]
        parts.append(self._task_section())
        if self.features:
            parts.append(self._features_section())
        parts.append(self._results_section("## Tool results", self.results, self.budget_chars))
        if self.rework_results:
            parts.append(
                self._results_section(
                    f"## Failing acceptance results from the QA gate "
                    f"(rework {self.rework_cycle} of {self.rework_limit})",
                    self.rework_results,
                    self.budget_chars // 2,
                )
            )
        if self.changed_files:
            parts.append(self._changed_files_section())
        parts.append(self._paths_section())
        parts.append(self._commands_section())
        return "\n\n".join(p.strip() for p in parts) + "\n"

    def _rules_section(self) -> str:
        lines = ["# Project rules"]
        if not self.project_rules:
            lines.append(
                f"No project rules file was found ({', '.join(self.missing_rules)}). "
                "Follow the role instructions and the language's usual conventions."
            )
        for rules in self.project_rules:
            lines += [
                "",
                f'<project_rules path="{rules.path}">',
                rules.text.strip(),
                "</project_rules>",
            ]
        return "\n".join(lines)

    def _task_section(self) -> str:
        lines = [
            "## Task",
            f"Stage: {self.role}. Attempt {self.attempt} of {self.attempt_limit}.",
        ]
        if self.rework_cycle:
            lines.append(
                f"Rework cycle {self.rework_cycle} of {self.rework_limit}: the QA gate failed."
            )
        lines.append("Your gate passes when:")
        lines += [f"- {name}: {CHECK_MEANING[name]}" for name in self.gate_checks]
        return "\n".join(lines)

    def _features_section(self) -> str:
        lines = ["## Feature specification (read-only)"]
        for feature in self.features:
            lines += ["", f'<feature path="{feature.path}">', feature.text.strip(), "</feature>"]
        return "\n".join(lines)

    def _results_section(self, title: str, results: Sequence[dict[str, Any]], budget: int) -> str:
        intro = (
            "From the harness's own tool runs; your gate is decided the same way. "
            "Checks that pass are shown by their summary only."
        )
        rendered = render_results(results, budget)
        return "\n\n".join([title, intro, *[r.text for r in rendered]])

    def _changed_files_section(self) -> str:
        lines = [
            "## Files changed in this run so far",
            "From git: every file under src/ and tests/ that differs from the commit the "
            "run started from (committed by earlier stages, or not committed yet).",
        ]
        lines += [f"- {path} ({status})" for path, status in self.changed_files]
        return "\n".join(lines)

    def _paths_section(self) -> str:
        reports = sorted(
            {
                r["figures"]["report"]
                for r in (*self.results, *self.rework_results)
                if r.get("figures", {}).get("report")
            }
        )
        lines = [
            "## Paths",
            "You may create, edit and delete files only under:",
            *[f"- {glob}" for glob in self.write_scope],
            "Protected (never change): " + ", ".join(policy.PROTECTED),
        ]
        if reports:
            lines.append("Full reports from the runs above:")
            lines += [f"- {path}" for path in reports]
        return "\n".join(lines)

    def _commands_section(self) -> str:
        lines = ["## Commands you may run", "Exactly these (run from the repository root):"]
        lines += [f"- `{command}`: {purpose}" for command, purpose in self.commands]
        lines.append("Anything else run through Bash is refused.")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        """The input as recorded before the agent runs: facts, their hashes and the prompt hash."""
        return {
            "role": self.role,
            "attempt": self.attempt,
            "attempt_limit": self.attempt_limit,
            "rework_cycle": self.rework_cycle,
            "rework_limit": self.rework_limit,
            "gate_checks": list(self.gate_checks),
            "project_rules": [{"path": r.path, "sha256": r.sha256} for r in self.project_rules],
            "missing_rules": list(self.missing_rules),
            "features": [{"path": f.path, "sha256": f.sha256} for f in self.features],
            "results": list(self.results),
            "rework_results": list(self.rework_results),
            "budget_chars": self.budget_chars,
            "write_scope": list(self.write_scope),
            "commands": [list(c) for c in self.commands],
            "changed_files": [{"path": p, "status": s} for p, s in self.changed_files],
            "prompt_sha256": self.sha256(),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False)

    def sha256(self) -> str:
        return hashlib.sha256(self.render().encode("utf-8")).hexdigest()


def build_input(
    role: str,
    *,
    project_rules: tuple[TextFile, ...],
    missing_rules: tuple[str, ...] = (),
    features: tuple[TextFile, ...] = (),
    results: Sequence[gates.CheckResult],
    attempt: int,
    rework_cycle: int = 0,
    rework_results: Sequence[gates.CheckResult] = (),
    changed_files: Sequence[tuple[str, str]] = (),
    budget_chars: int | None = None,
    attempt_limit: int | None = None,
    rework_limit: int | None = None,
) -> AgentInput:
    """One agent's input. `results` are the pre-run's or the failed gate's checks;
    `rework_results` the failing QA gate's checks and `changed_files` the (path,
    status) of every file the run has changed so far, from git (both Coder only,
    on rework)."""
    if role not in policy.ROLES:
        raise ValueError(f"unknown role {role!r}")
    if rework_results and role != "coder":
        raise ValueError("only the Coder gets the failing acceptance results on rework")
    if changed_files and (role != "coder" or not rework_cycle):
        raise ValueError("only the Coder gets the files changed so far, on rework")
    policy_role = policy.ROLES[role]
    return AgentInput(
        role=role,
        attempt=attempt,
        attempt_limit=attempt_limit or cfg.ITERATION_LIMITS[role],
        rework_cycle=rework_cycle,
        rework_limit=cfg.QA_REWORK_CYCLES if rework_limit is None else rework_limit,
        gate_checks=gates.STAGE_CHECKS[role],
        project_rules=project_rules,
        missing_rules=missing_rules,
        features=features if role in FEATURE_ROLES else (),
        results=tuple(check_dict(r) for r in results),
        rework_results=tuple(check_dict(r) for r in rework_results if not r.passed),
        budget_chars=budget_chars or cfg.AGENT_INPUT_BUDGET_CHARS[role],
        write_scope=policy_role.write_scope,
        commands=tuple((c.usage, c.purpose) for c in policy_role.commands),
        changed_files=tuple(sorted(changed_files)),
    )
