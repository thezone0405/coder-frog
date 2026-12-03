import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import proc


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_captures_and_streams_output(tmp_path: Path) -> None:
    seen: list[str] = []
    result = proc.run(
        py("print('one'); import sys; print('two', file=sys.stderr); raise SystemExit(3)"),
        cwd=tmp_path,
        timeout_s=30,
        on_line=seen.append,
    )
    assert result.exit_code == 3
    assert not result.timed_out
    assert sorted(seen) == ["one", "two"]
    assert "one" in result.output
    assert "two" in result.output
    assert result.status().startswith("exit 3")


def test_environment_is_explicit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROG_TEST_SECRET", "leak")
    monkeypatch.setenv("PYTHONHASHSEED", "random")
    code = (
        "import os; print(os.environ.get('FROG_TEST_SECRET'), "
        "os.environ['PYTHONHASHSEED'], os.environ['TZ'], os.getcwd(), sep='|')"
    )
    result = proc.run(py(code), cwd=tmp_path, timeout_s=30)
    secret, seed, tz, cwd = result.output.strip().split("|")
    assert secret == "None"
    assert seed == "0"
    assert tz == "UTC"
    assert Path(cwd).resolve() == tmp_path.resolve()


def test_extra_env_is_added(tmp_path: Path) -> None:
    env = proc.command_env({"FROG_EXTRA": "yes"})
    result = proc.run(
        py("import os; print(os.environ['FROG_EXTRA'])"), cwd=tmp_path, timeout_s=30, env=env
    )
    assert result.output.strip() == "yes"


def test_missing_executable_is_reported_not_raised(tmp_path: Path) -> None:
    result = proc.run(["definitely-not-a-real-tool-xyz"], cwd=tmp_path, timeout_s=5)
    assert result.exit_code is None
    assert result.error
    assert "could not start" in result.status()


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


def test_timeout_kills_the_whole_tree(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    code = (
        "import subprocess, sys, time; "
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
        f"open(r'{pid_file}', 'w').write(str(c.pid)); print('started', flush=True); time.sleep(120)"
    )
    started = time.monotonic()
    result = proc.run(py(code), cwd=tmp_path, timeout_s=3)
    assert result.timed_out
    assert result.exit_code is None
    assert time.monotonic() - started < 30
    assert "started" in result.output
    child = int(pid_file.read_text())
    deadline = time.monotonic() + 10
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not _alive(child)
