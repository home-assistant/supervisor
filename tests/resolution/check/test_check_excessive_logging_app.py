"""Test check for apps that log excessively."""

from collections import Counter
from unittest.mock import AsyncMock, patch

import pytest

from supervisor.apps.app import App
from supervisor.const import CoreState
from supervisor.coresys import CoreSys
from supervisor.exceptions import HostLogError
from supervisor.resolution.checks.excessive_logging_app import CheckExcessiveLoggingApp
from supervisor.resolution.const import ContextType, IssueType
from supervisor.resolution.data import Issue


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        pytest.param(
            Counter({("app_local_ssh", None): 500, ("app_local_ssh", "sshd"): 100}),
            [Issue(IssueType.EXCESSIVE_LOGGING, ContextType.ADDON, "local_ssh")],
            id="at_threshold",
        ),
        pytest.param(
            Counter({("app_local_ssh", None): 599, ("homeassistant", "zha"): 5000}),
            [],
            id="below_threshold",
        ),
        pytest.param(Counter({("app_other", None): 5000}), [], id="not_installed"),
    ],
)
@pytest.mark.usefixtures("install_app_ssh")
async def test_check(
    coresys: CoreSys, counts: Counter[tuple[str, str | None]], expected: list[Issue]
):
    """Test issues are raised for apps logging at least 1 line/s."""
    await coresys.core.set_state(CoreState.RUNNING)
    with patch.object(
        type(coresys.host.logs), "count_log_lines", AsyncMock(return_value=counts)
    ):
        await CheckExcessiveLoggingApp(coresys)()

    assert coresys.resolution.issues == expected


async def test_approve(coresys: CoreSys, install_app_ssh: App):
    """Test an issue is kept only while the app keeps logging too much."""
    check = CheckExcessiveLoggingApp(coresys)
    issue = Issue(IssueType.EXCESSIVE_LOGGING, ContextType.ADDON, install_app_ssh.slug)
    count_log_lines = AsyncMock(return_value=Counter({("app_local_ssh", None): 600}))

    with patch.object(type(coresys.host.logs), "count_log_lines", count_log_lines):
        assert await check.approve_check(issue) is True
        count_log_lines.return_value = Counter({("app_local_ssh", None): 10})
        assert await check.approve_check(issue) is False
        count_log_lines.side_effect = HostLogError()
        assert await check.approve_check(issue) is False
