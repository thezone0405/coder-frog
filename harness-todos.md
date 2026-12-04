# Internal harness: to-dos

Progress tracker for the dev-only harness described in `CLAUDE.md` §8. Tick items off as they land, with the commit.

## Done

- [x] Guard layer: `scripts/policy.py`, `.claude/hooks/guard_paths.py`, `.claude/harness.settings.json`, `scripts/workspace.py`, tests in `scripts/tests/` (f07c178)
- [x] Dev deps: `pytest-bdd`, `pytest-cov`, `radon`, `mutmut` (non-Windows only) (f07c178)
- [x] WSL provisioning script `scripts/wsl_setup.sh` (f07c178)
- [x] Live check: `--settings` loads with `--setting-sources project`; the hook and deny rules block as intended

## Decisions

| # | Decision |
|---|---|
| D1 | The harness refuses to run on `main`. Each run creates a `frog-dev/<n>` branch and commits there. |
| D2 | The harness refuses to start with uncommitted changes outside `specs/`. Spec changes are committed first as `docs(spec): …`. |
| D3 | Every role uses Sonnet. Max turns: Coder 30, Cleaner 25, Hardener 20, QA 20. |
| D4 | Iteration limits: Coder 7, Cleaner 5, Hardener 5, QA 5, QA rework cycles 2. A limit counts agent runs in total; an agent failure, timeout or tamper attempt uses up one. Stage counters reset on each rework cycle. |
| D5 | Record everything, but no `replay` command for the internal harness. Replay is a product feature of `frog`. |
| D6 | Timeouts detect a stuck agent, not a slow one: an idle timeout, a separate limit per tool call, and a generous overall limit. Full mutation runs are done by the harness, outside any agent. See "Timeouts" below. |
| D7 | Mutation gate scope is set by `--mutation-scope full\|changed`, default `full` (the whole `src/coder_frog/` package). `changed` mutates only the source files changed since the run's base commit, the point where its `frog-dev/<n>` branch started. |

## A. Tool configuration (human-owned, protected)

- [x] import-linter contracts: layers (§4.1), synchronous core (§3.1), nondeterminism through ports (§3.4), no third-party in the core except pydantic (§4.1), adapters independent (§4.5). Each one checked against a planted violation.
- [x] ruff config in `pyproject.toml` (project config replaces any user-level config)
- [x] mypy config (strict, pydantic plugin, `src/coder_frog/`)
- [x] coverage config (source `coder_frog`, branch coverage, relative paths so Windows and WSL reports match)
- [x] mutmut config (`source_paths`, unit/contract/replay test selection); options read from the installed mutmut 3.9.0
- [x] pytest config: `pythonpath = ["src"]` (so mutmut tests its mutated copy), importlib import mode, strict markers and config, `xfail_strict`
- [ ] Not yet enforced: each library confined to its own adapter (e.g. `typer` only in `adapters/driving/cli/`). The core rules above cover §6's requirement.

Out of scope for the harness: `src/coder_frog/` and `tests/` are product code. The harness agents create them from `specs/features/`; the harness never pre-builds them.

## B. Gates: `scripts/gates.py`, `scripts/crap.py` (4f7607f)

- [x] Command runner `scripts/proc.py`: argument list (no shell), fixed `cwd`, explicit env (allow-list plus pinned `PYTHONHASHSEED=0`, `TZ=UTC`, `LC_ALL=C.UTF-8`), live output streaming, full output recorded, timeout that kills the whole process tree. Reusable by the agent runner (C).
- [x] Settings in one place: `scripts/harness_config.py` (thresholds, command timeouts, WSL settings, project layout)
- [x] `unit`: pytest + JUnit XML, on `tests/unit`, `tests/contract`, `tests/replay`. Pass = exit 0, 0 failures, 0 errors, ≥ 1 test run; skips counted and shown
- [x] `lint`: `ruff check` (JSON), `ruff format --check` (JSON), mypy (JSON), import-linter, on the package and `tests/`. Every role may run `ruff format` on exactly its own write-scope folders (fixed command, no arguments). Any tool that doesn't produce a usable result fails the check.
- [x] `crap`: coverage JSON + `radon cc -j` → CRAP per function, threshold `crap_max` 7. The `def` line doesn't count as coverage (it runs on import); radon's duplicate method entries are counted once.
- [x] CRAP report `crap-report.json`, shaped like crap4ts: config, summary (totals, exceeding count and %, average, median, max with risk level, worst function, risk distribution, CRAP load), and per function its span, complexity, coverage %, CRAP with risk level, threshold, `exceeds`, uncovered lines and branches, and for offenders what would pass (minimum coverage at its complexity, maximum complexity at its coverage). No timestamp, sorted, so the same code gives the same file. Risk levels: low ≤ 5, acceptable ≤ `crap_max`, moderate ≤ 30, high > 30. CRAP load = total excess over `crap_max`. The gate's findings (the agent's input) hold only the offenders, worst first.
- [x] Considered and not used: `crap4py` 0.1.1 (text output only; on a probe it gave an untested function 100% coverage, because it counts only branches, and gave one class's method another class's complexity, because it matches methods by bare name) and `pytest-crap` 0.3.0 (terminal tables only; counts blank and docstring lines as uncovered). radon and coverage.py stay the measuring tools; `crap.py` only joins them.
- [x] `mutation`: mutmut through `wsl.exe` (pinned distro, cwd, env); checks the WSL venv matches `poetry.lock`; survivors listed with their diffs. `no tests` counts as surviving; `suspicious`, `segfault` and `not checked` fail the gate as unresolved. Targeted runs take mutant names.
- [x] Mutation scope (D7): `full` (default) or `changed` (`--base <commit>`): only files differing from the base, run as `<module>.x*` globs. Nothing changed → passes with "nothing to mutate", so the harness can skip the Hardener. Every summary states the scope.
- [x] `bdd`: pytest-bdd (JUnit + cucumber JSON) on `tests/acceptance`; every scenario in `specs/features/` must be bound to a test and pass. Unbound scenarios are listed.
- [x] Mutation report `mutation-report.json` (`scripts/mutation_report.py`): summary (by status, mutation score, functions with open mutants), what each status means, and every mutant grouped by function with its exact line and column, the tests that already reach the function, and the diff of every surviving or unresolved mutant (all of them, fetched in batches of 200 per WSL call). Findings for the agent: the functions with open mutants, most first. Locations and tests come from mutmut's internal `mutants/` files and are optional: the report still works without them.
- [x] BDD report `bdd-report.json` (`scripts/bdd_report.py`): every scenario from `specs/features/` with its line, status and runs (outline examples run separately); per run the test that binds it, every step with its line and status, the failed step, the short error, where in project code it failed, and the traceback trimmed to project frames with repo-relative paths. Also lists scenarios that ran but aren't in the feature files (renamed) and failures outside any scenario (e.g. collection errors). Findings: failing runs, then unbound scenarios, then other problems; each failure listed once.
- [x] `coverage`: 100% line and branch coverage of the package by the unit tests (`COVERAGE_MIN_PERCENT`). Files no test imports count as 0%. `# pragma: no cover` / `no branch` are disabled in `pyproject.toml`; only `...` stub bodies and `if TYPE_CHECKING:` blocks are excluded. Findings list each incomplete file with its missing lines and branches.
- [x] Stage gates `coder` (lint + unit), `cleaner` (lint + crap + coverage + unit), `hardener` (lint + mutation + unit), `qa` (lint + bdd + unit). Every gate lints, so tests written by the Hardener and QA are checked too. All checks run even after one fails, so the next agent gets every fact.
- [x] Every check deletes its report before running; a missing report fails the check
- [x] No product code yet: each check reports it as a fact ("src/coder_frog doesn't exist yet", "0 tests (none of tests/unit, … exist yet)", "no .feature files") and fails, without crashing
- [x] Output shows the figures against the thresholds, e.g. `crap: 4 functions, max CRAP 20.00 vs crap_max 7, 1 over -> FAIL`
- [x] Tests in `scripts/tests/`: parsers, CRAP maths, the command runner (env, streaming, timeout kills the tree), and every check run for real against a throwaway sample project. The real mutmut runs are opt-in (`FROG_DEV_MUTATION_TESTS=1`) and pass through WSL.
- [ ] A timeout kills `wsl.exe`, but whether that also stops mutmut inside Linux isn't verified. mutmut has its own per-mutant timeouts; check this before relying on the 90-minute limit.

## C. Agent runner: `scripts/agent_runner.py`

- [x] `claude -p --model sonnet --permission-mode dontAsk --setting-sources project --settings .claude/harness.settings.json --tools Read Glob Grep Edit Write Bash --allowedTools <policy rules> --max-turns <role> --strict-mcp-config --no-session-persistence --output-format stream-json --verbose --include-hook-events`. Never `--bare` (it skips hooks).
- [x] On Windows the real `claude.exe` behind the npm `.cmd` shim is run, never the shim (cmd.exe re-parses arguments)
- [x] Prompt sent through stdin and saved first (`prompt.md`); `CLAUDECODE` and every variable outside proc.py's allow-list are dropped
- [x] Env per agent: `FROG_DEV_ROLE`, `FROG_DEV_PYTHON` (absolute), `BASH_DEFAULT_TIMEOUT_MS` = `BASH_MAX_TIMEOUT_MS` = the role's tool-call limit minus 60 s, so a long command times out inside Claude Code before the harness kills the agent
- [x] Stream read live: tool calls, results, errors, hooks and messages shown as short lines; every line saved to `transcript.jsonl`; also `command.json`, `stderr.txt`, `run.json`
- [x] Timeouts (D6): idle, one tool call or hook (from `hook_started` to `hook_response`, so the Stop hook's unit run isn't idle), overall; the whole process tree is killed. Settings in `harness_config.py` (`MAX_TURNS`, `AGENT_TIMEOUTS`)
- [x] Outcomes: finished, max_turns, failed, timed_out (with which limit), crashed, could_not_start. The agent's final message and claimed edits are recorded, never trusted.
- [x] The working directory is resolved to its long path: with a Windows 8.3 short path (`MYPC~1`) Claude Code refused every in-scope edit, because the relative `Edit(<glob>)` rules didn't match (found in a live run)
- [x] Stop hook `.claude/hooks/stop_gate.py` in `.claude/harness.settings.json` (timeout 660 s): runs the unit check; blocks the stop with the failing tests while it fails; fails closed
- [x] Checked live (Claude Code 2.1.334): `--max-turns` is hidden from `--help` but enforced (`error_max_turns`); a blocked stop costs a turn; the guard hook blocks out-of-scope Bash; in-scope writes work; the Stop hook lets the agent finish once the tests pass
- [x] Tests: a scripted fake `claude` (`scripts/tests/fake_claude.py`) for every outcome and timeout, the tree kill and the records; the Stop hook for real in a throwaway project; a real agent in a sandbox copy of the repo, opt-in (`FROG_DEV_AGENT_TESTS=1`, about $0.02)
- [ ] Sign-in: agents use the existing Claude Code login (found through `USERPROFILE`). Passing `ANTHROPIC_API_KEY` instead isn't supported yet.
- [ ] Optional cost cap per agent (`--max-budget-usd`), not set

## D. Agent inputs: `scripts/agent_input.py`, `scripts/prompts/`

- [x] Prompts: shared rules (`_rules.md`: the gate decides, the Stop hook, write scope, protected files, no gaming, report what can't be done) and one per role (`coder.md`, `cleaner.md`, `hardener.md`, `qa.md`)
- [x] Fixed order: project rules (`CLAUDE.md`, verbatim) first, shared rules, role, task (stage, attempt n of limit, rework cycle, what the gate checks), feature file(s) for the Coder and QA, tool results, failing QA results on rework (Coder only), paths (write scope, protected, full reports), allowed commands
- [x] Facts only: tool results must be `gates.CheckResult` objects, so an agent's output (`AgentRun`, final message, transcript) can't be passed in; command output stays in the records (only the command and its status go in)
- [x] Size budget per role (`AGENT_INPUT_BUDGET_CHARS`) for the findings: shared fairly between failing checks, at least the worst finding of each, the rest counted with the path of the full report. Checks that pass appear as their summary only.
- [x] Deterministic: the same facts give the same bytes; `to_json()` (sorted keys, file hashes, prompt hash) is what the harness records before the agent runs
- [x] `CLAUDE.md` isn't loaded by Claude Code itself in this mode (checked live), so the harness's injected copy is the only one. Auto-memory is switched off (`"autoMemoryEnabled": false` in `.claude/harness.settings.json`, checked live): no notes passed between agents.
- [x] Settings in `harness_config.py`: `ITERATION_LIMITS`, `QA_REWORK_CYCLES`, `PROJECT_RULES_PATHS`, `AGENT_INPUT_BUDGET_CHARS`

## E. Pipeline: `scripts/harness.py`

- [ ] Preconditions: not on `main` (D1), clean tree outside `specs/` (D2), WSL venv ready if the Hardener stage will run
- [ ] Create the `frog-dev/<n>` branch, commit spec changes first
- [ ] Stage loop: pre-run → skip check (Cleaner, Hardener) → agent → read-only and scope check → purge caches → gate → retry until the limit (D4)
- [ ] QA gate failure → rework from the Coder (≤ 2 cycles), all later stages run again
- [ ] Read-only check: hash `**/*.feature` and `CLAUDE.md` before and after every agent run; restore and fail the attempt on any change
- [ ] Out-of-scope changes reverted (`workspace.restore`); unrecoverable changes (ignored files, `.git/hooks`) stop the run
- [ ] One commit per passed stage (`workspace.commit_paths`); none for skipped, failed or limit-reached stages
- [ ] Logs: `.frog-dev/runs/<n>/events.jsonl`, `run.log`, transcripts, reports; end-of-run summary
- [ ] CLI: `--feature <path>`, `--stage a,b`, `--no-commit`, `--mutation-scope full|changed` (default `full`, D7)
- [ ] Record the base commit at the start of the run (used by `--mutation-scope changed`)
- [ ] Don't purge `mutants/` between Hardener attempts (it holds mutmut's incremental results); purge it only at the start of a run. `workspace.purge_tool_caches` needs a `keep` option for this.
- [ ] The harness calls `gates.run_stage` / `gates.run_check` in-process with a per-run `report_dir` under `.frog-dev/runs/<n>/reports/`; agents' own gate runs go to `.frog-dev/scratch/`
- [ ] Tests with a scripted fake agent in `scripts/tests/`

## F. Inputs and setup

- [ ] First spec in `specs/features/`, written by a human. Suggested first slice: `frog validate`.
- [ ] Run `scripts/wsl_setup.sh` once (installs uv 0.13.10 per user, Python 3.12.2 and the locked deps into `~/.venvs/coder-frog`):
      PowerShell: `wsl.exe -d Ubuntu --cd "/mnt/c/Users/My PC/coder-frog" --exec bash scripts/wsl_setup.sh`
      Git Bash: prefix with `MSYS_NO_PATHCONV=1` (otherwise Git Bash rewrites the `/mnt/c/...` path)

## Timeouts (D6)

The goal is to stop a **stuck** agent without interrupting a **slow** one.

| Limit | What it measures | Hardener default | Other roles |
|---|---|---|---|
| Idle | No transcript activity **while no tool call is running** | 10 min | 10 min |
| Tool call | One running tool call, e.g. a targeted mutmut run | 45 min | 15 min |
| Overall | The whole agent run, as a last resort | 120 min | 60 min |

- The harness reads the stream as it arrives. A `tool_use` event starts a tool call and its `tool_result` ends it. While a call is running, the tool-call limit applies instead of the idle limit.
- Claude Code's Bash tool has its own timeout (default 2 min, max 10 min). The harness raises it per role with `BASH_DEFAULT_TIMEOUT_MS` / `BASH_MAX_TIMEOUT_MS`, so the agent's own mutmut run isn't killed at 2 minutes.
- **Full** mutation runs (Hardener pre-run and gate) are run by the harness, not the agent: 90 min limit, output streamed live. The agent only runs **targeted** mutmut runs on the mutants it's working on.
- On timeout: kill the process tree, record `AgentTimedOut` / `CommandTimedOut` with the cause, keep the in-scope edits in the working tree (uncommitted), run the usual checks, and count the iteration. The next agent starts with a fresh context and fresh tool results.
- To make mutation faster: mutmut runs in parallel (4 cores in WSL), keeps `mutants/` between attempts for incremental results, and can later run on the WSL filesystem instead of `/mnt/c` if I/O becomes the bottleneck.
- All limits live in one place in the harness and can be overridden per run.

## Open questions

- [ ] Pylint for the Cleaner: dropped for now in favour of the detailed CRAP report. Revisit later as ruff's `PL` rules in the shared lint check.
- [ ] README findings F1–F11: mark which ones the harness resolves (F1 partly, F2, F3, F5, F11)
- [ ] CI: run `scripts/tests` and the gates in GitHub Actions
- [ ] mutmut 3.9 can also run natively on Windows (`process_isolation = "spawn"`, which it calls the slowest mode). WSL with `fork` stays the default; Windows could be a fallback. If wanted, drop the `sys_platform != 'win32'` marker on mutmut.
