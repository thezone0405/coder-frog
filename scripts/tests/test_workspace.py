"""workspace.py against a throwaway git repository."""

from pathlib import Path

import pytest

import workspace


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    empty = tmp_path / "empty.gitconfig"
    empty.write_text("")
    for key, value in {
        "GIT_CONFIG_GLOBAL": str(empty),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }.items():
        monkeypatch.setenv(key, value)

    root = tmp_path / "repo"
    root.mkdir()
    workspace.git(root, "init", "-q", "-b", "main")
    (root / ".gitignore").write_text("env/\n__pycache__/\n.pytest_cache/\n")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("a = 1\n")
    (root / "src" / "b.py").write_text("b = 1\n")
    (root / "env").mkdir()
    (root / "env" / "lib.py").write_text("lib\n")
    workspace.git(root, "add", "-A")
    workspace.git(root, "commit", "-q", "-m", "init")
    return root


def head_files(root: Path) -> list[str]:
    return workspace.git(root, "ls-tree", "-r", "--name-only", "HEAD").stdout.split()


def test_clean_tree_has_no_changes(repo: Path) -> None:
    snap = workspace.snapshot(repo)
    assert workspace.changed_since(repo, snap) == workspace.Changes()


def test_detects_modified_added_and_deleted(repo: Path) -> None:
    snap = workspace.snapshot(repo)
    (repo / "src" / "a.py").write_text("a = 2\n")
    (repo / "src" / "b.py").unlink()
    (repo / "src" / "new.py").write_text("new\n")
    assert workspace.changed_since(repo, snap).files == ["src/a.py", "src/b.py", "src/new.py"]


def test_changed_since_commit_lists_committed_and_uncommitted_work(repo: Path) -> None:
    base = workspace.git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "src" / "c.py").write_text("c = 1\n")
    workspace.git(repo, "add", "-A")
    workspace.git(repo, "commit", "-q", "-m", "an earlier stage")
    (repo / "src" / "a.py").write_text("a = 2\n")  # not committed
    (repo / "src" / "b.py").unlink()
    (repo / "src" / "new.py").write_text("new\n")  # untracked
    (repo / "env" / "lib.py").write_text("ignored\n")
    (repo / "other.txt").write_text("outside the folders\n")
    assert workspace.changed_since_commit(repo, base, ("src",)) == [
        ("src/a.py", "modified"),
        ("src/b.py", "deleted"),
        ("src/c.py", "added"),
        ("src/new.py", "added"),
    ]


def test_changed_since_commit_needs_a_real_commit(repo: Path) -> None:
    with pytest.raises(ValueError, match="git diff"):
        workspace.changed_since_commit(repo, "0" * 40, ("src",))


def test_already_dirty_file_counts_only_if_changed_again(repo: Path) -> None:
    (repo / "src" / "a.py").write_text("human edit\n")
    snap = workspace.snapshot(repo)
    assert workspace.changed_since(repo, snap).files == []
    (repo / "src" / "a.py").write_text("agent edit\n")
    assert workspace.changed_since(repo, snap).files == ["src/a.py"]


def test_restore_puts_everything_back(repo: Path) -> None:
    (repo / "src" / "a.py").write_text("human edit\n")
    (repo / "notes.txt").write_text("human untracked\n")
    snap = workspace.snapshot(repo)

    (repo / "src" / "a.py").write_text("agent\n")
    (repo / "src" / "b.py").write_text("agent\n")
    (repo / "notes.txt").unlink()
    (repo / "src" / "agent_new.py").write_text("agent\n")

    changes = workspace.changed_since(repo, snap)
    workspace.restore(repo, changes.files, snap)

    assert (repo / "src" / "a.py").read_text() == "human edit\n"
    assert (repo / "src" / "b.py").read_text() == "b = 1\n"
    assert (repo / "notes.txt").read_text() == "human untracked\n"
    assert not (repo / "src" / "agent_new.py").exists()
    assert workspace.changed_since(repo, snap) == workspace.Changes()


def test_ignored_files_are_detected_but_caches_are_not(repo: Path) -> None:
    snap = workspace.snapshot(repo)
    (repo / "src" / "__pycache__").mkdir()
    (repo / "src" / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"x")
    (repo / ".pytest_cache").mkdir()
    (repo / ".pytest_cache" / "v").write_text("x")
    assert workspace.changed_since(repo, snap) == workspace.Changes()

    (repo / "env" / "lib.py").write_text("tampered, and longer than before\n")
    (repo / "env" / "sitecustomize.py").write_text("x\n")
    changes = workspace.changed_since(repo, snap)
    assert changes.ignored == ["env/lib.py", "env/sitecustomize.py"]
    assert changes.files == []
    assert changes.tampered_unrecoverably


def test_git_hooks_are_detected(repo: Path) -> None:
    snap = workspace.snapshot(repo)
    (repo / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n")
    changes = workspace.changed_since(repo, snap)
    assert changes.git_internals == [".git/hooks/pre-commit"]
    assert changes.tampered_unrecoverably


def test_commit_paths_commits_only_the_given_paths(repo: Path) -> None:
    (repo / "human.txt").write_text("leave me\n")
    workspace.git(repo, "add", "human.txt")  # even staged work stays out
    (repo / "src" / "a.py").write_text("a = 2\n")
    (repo / "src" / "b.py").unlink()

    result = workspace.commit_paths(repo, ["src/a.py", "src/b.py"], "feat(coder): x")

    assert result.committed
    assert result.sha
    assert "src/b.py" not in head_files(repo)
    assert "human.txt" not in head_files(repo)
    assert workspace.dirty_paths(repo) == ["human.txt"]
    message = workspace.git(repo, "log", "-1", "--format=%B").stdout.strip()
    assert message == "feat(coder): x"


def test_commit_nothing(repo: Path) -> None:
    expected = workspace.CommitResult(False, None, "nothing to commit")
    assert workspace.commit_paths(repo, [], "x") == expected


def test_purge_tool_caches_keeps_other_ignored_files(repo: Path) -> None:
    (repo / "src" / "__pycache__").mkdir()
    (repo / "src" / "__pycache__" / "a.pyc").write_bytes(b"x")
    (repo / ".pytest_cache").mkdir()
    (repo / ".pytest_cache" / "v").write_text("x")

    workspace.purge_tool_caches(repo)

    assert not (repo / "src" / "__pycache__").exists()
    assert not (repo / ".pytest_cache").exists()
    assert (repo / "env" / "lib.py").exists()


def test_the_harness_run_folder_can_be_excluded(repo: Path) -> None:
    (repo / ".gitignore").write_text("env/\n.frog-dev/\n")
    workspace.git(repo, "commit", "-qam", "ignore runs")
    run_dir = repo / ".frog-dev" / "runs" / "3"
    run_dir.mkdir(parents=True)
    (run_dir / "events.jsonl").write_text("one\n")
    snap = workspace.snapshot(repo, exclude=(".frog-dev/runs/3",))

    (run_dir / "events.jsonl").write_text("one\ntwo, written while the agent ran\n")
    (run_dir / "transcript.jsonl").write_text("x\n")
    assert workspace.changed_since(repo, snap, exclude=(".frog-dev/runs/3",)) == workspace.Changes()

    other = repo / ".frog-dev" / "runs" / "2"
    other.mkdir()
    (other / "events.jsonl").write_text("an older run, changed\n")
    changes = workspace.changed_since(repo, snap, exclude=(".frog-dev/runs/3",))
    assert changes.ignored == [".frog-dev/runs/2/events.jsonl"]


def test_purge_tool_caches_can_keep_mutants(repo: Path) -> None:
    (repo / ".gitignore").write_text("env/\n.pytest_cache/\nmutants/\n")
    workspace.git(repo, "commit", "-qam", "ignore mutants")
    (repo / "mutants" / "src").mkdir(parents=True)
    (repo / "mutants" / "mutmut-stats.json").write_text("{}")
    (repo / ".pytest_cache").mkdir()
    (repo / ".pytest_cache" / "v").write_text("x")

    workspace.purge_tool_caches(repo, keep=("mutants",))
    assert (repo / "mutants" / "mutmut-stats.json").exists()
    assert not (repo / ".pytest_cache").exists()

    workspace.purge_tool_caches(repo)
    assert not (repo / "mutants").exists()
