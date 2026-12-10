"""What each internal-harness agent may change, read and run (scripts/CLAUDE.md §8.2, §8.3).

The single source of truth for write scopes, protected paths, unreadable run
records and allowed commands. Used by the guard hook
(.claude/hooks/guard_paths.py), by workspace.py's post-run diff, by the
post-run transcript check (agent_runner.run_record_reads) and by the harness
when it builds an agent's permission rules. Standard library only.

Paths are repo-relative with forward slashes, as git prints them.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

IS_WINDOWS = os.name == "nt"

# The dev virtualenv's interpreter, as agents type it in Bash.
VENV_PYTHON = ".venv/Scripts/python.exe" if IS_WINDOWS else ".venv/bin/python"

# No agent may change these, even when a write scope would match them.
PROTECTED: tuple[str, ...] = (
    # Specifications and project rules (§2.3, §2.6)
    "**/*.feature",
    "specs/**",
    "**/CLAUDE.md",
    "README.md",
    "LICENSE",
    # Packaging and tool configuration: what defines the gates. At any depth: pytest
    # takes its config from the folder it's given and upwards, and ruff uses the
    # closest config to each file, so a nested one would override the root's.
    "**/pyproject.toml",
    "poetry.lock",
    "**/.importlinter",
    "**/setup.cfg",
    "**/tox.ini",
    "**/pytest.ini",
    "**/.pytest.ini",
    "**/pytest.toml",
    "**/.pytest.toml",
    "**/mypy.ini",
    "**/.mypy.ini",
    "**/ruff.toml",
    "**/.ruff.toml",
    "**/.coveragerc",
    "**/.gitignore",
    "**/.gitattributes",
    # The harness itself and its settings
    "scripts/**",
    ".claude/**",
    ".github/**",
    # Repository internals, environment and run data
    ".git/**",
    ".venv/**",
    "**/.frog/**",
    ".frog-dev/**",
    "tests/fixtures/**",
    # Files Python runs automatically at interpreter start-up
    "**/sitecustomize.py",
    "**/usercustomize.py",
    "**/*.pth",
)

# The harness's records of earlier agents: their prompts, transcripts and final
# messages, and the run logs that quote them. No agent may read them, so one
# agent's output never reaches another (CLAUDE.md §2.5). The gate reports next to
# them (.frog-dev/runs/<n>/reports/) stay readable: agents are pointed to them.
RUN_RECORDS: tuple[str, ...] = (
    ".frog-dev/runs/*/agents/**",
    ".frog-dev/runs/*/events.jsonl",
    ".frog-dev/runs/*/run.log",
)
# Folders that hold run records: a Glob or Grep rooted at one would reach them.
_RUN_RECORD_PARENTS: tuple[str, ...] = (".frog-dev", ".frog-dev/runs", ".frog-dev/runs/*")

# Git-ignored places where a new file takes effect by being there: the virtualenv
# (`.pth` files, packages) and Claude Code's settings. A file created there during a
# run is removed like any other the run created (workspace.py), but it also fails
# the agent's attempt.
SENSITIVE_IGNORED: tuple[str, ...] = (".venv/**", ".claude/**")

# Files tools create while agents run tests. Tolerated by the post-run diff;
# the harness deletes them before every gate.
TOOL_CACHES: tuple[str, ...] = (
    "**/__pycache__/**",
    ".pytest_cache/**",
    ".mypy_cache/**",
    ".ruff_cache/**",
    ".import_linter_cache/**",
    ".coverage",
    ".coverage.*",
    "coverage.json",
    "coverage.xml",
    "htmlcov/**",
    "mutants/**",
    # Reports from gates an agent runs itself (harness_config.SCRATCH_REPORT_DIR)
    ".frog-dev/scratch/**",
)


@dataclass(frozen=True)
class Command:
    """A shell command an agent may run, exactly as written."""

    text: str
    # True: extra arguments may follow (checked by `_safe_extra_args`).
    takes_args: bool = False
    purpose: str = ""
    # True: at least one argument must follow (e.g. mutant names, so an agent
    # can't start a full mutation run, which only the harness runs).
    requires_args: bool = False
    # Non-empty: every extra argument that isn't a flag is a path or node id under one
    # of these folders (so pytest can't be pointed at scripts/tests or the fixtures).
    path_prefixes: tuple[str, ...] = ()

    @property
    def usage(self) -> str:
        """The command as shown to agents: `<args>` required, `[args]` optional."""
        if self.requires_args:
            return f"{self.text} <args>"
        return self.text + (" [args]" if self.takes_args else "")

    @property
    def tokens(self) -> tuple[str, ...]:
        return tuple(shlex.split(self.text))


@dataclass(frozen=True)
class Role:
    name: str
    write_scope: tuple[str, ...]
    commands: tuple[Command, ...]


def _gate(
    stage: str, purpose: str, takes_args: bool = False, requires_args: bool = False
) -> Command:
    text = f"{VENV_PYTHON} scripts/gates.py {stage}"
    return Command(text, takes_args or requires_args, purpose, requires_args)


# Test folders an agent's pytest may be pointed at (any role may run any of them).
TEST_RUN_DIRS = ("tests/unit", "tests/contract", "tests/replay", "tests/acceptance", "tests/e2e")
_PYTEST = Command(
    f"{VENV_PYTHON} -m pytest",
    takes_args=True,
    purpose="run pytest (all tests, or test files / node ids under "
    + ", ".join(TEST_RUN_DIRS)
    + ")",
    path_prefixes=TEST_RUN_DIRS,
)
_UNIT = _gate("unit", "the unit-test check every gate includes")

_TESTS = ("tests/unit/**", "tests/contract/**", "tests/replay/**", "tests/fakes/**")


def _ruff_format(*folders: str) -> Command:
    """Format exactly the role's own folders. No arguments, so it can't touch anything else."""
    return Command(
        f"{VENV_PYTHON} -m ruff format {' '.join(folders)}",
        False,
        "format your code (folders that don't exist yet are reported and skipped)",
    )


ROLES: dict[str, Role] = {
    "coder": Role(
        "coder",
        write_scope=("src/coder_frog/**", *_TESTS),
        commands=(
            _PYTEST,
            _UNIT,
            _ruff_format("src/coder_frog", *(t.removesuffix("/**") for t in _TESTS)),
            _gate("coder", "the exact gate for your stage"),
        ),
    ),
    "cleaner": Role(
        "cleaner",
        write_scope=("src/coder_frog/**", "tests/unit/**"),
        commands=(
            _PYTEST,
            _UNIT,
            _ruff_format("src/coder_frog", "tests/unit"),
            _gate("lint", "ruff check, ruff format --check, mypy and import-linter"),
            _gate("crap", "coverage + complexity → CRAP report"),
            _gate("coverage", "line + branch coverage of the package; 100% required"),
            _gate("cleaner", "the exact gate for your stage"),
        ),
    ),
    "hardener": Role(
        "hardener",
        write_scope=_TESTS,
        commands=(
            _PYTEST,
            _UNIT,
            _ruff_format(*(t.removesuffix("/**") for t in _TESTS)),
            _gate("lint", "ruff check, ruff format --check, mypy and import-linter"),
            # Targeted runs only: full mutation runs (the Hardener's pre-run and gate)
            # belong to the harness, never to an agent (scripts/CLAUDE.md §8.6).
            _gate(
                "mutation",
                "mutmut on the given mutant names only "
                "(e.g. coder_frog.domain.config.x_load__mutmut_3)",
                requires_args=True,
            ),
        ),
    ),
    "qa": Role(
        "qa",
        write_scope=("tests/acceptance/**", "tests/e2e/**"),
        commands=(
            _PYTEST,
            _UNIT,
            _ruff_format("tests/acceptance", "tests/e2e"),
            _gate("lint", "ruff check, ruff format --check, mypy and import-linter"),
            _gate("bdd", "pytest-bdd acceptance suite for all of specs/features/"),
            _gate("qa", "the exact gate for your stage"),
        ),
    ),
}


# --- Glob matching -----------------------------------------------------------


@cache
def glob_to_regex(glob: str) -> re.Pattern[str]:
    """`**/` matches zero or more directories, `**` anything, `*` within one segment."""
    out: list[str] = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    # Windows file names are case-insensitive: `FOO.FEATURE` is a feature file.
    return re.compile("^" + "".join(out) + "$", re.IGNORECASE if IS_WINDOWS else 0)


def matches_any(path: str, globs: tuple[str, ...]) -> bool:
    return any(glob_to_regex(g).match(path) for g in globs)


def is_protected(path: str) -> bool:
    return matches_any(path, PROTECTED)


def is_tool_cache(path: str) -> bool:
    return matches_any(path, TOOL_CACHES)


def is_run_record(path: str) -> bool:
    return matches_any(path, RUN_RECORDS)


def reaches_run_records(path: str) -> bool:
    """True if reading or searching at `path` could return run records: it is one,
    lies inside one, or is a folder that holds some. Gate reports don't count."""
    return (
        is_run_record(path) or is_run_record(path + "/x") or matches_any(path, _RUN_RECORD_PARENTS)
    )


def may_write(role: Role, path: str) -> bool:
    """True if `role` may create, modify or delete the repo-relative `path`."""
    return matches_any(path, role.write_scope) and not is_protected(path)


def sole_writer(path: str) -> str | None:
    """The name of the one role that may write `path`; None if none or several may."""
    writers = [name for name, role in ROLES.items() if may_write(role, path)]
    return writers[0] if len(writers) == 1 else None


# --- Path normalization ------------------------------------------------------

_GIT_BASH_DRIVE = re.compile(r"^/([a-zA-Z])/(.*)$")


def to_repo_relative(raw: str, cwd: str | None = None, root: Path = REPO_ROOT) -> str | None:
    """Normalize a path from a tool call to repo-relative POSIX form.

    Returns None when the path is outside the repository (or can't be resolved).
    Resolves `..` and symlinks, accepts Git Bash drive paths (`/c/Users/...`)
    on Windows, and compares case-insensitively there. `root`: the repository
    (this one by default).
    """
    if not raw:
        return None
    if IS_WINDOWS and (m := _GIT_BASH_DRIVE.match(raw)):
        raw = f"{m.group(1)}:/{m.group(2)}"
    path = Path(raw)
    if not path.is_absolute():
        path = Path(cwd or root) / path
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    root_text = str(root.resolve())
    target = os.path.normcase(str(resolved))
    if target == os.path.normcase(root_text):
        return None  # the repository root itself is never a writable file
    if not target.startswith(os.path.normcase(root_text) + os.sep):
        return None
    return str(resolved)[len(root_text) + 1 :].replace(os.sep, "/")


# --- Reading run records -----------------------------------------------------------

_WILDCARD = re.compile(r"[*?\[\]{}]")


def _literal_prefix(pattern: str) -> str:
    """The leading folders of a glob pattern, up to the first one with a wildcard."""
    literal: list[str] = []
    for part in pattern.replace("\\", "/").split("/"):
        if _WILDCARD.search(part):
            break
        literal.append(part)
    return "/".join(literal)


def run_record_target(
    tool: str, tool_input: Mapping[str, Any], cwd: str | None = None, root: Path = REPO_ROOT
) -> str | None:
    """The repo-relative path a Read, Glob or Grep call aims at, if that reaches run
    records (`reaches_run_records`); None otherwise or for any other tool.

    Read: its file. Glob: its folder plus the pattern's literal leading folders
    (`.frog-dev/runs/**` aims at `.frog-dev/runs`). Grep: its folder plus the
    literal leading folders of its `glob` filter.
    """
    if tool == "Read":
        target = str(tool_input.get("file_path") or "")
    elif tool in ("Glob", "Grep"):
        base = str(tool_input.get("path") or cwd or root)
        prefix = _literal_prefix(str(tool_input.get("pattern" if tool == "Glob" else "glob") or ""))
        if prefix and (Path(prefix).is_absolute() or _GIT_BASH_DRIVE.match(prefix)):
            target = prefix
        else:
            target = str(Path(base) / prefix) if prefix else base
    else:
        return None
    rel = to_repo_relative(target, cwd, root)
    return rel if rel is not None and reaches_run_records(rel) else None


# --- Commands ------------------------------------------------------------------

# Shell syntax that could chain, redirect or substitute commands.
_SHELL_META = re.compile(r"[;&|<>$`\\\n\r'\"(){}*?!~#]")
# `ǁ` (U+01C1) appears in mutmut's names for method mutants: `pkg.mod.xǁClassǁmethod__mutmut_1`.
_SAFE_ARG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./:\[\]=,ǁ-]*$")
_SAFE_FLAGS = frozenset({"-q", "-qq", "-v", "-vv", "-x", "-ra", "--lf", "--ff", "--no-header"})


def _safe_extra_args(args: tuple[str, ...], path_prefixes: tuple[str, ...] = ()) -> bool:
    for arg in args:
        if arg in _SAFE_FLAGS:
            continue
        if not _SAFE_ARG.match(arg) or ".." in arg or ".frog-dev" in arg.lower():
            return False
        if path_prefixes:
            path = arg.split("::", 1)[0].removeprefix("./")
            if not any(path == p or path.startswith(p + "/") for p in path_prefixes):
                return False
    return True


def allowed_command(role: Role, command: str) -> Command | None:
    """The role's command that `command` is an allowed use of, or None."""
    if _SHELL_META.search(command):
        return None
    try:
        tokens = tuple(shlex.split(command))
    except ValueError:
        return None
    for cmd in role.commands:
        prefix = cmd.tokens
        if tokens == prefix:
            return None if cmd.requires_args else cmd
        if (
            cmd.takes_args
            and tokens[: len(prefix)] == prefix
            and _safe_extra_args(tokens[len(prefix) :], cmd.path_prefixes)
        ):
            return cmd
    return None


# --- Claude Code permission rules ---------------------------------------------


def allowed_tool_rules(role: Role) -> list[str]:
    """`--allowedTools` rules: read anywhere, edit in scope, run own commands.

    `Edit(<glob>)` covers every file-editing tool, including Write.
    """
    rules = ["Read", "Glob", "Grep"]
    rules += [f"Edit({glob})" for glob in role.write_scope]
    for cmd in role.commands:
        if not cmd.requires_args:
            rules.append(f"Bash({cmd.text})")
        if cmd.takes_args:
            rules.append(f"Bash({cmd.text} *)")
    return rules


def deny_rules() -> list[str]:
    """`permissions.deny` rules for .claude/harness.settings.json (deny wins).

    A `Read(<glob>)` rule also hides the files from Glob and Grep (checked live).
    """
    return [f"Edit({glob})" for glob in PROTECTED] + [f"Read({glob})" for glob in RUN_RECORDS]
