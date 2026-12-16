"""App Store handler."""

import asyncio
from collections.abc import Awaitable
import logging
from pathlib import Path

from ..const import (
    ATTR_REPOSITORIES,
    REPOSITORY_CORE,
    URL_HASSIO_APPS,
    URL_HASSIO_APPS_LEGACY,
)
from ..coresys import CoreSys, CoreSysAttributes
from ..exceptions import (
    StoreError,
    StoreGitCloneError,
    StoreGitError,
    StoreGitRemoteURLUpdateError,
    StoreInvalidAppRepo,
    StoreJobError,
    StoreNotFound,
    StoreRepositoryAlreadyAddedError,
)
from ..homeassistant.const import WSEvent
from ..jobs.decorator import Job, JobCondition
from ..resolution.const import ContextType, IssueType, SuggestionType
from ..utils.common import FileConfiguration
from .app import AppStore
from .const import FILE_HASSIO_STORE, BuiltinRepository
from .data import StoreData
from .git import GitExecGuard
from .repository import Repository
from .validate import DEFAULT_REPOSITORIES, SCHEMA_STORE_FILE

_LOGGER: logging.Logger = logging.getLogger(__name__)


class StoreManager(CoreSysAttributes, FileConfiguration):
    """Manage apps inside Supervisor."""

    def __init__(self, coresys: CoreSys):
        """Initialize Docker base wrapper."""
        super().__init__(FILE_HASSIO_STORE, SCHEMA_STORE_FILE)
        self.coresys: CoreSys = coresys
        self.data = StoreData(coresys)
        self._repositories: dict[str, Repository] = {}
        self.git_exec: GitExecGuard = GitExecGuard()
        self._reported_unsafe_files: set[tuple[str, Path]] = set()

    def first_unsafe_file_report(self, slug: str, path: Path) -> bool:
        """Return True if an app's refused file is not yet reported since the last reload."""
        if (slug, path) in self._reported_unsafe_files:
            return False
        self._reported_unsafe_files.add((slug, path))
        return True

    @property
    def all(self) -> list[Repository]:
        """Return list of app repositories."""
        return list(self.repositories.values())

    @property
    def repositories(self) -> dict[str, Repository]:
        """Return repositories dictionary."""
        return self._repositories

    @property
    def repository_urls(self) -> list[str]:
        """Return source URL for all git repositories."""
        return [
            repository.source
            for repository in self.all
            if repository.slug
            not in {BuiltinRepository.LOCAL.value, BuiltinRepository.CORE.value}
        ]

    def get(self, slug: str) -> Repository:
        """Return Repository with slug."""
        if slug not in self.repositories:
            raise StoreNotFound
        return self.repositories[slug]

    async def load(self) -> None:
        """Start up app store management."""
        # Make sure the built-in repositories are all present
        # This is especially important when adding new built-in repositories
        # to make sure existing installations have them.
        all_repositories: set[str] = (
            set(self._data.get(ATTR_REPOSITORIES, [])) | DEFAULT_REPOSITORIES
        )
        await self.update_repositories(all_repositories, issue_on_error=True)

    @Job(
        name="store_manager_reload",
        conditions=[
            JobCondition.SUPERVISOR_UPDATED,
            JobCondition.OS_SUPPORTED,
            JobCondition.HOME_ASSISTANT_CORE_SUPPORTED,
        ],
        on_condition=StoreJobError,
    )
    async def reload(self, repository: Repository | None = None) -> None:
        """Update apps from repository and reload list."""
        self._reported_unsafe_files.clear()
        # Make a copy to prevent race with other tasks
        repositories = [repository] if repository else self.all.copy()
        results: list[bool | BaseException] = await asyncio.gather(
            *[repo.update() for repo in repositories], return_exceptions=True
        )

        # Determine which repositories were updated
        updated_repos: set[str] = set()
        for i, result in enumerate(results):
            if result is True:
                updated_repos.add(repositories[i].slug)
            elif result:
                _LOGGER.error(
                    "Could not reload repository %s due to %r",
                    repositories[i].slug,
                    result,
                )

        # Update path cache for all apps in updated repos
        if updated_repos:
            await asyncio.gather(
                *[
                    app.refresh_path_cache()
                    for app in self.sys_apps.store.values()
                    if app.repository in updated_repos
                ]
            )

            # read data from repositories
            await self.data.update()
            await self._read_apps()

            # Notify Home Assistant so add-on update entities pick up the newly
            # loaded store data instead of waiting for the next scheduled poll.
            self.sys_homeassistant.websocket.supervisor_event(
                WSEvent.STORE_RELOADED,
                {ATTR_REPOSITORIES: sorted(updated_repos)},
            )

    @Job(
        name="store_manager_add_repository",
        conditions=[
            JobCondition.INTERNET_SYSTEM,
            JobCondition.SUPERVISOR_UPDATED,
            JobCondition.OS_SUPPORTED,
            JobCondition.HOME_ASSISTANT_CORE_SUPPORTED,
        ],
        on_condition=StoreJobError,
    )
    async def add_repository(self, url: str, *, persist: bool = True) -> None:
        """Add a repository."""
        await self._add_repository(url, persist=persist, issue_on_error=False)

    async def _add_repository(
        self, url: str, *, persist: bool = True, issue_on_error: bool = False
    ) -> None:
        """Add a repository."""
        if url in (URL_HASSIO_APPS, URL_HASSIO_APPS_LEGACY):
            url = REPOSITORY_CORE

        repository = Repository.create(self.coresys, url)

        if repository.slug in self.repositories:
            raise StoreRepositoryAlreadyAddedError(_LOGGER.error, url=url)

        # Load the repository
        try:
            await repository.load()
        except StoreGitCloneError as err:
            _LOGGER.error("Can't retrieve data from %s due to %s", url, err)
            if issue_on_error:
                self.sys_resolution.create_issue(
                    IssueType.FATAL_ERROR,
                    ContextType.STORE,
                    reference=repository.slug,
                    suggestions=[SuggestionType.EXECUTE_REMOVE],
                )
            else:
                await repository.remove()
                raise err

        except StoreGitRemoteURLUpdateError as err:
            if issue_on_error:
                _LOGGER.warning(
                    "Can't update origin URL for repository %s: %s", url, err
                )
            else:
                await repository.remove()
                raise err

        except StoreGitError as err:
            _LOGGER.error("Can't load data from repository %s due to %s", url, err)
            if issue_on_error:
                self.sys_resolution.create_issue(
                    IssueType.FATAL_ERROR,
                    ContextType.STORE,
                    reference=repository.slug,
                    suggestions=[SuggestionType.EXECUTE_RESET],
                )
            else:
                await repository.remove()
                raise err

        except StoreJobError as err:
            _LOGGER.error("Can't add repository %s due to %s", url, err)
            if issue_on_error:
                self.sys_resolution.create_issue(
                    IssueType.FATAL_ERROR,
                    ContextType.STORE,
                    reference=repository.slug,
                    suggestions=[SuggestionType.EXECUTE_RELOAD],
                )
            else:
                await repository.remove()
                raise err

        else:
            if not await repository.validate():
                if issue_on_error:
                    _LOGGER.error("%s is not a valid app repository", url)
                    self.sys_resolution.create_issue(
                        IssueType.CORRUPT_REPOSITORY,
                        ContextType.STORE,
                        reference=repository.slug,
                        # A repository that validated before and now doesn't is
                        # most likely a corrupt local copy. Offer a reset to
                        # re-clone and self-heal, keeping removal as a fallback.
                        suggestions=[
                            SuggestionType.EXECUTE_RESET,
                            SuggestionType.EXECUTE_REMOVE,
                        ],
                    )
                else:
                    await repository.remove()
                    raise StoreInvalidAppRepo(
                        f"{url} is not a valid app repository", logger=_LOGGER.error
                    )

        # Add Repository to list
        self.repositories[repository.slug] = repository

        # On start-up we add the saved repos to force a load. But they're already in data
        if url not in self._data[ATTR_REPOSITORIES]:
            self._data[ATTR_REPOSITORIES].append(url)
            await self.save_data()

        # Persist changes
        if persist:
            await self.data.update()
            await self._read_apps()

    async def remove_repository(self, repository: Repository, *, persist: bool = True):
        """Remove a repository."""
        if repository.is_builtin:
            raise StoreInvalidAppRepo(
                "Can't remove built-in repositories!", logger=_LOGGER.error
            )

        if repository.slug in (app.repository for app in self.sys_apps.installed):
            raise StoreError(
                f"Can't remove '{repository.source}'. It's used by installed apps",
                logger=_LOGGER.error,
            )
        await self.repositories.pop(repository.slug).remove()
        self._data[ATTR_REPOSITORIES].remove(repository.source)
        await self.save_data()

        if persist:
            await self.data.update()
            await self._read_apps()

    @Job(name="store_manager_update_repositories")
    async def update_repositories(
        self,
        list_repositories: set[str],
        *,
        issue_on_error: bool = False,
        replace: bool = True,
    ):
        """Update repositories by adding new ones and removing stale ones."""
        current_repositories = {repository.source for repository in self.all}

        # Determine repositories to add
        repositories_to_add = list_repositories - current_repositories

        # Add new repositories
        add_errors = await asyncio.gather(
            *[
                # Use _add_repository to avoid JobCondition.SUPERVISOR_UPDATED
                # to prevent proper loading of repositories on startup.
                self._add_repository(url, persist=False, issue_on_error=True)
                if issue_on_error
                else self.add_repository(url, persist=False)
                for url in repositories_to_add
            ],
            return_exceptions=True,
        )

        remove_errors: list[BaseException | None] = []
        if replace:
            # Determine repositories to remove
            repositories_to_remove: list[Repository] = [
                repository
                for repository in self.all
                if repository.source not in list_repositories
                and not repository.is_builtin
            ]

            # Remove repositories
            remove_errors = await asyncio.gather(
                *[
                    self.remove_repository(repository, persist=False)
                    for repository in repositories_to_remove
                ],
                return_exceptions=True,
            )

        # Always update data, even if there are errors, some changes may have succeeded
        await self.data.update()
        await self._read_apps()

        # Raise the first error we found (if any)
        for error in add_errors + remove_errors:
            if error:
                raise error

    async def _read_apps(self) -> None:
        """Reload apps inside store."""
        all_apps = set(self.data.apps)

        # calc diff
        add_apps = all_apps - set(self.sys_apps.store)
        del_apps = set(self.sys_apps.store) - all_apps

        _LOGGER.info(
            "Loading apps from store: %d all - %d new - %d remove",
            len(all_apps),
            len(add_apps),
            len(del_apps),
        )

        # new apps
        if add_apps:
            cache_updates: list[Awaitable[None]] = []
            for slug in add_apps:
                self.sys_apps.store[slug] = AppStore(self.coresys, slug)
                cache_updates.append(self.sys_apps.store[slug].refresh_path_cache())

            await asyncio.gather(*cache_updates)

        # remove
        for slug in del_apps:
            self.sys_apps.store.pop(slug)

        # Latest version and update available may have changed
        for app in self.sys_apps.installed:
            app.publish_status()
