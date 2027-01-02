"""Helpers to check for Home Assistant integrations that log excessively."""

from ...const import CoreState
from ...coresys import CoreSys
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
    return CheckExcessiveLoggingCore(coresys)


class CheckExcessiveLoggingCore(CheckBase):
    """Check for integrations whose logging wears out flash storage."""

    # shortcut: while one issue is open, the base class doesn't look for new
    # noisy integrations; override __call__ if that turns out to matter.
    async def run_check(self) -> None:
        """Run check if not affected by issue."""
        for source in await self._noisy_sources():
            self.sys_resolution.create_issue(self.issue, self.context, reference=source)

    async def approve_check(self, issue: Issue) -> bool:
        """Approve check if it is affected by issue."""
        return issue.reference in await self._noisy_sources()

    async def _noisy_sources(self) -> set[str]:
        """Return the integrations or libraries that logged too much recently."""
        try:
            counts = await self.sys_host.logs.count_log_lines(EXCESSIVE_LOGGING_WINDOW)
        except HostError, HostNotSupportedError:
            return set()

        core = self.sys_homeassistant.core.instance.name
        return {
            source
            for (identifier, source), count in counts.items()
            if identifier == core and source and count >= EXCESSIVE_LOGGING_LINES
        }

    @property
    def issue(self) -> IssueType:
        """Return a IssueType enum."""
        return IssueType.EXCESSIVE_LOGGING

    @property
    def context(self) -> ContextType:
        """Return a ContextType enum."""
        return ContextType.CORE

    @property
    def states(self) -> list[CoreState]:
        """Return a list of valid states when this check can run."""
        return [CoreState.RUNNING]
