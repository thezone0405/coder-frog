"""Run one ephemeral Claude Code agent for the internal harness (scripts/CLAUDE.md §8.3, §8.6).

Each call starts a fresh `claude -p` process for one role:

* the four enforcement layers' first two are switched on by its arguments:
  `--permission-mode dontAsk`, project settings only, `.claude/harness.settings.json`
  (deny rules, the guard hook, the Stop hook), a fixed tool list and the role's
  allow rules from policy.py;
* the prompt goes in through stdin (no command-line length limit) and is saved
  before the agent starts;
* the environment is explicit (proc.py's allow-list), plus `FROG_DEV_ROLE`,
  `FROG_DEV_PYTHON`, the Bash tool timeouts for the role and the switch that stops
  Claude Code loading CLAUDE.md files itself (the harness's injected copy is the only one);
* the stream-json output is read live: shown as short lines, saved in full;
* three timeouts stop a stuck agent (D6): idle, one tool call or hook, overall.

The runner reports how the agent ended and what it said. It decides nothing:
what changed comes from the workspace diff and whether the stage passed comes
from the gate (CLAUDE.md §2.4, §2.5). Standard library only.
"""

from __future__ import annotations

import contextlib
import json
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import harness_config as cfg
import policy
import proc
from harness_config import AgentTimeouts

SETTINGS_FILE = ".claude/harness.settings.json"
NPM_SHIM_TARGET = Path("node_modules/@anthropic-ai/claude-code/bin/claude.exe")

# How an agent run ended.
FINISHED = "finished"  # it stopped on its own (the Stop hook let it)
MAX_TURNS = "max_turns"
FAILED = "failed"  # Claude Code reported an error result
TIMED_OUT = "timed_out"
CRASHED = "crashed"  # the process ended without a result
COULD_NOT_START = "could_not_start"

EventSink = Callable[[str], None]


def find_claude() -> str | None:
    """The Claude Code executable.

    On Windows `claude` is an npm `.cmd` shim, which would run through cmd.exe
    and its argument re-parsing; the real `claude.exe` next to it is used instead.
    """
    found = shutil.which("claude")
    if found is None:
        return None
    path = Path(found)
    if path.suffix.lower() in ("", ".cmd", ".bat", ".ps1"):
        exe = path.parent / NPM_SHIM_TARGET
        if exe.is_file():
            return str(exe)
        if path.suffix:
            return None
    return found


def venv_python() -> str:
    return str(policy.REPO_ROOT / policy.VENV_PYTHON)


def build_argv(
    claude: Sequence[str],
    role: policy.Role,
    *,
    model: str,
    max_turns: int,
    max_budget_usd: float | None = None,
) -> list[str]:
    return [
        *claude,
        "-p",
        "--model",
        model,
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "project",
        "--settings",
        SETTINGS_FILE,
        "--tools",
        *cfg.AGENT_TOOLS,
        "--allowedTools",
        *policy.allowed_tool_rules(role),
        "--max-turns",
        str(max_turns),
        "--max-budget-usd",
        f"{max_budget_usd if max_budget_usd is not None else cfg.AGENT_BUDGET_USD[role.name]:g}",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-hook-events",
    ]


def agent_env(role: policy.Role, timeouts: AgentTimeouts) -> dict[str, str]:
    """proc.py's explicit environment plus what the hooks and the Bash tool need.

    `CLAUDECODE` (set inside a Claude Code session) is never passed on: it isn't
    in the allow-list.

    `CLAUDE_CODE_DISABLE_CLAUDE_MDS`: left alone, Claude Code loads the root CLAUDE.md
    at start (a second copy next to the harness's injected, recorded one) and any nested
    CLAUDE.md when the agent reads a file under it (`scripts/CLAUDE.md` is for harness
    maintainers, not agents). `claudeMdExcludes` in the settings file is the second layer.
    """
    bash_ms = str(int(max(timeouts.tool_call_s - cfg.BASH_TIMEOUT_MARGIN_S, 60) * 1000))
    return proc.command_env(
        {
            "FROG_DEV_ROLE": role.name,
            "FROG_DEV_PYTHON": venv_python(),
            "BASH_DEFAULT_TIMEOUT_MS": bash_ms,
            "BASH_MAX_TIMEOUT_MS": bash_ms,
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
        }
    )


# --- Reading the stream ------------------------------------------------------------


def _one_line(text: str, limit: int = 160) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _describe_tool(name: str, tool_input: dict[str, Any]) -> str:
    for key in ("file_path", "notebook_path", "command", "pattern", "path"):
        if key in tool_input:
            return f"{name} {_one_line(tool_input[key])}"
    return name


def _result_text(content: Any) -> str:
    if isinstance(content, list):
        return " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return str(content or "")


@dataclass
class StreamState:
    """What the agent is doing, read from its stream-json events."""

    started: float
    last_activity: float
    open_tools: dict[str, tuple[str, float]] = field(default_factory=dict)  # id -> (name, start)
    hook_started: float | None = None
    tool_calls: Counter[str] = field(default_factory=Counter)
    tool_errors: int = 0
    claimed_edits: set[str] = field(default_factory=set)  # what it says it edited; never trusted
    result: dict[str, Any] | None = None
    model: str = ""
    claude_version: str = ""

    def busy_since(self) -> float | None:
        """Start of the oldest running tool call or hook, if any."""
        starts = [start for _, start in self.open_tools.values()]
        if self.hook_started is not None:
            starts.append(self.hook_started)
        return min(starts) if starts else None

    def handle(self, event: dict[str, Any], now: float) -> list[str]:
        """Update from one event; return the lines to show (display only)."""
        self.last_activity = now
        kind = event.get("type")
        if kind == "system":
            return self._system(event, now)
        if kind == "assistant":
            return self._assistant(event, now)
        if kind == "user":
            return self._user(event)
        if kind == "result":
            self.result = event
            self.open_tools.clear()
            self.hook_started = None
            cost = event.get("total_cost_usd")
            cost_text = f", ${cost:.2f}" if isinstance(cost, int | float) else ""
            return [
                f"agent ended: {event.get('subtype')}, {event.get('num_turns')} turns{cost_text}"
            ]
        return []

    def _system(self, event: dict[str, Any], now: float) -> list[str]:
        subtype = event.get("subtype")
        if subtype == "init":
            self.model = str(event.get("model", ""))
            self.claude_version = str(event.get("claude_code_version", ""))
            return [f"agent started: model {self.model}, Claude Code {self.claude_version}"]
        if subtype == "hook_started":
            self.hook_started = now
            return [f"hook {event.get('hook_name', '')}: running"]
        if subtype == "hook_response":
            self.hook_started = None
            name = event.get("hook_name", "")
            if str(event.get("exit_code")) == "0":
                return [f"hook {name}: ok"]
            why = event.get("stderr") or event.get("output") or ""
            return [f"hook {name}: blocked: {_one_line(why)}"]
        return []

    def _assistant(self, event: dict[str, Any], now: float) -> list[str]:
        lines = []
        for block in (event.get("message") or {}).get("content", []):
            if block.get("type") == "text" and block.get("text", "").strip():
                lines.append(f"says: {_one_line(block['text'])}")
            elif block.get("type") == "tool_use":
                name = str(block.get("name", ""))
                tool_input = block.get("input") or {}
                self.open_tools[str(block.get("id", ""))] = (name, now)
                self.tool_calls[name] += 1
                if name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                    path = tool_input.get("file_path") or tool_input.get("notebook_path")
                    if path:
                        self.claimed_edits.add(str(path))
                lines.append(f"-> {_describe_tool(name, tool_input)}")
        return lines

    def _user(self, event: dict[str, Any]) -> list[str]:
        lines = []
        for block in (event.get("message") or {}).get("content", []):
            if block.get("type") != "tool_result":
                continue
            name, _ = self.open_tools.pop(str(block.get("tool_use_id", "")), ("?", 0.0))
            if block.get("is_error"):
                self.tool_errors += 1
                lines.append(f"<- {name} error: {_one_line(_result_text(block.get('content')))}")
            else:
                lines.append(f"<- {name} ok")
        return lines


# --- Running ----------------------------------------------------------------------


@dataclass(frozen=True)
class AgentRun:
    role: str
    outcome: str
    timeout_kind: str | None  # "idle" | "tool_call" | "overall" when it timed out
    exit_code: int | None
    duration_s: float
    num_turns: int | None
    cost_usd: float | None
    result_subtype: str | None
    said: str  # the agent's final message: recorded and shown, never trusted or passed on
    tool_calls: dict[str, int]
    tool_errors: int
    claimed_edits: list[str]
    stderr: str
    error: str
    record_dir: str

    def status(self) -> str:
        if self.outcome == TIMED_OUT:
            return f"timed out ({self.timeout_kind}) after {self.duration_s:.0f}s"
        if self.outcome == COULD_NOT_START:
            return f"could not start: {self.error}"
        turns = f", {self.num_turns} turns" if self.num_turns is not None else ""
        return f"{self.outcome}{turns} in {self.duration_s:.0f}s"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_EOF = object()


def _pump(stream: Any, sink: queue.Queue[Any] | list[str]) -> None:
    for line in stream:
        if isinstance(sink, list):
            sink.append(line)
        else:
            sink.put(line)
    if not isinstance(sink, list):
        sink.put(_EOF)


def _deadline(state: StreamState, timeouts: AgentTimeouts) -> tuple[float, str]:
    """The next moment the agent counts as stuck, and which limit that is."""
    candidates = [(state.started + timeouts.overall_s, "overall")]
    busy = state.busy_since()
    if busy is not None:
        candidates.append((busy + timeouts.tool_call_s, "tool_call"))
    else:
        candidates.append((state.last_activity + timeouts.idle_s, "idle"))
    return min(candidates)


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def run_agent(
    role: policy.Role,
    prompt: str,
    *,
    record_dir: Path,
    cwd: Path = policy.REPO_ROOT,
    claude: Sequence[str] | None = None,
    model: str = cfg.AGENT_MODEL,
    max_turns: int | None = None,
    timeouts: AgentTimeouts | None = None,
    on_event: EventSink | None = None,
) -> AgentRun:
    """Run one agent to the end; never raises for agent failures or timeouts.

    Writes to `record_dir`: prompt.md (before the start), command.json,
    transcript.jsonl (every stream line as received), stderr.txt and run.json.
    """
    # The full long path: Windows 8.3 short names (C:\Users\MYPC~1) don't match the
    # relative Edit(<glob>) allow rules, so every in-scope edit would be refused.
    cwd = cwd.resolve()
    timeouts = timeouts or cfg.AGENT_TIMEOUTS[role.name]
    max_turns = max_turns if max_turns is not None else cfg.MAX_TURNS[role.name]
    record_dir.mkdir(parents=True, exist_ok=True)
    (record_dir / "prompt.md").write_text(prompt, encoding="utf-8")
    show = on_event or (lambda _line: None)

    def finish(**fields: Any) -> AgentRun:
        run = AgentRun(role=role.name, record_dir=str(record_dir), **fields)
        _write_json(record_dir / "run.json", run.to_dict())
        return run

    started = time.monotonic()
    empty: dict[str, Any] = {
        "timeout_kind": None,
        "exit_code": None,
        "duration_s": 0.0,
        "num_turns": None,
        "cost_usd": None,
        "result_subtype": None,
        "said": "",
        "tool_calls": {},
        "tool_errors": 0,
        "claimed_edits": [],
        "stderr": "",
    }
    if claude is None:
        found = find_claude()
        if found is None:
            show("agent could not start: Claude Code (`claude`) isn't on PATH")
            return finish(outcome=COULD_NOT_START, error="claude not found on PATH", **empty)
        claude = [found]

    argv = build_argv(claude, role, model=model, max_turns=max_turns)
    env = agent_env(role, timeouts)
    _write_json(
        record_dir / "command.json",
        {
            "argv": argv,
            "cwd": str(cwd),
            "env": {k: v for k, v in env.items() if k.startswith(("FROG_DEV_", "BASH_"))}
            | {k: env[k] for k in sorted(proc.PINNED_ENV)},
            "env_names": sorted(env),
            "timeouts": asdict(timeouts),
            "max_turns": max_turns,
        },
    )
    show(f"agent {role.name}: starting (max {max_turns} turns)")
    try:
        child = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=not proc.IS_WINDOWS,
        )
    except OSError as exc:
        error = f"{type(exc).__name__}: {exc}"
        show(f"agent could not start: {error}")
        return finish(outcome=COULD_NOT_START, error=error, **empty)

    lines: queue.Queue[Any] = queue.Queue()
    stderr_lines: list[str] = []
    readers = [
        threading.Thread(target=_pump, args=(child.stdout, lines), daemon=True),
        threading.Thread(target=_pump, args=(child.stderr, stderr_lines), daemon=True),
    ]
    for reader in readers:
        reader.start()
    assert child.stdin is not None
    with contextlib.suppress(OSError):  # it may exit before reading everything
        child.stdin.write(prompt)
        child.stdin.close()

    state = StreamState(started=started, last_activity=started)
    timeout_kind: str | None = None
    try:
        with (record_dir / "transcript.jsonl").open("w", encoding="utf-8") as transcript:
            while True:
                deadline, kind = _deadline(state, timeouts)
                try:
                    item = lines.get(timeout=max(deadline - time.monotonic(), 0.0))
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        timeout_kind = kind
                        show(f"agent {role.name}: TIMED OUT ({kind} limit), stopping it")
                        proc.kill_tree(child)
                        break
                    continue
                if item is _EOF:
                    break
                transcript.write(item if item.endswith("\n") else item + "\n")
                transcript.flush()
                try:
                    event = json.loads(item)
                except json.JSONDecodeError:
                    state.last_activity = time.monotonic()
                    show(f"(non-JSON output) {_one_line(item)}")
                    continue
                if isinstance(event, dict):
                    for line in state.handle(event, time.monotonic()):
                        show(line)

        try:
            child.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill_tree(child)
            child.wait()
    except BaseException:
        proc.kill_tree(child)  # interrupted (Ctrl+C): never leave the agent running
        raise
    for reader in readers:
        reader.join(timeout=10)
    stderr = "".join(stderr_lines)
    (record_dir / "stderr.txt").write_text(stderr, encoding="utf-8")

    result = state.result or {}
    subtype = result.get("subtype")
    if timeout_kind is not None:
        outcome = TIMED_OUT
    elif subtype == "success":
        outcome = FINISHED
    elif subtype == "error_max_turns":
        outcome = MAX_TURNS
    elif subtype:
        outcome = FAILED
    else:
        outcome = CRASHED
    cost = result.get("total_cost_usd")
    run = finish(
        outcome=outcome,
        timeout_kind=timeout_kind,
        exit_code=None if timeout_kind else child.returncode,
        duration_s=round(time.monotonic() - started, 3),
        num_turns=result.get("num_turns"),
        cost_usd=float(cost) if isinstance(cost, int | float) else None,
        result_subtype=subtype,
        said=str(result.get("result") or ""),
        tool_calls=dict(sorted(state.tool_calls.items())),
        tool_errors=state.tool_errors,
        claimed_edits=sorted(state.claimed_edits),
        stderr=stderr[-4000:],
        error="",
    )
    show(f"agent {role.name}: {run.status()}")
    return run


# --- After the run: did the agent read other agents' records? ------------------------

_GREP_LINE = re.compile(r"^(.*?):\d+(?::|$)")  # `path:line:text` or `path:count`


def _result_lines(content: Any) -> str:
    """A tool result's text with its line breaks kept (one listed path per line)."""
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return str(content or "")


def _listed_records(text: str, root: Path) -> list[str]:
    """Run records named in a Glob or Grep result: one path per line, Grep's
    `path:line:` prefix taken off."""
    found: list[str] = []
    for line in filter(None, (raw.strip() for raw in text.splitlines())):
        match = _GREP_LINE.match(line)
        rel = policy.to_repo_relative(match.group(1) if match else line, str(root), root)
        if rel is not None and policy.is_run_record(rel):
            found.append(rel)
    return found


def _tool_blocks(transcript: Path) -> list[tuple[str, dict[str, Any]]]:
    """(event type, content block) for every block of every message, in order."""
    blocks: list[tuple[str, dict[str, Any]]] = []
    for line in transcript.read_text(encoding="utf-8").splitlines():
        with contextlib.suppress(json.JSONDecodeError):
            event = json.loads(line)
            message = event.get("message") if isinstance(event, dict) else None
            if isinstance(message, dict) and isinstance(message.get("content"), list):
                kind = str(event.get("type"))
                blocks += [(kind, b) for b in message["content"] if isinstance(b, dict)]
    return blocks


def run_record_reads(transcript: Path, root: Path) -> list[str]:
    """The tool calls in an agent's transcript that reached other agents' records
    (policy.RUN_RECORDS): `"<tool> <path>"` for each, in order.

    A call counts when it aimed at them and wasn't blocked, whatever it returned
    (fail closed: with every layer working, the guard hook blocks such a call), or
    when it was a Glob or Grep whose result names one. Blocked calls (error
    results) reached nothing. The transcript is the harness's own recording of the
    stream, not the agent's report. Layer 3 behind the deny rules and the guard
    hook (scripts/CLAUDE.md §8.3).
    """
    uses: dict[str, tuple[str, dict[str, Any]]] = {}
    found: list[str] = []
    for kind, block in _tool_blocks(transcript):
        if kind == "assistant" and block.get("type") == "tool_use":
            uses[str(block.get("id"))] = (str(block.get("name")), dict(block.get("input") or {}))
            continue
        if kind != "user" or block.get("type") != "tool_result" or block.get("is_error"):
            continue
        name, tool_input = uses.get(str(block.get("tool_use_id")), ("", {}))
        target = policy.run_record_target(name, tool_input, str(root), root)
        if target is None and name in ("Glob", "Grep"):
            target = next(iter(_listed_records(_result_lines(block.get("content")), root)), None)
        if target is not None:
            found.append(f"{name} {target}")
    return found
