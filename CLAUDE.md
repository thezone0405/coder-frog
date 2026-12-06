# CLAUDE.md

coder-frog is a **standalone, language-agnostic orchestration harness** for deterministic, spec-driven coding. Started inside a project directory, it reads the project's `FROG.yaml` and Gherkin `.feature` files and drives a fixed pipeline of AI agents (Coder → Cleaner → Hardener → QA). Deterministic tool runs (unit, lint/CRAP, mutation, BDD) feed every agent and decide every gate. Python is the first target language; others come later as adapters, without changing the core.

**MUST** / **MUST NOT** are hard rules: code that breaks one is wrong even if it works. If a task seems to need breaking one, stop and ask (a harness agent says so in its final message). Don't work around it.

## 1. Priority order

When goals conflict: (1) **sequence of execution / determinism**: the same inputs give the same pipeline steps, events, agent inputs and gate decisions, in the same order; (2) **transparency**: everything is visible live and in the logs (§3.6); (3) **architectural boundaries** (§4); (4) correctness of individual features; (5) performance and concurrency. Never trade (1) or (2) for (5). Parallelism is allowed only where it can't change the order of observable events.

Agents (LLMs) aren't deterministic, and we don't pretend they are. The **harness** is: given the same recorded agent outputs and tool results, it **MUST** make the same decisions (next stage, each agent's input, each gate's result). Agent outputs are recorded so any run can be replayed exactly (§3.5).

## 2. Product model

### 2.1 Standalone runtime

- coder-frog is its own CLI. At runtime it **MUST NOT** depend on npm, Poetry, pip or any other package manager or CLI. Poetry is only for developing and building coder-frog; end users never need it.
- It runs only commands **declared in the project's `FROG.yaml`**, never guessing or hardcoding the project's tooling.
- The directory it's invoked from is the workspace root; all paths resolve against it.

### 2.2 Inputs

- **`FROG.yaml`** (project root): the project–harness contract: each stage's commands, how their output is read, thresholds and iteration limits. It's validated against a schema at startup; an invalid config stops the run before any agent starts.
- **Gherkin `.feature` files:** the **primary specification** and the source of truth for "done". The Coder implements exactly what they specify.
- **The target project's `CLAUDE.md`:** governs **how** code is written; the features define **what** is built (§2.6).

Illustrative shape (**provisional**: the schema lives in `domain/config`; keep this in sync with it):

```yaml
version: 1
language: python
features: features/     # where .feature files live
project_rules:          # §2.6
  paths: [CLAUDE.md]    # default; read in this order
  required: false       # true = stop the run if missing
commands:
  unit: { run: "pytest -q", format: junit, report: .frog/reports/unit.xml }
  lint: { run: "ruff check .", format: ruff-json, report: .frog/reports/lint.json }
  crap: { run: "...", format: crap-json, report: .frog/reports/crap.json }
  mutation: { run: "...", format: mutation-json, report: .frog/reports/mutation.json }
  bdd: { run: "...", format: cucumber-json, report: .frog/reports/bdd.json }
thresholds:             # configurable per project; defaults shown
  crap_max: 7           # kept deliberately low
  mutation_survivors_max: 0
limits:                 # every loop MUST be bounded; reaching a limit fails the run (§2.4)
  coder_iterations: 3
  cleaner_iterations: 3
  hardener_iterations: 3
  qa_rework_cycles: 2
```

### 2.3 Agents

Agents are **pluggable roles** (these four are the initial set, not a closed list) and **ephemeral**: each invocation is a new agent with a clean context (§2.5).

| Agent | Responsibility | Pre-run | Input (facts only) | Stage done when (gate) |
|---|---|---|---|---|
| **Coder** | Implements the scenarios. Writes unit tests, which also record what changed and why | `unit` | Feature file(s), unit results; on rework also the failing BDD results | **All unit tests pass** |
| **Cleaner** | Code cleanliness: lint and lower CRAP scores | `lint` + `crap` | Lint and CRAP results | Lint passes, CRAP ≤ `crap_max`, unit tests pass |
| **Hardener** | Kills surviving mutants by strengthening tests | `mutation` | Surviving mutants | Survivors ≤ `mutation_survivors_max`, unit tests pass |
| **QA** | Owns the acceptance tests (BDD): writes and fixes step definitions and acceptance-test code, analyses BDD results, does end-to-end QA of the feature | `bdd` | Feature file(s), BDD results | BDD passes, unit tests pass |

Every input starts with the target project's `CLAUDE.md` (§2.6). **Threshold defaults** (`crap_max: 7`, `mutation_survivors_max: 0`) apply when `FROG.yaml` sets no value. They live only in the `domain/config` schema, never repeated in code. The effective value and its source (`FROG.yaml` or default) are shown at run start (§3.6).

**Hard rule: `.feature` files are read-only for every agent.** No agent, of any current or future role, **MAY** create, modify, rename or delete one: the specification belongs to humans. (QA may change step definitions and acceptance-test code, never the `.feature` files.) Prompts say so, but the harness **MUST NOT** rely on that:

- Before each agent run it hashes every `.feature` file in the workspace (sorted path order); after the run, before any gate, it checks again. Any difference (changed, added, removed, renamed) emits `FeatureFileTampered`; the files are restored from the snapshot and the agent step fails.
- Where the `Workspace`/`AgentRunner` adapter can, `.feature` paths are also write-denied to agents as a first line of defence. The hash check stays mandatory regardless.
- If a feature seems wrong, ambiguous or impossible, the agent says so in its output. The harness records and shows it, and a human decides.

### 2.4 Pipeline (the state machine)

Each stage runs **tools, then the agent, then the tools again**:

1. **Pre-run** the stage's `FROG.yaml` commands. Tests always run before any agent.
2. **Skip** (Cleaner and Hardener only): if the pre-run already passes the gate, record and show `StageSkipped` and move on. Coder and QA are never skipped.
3. **Agent:** a new ephemeral agent, its context built from the pre-run's **factual results** (§2.5), inside the read-only guards (§2.3).
4. **Gate:** re-run the stage's commands **plus the unit tests** (an agent that breaks them fails its gate). Pass: next stage. Fail: back to step 3 with the new results and a new agent, up to the stage's limit.
5. **Limit reached:** `StageLimitReached`, then `RunFailed`. The run stops for human review; a limit never leads to the next stage.

Order: Coder → Cleaner → Hardener → QA → Done. The Coder stage is complete only when all unit tests pass; no later stage starts before. QA runs only after the Hardener stage passed or was skipped; a Hardener limit fails the run, never routes to QA. A failed QA gate means **rework** (≤ `qa_rework_cycles`): a new Coder gets the feature, a fresh unit pre-run and the failing BDD results, then Cleaner, Hardener and QA all run again in order.

- **The harness, not the agents, decides every transition.** An agent **MUST NOT** call another agent, choose the next stage or declare a gate passed.
- **Gates are decided only by tool results:** exit codes plus parsed reports of the `FROG.yaml` commands, against configured thresholds. An agent's claim of success is never evidence. **Agents can make a gate fail, never pass.**
- **Every loop is bounded** by `limits` in `FROG.yaml`. Nothing loops forever.

### 2.5 Clean context trajectories

- Every agent invocation is **ephemeral** with a **fresh context**. No history carries over between agents or between iterations of one agent.
- **Input is facts only:** the project rules (§2.6), always first; the `.feature` file(s); normalized results of the harness's own tool runs (pre-run or failed gate); relevant file paths and language hints (§5).
- **Agent output never reaches another agent**, including summaries, opinions and claimed fixes. It's recorded and shown to the user; the next agent learns what happened only from fresh tool results.
- The input is a domain model, serialized deterministically (sorted keys and lists) and recorded in the event log before the agent runs.

### 2.6 The target project's `CLAUDE.md` comes first

A target project can have its own `CLAUDE.md` defining its rules and architecture (separate from this file, which governs developing coder-frog).

- **Every agent MUST prioritize it** for rules and architecture: layering, naming, patterns, libraries, testing conventions. Where it speaks, it overrides the language defaults (§5) and the agent's own preferences.
- **The harness injects it; agents don't look for it.** At run start it reads `project_rules.paths` (default `CLAUDE.md`, in listed order) through the `ProjectRulesSource` port, hashes them, records them in the event log and puts them first in **every** agent input. That keeps them in each clean context (§2.5) and runs replayable, whatever the LLM provider.
- **Read once per run** (mid-run edits apply from the next run) and **read-only for agents**, with the same hash check, restore and failure handling as `.feature` files (§2.3).
- It governs **how**, not **what**: it can't change the `.feature` files or the harness's own rules (gates, pipeline order, read-only files, iteration limits).
- **Conflict with a feature:** the agent reports it instead of picking a side. The harness records it and a human decides.
- **Missing:** a `ProjectRulesMissing` event is recorded and the run continues with language defaults, unless `project_rules.required: true`, which stops the run before any agent starts.

## 3. Hard rules: sequencing, determinism and transparency

### 3.1 The core is synchronous

- `domain/`, `application/` and `ports/` **MUST NOT** use `async`/`await`, `asyncio`, threads or multiprocessing, or import `asyncio`, `threading`, `concurrent.futures`, `pyee.asyncio` or `transitions.extensions.asyncio`.
- The orchestrator handles **one event at a time** from a single queue, completely (state transition, listeners, log append) before the next.
- **Stages run strictly one after another:** one agent at a time, and a gate never runs at the same time as the agent it judges.

### 3.2 Async only inside driven adapters

Async code (e.g. `asyncio` subprocesses, streaming agent I/O) **MAY** be used only inside `adapters/driven/`, which **MUST** expose a **synchronous** port to the core. Parallel work there **MUST NOT** return results in completion order; it returns them in a **deterministic order** (task ID / submission sequence).

### 3.3 State machine and events

- The state machine adapter **MUST** use the sync `transitions.Machine` with `queued=True`, so transitions never re-enter each other.
- The event bus adapter **MUST** use the sync `pyee.EventEmitter`: listeners run in registration order, and an `error` listener **MUST** be registered.
- Timeouts, cancellations, command and agent failures, skips and iteration limits **MUST** enter the core as ordinary events (`CommandTimedOut`, `AgentFailed`, `StageSkipped`, `StageLimitReached`, `RunFailed`, …), not as exceptions that skip the state machine.

### 3.4 Nondeterminism goes through ports

The core **MUST NOT** call these directly:

| Forbidden in core | Use port |
|---|---|
| `datetime.now()`, `time.time()` | `Clock` |
| `uuid.uuid4()`, `random` | `IdGenerator` (no randomness at all in the core) |
| Project files (read, write, hash, diff) | `Workspace` |
| `os.environ`, network | dedicated driven ports |
| `subprocess` | `CommandRunner` |
| LLM / agent calls | `AgentRunner` |

- IDs are sequence numbers or content hashes, never random UUIDs.
- Anything iterated from sets, dicts built from external sources, directory listings or globs **MUST** be sorted first, including discovered `.feature` files.
- Serialized output (event log, agent inputs, snapshots) **MUST** be stable: sorted keys, timestamps only from `Clock`.
- Commands **MUST** get an explicit `env` (fixed `TZ`, `LANG`/`LC_ALL`, language pins such as `PYTHONHASHSEED`) and `cwd` (the workspace root). They never inherit the caller's environment, except variables `FROG.yaml` explicitly allows.

### 3.5 The event log is the source of truth

- Every event entering the core is appended to an append-only log (JSONL of domain events) **before** it's processed.
- All nondeterministic results are **recorded**: agent inputs and outputs, files changed by agents (from `Workspace.diff`, never the agent's claim), command stdout/stderr, exit codes and parsed reports. Replays use them instead of calling agents or commands again.
- **Replay invariant:** replaying a recorded log through the core **MUST** produce the identical sequence of states, agent inputs, gate decisions and emitted events. A test for it is required and must stay green.

### 3.6 Transparency: nothing happens silently

The user **MUST** always be able to see what the harness is doing, what it ran, what came back and why it decided what it did, **live on the console** and **afterwards in the logs**:

- **Run:** run ID, workspace, loaded `FROG.yaml`, discovered features (sorted), project-rules files with their hashes (or `ProjectRulesMissing`).
- **Stages:** start, skip with its reason, iteration against the limit (e.g. `Cleaner 2/3`), end.
- **Commands:** exact command line, `cwd`, start, duration, exit code, output (streamed live, recorded in full).
- **Gate decisions with reasons:** the actual figures against the thresholds (e.g. `CRAP max 9.4 > 7 → FAIL (3 methods)`), never a bare pass/fail.
- **Agents:** role, iteration, input (summary on the console, full in the logs), activity while running (tools used, files read or edited), what they reported, and the files actually changed (`Workspace.diff`).
- **Guards and failures:** every `FeatureFileTampered`, restore, `AgentFailed`, `CommandTimedOut`, `StageLimitReached` and `RunFailed`, with its cause.
- **End of run:** a summary of every stage, gate, iteration and changed file, and the final status.

How:

- The console and the human-readable log are **observers**: they subscribe to the event bus, render domain events, and never decide or change anything. Because they render recorded events, `frog replay` shows the same console output as the original run.
- Live streaming (command output, agent activity) may go straight from the adapter to the console as **display only**; the recorded event stays authoritative.
- Logs: `.frog/runs/<run-id>/events.jsonl` (machine-readable, source of truth) and `run.log` (human-readable). Console verbosity can be lowered (e.g. `--quiet`); the logs are **always complete**.
- **No silent failures:** errors **MUST NOT** be swallowed. Every failure becomes an event with its cause, shown to the user.
- **Secrets are redacted** (API keys, tokens, variables marked secret) in the console, `run.log` and `events.jsonl`.

## 4. Architecture: hexagonal (ports & adapters)

### 4.1 Principles

- **Everything external sits behind a port.** The core depends only on ports (`typing.Protocol`), never on concrete technology.
- **Each third-party dependency is imported only inside its own adapter.** Swapping a library (or an LLM provider, YAML or Gherkin parser) means a new adapter; the core and other adapters stay unchanged.
- **Adapters are chosen and wired in one place**, the composition root (`bootstrap/`).
- **Dependencies point inward:** `adapters → application → domain`, and `adapters → ports ← application`. Nothing in the core imports from `adapters/` or `bootstrap/`.
- **Single exception:** `pydantic` may be used in `domain/` and `ports/` as the schema language for domain models, events and the `FROG.yaml` schema. No other third-party import is allowed in the core.

### 4.2 Ports

**Driving ports**, one per use case (the Typer CLI is the first adapter for all of them): `RunPipeline` (run the full pipeline in a workspace → `RunResult`), `ReplayRun` (replay a recorded run through the core and confirm identical decisions → `ReplayResult`), `ValidateConfig` (check `FROG.yaml`, features and project rules without running anything → `ValidationReport`), `InitProject` (create a starter `FROG.yaml` for a language).

**Driven ports**, what the core needs from outside. **(R)** = has a replay adapter.

| Port | Purpose |
|---|---|
| `ConfigSource` | Read `FROG.yaml`. The adapter parses it; the domain validates it |
| `FeatureSource` | Discover and parse `.feature` files (sorted) |
| `ProjectRulesSource` | Read the project-rules files → content + hash |
| `AgentRunner` (R) | Run one ephemeral agent → `AgentOutput` (only what the agent *says*) |
| `CommandRunner` (R) | Run `FROG.yaml` commands → `CommandResult` (batches in submission order) |
| `ReportParser` | Tool output → domain report; one pure adapter per format |
| `LanguageSupport` | Environment pins, config templates, agent hints |
| `Workspace` (R) | List (sorted), hash, snapshot, diff, restore project files |
| `EventStore` | Append-only event log under `.frog/runs/<id>/` |
| `StateMachine` | Executes the domain's pipeline transitions table |
| `EventBus` | Sync, ordered delivery to listeners (including the observers) |
| `Clock` (R) / `IdGenerator` (R) | Time / run IDs and sequence numbers |

- **What an agent changed is decided by `Workspace.diff`**, never by `AgentOutput`: as with gates, the agent's own report is never trusted.
- **Report parsers form a registry:** `bootstrap/` passes `dict[ReportFormat, ReportParser]`; the core picks one by `format:` in `FROG.yaml`.
- **Credentials** (LLM API keys etc.) live only in the `AgentRunner` adapter's configuration. The core never sees them.
- **Console and log output are not ports** but observers subscribed to `EventBus` (§3.6).
- **Replay mode** wires the (R) adapters, which serve back recorded agent outputs, command results, file changes, times and IDs. File changes are re-applied, so later gates see exactly the same code.

### 4.3 Layout

Only `src/coder_frog/` ships. Tests, docs and fixtures never ship.

```
src/coder_frog/
  __main__.py              # `python -m coder_frog` → bootstrap
  domain/                  # pure, sync, no I/O (pydantic only)
    config/                #   FROG.yaml schema (models + validation)
    spec/                  #   Feature, Scenario, Step models
    project_rules/         #   ProjectRules model (CLAUDE.md content + hash)
    pipeline/              #   stages, transitions TABLE (plain data), limits
    gates/                 #   report models + pass/fail rules (unit, lint, CRAP, mutation, BDD)
    agents/                #   roles, per-role context models; prompts/ = role instructions (.md package data)
    events/                #   every domain event
  application/             # use cases, sync
    orchestrator.py        #   the single-queue event loop
    context_builders/      #   one per agent role (facts only, §2.5)
    guards/                #   read-only check (.feature, project rules, .frog/)
    replay.py              #   replay a recorded log through the core
  ports/driving/           # run_pipeline, replay_run, validate_config, init_project
  ports/driven/            # one module per driven port (§4.2), snake_case
  adapters/driving/cli/    # typer: frog's own CLI
  adapters/driven/         # by PORT, then technology:
    agent_runner/{<provider>,replay}/            # LLM SDKs live here only
    command_runner/{asyncio_subprocess,replay}/  # async allowed HERE only
    config_source/yaml/ (pyyaml, safe_load only)   feature_source/gherkin/ (gherkin-official)
    project_rules_source/   language_support/python/ (§5)   event_store/jsonl/
    report_parser/{junit,cucumber_json,crap_json,mutation_json,ruff_json}/  # one per FORMAT
    workspace/{local,replay}/   clock/{system,replay}/   id_generator/{sequential,replay}/
    state_machine/transitions/ (Machine, queued=True)   event_bus/pyee/ (sync EventEmitter)
  adapters/observers/      # EventBus subscribers, display/log only (§3.6):
    console/ run_log/      #   live terminal output; human-readable .frog/runs/<id>/run.log
  bootstrap/               # composition root: run-mode vs replay-mode wiring
tests/
  unit/                    # mirrors src/coder_frog/domain + application
  contract/                # one suite per port, run against every adapter
  replay/                  # determinism / replay invariant
  e2e/                     # full `frog` runs against fixture projects
  acceptance/              # pytest-bdd step definitions for specs/features/ (§8)
  fakes/                   # scripted agents, canned command results (tests only)
  fixtures/python_sample/  # FROG.yaml, features/, CLAUDE.md, src/, tests/
specs/features/            # coder-frog's OWN Gherkin specs (human-owned, §8)
scripts/                   # internal development harness, never shipped (§8)
.claude/                   # hooks + agent-only settings for the internal harness (§8)
docs/                      # architecture.md; adr/ (one short record per architectural decision)
```

- **Split the domain by concept** (`spec`, `gates`, `pipeline`, …), not by kind of code. New rules go in the concept they belong to.
- **The pipeline is data:** a plain table in `domain/pipeline/`. The `state_machine/transitions/` adapter builds a `Machine` from it; the core never imports `transitions`.
- **Gate rules are domain logic** (`domain/gates/`); **parsing tool output is adapter work** (`report_parser/`).
- **Adapter folders are named exactly after their port** (`id_generator/`, not `ids/`), then by technology, so alternatives for one port sit side by side.
- **Replay adapters are production code** in `src/` (`frog replay` is a feature). `tests/fakes/` is only for scripted test scenarios.
- **Report parsers are per format, not per language.** A new language reuses existing ones when its tools emit a supported format.
- **Observers only render.** They never call ports or change state.
- **Prompts and templates are package data** (`.md` / `.yaml` inside `src/coder_frog/`), versioned and bundled into the executable.

### 4.4 What coder-frog writes in a target project

Everything coder-frog creates in a target project **MUST** go under `.frog/` at the workspace root, nowhere else:

```
<target-project>/
  FROG.yaml  CLAUDE.md  features/   # owned by humans
  .frog/                            # owned by coder-frog (gitignored by the project)
    runs/<run-id>/events.jsonl      # the event log (source of truth)
    runs/<run-id>/run.log           # human-readable log (§3.6)
    runs/<run-id>/snapshots/        # read-only file hashes + backups (§2.3, §2.6)
    reports/                        # command outputs
```

`<run-id>` comes from the `IdGenerator` port (sequence/content-based, §3.4), never random UUIDs or the wall clock. Agents **MUST NOT** write inside `.frog/`; it has the same guard as `.feature` files.

### 4.5 Rules for adding things

- **New external capability:** a port in `ports/driven/`, then an adapter in `adapters/driven/<port_name>/<technology>/`, then wiring in `bootstrap/`.
- **New third-party library:** imported only inside its own adapter package. If no port fits, design the port first, in domain terms, not library terms.
- **New agent role:** role and context model in `domain/`, input builder in `application/`, stage (pre-run commands, skip rule, gate, limit) in the pipeline definition. It **MUST NOT** need changes to `AgentRunner` adapters.
- **New report format:** a `ReportParser` adapter producing the matching domain report, referred to by `format:` in `FROG.yaml`.
- **New event:** **MUST** be rendered by the console and `run_log` observers (§3.6). An event the user can't see is a bug.
- **Port signatures** use domain types only. Library types (`transitions.State`, `pyee` objects, `subprocess.CompletedProcess`, `typer.Context`, LLM SDK objects, YAML nodes) **MUST NOT** appear in a port.
- **Every adapter** **MUST** pass its port's contract suite in `tests/contract/`.
- Adapters **MUST NOT** import other adapters; they communicate only through the core.

## 5. Language-agnostic support

The core has no knowledge specific to one language: no file extensions, tool names, command lines or report quirks.

- **Commands come from `FROG.yaml`**, never from code.
- **Report formats are adapters** (`adapters/driven/report_parser/`) that normalize tool output into domain reports (unit results, CRAP scores, surviving mutants, BDD scenario results, lint issues), sorted by file, then line, then ID.
- **`LanguageSupport` adapters** (`adapters/driven/language_support/<lang>/`) provide what's language-specific and can't go in config: the pinned command environment (e.g. `PYTHONHASHSEED=0`), default `FROG.yaml` templates (e.g. for `frog init`) and agent-input hints (where tests live, test-naming conventions). They **describe** and never execute; only `CommandRunner` runs processes.
### 5.1 Python: first supported language

`adapters/driven/language_support/python/` plus the report parsers its default toolchain needs: the reference implementation every later language is measured against.

### 5.2 Adding a language

Add `adapters/driven/language_support/<lang>/` and any missing report parsers, pass the contract tests, and register them in `bootstrap/`. This **MUST NOT** require changes to `domain/`, `application/` or `ports/`. If it seems to, the port is incomplete: raise that rather than adding a special case.

## 6. Project facts

- Python ≥ 3.12, developed with Poetry (`pyproject.toml`, `poetry.lock`; commit the lock file). End users get a standalone executable; the packaging method is still to be decided.
- Runtime dependencies, each confined to its adapter (§4.1): `typer` (`adapters/driving/cli/`), `pydantic` (allowed in the core, §4.1), `transitions` (`adapters/driven/state_machine/transitions/`), `pyee` (`adapters/driven/event_bus/pyee/`), `pyyaml` (`adapters/driven/config_source/yaml/`; always `yaml.safe_load`, never `yaml.load`), `gherkin-official` (`adapters/driven/feature_source/gherkin/`).
- Still to choose: the LLM / agent runtime for `AgentRunner`, which depends on whether coder-frog implements the agent's tools itself or uses an existing agent runtime (§2.1).
- Dev dependencies (Poetry `dev` group): `pytest`, `ruff`, `mypy`, `import-linter`, `types-pyyaml`. The internal harness (§8) adds `pytest-bdd`, `pytest-cov`, `radon` and `mutmut` (in WSL2 on Windows, `scripts/CLAUDE.md` §8.5). All are configured in `pyproject.toml`. The import-linter contracts **MUST** keep enforcing §3.1, §3.4, §4.1 and §4.5: the core imports no adapters, asyncio, threads, sources of nondeterminism or third-party libraries other than pydantic, and adapters don't import each other. Don't weaken a contract to make code pass.

## 7. Working conventions for Claude

- Decide which layer code belongs to before adding it. If unsure, ask.
- Prefer a new port and adapter over a shortcut import in the core, even for a "quick" change.
- When touching orchestration, the pipeline or context builders, check the change against the replay invariant (§3.5) and add or extend a replay test using `tests/fakes/`.
- Never let an agent's self-report decide a gate or which files changed (§2.4, §4.2); never pass one agent's output into another agent's input (§2.5); never build an agent input without the target project's rules first (§2.6); never add a code path the user can't see (§3.6).
- Never weaken or bypass the read-only check on `.feature`, project-rules and `.frog/` files (§2.3, §2.6, §4.4). Any code path that lets an agent step continue after one of them changes is a bug.
- Don't commit or push unless asked. The only exception is the internal harness (§8), which commits each stage it passes and never pushes.

## 8. Internal development harness

Until coder-frog can run its own pipeline, a dev-only harness in `scripts/` drives Coder → Cleaner → Hardener → QA on **this** repository, on the product's principles (§1–§3). It's scaffolding, to be replaced by `frog` running on this repo, and it doesn't change the product: `frog` still writes nothing outside `.frog/` in a target project (§4.4).

- **`scripts/` is outside the product:** standard library only, never shipped, not part of the hexagonal layers (§4). `src/coder_frog/` **MUST NOT** import from it.
- **`specs/features/*.feature`** are coder-frog's own specifications, owned by humans; `tests/acceptance/` holds the `pytest-bdd` step definitions that bind them. `tests/fixtures/python_sample/features/` is test data, not specification.
- **Harness agents:** §2–§5 describe the *product* you are building, including `frog`'s own agents and pipeline. Your own write scope, gate, attempt limit and allowed commands are the ones in your task input; they differ from the product defaults in §2.2.
- **How the harness works** (write scopes, enforcement, commits, mutation testing in WSL, limits and timeouts) is in `scripts/CLAUDE.md` (§8.1–§8.6), for sessions that maintain the harness; setup and running are in `scripts/usage.md`. Harness agents don't receive it.
