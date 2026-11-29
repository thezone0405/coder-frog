# coder-frog

## Open findings

Known issues in the current design (`CLAUDE.md`). Kept open for now, to be fixed later.

### Critical

#### F1. Agents can game the gates
The guards protect `.feature` files, project rules and `.frog/`, but not what defines the gates:
- **`FROG.yaml` isn't read-only.** An agent can change thresholds, commands (e.g. `run: "true"`) or limits. The current run uses the copy loaded at startup, but later runs pick up the change.
- **Tool configuration isn't protected.** Coverage exclusions, lint rules, mutation settings, and suppressions such as `# pragma: no cover`, `# noqa` or skip markers can all be used to pass a gate.
- **Tests can be deleted or skipped.** "All unit tests pass" is true with zero tests.

**Proposed fix:** add `FROG.yaml` to the read-only guard. Add a `protected:` list in `FROG.yaml` for tool configuration files. Define the unit gate precisely: exit code 0, 0 failures, 0 errors, at least one test, and skips counted and shown. Flag new suppression comments found in `Workspace.diff`.

#### F2. Stale or shared report files can produce wrong gate decisions
`.frog/reports/` is shared across runs. If a command crashes before writing its report, the parser reads the previous one, and the gate can pass on old data.

**Proposed fix:** delete each report file before its command runs. Treat a missing report as a gate failure (`ReportMissing` event). Store reports per run under `.frog/runs/<id>/reports/`.

### High

#### F3. The `.frog/` guard trips on legitimate agent activity
An agent that runs a `FROG.yaml` command itself writes into `.frog/reports/`, so the guard fails a well-behaved agent.

**Proposed fix:** keep per-run reports written only by commands the harness runs itself (F2). The guard protects `.frog/runs/`, and agents' own test runs never write there.

#### F4. Agent activity can't reach the console
§3.6 requires live agent activity, but `AgentRunner.run()` is synchronous and returns only `AgentOutput` at the end. The core is blocked while the agent runs.

**Proposed fix:** stream activity to the console through the adapter's display-only channel, and record it as an activity trace inside `AgentOutput`, so `run.log` and replays can render it.

#### F5. No timeouts are defined
`CommandTimedOut` exists, but `FROG.yaml` has no command timeouts, and agents have none at all. A hung test suite or agent blocks the run forever.

**Proposed fix:** add `timeout` per command and per agent role, with defaults in the domain.

### Medium

#### F6. How iteration limits count is unclear
- Does `coder_iterations: 3` mean 3 agent runs, or 1 plus 3 retries?
- Do stage counters reset on each QA rework cycle, or count across the whole run?
- Do `AgentFailed` and tamper failures count as iterations?

#### F7. Smaller inconsistencies in `CLAUDE.md`
- §3.4 maps `os.environ` and network access to "dedicated driven ports" that don't exist in §4.2. Reading allowed host variables belongs in the `CommandRunner` adapter.
- §4.4 says `.frog/` is "gitignored by the project," but nothing adds that entry. (`InitProject` could.)
- It's not specified how sequential run IDs are generated.

#### F8. There's no standard CRAP tool for Python
The `crap-json` format assumes a tool that produces it. Option: compute CRAP in `domain/gates/` from per-function complexity and per-line coverage reports, which works the same for every language. Also confirm the chosen Python mutation tool can write machine-readable output.

### Low

#### F9. `CLAUDE.md` is too long
At 427 lines it loads into every session, and about 60% is product specification. Split it into `CLAUDE.md` (rules) plus `docs/architecture.md` and `docs/pipeline.md`.

#### F10. The test fixture's `CLAUDE.md` is loaded as instructions
`tests/fixtures/python_sample/CLAUDE.md` would be read by Claude Code as real instructions when working in that folder.

#### F11. Repository housekeeping
Add `.gitignore` and `.gitattributes`, decide what `scripts/` is for, and commit the current changes.
