# CLAUDE.md

coder-frog is a **standalone, language-agnostic orchestration harness** for deterministic, spec-driven coding.
It's started inside any project directory. It reads the project's `FROG.yaml` and its Gherkin `.feature` files, then drives a fixed pipeline of AI agents (Coder → Cleaner → Hardener → QA). Deterministic quality gates (CRAP, mutation, BDD) decide what happens next.

Python is the first target language. Others are added later as adapters, without changing the core.

Rules marked **MUST** / **MUST NOT** are hard rules. Code that breaks one is wrong even if it works.
If a task seems to need breaking one, stop and ask. Don't work around it.

---

## 1. Priority order

When goals conflict, resolve them in this order:

1. **Sequence of execution / determinism.** The same inputs produce the same pipeline steps, events, agent inputs and gate decisions, in the same order.
2. **Architectural boundaries** (hexagonal; see §4).
3. Correctness of individual features.
4. Performance and concurrency.

Never trade (1) for (4). Speed from parallelism is allowed only when it can't change the order of observable events.

**What "deterministic" means here:** agents (LLMs) are not deterministic, and we don't pretend they are. The **harness** is deterministic. Given the same recorded agent outputs and tool results, it **MUST** make the same decisions: which stage runs next, what input each agent receives, and whether each gate passes or fails. Agent outputs are recorded so any run can be replayed exactly (§3.5).

---

## 2. Product model

### 2.1 Standalone runtime

- coder-frog is its own CLI platform. At runtime it **MUST NOT** depend on npm, Poetry, pip or any other package manager or CLI being installed.
- Poetry is used only to **develop and build** coder-frog itself. It's never needed by end users.
- The only external commands the harness runs are the ones **declared in the project's `FROG.yaml`** (test runners, CRAP and mutation tools, and so on). The harness never guesses or hardcodes the target project's tooling.
- It's invoked from inside a project directory, which becomes the workspace root. All paths resolve against it.

### 2.2 Inputs

- **`FROG.yaml`** (project root): the contract between a project and the harness. It declares the commands for each gate, how their output is read, thresholds, and iteration limits. It's validated against a schema at startup, and an invalid config stops the run before any agent starts.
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
  unit: { run: "pytest -q", format: junit, report: reports/unit.xml }
  lint: { run: "ruff check .", format: ruff-json, report: reports/lint.json }
  crap: { run: "...", format: crap-json, report: reports/crap.json }
  mutation: { run: "...", format: mutation-json, report: reports/mutation.json }
  bdd: { run: "...", format: cucumber-json, report: reports/bdd.json }
thresholds:
  crap_max: 30
limits: # every loop MUST be bounded
  cleaner_iterations: 3
  hardener_iterations: 3
  qa_rework_cycles: 2
```

### 2.3 Agents

Agents are **pluggable roles**. These four are the initial set, not a closed list:

| Agent        | Responsibility                                                                                                | Triggered by (harness, deterministically)                                 | Input context                                                  |
| ------------ | ------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- | -------------------------------------------------------------- |
| **Coder**    | Implements the `.feature` scenarios. Writes unit tests, which also serve as a record of what changed and why. | Start of a pipeline, or a QA rework request                               | The feature file(s), plus the QA failure report when reworking |
| **Cleaner**  | Code cleanliness: lint and reducing CRAP scores                                                               | Coder finished; lint/CRAP gate fails                                      | The CRAP and lint JSON results, normalized                     |
| **Hardener** | Kills surviving mutants by strengthening tests                                                                | Cleaner finished and the CRAP gate passed; mutation run reports survivors | The surviving-mutant list, normalized                          |
| **QA**       | End-to-end QA of the feature; runs BDD/acceptance tests                                                       | Hardener finished (mutation gate passed or limit reached)                 | The feature file(s) and BDD results                            |

Every agent's input also always includes the target project's `CLAUDE.md` (§2.6).

**Hard rule: `.feature` files are read-only for every agent.**

- No agent (Coder, Cleaner, Hardener, QA, or any future role) **MAY** create, modify, rename or delete a `.feature` file. The specification belongs to humans. Agents implement and test against it, and never change it.
- Agents' prompts say this, but the harness **MUST NOT** rely on that. It enforces the rule itself:
  - Before each agent run, it records a content hash of every `.feature` file in the workspace (sorted path order).
  - After the run, before any gate, it checks them again. Any difference (changed, added, removed or renamed) emits a `FeatureFileTampered` event. The harness restores the files from its snapshot and treats that agent step as failed.
  - Where the `FileSystem`/`AgentRunner` adapter can enforce it, `.feature` paths are also denied to agents for writing, as a first line of defence. The hash check stays mandatory regardless.
- If a feature seems wrong, ambiguous or impossible to implement, the agent reports that in its output. The harness records it, and the decision goes to a human.

### 2.4 Pipeline (the state machine)

```
            ┌──────────────────────────────────────────────────────────┐
            ▼                                                          │
 START → CODER → [lint+CRAP gate] ─fail→ CLEANER ─┐                    │
                      ▲ └─pass─┐                  │                    │
                      └────────┼──────────────────┘ (re-run gate)      │
                               ▼                                       │
                     [mutation run] ─survivors→ HARDENER ─┐            │
                          ▲  └─none─┐                     │            │
                          └─────────┼─────────────────────┘ (re-run)   │
                                    ▼                                  │
                            QA → [BDD/acceptance gate] ─fail→ rework ──┘ (Coder, fresh context)
                                        └─pass→ DONE
```

- **The harness, not the agents, decides every transition.** An agent **MUST NOT** call another agent, choose the next stage, or declare a gate passed.
- **Gates are decided only by tool results**: exit codes plus parsed reports from the `FROG.yaml` commands, compared with configured thresholds. An agent claiming success is never evidence of success.
- After every agent step, the harness re-runs that stage's gate. A stage is left only when its gate passes or its iteration limit is reached.
- **Every loop is bounded** by `limits` in `FROG.yaml`. Reaching a limit is an explicit event (`StageLimitReached`) with a defined transition (fail the run or escalate). It never loops forever.
- A QA failure sends the pipeline back to **Coder** with a **new, clean context**, and the downstream gates (Cleaner, Hardener, QA) run again in order.

### 2.5 Clean context trajectories

- Every agent invocation starts with a **fresh context**. Conversation history never carries over between agents or between iterations of the same agent.
- An agent's input is built by the harness from **structured artifacts only**: feature files, normalized gate reports (JSON), and the relevant file paths. That input is a domain model, serialized deterministically (sorted keys, sorted lists).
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

## 3. Hard rules: asynchrony and sequencing

### 3.1 The core is synchronous

- `domain/`, `application/` and `ports/` **MUST NOT** use `async`/`await`, `asyncio`, threads or multiprocessing.
- They **MUST NOT** import `asyncio`, `threading`, `concurrent.futures`, `pyee.asyncio` or `transitions.extensions.asyncio`.
- The orchestrator processes **one event at a time** from a single queue. Each event is handled completely (state transition, listeners, log append) before the next one starts.
- **Pipeline stages run strictly one after another.** Only one agent runs at a time, and a gate never runs at the same time as the agent it judges.

### 3.2 Async is allowed only inside driven adapters

- Async code (e.g. `asyncio` subprocesses for gate commands, streaming agent I/O) **MAY** be used only inside `adapters/driven/` implementations.
- Adapters **MUST** expose a **synchronous** port interface to the core. The async machinery stays hidden in the adapter.
- Parallel work inside an adapter (e.g. running several commands at once) **MUST NOT** feed results back in the order they complete. Results are returned in a **deterministic order** (sorted by task ID / submission sequence).

### 3.3 State machine and events

- The state machine adapter **MUST** use `transitions.Machine` (the sync version) with `queued=True`, so transitions never re-enter each other.
- The event bus adapter **MUST** use the sync `pyee.EventEmitter`. Listeners run in the order they were registered. An `error` listener **MUST** be registered.
- Timeouts, cancellations, command failures, agent failures and iteration limits **MUST** enter the core as ordinary events (`CommandTimedOut`, `AgentFailed`, `StageLimitReached`, …), not as exceptions that skip the state machine.

### 3.4 Nondeterminism goes through ports

The core **MUST NOT** call any of the following directly. Each comes in through a port:

| Forbidden in core                 | Use port                               |
| --------------------------------- | -------------------------------------- |
| `datetime.now()`, `time.time()`   | `Clock`                                |
| `uuid.uuid4()`, `random`          | `IdGenerator`, `RandomSource` (seeded) |
| `os.environ`, filesystem, network | dedicated driven ports                 |
| `subprocess`                      | `CommandRunner`                        |
| LLM / agent calls                 | `AgentRunner`                          |

- IDs are sequence numbers or content hashes, not random UUIDs.
- Anything iterated from sets, dicts built from external sources, directory listings or globs **MUST** be sorted first. This includes discovered `.feature` files, which are processed in sorted path order.
- Serialized output (event log, agent inputs, snapshots) **MUST** be stable: sorted keys, and timestamps only from the `Clock` port.
- Commands **MUST** get an explicit `env` (fixed `TZ`, `LANG`/`LC_ALL`, plus language-specific pins such as `PYTHONHASHSEED`) and an explicit `cwd` (the workspace root). They never inherit the caller's environment, apart from variables `FROG.yaml` explicitly allows.

### 3.5 The event log is the source of truth

- Every event that enters the core is appended to an append-only event log (JSONL of domain events) **before** it's processed.
- All nondeterministic results are **recorded**: agent inputs and outputs, files changed by agents, command stdout/stderr, exit codes and parsed reports. Replays use the recorded values instead of calling agents or commands again.
- **Replay invariant:** replaying a recorded log through the core **MUST** produce the identical sequence of states, agent inputs, gate decisions and emitted events. A test for this invariant is required and must stay green.

---

## 4. Architecture: hexagonal (ports & adapters)

### 4.1 Principles

- **Everything external sits behind a port.** The core depends only on ports (Python `typing.Protocol`), never on concrete technology.
- **Every third-party dependency has an adapter.** A library is imported only inside the adapter that wraps it. Swapping a library (or an LLM provider, a YAML parser, a Gherkin parser) means writing a new adapter. The core and the other adapters stay unchanged.
- **Swapping is done in one place.** Concrete adapters are chosen and wired only in the composition root (`bootstrap/`).
- **Dependencies point inward:** `adapters → application → domain`, and `adapters → ports ← application`. Nothing in the core imports from `adapters/` or `bootstrap/`.

**Single allowed exception:** `pydantic` may be used in `domain/` and `ports/` as the schema language for domain models, events and the `FROG.yaml` config schema. No other third-party import is allowed in the core.

### 4.2 Layout

```
coder_frog/
  domain/                 # pure: config schema, feature/scenario models, gate reports,
                          #   pipeline states, events, agent roles (sync, no I/O)
  application/            # orchestrator: the sequential event loop, gate evaluation,
                          #   agent-input (context) builders
  ports/
    driving/              # HarnessService (run, replay, validate-config, …)
    driven/               # ConfigSource, FeatureSource, ProjectRulesSource, CommandRunner, ReportParser,
                          #   AgentRunner, StateMachine, EventBus, EventStore,
                          #   Clock, IdGenerator, RandomSource, FileSystem, LanguageSupport
  adapters/
    driving/
      cli/                # typer: frog's own CLI
    driven/
      config/             # FROG.yaml loader (YAML library lives here only)
      features/           # Gherkin .feature parser
      command_runner/     # asyncio subprocess runner (async allowed HERE only)
      report_parsers/     # one per report format: junit, ruff-json, crap-json, mutation-json, cucumber-json …
      agents/             # AgentRunner implementations (LLM provider SDKs live here only)
      state_machine/      # transitions (Machine, queued=True)
      event_bus/          # pyee (sync EventEmitter)
      event_store/        # JSONL append-only log
      clock/  ids/  random/  filesystem/
    languages/
      python/             # first supported language (see §5)
  bootstrap/              # composition root: picks and wires adapters
tests/
  contract/               # one shared test suite per port, run against every adapter
  replay/                 # determinism / replay invariant tests
  fakes/                  # deterministic fake adapters (scripted agents, canned command results)
```

### 4.3 Rules for adding things

- **New external capability:** first define a port in `ports/driven/`, then an adapter in `adapters/driven/<name>/`, then wire it in `bootstrap/`.
- **New third-party library:** may only be imported inside its own adapter package. If no port fits it, design the port first, in domain terms, not library terms.
- **New agent role:** add the role and its context model in `domain/`, its input builder in `application/`, and its stage and transitions in the pipeline definition. Agent roles **MUST NOT** need changes to `AgentRunner` adapters.
- **New report format:** add a `ReportParser` adapter that turns the tool's output into the matching domain report model, then refer to it by `format:` in `FROG.yaml`.
- **Port signatures** use domain types only. Library types (`transitions.State`, `pyee` objects, `subprocess.CompletedProcess`, `typer.Context`, LLM SDK objects, YAML nodes) **MUST NOT** appear in a port.
- **Every adapter** for a port **MUST** pass that port's contract test suite in `tests/contract/`.
- Adapters **MUST NOT** import other adapters. They communicate only through the core.

---

## 5. Language-agnostic support

The core never contains knowledge specific to one language: no file extensions, tool names, command lines or report quirks.

- **Commands come from `FROG.yaml`**, never from code. The harness runs what the project declares.
- **Report formats are adapters** (`report_parsers/`). They normalize tool output into domain reports (CRAP scores, surviving mutants, BDD scenario results, lint issues), sorted by file, then line, then ID.
- **`LanguageSupport` adapters** provide what's specific to one language and can't be put in config:
  - Pinned command environment (e.g. `PYTHONHASHSEED=0` for Python).
  - Default `FROG.yaml` templates (e.g. for a `frog init` command).
  - Hints for agent inputs, such as where tests live and the test-naming conventions.

  They **describe**. They never execute. Only `CommandRunner` runs processes.

### 5.1 Python: first supported language

`adapters/languages/python/` plus the report parsers its default toolchain needs. This is the reference implementation every later language is measured against.

### 5.2 Adding a language

Add `adapters/languages/<lang>/` and any missing report parsers, pass the contract tests, and register them in `bootstrap/`. Adding a language **MUST NOT** require changes to `domain/`, `application/` or `ports/`. If it seems to, the port is incomplete: raise that rather than adding a special case.

---

## 6. Project facts

- coder-frog itself: Python ≥ 3.12, developed with Poetry (`pyproject.toml`, `poetry.lock`; commit the lock file). End users get a standalone executable; the packaging method is still to be decided.
- Current runtime dependencies: `typer`, `pydantic`, `transitions`, `pyee`. Each one lives in its adapter as described above. Still needed, each going only into its own adapter: a YAML parser, a Gherkin parser, and an LLM provider SDK.
- Dev tooling (pytest, ruff, mypy, import-linter) is not set up yet. When it's added, import-linter contracts **MUST** enforce §3.1 and §4.1 (core must not import adapters, asyncio or third-party libraries other than pydantic).

## 7. Working conventions for Claude

- Before adding code, decide which layer it belongs to. If unsure, ask.
- Prefer adding a port and adapter over a shortcut import in the core, even for a "quick" change.
- When touching orchestration, the pipeline or context builders, check the change against §3.5's replay invariant, and add or extend a replay test using the fakes in `tests/fakes/`.
- Never let an agent's self-report decide a gate. Gates read tool results only.
- Never weaken or bypass the read-only check on `.feature` and project-rules files (§2.3, §2.6). Any code path that lets an agent step continue after one of them changes is a bug.
- Never build an agent input without the target project's rules placed first (§2.6).
- Don't commit or push unless asked.
