# Internal harness: to-dos

Progress tracker for the dev-only harness described in `scripts/CLAUDE.md`. Tick items off as they land, with the commit.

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
| D4 | Iteration limits: Coder 7, Cleaner 5, Hardener 5, QA 5, QA rework cycles 5. A limit counts agent runs in total; an agent failure, timeout or tamper attempt uses up one. Stage counters reset on each rework cycle. Amended 2026-12-10: an agent that never got going (couldn't start, or crashed or failed before its first tool call: a lost login, a rate limit) stops the run instead (`agent_unavailable`). |
| D5 | Record everything, but no `replay` command for the internal harness. Replay is a product feature of `frog`. |
| D6 | Timeouts detect a stuck agent, not a slow one: an idle timeout, a separate limit per tool call, and a generous overall limit. Full mutation runs are done by the harness, outside any agent. See "Timeouts" below. |
| D7 | Mutation gate scope is set by `--mutation-scope full\|changed`, default `full` (the whole `src/coder_frog/` package). `changed` mutates only the source files changed since the run's base commit, the point where its `frog-dev/<n>` branch started. |
| D8 | A failed QA gate is QA's to fix (QA retries, up to its limit) when QA's own work is at fault: lint fails, a scenario isn't bound to a test, or something fails outside any scenario (e.g. a collection error). Otherwise (bound scenarios fail, or unit tests fail) it's the product's behaviour: rework from the Coder (≤ 5 cycles). Without a Coder stage in the run, that ends the run. Amended 2026-12-10 (L4): failing unit tests always mean rework, whatever else failed (QA can't change the code or the unit tests); a BDD failure with no failing scenario (e.g. exit code only) is QA's. |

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
- [x] Claude Code loads no `CLAUDE.md` itself, so the harness's injected copy is the only one. Corrected on 2026-12-06: an earlier note said this mode didn't load it, but a canary check on Claude Code 2.1.334 showed the root file loaded at start and `scripts/CLAUDE.md` loaded once a file under `scripts/` was read. Now `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` (`agent_runner.agent_env`) and `claudeMdExcludes: ["**/CLAUDE.md"]` (`.claude/harness.settings.json`) switch it off; each was verified alone with the same canaries, and an opt-in test (`test_real_agent_sees_no_claude_md_loaded_by_claude_code`) keeps checking it. Auto-memory is switched off (`"autoMemoryEnabled": false` in `.claude/harness.settings.json`, checked live): no notes passed between agents.
- [x] Settings in `harness_config.py`: `ITERATION_LIMITS`, `QA_REWORK_CYCLES`, `PROJECT_RULES_PATHS`, `AGENT_INPUT_BUDGET_CHARS`

## E. Pipeline: `scripts/harness.py`, `scripts/pipeline.py`

- [x] Every decision in `pipeline.next_step(state, result)`: a pure function of tool facts (gate pass/fail and figures, the workspace check); no I/O, clock, randomness or agent output. Steps: PreRun, Skip, RunAgent, CheckWorkspace, Gate, Commit, Rework, Done, Fail. The same results always give the same steps (tested).
- [x] The executor (`harness.py`) carries each step out and feeds the result back; it never decides
- [x] Preconditions: a git repo, not on `main` or a detached HEAD (D1), no uncommitted changes outside `specs/` (D2), at least one `.feature` file (or the `--feature` files exist), Claude Code on PATH, the WSL venv matching `poetry.lock` if the Hardener runs. Refusal: exit 2, nothing created.
- [x] Creates `frog-dev/<n>` (n = 1 + the highest run folder or branch number), commits spec changes first as `docs(spec): …`, records the base commit (used by `--mutation-scope changed`)
- [x] Stage loop: pre-run → skip (Cleaner, Hardener, when the pre-run passes) → agent → workspace check → gate → commit, or a new agent up to the stage's limit (D4)
- [x] QA failure routing (D8): QA retries for its own faults; behaviour failures rework from the Coder (≤ 5 cycles), counters reset, every later stage runs again; the Coder gets the failing QA results
- [x] Read-only check: every `.feature` and `CLAUDE.md` (tracked or new) captured before each agent and compared after; changes, additions and deletions restored (`FeatureFileTampered`) and the attempt fails, even if its gate passes
- [x] Out-of-scope changes reverted (`OutOfScopeReverted`); ignored files or git internals changed stop the run (`unrecoverable_tampering`). The run's own folder is excluded from the snapshot (`workspace.snapshot(exclude=…)`).
- [x] No agent reads another agent's records (`policy.RUN_RECORDS`: `.frog-dev/runs/*/agents/**`, `events.jsonl`, `run.log`; gate reports stay readable). Found live on 2026-12-06: an agent could Glob and Read an earlier agent's final message, because the guard allowed every read and the deny rules covered edits only. There are now three layers, each verified live on its own. `Read(…)` deny rules also hide the records from Glob and Grep. The guard hook blocks Read, Glob and Grep aimed at them. The post-run transcript check (`agent_runner.run_record_reads`) discards an attempt that reached them (aimed at them without being blocked, or returning one) and reverts all its changes (`RunRecordsRead`).
- [x] The rework Coder also gets the files changed so far in the run (`workspace.changed_since_commit` against the base commit, `src/` and `tests/`, with status), so it starts from the run's work instead of searching. These are facts from git; QA's words are never included.
- [x] One commit per passed stage with exactly the in-scope files changed since the stage started (from the diff), plus uncommitted files only that stage may write (`policy.sole_writer`). Fixed on 2026-12-06: QA's step definitions from before a rework were never committed, so the run ended with a dirty tree and the next run refused to start. message `feat(coder): …` / `refactor(cleaner): …` / `test(hardener): …` / `test(qa): …` plus `(rework n)`, gate summaries and the trailer; none for skipped, failed or empty stages; `--no-commit` turns them off
- [x] Logs in `.frog-dev/runs/<n>/`: `events.jsonl` (numbered events: every step and result, gate figures, agent outcomes, files changed, commits), `run.log` (what the console showed), `agents/<stage>-r<cycle>-a<attempt>/` (input.json, prompt.md, transcript, stderr, run.json), `reports/<seq>-<stage>-<kind>/` (every report plus gate.json); end-of-run summary
- [x] CLI: `--feature` (repeatable), `--stage a,b`, `--no-commit`, `--mutation-scope full|changed`, `--quiet`. Exit 0 done, 1 failed, 2 refused.
- [x] Tool caches purged before every gate, keeping `mutants/` (mutmut's incremental results) except at the start of a run (`purge_tool_caches(keep=…)`)
- [x] Gates run in-process with a per-step report folder under the run
- [x] Tests: the decision table (`test_pipeline.py`) and whole runs with a scripted fake agent on a throwaway project with real gates (`test_harness.py`): pass, retry with fresh facts (never the agent's words), tampering and out-of-scope changes undone, unrecoverable change, limit reached, Cleaner skipped, QA, `--no-commit`, refusals, spec commit, run numbering

## G. Gate-bypass review (2026-12-10)

Batch 1, done (branch `fix/harness-gate-bypasses`):
- [x] Tool config protected at any depth (`**/pytest.ini`, `**/ruff.toml`, `**/pyproject.toml`, …), and pytest and ruff get the root `pyproject.toml` explicitly (`-c … --rootdir .`, `--config …`). A nested `ruff.toml` silenced lint and a nested `pytest.ini` replaced pytest's config (both shown in a scratch project).
- [x] The unit gate fails on skipped and xfailed tests; lint fails on suppression comments (`gates.find_escape_hatches`: `noqa`, `type: ignore`, `# mypy:`, `pragma`, `fmt: off/skip`).
- [x] `mutants/` is cleared at each Hardener pre-run, so stored mutmut results never outlive the tests they came from.
- [x] The Hardener can't start a full mutation run: `gates.py hardener` is gone from its commands and `mutation` requires mutant names (`Command.requires_args`). `_rules.md` no longer tells every agent to run its gate.
- [x] A failed commit (stage or spec) fails the run (`commit_failed`) instead of carrying on to "RUN DONE".
- [x] The QA gate also runs `tests/e2e/`; a failure there is one of QA's own problems.

Batch 2, done (scan of 2026-12-10, H1 and H2):
- [x] H1: pytest hooks and plugins in agent code fail lint (`code_rules.find_test_hooks`: `pytest_*` functions, `hookimpl`, `pytest_plugins`, `pluginmanager`, `_pytest`/`pluggy`/`mutmut` imports, `exec`/`eval`, `MUTANT_UNDER_TEST`). Fixtures stay allowed.
- [x] H2: the core's purity is checked (`code_rules.find_core_violations`): imports from an allowlist only (pure standard library, pydantic, the package), no `datetime.now()`/`date.today()`, `open`, `print`, `exec`/`eval`/`__import__`. import-linter's contracts also forbid `os`, `pathlib`, `shutil`, `glob`, `tempfile`, `io`, `importlib`, `click`, `rich` and `shellingham` in the core. Shown in a scratch project: `datetime.now()`, `os.environ` and `importlib.import_module("subprocess")` in the domain passed import-linter before.

Still open:
- [x] M2: git-ignored files created during the run are removed (after each agent and before each gate) instead of stopping the run; in `.venv/` or `.claude/` they also fail the attempt (`policy.SENSITIVE_IGNORED`). Only a change to an ignored file that existed at run start is unrecoverable.
- [x] M3: an agent that never got going (couldn't start, or crashed or failed with no tool call) stops the run (`agent_unavailable`) instead of using up attempts and full gate runs (D4 amended).
- [x] M4: an exception or Ctrl+C in the harness records `HarnessError` (with the traceback), `RunFailed` (`error` / `interrupted`) and the summary; the agent's and commands' process trees are killed on interrupt; a check that breaks (`gates.run_check`) is a failed check with the traceback as its finding.
- [x] Low items (scan of 2026-12-10), all done:
  - L1: import-linter layers are optional; the Coder is told the three core packages must exist from its first change (the forbidden contracts name them).
  - L2: lint runs mypy strict on `tests/` too (`explicit_package_bases`, fixtures excluded).
  - L3: the Stop hook lets an agent finish after 3 blocked stops in a row (counted per session), and doesn't hold QA.
  - L4: failing unit tests in the QA gate always mean rework; a BDD failure with no failing scenario is QA's.
  - L5: the full-scope mutation gate passes when there's nothing to mutate (mutmut copied the package but made no mutants; it exits 1 then).
  - L6: an agent's pytest takes paths only under `policy.TEST_RUN_DIRS`.
  - L7: `--feature` narrows the QA gate: only those features' scenarios count (other features' test failures, step-not-found included, are left out); features must be under `specs/features/`.
  - L8: the Cleaner gate's crap and coverage checks share one coverage run (3 test runs down to 2).
  - L9: symbolic links an agent creates are reverted and fail the attempt.
  - L10: cost caps per agent (`--max-budget-usd`) and per run (`--max-cost-usd`, `over_budget`).
  - L11: agent inputs and gate summaries carry no timings (`CommandRun.outcome()`).
  - L12: decided English only (2026-12-10): a `# language:` header other than `en` is refused at run start.
- [x] M1: every pre-run and gate is checked like an agent's work (gates run agent-written tests): changed files reverted, read-only files restored, a failing `workspace` check added to the gate (QA's to fix in the QA gate); git internals or a pre-existing ignored file changed stops the run. Read-only files are compared with their state at run start.
- [x] M5: the QA gate re-runs the acceptance tests with the product hidden (a stub `coder_frog` that fails to import, first on pytest's `pythonpath` and on `PYTHONPATH` for subprocesses); a scenario that still passes is one of QA's own problems (`passes with the product hidden`).
- [ ] Commit without repository hooks (`core.hooksPath`): not done. Git internals are now checked after every agent and gate, so a planted hook stops the run before any commit. Revisit if hooks outside the run become a concern.
- [x] M6: checked with a real WSL run (2026-12-10), no fix needed: a mutmut run timed out mid-run (6 processes, workers included) left nothing behind, because killing `wsl.exe` ends every process it started. Only a process that detaches itself (`setsid`) survives, and mutmut doesn't. No `pkill`, which could kill a mutmut run started by hand elsewhere. Guarded by an opt-in test (`FROG_DEV_MUTATION_TESTS=1`).
- [ ] Agent-written code runs unsandboxed (tests can read run records, write outside the repo, use the network). Needs a sandbox; moving run records outside the workspace is a partial step.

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

- [ ] Linux/macOS: WSL is used on Windows only; elsewhere mutmut runs natively (`gates._mutmut_command`), with `.venv/bin/python` and process-group kills. None of it has run on Linux yet (the CI item would cover it). Gap: the Hardener precondition (`gates.mutation_environment_problem`) only checks the WSL venv, so on Linux it doesn't confirm mutmut is installed.
- [ ] Agent runtimes other than Claude Code (e.g. another vendor's agent): `agent_runner.py` and enforcement layers 1-2 (permission rules, the PreToolUse and Stop hooks) and the activity timeouts are Claude Code features; the pipeline, gates, inputs, workspace checks (layer 3), commits and logs are agent-agnostic. Supporting another runtime needs an agent-runner interface (`AgentRun` is already the shape), an equivalent for each guard (without a pre-execution hook, a sandbox such as a container, since the post-run diff can't undo commands' effects outside the repo), and prompt wording without the Stop hook. Other Claude models only need `AGENT_MODEL`.

- [ ] Pylint for the Cleaner: dropped for now in favour of the detailed CRAP report. Revisit later as ruff's `PL` rules in the shared lint check.
- [ ] README findings F1–F11: mark which ones the harness resolves (F1 partly, F2, F3, F5, F11)
- [ ] CI: run `scripts/tests` and the gates in GitHub Actions
- [ ] mutmut 3.9 can also run natively on Windows (`process_isolation = "spawn"`, which it calls the slowest mode). WSL with `fork` stays the default; Windows could be a fallback. If wanted, drop the `sys_platform != 'win32'` marker on mutmut.
