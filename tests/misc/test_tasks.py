"""Test scheduled tasks."""

import asyncio
from collections.abc import AsyncGenerator
from shutil import copy
from typing import Any
from unittest.mock import ANY, AsyncMock, Mock, PropertyMock, call, patch

from aiodocker.containers import DockerContainer
from awesomeversion import AwesomeVersion
import pytest

from supervisor.apps.app import App
from supervisor.apps.const import AppOperation, AppOperationInitiator
from supervisor.const import (
    ATTR_VERSION_TIMESTAMP,
    AppState,
    CoreState,
    FeatureFlag,
    Folder,
)
from supervisor.coresys import CoreSys
from supervisor.docker.interface import DockerInterface
from supervisor.exceptions import HomeAssistantError
from supervisor.homeassistant.api import HomeAssistantAPI
from supervisor.homeassistant.const import LANDINGPAGE
from supervisor.homeassistant.core import HomeAssistantCore
from supervisor.misc.tasks import Tasks
from supervisor.plugins.dns import PluginDns
from supervisor.supervisor import Supervisor

from tests.common import MockResponse, force_app_state, get_fixture_path

# pylint: disable=protected-access


@pytest.fixture(name="tasks")
async def fixture_tasks(
    coresys: CoreSys, container: DockerContainer
) -> AsyncGenerator[Tasks]:
    """Return task manager."""
    coresys.homeassistant.watchdog = True
    coresys.homeassistant.version = AwesomeVersion("2023.12.0")
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    return Tasks(coresys)


async def test_watchdog_homeassistant_api(
    tasks: Tasks, caplog: pytest.LogCaptureFixture
):
    """Test watchdog of homeassistant api."""
    with (
        patch.object(HomeAssistantAPI, "check_api_state", return_value=False),
        patch.object(HomeAssistantCore, "restart") as restart,
    ):
        await tasks._watchdog_homeassistant_api()

        restart.assert_not_called()
        assert "Watchdog missed an Home Assistant Core API response." in caplog.text
        assert (
            "Watchdog missed 2 Home Assistant Core API responses in a row. Restarting Home Assistant Core API!"
            not in caplog.text
        )

        caplog.clear()
        await tasks._watchdog_homeassistant_api()

        restart.assert_called_once()
        assert "Watchdog missed an Home Assistant Core API response." not in caplog.text
        assert (
            "Watchdog missed 2 Home Assistant Core API responses in a row. Restarting Home Assistant Core!"
            in caplog.text
        )


async def test_watchdog_homeassistant_api_off(tasks: Tasks, coresys: CoreSys):
    """Test watchdog of homeassistant api does not run when disabled."""
    coresys.homeassistant.watchdog = False

    with (
        patch.object(HomeAssistantAPI, "check_api_state", return_value=False),
        patch.object(HomeAssistantCore, "restart") as restart,
    ):
        await tasks._watchdog_homeassistant_api()
        await tasks._watchdog_homeassistant_api()
        restart.assert_not_called()


@pytest.mark.parametrize(
    ("api_up", "error_state"),
    [
        pytest.param(False, True, id="api_down_keeps_error_state"),
        pytest.param(True, False, id="api_up_clears_error_state"),
    ],
)
async def test_watchdog_homeassistant_api_error_state(
    tasks: Tasks, coresys: CoreSys, api_up: bool, error_state: bool
):
    """Test watchdog of homeassistant api in error state.

    It does not restart Core and clears the error state once Core responds.
    """
    coresys.homeassistant.core._error_state = True

    with (
        patch.object(HomeAssistantAPI, "check_api_state", return_value=api_up),
        patch.object(HomeAssistantCore, "restart") as restart,
    ):
        await tasks._watchdog_homeassistant_api()
        await tasks._watchdog_homeassistant_api()
        restart.assert_not_called()

    assert coresys.homeassistant.error_state is error_state


async def _block_forever(**_: Any) -> None:
    """Never return, like a Core job that is still running."""
    await asyncio.Event().wait()


async def test_watchdog_homeassistant_api_keeps_error_state_during_core_job(
    tasks: Tasks, coresys: CoreSys
):
    """Test a Core job started during the API check keeps the error state."""
    core = coresys.homeassistant.core
    core._error_state = True
    job_tasks: list[asyncio.Task] = []

    async def check_api_state(*_: Any) -> bool:
        job_tasks.append(asyncio.create_task(core.stop()))
        await asyncio.wait(job_tasks, timeout=0.1)
        return True

    with (
        patch.object(DockerInterface, "stop", side_effect=_block_forever),
        patch.object(HomeAssistantAPI, "check_api_state", new=check_api_state),
    ):
        await tasks._watchdog_homeassistant_api()
        job_tasks[0].cancel()

    assert coresys.homeassistant.error_state is True


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_update_keeps_rollback_after_recovered_startup(
    tasks: Tasks, coresys: CoreSys
):
    """Test update can roll back once Core recovered from a startup timeout."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.homeassistant.core._error_state = True

    with patch.object(HomeAssistantAPI, "check_api_state", return_value=True):
        await tasks._watchdog_homeassistant_api()

    with (
        patch.object(DockerInterface, "update") as update,
        patch.object(DockerInterface, "is_running", return_value=True),
        patch.object(
            DockerInterface,
            "version",
            new=PropertyMock(return_value=AwesomeVersion("2023.12.0")),
        ),
        patch.object(HomeAssistantAPI, "get_config", side_effect=HomeAssistantError),
    ):
        await coresys.homeassistant.core.update(AwesomeVersion("2024.1.0"))

    assert update.call_args_list == [
        call(AwesomeVersion("2024.1.0"), image=ANY),
        call(AwesomeVersion("2023.12.0"), image=ANY),
    ]


async def test_watchdog_homeassistant_api_landing_page(tasks: Tasks, coresys: CoreSys):
    """Test watchdog of homeassistant api does not monitor landing page."""
    coresys.homeassistant.version = LANDINGPAGE

    with (
        patch.object(HomeAssistantAPI, "check_api_state", return_value=False),
        patch.object(HomeAssistantCore, "restart") as restart,
    ):
        await tasks._watchdog_homeassistant_api()
        await tasks._watchdog_homeassistant_api()
        restart.assert_not_called()


async def test_watchdog_homeassistant_api_not_running(
    tasks: Tasks, container: DockerContainer
):
    """Test watchdog of homeassistant api does not monitor when home assistant not running."""
    container.show.return_value["State"]["Status"] = "stopped"
    container.show.return_value["State"]["Running"] = False

    with (
        patch.object(HomeAssistantAPI, "check_api_state", return_value=False),
        patch.object(HomeAssistantCore, "restart") as restart,
    ):
        await tasks._watchdog_homeassistant_api()
        await tasks._watchdog_homeassistant_api()
        restart.assert_not_called()


async def test_watchdog_homeassistant_api_reanimation_limit(
    tasks: Tasks, caplog: pytest.LogCaptureFixture, capture_exception: Mock
):
    """Test watchdog of homeassistant api stops after max reanimation failures."""
    with (
        patch.object(HomeAssistantAPI, "check_api_state", return_value=False),
        patch.object(
            HomeAssistantCore, "restart", side_effect=(err := HomeAssistantError())
        ) as restart,
        patch.object(HomeAssistantCore, "rebuild", side_effect=err) as rebuild,
    ):
        for _ in range(5):
            await tasks._watchdog_homeassistant_api()
            restart.assert_not_called()

            await tasks._watchdog_homeassistant_api()
            restart.assert_called_once_with()
            assert "Home Assistant watchdog reanimation failed!" in caplog.text

            rebuild.assert_not_called()
            restart.reset_mock()

        capture_exception.assert_called_once_with(err)

        # Next time it should try safe mode
        caplog.clear()
        await tasks._watchdog_homeassistant_api()
        rebuild.assert_not_called()

        await tasks._watchdog_homeassistant_api()

        rebuild.assert_called_once_with(safe_mode=True)
        restart.assert_not_called()
        assert (
            "Watchdog cannot reanimate Home Assistant Core, failed all 5 attempts. Restarting into safe mode"
            in caplog.text
        )
        assert (
            "Safe mode restart failed. Watchdog cannot bring Home Assistant online."
            in caplog.text
        )

        # After safe mode has failed too, no more restart attempts
        rebuild.reset_mock()
        caplog.clear()
        await tasks._watchdog_homeassistant_api()
        assert "Watchdog missed an Home Assistant Core API response." in caplog.text

        caplog.clear()
        await tasks._watchdog_homeassistant_api()
        assert not caplog.text
        restart.assert_not_called()
        rebuild.assert_not_called()


@pytest.mark.usefixtures("path_extern", "tmp_supervisor_data")
async def test_core_backup_cleanup(tasks: Tasks, coresys: CoreSys):
    """Test core backup task cleans up old backup files."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    # Put an old and new backup in folder
    copy(get_fixture_path("backup_example.tar"), coresys.config.path_core_backup)
    await coresys.backups.reload()
    assert (old_backup := coresys.backups.get("7fed74c8"))
    new_backup = await coresys.backups.do_backup_partial(
        name="test", folders=[Folder.SSL], location=".cloud_backup"
    )

    old_tar = old_backup.tarfile
    new_tar = new_backup.tarfile
    # pylint: disable-next=protected-access
    await tasks._core_backup_cleanup()

    assert coresys.backups.get(new_backup.slug)
    assert not coresys.backups.get("7fed74c8")
    assert new_tar.exists()
    assert not old_tar.exists()


@pytest.mark.usefixtures("no_job_throttle")
async def test_update_dns_skipped_when_auto_update_disabled(
    tasks: Tasks, coresys: CoreSys
):
    """Test plugin auto-update task is skipped when auto update is disabled."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.updater.auto_update = False

    with patch.object(PluginDns, "update") as update:
        await tasks._update_dns()
        update.assert_not_called()


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
async def test_scheduled_reload_updater_triggers_one_supervisor_update(
    tasks: Tasks, coresys: CoreSys, mock_update_data: MockResponse
):
    """Test the scheduled updater reload triggers exactly one supervisor update."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    await coresys.core.set_state(CoreState.RUNNING)

    # Make version data show a newer supervisor version
    version_data = await mock_update_data.text()
    mock_update_data.update_text(version_data.replace("2024.10.0", "2024.10.1"))

    with (
        patch.object(
            Supervisor,
            "version",
            new=PropertyMock(return_value=AwesomeVersion("2024.10.0")),
        ),
        patch.object(Supervisor, "update") as update,
    ):
        await tasks.load()
        update.assert_not_called()

        # Advance the event loop clock by 24h+ so scheduled tasks fire.
        # Patching loop.time makes all call_later callbacks appear due;
        # a tiny real sleep lets _run_once re-evaluate and execute them.
        loop = asyncio.get_event_loop()
        original_time = loop.time
        loop.time = lambda: original_time() + 86401

        try:
            # Busy-wait until call_later callbacks fire and create jobs
            while not any(t.job and not t.job.done() for t in coresys.scheduler._tasks):
                await asyncio.sleep(0)

            # Wait for all scheduler-created tasks to finish
            pending = [
                t.job for t in coresys.scheduler._tasks if t.job and not t.job.done()
            ]
            await asyncio.gather(*pending)

            async with asyncio.timeout(5):
                while not update.called:
                    await asyncio.sleep(0)

            # Verify update was triggered exactly once
            update.assert_called_once()
        finally:
            loop.time = original_time

    await coresys.scheduler.shutdown()


@pytest.mark.usefixtures("tmp_supervisor_data")
@pytest.mark.parametrize(
    ("websocket_v2_enabled", "expected_message_type", "expected_slug_key"),
    [(False, "hassio/update/addon", "addon"), (True, "hassio/update/app", "app")],
)
async def test_update_apps_auto_update_success(
    tasks: Tasks,
    ha_ws_client: AsyncMock,
    install_app_example: App,
    websocket_v2_enabled: bool,
    expected_message_type: str,
    expected_slug_key: str,
):
    """Test that an eligible app is auto-updated via websocket command."""
    await tasks.sys_core.set_state(CoreState.RUNNING)
    tasks.sys_config.set_feature_flag(
        FeatureFlag.SUPERVISOR_WEBSOCKET_V2_API, websocket_v2_enabled
    )

    # Set up the app as eligible for auto-update
    install_app_example.auto_update = True
    install_app_example.data_store[ATTR_VERSION_TIMESTAMP] = 0
    with patch.object(
        App, "version", new=PropertyMock(return_value=AwesomeVersion("1.0"))
    ):
        assert install_app_example.need_update is True
        assert install_app_example.auto_update_available is True

        # Make sure all job events from installing the app are cleared
        ha_ws_client.async_send_command.reset_mock()

        # pylint: disable-next=protected-access
        await tasks._update_apps()

        ha_ws_client.async_send_command.assert_any_call(
            {
                "type": expected_message_type,
                expected_slug_key: install_app_example.slug,
                "backup": True,
            }
        )


def _mock_watchdog_app(slug: str, responses: list[bool]) -> Mock:
    """Return a started app with watchdog enabled and given application responses."""
    restart_done = asyncio.get_running_loop().create_future()
    restart_done.set_result(None)
    return Mock(
        spec=App,
        slug=slug,
        watchdog=True,
        state=AppState.STARTED,
        in_progress=False,
        watchdog_application=AsyncMock(side_effect=responses),
        restart=AsyncMock(return_value=restart_done),
    )


@pytest.mark.parametrize(
    ("responses", "restarted"),
    [
        pytest.param([False, False], True, id="two_misses_in_a_row"),
        pytest.param([False, True, False], False, id="miss_respond_miss"),
    ],
)
async def test_watchdog_app_application_retry_counter(
    tasks: Tasks, coresys: CoreSys, responses: list[bool], restarted: bool
):
    """Test app watchdog only restarts after consecutive missed responses."""
    app = _mock_watchdog_app("local_test", responses)
    coresys.apps.local = {app.slug: app}

    for _ in responses:
        await tasks._watchdog_app_application()

    assert app.restart.called is restarted


async def test_watchdog_app_application_first_miss_checks_other_apps(
    tasks: Tasks, coresys: CoreSys
):
    """Test a first missed response does not skip checking the remaining apps."""
    app_1 = _mock_watchdog_app("local_test_1", [False])
    app_2 = _mock_watchdog_app("local_test_2", [False])
    coresys.apps.local = {app_1.slug: app_1, app_2.slug: app_2}

    await tasks._watchdog_app_application()

    app_1.watchdog_application.assert_awaited_once()
    app_2.watchdog_application.assert_awaited_once()
    assert tasks._cache == {app_1.slug: 1, app_2.slug: 1}


async def test_watchdog_app_application_restart_initiator(
    tasks: Tasks, install_app_ssh: App
):
    """Test a restart by the application watchdog reports the watchdog started it."""
    install_app_ssh.watchdog = True
    force_app_state(install_app_ssh, AppState.STARTED)
    tasks._cache[install_app_ssh.slug] = 1
    operations: list[dict[str, Any] | None] = []

    async def mock_stop(*args: Any, **kwargs: Any) -> None:
        operations.append(install_app_ssh.operation)

    started = asyncio.get_running_loop().create_future()
    started.set_result(None)
    with (
        patch.object(App, "watchdog_application", return_value=False),
        patch.object(DockerInterface, "stop", side_effect=mock_stop),
        patch.object(App, "start", return_value=started),
    ):
        await tasks._watchdog_app_application()

    assert [
        (operation["name"], operation["initiator"]) for operation in operations
    ] == [(AppOperation.RESTARTING, AppOperationInitiator.WATCHDOG)]
