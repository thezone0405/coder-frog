"""Run one external command for the harness (CLAUDE.md §3.4, §3.6).

* Arguments as a list, never through a shell.
* An explicit environment: a short allow-list of host variables plus pinned
  values (hash seed, time zone, locale). Nothing else is inherited.
* Output streamed line by line to a callback (live display) and captured in
  full (the record).
* A timeout that kills the whole process tree and is reported, not raised.

Standard library only. Threads are fine here: this is harness tooling, not
the coder-frog core.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

IS_WINDOWS = os.name == "nt"

# Host variables a command may see. Everything else is dropped.
PASSTHROUGH_ENV = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
)

PINNED_ENV = {
    "PYTHONHASHSEED": "0",
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "TZ": "UTC",
    "LC_ALL": "C.UTF-8",
    "LANG": "C.UTF-8",
    "NO_COLOR": "1",
}


def venv_bin() -> Path:
    """Folder holding this interpreter and its console scripts."""
    return Path(sys.executable).parent


def venv_tool(name: str) -> str:
    """Path to a console script installed next to this interpreter."""
    return str(venv_bin() / (f"{name}.exe" if IS_WINDOWS else name))


def command_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: os.environ[k] for k in PASSTHROUGH_ENV if k in os.environ}
    env["PATH"] = os.pathsep.join([str(venv_bin()), env.get("PATH", "")])
    env.update(PINNED_ENV)
    if extra:
        env.update(extra)
    return env


@dataclass(frozen=True)
class CommandRun:
    argv: list[str]
    cwd: str
    exit_code: int | None  # None when it timed out or couldn't start
    timed_out: bool
    duration_s: float
    output: str  # stdout and stderr, interleaved as produced
    error: str = ""  # why it couldn't start, if it couldn't

    @property
    def display(self) -> str:
        return shlex.join(self.argv)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def outcome(self) -> str:
        """How it ended, without timings: what agent inputs and gate summaries record,
        so the same results give the same text (status() adds the duration)."""
        if self.error:
            return f"could not start: {self.error}"
        if self.timed_out:
            return "TIMED OUT"
        return f"exit {self.exit_code}"

    def status(self) -> str:
        if self.error:
            return f"could not start: {self.error}"
        if self.timed_out:
            return f"TIMED OUT after {self.duration_s:.1f}s"
        return f"exit {self.exit_code} in {self.duration_s:.1f}s"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


LineSink = Callable[[str], None]


def kill_tree(proc: subprocess.Popen[str]) -> None:
    """Kill the process and everything it started."""
    if sys.platform == "win32":  # sys.platform so mypy knows which branch applies
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.kill()


def run(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout_s: float,
    env: Mapping[str, str] | None = None,
    on_line: LineSink | None = None,
) -> CommandRun:
    """Run `argv` in `cwd`; never raises for command failures or timeouts."""
    argv = [str(a) for a in argv]
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=dict(env) if env is not None else command_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=not IS_WINDOWS,
        )
    except OSError as exc:
        return CommandRun(argv, str(cwd), None, False, 0.0, "", f"{type(exc).__name__}: {exc}")

    lines: list[str] = []

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line)
            if on_line is not None:
                on_line(line.rstrip("\r\n"))

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc)
        proc.wait()
    except BaseException:
        kill_tree(proc)  # interrupted (Ctrl+C): never leave the command running
        raise
    reader.join(timeout=10)
    return CommandRun(
        argv=argv,
        cwd=str(cwd),
        exit_code=None if timed_out else proc.returncode,
        timed_out=timed_out,
        duration_s=round(time.monotonic() - started, 3),
        output="".join(lines),
    )
