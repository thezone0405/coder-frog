"""Runs the real hook script as Claude Code would: JSON on stdin, exit code out."""

import json
import os
import subprocess
import sys

import pytest

from policy import REPO_ROOT, VENV_PYTHON

HOOK = REPO_ROOT / ".claude" / "hooks" / "guard_paths.py"


def run_hook(payload: object, role: str | None = "coder") -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "FROG_DEV_ROLE"}
    if role is not None:
        env["FROG_DEV_ROLE"] = role
    stdin = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def edit(path: str, tool: str = "Edit") -> dict:
    return {"tool_name": tool, "tool_input": {"file_path": path}, "cwd": str(REPO_ROOT)}


def bash(command: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(REPO_ROOT)}


def read(path: str) -> dict:
    return {"tool_name": "Read", "tool_input": {"file_path": path}, "cwd": str(REPO_ROOT)}


RECORDS = "other agents' records"


@pytest.mark.parametrize(
    "payload",
    [
        edit(str(REPO_ROOT / "src" / "coder_frog" / "x.py")),
        edit("src/coder_frog/x.py", tool="Write"),
        bash(f"{VENV_PYTHON} scripts/gates.py coder"),
        {"tool_name": "Read", "tool_input": {"file_path": str(REPO_ROOT / "CLAUDE.md")}},
        {"tool_name": "Grep", "tool_input": {"pattern": "x"}},
        read(".frog-dev/runs/1/reports/0003-qa-gate-a1/gate.json"),
        {"tool_name": "Glob", "tool_input": {"pattern": "**/*.py"}, "cwd": str(REPO_ROOT)},
    ],
)
def test_allows(payload: dict) -> None:
    res = run_hook(payload)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (edit(str(REPO_ROOT / "specs" / "features" / "run.feature")), "protected"),
        (edit(str(REPO_ROOT / "scripts" / "gates.py"), tool="Write"), "protected"),
        (edit(str(REPO_ROOT / "tests" / "acceptance" / "x.py")), "outside your write scope"),
        (edit(str(REPO_ROOT.parent / "x.py")), "outside the repository"),
        (edit(""), "outside the repository"),
        (bash("git push"), "command not allowed"),
        ({"tool_name": "WebFetch", "tool_input": {"url": "https://x"}}, "not available"),
        (read(".frog-dev/runs/1/agents/qa-r0-a1/run.json"), RECORDS),
        (read(str(REPO_ROOT / ".frog-dev" / "runs" / "1" / "events.jsonl")), RECORDS),
        ({"tool_name": "Glob", "tool_input": {"pattern": ".frog-dev/runs/**/*"}}, RECORDS),
        ({"tool_name": "Grep", "tool_input": {"pattern": "said", "path": ".frog-dev"}}, RECORDS),
    ],
)
def test_blocks(payload: dict, reason: str) -> None:
    res = run_hook(payload)
    assert res.returncode == 2
    assert reason in res.stderr


def test_fails_closed_on_bad_json() -> None:
    res = run_hook("not json")
    assert res.returncode == 2
    assert "guard error" in res.stderr


@pytest.mark.parametrize("role", [None, "", "admin"])
def test_fails_closed_without_a_known_role(role: str | None) -> None:
    res = run_hook(edit("src/coder_frog/x.py"), role=role)
    assert res.returncode == 2
    assert "FROG_DEV_ROLE" in res.stderr
