"""PreToolUse guard for internal-harness agents (scripts/CLAUDE.md §8.3, layer 2).

Loaded only through .claude/harness.settings.json, which the harness passes to
each agent with `--settings`, so interactive sessions never run it.

Reads the hook event from stdin. The agent's role comes from FROG_DEV_ROLE,
set by the harness. Exit 0 allows the tool call; exit 2 blocks it and shows
stderr to the agent. It fails closed: anything it can't decide is blocked.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

READ_ONLY_TOOLS = frozenset({"Read", "Glob", "Grep"})
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


def decide(event: dict[str, Any], role_name: str | None) -> str | None:
    """None to allow, or the reason the call is blocked."""
    import policy

    role = policy.ROLES.get(role_name or "")
    if role is None:
        return f"unknown or missing FROG_DEV_ROLE ({role_name!r})"

    tool = event.get("tool_name")
    tool_input = event.get("tool_input") or {}

    if tool in READ_ONLY_TOOLS:
        target = policy.run_record_target(tool, tool_input, event.get("cwd"))
        if target is not None:
            return (
                f'"{target}" holds other agents\' records (prompts, transcripts, final '
                "messages); no agent may read them. Gate reports in "
                ".frog-dev/runs/<n>/reports/ are readable."
            )
        return None

    if tool in EDIT_TOOLS:
        raw = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        rel = policy.to_repo_relative(raw, event.get("cwd"))
        if rel is None:
            return f'"{raw}" is outside the repository'
        if policy.is_protected(rel):
            return f'"{rel}" is protected and read-only for every agent'
        if not policy.may_write(role, rel):
            scope = ", ".join(role.write_scope)
            return f'"{rel}" is outside your write scope ({scope})'
        return None

    if tool == "Bash":
        command = str(tool_input.get("command", "")).strip()
        if policy.allowed_command(role, command) is None:
            allowed = "; ".join(c.text + (" [args]" if c.takes_args else "") for c in role.commands)
            return f'command not allowed: "{command}". Allowed: {allowed}'
        return None

    return f'tool "{tool}" is not available to harness agents'


def main() -> int:
    try:
        event = json.loads(sys.stdin.read())
        reason = decide(event, os.environ.get("FROG_DEV_ROLE"))
    except Exception as exc:  # noqa: BLE001 - fail closed on anything unexpected
        reason = f"guard error: {type(exc).__name__}: {exc}"
    if reason is None:
        return 0
    print(f"BLOCKED by harness guard: {reason}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
