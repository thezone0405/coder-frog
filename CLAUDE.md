# CLAUDE.md

coder-frog is a **standalone, language-agnostic orchestration harness** for deterministic, spec-driven coding.
It's started inside any project directory. It reads the project's `FROG.yaml` and its Gherkin `.feature` files, then drives a fixed pipeline of AI agents (Coder → Cleaner → Hardener → QA). Deterministic tool runs (unit, lint/CRAP, mutation, BDD) feed every agent and decide every gate.

Python is the first target language. Others are added later as adapters, without changing the core.

Rules marked **MUST** / **MUST NOT** are hard rules. Code that breaks one is wrong even if it works.
If a task seems to need breaking one, stop and ask. Don't work around it.

---

## 1. Priority order

When goals conflict, resolve them in this order:

1. **Sequence of execution / determinism.** The same inputs produce the same pipeline steps, events, agent inputs and gate decisions, in the same order.
2. **Transparency.** Everything that happens is visible to the user, live and in the logs (§3.6).
3. **Architectural boundaries** (hexagonal; see §4).
4. Correctness of individual features.
5. Performance and concurrency.

Never trade (1) or (2) for (5). Speed from parallelism is allowed only when it can't change the order of observable events.

**What "deterministic" means here:** agents (LLMs) are not deterministic, and we don't pretend they are. The **harness** is deterministic. Given the same recorded agent outputs and tool results, it **MUST** make the same decisions: which stage runs next, what input each agent receives, and whether each gate passes or fails. Agent outputs are recorded so any run can be replayed exactly (§3.5).

---

## 2. Product model

### 2.1 Standalone runtime

- coder-frog is its own CLI platform. At runtime it **MUST NOT** depend on npm, Poetry, pip or any other package manager or CLI being installed.
- Poetry is used only to **develop and build** coder-frog itself. It's never needed by end users.
- The only external commands the harness runs are the ones **declared in the project's `FROG.yaml`** (test runners, CRAP and mutation tools, and so on). The harness never guesses or hardcodes the target project's tooling.
- It's invoked from inside a project directory, which becomes the workspace root. All paths resolve against it.

### 2.2 Inputs

- **`FROG.yaml`** (project root): the contract between a project and the harness. It declares the commands for each stage, how their output is read, thresholds, and iteration limits. It's validated against a schema at startup, and an invalid config stops the run before any agent starts.
- **Gherkin `.feature` files:** the **primary specification**. The Coder agent implements exactly what the features specify. The features are the source of truth for "done."
- **The target project's `CLAUDE.md`:** the project's own rules and architecture definition. It governs **how** the code is written, while the features define **what** is built. See §2.6.

Illustrative shape (**provisional**: the schema lives in `domain/config` and this example must be kept in sync with it):

```yaml
version: 1
language: python
features: features/ # where .feature files live
project_rules: # the target project's rules (§2.6)
  paths: [CLAUDE.md] # default; read in this order
  required: false # true = stop the run if missing
commands:
  unit: { run: "pytest -q", format: junit, report: .frog/reports/unit.xml }
  lint: { run: "ruff check .", format: ruff-json, report: .frog/reports/lint.json }
  crap: { run: "...", format: crap-json, report: .frog/reports/crap.json }
  mutation: { run: "...", format: mutation-json, report: .frog/reports/mutation.json }
  bdd: { run: "...", format: cucumber-json, report: .frog/reports/bdd.json }
thresholds: # all configurable per project; defaults shown
  crap_max: 7 # default 7: CRAP is kept deliberately low
  mutation_survivors_max: 0
limits: # every loop MUST be bounded; reaching any limit fails the run (§2.4)
  coder_iterations: 3
  cleaner_iterations: 3
  hardener_iterations: 3
  qa_rework_cycles: 2
```

### 2.3 Agents

Agents are **pluggable roles** and **ephemeral**: each invocation is a new agent with a clean context (§2.5). These four are the initial set, not a closed list:

| Agent | Responsibility | Pre-run by the harness | Input (facts only) | Stage done when (gate) |
|---|---|---|---|---|
| **Coder** | Implements the `.feature` scenarios. Writes unit tests, which also serve as a record of what changed and why. | `unit` | Feature file(s) and unit-test results. On rework, also the failing BDD results. | **All unit tests pass** |
| **Cleaner** | Code cleanliness: lint and reducing CRAP scores | `lint` + `crap` | Lint and CRAP results | Lint passes, CRAP ≤ `crap_max`, unit tests pass |
| **Hardener** | Kills surviving mutants by strengthening tests | `mutation` | Surviving mutants | Survivors ≤ `mutation_survivors_max`, unit tests pass |
| **QA** | Owns the acceptance tests (BDD): writes and fixes the step definitions and acceptance-test code, analyses the BDD results, and does end-to-end QA of the feature | `bdd` | Feature file(s) and BDD results | BDD passes, unit tests pass |

Every agent's input also always includes the target project's `CLAUDE.md`, placed first (§2.6).

**Threshold defaults.** Thresholds are configurable in `FROG.yaml`. When one isn't set, the domain default applies: **`crap_max: 7`**, `mutation_survivors_max: 0`. Defaults live in one place, the `domain/config` schema, and are never repeated elsewhere in code. The effective value, and whether it came from `FROG.yaml` or the default, is shown at the start of the run (§3.6).

**Hard rule: `.feature` files are read-only for every agent.**

- No agent (Coder, Cleaner, Hardener, QA, or any future role) **MAY** create, modify, rename or delete a `.feature` file. The specification belongs to humans. Agents implement and test against it, and never change it. (QA may change step definitions and acceptance-test code, never the `.feature` files they implement.)
- Agents' prompts say this, but the harness **MUST NOT** rely on that. It enforces the rule itself:
  - Before each agent run, it records a content hash of every `.feature` file in the workspace (sorted path order).
  - After the run, before any gate, it checks them again. Any difference (changed, added, removed or renamed) emits a `FeatureFileTampered` event. The harness restores the files from its snapshot and treats that agent step as failed.
  - Where the `Workspace`/`AgentRunner` adapter can enforce it, `.feature` paths are also denied to agents for writing, as a first line of defence. The hash check stays mandatory regardless.
- If a feature seems wrong, ambiguous or impossible to implement, the agent reports that in its output. The harness records it, shows it to the user, and the decision goes to a human.

### 2.4 Pipeline (the state machine)

**Every stage follows the same contract: run the tools first, then the agent, then the tools again.**

1. **Pre-run:** the harness runs the stage's commands from `FROG.yaml`. Tests always run before any agent executes.
2. **Skip check** (Cleaner and Hardener only): if the pre-run already passes the stage's gate, a `StageSkipped` event is recorded and shown, and the pipeline moves on. Coder and QA are never skipped.
3. **Agent:** the harness starts a new ephemeral agent. Its clean context is built from the pre-run's **factual results** (§2.5), and it runs inside the read-only guards (§2.3).
4. **Gate:** the harness re-runs the stage's commands, **plus the unit tests** (an agent that breaks the unit tests fails its gate). Pass: move to the next stage. Fail: go back to step 3 with the new results and a new agent, up to the stage's limit.
5. **Limit:** reaching a limit emits `StageLimitReached`, then `RunFailed`. The run stops, and the result needs human review. Limits never lead to the next stage.

```
START
  ▼
CODER     pre-run unit ─► Coder ─► gate: all unit tests pass ─fail─► new Coder (≤ coder_iterations)
  │ pass
  ▼
CLEANER   pre-run lint+CRAP ─(already passing → skip)─► Cleaner ─► gate: lint+CRAP+unit ─fail─► new Cleaner (≤ cleaner_iterations)
  │ pass / skipped
  ▼
HARDENER  pre-run mutation ─(no survivors → skip)─► Hardener ─► gate: mutation+unit ─fail─► new Hardener (≤ hardener_iterations)
  │ pass / skipped                       QA runs ONLY after this stage passes or is skipped
  ▼
QA        pre-run BDD ─► QA ─► gate: BDD+unit
  │ pass                     └─fail─► REWORK: back to CODER with a fresh context (≤ qa_rework_cycles)
  ▼
DONE              any limit reached ─► FAILED (StageLimitReached → RunFailed; needs human review)
```

- **The harness, not the agents, decides every transition.** An agent **MUST NOT** call another agent, choose the next stage, or declare a gate passed.
- **Gates are decided only by tool results**: exit codes plus parsed reports from the `FROG.yaml` commands, compared with configured thresholds. An agent claiming success is never evidence of success. **Agents can make a gate fail. They can never make one pass.**
- **The Coder stage is complete only when all unit tests pass.** No later stage starts otherwise.
- **QA runs only after the Hardener stage has passed or been skipped.** A Hardener limit is a run failure, never a route to QA.
- **Rework:** a failed QA gate sends the pipeline back to the Coder stage. The new Coder receives the feature, a fresh unit pre-run and the failing BDD results, and then every later stage (Cleaner, Hardener, QA) runs again in order.
- **Every loop is bounded** by `limits` in `FROG.yaml`. It never loops forever.

### 2.5 Clean context trajectories

- Every agent invocation is **ephemeral** and starts with a **fresh context**. Conversation history never carries over between agents or between iterations of the same agent.
- **An agent's input contains facts only:**
  - The project rules (§2.6), always first.
  - The `.feature` file(s).
  - Normalized results of the harness's own tool runs (pre-run or failed gate).
  - The relevant file paths and language hints (§5).
- **Agent output is never passed to another agent.** That includes other agents' summaries, opinions and claimed fixes. They're recorded and shown to the user, but the next agent learns what happened only from fresh tool results.
- That input is a domain model, serialized deterministically (sorted keys, sorted lists).
- The exact input given to each agent invocation is recorded in the event log before the agent runs.

### 2.6 The target project's `CLAUDE.md` comes first

The project being worked on can have its own `CLAUDE.md`, defining its important rules and architecture. (This is separate from the file you're reading now, which governs development of coder-frog itself.)

- **Every agent MUST prioritize the project's `CLAUDE.md`** for project rules and architecture decisions: layering, naming, patterns, libraries, testing conventions. Where it speaks, it overrides the harness's language defaults (§5) and the agent's own preferences.
- **The harness injects it. Agents don't go looking for it.** At the start of a run, the harness reads the files listed in `project_rules.paths` (default `CLAUDE.md`, in the listed order) through the `ProjectRulesSource` port. It hashes them, records them in the event log, and puts them first in **every** agent input. This keeps them part of each clean context (§2.5) and makes runs replayable, whichever LLM provider is used.
- **It's read once per run.** The content stays fixed for the whole run. Edits made mid-run don't take effect until the next run.
- **It's read-only for agents.** Like `.feature` files, the configured project-rules files are covered by the same hash check, restore and failure handling (§2.3).
- **What it can't override:** the project's `CLAUDE.md` governs *how* code is written. It can't change *what* is built (the `.feature` files) or the harness's own rules (gates, pipeline order, read-only files, iteration limits).
- **Conflicts:** if the project's `CLAUDE.md` contradicts a feature, the agent reports the conflict instead of picking a side. The harness records it, and a human decides.
- **If it's missing:** a `ProjectRulesMissing` event is recorded and the run continues with the language defaults, unless `project_rules.required: true`, in which case the run stops before any agent starts.

---

## 3. Hard rules: sequencing, determinism and transparency

### 3.1 The core is synchronous

- `domain/`, `application/` and `ports/` **MUST NOT** use `async`/`await`, `asyncio`, threads or multiprocessing.
- They **MUST NOT** import `asyncio`, `threading`, `concurrent.futures`, `pyee.asyncio` or `transitions.extensions.asyncio`.
- The orchestrator processes **one event at a time** from a single queue. Each event is handled completely (state transition, listeners, log append) before the next one starts.
- **Pipeline stages run strictly one after another.** Only one agent runs at a time, and a gate never runs at the same time as the agent it judges.

### 3.2 Async is allowed only inside driven adapters

- Async code (e.g. `asyncio` subprocesses for commands, streaming agent I/O) **MAY** be used only inside `adapters/driven/` implementations.
- Adapters **MUST** expose a **synchronous** port interface to the core. The async machinery stays hidden in the adapter.
- Parallel work inside an adapter (e.g. running several commands at once) **MUST NOT** feed results back in the order they complete. Results are returned in a **deterministic order** (sorted by task ID / submission sequence).

### 3.3 State machine and events

- The state machine adapter **MUST** use `transitions.Machine` (the sync version) with `queued=True`, so transitions never re-enter each other.
- The event bus adapter **MUST** use the sync `pyee.EventEmitter`. Listeners run in the order they were registered. An `error` listener **MUST** be registered.
- Timeouts, cancellations, command failures, agent failures, skips and iteration limits **MUST** enter the core as ordinary events (`CommandTimedOut`, `AgentFailed`, `StageSkipped`, `StageLimitReached`, `RunFailed`, …), not as exceptions that skip the state machine.

### 3.4 Nondeterminism goes through ports

The core **MUST NOT** call any of the following directly. Each comes in through a port:

| Forbidden in core | Use port |
|---|---|
| `datetime.now()`, `time.time()` | `Clock` |
| `uuid.uuid4()`, `random` | `IdGenerator` (and no randomness at all in the core) |
| Project files (read, write, hash, diff) | `Workspace` |
| `os.environ`, network | dedicated driven ports |
| `subprocess` | `CommandRunner` |
| LLM / agent calls | `AgentRunner` |

- IDs are sequence numbers or content hashes, not random UUIDs.
- Anything iterated from sets, dicts built from external sources, directory listings or globs **MUST** be sorted first. This includes discovered `.feature` files, which are processed in sorted path order.
- Serialized output (event log, agent inputs, snapshots) **MUST** be stable: sorted keys, and timestamps only from the `Clock` port.
- Commands **MUST** get an explicit `env` (fixed `TZ`, `LANG`/`LC_ALL`, plus language-specific pins such as `PYTHONHASHSEED`) and an explicit `cwd` (the workspace root). They never inherit the caller's environment, apart from variables `FROG.yaml` explicitly allows.

### 3.5 The event log is the source of truth

- Every event that enters the core is appended to an append-only event log (JSONL of domain events) **before** it's processed.
- All nondeterministic results are **recorded**: agent inputs and outputs, files changed by agents (from `Workspace.diff`, never from the agent's own claim), command stdout/stderr, exit codes and parsed reports. Replays use the recorded values instead of calling agents or commands again.
- **Replay invariant:** replaying a recorded log through the core **MUST** produce the identical sequence of states, agent inputs, gate decisions and emitted events. A test for this invariant is required and must stay green.

### 3.6 Transparency: nothing happens silently

The user **MUST** always be able to see what the harness is doing, what it ran, what came back and why it decided what it did. They see it **live on the console** and **afterwards in the logs**.

**What must be visible** (console and logs):

- **Run:** the run ID, workspace, loaded `FROG.yaml`, discovered features (sorted), and the project-rules files with their hashes (or `ProjectRulesMissing`).
- **Stages:** start, skip (with the reason), iteration number against the limit (e.g. `Cleaner 2/3`), end.
- **Commands:** the exact command line, `cwd`, start, duration, exit code, and the output (streamed live, and recorded in full).
- **Gate decisions with their reasons:** the actual figures against the thresholds (e.g. `CRAP max 9.4 > 7 → FAIL (3 methods)`), never a bare pass/fail.
- **Agents:** role, iteration, the input they were given (summary on the console, full in the logs), their activity while running (tools used, files read or edited), what they reported, and the files actually changed (from `Workspace.diff`).
- **Guards and failures:** every `FeatureFileTampered`, restore, `AgentFailed`, `CommandTimedOut`, `StageLimitReached` and `RunFailed`, with the cause.
- **End of run:** a summary of every stage, gate, iteration and changed file, and the final status.

**How it works:**

- The console and the human-readable log are **observers**. They subscribe to the event bus and render domain events. Neither ever decides or changes anything. Because both render recorded events, `frog replay` shows the same console output as the original run.
- Live streaming (command output, agent activity) may come straight from the adapter to the console as **display only**. The recorded event stays authoritative.
- Logs live under `.frog/runs/<run-id>/`: `events.jsonl` (machine-readable, source of truth) and `run.log` (human-readable).
- Console verbosity can be lowered (e.g. `--quiet`). The logs are **always complete**, whatever the console setting.
- **No silent failures:** errors **MUST NOT** be swallowed. Every failure becomes an event with its cause and is shown to the user.
- **Secrets are redacted** (API keys, tokens, variables marked secret) everywhere: console, `run.log` and `events.jsonl`. Being transparent never means leaking credentials.

---

## 4. Architecture: hexagonal (ports & adapters)

### 4.1 Principles

- **Everything external sits behind a port.** The core depends only on ports (Python `typing.Protocol`), never on concrete technology.
- **Every third-party dependency has an adapter.** A library is imported only inside the adapter that wraps it. Swapping a library (or an LLM provider, a YAML parser, a Gherkin parser) means writing a new adapter. The core and the other adapters stay unchanged.
- **Swapping is done in one place.** Concrete adapters are chosen and wired only in the composition root (`bootstrap/`).
- **Dependencies point inward:** `adapters → application → domain`, and `adapters → ports ← application`. Nothing in the core imports from `adapters/` or `bootstrap/`.

**Single allowed exception:** `pydantic` may be used in `domain/` and `ports/` as the schema language for domain models, events and the `FROG.yaml` config schema. No other third-party import is allowed in the core.

### 4.2 Ports

**Driving ports** (one per use case; the Typer CLI is the first adapter for all of them):

| Port | Purpose |
|---|---|
| `RunPipeline` | Run the full pipeline in a workspace → `RunResult` |
| `ReplayRun` | Replay a recorded run through the core and confirm identical decisions → `ReplayResult` |
| `ValidateConfig` | Check `FROG.yaml`, features and project rules without running anything → `ValidationReport` |
| `InitProject` | Create a starter `FROG.yaml` for a language |

**Driven ports** (what the core needs from outside):

| Group | Port | Purpose | Replay adapter |
|---|---|---|---|
| Inputs | `ConfigSource` | Read `FROG.yaml`. The adapter parses it; the domain validates it. | – |
| | `FeatureSource` | Discover and parse `.feature` files (sorted) | – |
| | `ProjectRulesSource` | Read the project-rules files → content + hash | – |
| Execution | `AgentRunner` | Run one ephemeral agent → `AgentOutput` (what the agent *says* only) | **yes** |
| | `CommandRunner` | Run `FROG.yaml` commands → `CommandResult` (batches in submission order) | **yes** |
| | `ReportParser` | Tool output → domain report, one adapter per format | – (pure) |
| | `LanguageSupport` | Environment pins, config templates, agent hints | – |
| Workspace & state | `Workspace` | List (sorted), hash, snapshot, diff, restore project files | **yes** |
| | `EventStore` | Append-only event log under `.frog/runs/<id>/` | – |
| Infrastructure | `StateMachine` | Executes the pipeline transitions table from the domain | – |
| | `EventBus` | Sync, ordered delivery to listeners (including the observers) | – |
| | `Clock` | Time | **yes** |
| | `IdGenerator` | Run IDs, sequence numbers | **yes** |

Port rules:

- **What an agent changed is decided by `Workspace.diff`**, never by `AgentOutput`. That's the same principle as the gates: the agent's own report is never trusted.
- **Report parsers form a registry:** `bootstrap/` passes `dict[ReportFormat, ReportParser]`, and the core picks one by the `format:` in `FROG.yaml`.
- **Credentials** (LLM API keys etc.) live only in the `AgentRunner` adapter's configuration. The core never sees them.
- **Console and log output are not ports.** They're observers subscribed to `EventBus` (§3.6).
- **Replay mode** wires the replay adapters marked above, so recorded agent outputs, command results, file changes, times and IDs are served back. File changes are re-applied from the recording, so later gates see exactly the same code.

### 4.3 Layout

`src/` layout: only `src/coder_frog/` ships. Tests, docs and fixtures never ship.

```
coder-frog/
├── src/coder_frog/
│   ├── __main__.py                 # `python -m coder_frog` → bootstrap
│   ├── domain/                     # pure, sync, no I/O (pydantic only)
│   │   ├── config/                 #   FROG.yaml schema (models + validation)
│   │   ├── spec/                   #   Feature, Scenario, Step models
│   │   ├── project_rules/          #   ProjectRules model (CLAUDE.md content + hash)
│   │   ├── pipeline/               #   stages, transitions TABLE (plain data), limits
│   │   ├── gates/                  #   report models + pass/fail rules (unit, lint, CRAP, mutation, BDD)
│   │   ├── agents/                 #   roles, per-role context models
│   │   │   └── prompts/            #     role instructions (.md, packaged as data)
│   │   └── events/                 #   every domain event
│   ├── application/                # use cases, sync
│   │   ├── orchestrator.py         #   the single-queue event loop
│   │   ├── context_builders/       #   one builder per agent role (facts only, §2.5)
│   │   ├── guards/                 #   read-only check (.feature, project rules, .frog/)
│   │   └── replay.py               #   replay a recorded log through the core
│   ├── ports/
│   │   ├── driving/                #   run_pipeline, replay_run, validate_config, init_project
│   │   └── driven/                 #   one module per port: config_source, feature_source,
│   │                               #     project_rules_source, agent_runner, command_runner,
│   │                               #     report_parser, language_support, workspace,
│   │                               #     event_store, state_machine, event_bus, clock,
│   │                               #     id_generator
│   ├── adapters/
│   │   ├── driving/cli/            #   typer: frog's own CLI
│   │   ├── driven/                 #   grouped by PORT, then by technology
│   │   │   ├── agent_runner/       #     <provider>/, replay/   (LLM SDKs live here only)
│   │   │   ├── command_runner/     #     asyncio_subprocess/, replay/   (async allowed HERE only)
│   │   │   ├── config_source/      #     yaml/   (pyyaml, safe_load only)
│   │   │   ├── feature_source/     #     gherkin/   (gherkin-official)
│   │   │   ├── project_rules_source/
│   │   │   ├── report_parser/      #     one per FORMAT: junit/, cucumber_json/, crap_json/,
│   │   │   │                       #       mutation_json/, ruff_json/
│   │   │   ├── language_support/   #     python/   (see §5)
│   │   │   ├── workspace/          #     local/, replay/
│   │   │   ├── event_store/        #     jsonl/
│   │   │   ├── state_machine/      #     transitions/   (Machine, queued=True)
│   │   │   ├── event_bus/          #     pyee/   (sync EventEmitter)
│   │   │   ├── clock/              #     system/, replay/
│   │   │   └── id_generator/       #     sequential/, replay/
│   │   └── observers/              #   EventBus subscribers, display/log only (§3.6)
│   │       ├── console/            #     live terminal output
│   │       └── run_log/            #     human-readable .frog/runs/<id>/run.log
│   └── bootstrap/                  # composition root: run-mode vs replay-mode wiring
├── tests/
│   ├── unit/                       # mirrors src/coder_frog/domain + application
│   ├── contract/                   # one suite per port, run against every adapter
│   ├── replay/                     # determinism / replay invariant
│   ├── e2e/                        # full `frog` runs against fixture projects
│   ├── acceptance/                 # pytest-bdd step definitions for specs/features/ (§8)
│   ├── fakes/                      # scripted agents, canned command results (tests only)
│   └── fixtures/python_sample/     # FROG.yaml, features/, CLAUDE.md, src/, tests/
├── specs/features/                 # coder-frog's OWN Gherkin specs (human-owned, §8)
├── scripts/                        # internal development harness, never shipped (§8)
├── .claude/                        # hooks + agent-only settings for the internal harness (§8)
├── docs/
│   ├── architecture.md
│   └── adr/                        # one short record per architectural decision
├── CLAUDE.md
└── pyproject.toml
```

Layout rules:

- **Split the domain by concept** (`spec`, `gates`, `pipeline`, …), not by kind of code. New rules go in the concept they belong to.
- **The pipeline is data.** Stages and transitions are a plain table in `domain/pipeline/`. The `state_machine/transitions/` adapter builds a `Machine` from it, and the core never imports `transitions`.
- **Gate rules are domain logic. Parsing is adapter work.** Deciding pass/fail against a threshold lives in `domain/gates/`. Turning tool output into a report lives in `report_parser/`.
- **Adapter folders are named exactly after their port** (`id_generator/`, not `ids/`), then by technology, so alternatives for the same port sit side by side.
- **Replay adapters are production code** (`frog replay` is a feature) and live in `src/`. `tests/fakes/` is only for scripted test scenarios.
- **Report parsers are per format, not per language.** A new language reuses the existing ones when its tools emit a format already supported.
- **Observers only render.** `adapters/observers/` subscribe to events and never call ports or change state.
- **Prompts and templates are package data** (`.md` / `.yaml` files inside `src/coder_frog/`), versioned, and bundled into the executable.

### 4.4 What coder-frog writes in a target project

Everything coder-frog creates in a target project **MUST** go under one directory, `.frog/`, at the workspace root. It never scatters files elsewhere.

```
<target-project>/
  FROG.yaml  CLAUDE.md  features/          # owned by humans
  .frog/                                   # owned by coder-frog (gitignored by the project)
    runs/<run-id>/events.jsonl             # the event log (source of truth)
    runs/<run-id>/run.log                  # human-readable log (§3.6)
    runs/<run-id>/snapshots/               # read-only file hashes + backups (§2.3, §2.6)
    reports/                               # command outputs
```

- `<run-id>` comes from the `IdGenerator` port (sequence/content-based, §3.4), never from random UUIDs or the wall clock.
- Agents **MUST NOT** write inside `.frog/`. It's covered by the same guard as `.feature` files.

### 4.5 Rules for adding things

- **New external capability:** first define a port in `ports/driven/`, then an adapter in `adapters/driven/<port_name>/<technology>/`, then wire it in `bootstrap/`.
- **New third-party library:** may only be imported inside its own adapter package. If no port fits it, design the port first, in domain terms, not library terms.
- **New agent role:** add the role and its context model in `domain/`, its input builder in `application/`, and its stage (pre-run commands, skip rule, gate, limit) in the pipeline definition. Agent roles **MUST NOT** need changes to `AgentRunner` adapters.
- **New report format:** add a `ReportParser` adapter that turns the tool's output into the matching domain report model, then refer to it by `format:` in `FROG.yaml`.
- **New event:** it **MUST** be rendered by the console and `run_log` observers (§3.6). An event the user can't see is a bug.
- **Port signatures** use domain types only. Library types (`transitions.State`, `pyee` objects, `subprocess.CompletedProcess`, `typer.Context`, LLM SDK objects, YAML nodes) **MUST NOT** appear in a port.
- **Every adapter** for a port **MUST** pass that port's contract test suite in `tests/contract/`.
- Adapters **MUST NOT** import other adapters. They communicate only through the core.

---

## 5. Language-agnostic support

The core never contains knowledge specific to one language: no file extensions, tool names, command lines or report quirks.

- **Commands come from `FROG.yaml`**, never from code. The harness runs what the project declares.
- **Report formats are adapters** (`adapters/driven/report_parser/`). They normalize tool output into domain reports (unit results, CRAP scores, surviving mutants, BDD scenario results, lint issues), sorted by file, then line, then ID.
- **`LanguageSupport` adapters** (`adapters/driven/language_support/<lang>/`) provide what's specific to one language and can't be put in config:
  - Pinned command environment (e.g. `PYTHONHASHSEED=0` for Python).
  - Default `FROG.yaml` templates (e.g. for a `frog init` command).
  - Hints for agent inputs, such as where tests live and the test-naming conventions.

  They **describe**. They never execute. Only `CommandRunner` runs processes.

### 5.1 Python: first supported language

`adapters/driven/language_support/python/` plus the report parsers its default toolchain needs. This is the reference implementation every later language is measured against.

### 5.2 Adding a language

Add `adapters/driven/language_support/<lang>/` and any missing report parsers, pass the contract tests, and register them in `bootstrap/`. Adding a language **MUST NOT** require changes to `domain/`, `application/` or `ports/`. If it seems to, the port is incomplete: raise that rather than adding a special case.

---

## 6. Project facts

- coder-frog itself: Python ≥ 3.12, developed with Poetry (`pyproject.toml`, `poetry.lock`; commit the lock file). End users get a standalone executable; the packaging method is still to be decided.
- Runtime dependencies, each confined to its adapter (§4.1):

  | Library | Adapter |
  |---|---|
  | `typer` | `adapters/driving/cli/` |
  | `pydantic` | allowed in the core (§4.1 exception) |
  | `transitions` | `adapters/driven/state_machine/transitions/` |
  | `pyee` | `adapters/driven/event_bus/pyee/` |
  | `pyyaml` | `adapters/driven/config_source/yaml/`; always `yaml.safe_load`, never `yaml.load` |
  | `gherkin-official` | `adapters/driven/feature_source/gherkin/` |

  Still to be chosen: the LLM / agent runtime for `AgentRunner`. That depends on whether coder-frog implements the agent's tools itself or uses an existing agent runtime (§2.1 standalone constraint).
- Dev dependencies (Poetry `dev` group): `pytest`, `ruff`, `mypy`, `import-linter`, `types-pyyaml`. The internal harness (§8) adds `pytest-bdd`, `pytest-cov`, `radon` and `mutmut`; `mutmut` runs in WSL2 on Windows (§8.5). All of them are configured in `pyproject.toml`. Its import-linter contracts **MUST** keep enforcing §3.1, §3.4, §4.1 and §4.5: the core must not import adapters, asyncio, threads, sources of nondeterminism or third-party libraries other than pydantic, and adapters must not import each other. Don't weaken a contract to make code pass.

## 7. Working conventions for Claude

- Before adding code, decide which layer it belongs to. If unsure, ask.
- Prefer adding a port and adapter over a shortcut import in the core, even for a "quick" change.
- When touching orchestration, the pipeline or context builders, check the change against §3.5's replay invariant, and add or extend a replay test using the fakes in `tests/fakes/`.
- Never let an agent's self-report decide a gate or say what files changed. Gates read tool results; changes come from `Workspace.diff`.
- Never pass one agent's output into another agent's input (§2.5).
- Never weaken or bypass the read-only check on `.feature`, project-rules and `.frog/` files (§2.3, §2.6, §4.4). Any code path that lets an agent step continue after one of them changes is a bug.
- Never build an agent input without the target project's rules placed first (§2.6).
- Never add a code path that does something the user can't see (§3.6). Every new event needs console and `run_log` rendering.
- Don't commit or push unless asked. The only exception is the internal harness (§8), which commits each stage it passes and never pushes.

---

## 8. Internal development harness

Until coder-frog can run its own pipeline, a dev-only harness drives Coder → Cleaner → Hardener → QA on **this** repository. It follows the same principles as the product (§1–§3): every agent starts with a fresh context and gets facts only, no agent's output reaches another agent, gates are decided by tool results, and every loop is bounded (§8.6). It's scaffolding. Once `frog` works, it's replaced by `frog` running on this repo.

This section is about the internal harness only. It doesn't change the product: `frog` itself still writes nothing outside `.frog/` in a target project (§4.4).

### 8.1 Layout

- **`scripts/`** holds the harness (how to set it up, run it and configure it: `scripts/usage.md`): `harness.py` (runs the pipeline), `pipeline.py` (every decision, as a pure function), `policy.py` (write scopes, protected paths, allowed commands), `workspace.py` (snapshot, diff, restore, commit), `gates.py` (gate checks), `crap.py`, `mutation_report.py` and `bdd_report.py` (the detailed CRAP, mutation and BDD reports), `proc.py` (running commands), `agent_runner.py` (running one agent), `agent_input.py` with `prompts/` (building each agent's input) and `harness_config.py` (thresholds, timeouts, layout). It uses only the standard library and is never shipped. It isn't part of the hexagonal layers (§4), and `src/coder_frog/` **MUST NOT** import from it.
- **`specs/features/*.feature`** are coder-frog's own specifications, owned by humans. They're separate from `tests/fixtures/python_sample/features/`, which is test data.
- **`tests/acceptance/`** holds the `pytest-bdd` step definitions that bind `specs/features/`.
- **`.frog-dev/runs/<n>/`** holds the harness logs: `events.jsonl`, `run.log` and agent transcripts. `<n>` is a sequence number. The directory is gitignored.

### 8.2 Agents and write scopes

Each role may create, modify or delete only the paths in its scope. Everything else is denied.

| Role | Write scope | Gate (`scripts/gates.py <stage>`) |
|---|---|---|
| Coder | `src/coder_frog/**`, `tests/unit/**`, `tests/contract/**`, `tests/replay/**`, `tests/fakes/**` | ruff check, ruff format, mypy, import-linter, unit tests |
| Cleaner | `src/coder_frog/**`, `tests/unit/**` | lint + CRAP ≤ `crap_max` + 100% line and branch coverage, unit tests |
| Hardener | `tests/unit/**`, `tests/contract/**`, `tests/replay/**`, `tests/fakes/**` | lint, mutmut survivors ≤ max, unit tests |
| QA | `tests/acceptance/**`, `tests/e2e/**` | lint, pytest-bdd on all of `specs/features/`, unit tests |

**Protected for every agent:** `**/*.feature`, `CLAUDE.md`, `README.md`, `pyproject.toml`, `poetry.lock`, `.claude/**`, `scripts/**`, `.github/**`, import-linter and tool configuration, `tests/fixtures/**`, `.frog/**` and `.frog-dev/**`.

### 8.3 Enforcement

Every layer below is required. Prompts only describe the rules and never enforce them.

1. **Tool and permission rules.** Each agent runs with `claude -p --permission-mode dontAsk --setting-sources project --settings .claude/harness.settings.json`. It gets a fixed tool list, `Edit(<glob>)` allow rules for its write scope only, and `Bash` rules only for its own `scripts/gates.py` command, the test commands the harness lists and `ruff format` on exactly its own folders. `permissions.deny` rules cover the protected list, and deny always wins.
2. **Guard hook.** `.claude/hooks/guard_paths.py` runs before every file-editing tool. It normalizes the path (absolute, then relative to the repo, forward slashes, case-folded on Windows) and checks it against the role's scope and the protected list. It **fails closed**: if it can't decide, it blocks. That includes a missing or unknown `FROG_DEV_ROLE` and a missing `FROG_DEV_PYTHON`, both set by the harness. It's configured only in `.claude/harness.settings.json`, never in `settings.json`, so interactive sessions don't load it. A Stop hook in the same file (`.claude/hooks/stop_gate.py`) won't let an agent finish while the unit check fails; each blocked stop costs a turn, so max turns bounds it. Bash commands must exactly match one of the role's commands (`scripts/policy.py`); extra arguments are limited to test paths, node ids and a few safe flags, and shell syntax (`;`, `&&`, redirects, `$(…)`) is rejected.
3. **Post-run diff.** After each agent run and before any gate, the harness compares the working tree against its snapshot. Git-ignored protected paths are hashed directly, because `git status` never lists them. Out-of-scope changes are reverted, and the attempt fails and counts as an iteration.
4. **Gates are read-only.** Agents may run their own stage's gate to check their work, but `scripts/` and all configuration are protected, so they can't change what the gate checks. Gates read the reports, not only exit codes. Each report is deleted before its command runs, and a missing report fails the gate. The unit gate needs at least one collected test, with no failures or errors. The coverage check counts every file in `src/coder_frog/`, imported by a test or not, and `# pragma: no cover` / `# pragma: no branch` have no effect (only `...` stub bodies and `if TYPE_CHECKING:` blocks are excluded, in `pyproject.toml`).

### 8.4 Commits

- **One commit per stage that passes**, in pipeline order. It contains exactly the files that stage changed according to the post-run diff, never the agent's own claim. Other staged or unstaged changes are left alone.
- Commit messages: `feat(coder): …`, `refactor(cleaner): …`, `test(hardener): …`, `test(qa): …`, plus `(rework n)` on rework cycles. Each ends with the attribution trailer.
- A skipped stage, or a stage that changed no files, makes no commit. A failed stage or a reached limit commits nothing and leaves its changes uncommitted for human review.
- The harness **refuses to run on `main`**. Each run creates its own `frog-dev/<n>` branch and commits there.
- It **refuses to start with uncommitted changes** outside `specs/`. Uncommitted changes to `specs/features/` are committed first, alone, as `docs(spec): …`, so every run starts from a recorded spec.
- The harness **never pushes**. `--no-commit` turns commits off for a run.

### 8.5 Mutation testing on Windows

`mutmut` depends on `os.fork`, so it can't run natively on Windows. The Hardener's pre-run and gate run it in **WSL2 (Ubuntu)**, against the same checkout, using a separate Linux virtualenv provisioned from `poetry.lock`. `scripts/gates.py` calls `wsl.exe` itself with a pinned distro, `cwd` and environment. Agents never get direct access to `wsl.exe`. On Linux and in CI, `mutmut` runs natively.

### 8.6 Models, limits and timeouts

- **Model:** Sonnet for every role. **Max turns:** Coder 30, Cleaner 25, Hardener 20, QA 20.
- **Iteration limits:** Coder 7, Cleaner 5, Hardener 5, QA 5, QA rework cycles 5. These differ from the product defaults in §2.2. A limit counts agent runs in total. An agent failure, timeout or tamper attempt uses up one. Stage counters reset on each rework cycle. Reaching a limit fails the run.
- **Timeouts stop a stuck agent, not a slow one.** Each agent run has an idle limit (no activity while no tool call is running), a separate limit for one running tool call, and a generous overall limit. Full mutation runs (the Hardener's pre-run and gate) are run by the harness itself, never inside an agent. A timeout is recorded with its cause and counts as an iteration. Current values are in `harness-todos.md` (D6).
- **Mutation scope:** `--mutation-scope full|changed`, default `full` (the whole `src/coder_frog/` package). `changed` mutates only the source files changed since the run's base commit. The Hardener's pre-run and gate always use the same scope, and the gate output and run summary always state it.
- **No replay command.** Everything is recorded, but `replay` is a product feature of `frog`, not of the internal harness.
