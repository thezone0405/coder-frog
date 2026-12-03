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

## B. Gates: `scripts/gates.py`, `scripts/crap.py`

- [ ] Command runner: argument list (no shell), fixed `cwd`, explicit env (`PYTHONHASHSEED=0`, `TZ=UTC`, `LC_ALL=C.UTF-8`), live output streaming, full output recorded, timeout
- [ ] `unit`: pytest + JUnit XML. Pass = exit 0, 0 failures, 0 errors, ≥ 1 test; skips counted and shown
- [ ] `lint`: ruff (JSON output), mypy, import-linter
- [ ] `crap`: coverage JSON + `radon cc -j` → CRAP per function (`comp² × (1 − cov)³ + comp`), threshold `crap_max` 7
- [ ] `mutation`: mutmut through `wsl.exe` (pinned distro, cwd, env), surviving mutants listed with their diffs; optional mutant names for targeted runs; check the WSL venv matches `poetry.lock`
- [ ] Mutation scope (D7): `full` (default) mutates all of `src/coder_frog/`; `changed` mutates only `src/coder_frog/**/*.py` files that differ between the run's base commit and the current tree (sorted). The pre-run and the gate use the same scope. With `changed` and no changed source files, the Hardener stage is skipped with that reason. The gate output and the run summary always state the scope, so a `changed` pass is never mistaken for a full one.
- [ ] `bdd`: pytest-bdd on all of `specs/features/`, per-scenario results
- [ ] Stage gates `coder`, `cleaner`, `hardener`, `qa`, each with the unit check included
- [ ] Every check deletes its report before running; a missing report fails the gate
- [ ] Handle a project with no product code yet (the first Coder run): `src/coder_frog/` and `tests/` don't exist. The pre-run reports that as a fact ("no package, 0 tests") instead of crashing. The gate still fails until the Coder has created them. Covers pytest (exit 5, no tests; `testpaths` missing), mypy (`files` missing), import-linter (root package missing) and mutmut (`source_paths` and test folders missing).
- [ ] Gate output shows the actual figures against the thresholds (e.g. `CRAP max 9.4 > 7 → FAIL (3 functions)`)
- [ ] Tests in `scripts/tests/`

## C. Agent runner

- [ ] Run `claude -p --model sonnet --permission-mode dontAsk --setting-sources project --settings .claude/harness.settings.json --tools … --allowedTools … --max-turns …`
- [ ] Prompt sent through stdin (Windows command-line length limit); `CLAUDECODE` removed from the environment
- [ ] Env per agent: `FROG_DEV_ROLE`, `FROG_DEV_PYTHON`, plus the Bash tool timeout env vars (see Timeouts)
- [ ] Stream `--output-format stream-json`: show each tool call live, save the full transcript
- [ ] Timeouts (D6): idle, per tool call and overall; on timeout, kill the whole process tree and record it as an `AgentTimedOut` iteration
- [ ] Stop hook: the agent can't finish while `gates.py unit` fails (bounded by max turns)
- [ ] Add the Stop hook to `.claude/harness.settings.json` once `gates.py` exists

## D. Agent inputs

- [ ] Role prompts in `scripts/prompts/{coder,cleaner,hardener,qa}.md`
- [ ] Input builders, facts only, in a fixed order: project `CLAUDE.md` first, then feature file(s), normalized tool results (pre-run or failed gate), relevant paths, allowed commands
- [ ] Never include another agent's output. A rework Coder gets fresh failing BDD results.
- [ ] Inputs serialized deterministically (sorted) and recorded before the agent runs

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
- [ ] Don't purge `mutants/` between Hardener attempts (it holds mutmut's incremental results); purge it only at the start of a run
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

- [ ] README findings F1–F11: mark which ones the harness resolves (F1 partly, F2, F3, F5, F11)
- [ ] CI: run `scripts/tests` and the gates in GitHub Actions
- [ ] mutmut 3.9 can also run natively on Windows (`process_isolation = "spawn"`, which it calls the slowest mode). WSL with `fork` stays the default; Windows could be a fallback. If wanted, drop the `sys_platform != 'win32'` marker on mutmut.
