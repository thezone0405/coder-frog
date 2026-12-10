# Using the internal harness

The internal harness builds coder-frog from its own Gherkin specs. It runs the four agents (Coder → Cleaner → Hardener → QA) on this repository and decides every step from tool results. Its rules are in `scripts/CLAUDE.md`, and the design decisions and remaining work are in `harness-todos.md`. This page covers how to set it up, run it, read what it did, and change its settings.

Commands below are for Windows PowerShell. On Linux or macOS, use `.venv/bin/python` in place of `.venv\Scripts\python.exe`.

## 1. One-time setup

1. **Python environment.** Python 3.12+ and Poetry, with the virtualenv in the project:
   ```
   poetry config virtualenvs.in-project true
   poetry install --with dev
   ```
   This creates `.venv\`. The harness and every gate run with that interpreter.
2. **Claude Code**, installed and signed in (`claude` on `PATH`, then `/login` once). Agents use your existing login.
3. **Mutation testing, Windows only.** mutmut needs `fork`, so on Windows it runs in WSL2 (Ubuntu). Provision the Linux virtualenv from `poetry.lock` once, and again whenever `poetry.lock` changes:
   ```
   wsl.exe -d Ubuntu --cd "/mnt/c/Users/My PC/coder-frog" --exec bash scripts/wsl_setup.sh
   ```
   From Git Bash, put `MSYS_NO_PATHCONV=1` in front of it. The script installs uv, Python 3.12.2 and the locked dependencies into `~/.venvs/coder-frog`, and records a hash of `poetry.lock`. The harness refuses to run the Hardener when that hash doesn't match. On Linux and macOS, mutmut runs natively and this step isn't needed.

## 2. Before a run

- **Write the spec.** Put Gherkin `.feature` files in `specs/features/`, in English (a `# language:` header other than `en` is refused). They're the only thing that says *what* gets built. Agents can't change them.
- **Be on a working branch, not `main`.** The harness refuses to run on `main` (D1) and creates its own `frog-dev/<n>` branch from where you are.
- **Commit or stash everything outside `specs/features/`.** The harness refuses to start with uncommitted changes there (D2). Uncommitted changes *inside* `specs/features/` are fine: the harness commits them first as `docs(spec): …`, so every run starts from a recorded spec.

## 3. Running it

```
.venv\Scripts\python.exe scripts\harness.py
```

That runs every stage on every feature in `specs/features/`. Options:

| Option | What it does |
|---|---|
| `--feature specs/features/x.feature` | Only these features (repeat the option for several; they must be under `specs/features/`). The agents get only these, and the QA gate counts only their scenarios: other features' tests still run, but their failures don't fail the gate. Default: all of them. |
| `--stage coder,cleaner` | Only these stages, always in pipeline order. Default: all four. |
| `--no-commit` | Don't commit passed stages; their changes stay in the working tree. |
| `--mutation-scope full\|changed` | `full` (default) mutates the whole `src/coder_frog/` package; `changed` mutates only the source files changed since the run's base commit (D7). |
| `--quiet` | Don't stream command output to the console. The logs stay complete. |
| `--max-cost-usd 60` | Stop the run once its agents together have cost this much (`over_budget`). Default: `RUN_BUDGET_USD`. |

Examples:

```
.venv\Scripts\python.exe scripts\harness.py --feature specs/features/validate.feature
.venv\Scripts\python.exe scripts\harness.py --stage coder --no-commit
.venv\Scripts\python.exe scripts\harness.py --mutation-scope changed --quiet
```

**Exit codes:** `0` the run finished (every stage passed or was skipped), `1` the run failed and needs your review, `2` the harness refused to start (the message says why; nothing was created).

## 4. What a run does

1. **Checks it may start.** It's a git repository, not on `main`, with no uncommitted changes outside `specs/features/`. There's at least one feature, Claude Code is installed, and, if the Hardener runs, the WSL environment matches `poetry.lock`.
2. **Creates `frog-dev/<n>`.** It commits spec changes first and records the base commit.
3. **Runs each stage:**
   - **Pre-run:** the harness runs the stage's gate first.
   - **Skip:** the Cleaner and Hardener are skipped when the pre-run already passes.
   - **Agent:** a fresh agent works from the results.
   - **Workspace check:** see the guards below.
   - **Gate:** the harness runs the gate again. On a pass, it commits. On a fail, a new agent gets the fresh results, up to the stage's limit.
4. **Ends** with "RUN DONE", or "RUN FAILED (reason)" with everything left uncommitted for review.

**The gates** (`scripts/gates.py`). Every gate also runs `lint` and `unit`:

| Stage | Checks | Passes when |
|---|---|---|
| Coder | lint, unit | ruff check, ruff format, mypy strict (on `src/` and `tests/`) and import-linter are clean, with no suppression comments, pytest hooks or core-rule breaches (`scripts/code_rules.py`); all unit tests pass (at least one runs, none skipped or xfailed) |
| Cleaner | lint, crap, coverage, unit | as above, plus every function's CRAP ≤ 7 and 100% line and branch coverage |
| Hardener | lint, mutation, unit | as above, plus no surviving or unresolved mutant (code with nothing to mutate passes) |
| QA | lint, bdd, unit | as above, plus every scenario in `specs/features/` bound to a pytest-bdd test and passing (and failing when the product is hidden: steps must drive it), and the tests in `tests/e2e/` passing |

**Guards around every agent:**
- It can only edit its own folders and run its own listed commands. Anything else is refused as it happens, through Claude Code's permission rules and the guard hook.
- It can't read other agents' records: their prompts, transcripts and final messages (`.frog-dev/runs/*/agents/`), `events.jsonl` or `run.log`. The gate reports in `.frog-dev/runs/<n>/reports/` stay readable.
- It can't finish while the unit tests fail (the Stop hook), up to 3 turned-back stops in a row; then it may finish and the gate judges. QA isn't held: it can't change the code or the unit tests.
- Its pytest runs only on the test folders (`tests/unit`, `contract`, `replay`, `acceptance`, `e2e`). A symbolic link it creates is reverted and fails the attempt.
- Gates run the agents' tests, so every gate is checked the same way: files the tests changed while it ran are reverted (read-only ones restored) and the gate fails with a `workspace` check that lists them; a change that can't be undone (git internals, a git-ignored file from before the run) stops the run.
- After it finishes, any change to a `.feature` file or `CLAUDE.md` is restored, and any edit outside its folders is reverted. If its transcript shows it reached another agent's records, the whole attempt is discarded and all its changes reverted (`RunRecordsRead`). Each of these fails the attempt. Git-ignored files created during the run (say, a test that wrote `.frog/` into the repo) are removed, here and before every gate; one created in `.venv/` or `.claude/`, where it would take effect, also fails the attempt. A change to a git-ignored file that existed before the run, or to git's own files, can't be undone, so it stops the run.

**When QA fails (D8):**
- QA retries itself when its own work is at fault: lint, an unbound scenario, an error outside any scenario, or a BDD failure no scenario accounts for.
- When bound scenarios or unit tests fail (failing unit tests always, whatever else failed), that's the product's behaviour, so the run goes back to the Coder with the failing results (a *rework cycle*, at most 5), and every later stage runs again. The new Coder starts with a fresh context: the failing results and the list of files the run has changed so far (from git), never what QA said.

**Write scopes** (`scripts/policy.py`):

| Role | May write | Commits as |
|---|---|---|
| Coder | `src/coder_frog/`, `tests/unit/`, `tests/contract/`, `tests/replay/`, `tests/fakes/` | `feat(coder): …` |
| Cleaner | `src/coder_frog/`, `tests/unit/` | `refactor(cleaner): …` |
| Hardener | `tests/unit/`, `tests/contract/`, `tests/replay/`, `tests/fakes/` | `test(hardener): …` |
| QA | `tests/acceptance/`, `tests/e2e/` | `test(qa): …` |

## 5. Reading what happened

The console shows every step, every command, the agent's activity (`-> Edit …`, `<- Bash error: …`, `says: …`) and each gate's figures against its thresholds. Everything is also kept in `.frog-dev/runs/<n>/` (git-ignored):

| Path | Contents |
|---|---|
| `events.jsonl` | Every event, numbered in order: each step and its result, gate figures, agent outcomes, files changed, files restored, commits, the summary. The source of truth. |
| `run.log` | What the console showed, minus streamed command output. |
| `agents/<stage>-r<cycle>-a<attempt>/` | `input.json` (the facts given, with hashes), `prompt.md` (the exact prompt), `command.json`, `transcript.jsonl` (everything the agent did), `stderr.txt`, `run.json` (how it ended, turns, cost, what it said). |
| `reports/<seq>-<stage>-<kind>/` | Every report of that gate run, plus `gate.json` (the full result). |

The detailed reports, each in that report folder:
- `crap-report.json`: per function, its complexity, coverage, CRAP score, risk level, uncovered lines and branches, and what would make it pass
- `coverage.json`
- `mutation-report.json`: per function, its surviving mutants with location, diff and the tests that reach the function
- `bdd-report.json`: per scenario, its steps, the failing step, the error, where it failed and a trimmed traceback
- the raw tool outputs (`unit.xml`, `ruff.json`, `ruff-format.json`, `mypy.jsonl`, `import-linter.txt`, …)

What an agent *says* is shown and recorded, but it never decides anything and never reaches another agent.

## 6. After a run

**It passed.** Review the `frog-dev/<n>` branch: one commit per stage that changed something. Merge it the way you'd merge any branch. The harness never pushes.

**It failed.** The summary and the last `RunFailed` event say why:

| Reason | Meaning |
|---|---|
| `stage_limit` | A stage used all its attempts without passing its gate. |
| `rework_limit` | QA still failed after the last rework cycle. |
| `rework_unavailable` | QA failed on behaviour, but the run had no Coder stage. |
| `unrecoverable_tampering` | An agent changed a git-ignored file or git internals; nothing was restored. Check those files by hand. |
| `commit_failed` | git refused a commit (e.g. a hook rejected it). The stage's files are left uncommitted; the event says why. |
| `over_budget` | The run's agents together reached `--max-cost-usd`. Their last changes are left uncommitted. |
| `agent_unavailable` | The agent never got going: it couldn't start, or it crashed or failed before its first tool call (a lost login, a rate limit, Claude Code missing). Fix that and run again. |
| `error` | The harness itself failed. The `HarnessError` event has the traceback. |
| `interrupted` | You pressed Ctrl+C. The agent or command that was running was stopped. |

Stages that passed before the failure are already committed on the branch. The failing stage's work is left uncommitted, so you can see exactly what it tried with `git status` and `git diff`. Before the next run, commit or discard it. A new run refuses uncommitted changes outside `specs/features/`.

## 7. Running the gates by hand

The same checks the harness uses, without any agent:

```
.venv\Scripts\python.exe scripts\gates.py unit          # or: lint, crap, coverage, mutation, bdd
.venv\Scripts\python.exe scripts\gates.py cleaner       # a whole stage gate: coder, cleaner, hardener, qa
.venv\Scripts\python.exe scripts\gates.py mutation coder_frog.domain.config.x_load__mutmut_3   # targeted mutants
.venv\Scripts\python.exe scripts\gates.py hardener --mutation-scope changed --base <commit>
```

Options: `--report-dir <dir>` (default `.frog-dev/scratch/reports`), `--json <file>` (the full result as JSON), `--quiet`. Exit codes: `0` pass, `1` fail, `2` usage error. The agents run these same commands to check their own work.

## 8. Configuration

The harness has no config file of its own: its settings are Python constants, so a change is versioned and reviewed like code. Agents can't change any of them, because `scripts/`, `.claude/` and `pyproject.toml` are protected.

### `scripts/harness_config.py`

| Setting | Default | What it controls |
|---|---|---|
| `CRAP_MAX` | `7.0` | Highest CRAP score a function may have (Cleaner gate). |
| `COVERAGE_MIN_PERCENT` | `100.0` | Line and branch coverage of `src/coder_frog/` required (Cleaner gate). |
| `MUTATION_SURVIVORS_MAX` | `0` | Surviving mutants allowed (Hardener gate). |
| `COMMAND_TIMEOUTS_S` | unit 10 min, lint 10, crap 15, coverage 15, mutation 90, mutation-results 10, bdd 20 | Kill a hung tool. Generous on purpose. |
| `AGENT_MODEL` | `"sonnet"` | The Claude model every agent uses (D3). |
| `AGENT_TOOLS` | Read, Glob, Grep, Edit, Write, Bash | The only Claude Code tools an agent has. |
| `MAX_TURNS` | Coder 30, Cleaner 25, Hardener 20, QA 20 | Turns per agent run (a blocked Stop counts as one). |
| `AGENT_BUDGET_USD` | Coder 10, others 8 | Cost cap per agent run, in US dollars (Claude Code's `--max-budget-usd`). |
| `RUN_BUDGET_USD` | `60` | Cost cap for all of a run's agents together; `--max-cost-usd` overrides it. |
| `AGENT_TIMEOUTS` | idle 10 min for every role; one tool call 15 min (Hardener 45); overall 60 min (Hardener 120) | Stop a *stuck* agent, not a slow one (D6). The tool-call limit also covers a running hook. |
| `BASH_TIMEOUT_MARGIN_S` | `60` | Claude Code's own Bash timeout is set this far below the tool-call limit, so a long command times out inside the agent first. |
| `ITERATION_LIMITS` | Coder 7, Cleaner 5, Hardener 5, QA 5 | Agent runs per stage per cycle (D4). Timeouts and tamper attempts count. |
| `QA_REWORK_CYCLES` | `5` | Times a failed QA gate may send the work back to the Coder. |
| `PROTECTED_BRANCHES` | `("main",)` | Branches the harness refuses to run on. |
| `RUN_BRANCH_PREFIX` | `"frog-dev/"` | Each run's branch: `frog-dev/<n>`. |
| `RUNS_DIR` | `.frog-dev/runs` | Where run records go. |
| `COMMIT_TYPES`, `COMMIT_TRAILER` | feat / refactor / test / test | Commit message prefix per stage, and the trailer naming the agent. |
| `PROJECT_RULES_PATHS` | `("CLAUDE.md",)` | Files put first in every agent's input, read once per run. |
| `AGENT_INPUT_BUDGET_CHARS` | 60 000 (Hardener 80 000) | Size of the findings part of an input. Findings past it are counted and pointed to in the full report, never silently dropped. |
| `STOP_HOOK_TIMEOUT_S` | `660` | Must match `"timeout"` of the Stop hook in `.claude/harness.settings.json` (a test checks this). |
| `WSL_DISTRO`, `WSL_VENV`, `WSL_LOCK_STAMP` | Ubuntu, `~/.venvs/coder-frog` | Where mutmut runs on Windows. |
| `SCRATCH_REPORT_DIR` | `.frog-dev/scratch/reports` | Reports from gates the agents run themselves. |
| `ProjectLayout` | `src/coder_frog`, `tests/unit` + `contract` + `replay`, `tests/acceptance`, `specs/features` | Where the code, the tests and the specs live. |

### Elsewhere

| File | What it holds |
|---|---|
| `scripts/code_rules.py` | The static rules the lint check adds: no pytest hooks or plugins in agent code, and the core's import allowlist and forbidden calls (`CORE_IMPORTS_ALLOWED`, `CORE_CALLS_FORBIDDEN`). |
| `scripts/policy.py` | Each role's write scope and allowed commands, the protected paths, the run records no agent may read (`RUN_RECORDS`), and the tool caches the post-run check tolerates. |
| `.claude/harness.settings.json` | Settings loaded only by harness agents (`--settings`): the deny rules (`Edit(…)` for protected paths, `Read(…)` for run records; generated from `policy.py`, a test keeps them equal), the guard hook (PreToolUse), the Stop hook, `autoMemoryEnabled: false` and `claudeMdExcludes` (with `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` in the agent's environment, Claude Code loads no CLAUDE.md itself: the root one reaches the agent only through the harness's input, and `scripts/CLAUDE.md` never does). Interactive Claude Code sessions don't load it. |
| `.claude/hooks/guard_paths.py`, `stop_gate.py` | The two hooks. Both block when in doubt. |
| `scripts/prompts/` | `_rules.md` (rules every agent gets) and one file per role. |
| `pyproject.toml` | What the gates measure: the ruff, mypy, import-linter, pytest, coverage and mutmut settings. Coverage exclusions are deliberately narrow (`# pragma: no cover` has no effect). |

Change a threshold or limit in its file and commit the change. Every run records the values it used in its `RunStarted` event.

## 9. Testing the harness itself

```
.venv\Scripts\python.exe -m pytest scripts/tests
```

This runs on throwaway projects, with a scripted fake agent where an agent is needed. Two opt-in groups:

| Variable | Runs |
|---|---|
| `FROG_DEV_MUTATION_TESTS=1` | Real mutmut runs (through WSL on Windows). Slow. |
| `FROG_DEV_AGENT_TESTS=1` | One real Claude Code agent in a sandbox copy of the repo (about $0.02). |

Lint and types:
```
.venv\Scripts\python.exe -m ruff check scripts .claude/hooks
.venv\Scripts\python.exe -m ruff format --check scripts .claude/hooks
$env:MYPYPATH = "scripts"; .venv\Scripts\python.exe -m mypy --strict scripts/harness.py   # and the other modules
```

## 10. Troubleshooting

| Message | Fix |
|---|---|
| `refusing to run on 'main'` | `git switch -c <your-branch>` (or switch to an existing one) and run again. |
| `refusing to start with uncommitted changes outside specs/features/` | Commit or stash the listed files. |
| `no .feature files in specs/features` | Write a spec first. |
| `Claude Code (claude) isn't on PATH` | Install Claude Code and sign in. |
| `the WSL virtualenv is missing or doesn't match poetry.lock` | Run `scripts/wsl_setup.sh` in WSL (section 1). |
| An agent `timed out (idle)` | It produced nothing for 10 minutes with nothing running. Its transcript shows the last thing it did. |
| `OutOfScopeReverted` / `FeatureFileTampered` in the log | The agent tried to change something it may not. It was undone and the attempt counted as failed. |
