"""Test fixup app execute start."""

from typing import Any
from unittest.mock import patch

import pytest

from supervisor.apps.app import App
from supervisor.const import AppState
from supervisor.coresys import CoreSys
from supervisor.docker.app import DockerApp
from supervisor.docker.const import ContainerState
from supervisor.exceptions import AppsError, AppUnknownError, DockerError
from supervisor.resolution.const import ContextType, IssueType, SuggestionType
from supervisor.resolution.data import Issue, Suggestion
from supervisor.resolution.fixups.app_execute_start import FixupAppExecuteStart

from tests.apps.test_manager import BOOT_FAIL_ISSUE
from tests.common import force_app_state

WATCHDOG_RESTART_FAILED_ISSUE = Issue(
    IssueType.WATCHDOG_RESTART_FAILED, ContextType.ADDON, reference="local_ssh"
)
EXECUTE_START_SUGGESTION = Suggestion(
    SuggestionType.EXECUTE_START, ContextType.ADDON, reference="local_ssh"
)


@pytest.mark.parametrize(
    ("issue", "state"),
    [
        pytest.param(BOOT_FAIL_ISSUE, AppState.STARTED, id="boot_fail_started"),
        pytest.param(BOOT_FAIL_ISSUE, AppState.STARTUP, id="boot_fail_startup"),
        pytest.param(BOOT_FAIL_ISSUE, AppState.STOPPED, id="boot_fail_stopped"),
        pytest.param(
            WATCHDOG_RESTART_FAILED_ISSUE,
            AppState.STARTED,
            id="watchdog_restart_failed_started",
        ),
    ],
)
@pytest.mark.usefixtures("path_extern")
async def test_fixup(
    coresys: CoreSys, install_app_ssh: App, issue: Issue, state: AppState
):
    """Test fixup starts app."""
    force_app_state(install_app_ssh, AppState.UNKNOWN)
    app_execute_start = FixupAppExecuteStart(coresys)
    assert app_execute_start.auto is False

    async def mock_start(*args: Any, **kwargs: Any) -> None:
        force_app_state(install_app_ssh, state)

    coresys.resolution.add_issue(
        issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )
    with (
        patch.object(DockerApp, "run") as run,
        patch.object(App, "_wait_for_startup", new=mock_start),
        patch.object(App, "write_options"),
    ):
        await app_execute_start()
        run.assert_called_once()

    assert not coresys.resolution.issues
    assert not coresys.resolution.suggestions


@pytest.mark.parametrize(
    "issue",
    [
        pytest.param(BOOT_FAIL_ISSUE, id="boot_fail"),
        pytest.param(WATCHDOG_RESTART_FAILED_ISSUE, id="watchdog_restart_failed"),
    ],
)
@pytest.mark.usefixtures("path_extern")
async def test_fixup_start_error(coresys: CoreSys, install_app_ssh: App, issue: Issue):
    """Test fixup fails on start app failure."""
    force_app_state(install_app_ssh, AppState.UNKNOWN)
    app_execute_start = FixupAppExecuteStart(coresys)

    coresys.resolution.add_issue(
        issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )
    with (
        patch.object(DockerApp, "run", side_effect=DockerError) as run,
        patch.object(App, "write_options"),
    ):
        with pytest.raises(AppUnknownError):
            await app_execute_start()
        run.assert_called_once()

    assert issue in coresys.resolution.issues
    assert EXECUTE_START_SUGGESTION in coresys.resolution.suggestions


@pytest.mark.parametrize(
    ("issue", "state"),
    [
        pytest.param(BOOT_FAIL_ISSUE, AppState.ERROR, id="boot_fail_error"),
        pytest.param(BOOT_FAIL_ISSUE, AppState.UNKNOWN, id="boot_fail_unknown"),
        pytest.param(
            WATCHDOG_RESTART_FAILED_ISSUE,
            AppState.ERROR,
            id="watchdog_restart_failed_error",
        ),
        pytest.param(
            WATCHDOG_RESTART_FAILED_ISSUE,
            AppState.UNKNOWN,
            id="watchdog_restart_failed_unknown",
        ),
        pytest.param(
            WATCHDOG_RESTART_FAILED_ISSUE,
            AppState.STARTUP,
            id="watchdog_restart_failed_startup",
        ),
        pytest.param(
            WATCHDOG_RESTART_FAILED_ISSUE,
            AppState.STOPPED,
            id="watchdog_restart_failed_stopped",
        ),
        pytest.param(
            WATCHDOG_RESTART_FAILED_ISSUE,
            AppState.STOPPING,
            id="watchdog_restart_failed_stopping",
        ),
    ],
)
@pytest.mark.usefixtures("path_extern")
async def test_fixup_wait_start_failure(
    coresys: CoreSys,
    install_app_ssh: App,
    issue: Issue,
    state: AppState,
):
    """Test fixup fails if app does not complete startup."""
    force_app_state(install_app_ssh, AppState.UNKNOWN)
    app_execute_start = FixupAppExecuteStart(coresys)

    async def mock_start(*args: Any, **kwargs: Any) -> None:
        force_app_state(install_app_ssh, state)

    coresys.resolution.add_issue(
        issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )
    with (
        patch.object(DockerApp, "run") as run,
        patch.object(App, "_wait_for_startup", new=mock_start),
        patch.object(App, "write_options"),
    ):
        with pytest.raises(AppsError):
            await app_execute_start()
        run.assert_called_once()

    assert issue in coresys.resolution.issues
    assert EXECUTE_START_SUGGESTION in coresys.resolution.suggestions


@pytest.mark.usefixtures("path_extern")
async def test_fixup_wait_start_unhealthy_watchdog_fails(
    coresys: CoreSys, install_app_ssh: App
):
    """Test fixup fails when app ends startup unhealthy for watchdog issue."""
    force_app_state(install_app_ssh, AppState.UNKNOWN)
    app_execute_start = FixupAppExecuteStart(coresys)

    async def mock_start(*args: Any, **kwargs: Any) -> None:
        install_app_ssh._update_state(container_state=ContainerState.UNHEALTHY)  # pylint: disable=protected-access

    coresys.resolution.add_issue(
        WATCHDOG_RESTART_FAILED_ISSUE,
        suggestions=[SuggestionType.EXECUTE_START],
    )
    with (
        patch.object(DockerApp, "run") as run,
        patch.object(App, "_wait_for_startup", new=mock_start),
        patch.object(App, "write_options"),
    ):
        with pytest.raises(AppsError):
            await app_execute_start()
        run.assert_called_once()

    assert coresys.resolution.issues == [WATCHDOG_RESTART_FAILED_ISSUE]
    assert coresys.resolution.suggestions == [EXECUTE_START_SUGGESTION]


@pytest.mark.usefixtures("path_extern")
async def test_fixup_wait_start_unhealthy_boot_fail_succeeds(
    coresys: CoreSys, install_app_ssh: App
):
    """Test fixup succeeds when app ends startup unhealthy for boot fail issue."""
    force_app_state(install_app_ssh, AppState.UNKNOWN)
    app_execute_start = FixupAppExecuteStart(coresys)

    async def mock_start(*args: Any, **kwargs: Any) -> None:
        install_app_ssh._update_state(container_state=ContainerState.UNHEALTHY)  # pylint: disable=protected-access

    coresys.resolution.add_issue(
        BOOT_FAIL_ISSUE,
        suggestions=[SuggestionType.EXECUTE_START],
    )
    with (
        patch.object(DockerApp, "run") as run,
        patch.object(App, "_wait_for_startup", new=mock_start),
        patch.object(App, "write_options"),
    ):
        await app_execute_start()
        run.assert_called_once()

    assert not coresys.resolution.issues
    assert not coresys.resolution.suggestions


@pytest.mark.parametrize(
    "issue",
    [
        pytest.param(BOOT_FAIL_ISSUE, id="boot_fail"),
        pytest.param(WATCHDOG_RESTART_FAILED_ISSUE, id="watchdog_restart_failed"),
    ],
)
async def test_fixup_no_app(coresys: CoreSys, issue: Issue):
    """Test fixup dismisses if app is missing."""
    app_execute_start = FixupAppExecuteStart(coresys)

    coresys.resolution.add_issue(
        issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )
    with (
        patch.object(DockerApp, "run") as run,
        patch.object(App, "write_options"),
    ):
        await app_execute_start()
        run.assert_not_called()

    assert not coresys.resolution.issues
    assert not coresys.resolution.suggestions


@pytest.mark.usefixtures("path_extern")
async def test_fixup_wait_start_watchdog_auto_dismissed_then_stopped(
    coresys: CoreSys, install_app_ssh: App
):
    """Test fixup still fails if watchdog issue cleared mid-start before stopping."""
    force_app_state(install_app_ssh, AppState.UNKNOWN)
    app_execute_start = FixupAppExecuteStart(coresys)

    async def mock_start(*args: Any, **kwargs: Any) -> None:
        install_app_ssh._update_state(container_state=ContainerState.RUNNING)  # pylint: disable=protected-access
        install_app_ssh._update_state(container_state=ContainerState.STOPPED)  # pylint: disable=protected-access

    coresys.resolution.add_issue(
        WATCHDOG_RESTART_FAILED_ISSUE,
        suggestions=[SuggestionType.EXECUTE_START],
    )
    with (
        patch.object(DockerApp, "run") as run,
        patch.object(App, "_wait_for_startup", new=mock_start),
        patch.object(App, "write_options"),
    ):
        with pytest.raises(AppsError):
            await app_execute_start()
        run.assert_called_once()

    assert not coresys.resolution.issues
    assert not coresys.resolution.suggestions
