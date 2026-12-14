"""Helpers to check for disk writes that wear out flash storage."""

import logging
import time

from ...const import CoreState
from ...coresys import CoreSys
from ..const import (
    HIGH_DISK_WRITES_MIN_UPTIME,
    HIGH_DISK_WRITES_PER_DAY,
    ContextType,
    IssueType,
)
from ..data import Issue
from .base import CheckBase

_LOGGER: logging.Logger = logging.getLogger(__name__)


def setup(coresys: CoreSys) -> CheckBase:
    """Check setup function."""
    return CheckDiskWrites(coresys)


class CheckDiskWrites(CheckBase):
    """Storage class for check."""

    async def run_check(self) -> None:
        """Run check if not affected by issue."""
        if await self.approve_check(Issue(self.issue, self.context)):
            self.sys_resolution.create_issue(self.issue, self.context)

    async def approve_check(self, issue: Issue) -> bool:
        """Approve check if it is affected by issue."""
        uptime = time.clock_gettime(time.CLOCK_BOOTTIME)
        if uptime < HIGH_DISK_WRITES_MIN_UPTIME:
            return False

        full_writes = await self.sys_hardware.disk.get_disk_full_writes(
            self.sys_config.path_supervisor
        )
        if full_writes is None:
            return False

        per_day = full_writes / (uptime / 86400)
        _LOGGER.debug("Data disk written %.3f times per day since boot", per_day)
        return per_day >= HIGH_DISK_WRITES_PER_DAY

    @property
    def issue(self) -> IssueType:
        """Return a IssueType enum."""
        return IssueType.HIGH_DISK_WRITES

    @property
    def context(self) -> ContextType:
        """Return a ContextType enum."""
        return ContextType.SYSTEM

    @property
    def states(self) -> list[CoreState]:
        """Return a list of valid states when this check can run."""
        return [CoreState.RUNNING]
