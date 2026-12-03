"""A scripted stand-in for `claude -p`, for agent_runner tests.

    python fake_claude.py <scenario.json> <claude arguments...>

It reads the prompt from stdin, writes what it received (arguments, stdin,
environment) to <scenario>.received.json, then plays the scenario's steps:

    {"emit": {...}}        print one stream-json event
    {"raw": "text"}        print a raw line
    {"stderr": "text"}     write to stderr
    {"sleep": seconds}
    {"spawn_child": path}  start a sleeping child process, write its pid to path
    {"exit": code}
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
    scenario.with_suffix(".received.json").write_text(json.dumps(received), encoding="utf-8")
    for step in json.loads(scenario.read_text(encoding="utf-8")):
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
        elif "exit" in step:
            return int(step["exit"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
