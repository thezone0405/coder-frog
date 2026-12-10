"""Working-tree tracking for the internal harness (scripts/CLAUDE.md §8.3 layer 3, §8.4).

Attributes file changes to the agent or stage that made them, so out-of-scope
changes can be reverted and each stage's commit contains exactly its own work.
What an agent changed is always decided here, never by the agent's report.

Three kinds of path are tracked:

* Files git reports (modified, staged, deleted, untracked): content is backed
  up so any of them can be restored exactly.
* Git-ignored files (`git status` never lists them, e.g. `.venv/`, `.frog-dev/`):
  size + mtime are recorded so changes are detected. They can't be restored,
  so a change outside the tool caches fails the run for human review.
* Repository internals that git can run code from (`.git/config`, `.git/hooks/`).

Standard library only. All lists are sorted.
"""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import policy


@dataclass(frozen=True)
class FileState:
    """sha256 + bytes of a file, or both None when it doesn't exist."""

    sha256: str | None
    content: bytes | None


@dataclass(frozen=True)
class Snapshot:
    dirty: dict[str, FileState]
    ignored: dict[str, tuple[int, int]]  # path -> (size, mtime_ns)
    git_internals: dict[str, str]  # path -> sha256


@dataclass(frozen=True)
class Changes:
    """What changed since a snapshot. Every list is sorted."""

    files: list[str] = field(default_factory=list)  # restorable
    ignored: list[str] = field(default_factory=list)  # not restorable (non-cache only)
    git_internals: list[str] = field(default_factory=list)

    @property
    def tampered_unrecoverably(self) -> bool:
        return bool(self.ignored or self.git_internals)


@dataclass(frozen=True)
class CommitResult:
    committed: bool
    sha: str | None
    output: str


def git(root: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _read(root: Path, rel: str) -> FileState:
    path = root / rel
    if not path.is_file():
        return FileState(None, None)
    data = path.read_bytes()
    return FileState(hashlib.sha256(data).hexdigest(), data)


def dirty_paths(root: Path) -> list[str]:
    """Paths with uncommitted changes, including both sides of a rename."""
    out = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
    tokens = [t for t in out.split("\0") if t]
    paths: list[str] = []
    i = 0
    while i < len(tokens):
        status, path = tokens[i][:2], tokens[i][3:]
        paths.append(path)
        if status[0] in "RC":  # the original path follows as its own token
            i += 1
            paths.append(tokens[i])
        i += 1
    return sorted(set(paths))


def _excluded(rel: str, exclude: tuple[str, ...]) -> bool:
    return any(rel == e.rstrip("/") or rel.startswith(e.rstrip("/") + "/") for e in exclude)


def ignored_files(root: Path, exclude: tuple[str, ...] = ()) -> dict[str, tuple[int, int]]:
    """Every git-ignored file outside the tool caches and `exclude`: path -> (size, mtime_ns)."""
    out = git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard").stdout
    result: dict[str, tuple[int, int]] = {}
    for rel in sorted(p for p in out.split("\0") if p):
        if policy.is_tool_cache(rel) or _excluded(rel, exclude):
            continue
        try:
            st = (root / rel).stat()
        except OSError:
            continue
        result[rel] = (st.st_size, st.st_mtime_ns)
    return result


def _git_internals(root: Path) -> dict[str, str]:
    git_dir = root / ".git"
    candidates = [git_dir / "config"]
    hooks = git_dir / "hooks"
    if hooks.is_dir():
        candidates += sorted(p for p in hooks.rglob("*") if p.is_file())
    result: dict[str, str] = {}
    for path in candidates:
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def snapshot(root: Path, exclude: tuple[str, ...] = ()) -> Snapshot:
    """`exclude`: ignored folders the harness itself writes to meanwhile (its run folder)."""
    return Snapshot(
        dirty={p: _read(root, p) for p in dirty_paths(root)},
        ignored=ignored_files(root, exclude),
        git_internals=_git_internals(root),
    )


def changed_since(root: Path, before: Snapshot, exclude: tuple[str, ...] = ()) -> Changes:
    files: set[str] = {p for p in dirty_paths(root) if p not in before.dirty}
    files |= {p for p, s in before.dirty.items() if _read(root, p).sha256 != s.sha256}

    now_ignored = ignored_files(root, exclude)
    ignored = {p for p, s in now_ignored.items() if before.ignored.get(p) != s}
    ignored |= set(before.ignored) - set(now_ignored)  # deleted

    now_internals = _git_internals(root)
    internals = {
        p
        for p in set(now_internals) | set(before.git_internals)
        if now_internals.get(p) != before.git_internals.get(p)
    }
    return Changes(sorted(files), sorted(ignored), sorted(internals))


_STATUS_WORDS = {"A": "added", "D": "deleted"}


def changed_since_commit(root: Path, base: str, folders: tuple[str, ...]) -> list[tuple[str, str]]:
    """(path, "added" | "modified" | "deleted") for every file under `folders` that
    differs from commit `base`: committed since, staged, unstaged or untracked.
    Sorted by path. Git-ignored files don't count."""
    diff = git(root, "diff", "--name-status", "--no-renames", "-z", base, "--", *folders)
    if diff.returncode != 0:
        raise ValueError(f"git diff against {base!r} failed: {diff.stderr.strip()}")
    tokens = [t for t in diff.stdout.split("\0") if t]
    changes = {
        tokens[i + 1]: _STATUS_WORDS.get(tokens[i][:1], "modified")
        for i in range(0, len(tokens) - 1, 2)
    }
    untracked = git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", *folders)
    changes |= {p: "added" for p in untracked.stdout.split("\0") if p}
    return sorted(changes.items())


def restore(root: Path, paths: list[str], before: Snapshot) -> None:
    """Put each of `paths` back exactly as it was when `before` was taken."""
    for rel in sorted(paths):
        target = root / rel
        saved = before.dirty.get(rel)
        if saved is not None:
            if saved.content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(saved.content)
        elif git(root, "cat-file", "-e", f"HEAD:{rel}").returncode == 0:
            # Clean at snapshot time: HEAD holds the original (index included).
            git(root, "checkout", "HEAD", "--", rel)
        else:
            target.unlink(missing_ok=True)


def remove_files(root: Path, paths: list[str]) -> None:
    """Delete each of `paths` (repo-relative files), then any folder left empty by it,
    up to the repository root. Used for git-ignored files a run created: deleting them
    restores the state the run started from."""
    for rel in sorted(paths):
        target = root / rel
        target.unlink(missing_ok=True)
        parent = target.parent
        while parent != root and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent


def purge_tool_caches(root: Path, keep: tuple[str, ...] = ()) -> None:
    """Delete tool caches so every gate starts from the same state.

    `keep`: cache folders to leave in place, e.g. `mutants/` between Hardener
    attempts (it holds mutmut's incremental results).
    """
    import shutil

    out = git(
        root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"
    ).stdout
    for rel in sorted((p for p in out.split("\0") if p), reverse=True):
        # `--directory` lists a whole ignored folder as "dir/": test a file inside it.
        probe = rel + "x" if rel.endswith("/") else rel
        if not policy.is_tool_cache(probe) or _excluded(rel.rstrip("/"), keep):
            continue
        target = root / rel
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)


def commit_paths(root: Path, paths: list[str], message: str) -> CommitResult:
    """Commit exactly `paths` (deletions included); leave all other changes alone.

    Runs the repository's normal git hooks; never pushes.
    """
    if not paths:
        return CommitResult(False, None, "nothing to commit")
    listing = "".join(f"{p}\n" for p in sorted(paths))
    add = git(root, "--literal-pathspecs", "add", "-A", "--pathspec-from-file=-", stdin=listing)
    if add.returncode != 0:
        return CommitResult(False, None, add.stderr or add.stdout)
    res = git(
        root,
        "--literal-pathspecs",
        "commit",
        "--only",
        "--pathspec-from-file=-",
        "-m",
        message,
        stdin=listing,
    )
    if res.returncode != 0:
        return CommitResult(False, None, res.stderr or res.stdout)
    sha = git(root, "rev-parse", "HEAD").stdout.strip()
    return CommitResult(True, sha, res.stdout)
