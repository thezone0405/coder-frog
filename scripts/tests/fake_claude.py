"""A scripted stand-in for `claude -p`, for agent_runner tests.

    python fake_claude.py <scenario.json> <claude arguments...>

It reads the prompt from stdin, writes what it received (arguments, stdin,
environment) to <scenario>.received.json, then plays the scenario's steps:

    {"emit": {...}}        print one stream-json event
    {"raw": "text"}        print a raw line
    {"stderr": "text"}     write to stderr
    {"sleep": seconds}
    {"spawn_child": path}  start a sleeping child process, write its pid to path
    {"write": [path, text]}  write a file (relative to the working directory)
    {"delete": path}
    {"exit": code}

The scenario is either a list of steps, or {"runs": {role: [steps, steps, ...]}}:
one list per agent run of that role (FROG_DEV_ROLE), played in order, so a
harness test can script every attempt. Received inputs are kept per run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def main() -> int:
    scenario = Path(sys.argv[1])
    prompt = sys.stdin.read()
    received = {"argv": sys.argv[2:], "stdin": prompt, "env": dict(os.environ)}
    script = json.loads(scenario.read_text(encoding="utf-8"))
    received_file = scenario.with_suffix(".received.json")
    if isinstance(script, dict):
        role = os.environ.get("FROG_DEV_ROLE", "")
        counter = scenario.with_suffix(f".{role}.count")
        index = int(counter.read_text()) if counter.exists() else 0
        counter.write_text(str(index + 1))
        steps = script["runs"][role][index]
        received_file = scenario.with_suffix(f".{role}.{index + 1}.received.json")
    else:
        steps = script
    received_file.write_text(json.dumps(received), encoding="utf-8")
    for step in steps:
        if "emit" in step:
            print(json.dumps(step["emit"]), flush=True)
        elif "raw" in step:
            print(step["raw"], flush=True)
        elif "stderr" in step:
            print(step["stderr"], file=sys.stderr, flush=True)
        elif "sleep" in step:
            time.sleep(step["sleep"])
        elif "spawn_child" in step:
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
            Path(step["spawn_child"]).write_text(str(child.pid), encoding="utf-8")
        elif "write" in step:
            path, text = step["write"]
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(text, encoding="utf-8", newline="\n")
        elif "delete" in step:
            Path(step["delete"]).unlink(missing_ok=True)
        elif "exit" in step:
            return int(step["exit"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
