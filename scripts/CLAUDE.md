# Internal development harness (CLAUDE.md §8.1–§8.6)

How the dev-only harness in `scripts/` works: §8 of the root `CLAUDE.md`, moved here so it reaches only the sessions that maintain the harness. The root `CLAUDE.md` still applies in full, and section numbers below §8 refer to it.

- **Who reads this:** Claude Code sessions working in `scripts/` (it loads this file when they read files here) and humans. **Harness agents never get it:** the harness injects only the root `CLAUDE.md` (`harness_config.PROJECT_RULES_PATHS`), and Claude Code's own CLAUDE.md loading is off for agents (`CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` from `agent_runner.agent_env`, plus `claudeMdExcludes` in `.claude/harness.settings.json`). Each agent's input already states its write scope, protected paths, gate, attempt limit and allowed commands.
- **Protected** like every `CLAUDE.md`: `**/CLAUDE.md` and `scripts/**` are denied to agents, and the read-only check restores it if it changes.

The harness follows the product's principles (§1–§3): every agent gets a fresh context and facts only, no agent's output reaches another, gates are decided by tool results, and every loop is bounded (§8.6).

## 8.1 Layout

- **`scripts/`**: the harness. Standard library only, never shipped, and not part of the hexagonal layers (§4); `src/coder_frog/` **MUST NOT** import from it. Setup, running and configuration are in `scripts/usage.md`. Files: `harness.py` (runs the pipeline), `pipeline.py` (every decision, as a pure function), `policy.py` (write scopes, protected paths, allowed commands), `workspace.py` (snapshot, diff, restore, commit), `gates.py` (gate checks), `code_rules.py` (static rules on agent code), `crap.py`, `mutation_report.py` and `bdd_report.py` (the detailed reports), `proc.py` (runs commands), `agent_runner.py` (runs one agent), `agent_input.py` with `prompts/` (builds each agent's input), `harness_config.py` (thresholds, timeouts, layout).
- **`specs/features/*.feature`**: coder-frog's own specifications, owned by humans. `tests/fixtures/python_sample/features/` is separate test data.
- **`tests/acceptance/`**: the `pytest-bdd` step definitions that bind `specs/features/`.
- **`.frog-dev/runs/<n>/`** (gitignored; `<n>` is a sequence number): the harness logs, `events.jsonl`, `run.log` and agent transcripts.

## 8.2 Agents and write scopes

Each role may create, modify or delete only paths in its scope; everything else is denied. "Lint" means ruff check, ruff format, mypy and import-linter.

| Role | Write scope | Gate (`scripts/gates.py <stage>`) |
|---|---|---|
| Coder | `src/coder_frog/**`, `tests/unit/**`, `tests/contract/**`, `tests/replay/**`, `tests/fakes/**` | lint, unit tests |
| Cleaner | `src/coder_frog/**`, `tests/unit/**` | lint, CRAP ≤ `crap_max`, 100% line and branch coverage, unit tests |
| Hardener | `tests/unit/**`, `tests/contract/**`, `tests/replay/**`, `tests/fakes/**` | lint, mutmut survivors ≤ max, unit tests |
| QA | `tests/acceptance/**`, `tests/e2e/**` | lint, pytest-bdd on all of `specs/features/` plus `tests/e2e/` (each passing scenario must fail with the product hidden), unit tests |

**Protected for every agent:** `**/*.feature`, `**/CLAUDE.md`, `README.md`, `pyproject.toml`, `poetry.lock`, `.claude/**`, `scripts/**`, `.github/**`, tool configuration at any depth (a nested `pytest.ini`, `ruff.toml`, `pyproject.toml`, … would override the root's), `tests/fixtures/**`, `.frog/**` and `.frog-dev/**`.

**Specs are in English:** a feature file with a `# language:` header other than `en` is refused at run start. With `--feature`, the QA gate counts only those features' scenarios.

**Unreadable for every agent** (`policy.RUN_RECORDS`): other agents' records, so no agent's output reaches another (CLAUDE.md §2.5). That's `.frog-dev/runs/*/agents/**` (prompts, transcripts, final messages), `.frog-dev/runs/*/events.jsonl` and `.frog-dev/runs/*/run.log`. Gate reports in `.frog-dev/runs/<n>/reports/` stay readable.

## 8.3 Enforcement

Every layer is required. Prompts only describe the rules; they never enforce them.

1. **Tool and permission rules.** Each agent runs `claude -p --permission-mode dontAsk --setting-sources project --settings .claude/harness.settings.json` with a fixed tool list, `Edit(<glob>)` allow rules for its write scope only, and `Bash` rules only for its own `scripts/gates.py` commands (the Hardener's `mutation` only with mutant names: full runs are the harness's), the test commands the harness lists and `ruff format` on exactly its own folders. `permissions.deny` covers the protected list (`Edit(…)`) and the run records (`Read(…)`, which also hides them from Glob and Grep); deny always wins.
2. **Hooks**, configured only in `.claude/harness.settings.json` (never `settings.json`, so interactive sessions don't load them). `.claude/hooks/guard_paths.py` runs before every tool call. For a file edit it normalizes the path (absolute, then repo-relative, forward slashes, case-folded on Windows) and checks it against the role's scope and the protected list. For Read, Glob and Grep it blocks any call whose file, folder or pattern reaches the run records. It **fails closed**: if it can't decide, it blocks, including when `FROG_DEV_ROLE` is missing or unknown or `FROG_DEV_PYTHON` is missing (both set by the harness). Bash commands must exactly match one of the role's commands (`scripts/policy.py`); extra arguments are limited to test paths, node ids and a few safe flags, and shell syntax (`;`, `&&`, redirects, `$(…)`) is rejected. The Stop hook `.claude/hooks/stop_gate.py` won't let an agent finish while the unit check fails; each blocked stop costs a turn, and after 3 in a row it lets the agent finish (the gate still judges). QA isn't held, since it can't change the code or the unit tests. An agent's pytest may be pointed only at the test folders (`policy.TEST_RUN_DIRS`).
3. **Post-run checks.** After each agent run, before any gate, the harness compares the working tree with its snapshot. Git-ignored files are tracked by size and modification time, because `git status` never lists them: one created during the run is removed (here and before every gate), and fails the attempt if it's in `.venv/` or `.claude/`; a change to one that existed when the run started can't be undone and stops the run. Out-of-scope changes and symbolic links are reverted, and the attempt fails and counts as an iteration. It also reads the agent's transcript (its own recording of the stream, not the agent's report): a Read, Glob or Grep that reached the run records discards the attempt and reverts all its changes, in scope or not (`RunRecordsRead`). A call reached them if it was aimed at them and not blocked, or if it returned one. Gates run agent-written tests, so every pre-run and gate is checked too: what the tests changed is reverted (read-only files restored) and the gate fails with a `workspace` check; what can't be undone stops the run. Read-only files are compared with their state at run start, not with the last attempt.
4. **Gates are read-only.** Agents may run their own stage's checks, but `scripts/` and all configuration are protected, so they can't change what they check; pytest and ruff get the root `pyproject.toml` explicitly. Gates read the reports, not only exit codes: each report is deleted before its command runs, and a missing report fails the gate. The unit gate needs at least one collected test and no failures, errors, skips or xfails. Lint fails on any suppression comment (`noqa`, `type: ignore`, `# mypy:`, `pragma`, `fmt: off/skip`), on pytest hooks or plugins in agent code (they can rewrite results; fixtures are fine), and on a core (`domain/`, `application/`, `ports/`) that imports anything but pure standard-library modules, pydantic and its own package, reads the clock, opens files, prints or runs code dynamically (`code_rules.py`). Coverage counts every file in `src/coder_frog/`, imported by a test or not. `# pragma: no cover` / `# pragma: no branch` have no effect; only `...` stub bodies and `if TYPE_CHECKING:` blocks are excluded (in `pyproject.toml`).

## 8.4 Commits

- **One commit per stage that passes**, in pipeline order, with exactly the files that stage changed according to the post-run diff (never the agent's claim). It also includes uncommitted files that only this stage may write (`policy.sole_writer`). A run starts from a clean tree, so these are its own work from an earlier cycle, such as QA's step definitions from before a rework. Other staged or unstaged changes are left alone.
- Messages: `feat(coder): …`, `refactor(cleaner): …`, `test(hardener): …`, `test(qa): …`, plus `(rework n)` on rework cycles, each ending with the attribution trailer.
- A skipped stage, or one that changed no files, makes no commit. A failed stage or a reached limit commits nothing and leaves its changes uncommitted for human review.
- It **refuses to run on `main`**: each run creates its own `frog-dev/<n>` branch and commits there. It **refuses to start with uncommitted changes** outside `specs/features/`; uncommitted changes to `specs/features/` are first committed alone as `docs(spec): …`, so every run starts from a recorded spec.
- A commit git refuses (e.g. a hook rejects it) fails the run (`commit_failed`).
- It **never pushes**. `--no-commit` turns commits off for a run.

## 8.5 Mutation testing on Windows

`mutmut` depends on `os.fork`, so on Windows the Hardener's pre-run and gate run it in **WSL2 (Ubuntu)** against the same checkout, with a separate Linux virtualenv provisioned from `poetry.lock`. `scripts/gates.py` calls `wsl.exe` itself with a pinned distro, `cwd` and environment; agents never get direct access to `wsl.exe`. Killing `wsl.exe` on a timeout also ends mutmut's workers inside WSL (checked for real; an opt-in test guards it). On Linux and in CI, `mutmut` runs natively.

## 8.6 Models, limits and timeouts

- **Model:** Sonnet for every role. **Max turns:** Coder 30, Cleaner 25, Hardener 20, QA 20.
- **Cost caps:** per agent run (`AGENT_BUDGET_USD`, Claude Code's `--max-budget-usd`), and for the whole run (`RUN_BUDGET_USD`, `--max-cost-usd`): reaching it stops the run (`over_budget`).
- **Iteration limits:** Coder 7, Cleaner 5, Hardener 5, QA 5, QA rework cycles 5 (these differ from the product defaults in §2.2). A limit counts agent runs in total; an agent failure, timeout or tamper attempt uses one up, but an agent that never got going (couldn't start, or crashed or failed before its first tool call: a lost login, a rate limit) stops the run instead (`agent_unavailable`). Stage counters reset on each rework cycle. Reaching a limit fails the run.
- **Timeouts stop a stuck agent, not a slow one:** an idle limit (no activity while no tool call is running), a limit for one running tool call, and a generous overall limit. A timeout is recorded with its cause and counts as an iteration. Full mutation runs (the Hardener's pre-run and gate) are run by the harness itself, never inside an agent. Current values: `harness-todos.md` (D6).
- **Mutation scope:** `--mutation-scope full|changed`, default `full` (the whole `src/coder_frog/` package); `changed` mutates only source files changed since the run's base commit. The Hardener's pre-run and gate always use the same scope, and the gate output and run summary state it. `mutants/` (mutmut's stored results) is cleared at each Hardener pre-run and kept only between that stage's attempts.
- **No replay command.** Everything is recorded, but `replay` is a product feature of `frog`, not of the internal harness.
