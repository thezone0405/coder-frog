"""Stop hook for internal-harness agents (scripts/CLAUDE.md §8.3, harness-todos.md C).

An agent can't finish while the unit tests fail. When it tries to stop, this
runs the same `unit` check as every gate. Exit 0 lets it stop; exit 2 blocks
the stop and shows stderr (the failing tests) to the agent, which then keeps
working. Each blocked stop costs the agent a turn, so `--max-turns` and the
harness's timeouts bound it.

Loaded only through .claude/harness.settings.json. It fails closed: if the
check can't run, the stop is blocked with the reason.
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

FINDINGS_SHOWN = 20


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


def main() -> int:
    with contextlib.suppress(ValueError):
        json.load(sys.stdin)  # the event itself isn't needed; read it so the pipe drains
    try:
        import gates
        import policy
        from harness_config import SCRATCH_REPORT_DIR, ProjectLayout

        ctx = gates.Context(
            layout=ProjectLayout(root=ROOT),
            report_dir=ROOT / SCRATCH_REPORT_DIR / "stop-hook",
        )
        result = gates.run_check("unit", ctx)
        command = f"{policy.VENV_PYTHON} scripts/gates.py unit"
    except Exception as exc:  # noqa: BLE001 - fail closed on anything unexpected
        print(
            f"You can't finish yet: the unit check couldn't run ({type(exc).__name__}: {exc}).",
            file=sys.stderr,
        )
        return 2
    if result.passed:
        return 0
    print(message(result.summary, result.findings, command), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
