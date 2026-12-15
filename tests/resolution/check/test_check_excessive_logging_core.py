"""Test check for integrations that log excessively."""

from collections import Counter
from unittest.mock import AsyncMock, patch

from supervisor.const import CoreState
from supervisor.coresys import CoreSys
from supervisor.resolution.checks.excessive_logging_core import (
    CheckExcessiveLoggingCore,
)
from supervisor.resolution.const import ContextType, IssueType
from supervisor.resolution.data import Issue


async def test_check(coresys: CoreSys):
    """Test an issue is raised per integration logging at least 1 line/s."""
    await coresys.core.set_state(CoreState.RUNNING)
    counts = Counter(
        {
            ("homeassistant", "zha"): 900,
            ("homeassistant", "zigpy"): 600,
            ("homeassistant", "mqtt"): 599,
            ("homeassistant", None): 5000,
            ("app_local_ssh", "zha"): 5000,
        }
    )
    with patch.object(
        type(coresys.host.logs), "count_log_lines", AsyncMock(return_value=counts)
    ):
        await CheckExcessiveLoggingCore(coresys)()

    assert sorted(issue.reference for issue in coresys.resolution.issues) == [
        "zha",
        "zigpy",
    ]
    assert all(
        issue.type is IssueType.EXCESSIVE_LOGGING and issue.context is ContextType.CORE
        for issue in coresys.resolution.issues
    )


async def test_approve(coresys: CoreSys):
    """Test an issue is kept only while the integration keeps logging too much."""
    check = CheckExcessiveLoggingCore(coresys)
    issue = Issue(IssueType.EXCESSIVE_LOGGING, ContextType.CORE, "zha")
    count_log_lines = AsyncMock(return_value=Counter({("homeassistant", "zha"): 600}))

    with patch.object(type(coresys.host.logs), "count_log_lines", count_log_lines):
        assert await check.approve_check(issue) is True
        count_log_lines.return_value = Counter({("homeassistant", "zha"): 10})
        assert await check.approve_check(issue) is False
