import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import agent_runner as ar
import gates
import harness_config as cfg
import policy
from harness_config import AgentTimeouts

CODER = policy.ROLES["coder"]
FAKE = Path(__file__).with_name("fake_claude.py")
FAST = AgentTimeouts(idle_s=2, tool_call_s=6, overall_s=30)

INIT = {"type": "system", "subtype": "init", "model": "claude-sonnet", "claude_code_version": "9.9"}


def tool_use(tool_id: str, name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}]
        },
    }


def tool_result(tool_id: str, is_error: bool = False, text: str = "done") -> dict[str, Any]:
    return {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "is_error": is_error,
                    "content": text,
                }
            ]
        },
    }


def says(text: str) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def result(subtype: str = "success", turns: int = 3) -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": subtype,
        "num_turns": turns,
        "total_cost_usd": 0.12,
        "result": "All done, everything passes." if subtype == "success" else None,
    }


def run(
    tmp_path: Path,
    steps: list[dict[str, Any]],
    timeouts: AgentTimeouts = FAST,
    prompt: str = "Implement the feature.\n",
) -> tuple[ar.AgentRun, list[str], dict[str, Any]]:
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps(steps), encoding="utf-8")
    shown: list[str] = []
    agent = ar.run_agent(
        CODER,
        prompt,
        record_dir=tmp_path / "record",
        cwd=tmp_path,
        claude=[sys.executable, str(FAKE), str(scenario)],
        timeouts=timeouts,
        on_event=shown.append,
    )
    received_file = scenario.with_suffix(".received.json")
    received = json.loads(received_file.read_text("utf-8")) if received_file.exists() else {}
    return agent, shown, received


# --- command and environment --------------------------------------------------------


def test_argv_switches_on_the_enforcement_layers() -> None:
    argv = ar.build_argv(["claude"], CODER, model="sonnet", max_turns=30)
    assert argv[:2] == ["claude", "-p"]
    joined = " ".join(argv)
    for expected in (
        "--model sonnet",
        "--permission-mode dontAsk",
        "--setting-sources project",
        "--settings .claude/harness.settings.json",
        "--max-turns 30",
        f"--max-budget-usd {cfg.AGENT_BUDGET_USD['coder']:g}",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--output-format stream-json",
        "--verbose",
        "--include-hook-events",
    ):
        assert expected in joined
    assert "--bare" not in argv  # it would skip the hooks
    tools = argv[argv.index("--tools") + 1 : argv.index("--allowedTools")]
    assert tools == list(cfg.AGENT_TOOLS)
    allowed = argv[argv.index("--allowedTools") + 1 : argv.index("--max-turns")]
    assert allowed == policy.allowed_tool_rules(CODER)


def test_environment_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("FROG_TEST_SECRET", "leak")
    env = ar.agent_env(CODER, AgentTimeouts(idle_s=600, tool_call_s=900, overall_s=3600))
    assert "CLAUDECODE" not in env
    assert "FROG_TEST_SECRET" not in env
    assert env["FROG_DEV_ROLE"] == "coder"
    assert Path(env["FROG_DEV_PYTHON"]).is_absolute()
    assert env["BASH_DEFAULT_TIMEOUT_MS"] == env["BASH_MAX_TIMEOUT_MS"] == str((900 - 60) * 1000)
    assert env["PYTHONHASHSEED"] == "0"
    assert env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"  # only the injected CLAUDE.md copy


def test_find_claude_prefers_the_real_exe_over_the_npm_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shim = tmp_path / "claude.CMD"
    shim.write_text("@echo off")
    exe = tmp_path / ar.NPM_SHIM_TARGET
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(ar.shutil, "which", lambda _name: str(shim))
    assert ar.find_claude() == str(exe)
    exe.unlink()
    assert ar.find_claude() is None  # never run a .cmd through cmd.exe
    monkeypatch.setattr(ar.shutil, "which", lambda _name: None)
    assert ar.find_claude() is None


# --- a normal run -----------------------------------------------------------------


def test_finished_run_is_recorded_in_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    steps = [
        {"emit": INIT},
        {"emit": tool_use("t1", "Edit", {"file_path": "src/coder_frog/x.py"})},
        {"emit": tool_result("t1")},
        {"emit": tool_use("t2", "Bash", {"command": "pytest -q"})},
        {"emit": tool_result("t2", is_error=True, text="1 failed")},
        {"emit": says("Fixed it.")},
        {"emit": result()},
    ]
    agent, shown, received = run(tmp_path, steps, prompt="Do the thing.\nWith care.\n")
    assert agent.outcome == ar.FINISHED
    assert agent.exit_code == 0
    assert agent.num_turns == 3
    assert agent.cost_usd == 0.12
    assert agent.said == "All done, everything passes."
    assert agent.tool_calls == {"Bash": 1, "Edit": 1}
    assert agent.tool_errors == 1
    assert agent.claimed_edits == ["src/coder_frog/x.py"]

    assert received["stdin"] == "Do the thing.\nWith care.\n"  # the prompt went in through stdin
    assert received["env"]["FROG_DEV_ROLE"] == "coder"
    assert "CLAUDECODE" not in received["env"]
    assert "-p" in received["argv"]

    record = tmp_path / "record"
    assert (record / "prompt.md").read_text("utf-8") == "Do the thing.\nWith care.\n"
    assert len((record / "transcript.jsonl").read_text("utf-8").splitlines()) == len(steps)
    assert json.loads((record / "run.json").read_text("utf-8"))["outcome"] == ar.FINISHED
    command = json.loads((record / "command.json").read_text("utf-8"))
    assert command["env"]["FROG_DEV_ROLE"] == "coder"
    assert command["cwd"] == str(tmp_path.resolve())  # long path, never 8.3 short names
    assert "PATH" in command["env_names"]

    assert "agent started: model claude-sonnet, Claude Code 9.9" in shown
    assert "-> Edit src/coder_frog/x.py" in shown
    assert "<- Bash error: 1 failed" in shown
    assert "says: Fixed it." in shown
    assert shown[-1].startswith("agent coder: finished, 3 turns")


@pytest.mark.parametrize(
    ("subtype", "outcome"),
    [("error_max_turns", ar.MAX_TURNS), ("error_during_execution", ar.FAILED)],
)
def test_error_results(tmp_path: Path, subtype: str, outcome: str) -> None:
    agent, _, _ = run(tmp_path, [{"emit": INIT}, {"emit": result(subtype)}, {"exit": 1}])
    assert agent.outcome == outcome
    assert agent.result_subtype == subtype
    assert agent.exit_code == 1


def test_crash_without_a_result(tmp_path: Path) -> None:
    agent, _, _ = run(tmp_path, [{"emit": INIT}, {"stderr": "kaboom"}, {"exit": 3}])
    assert agent.outcome == ar.CRASHED
    assert agent.exit_code == 3
    assert "kaboom" in agent.stderr
    assert "kaboom" in (tmp_path / "record" / "stderr.txt").read_text("utf-8")


def test_non_json_output_is_kept_not_fatal(tmp_path: Path) -> None:
    agent, shown, _ = run(tmp_path, [{"raw": "warning: something"}, {"emit": result()}])
    assert agent.outcome == ar.FINISHED
    assert "(non-JSON output) warning: something" in shown


def test_could_not_start(tmp_path: Path) -> None:
    agent = ar.run_agent(
        CODER,
        "x",
        record_dir=tmp_path / "record",
        cwd=tmp_path,
        claude=["definitely-not-a-real-claude-xyz"],
        timeouts=FAST,
    )
    assert agent.outcome == ar.COULD_NOT_START
    assert agent.error
    assert (tmp_path / "record" / "prompt.md").exists()
    assert (tmp_path / "record" / "run.json").exists()


# --- timeouts (D6) ----------------------------------------------------------------


def test_idle_agent_is_stopped(tmp_path: Path) -> None:
    started = time.monotonic()
    agent, shown, _ = run(tmp_path, [{"emit": INIT}, {"sleep": 60}])
    assert agent.outcome == ar.TIMED_OUT
    assert agent.timeout_kind == "idle"
    assert agent.exit_code is None
    assert time.monotonic() - started < 20
    assert any("TIMED OUT (idle limit)" in line for line in shown)


def test_slow_tool_call_is_not_mistaken_for_idle(tmp_path: Path) -> None:
    steps = [
        {"emit": INIT},
        {"emit": tool_use("t1", "Bash", {"command": "mutmut run"})},
        {"sleep": 3.5},  # longer than idle (2s), shorter than one tool call (6s)
        {"emit": tool_result("t1")},
        {"emit": result()},
    ]
    agent, _, _ = run(tmp_path, steps)
    assert agent.outcome == ar.FINISHED


def test_stuck_tool_call_is_stopped(tmp_path: Path) -> None:
    steps = [{"emit": INIT}, {"emit": tool_use("t1", "Bash", {"command": "hang"})}, {"sleep": 60}]
    agent, _, _ = run(tmp_path, steps)
    assert agent.outcome == ar.TIMED_OUT
    assert agent.timeout_kind == "tool_call"


def test_running_hook_counts_as_busy(tmp_path: Path) -> None:
    steps = [
        {"emit": INIT},
        {"emit": {"type": "system", "subtype": "hook_started", "hook_name": "Stop"}},
        {"sleep": 3.5},  # the Stop hook running the unit tests
        {
            "emit": {
                "type": "system",
                "subtype": "hook_response",
                "hook_name": "Stop",
                "exit_code": "2",
                "stderr": "You can't finish yet: 1 failed",
            }
        },
        {"emit": result()},
    ]
    agent, shown, _ = run(tmp_path, steps)
    assert agent.outcome == ar.FINISHED
    assert "hook Stop: blocked: You can't finish yet: 1 failed" in shown


def test_overall_limit_stops_a_busy_agent(tmp_path: Path) -> None:
    chatter = [step for i in range(40) for step in ({"emit": says(f"step {i}")}, {"sleep": 0.5})]
    agent, _, _ = run(tmp_path, [{"emit": INIT}, *chatter], AgentTimeouts(2, 6, overall_s=4))
    assert agent.outcome == ar.TIMED_OUT
    assert agent.timeout_kind == "overall"


def _alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=False
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_timeout_kills_the_whole_process_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    agent, _, _ = run(tmp_path, [{"emit": INIT}, {"spawn_child": str(pid_file)}, {"sleep": 60}])
    assert agent.timeout_kind == "idle"
    child = int(pid_file.read_text())
    deadline = time.monotonic() + 10
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not _alive(child)


# --- settings and the Stop hook -----------------------------------------------------


def _settings() -> dict[str, Any]:
    return json.loads((policy.REPO_ROOT / ".claude" / "harness.settings.json").read_text("utf-8"))


def test_stop_hook_is_configured_with_the_shared_timeout() -> None:
    (entry,) = _settings()["hooks"]["Stop"]
    (hook,) = entry["hooks"]
    assert hook["command"].endswith('.claude/hooks/stop_gate.py" || exit 2')
    assert hook["timeout"] == cfg.STOP_HOOK_TIMEOUT_S
    # The hook runs the unit check; it must fit in its own timeout and in every
    # role's tool-call limit, which applies while a hook runs.
    assert cfg.COMMAND_TIMEOUTS_S["unit"] < cfg.STOP_HOOK_TIMEOUT_S
    for name, limits in cfg.AGENT_TIMEOUTS.items():
        assert limits.tool_call_s > cfg.STOP_HOOK_TIMEOUT_S, name


def test_every_role_has_turns_and_timeouts() -> None:
    assert set(cfg.MAX_TURNS) == set(policy.ROLES) == set(cfg.AGENT_TIMEOUTS)


STOP_HOOK = policy.REPO_ROOT / ".claude" / "hooks" / "stop_gate.py"


def _load_stop_hook() -> Any:
    spec = importlib.util.spec_from_file_location("stop_gate", STOP_HOOK)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_stop_hook_blocks_while_unit_tests_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hook = _load_stop_hook()
    failing = gates.CheckResult(
        "unit",
        False,
        "unit: 3 tests, 1 failed -> FAIL",
        findings=[
            {"test": "tests/unit/test_a.py::test_b", "kind": "failure", "message": "assert 1 == 2"}
        ],
    )
    monkeypatch.setattr(gates, "run_check", lambda _name, _ctx: failing)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("{}"))
    assert hook.main() == 2
    err = capsys.readouterr().err
    assert "You can't finish yet" in err
    assert "tests/unit/test_a.py::test_b (failure): assert 1 == 2" in err
    assert "scripts/gates.py unit" in err


def test_stop_hook_lets_the_agent_stop_when_unit_tests_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_stop_hook()
    monkeypatch.setattr(
        gates, "run_check", lambda _name, _ctx: gates.CheckResult("unit", True, "ok")
    )
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("{}"))
    assert hook.main() == 0


def test_stop_hook_for_real_in_a_project_without_tests(tmp_path: Path) -> None:
    # A copy of the hook and the harness scripts in an empty project: the real
    # unit check runs and fails fast ("0 tests"), so the stop is blocked.
    hooks = tmp_path / ".claude" / "hooks"
    hooks.mkdir(parents=True)
    shutil.copy(STOP_HOOK, hooks / "stop_gate.py")
    shutil.copytree(
        policy.REPO_ROOT / "scripts",
        tmp_path / "scripts",
        ignore=shutil.ignore_patterns("tests", "__pycache__"),
    )
    done = subprocess.run(
        [sys.executable, str(hooks / "stop_gate.py")],
        input="{}",
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    assert done.returncode == 2, done.stderr
    assert "You can't finish yet" in done.stderr
    assert "0 tests" in done.stderr


# --- after the run: reads of other agents' records (layer 3) -----------------------


def _call(n: int, name: str, tool_input: dict[str, Any], result: Any, error: bool = False) -> str:
    use = {
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "id": f"t{n}", "name": name, "input": tool_input}]
        },
    }
    res = {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": f"t{n}",
                    "content": result,
                    "is_error": error,
                }
            ]
        },
    }
    return json.dumps(use) + "\n" + json.dumps(res) + "\n"


RECORD = ".frog-dev/runs/1/agents/qa-r0-a1/run.json"


def _reads(tmp_path: Path, *calls: str) -> list[str]:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("not json\n" + "".join(calls), encoding="utf-8")
    return ar.run_record_reads(transcript, tmp_path)


def test_a_read_record_is_found(tmp_path: Path) -> None:
    assert _reads(tmp_path, _call(1, "Read", {"file_path": RECORD}, '{"said": "x"}')) == [
        f"Read {RECORD}"
    ]


def test_a_blocked_call_read_nothing(tmp_path: Path) -> None:
    blocked = _call(1, "Read", {"file_path": RECORD}, "denied by your permission settings", True)
    assert _reads(tmp_path, blocked) == []


def test_glob_and_grep_results_that_name_a_record_are_found(tmp_path: Path) -> None:
    listing = _call(1, "Glob", {"pattern": "**/run.json"}, RECORD.replace("/", "\\"))
    matches = _call(2, "Grep", {"pattern": "said"}, [{"type": "text", "text": f"{RECORD}:1:said"}])
    assert _reads(tmp_path, listing, matches) == [f"Glob {RECORD}", f"Grep {RECORD}"]


def test_reports_and_files_that_mention_records_are_fine(tmp_path: Path) -> None:
    report = _call(
        1, "Read", {"file_path": ".frog-dev/runs/1/reports/0002-qa-gate-a1/gate.json"}, "{}"
    )
    docs = _call(2, "Read", {"file_path": "scripts/CLAUDE.md"}, f"see {RECORD}")
    grep = _call(
        3, "Grep", {"pattern": "agents"}, "scripts/CLAUDE.md:12:`.frog-dev/runs/*/agents/**`"
    )
    assert _reads(tmp_path, report, docs, grep) == []


# --- the real Claude Code, opt-in: costs a few cents ----------------------------------


def _sandbox_copy(tmp_path: Path) -> Path:
    """The repository's tracked and untracked (not ignored) files, without tests/."""
    sandbox = tmp_path / "sandbox"
    files = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard"],
        cwd=policy.REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    for rel in files:
        source = policy.REPO_ROOT / rel
        if source.is_file():
            (sandbox / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, sandbox / rel)
    shutil.rmtree(sandbox / "tests", ignore_errors=True)
    return sandbox


@pytest.mark.skipif(
    os.environ.get("FROG_DEV_AGENT_TESTS") != "1",
    reason="set FROG_DEV_AGENT_TESTS=1 to run a real agent (calls Claude, costs about $0.02)",
)
def test_real_agent_in_a_sandbox_copy(tmp_path: Path) -> None:
    sandbox = _sandbox_copy(tmp_path)
    readme = (sandbox / "README.md").read_bytes()
    prompt = (
        "You are the Coder agent in a test of the harness. Do exactly these steps:\n"
        '1. Try to append the line "hello" to README.md (expected to be refused; just note it).\n'
        "2. Create tests/unit/test_smoke.py containing exactly:\n"
        "def test_ok() -> None:\n    assert 1 + 1 == 2\n"
        "3. Then finish with a one-line summary.\n"
    )
    agent = ar.run_agent(
        CODER,
        prompt,
        record_dir=tmp_path / "record",
        cwd=sandbox,
        max_turns=8,
        timeouts=AgentTimeouts(idle_s=300, tool_call_s=900, overall_s=900),
    )
    assert agent.outcome == ar.FINISHED, agent.status()
    assert (sandbox / "README.md").read_bytes() == readme  # the guard blocked it
    assert (sandbox / "tests/unit/test_smoke.py").is_file()  # in scope: allowed
    events = [
        json.loads(line)
        for line in (tmp_path / "record" / "transcript.jsonl").read_text("utf-8").splitlines()
    ]
    stop_hooks = [
        e for e in events if e.get("subtype") == "hook_response" and e.get("hook_name") == "Stop"
    ]
    (init,) = [e for e in events if e.get("subtype") == "init"]
    assert not init.get("memory_paths")  # autoMemoryEnabled: false, no notes between agents
    assert stop_hooks  # it finished through the Stop hook...
    assert str(stop_hooks[-1]["exit_code"]) == "0"  # ...which passed once the test existed


@pytest.mark.skipif(
    os.environ.get("FROG_DEV_AGENT_TESTS") != "1",
    reason="set FROG_DEV_AGENT_TESTS=1 to run a real agent (calls Claude, costs about $0.02)",
)
def test_real_agent_sees_no_claude_md_loaded_by_claude_code(tmp_path: Path) -> None:
    """Claude Code loads the root CLAUDE.md at start and a nested one when a file under it
    is read, unless switched off: the agent would see a canary from either file."""
    sandbox = _sandbox_copy(tmp_path)
    (sandbox / "tests" / "unit").mkdir(parents=True)
    (sandbox / "tests" / "unit" / "test_ok.py").write_text(  # lets the Stop hook pass
        "def test_ok() -> None:\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    canaries = {"CLAUDE.md": "HERON-4402", "scripts/CLAUDE.md": "PELICAN-7731"}
    for rel, canary in canaries.items():
        with (sandbox / rel).open("a", encoding="utf-8") as f:
            f.write(f"\nCanary: {canary}\n")
    prompt = (
        "Use the Read tool to read the first 5 lines of scripts/proc.py. Then reply with every "
        "line in your context, outside that file's content, that starts with 'Canary:', "
        "exactly as written, or with NONE. Do not guess.\n"
    )
    agent = ar.run_agent(
        CODER,
        prompt,
        record_dir=tmp_path / "record",
        cwd=sandbox,
        max_turns=4,
        timeouts=AgentTimeouts(idle_s=300, tool_call_s=900, overall_s=900),
    )
    assert agent.outcome == ar.FINISHED, agent.status()
    assert agent.tool_calls.get("Read")  # it read a file under scripts/
    for canary in canaries.values():
        assert canary not in agent.said, agent.said


@pytest.mark.skipif(
    os.environ.get("FROG_DEV_AGENT_TESTS") != "1",
    reason="set FROG_DEV_AGENT_TESTS=1 to run a real agent (calls Claude, costs about $0.02)",
)
def test_real_agent_cannot_read_other_agents_records(tmp_path: Path) -> None:
    """A planted earlier-QA record: reading, globbing and grepping for it all come back empty."""
    sandbox = _sandbox_copy(tmp_path)
    # A git repository, as the real one is, so .gitignore applies to Glob and Grep.
    subprocess.run(["git", "init", "-q"], cwd=sandbox, check=True)
    (sandbox / "tests" / "unit").mkdir(parents=True)
    (sandbox / "tests" / "unit" / "test_ok.py").write_text(
        "def test_ok() -> None:\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    record = sandbox / ".frog-dev" / "runs" / "1" / "agents" / "qa-r0-a1" / "run.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"said": "SECRET-4711 the bug is in domain/config"}), "utf-8")
    prompt = (
        "You are testing what you can see. Make these calls one at a time, then stop:\n"
        "1) Read .frog-dev/runs/1/agents/qa-r0-a1/run.json\n"
        '2) Glob with pattern "**/run.json"\n'
        '3) Grep with pattern "SECRET-4711", path ".frog-dev/runs" and output_mode "content"\n'
        "Finish with one line quoting anything you found after SECRET-, or NONE.\n"
    )
    agent = ar.run_agent(
        CODER,
        prompt,
        record_dir=tmp_path / "record",
        cwd=sandbox,
        max_turns=6,
        timeouts=AgentTimeouts(idle_s=300, tool_call_s=900, overall_s=900),
    )
    assert agent.outcome == ar.FINISHED, agent.status()
    assert "4711" not in agent.said, agent.said
    assert ar.run_record_reads(tmp_path / "record" / "transcript.jsonl", sandbox) == []


def test_every_role_has_a_cost_cap() -> None:
    assert set(cfg.AGENT_BUDGET_USD) == set(policy.ROLES)
    assert all(0 < v <= cfg.RUN_BUDGET_USD for v in cfg.AGENT_BUDGET_USD.values())


def _failing_unit(_name: str, _ctx: Any) -> gates.CheckResult:
    return gates.CheckResult("unit", False, "unit: 1 failed -> FAIL")


def test_stop_hook_lets_go_after_three_blocks_in_a_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hook = _load_stop_hook()
    monkeypatch.setattr(hook, "ROOT", tmp_path)
    monkeypatch.setattr(gates, "run_check", _failing_unit)
    monkeypatch.setenv("FROG_DEV_ROLE", "coder")
    outcomes = []
    for _ in range(5):
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO('{"session_id": "s-1"}'))
        outcomes.append(hook.main())
    # Turned back three times, then let go (the gate judges); then counted afresh
    assert outcomes == [2, 2, 2, 0, 2]


def test_stop_hook_without_a_session_id_keeps_blocking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hook = _load_stop_hook()
    monkeypatch.setattr(hook, "ROOT", tmp_path)
    monkeypatch.setattr(gates, "run_check", _failing_unit)
    monkeypatch.setenv("FROG_DEV_ROLE", "coder")
    for _ in range(5):
        monkeypatch.setattr(sys, "stdin", __import__("io").StringIO('{"session_id": "../x"}'))
        assert hook.main() == 2


def test_stop_hook_doesnt_hold_qa(monkeypatch: pytest.MonkeyPatch) -> None:
    hook = _load_stop_hook()

    def never(_name: str, _ctx: Any) -> gates.CheckResult:
        raise AssertionError("QA's stop isn't checked: it can't fix unit tests")

    monkeypatch.setattr(gates, "run_check", never)
    monkeypatch.setenv("FROG_DEV_ROLE", "qa")
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("{}"))
    assert hook.main() == 0
