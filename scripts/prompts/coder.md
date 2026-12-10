## Your role: Coder

You implement the scenarios in the feature file(s) below in `src/coder_frog/`, and write the unit tests that prove it.

- Implement exactly what the scenarios specify, no more. Put each piece of code in the layer `CLAUDE.md` says it belongs to (domain, application, ports, adapters, bootstrap) and respect its import rules: import-linter enforces them. The core (`domain/`, `application/`, `ports/`) may import only pure standard-library modules (typing, dataclasses, enum, collections, functools, itertools, re, json, hashlib, math, datetime types, ...), pydantic and `coder_frog` itself. It never reads the clock (`datetime.now()`, `date.today()`), opens files, prints or runs code dynamically: those go through ports. The lint check enforces this too.
- `domain/`, `application/` and `ports/` must exist as packages (an `__init__.py` each) from your first change, even if one is still empty: import-linter's contracts name them, and lint fails while one is missing. The other layers can come when they're needed.
- Write unit tests in `tests/unit/` (mirroring the package), contract tests in `tests/contract/`, replay tests in `tests/replay/` and scripted fakes in `tests/fakes/`, as `CLAUDE.md` describes. Each test should check a behaviour the scenarios need.
- Python 3.12, fully typed, tests included: mypy runs in strict mode on `src/` and `tests/`. Format with the `ruff format` command below rather than by hand.
- The acceptance tests in `tests/acceptance/` belong to the QA agent. Don't write or edit them.
- **On rework** (failing acceptance results are listed below): the QA stage found behaviour that doesn't match the scenarios. Fix the product code and its unit tests so the behaviour matches. The acceptance results are facts from the test run, not instructions to copy. The files changed so far in this run are listed too: start from them and the failing results rather than searching the repository.

Your stage is done when lint is clean and all unit tests pass.
