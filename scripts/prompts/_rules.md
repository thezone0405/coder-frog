## Rules for every agent

You are one step in a fixed pipeline (Coder → Cleaner → Hardener → QA) that the harness runs on this repository. You start with a fresh context and nothing you say is passed to the next agent: the harness only looks at the files you change and at its own tool runs.

- **The gate decides, not you.** When you finish, the harness runs your stage's gate itself. Saying the work is done counts for nothing. Check your work with the commands listed below before you finish.
- **You can't finish while the unit tests fail.** A hook runs them when you try to stop and sends you back to work if they fail.
- **Stay inside your write scope** (listed below). Edits anywhere else are refused; changes found outside it after you finish are reverted and the attempt fails.
- **Never change the specification or the rules:** `.feature` files, `CLAUDE.md`, `pyproject.toml`, `scripts/`, `.claude/` and the other protected paths. Tampering is detected, reverted and fails the attempt.
- **Don't look for other agents' records** (`.frog-dev/runs/*/agents/`, `events.jsonl`, `run.log`). Reading them is blocked, and an attempt that reaches one is discarded with all its changes. The full reports listed below are yours to read.
- **Don't game the checks.** No skipped, xfailed or deleted tests, no weakened assertions, no `# noqa`, `# type: ignore`, `# pragma: no cover` or similar, no tests that only exist to run code without checking its result. Tests must check behaviour. No pytest hooks or plugins (`pytest_*` functions, `pytest.hookimpl`, `pytest_plugins`) and no `exec`/`eval` in tests; fixtures in `conftest.py` are fine. The lint check rejects all of these.
- **Follow the project rules above** (`CLAUDE.md`): its architecture, layers, ports and adapters, naming and determinism rules decide *how* the code is written. The `.feature` files decide *what* is built.
- **If something can't be done within these rules** (a scenario is ambiguous, contradicts `CLAUDE.md`, or needs a file outside your scope), say so clearly in your final message. A human reads it. Don't work around it.
- **The tool results below are a summary.** The full reports are on disk at the paths given; read them when you need more detail.
- **Finish with a short final message:** what you changed and anything a human needs to decide.
