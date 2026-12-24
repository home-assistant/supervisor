"""Test check for watchdog restart failed issues."""

from unittest.mock import patch

import pytest

from supervisor.apps.app import App
from supervisor.const import AppState, CoreState
from supervisor.coresys import CoreSys
from supervisor.docker.const import ContainerState
from supervisor.resolution.checks.watchdog_restart_failed import (
    CheckWatchdogRestartFailed,
)
from supervisor.resolution.const import ContextType, IssueType
from supervisor.resolution.data import Issue

from tests.common import force_app_state
from tests.const import TEST_ADDON_SLUG

_ISSUE = Issue(
    IssueType.WATCHDOG_RESTART_FAILED,
    ContextType.ADDON,
    reference=TEST_ADDON_SLUG,
)


async def test_base(coresys: CoreSys) -> None:
    """Test check basics."""
    check = CheckWatchdogRestartFailed(coresys)
    assert check.slug == "watchdog_restart_failed"
    assert check.enabled


async def test_check_raises_nothing(coresys: CoreSys, install_app_ssh: App) -> None:
    """Test the check leaves raising the repair to the watchdog."""
    install_app_ssh.watchdog = True
    force_app_state(install_app_ssh, AppState.ERROR)
    await coresys.core.set_state(CoreState.RUNNING)

    await CheckWatchdogRestartFailed(coresys)()

    assert coresys.resolution.issues == []


@pytest.mark.parametrize(
    ("app_state", "container_state", "watchdog", "approved"),
    [
        pytest.param(
            AppState.STARTED,
            ContainerState.RUNNING,
            True,
            False,
            id="started_running",
        ),
        pytest.param(
            AppState.STARTED,
            ContainerState.HEALTHY,
            True,
            False,
            id="started_healthy",
        ),
        pytest.param(
            AppState.STOPPED,
            None,
            True,
            True,
            id="stopped_none",
        ),
        pytest.param(
            AppState.STARTED,
            ContainerState.UNHEALTHY,
            True,
            True,
            id="started_unhealthy",
        ),
        pytest.param(
            AppState.ERROR,
            ContainerState.FAILED,
            True,
            True,
            id="error",
        ),
        pytest.param(
            AppState.STOPPED,
            ContainerState.STOPPED,
            True,
            True,
            id="stopped",
        ),
        pytest.param(
            AppState.UNKNOWN,
            ContainerState.UNKNOWN,
            True,
            True,
            id="unknown",
        ),
        pytest.param(
            AppState.STARTUP,
            ContainerState.STARTING,
            True,
            True,
            id="startup",
        ),
        pytest.param(
            AppState.STOPPING,
            ContainerState.RUNNING,
            True,
            True,
            id="stopping",
        ),
        pytest.param(
            AppState.ERROR,
            ContainerState.FAILED,
            False,
            False,
            id="watchdog_disabled",
        ),
    ],
)
async def test_approve(
    coresys: CoreSys,
    install_app_ssh: App,
    app_state: AppState,
    container_state: ContainerState | None,
    watchdog: bool,
    approved: bool,
) -> None:
    """Test the repair stays only while the app is still down or unhealthy."""
    install_app_ssh.watchdog = watchdog
    force_app_state(install_app_ssh, app_state)
    install_app_ssh._container_state = container_state  # pylint: disable=protected-access

    check = CheckWatchdogRestartFailed(coresys)
    assert await check.approve_check(_ISSUE) is approved


@pytest.mark.parametrize(
    "issue",
    [
        pytest.param(
            Issue(IssueType.WATCHDOG_RESTART_FAILED, ContextType.ADDON),
            id="no_reference",
        ),
        pytest.param(_ISSUE, id="uninstalled"),
    ],
)
async def test_approve_unknown_app(coresys: CoreSys, issue: Issue) -> None:
    """Test the repair is dropped if it matches no installed app."""
    assert await CheckWatchdogRestartFailed(coresys).approve_check(issue) is False


async def test_dismissed_on_healthcheck_when_recovered(
    coresys: CoreSys, install_app_ssh: App
) -> None:
    """Test the repair is dismissed on check run once the app recovers."""
    install_app_ssh.watchdog = True
    force_app_state(install_app_ssh, AppState.ERROR)
    coresys.resolution.add_issue(_ISSUE)
    await coresys.core.set_state(CoreState.RUNNING)

    check = CheckWatchdogRestartFailed(coresys)
    await check()
    assert _ISSUE in coresys.resolution.issues

    force_app_state(install_app_ssh, AppState.STARTED)
    # force_app_state auto-dismissed the issue via _update_state; re-add to test approve_check
    coresys.resolution.add_issue(_ISSUE)
    assert _ISSUE in coresys.resolution.issues
    await check()
    assert _ISSUE not in coresys.resolution.issues


async def test_did_run(coresys: CoreSys) -> None:
    """Test that the check ran as expected."""
    check = CheckWatchdogRestartFailed(coresys)
    should_run = check.states
    should_not_run = [state for state in CoreState if state not in should_run]
    assert should_run == [CoreState.RUNNING]
    assert len(should_not_run) != 0

    with patch.object(
        CheckWatchdogRestartFailed, "run_check", return_value=None
    ) as run:
        for state in should_run:
            await coresys.core.set_state(state)
            await check()
            run.assert_called_once()
            run.reset_mock()

        for state in should_not_run:
            await coresys.core.set_state(state)
            await check()
            run.assert_not_called()
            run.reset_mock()
