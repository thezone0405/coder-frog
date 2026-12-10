import json

import pytest

import policy
from policy import REPO_ROOT, ROLES, VENV_PYTHON

CODER, CLEANER, HARDENER, QA = (ROLES[r] for r in ("coder", "cleaner", "hardener", "qa"))


@pytest.mark.parametrize(
    "path",
    [
        "specs/features/run.feature",
        "tests/fixtures/python_sample/features/a.feature",
        "src/coder_frog/sneaky.feature",
        "CLAUDE.md",
        "scripts/CLAUDE.md",
        "tests/fixtures/python_sample/CLAUDE.md",
        "pyproject.toml",
        "scripts/gates.py",
        ".claude/hooks/guard_paths.py",
        ".git/hooks/pre-commit",
        ".venv/Lib/site-packages/x.py",
        ".frog/runs/1/events.jsonl",
        ".frog-dev/runs/1/run.log",
        "src/sitecustomize.py",
        "src/coder_frog/evil.pth",
        # Nested tool config would override the root's (pytest, ruff look nearby first)
        "tests/unit/pytest.ini",
        "tests/acceptance/pytest.ini",
        "tests/acceptance/.pytest.ini",
        "tests/unit/pytest.toml",
        "tests/unit/pyproject.toml",
        "tests/unit/setup.cfg",
        "tests/unit/tox.ini",
        "src/coder_frog/ruff.toml",
        "src/coder_frog/.ruff.toml",
        "src/coder_frog/pyproject.toml",
        "src/coder_frog/mypy.ini",
        "src/coder_frog/.coveragerc",
        "src/coder_frog/.gitignore",
        "tests/e2e/.gitattributes",
    ],
)
def test_protected_paths(path: str) -> None:
    assert policy.is_protected(path)
    assert not any(policy.may_write(role, path) for role in ROLES.values())


@pytest.mark.skipif(not policy.IS_WINDOWS, reason="case-insensitive only on Windows")
def test_protection_ignores_case_on_windows() -> None:
    assert policy.is_protected("specs/Features/RUN.FEATURE")
    assert policy.is_protected("SCRIPTS/gates.py")


@pytest.mark.parametrize(
    ("role", "path", "allowed"),
    [
        (CODER, "src/coder_frog/domain/gates/unit.py", True),
        (CODER, "tests/unit/domain/test_unit_gate.py", True),
        (CODER, "tests/acceptance/test_run.py", False),
        (CODER, "src/other_pkg/x.py", False),
        (CODER, "tests/conftest.py", False),
        (CLEANER, "src/coder_frog/application/orchestrator.py", True),
        (CLEANER, "tests/contract/test_x.py", False),
        (HARDENER, "tests/unit/test_x.py", True),
        (HARDENER, "src/coder_frog/domain/x.py", False),
        (QA, "tests/acceptance/steps/test_run_steps.py", True),
        (QA, "tests/e2e/test_frog_run.py", True),
        (QA, "src/coder_frog/domain/x.py", False),
        (QA, "tests/unit/test_x.py", False),
    ],
)
def test_write_scopes(role: policy.Role, path: str, allowed: bool) -> None:
    assert policy.may_write(role, path) is allowed


def test_glob_double_star_matches_zero_directories() -> None:
    assert policy.glob_to_regex("**/*.feature").match("top.feature")
    assert policy.glob_to_regex("src/**").match("src/a/b/c.py")
    assert not policy.glob_to_regex("src/*").match("src/a/b.py")


class TestToRepoRelative:
    def test_absolute_inside(self) -> None:
        raw = str(REPO_ROOT / "src" / "coder_frog" / "x.py")
        assert policy.to_repo_relative(raw) == "src/coder_frog/x.py"

    def test_relative_uses_cwd(self) -> None:
        assert policy.to_repo_relative("x.py", str(REPO_ROOT / "tests")) == "tests/x.py"

    def test_dotdot_is_resolved(self) -> None:
        raw = str(REPO_ROOT / "tests" / "unit" / ".." / ".." / "CLAUDE.md")
        assert policy.to_repo_relative(raw) == "CLAUDE.md"

    def test_outside_repo(self) -> None:
        assert policy.to_repo_relative(str(REPO_ROOT.parent / "elsewhere.py")) is None
        assert policy.to_repo_relative(str(REPO_ROOT / ".." / "x.py")) is None

    def test_root_and_empty(self) -> None:
        assert policy.to_repo_relative(str(REPO_ROOT)) is None
        assert policy.to_repo_relative("") is None

    @pytest.mark.skipif(not policy.IS_WINDOWS, reason="Git Bash paths are Windows-only")
    def test_git_bash_drive_path(self) -> None:
        drive, rest = str(REPO_ROOT).split(":", 1)
        raw = f"/{drive.lower()}{rest.replace(chr(92), '/')}/src/coder_frog/x.py"
        assert policy.to_repo_relative(raw) == "src/coder_frog/x.py"


class TestAllowedCommand:
    @pytest.mark.parametrize(
        ("role", "command"),
        [
            (CODER, f"{VENV_PYTHON} scripts/gates.py coder"),
            (CODER, f"{VENV_PYTHON} scripts/gates.py unit"),
            (CODER, f"{VENV_PYTHON} -m pytest"),
            (CODER, f"{VENV_PYTHON} -m pytest -q tests/unit/test_x.py::test_a[1-2]"),
            (HARDENER, f"{VENV_PYTHON} scripts/gates.py mutation coder_frog.x.y__mutmut_3"),
            (HARDENER, f"{VENV_PYTHON} scripts/gates.py mutation coder_frog.m.xǁKǁrun__mutmut_2"),
            (QA, f"{VENV_PYTHON} scripts/gates.py bdd"),
            (QA, f"{VENV_PYTHON} -m pytest tests/acceptance tests/unit/test_x.py"),
            (CODER, f"{VENV_PYTHON} -m pytest tests/contract/"),
        ],
    )
    def test_allowed(self, role: policy.Role, command: str) -> None:
        assert policy.allowed_command(role, command) is not None

    @pytest.mark.parametrize(
        ("role", "command"),
        [
            (CODER, f"{VENV_PYTHON} scripts/gates.py coder; rm -rf src"),
            (CODER, f"{VENV_PYTHON} scripts/gates.py coder && echo hi"),
            (CODER, f"{VENV_PYTHON} scripts/gates.py coder > CLAUDE.md"),
            (CODER, f"{VENV_PYTHON} scripts/gates.py coder extra"),
            (CODER, f"{VENV_PYTHON} scripts/gates.py qa"),
            (CODER, f"{VENV_PYTHON} scripts/gates.py mutation"),
            (CODER, f"{VENV_PYTHON} -m pytest --basetemp=src"),
            (CODER, f"{VENV_PYTHON} -m pytest -p evil_plugin"),
            (CODER, f"{VENV_PYTHON} -m pytest -o addopts="),
            (CODER, f"{VENV_PYTHON} -m pytest ../other"),
            (CODER, f"{VENV_PYTHON} -m pytest $(cat x)"),
            (CODER, f"{VENV_PYTHON} -c 'import os'"),
            (CODER, "python -m pytest"),
            (CODER, "git commit -am done"),
            (CODER, "wsl.exe -d Ubuntu"),
            (CODER, f"{VENV_PYTHON} -m pytest\nrm -rf src"),
            (CLEANER, f"{VENV_PYTHON} scripts/gates.py coder"),
            (CODER, f"{VENV_PYTHON} scripts/gates.py coverage"),
            (CLEANER, f"{VENV_PYTHON} -m ruff format src/coder_frog tests/unit scripts"),
            (CLEANER, f"{VENV_PYTHON} -m ruff format ."),
            (CLEANER, f"{VENV_PYTHON} -m ruff check --fix"),
            (HARDENER, f"{VENV_PYTHON} -m ruff format src/coder_frog tests/unit"),
            (CLEANER, f"{VENV_PYTHON} scripts/gates.py coverage extra"),
            (CODER, f"{VENV_PYTHON} -m pytest tests/unit/.frog-dev/runs/1/run.log"),
            # pytest only on the test folders: not the harness's tests, fixtures or code
            (CODER, f"{VENV_PYTHON} -m pytest scripts/tests"),
            (CODER, f"{VENV_PYTHON} -m pytest tests"),
            (CODER, f"{VENV_PYTHON} -m pytest tests/fixtures/python_sample"),
            (CODER, f"{VENV_PYTHON} -m pytest tests/unitx/test_a.py"),
            (QA, f"{VENV_PYTHON} -m pytest src/coder_frog"),
            # Full mutation runs belong to the harness: names are required
            (HARDENER, f"{VENV_PYTHON} scripts/gates.py mutation"),
            (HARDENER, f"{VENV_PYTHON} scripts/gates.py hardener"),
        ],
    )
    def test_blocked(self, role: policy.Role, command: str) -> None:
        assert policy.allowed_command(role, command) is None


# --- Run records: no agent reads another agent's words ----------------------------


@pytest.mark.parametrize(
    "path",
    [
        ".frog-dev/runs/3/agents/qa-r0-a1/run.json",
        ".frog-dev/runs/3/agents/coder-r1-a2/transcript.jsonl",
        ".frog-dev/runs/12/events.jsonl",
        ".frog-dev/runs/12/run.log",
    ],
)
def test_run_records(path: str) -> None:
    assert policy.is_run_record(path)
    assert policy.reaches_run_records(path)


@pytest.mark.parametrize(
    "path",
    [
        ".frog-dev/runs/3/reports/0004-coder-gate-a1/gate.json",
        ".frog-dev/runs/3/reports",
        ".frog-dev/scratch/reports/unit.xml",
        "src/coder_frog/x.py",
        "scripts/CLAUDE.md",
    ],
)
def test_gate_reports_and_everything_else_are_readable(path: str) -> None:
    assert not policy.reaches_run_records(path)


@pytest.mark.parametrize("path", [".frog-dev", ".frog-dev/runs", ".frog-dev/runs/7"])
def test_folders_holding_run_records_reach_them(path: str) -> None:
    assert policy.reaches_run_records(path)
    assert not policy.is_run_record(path)


@pytest.mark.parametrize(
    ("tool", "tool_input", "expected"),
    [
        (
            "Read",
            {"file_path": ".frog-dev/runs/1/agents/qa-r0-a1/run.json"},
            ".frog-dev/runs/1/agents/qa-r0-a1/run.json",
        ),
        (
            "Read",
            {"file_path": str(REPO_ROOT / ".frog-dev" / "runs" / "1" / "events.jsonl")},
            ".frog-dev/runs/1/events.jsonl",
        ),
        ("Read", {"file_path": "tests/../.frog-dev/runs/1/run.log"}, ".frog-dev/runs/1/run.log"),
        ("Read", {"file_path": ".frog-dev/runs/1/reports/0003-qa-gate-a1/gate.json"}, None),
        ("Read", {"file_path": "src/coder_frog/x.py"}, None),
        ("Glob", {"pattern": ".frog-dev/runs/**/*"}, ".frog-dev/runs"),
        ("Glob", {"pattern": "**/*.json", "path": ".frog-dev/runs/1"}, ".frog-dev/runs/1"),
        (
            "Glob",
            {"pattern": f"{REPO_ROOT.as_posix()}/.frog-dev/runs/2/agents/**"},
            ".frog-dev/runs/2/agents",
        ),
        # From the root: names only, which the deny rules hide anyway.
        ("Glob", {"pattern": "**/run.json"}, None),
        ("Glob", {"pattern": "*.json", "path": ".frog-dev/runs/1/reports"}, None),
        ("Grep", {"pattern": "said", "path": ".frog-dev/runs"}, ".frog-dev/runs"),
        ("Grep", {"pattern": "said", "glob": ".frog-dev/runs/**"}, ".frog-dev/runs"),
        ("Grep", {"pattern": "x"}, None),
        ("Edit", {"file_path": ".frog-dev/runs/1/run.log"}, None),  # edits: PROTECTED's job
    ],
)
def test_run_record_target(tool: str, tool_input: dict[str, str], expected: str | None) -> None:
    assert policy.run_record_target(tool, tool_input) == expected


def test_deny_rules_hide_run_records_from_reading() -> None:
    reads = [r for r in policy.deny_rules() if r.startswith("Read(")]
    assert reads == [f"Read({glob})" for glob in policy.RUN_RECORDS]


def test_agent_gate_reports_are_tolerated_tool_caches() -> None:
    assert policy.is_tool_cache(".frog-dev/scratch/reports/unit.xml")
    assert not policy.is_tool_cache(".frog-dev/runs/1/events.jsonl")


@pytest.mark.parametrize(
    "command",
    [
        f"{VENV_PYTHON} scripts/gates.py mutation coder_frog.*",
        f"{VENV_PYTHON} scripts/gates.py mutation --report-dir=src",
        f"{VENV_PYTHON} scripts/gates.py hardener --mutation-scope changed",
    ],
)
def test_agents_cant_pass_gate_options_or_globs(command: str) -> None:
    assert policy.allowed_command(HARDENER, command) is None


@pytest.mark.parametrize(
    ("path", "writer"),
    [
        ("tests/acceptance/test_x.py", "qa"),
        ("tests/e2e/test_x.py", "qa"),
        ("src/coder_frog/x.py", None),  # Coder and Cleaner
        ("tests/unit/test_x.py", None),  # Coder, Cleaner and Hardener
        ("tests/contract/test_x.py", None),  # Coder and Hardener
        ("scripts/gates.py", None),  # protected: nobody
        ("README.md", None),
    ],
)
def test_sole_writer(path: str, writer: str | None) -> None:
    assert policy.sole_writer(path) == writer


def test_write_scopes_are_not_protected() -> None:
    for role in ROLES.values():
        for glob in role.write_scope:
            assert not policy.is_protected(glob.replace("**", "x")), (role.name, glob)


def test_allowed_tool_rules() -> None:
    rules = policy.allowed_tool_rules(HARDENER)
    assert "Edit(tests/unit/**)" in rules
    assert f"Bash({VENV_PYTHON} scripts/gates.py mutation *)" in rules
    assert f"Bash({VENV_PYTHON} scripts/gates.py hardener *)" not in rules
    assert not any(r.startswith("Edit(src") for r in rules)


def test_the_hardener_can_only_run_targeted_mutation() -> None:
    rules = policy.allowed_tool_rules(HARDENER)
    assert f"Bash({VENV_PYTHON} scripts/gates.py mutation)" not in rules
    assert f"Bash({VENV_PYTHON} scripts/gates.py hardener)" not in rules
    mutation = next(c for c in HARDENER.commands if c.text.endswith("gates.py mutation"))
    assert mutation.requires_args
    assert mutation.usage.endswith("mutation <args>")


def test_harness_settings_deny_list_matches_policy() -> None:
    settings = json.loads((REPO_ROOT / ".claude" / "harness.settings.json").read_text("utf-8"))
    assert settings["permissions"]["deny"] == policy.deny_rules()


def test_cleaner_may_run_the_coverage_check() -> None:
    assert policy.allowed_command(CLEANER, f"{VENV_PYTHON} scripts/gates.py coverage") is not None


def test_ruff_format_covers_exactly_the_write_scope() -> None:
    for role in (CODER, CLEANER, HARDENER, QA):
        (command,) = [c for c in role.commands if " -m ruff format " in c.text]
        assert not command.takes_args
        folders = command.text.split(" -m ruff format ")[1].split()
        assert sorted(f"{f}/**" for f in folders) == sorted(role.write_scope)
        assert policy.allowed_command(role, command.text) is not None
