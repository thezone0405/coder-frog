"""Stop hook for internal-harness agents (scripts/CLAUDE.md §8.3, harness-todos.md C).

An agent can't finish while the unit tests fail. When it tries to stop, this
runs the same `unit` check as every gate. Exit 0 lets it stop; exit 2 blocks
the stop and shows stderr (the failing tests) to the agent, which then keeps
working. Each blocked stop costs the agent a turn, so `--max-turns` and the
harness's timeouts bound it; after MAX_BLOCKS blocked stops in a row it lets the
agent finish (the gate still fails), so an agent that can't fix them doesn't spend
its remaining turns being turned back. QA isn't held at all: it can't change the
code or the unit tests, and a failing unit check in its gate means rework anyway.

Loaded only through .claude/harness.settings.json. It fails closed: if the
check can't run, the stop is blocked with the reason.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

FINDINGS_SHOWN = 20
MAX_BLOCKS = 3
NOT_HELD = frozenset({"qa"})  # roles that can't fix failing unit tests


def message(summary: str, findings: list[dict[str, Any]], command: str) -> str:
    lines = [f"You can't finish yet: the unit tests must pass. {summary}"]
    for finding in findings[:FINDINGS_SHOWN]:
        test = finding.get("test", "")
        text = " ".join(str(finding.get("message", "")).split())[:300]
        lines.append(f"- {test} ({finding.get('kind', '')}): {text}" if test else f"- {text}")
    if len(findings) > FINDINGS_SHOWN:
        lines.append(f"- ... and {len(findings) - FINDINGS_SHOWN} more")
    lines.append(f"Fix them, then finish. Check with: {command}")
    return "\n".join(lines)


def _counter(event: object, report_dir: Path) -> Path | None:
    """Where this session's blocked stops are counted; None if it has no usable id."""
    session = event.get("session_id") if isinstance(event, dict) else None
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", session):
        return None
    return report_dir / f"blocks-{session}.txt"


def _blocks(counter: Path | None) -> int:
    if counter is None or not counter.is_file():
        return 0
    try:
        return int(counter.read_text("utf-8").strip() or 0)
    except ValueError:
        return 0


def main() -> int:
    event: object = None
    with contextlib.suppress(ValueError):
        event = json.load(sys.stdin)  # read it whole either way, so the pipe drains
    if os.environ.get("FROG_DEV_ROLE") in NOT_HELD:
        return 0
    try:
        import gates
        import policy
        from harness_config import SCRATCH_REPORT_DIR, ProjectLayout

        ctx = gates.Context(
            layout=ProjectLayout(root=ROOT),
            report_dir=ROOT / SCRATCH_REPORT_DIR / "stop-hook",
        )
        counter = _counter(event, ctx.report_dir)
        if counter is not None and _blocks(counter) >= MAX_BLOCKS:
            counter.unlink(missing_ok=True)
            return 0  # turned back MAX_BLOCKS times already: the gate will judge
        result = gates.run_check("unit", ctx)
        command = f"{policy.VENV_PYTHON} scripts/gates.py unit"
    except Exception as exc:  # noqa: BLE001 - fail closed on anything unexpected
        print(
            f"You can't finish yet: the unit check couldn't run ({type(exc).__name__}: {exc}).",
            file=sys.stderr,
        )
        return 2
    if result.passed:
        if counter is not None:
            counter.unlink(missing_ok=True)
        return 0
    if counter is not None:
        counter.parent.mkdir(parents=True, exist_ok=True)
        counter.write_text(str(_blocks(counter) + 1), encoding="utf-8")
    print(message(result.summary, result.findings, command), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
