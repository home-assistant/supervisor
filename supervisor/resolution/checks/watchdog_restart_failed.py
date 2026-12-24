"""Helpers to check for watchdog restart failed issues."""

from ...const import AppState, CoreState
from ...coresys import CoreSys
from ...docker.const import ContainerState
from ..const import ContextType, IssueType
from ..data import Issue
from .base import CheckBase


def setup(coresys: CoreSys) -> CheckBase:
    """Check setup function."""
    return CheckWatchdogRestartFailed(coresys)


class CheckWatchdogRestartFailed(CheckBase):
    """CheckWatchdogRestartFailed class for check."""

    async def run_check(self) -> None:
        """Skip check if not affected by issue.

        Only the watchdog restart path can raise this issue because manual
        stops are tracked in memory. This check is only used to approve or
        dismiss existing issues rather than make new ones.
        """

    async def approve_check(self, issue: Issue) -> bool:
        """Approve check if it is affected by issue."""
        if not issue.reference:
            return False

        if (
            not (app := self.sys_apps.get_local_only(issue.reference))
            or not app.watchdog
        ):
            return False

        # Keep the issue unless the app is running and healthy; an unhealthy
        # container still reports AppState.STARTED so check container_state too.
        return (
            app.state != AppState.STARTED
            or app.container_state == ContainerState.UNHEALTHY
        )

    @property
    def issue(self) -> IssueType:
        """Return a IssueType enum."""
        return IssueType.WATCHDOG_RESTART_FAILED

    @property
    def context(self) -> ContextType:
        """Return a ContextType enum."""
        return ContextType.ADDON

    @property
    def states(self) -> list[CoreState]:
        """Return a list of valid states when this check can run."""
        return [CoreState.RUNNING]
