"""Test git repository."""

import asyncio
import os
from pathlib import Path
import subprocess
from unittest.mock import AsyncMock, patch

import pytest

from supervisor.coresys import CoreSys
from supervisor.exceptions import StoreGitCloneError, StoreGitError
from supervisor.resolution.const import ContextType, IssueType, SuggestionType
from supervisor.store.git import GitRepo

REPO_URL = "https://github.com/awesome-developer/awesome-repo"


@pytest.fixture(autouse=True)
def git_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's git config (e.g. commit signing) out of the tests."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "test@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "test@example.com")
    # Submodules of the local test repositories use the file transport
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")


def _git(path: Path, *args: str) -> str:
    """Run git in the given repository and return its output."""
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_version(path: Path, version: str) -> None:
    """Commit config.yaml with the given version."""
    (path / "config.yaml").write_text(f"version: {version}\n")
    _git(path, "add", "config.yaml")
    _git(path, "commit", "-m", f"Release {version}")


def _init_upstream(path: Path, object_format: str = "sha1") -> Path:
    """Create an upstream repository with a single commit on main."""
    path.mkdir()
    _git(path, "init", f"--object-format={object_format}", "--initial-branch=main")
    _commit_version(path, "1.0.0")
    return path


def _url(path: Path) -> str:
    """Return a URL for a local repository.

    Git only honors --depth for the file transport, not for plain local paths.
    """
    return f"file://{path}"


@pytest.fixture(name="upstream")
def fixture_upstream(tmp_path: Path) -> Path:
    """Return an upstream repository."""
    return _init_upstream(tmp_path / "upstream")


@pytest.fixture(name="repo")
async def fixture_repo(coresys: CoreSys, tmp_path: Path, upstream: Path) -> GitRepo:
    """Return a cloned repository of upstream."""
    repo = GitRepo(coresys, tmp_path / "clone", _url(upstream))
    await repo.clone.__wrapped__(repo)
    return repo


@pytest.mark.parametrize(
    ("fragment", "expected_version"),
    [
        pytest.param("", "1.0.0", id="default-branch"),
        pytest.param("#dev", "2.0.0", id="branch"),
    ],
)
async def test_git_clone(
    coresys: CoreSys,
    tmp_path: Path,
    upstream: Path,
    fragment: str,
    expected_version: str,
):
    """Test git clone creates a shallow clone of the requested branch."""
    _git(upstream, "checkout", "-b", "dev")
    _commit_version(upstream, "2.0.0")
    _git(upstream, "checkout", "main")

    repo = GitRepo(coresys, tmp_path / "clone", f"{_url(upstream)}{fragment}")
    await repo.clone.__wrapped__(repo)

    assert (repo.path / "config.yaml").read_text() == f"version: {expected_version}\n"
    assert _git(repo.path, "rev-list", "--count", "HEAD") == "1"


async def test_git_clone_error(coresys: CoreSys, tmp_path: Path):
    """Test git clone error."""
    repo = GitRepo(coresys, tmp_path / "clone", _url(tmp_path / "missing"))

    with pytest.raises(StoreGitCloneError):
        await repo.clone.__wrapped__(repo)

    assert len(coresys.resolution.suggestions) == 0


async def test_git_not_executable(coresys: CoreSys, tmp_path: Path):
    """Test a git binary that cannot be executed is reported as git error."""
    repo = GitRepo(coresys, tmp_path / "clone", REPO_URL)

    with (
        patch(
            "supervisor.store.git.asyncio.create_subprocess_exec",
            side_effect=PermissionError("Permission denied"),
        ),
        pytest.raises(StoreGitCloneError),
    ):
        await repo.clone.__wrapped__(repo)


async def test_git_load_clones_missing_repository(coresys: CoreSys, tmp_path: Path):
    """Test git load clones if the repository directory is missing or empty."""
    repo_dir = tmp_path / "repo"
    repo = GitRepo(coresys, repo_dir, REPO_URL)
    repo.clone = AsyncMock()

    await repo.load()
    assert repo.clone.await_count == 1

    repo_dir.mkdir()
    await repo.load()
    assert repo.clone.await_count == 2


async def test_git_load(coresys: CoreSys, repo: GitRepo, upstream: Path):
    """Test git load of an existing repository allows pulling it."""
    loaded = GitRepo(coresys, repo.path, repo.url)
    assert await loaded.pull.__wrapped__(loaded) is False

    await loaded.load()
    _commit_version(upstream, "1.0.1")

    assert await loaded.pull.__wrapped__(loaded) is True
    assert (repo.path / "config.yaml").read_text() == "version: 1.0.1\n"


async def test_git_load_updates_origin_remote_url(
    coresys: CoreSys, repo: GitRepo, tmp_path: Path
):
    """Test git load updates an existing origin remote URL."""
    moved = GitRepo(coresys, repo.path, _url(tmp_path / "moved"))

    await moved.load()

    assert _git(repo.path, "remote", "get-url", "origin") == moved.url


async def test_git_load_without_origin_remote(coresys: CoreSys, repo: GitRepo):
    """Test git load does not add a missing origin remote."""
    _git(repo.path, "remote", "rename", "origin", "upstream")

    await repo.load()

    assert _git(repo.path, "remote") == "upstream"


async def test_git_load_not_a_repository(coresys: CoreSys, tmp_path: Path):
    """Test git load error if the directory is not a git repository."""
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    repo = GitRepo(coresys, tmp_path / "repo", REPO_URL)

    with pytest.raises(StoreGitError):
        await repo.load()

    assert len(coresys.resolution.suggestions) == 0


async def test_git_load_ignores_parent_repository(coresys: CoreSys, upstream: Path):
    """Test git load does not use a repository containing the directory."""
    (upstream / "repo").mkdir()
    (upstream / "repo" / "file").touch()
    repo = GitRepo(coresys, upstream / "repo", REPO_URL)

    with pytest.raises(StoreGitError):
        await repo.load()


async def test_git_load_integrity_check_failure(coresys: CoreSys, repo: GitRepo):
    """Test git load raises StoreGitError when the integrity check fails."""
    (repo.path / ".git" / "refs" / "heads" / "main").write_text(f"{'0' * 40}\n")

    with pytest.raises(StoreGitError, match="Integrity check"):
        await repo.load()

    assert len(coresys.resolution.suggestions) == 0


async def test_git_pull_corrupted_config(coresys: CoreSys, repo: GitRepo):
    """Test git pull raises StoreGitError when the repository config is corrupted."""
    (repo.path / ".git" / "config").write_text("garbage line\n")

    with pytest.raises(StoreGitError, match="Cannot access remotes"):
        await repo.pull.__wrapped__(repo)


@pytest.mark.parametrize(
    ("object_format", "hash_length"),
    [
        pytest.param("sha1", 40, id="sha1"),
        pytest.param("sha256", 64, id="sha256"),
    ],
)
@pytest.mark.parametrize(
    ("new_versions", "expected_version", "changed"),
    [
        pytest.param([], "1.0.0", False, id="unchanged"),
        pytest.param(["1.0.1"], "1.0.1", True, id="changed"),
        pytest.param(["1.0.1", "1.0.2"], "1.0.2", True, id="multiple-commits"),
    ],
)
async def test_git_pull(
    coresys: CoreSys,
    tmp_path: Path,
    object_format: str,
    hash_length: int,
    new_versions: list[str],
    expected_version: str,
    changed: bool,
):
    """Test pull updates the clone to the upstream commit."""
    upstream = _init_upstream(tmp_path / "upstream", object_format)
    repo = GitRepo(coresys, tmp_path / "clone", _url(upstream))
    await repo.clone.__wrapped__(repo)

    for version in new_versions:
        _commit_version(upstream, version)

    assert await repo.pull.__wrapped__(repo) is changed

    assert (repo.path / "config.yaml").read_text() == f"version: {expected_version}\n"
    head = _git(repo.path, "rev-parse", "HEAD")
    assert head == _git(upstream, "rev-parse", "HEAD")
    assert len(head) == hash_length
    assert not coresys.resolution.issues


async def test_git_pull_rewritten_history(repo: GitRepo, upstream: Path):
    """Test pull follows an upstream branch which was force pushed."""
    _git(upstream, "commit", "--amend", "-m", "Rewritten")

    assert await repo.pull.__wrapped__(repo) is True

    assert _git(repo.path, "rev-parse", "HEAD") == _git(upstream, "rev-parse", "HEAD")


async def test_git_pull_branch_named_like_tag(repo: GitRepo, upstream: Path):
    """Test pull compares branches if an annotated tag has the name of the branch."""
    _git(upstream, "tag", "-a", "main", "-m", "Tag named like the branch")
    _commit_version(upstream, "1.0.1")
    assert await repo.pull.__wrapped__(repo) is True
    _git(repo.path, "fetch", "--depth=1", "origin", "refs/tags/main:refs/tags/main")

    assert await repo.pull.__wrapped__(repo) is False


async def test_git_pull_cleans_untracked_files(repo: GitRepo):
    """Test pull removes files which are not part of the repository."""
    (repo.path / "untracked").touch()

    assert await repo.pull.__wrapped__(repo) is False

    assert not (repo.path / "untracked").exists()


async def test_git_pull_updates_submodules(
    coresys: CoreSys, tmp_path: Path, upstream: Path
):
    """Test clone and pull check out submodules."""
    submodule = _init_upstream(tmp_path / "submodule")
    _git(upstream, "submodule", "add", _url(submodule), "sub")
    _git(upstream, "commit", "-m", "Add submodule")
    repo = GitRepo(coresys, tmp_path / "clone", _url(upstream))
    await repo.clone.__wrapped__(repo)
    assert (repo.path / "sub" / "config.yaml").read_text() == "version: 1.0.0\n"

    _commit_version(submodule, "1.0.1")
    _git(upstream, "submodule", "update", "--remote")
    _git(upstream, "commit", "-am", "Update submodule")

    assert await repo.pull.__wrapped__(repo) is True
    assert (repo.path / "sub" / "config.yaml").read_text() == "version: 1.0.1\n"


async def test_git_pull_updates_origin_remote_url(
    coresys: CoreSys, repo: GitRepo, upstream: Path, tmp_path: Path
):
    """Test pull follows a changed repository URL."""
    moved = upstream.rename(tmp_path / "moved")
    _commit_version(moved, "1.0.1")
    repo.data["url"] = _url(moved)

    assert await repo.pull.__wrapped__(repo) is True

    assert _git(repo.path, "remote", "get-url", "origin") == _url(moved)


async def test_git_pull_remote_check_failure(
    coresys: CoreSys, repo: GitRepo, upstream: Path, tmp_path: Path
):
    """Test a remote check failure stops the update without marking corruption."""
    upstream.rename(tmp_path / "gone")
    head = _git(repo.path, "rev-parse", "HEAD")

    with pytest.raises(StoreGitError, match="git ls-remote failed"):
        await repo.pull.__wrapped__(repo)

    assert _git(repo.path, "rev-parse", "HEAD") == head
    assert not coresys.resolution.issues


async def test_git_pull_missing_origin_remote(coresys: CoreSys, repo: GitRepo):
    """Test git pull with missing origin remote creates reset suggestion.

    A repository without an 'origin' remote can exist if the remote was renamed
    or deleted.
    """
    _git(repo.path, "remote", "remove", "origin")

    with pytest.raises(StoreGitError):
        await repo.pull.__wrapped__(repo)

    assert len(coresys.resolution.issues) == 1
    assert coresys.resolution.issues[0].type == IssueType.CORRUPT_REPOSITORY
    assert coresys.resolution.issues[0].context == ContextType.STORE
    assert coresys.resolution.issues[0].reference == "clone"

    assert len(coresys.resolution.suggestions) == 1
    assert coresys.resolution.suggestions[0].type == SuggestionType.EXECUTE_RESET


async def test_git_pull_detached_head(coresys: CoreSys, repo: GitRepo):
    """Test git pull of a clone without a checked out branch creates reset suggestion."""
    _git(repo.path, "checkout", "--detach")

    with pytest.raises(StoreGitError, match="git symbolic-ref failed"):
        await repo.pull.__wrapped__(repo)

    assert [issue.type for issue in coresys.resolution.issues] == [
        IssueType.CORRUPT_REPOSITORY
    ]


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_git_reset(coresys: CoreSys, repo: GitRepo, upstream: Path):
    """Test reset replaces a broken clone with a fresh one."""
    (repo.path / ".git" / "config").write_text("garbage line\n")
    _commit_version(upstream, "1.0.1")

    await repo.reset.__wrapped__(repo)

    assert (repo.path / "config.yaml").read_text() == "version: 1.0.1\n"
    assert await repo.pull.__wrapped__(repo) is False


async def test_git_cancel_kills_git(coresys: CoreSys, repo: GitRepo, tmp_path: Path):
    """Test cancelling a git operation does not leave git running."""
    hook = repo.path / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {tmp_path}/started\nexec sleep 60\n")
    hook.chmod(0o755)

    async with coresys.store.git_exec.running():
        task = asyncio.create_task(repo._git("checkout", "--detach"))  # pylint: disable=protected-access
        async with asyncio.timeout(10):
            while not (tmp_path / "started").exists():
                await asyncio.sleep(0.01)
        task.cancel()
        async with asyncio.timeout(5):
            with pytest.raises(asyncio.CancelledError):
                await task


async def test_git_pull_waits_while_git_is_paused(coresys: CoreSys, repo: GitRepo):
    """Test pull does not run git until git is no longer paused."""
    with patch.object(GitRepo, "_git", return_value="main") as git:
        async with coresys.store.git_exec.paused():
            pull = asyncio.create_task(repo.pull.__wrapped__(repo))
            await asyncio.sleep(0.1)
            git.assert_not_called()

        assert await pull is False
        git.assert_called()


async def test_git_pause_waits_for_running_git(coresys: CoreSys):
    """Test pausing git waits until running git operations have finished."""
    guard = coresys.store.git_exec
    paused = asyncio.Event()

    async def pause() -> None:
        async with guard.paused():
            paused.set()

    async with guard.running(), guard.running():
        task = asyncio.create_task(pause())
        await asyncio.sleep(0.1)
        assert not paused.is_set()

    await task
    assert paused.is_set()


async def test_git_pause_gives_up_waiting_for_running_git(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test pausing git does not wait forever for running git operations."""
    guard = coresys.store.git_exec

    with patch("supervisor.store.git.GIT_IDLE_TIMEOUT", 0):
        async with guard.running(), guard.paused():
            pass

    assert "Git operations still running" in caplog.text
