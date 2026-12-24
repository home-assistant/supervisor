"""Helpers to fix app by starting it."""

import logging

from ...const import AppState
from ...coresys import CoreSys
from ...docker.const import ContainerState
from ...exceptions import AppsError
from ..const import ContextType, IssueType, SuggestionType
from ..data import Suggestion
from .base import FixupBase

_LOGGER: logging.Logger = logging.getLogger(__name__)


def setup(coresys: CoreSys) -> FixupBase:
    """Check setup function."""
    return FixupAppExecuteStart(coresys)


class FixupAppExecuteStart(FixupBase):
    """Storage class for fixup."""

    async def process_fixup(self, suggestion: Suggestion) -> None:
        """Initialize the fixup class."""
        if not suggestion.reference:
            return

        if not (app := self.sys_apps.get_local_only(suggestion.reference)):
            _LOGGER.info(
                "Cannot start app %s as it does not exist", suggestion.reference
            )
            return

        watchdog_issue_present = (
            self.sys_resolution.get_issue_if_present(app.watchdog_restart_failed_issue)
            is not None
        )

        # Start app
        start_task = await app.start()

        # Wait for app start. If it ends up in error or unknown state it's not fixed.
        # Watchdog repairs also fail on stopped/stopping/unhealthy, while allowing
        # STARTUP since a slow healthcheck can outlast the startup wait.
        await start_task
        if app.state in {AppState.ERROR, AppState.UNKNOWN} or (
            (
                watchdog_issue_present
                or self.sys_resolution.get_issue_if_present(
                    app.watchdog_restart_failed_issue
                )
                is not None
            )
            and (
                app.state not in {AppState.STARTED, AppState.STARTUP}
                or app.container_state == ContainerState.UNHEALTHY
            )
        ):
            raise AppsError(
                f"App {suggestion.reference} could not start successfully",
                _LOGGER.error,
            )

    @property
    def suggestion(self) -> SuggestionType:
        """Return a SuggestionType enum."""
        return SuggestionType.EXECUTE_START

    @property
    def context(self) -> ContextType:
        """Return a ContextType enum."""
        return ContextType.ADDON

    @property
    def issues(self) -> list[IssueType]:
        """Return a IssueType enum list."""
        return [
            IssueType.BOOT_FAIL,
            IssueType.APP_PORT_CONFLICT,
            IssueType.WATCHDOG_RESTART_FAILED,
        ]

    @property
    def auto(self) -> bool:
        """Return if a fixup can be apply as auto fix."""
        return False
