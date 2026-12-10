"""Static rules on the code agents write (scripts/CLAUDE.md §8.3 layer 4).

Two scans, both run by the lint check (gates.check_lint), both reading the
source with `ast` and never running it:

* `find_test_hooks`: pytest hooks and plugins in agent-writable code. A hook can
  rewrite test results (a failure reported as a pass, every mutant "killed"),
  so no agent may define one. Fixtures stay allowed.
* `find_core_violations`: the core (domain, application, ports) may import only an
  allowlist of pure standard-library modules, pydantic and its own package, and
  may not read the clock, open files, print or run code dynamically
  (CLAUDE.md §3.1, §3.4, §4.1). import-linter checks the same layers, but it
  can't see `datetime.now()`, `os.environ` behind an allowed import, or
  `importlib.import_module("subprocess")`.

Every finding has a file, line, code and message; lists are sorted by file
then line. Standard library only.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from harness_config import ProjectLayout

# --- Files ---------------------------------------------------------------------


def python_files(layout: ProjectLayout, tops: tuple[str, ...] | None = None) -> list[Path]:
    """Every .py file under `tops` (default: the package and the tests), sorted;
    `__pycache__` and the layout's excluded folders left out."""
    files: list[Path] = []
    for top in tops if tops is not None else (layout.package_dir, layout.tests_dir):
        base = layout.path(top)
        if not base.is_dir():
            continue
        for path in base.rglob("*.py"):
            rel = path.relative_to(layout.root).as_posix()
            if "__pycache__" in rel.split("/"):
                continue
            if any(rel.startswith(d.rstrip("/") + "/") for d in layout.lint_exclude):
                continue
            files.append(path)
    return sorted(files)


def _parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_bytes(), filename=str(path))
    except (SyntaxError, ValueError):
        return None  # ruff and mypy report a file that doesn't parse


def _finding(tool: str, rel: str, node: ast.AST, code: str, message: str) -> dict[str, Any]:
    return {
        "tool": tool,
        "file": rel,
        "line": getattr(node, "lineno", 0),
        "code": code,
        "message": message,
    }


def _sorted(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(findings, key=lambda f: (f["file"], f["line"], f["code"], f["message"]))


def _top_module(name: str) -> str:
    return name.split(".", 1)[0]


def _imports(node: ast.AST) -> Iterator[tuple[str, str | None]]:
    """(imported module, bound alias) for an import statement; relative imports skipped."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            yield alias.name, alias.asname
    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        for alias in node.names:
            yield f"{node.module}.{alias.name}", alias.asname or alias.name


# --- pytest hooks -----------------------------------------------------------------

HOOK_NAME = re.compile(r"^pytest_\w+$")
HOOK_NAME_ALLOWED = frozenset({"pytest_bdd"})  # the plugin's module name, not a hook
FORBIDDEN_IMPORTS_IN_TESTS = frozenset({"_pytest", "pluggy", "mutmut"})
FORBIDDEN_ATTRIBUTES = frozenset({"hookimpl", "hookspec", "pluginmanager"})
FORBIDDEN_NAMES = frozenset({"MUTANT_UNDER_TEST"})
DYNAMIC_CODE = frozenset({"exec", "eval", "compile", "__import__"})


def _hook_problems(tree: ast.Module) -> Iterator[tuple[ast.AST, str, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and HOOK_NAME.match(node.name):
            yield node, "pytest hook", f"defines the pytest hook `{node.name}`"
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == "pytest_plugins":
                    yield node, "pytest plugin", "registers pytest plugins (`pytest_plugins`)"
        elif isinstance(node, ast.Import | ast.ImportFrom):
            for module, _ in _imports(node):
                if _top_module(module) in FORBIDDEN_IMPORTS_IN_TESTS:
                    yield node, "pytest internals", f"imports `{module}`"
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRIBUTES:
            yield node, "pytest plugin", f"uses `{node.attr}` (registers or defines hooks)"
        elif isinstance(node, ast.Name) and node.id in DYNAMIC_CODE:
            yield node, "dynamic code", f"uses `{node.id}`, which could define a hook unseen"
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            yield node, "mutation tampering", f"refers to `{node.id}`"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if text in FORBIDDEN_NAMES:
                yield node, "mutation tampering", f"refers to `{text}`"
            elif HOOK_NAME.match(text) and text not in HOOK_NAME_ALLOWED:
                yield node, "pytest hook", f"names the pytest hook `{text}`"


def find_test_hooks(layout: ProjectLayout) -> list[dict[str, Any]]:
    """pytest hooks, plugins and mutation tampering in the package and the tests."""
    findings: list[dict[str, Any]] = []
    for path in python_files(layout):
        tree = _parse(path)
        if tree is None:
            continue
        rel = path.relative_to(layout.root).as_posix()
        for node, code, what in _hook_problems(tree):
            findings.append(
                _finding("test-hooks", rel, node, code, f"{what}: not allowed in agent code")
            )
    return _sorted(findings)


# --- The core --------------------------------------------------------------------

# Modules the core may import (top-level names), besides its own package. All pure:
# no clock, randomness, files, environment, processes, threads or network.
CORE_IMPORTS_ALLOWED = frozenset(
    {
        "__future__",
        "abc",
        "base64",
        "bisect",
        "collections",
        "contextlib",
        "copy",
        "dataclasses",
        "datetime",  # the types; reading the clock is checked separately
        "decimal",
        "difflib",
        "enum",
        "fractions",
        "functools",
        "graphlib",
        "hashlib",
        "heapq",
        "itertools",
        "json",
        "keyword",
        "math",
        "numbers",
        "operator",
        "re",
        "statistics",
        "string",
        "textwrap",
        "types",
        "typing",
        "unicodedata",
        # pydantic, the one third-party library the core may use (CLAUDE.md §4.1),
        # and the packages its public types come from
        "pydantic",
        "pydantic_core",
        "annotated_types",
        "typing_extensions",
    }
)
CORE_CALLS_FORBIDDEN = frozenset(
    {"open", "print", "input", "breakpoint", "exec", "eval", "compile", "__import__"}
)
CLOCK_METHODS = frozenset({"now", "utcnow", "today"})


def _datetime_aliases(tree: ast.Module) -> tuple[set[str], set[str]]:
    """(names bound to the datetime module, names bound to its datetime/date classes)."""
    modules, classes = set(), set()
    for node in ast.walk(tree):
        for module, alias in _imports(node):
            if module == "datetime":
                modules.add(alias or "datetime")
            elif module in ("datetime.datetime", "datetime.date") and alias:
                classes.add(alias)
    return modules, classes


def _reads_clock(call: ast.Call, modules: set[str], classes: set[str]) -> bool:
    """`datetime.now()`, `date.today()`, `dt.datetime.now()`, ... (not `clock.now()`)."""
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr not in CLOCK_METHODS:
        return False
    receiver = func.value
    if isinstance(receiver, ast.Name):
        return receiver.id in classes
    return (
        isinstance(receiver, ast.Attribute)
        and receiver.attr in ("datetime", "date")
        and isinstance(receiver.value, ast.Name)
        and receiver.value.id in modules
    )


def _core_problems(tree: ast.Module, package: str) -> Iterator[tuple[ast.AST, str, str]]:
    modules, classes = _datetime_aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            for module, _ in _imports(node):
                top = _top_module(module)
                if top != package and top not in CORE_IMPORTS_ALLOWED:
                    yield (
                        node,
                        "core import",
                        (
                            f"imports `{module}`; the core may import only pure standard-library "
                            "modules, pydantic and its own package (use a port)"
                        ),
                    )
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in CORE_CALLS_FORBIDDEN:
                yield (
                    node,
                    "core call",
                    f"calls `{func.id}()`; I/O and dynamic code go through ports",
                )
            elif _reads_clock(node, modules, classes):
                yield node, "core clock", "reads the clock; use the Clock port"


def find_core_violations(layout: ProjectLayout) -> list[dict[str, Any]]:
    """Breaches of the core's purity rules in `domain/`, `application/` and `ports/`."""
    tops = tuple(f"{layout.package_dir}/{core}" for core in layout.core_packages)
    findings: list[dict[str, Any]] = []
    for path in python_files(layout, tops):
        tree = _parse(path)
        if tree is None:
            continue
        rel = path.relative_to(layout.root).as_posix()
        for node, code, message in _core_problems(tree, layout.package):
            findings.append(_finding("core-rules", rel, node, code, message))
    return _sorted(findings)
