"""Helpers to check for apps that log excessively."""

from collections import Counter

from ...const import CoreState
from ...coresys import CoreSys
from ...docker.app import DockerApp
from ...exceptions import HostError, HostNotSupportedError
from ..const import (
    EXCESSIVE_LOGGING_LINES,
    EXCESSIVE_LOGGING_WINDOW,
    ContextType,
    IssueType,
)
from ..data import Issue
from .base import CheckBase


def setup(coresys: CoreSys) -> CheckBase:
    """Check setup function."""
    return CheckExcessiveLoggingApp(coresys)


class CheckExcessiveLoggingApp(CheckBase):
    """Check for apps whose logging wears out flash storage."""

    async def run_check(self) -> None:
        """Run check if not affected by issue."""
        for slug in await self._noisy_apps():
            self.sys_resolution.create_issue(self.issue, self.context, reference=slug)

    async def approve_check(self, issue: Issue) -> bool:
        """Approve check if it is affected by issue."""
        return issue.reference in await self._noisy_apps()

    async def _noisy_apps(self) -> set[str]:
        """Return the slugs of apps that logged too much recently."""
        try:
            counts = await self.sys_host.logs.count_log_lines(EXCESSIVE_LOGGING_WINDOW)
        except HostError, HostNotSupportedError:
            return set()

        lines: Counter[str] = Counter()
        for (identifier, _), count in counts.items():
            lines[identifier] += count
        return {
            app.slug
            for app in self.sys_apps.installed
            if lines[DockerApp.slug_to_name(app.slug)] >= EXCESSIVE_LOGGING_LINES
        }

    @property
    def issue(self) -> IssueType:
        """Return a IssueType enum."""
        return IssueType.EXCESSIVE_LOGGING

    @property
    def context(self) -> ContextType:
        """Return a ContextType enum."""
        return ContextType.ADDON

    @property
    def states(self) -> list[CoreState]:
        """Return a list of valid states when this check can run."""
        return [CoreState.RUNNING]
