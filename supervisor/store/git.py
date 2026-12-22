"""Init file for Supervisor app Git."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
import logging
import os
from pathlib import Path
import signal
from tempfile import TemporaryDirectory

from ..const import ATTR_BRANCH, ATTR_URL
from ..coresys import CoreSys, CoreSysAttributes
from ..exceptions import (
    StoreGitCloneError,
    StoreGitError,
    StoreGitRemoteURLUpdateError,
    StoreJobError,
)
from ..jobs.decorator import Job, JobCondition
from ..resolution.const import ContextType, IssueType, SuggestionType
from ..utils import directory_missing_or_empty, remove_folder
from .validate import RE_REPOSITORY

_LOGGER: logging.Logger = logging.getLogger(__name__)

GIT_IDLE_TIMEOUT = 60


class GitExecGuard:
    """Keep git from being executed while the Supervisor AppArmor profile is replaced.

    The kernel denies exec into a child profile, which git runs in, while its
    parent profile is being replaced.
    """

    def __init__(self) -> None:
        """Initialize git exec guard."""
        self._lock: asyncio.Lock = asyncio.Lock()
        self._idle: asyncio.Event = asyncio.Event()
        self._idle.set()
        self._running: int = 0

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        """Run git operations, waiting first if git is paused."""
        async with self._lock:
            self._running += 1
            self._idle.clear()
        try:
            yield
        finally:
            self._running -= 1
            if not self._running:
                self._idle.set()

    @asynccontextmanager
    async def paused(self) -> AsyncGenerator[None]:
        """Hold off new git operations once the running ones have finished."""
        async with self._lock:
            try:
                async with asyncio.timeout(GIT_IDLE_TIMEOUT):
                    await self._idle.wait()
            except TimeoutError:
                _LOGGER.warning("Git operations still running, not waiting any longer")
            yield


class GitRepo(CoreSysAttributes):
    """Manage App Git repository."""

    def __init__(self, coresys: CoreSys, path: Path, url: str):
        """Initialize Git base wrapper."""
        self.coresys: CoreSys = coresys
        self.path: Path = path
        self.lock: asyncio.Lock = asyncio.Lock()
        self._loaded: bool = False

        if not (repository := RE_REPOSITORY.match(url)):
            raise ValueError(f"Invalid url provided for repository GitRepo: {url}")
        self.data: dict[str, str] = repository.groupdict()

    def __repr__(self) -> str:
        """Return internal representation."""
        return f"<Git: {self.path!s}>"

    @property
    def url(self) -> str:
        """Return repository URL."""
        return self.data[ATTR_URL]

    @property
    def branch(self) -> str:
        """Return repository branch."""
        return self.data[ATTR_BRANCH]

    async def _git(self, *args: str, in_repo: bool = True) -> str:
        """Run a git command, by default inside the repository, and return its output.

        Callers must hold the git exec guard.
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                *args,
                cwd=self.path if in_repo else None,
                # Never operate on a repository containing the store folder
                env={**os.environ, "GIT_CEILING_DIRECTORIES": str(self.path.parent)},
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as err:
            raise StoreGitError(f"Can't run git {args[0]}: {err!s}") from err

        try:
            stdout, stderr = await proc.communicate()
        except asyncio.CancelledError:
            # Helpers started by git keep the pipes open, kill them as well
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
            raise

        if proc.returncode != 0:
            raise StoreGitError(
                f"git {args[0]} failed with exit code {proc.returncode}: "
                f"{stderr.decode(errors='replace').strip()}"
            )
        return stdout.decode(errors="replace").strip()

    async def load(self) -> None:
        """Init Git app repository."""
        if await self.sys_run_in_executor(directory_missing_or_empty, self.path):
            await self.clone()
            return

        async with self.lock, self.sys_store.git_exec.running():
            _LOGGER.info("Loading app %s repository", self.path)
            try:
                await self._git("rev-parse", "--git-dir")
            except StoreGitError as err:
                _LOGGER.error("Can't load %s: %s", self.path, err)
                raise
            self._loaded = True

            await self._sync_origin_remote_url()

            # Fix possible corruption
            _LOGGER.debug("Integrity check app %s repository", self.path)
            try:
                await self._git("fsck")
            except StoreGitError as err:
                raise StoreGitError(
                    f"Integrity check on {self.path} failed: {err!s}", _LOGGER.error
                ) from err

    async def _sync_origin_remote_url(self) -> None:
        """Ensure the clone's origin URL matches the configured repository URL."""
        try:
            if "origin" not in (await self._git("remote")).splitlines():
                return
            origin_url = await self._git("remote", "get-url", "origin")
        except StoreGitError as err:
            raise StoreGitError(
                f"Cannot access remotes on {self.path}: {err!s}", _LOGGER.error
            ) from err

        if origin_url == self.url:
            return

        _LOGGER.info(
            "Updating app %s repository origin URL from %s to %s",
            self.path,
            origin_url,
            self.url,
        )
        try:
            await self._git("remote", "set-url", "origin", self.url)
        except StoreGitError as err:
            raise StoreGitRemoteURLUpdateError(
                f"Failed to update app {self.path} repository origin URL: {err!s}",
                _LOGGER.warning,
            ) from err

    @Job(
        name="git_repo_clone",
        conditions=[JobCondition.FREE_SPACE, JobCondition.INTERNET_SYSTEM],
        on_condition=StoreJobError,
    )
    async def clone(self) -> None:
        """Clone git app repository."""
        async with self.lock:
            await self._clone()

    @Job(
        name="git_repo_reset",
        conditions=[JobCondition.FREE_SPACE, JobCondition.INTERNET_SYSTEM],
        on_condition=StoreJobError,
    )
    async def reset(self) -> None:
        """Reset repository to fix issue with local copy."""
        # Clone into temporary folder
        temp_dir = await self.sys_run_in_executor(
            TemporaryDirectory, dir=self.sys_config.path_tmp
        )
        temp_path = Path(temp_dir.name)
        try:
            await self._clone(temp_path)

            # Remove corrupted repo and move temp clone to its place
            def move_clone():
                remove_folder(folder=self.path)
                temp_path.rename(self.path)

            async with self.lock:
                try:
                    await self.sys_run_in_executor(move_clone)
                except OSError as err:
                    self.sys_resolution.check_oserror(err)
                    raise StoreGitCloneError(
                        f"Can't move clone due to: {err!s}", _LOGGER.error
                    ) from err
        finally:
            # Clean up temporary directory in case of error
            # If the folder was moved this will do nothing
            await self.sys_run_in_executor(temp_dir.cleanup)

    async def _clone(self, path: Path | None = None) -> None:
        """Clone git app repository to location."""
        path = path or self.path
        git_args = ["--recursive", "--depth=1", "--shallow-submodules"]
        if self.branch is not None:
            git_args.append(f"--branch={self.branch}")

        _LOGGER.info("Cloning app %s repository from %s", path, self.url)
        try:
            async with self.sys_store.git_exec.running():
                await self._git(
                    "clone", *git_args, "--", self.url, str(path), in_repo=False
                )
        except StoreGitError as err:
            _LOGGER.error("Can't clone %s repository: %s.", self.url, err)
            raise StoreGitCloneError from err
        self._loaded = True

    @Job(
        name="git_repo_pull",
        conditions=[JobCondition.FREE_SPACE, JobCondition.INTERNET_SYSTEM],
        on_condition=StoreJobError,
    )
    async def pull(self) -> bool:
        """Pull Git app repo."""
        if self.lock.locked():
            _LOGGER.warning("There is already a task in progress")
            return False
        if not self._loaded:
            _LOGGER.warning("No valid repository for %s", self.url)
            return False

        async with self.lock, self.sys_store.git_exec.running():
            _LOGGER.info("Update app %s repository from %s", self.path, self.url)
            with suppress(StoreGitRemoteURLUpdateError):
                await self._sync_origin_remote_url()

            try:
                await self._git("ls-remote", "--heads", self.url)
            except StoreGitError as err:
                _LOGGER.warning("Wasn't able to update %s repo: %s.", self.url, err)
                raise

            try:
                local_ref = await self._git("symbolic-ref", "HEAD")
                remote_ref = (
                    f"refs/remotes/origin/{local_ref.removeprefix('refs/heads/')}"
                )

                # Download data and check for changes
                await self._git("fetch", "--update-shallow", "--depth=1", "origin")
                changed = await self._git(
                    "rev-parse", "--verify", local_ref
                ) != await self._git("rev-parse", "--verify", remote_ref)

                if changed:
                    # Jump on top of that
                    await self._git("reset", "--hard", remote_ref)

                await self._git(
                    "submodule", "update", "--init", "--recursive", "--depth", "1"
                )

                # Cleanup old data
                await self._git("clean", "-xdf")

            except StoreGitError as err:
                _LOGGER.error("Can't update %s repo: %s.", self.url, err)
                self.sys_resolution.create_issue(
                    IssueType.CORRUPT_REPOSITORY,
                    ContextType.STORE,
                    reference=self.path.stem,
                    suggestions=[SuggestionType.EXECUTE_RESET],
                )
                raise

            return changed

    async def remove(self) -> None:
        """Remove a repository."""
        if self.lock.locked():
            _LOGGER.warning(
                "Cannot remove app repository %s, there is already a task in progress",
                self.url,
            )
            return

        _LOGGER.info("Removing custom app repository %s", self.url)

        def _remove_git_dir(path: Path) -> None:
            if not path.is_dir():
                return
            remove_folder(path)

        async with self.lock:
            await self.sys_run_in_executor(_remove_git_dir, self.path)
