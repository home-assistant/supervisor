"""Test fixup app execute start."""

from contextlib import AbstractContextManager, nullcontext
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
    "issue",
    [
        pytest.param(BOOT_FAIL_ISSUE, id="boot_fail"),
        pytest.param(WATCHDOG_RESTART_FAILED_ISSUE, id="watchdog_restart_failed"),
    ],
)
@pytest.mark.parametrize(
    "state", [AppState.STARTED, AppState.STARTUP, AppState.STOPPED]
)
@pytest.mark.usefixtures("path_extern")
async def test_fixup(
    coresys: CoreSys, install_app_ssh: App, issue: Issue, state: AppState
):
    """Test fixup starts app."""
    force_app_state(install_app_ssh, AppState.UNKNOWN)
    app_execute_start = FixupAppExecuteStart(coresys)
    assert app_execute_start.auto is False

    async def mock_start(*args, **kwargs):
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
    "issue",
    [
        pytest.param(BOOT_FAIL_ISSUE, id="boot_fail"),
        pytest.param(WATCHDOG_RESTART_FAILED_ISSUE, id="watchdog_restart_failed"),
    ],
)
@pytest.mark.parametrize(
    "state",
    [
        pytest.param(AppState.ERROR, id="error"),
        pytest.param(AppState.UNKNOWN, id="unknown"),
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

    async def mock_start(*args, **kwargs):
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


@pytest.mark.parametrize(
    ("issue", "expectation", "expected_issues", "expected_suggestions"),
    [
        pytest.param(
            WATCHDOG_RESTART_FAILED_ISSUE,
            pytest.raises(AppsError),
            [WATCHDOG_RESTART_FAILED_ISSUE],
            [EXECUTE_START_SUGGESTION],
            id="watchdog_restart_failed",
        ),
        pytest.param(
            BOOT_FAIL_ISSUE,
            nullcontext(),
            [],
            [],
            id="boot_fail",
        ),
    ],
)
@pytest.mark.usefixtures("path_extern")
async def test_fixup_wait_start_unhealthy(
    coresys: CoreSys,
    install_app_ssh: App,
    issue: Issue,
    expectation: AbstractContextManager[object],
    expected_issues: list[Issue],
    expected_suggestions: list[Suggestion],
):
    """Test fixup behavior when app ends startup unhealthy."""
    force_app_state(install_app_ssh, AppState.UNKNOWN)
    app_execute_start = FixupAppExecuteStart(coresys)

    async def mock_start(*args, **kwargs):
        install_app_ssh._update_state(container_state=ContainerState.UNHEALTHY)  # pylint: disable=protected-access

    coresys.resolution.add_issue(
        issue,
        suggestions=[SuggestionType.EXECUTE_START],
    )
    with (
        patch.object(DockerApp, "run") as run,
        patch.object(App, "_wait_for_startup", new=mock_start),
        patch.object(App, "write_options"),
    ):
        with expectation:
            await app_execute_start()
        run.assert_called_once()

    assert coresys.resolution.issues == expected_issues
    assert coresys.resolution.suggestions == expected_suggestions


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
