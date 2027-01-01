"""Test BackupManager class."""

import asyncio
from collections.abc import Callable
import errno
from functools import partial
from pathlib import Path
from shutil import copy, rmtree
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, PropertyMock, patch

from aiodocker.containers import DockerContainer
from awesomeversion import AwesomeVersion
from dbus_fast import DBusError
import pytest

from supervisor.apps.app import App
from supervisor.apps.const import AppBackupMode
from supervisor.apps.model import AppModel
from supervisor.backups.backup import Backup, BackupLocation, SecureTarArchive
from supervisor.backups.const import LOCATION_TYPE, BackupJobStage, BackupType
from supervisor.backups.manager import BackupManager
from supervisor.const import AppState, CoreState, Folder
from supervisor.coresys import CoreSys
from supervisor.dbus.const import UnitActiveState
from supervisor.docker.app import DockerApp
from supervisor.docker.const import ContainerState
from supervisor.docker.homeassistant import DockerHomeAssistant
from supervisor.docker.monitor import DockerContainerStateEvent
from supervisor.exceptions import (
    AppsError,
    BackupError,
    BackupFileExistError,
    BackupFileNotFoundError,
    BackupFreezeNotInitiatedByAPIError,
    BackupInvalidError,
    BackupJobError,
    BackupMountDownError,
    BackupPermissionError,
    BackupSupervisorUpdateInProgressError,
    BackupSupervisorVersionError,
    DockerError,
    JobConditionException,
    MountError,
)
from supervisor.homeassistant.api import HomeAssistantAPI
from supervisor.homeassistant.const import WSType
from supervisor.homeassistant.core import HomeAssistantCore
from supervisor.homeassistant.module import HomeAssistant
from supervisor.jobs import JobSchedulerOptions
from supervisor.jobs.const import JobCondition
from supervisor.mounts.manager import MountManager
from supervisor.mounts.mount import Mount
from supervisor.resolution.const import UnhealthyReason
from supervisor.supervisor import Supervisor
from supervisor.utils.json import read_json_file, write_json_file

from tests.common import force_app_state, get_fixture_path
from tests.const import TEST_ADDON_SLUG
from tests.dbus_service_mocks.base import DBusServiceMock
from tests.dbus_service_mocks.systemd import Systemd as SystemdService
from tests.dbus_service_mocks.systemd_unit import SystemdUnit as SystemdUnitService


async def test_do_backup_full(coresys: CoreSys, backup_mock, install_app_ssh):
    """Test creating Backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    manager = await BackupManager(coresys).load_config()

    # backup_mock fixture causes Backup() to be a MagicMock
    backup_instance: MagicMock = await manager.do_backup_full()

    # Check Backup has been created without password
    assert backup_instance.new.call_args[0][2] == BackupType.FULL
    assert backup_instance.new.call_args[0][3] is None
    assert backup_instance.new.call_args[0][4] is True

    backup_instance.store_homeassistant.assert_called_once()
    backup_instance.store_repositories.assert_called_once()

    backup_instance.store_apps.assert_called_once()
    assert install_app_ssh in backup_instance.store_apps.call_args[0][0]

    backup_instance.store_folders.assert_called_once()
    assert len(backup_instance.store_folders.call_args[0][0]) == 4

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.parametrize(
    ("filename", "filename_expected"),
    [("../my file.tar", "/data/backup/my file.tar"), (None, "/data/backup/{}.tar")],
)
async def test_do_backup_full_with_filename(
    coresys: CoreSys, filename: str, filename_expected: str, backup_mock
):
    """Test creating Backup with a specific file name."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    manager = await BackupManager(coresys).load_config()

    # backup_mock fixture causes Backup() to be a MagicMock
    await manager.do_backup_full(filename=filename)

    slug = backup_mock.call_args[0][2]
    assert str(backup_mock.call_args[0][1]) == filename_expected.format(slug)

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("backup_mock")
async def test_do_backup_full_uncompressed(coresys: CoreSys, install_app_ssh: App):
    """Test creating Backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    manager = await BackupManager(coresys).load_config()

    # backup_mock fixture causes Backup() to be a MagicMock
    backup_instance: MagicMock = await manager.do_backup_full(compressed=False)

    # Check Backup has been created without password
    assert backup_instance.new.call_args[0][2] == BackupType.FULL
    assert backup_instance.new.call_args[0][3] is None
    assert backup_instance.new.call_args[0][4] is False

    backup_instance.store_homeassistant.assert_called_once()
    backup_instance.store_repositories.assert_called_once()

    backup_instance.store_apps.assert_called_once()
    assert install_app_ssh in backup_instance.store_apps.call_args[0][0]

    backup_instance.store_folders.assert_called_once()
    assert len(backup_instance.store_folders.call_args[0][0]) == 4
    backup_instance.store_homeassistant.assert_called_once()

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("backup_mock", "install_app_ssh")
async def test_do_backup_partial_minimal(coresys: CoreSys):
    """Test creating minimal partial Backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    manager = await BackupManager(coresys).load_config()

    # backup_mock fixture causes Backup() to be a MagicMock
    backup_instance: MagicMock = await manager.do_backup_partial(homeassistant=False)

    # Check Backup has been created without password
    assert backup_instance.new.call_args[0][2] == BackupType.PARTIAL
    assert backup_instance.new.call_args[0][3] is None
    assert backup_instance.new.call_args[0][4] is True

    backup_instance.store_homeassistant.assert_not_called()
    backup_instance.store_repositories.assert_called_once()

    backup_instance.store_apps.assert_not_called()

    backup_instance.store_folders.assert_not_called()

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("backup_mock", "install_app_ssh")
async def test_do_backup_partial_minimal_uncompressed(coresys: CoreSys):
    """Test creating minimal partial Backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    manager = await BackupManager(coresys).load_config()

    # backup_mock fixture causes Backup() to be a MagicMock
    backup_instance: MagicMock = await manager.do_backup_partial(
        homeassistant=False, compressed=False
    )

    # Check Backup has been created without password
    assert backup_instance.new.call_args[0][2] == BackupType.PARTIAL
    assert backup_instance.new.call_args[0][3] is None
    assert backup_instance.new.call_args[0][4] is False

    backup_instance.store_homeassistant.assert_not_called()
    backup_instance.store_repositories.assert_called_once()

    backup_instance.store_apps.assert_not_called()

    backup_instance.store_folders.assert_not_called()

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("backup_mock")
async def test_do_backup_partial_maximal(coresys: CoreSys, install_app_ssh: App):
    """Test creating maximal partial Backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    manager = await BackupManager(coresys).load_config()

    # backup_mock fixture causes Backup() to be a MagicMock
    backup_instance: MagicMock = await manager.do_backup_partial(
        apps=[TEST_ADDON_SLUG],
        folders=[Folder.SHARE],
        homeassistant=True,
    )

    # Check Backup has been created without password
    assert backup_instance.new.call_args[0][2] == BackupType.PARTIAL
    assert backup_instance.new.call_args[0][3] is None
    assert backup_instance.new.call_args[0][4] is True

    backup_instance.store_homeassistant.assert_called_once()
    backup_instance.store_repositories.assert_called_once()

    backup_instance.store_apps.assert_called_once()
    assert install_app_ssh in backup_instance.store_apps.call_args[0][0]

    backup_instance.store_folders.assert_called_once()
    assert len(backup_instance.store_folders.call_args[0][0]) == 1
    backup_instance.store_homeassistant.assert_called_once()

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("supervisor_internet")
async def test_do_restore_full(
    coresys: CoreSys, full_backup_mock: Backup, install_app_ssh: App
):
    """Test restoring full Backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.homeassistant.core.start = AsyncMock(return_value=None)
    coresys.homeassistant.core.stop = AsyncMock(return_value=None)
    coresys.homeassistant.core.update = AsyncMock(return_value=None)
    install_app_ssh.uninstall = AsyncMock(return_value=None)

    manager = await BackupManager(coresys).load_config()

    backup_instance = full_backup_mock.return_value
    backup_instance.sys_apps = coresys.apps
    backup_instance.remove_delta_apps = partial(
        Backup.remove_delta_apps, backup_instance
    )
    assert await manager.do_restore_full(backup_instance)

    backup_instance.restore_homeassistant.assert_called_once()
    backup_instance.restore_repositories.assert_called_once()

    backup_instance.restore_apps.assert_called_once()
    install_app_ssh.uninstall.assert_not_called()

    backup_instance.restore_folders.assert_called_once()

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("supervisor_internet")
async def test_do_restore_full_different_app(
    coresys: CoreSys, full_backup_mock: Backup, install_app_ssh: App
):
    """Test restoring full Backup with different apps than installed."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.homeassistant.core.start = AsyncMock(return_value=None)
    coresys.homeassistant.core.stop = AsyncMock(return_value=None)
    coresys.homeassistant.core.update = AsyncMock(return_value=None)
    install_app_ssh.uninstall = AsyncMock(return_value=None)

    manager = await BackupManager(coresys).load_config()

    backup_instance = full_backup_mock.return_value
    backup_instance.app_list = ["differentslug"]
    backup_instance.sys_apps = coresys.apps
    backup_instance.remove_delta_apps = partial(
        Backup.remove_delta_apps, backup_instance
    )
    assert await manager.do_restore_full(backup_instance)

    backup_instance.restore_homeassistant.assert_called_once()
    backup_instance.restore_repositories.assert_called_once()

    backup_instance.restore_apps.assert_called_once()
    install_app_ssh.uninstall.assert_called_once()

    backup_instance.restore_folders.assert_called_once()

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("supervisor_internet")
async def test_do_restore_full_removes_delta_apps_after_folder_failure(
    coresys: CoreSys, full_backup_mock: Backup, install_app_ssh: App
):
    """Test full restore still removes apps not in backup if folder restore fails."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.homeassistant.core.start = AsyncMock(return_value=None)
    coresys.homeassistant.core.stop = AsyncMock(return_value=None)
    coresys.homeassistant.core.update = AsyncMock(return_value=None)
    install_app_ssh.uninstall = AsyncMock(return_value=None)

    manager = await BackupManager(coresys).load_config()

    backup_instance = full_backup_mock.return_value
    backup_instance.app_list = ["differentslug"]
    backup_instance.sys_apps = coresys.apps
    backup_instance.restore_folders.return_value = False
    backup_instance.remove_delta_apps = partial(
        Backup.remove_delta_apps, backup_instance
    )
    assert not await manager.do_restore_full(backup_instance)

    backup_instance.restore_folders.assert_called_once()
    install_app_ssh.uninstall.assert_called_once()
    backup_instance.restore_apps.assert_called_once()

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("supervisor_internet", "install_app_ssh")
async def test_do_restore_partial_minimal(
    coresys: CoreSys, partial_backup_mock: Backup
):
    """Test restoring partial Backup minimal."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.homeassistant.core.start = AsyncMock(return_value=None)
    coresys.homeassistant.core.stop = AsyncMock(return_value=None)
    coresys.homeassistant.core.update = AsyncMock(return_value=None)

    manager = await BackupManager(coresys).load_config()

    backup_instance = partial_backup_mock.return_value
    assert await manager.do_restore_partial(backup_instance, homeassistant=False)

    backup_instance.restore_homeassistant.assert_not_called()
    backup_instance.restore_repositories.assert_not_called()

    backup_instance.restore_apps.assert_not_called()

    backup_instance.restore_folders.assert_not_called()

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("supervisor_internet", "tmp_supervisor_data", "path_extern")
async def test_do_restore_partial_encrypted_supervisor_config(coresys: CoreSys):
    """Test restoring mounts and registries from a real encrypted backup.

    The fixture was created by Supervisor with a password set and only contains
    supervisor.tar.gz. Regression test for #7213.
    """
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    copy(
        get_fixture_path("backup_example_enc_supervisor.tar"),
        coresys.config.path_backup,
    )
    await coresys.backups.reload()
    assert (backup := coresys.backups.get("fd244f04"))
    assert backup.protected

    assert not coresys.mounts.mounts
    assert not coresys.docker.config.registries

    with (
        patch.object(
            Supervisor,
            "version",
            new=PropertyMock(return_value=AwesomeVersion("2026.09.0")),
        ),
        patch.object(
            MountManager,
            "restore_mount",
            return_value=coresys.create_task(asyncio.sleep(0)),
        ) as restore_mount,
    ):
        assert await coresys.backups.do_restore_partial(backup, password="test123")

    restore_mount.assert_called_once()
    mount = restore_mount.call_args[0][0]
    assert mount.name == "backup_share"
    assert mount.server == "192.168.1.10"
    assert mount.share == "backups"
    assert mount.username == "hass"
    assert mount.password == "cifs_secret"
    assert coresys.docker.config.registries["ghcr.io"] == {
        "username": "user",
        "password": "registry_secret",
    }


@pytest.mark.usefixtures("supervisor_internet")
async def test_do_restore_partial_maximal(
    coresys: CoreSys, partial_backup_mock: Backup
):
    """Test restoring partial Backup minimal."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.homeassistant.core.start = AsyncMock(return_value=None)
    coresys.homeassistant.core.stop = AsyncMock(return_value=None)
    coresys.homeassistant.core.update = AsyncMock(return_value=None)

    manager = await BackupManager(coresys).load_config()

    backup_instance = partial_backup_mock.return_value
    assert await manager.do_restore_partial(
        backup_instance,
        apps=[TEST_ADDON_SLUG],
        folders=[Folder.SHARE],
        homeassistant=True,
    )

    backup_instance.restore_homeassistant.assert_called_once()
    backup_instance.restore_repositories.assert_called_once()

    backup_instance.restore_apps.assert_called_once()

    backup_instance.restore_folders.assert_called_once()
    backup_instance.restore_homeassistant.assert_called_once()

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("supervisor_internet")
async def test_fail_invalid_full_backup(
    coresys: CoreSys,
    full_backup_mock: MagicMock,
    partial_backup_mock: MagicMock,
):
    """Test restore fails with invalid backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    manager = await BackupManager(coresys).load_config()

    with pytest.raises(BackupInvalidError):
        await manager.do_restore_full(partial_backup_mock.return_value)

    backup_instance = full_backup_mock.return_value
    backup_instance.all_locations[None].protected = True
    backup_instance.validate_backup.side_effect = BackupInvalidError()

    with pytest.raises(BackupInvalidError):
        await manager.do_restore_full(backup_instance)


@pytest.mark.usefixtures("supervisor_internet")
async def test_fail_invalid_partial_backup(
    coresys: CoreSys, partial_backup_mock: MagicMock
):
    """Test restore fails with invalid backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    manager = await BackupManager(coresys).load_config()

    backup_instance = partial_backup_mock.return_value
    backup_instance.all_locations[None].protected = True
    backup_instance.validate_backup.side_effect = BackupInvalidError()

    with pytest.raises(BackupInvalidError):
        await manager.do_restore_partial(backup_instance)

    backup_instance.all_locations[None].protected = False
    backup_instance.homeassistant = None

    with pytest.raises(BackupInvalidError):
        await manager.do_restore_partial(backup_instance, homeassistant=True)


@pytest.mark.usefixtures("supervisor_internet")
@pytest.mark.parametrize("restore_method", ["do_restore_full", "do_restore_partial"])
async def test_restore_fails_supervisor_version_auto_update_disabled(
    coresys: CoreSys,
    full_backup_mock: MagicMock,
    restore_method: str,
):
    """Test restoring a backup from a newer Supervisor raises when auto update is off."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.updater.auto_update = False

    manager = await BackupManager(coresys).load_config()
    backup_instance = full_backup_mock.return_value
    backup_instance.supervisor_version = "2022.08.4"

    with (
        patch.object(
            type(coresys.supervisor),
            "version",
            new=PropertyMock(return_value="2022.08.3"),
        ),
        patch.object(type(coresys.updater), "reload", new=AsyncMock()) as reload,
        pytest.raises(BackupSupervisorVersionError) as exc_info,
    ):
        await getattr(manager, restore_method)(backup_instance)

    assert exc_info.value.status == 400
    assert (
        "Backup was made on supervisor version 2022.08.4, can't restore on "
        "2022.08.3. Must update supervisor first." in str(exc_info.value)
    )
    reload.assert_not_called()


@pytest.mark.usefixtures("supervisor_internet")
@pytest.mark.parametrize("restore_method", ["do_restore_full", "do_restore_partial"])
async def test_restore_fails_supervisor_version_auto_update_already_in_progress(
    coresys: CoreSys,
    full_backup_mock: MagicMock,
    restore_method: str,
):
    """Test restore raises update-in-progress without reloading if update is already known."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.updater.auto_update = True

    manager = await BackupManager(coresys).load_config()
    backup_instance = full_backup_mock.return_value
    backup_instance.supervisor_version = "2022.08.4"

    update_task = MagicMock()
    update_task.done.return_value = False

    with (
        patch.object(
            type(coresys.supervisor),
            "version",
            new=PropertyMock(return_value="2022.08.3"),
        ),
        patch.object(
            type(coresys.supervisor),
            "need_update",
            new=PropertyMock(return_value=True),
        ),
        patch.object(type(coresys.updater), "reload", new=AsyncMock()) as reload,
        patch.object(
            type(coresys.supervisor),
            "auto_update_supervisor",
            new=AsyncMock(return_value=update_task),
        ) as auto_update_supervisor,
        pytest.raises(BackupSupervisorUpdateInProgressError) as exc_info,
    ):
        await getattr(manager, restore_method)(backup_instance)

    assert exc_info.value.status == 503
    assert (
        "Backup was made on supervisor version 2022.08.4, can't restore on "
        "2022.08.3. Update is in-progress, try again after it completes."
        in str(exc_info.value)
    )
    reload.assert_not_called()
    auto_update_supervisor.assert_called_once()


@pytest.mark.usefixtures("supervisor_internet")
@pytest.mark.parametrize("restore_method", ["do_restore_full", "do_restore_partial"])
async def test_restore_fails_supervisor_version_auto_update_found_on_reload(
    coresys: CoreSys,
    full_backup_mock: MagicMock,
    restore_method: str,
):
    """Test restore reloads updater and raises update-in-progress if an update is kicked off."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.updater.auto_update = True

    manager = await BackupManager(coresys).load_config()
    backup_instance = full_backup_mock.return_value
    backup_instance.supervisor_version = "2022.08.4"

    update_task = MagicMock()
    update_task.done.return_value = False

    fetch_task = asyncio.get_running_loop().create_future()
    fetch_task.set_result(None)

    with (
        patch.object(
            type(coresys.supervisor),
            "version",
            new=PropertyMock(return_value="2022.08.3"),
        ),
        patch.object(
            type(coresys.supervisor),
            "need_update",
            new=PropertyMock(return_value=False),
        ),
        patch.object(
            type(coresys.updater), "fetch_data", new=AsyncMock(return_value=fetch_task)
        ) as fetch_data,
        patch.object(
            type(coresys.supervisor),
            "auto_update_supervisor",
            new=AsyncMock(return_value=update_task),
        ) as auto_update_supervisor,
        pytest.raises(BackupSupervisorUpdateInProgressError) as exc_info,
    ):
        await getattr(manager, restore_method)(backup_instance)

    assert exc_info.value.status == 503
    assert (
        "Backup was made on supervisor version 2022.08.4, can't restore on "
        "2022.08.3. Update is in-progress, try again after it completes."
        in str(exc_info.value)
    )
    fetch_data.assert_called_once()
    auto_update_supervisor.assert_called_once()


@pytest.mark.usefixtures("supervisor_internet")
@pytest.mark.parametrize("restore_method", ["do_restore_full", "do_restore_partial"])
async def test_restore_fails_supervisor_version_no_update_available_on_reload(
    coresys: CoreSys,
    full_backup_mock: MagicMock,
    restore_method: str,
):
    """Test restore falls back to version mismatch if reload finds no update available."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.updater.auto_update = True

    manager = await BackupManager(coresys).load_config()
    backup_instance = full_backup_mock.return_value
    backup_instance.supervisor_version = "2022.08.4"

    fetch_task = asyncio.get_running_loop().create_future()
    fetch_task.set_result(None)

    with (
        patch.object(
            type(coresys.supervisor),
            "version",
            new=PropertyMock(return_value="2022.08.3"),
        ),
        patch.object(
            type(coresys.supervisor),
            "need_update",
            new=PropertyMock(return_value=False),
        ),
        patch.object(
            type(coresys.updater), "fetch_data", new=AsyncMock(return_value=fetch_task)
        ) as fetch_data,
        patch.object(
            type(coresys.supervisor),
            "auto_update_supervisor",
            new=AsyncMock(return_value=None),
        ) as auto_update_supervisor,
        pytest.raises(BackupSupervisorVersionError) as exc_info,
    ):
        await getattr(manager, restore_method)(backup_instance)

    assert exc_info.value.status == 400
    assert (
        "Backup was made on supervisor version 2022.08.4, can't restore on "
        "2022.08.3. Must update supervisor first." in str(exc_info.value)
    )
    fetch_data.assert_called_once()
    auto_update_supervisor.assert_called_once()


@pytest.mark.usefixtures("install_app_ssh", "capture_exception")
async def test_backup_error_homeassistant(coresys: CoreSys, backup_mock: MagicMock):
    """Test error collected and file deleted when Home Assistant Core backup fails."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    backup_instance = backup_mock.return_value

    backup_instance.store_homeassistant.side_effect = (
        err := BackupError("Error while storing homeassistant")
    )

    job, backup_task = await coresys.jobs.schedule_job(
        coresys.backups.do_backup_full, JobSchedulerOptions()
    )
    assert await backup_task is None

    assert job.errors[0].type_ is type(err)
    assert job.errors[0].message == str(err)
    assert job.errors[0].stage == BackupJobStage.HOME_ASSISTANT

    backup_instance.tarfile.unlink.assert_called_once()


@pytest.mark.usefixtures("install_app_ssh")
async def test_backup_error_capture(
    coresys: CoreSys, backup_mock: MagicMock, capture_exception: Mock
):
    """Test error captured when backup fails."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    backup_mock.return_value.store_folders.side_effect = (err := OSError())
    backup = await coresys.backups.do_backup_full()

    assert backup is None

    capture_exception.assert_called_once_with(err)


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup_existing_filename_not_deleted(coresys: CoreSys):
    """Test a backup with an existing filename fails without deleting that file."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    existing = coresys.config.path_backup / "nightly.tar"
    existing.write_bytes(b"existing backup")

    job, backup_task = await coresys.jobs.schedule_job(
        partial(coresys.backups.do_backup_full, filename="nightly.tar"),
        JobSchedulerOptions(),
    )
    assert await backup_task is None

    assert existing.read_bytes() == b"existing backup"
    assert job.errors[0].type_ is BackupFileExistError
    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("supervisor_internet")
async def test_restore_error(
    coresys: CoreSys, full_backup_mock: MagicMock, capture_exception: Mock
):
    """Test restoring full Backup with errors."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.homeassistant.core.start = AsyncMock(return_value=None)

    backup_instance = full_backup_mock.return_value
    backup_instance.protected = False
    backup_instance.restore_homeassistant.side_effect = BackupError()
    with pytest.raises(BackupError):
        await coresys.backups.do_restore_full(backup_instance)
    capture_exception.assert_not_called()

    backup_instance.restore_homeassistant.side_effect = (err := DockerError())
    with pytest.raises(BackupError):
        await coresys.backups.do_restore_full(backup_instance)
    capture_exception.assert_called_once_with(err)


@pytest.mark.usefixtures(
    "supervisor_internet",
    "tmp_supervisor_data",
    "path_extern",
    "mount_propagation",
    "mock_is_mount",
)
async def test_backup_media_with_mounts(
    coresys: CoreSys, all_dbus_services: dict[str, DBusServiceMock]
):
    """Test backing up media folder with mounts."""
    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_unit_service: SystemdUnitService = all_dbus_services["systemd_unit"]
    systemd_service.response_get_unit = [
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
    ]

    # Make some normal test files
    (test_file_1 := coresys.config.path_media / "test.txt").touch()
    (test_dir := coresys.config.path_media / "test").mkdir()
    (test_file_2 := coresys.config.path_media / "test" / "inner.txt").touch()

    # Add a media mount
    await coresys.mounts.load()
    await coresys.mounts.create_mount(
        Mount.from_dict(
            coresys,
            {
                "name": "media_test",
                "usage": "media",
                "type": "cifs",
                "server": "test.local",
                "share": "test",
            },
        )
    )
    assert (mount_dir := coresys.config.path_media / "media_test").is_dir()

    # Make a partial backup
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    backup: Backup = await coresys.backups.do_backup_partial(
        "test", folders=[Folder.MEDIA]
    )

    # Remove the mount and wipe the media folder
    systemd_unit_service.active_state = "inactive"
    await coresys.mounts.remove_mount("media_test")
    rmtree(coresys.config.path_media)
    coresys.config.path_media.mkdir()

    # Restore the backup and check that only the test files we made returned
    with patch.object(DockerHomeAssistant, "is_running", return_value=True):
        await coresys.backups.do_restore_partial(backup, folders=[Folder.MEDIA])

    assert test_file_1.exists()
    assert test_dir.is_dir()
    assert test_file_2.exists()
    assert not mount_dir.exists()


@pytest.mark.usefixtures(
    "supervisor_internet",
    "tmp_supervisor_data",
    "path_extern",
    "mount_propagation",
    "mock_is_mount",
)
async def test_backup_media_with_mounts_retains_files(
    coresys: CoreSys, all_dbus_services: dict[str, DBusServiceMock]
):
    """Test backing up media folder with mounts retains mount files."""
    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_unit_service: SystemdUnitService = all_dbus_services["systemd_unit"]
    systemd_unit_service.active_state = "active"
    systemd_service.response_get_unit = [
        # create_mount: no .mount, no .automount
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        # create_mount: post-arm state refresh resolves the new .mount
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        # create_mount: no legacy data mount unit to clean up
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        # folder restore: unmount resolves the .mount after automount stop
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        # folder restore: repair_trigger finds no .automount after the unmount
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        # folder restore: repair's own unmount finds no .mount either
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        # folder restore: re-arm post-arm state refresh
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        # mount config restore: unmount of the replaced mount
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
    ]

    # Add a media mount
    await coresys.mounts.load()
    await coresys.mounts.create_mount(
        Mount.from_dict(
            coresys,
            {
                "name": "media_test",
                "usage": "media",
                "type": "cifs",
                "server": "test.local",
                "share": "test",
            },
        )
    )

    # Make a partial backup
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    backup: Backup = await coresys.backups.do_backup_partial(
        "test", folders=[Folder.MEDIA]
    )

    systemd_service.StopUnit.calls.clear()
    systemd_service.StartTransientUnit.calls.clear()
    # Freeze background activation of the restored mount config — it is
    # exercised by its own tests and would race the call assertions here
    with (
        patch.object(DockerHomeAssistant, "is_running", return_value=True),
        patch.object(MountManager, "_activate_restored_mount"),
    ):
        await coresys.backups.do_restore_partial(backup, folders=[Folder.MEDIA])

    # Restore unmounts the network mount nested inside `media` (stops
    # both the .automount and .mount), then repairs the trigger after
    # writes: repair_trigger sees the .automount is gone, tears down once
    # more (only the .automount stop is dispatched — the .mount is gone
    # too) and arms a fresh transient .automount + aux .mount pair.
    # The backup also carries the mount configuration, so the mount is
    # replaced afterwards: another unmount plus the activation mount.
    assert systemd_service.StopUnit.calls == [
        ("mnt-data-supervisor-media-media_test.automount", "fail"),
        ("mnt-data-supervisor-media-media_test.mount", "fail"),
        ("mnt-data-supervisor-media-media_test.automount", "fail"),
        ("mnt-data-supervisor-media-media_test.automount", "fail"),
        ("mnt-data-supervisor-media-media_test.mount", "fail"),
    ]
    assert systemd_service.StartTransientUnit.calls == [
        ("mnt-data-supervisor-media-media_test.automount", "fail", ANY, ANY)
    ]


@pytest.mark.usefixtures(
    "supervisor_internet",
    "tmp_supervisor_data",
    "path_extern",
    "mount_propagation",
    "mock_is_mount",
)
async def test_folder_restore_repairs_trigger_on_unmount_failure(
    coresys: CoreSys, all_dbus_services: dict[str, DBusServiceMock]
):
    """Test folder restore repairs the automount trigger if unmount fails."""
    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_unit_service: SystemdUnitService = all_dbus_services["systemd_unit"]
    systemd_unit_service.active_state = "active"
    systemd_service.response_get_unit = [
        # create_mount: no .mount, no .automount
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        # create_mount: post-arm state refresh resolves the new .mount
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        # create_mount: no legacy data mount unit to clean up
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
    ]

    # Add a media mount nested inside the folder to be restored
    await coresys.mounts.load()
    await coresys.mounts.create_mount(
        Mount.from_dict(
            coresys,
            {
                "name": "media_test",
                "usage": "media",
                "type": "cifs",
                "server": "test.local",
                "share": "test",
            },
        )
    )

    # Make a partial backup
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    backup: Backup = await coresys.backups.do_backup_partial(
        "test", folders=[Folder.MEDIA]
    )

    # A failed unmount aborts the restore before any file is written, but
    # the finally must still repair the automount trigger so the path does
    # not stay a plain writable directory — and the error must surface
    with (
        patch.object(Mount, "unmount", side_effect=MountError("boom")),
        patch.object(Mount, "repair_trigger") as repair_trigger,
        pytest.raises(MountError),
    ):
        async with backup.open(None):
            # pylint: disable-next=protected-access
            await backup._folder_restore(Folder.MEDIA)

    repair_trigger.assert_awaited_once()


@pytest.mark.usefixtures(
    "supervisor_internet",
    "tmp_supervisor_data",
    "path_extern",
    "mount_propagation",
    "mock_is_mount",
)
async def test_backup_share_with_mounts(
    coresys: CoreSys, all_dbus_services: dict[str, DBusServiceMock]
):
    """Test backing up share folder with mounts."""
    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_unit_service: SystemdUnitService = all_dbus_services["systemd_unit"]
    systemd_unit_service.active_state = [
        "active",
        "active",
        "active",
        "inactive",
        "active",
        "inactive",
    ]
    systemd_service.response_get_unit = [
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
    ]

    # Make some normal test files
    (test_file_1 := coresys.config.path_share / "test.txt").touch()
    (test_dir := coresys.config.path_share / "test").mkdir()
    (test_file_2 := coresys.config.path_share / "test" / "inner.txt").touch()

    # Add a media mount
    await coresys.mounts.load()
    await coresys.mounts.create_mount(
        Mount.from_dict(
            coresys,
            {
                "name": "share_test",
                "usage": "share",
                "type": "cifs",
                "server": "test.local",
                "share": "test",
            },
        )
    )
    assert (mount_dir := coresys.config.path_share / "share_test").is_dir()

    # Make a partial backup
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    backup: Backup = await coresys.backups.do_backup_partial(
        "test", folders=[Folder.SHARE]
    )

    # Remove the mount and wipe the media folder
    await coresys.mounts.remove_mount("share_test")
    rmtree(coresys.config.path_share)
    coresys.config.path_share.mkdir()

    # Restore the backup and check that only the test files we made returned
    with patch.object(DockerHomeAssistant, "is_running", return_value=True):
        await coresys.backups.do_restore_partial(backup, folders=[Folder.SHARE])

    assert test_file_1.exists()
    assert test_dir.is_dir()
    assert test_file_2.exists()
    assert not mount_dir.exists()


@pytest.mark.usefixtures(
    "supervisor_internet",
    "tmp_supervisor_data",
    "path_extern",
    "mount_propagation",
    "mock_is_mount",
)
async def test_full_backup_to_mount(coresys: CoreSys):
    """Test full backup to and restoring from a mount."""
    (marker := coresys.config.path_homeassistant / "test.txt").touch()

    # Add a backup mount
    (mount_dir := coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)
    assert "backup_test" in coresys.backups.backup_locations
    assert coresys.backups.backup_locations["backup_test"] == mount_dir

    # Make a backup and add it to mounts. Confirm it exists in the right place
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    backup: Backup = await coresys.backups.do_backup_full("test", location=mount)
    assert (mount_dir / f"{backup.slug}.tar").exists()

    # Reload and check that backups in mounts are listed
    await coresys.backups.reload()
    assert coresys.backups.get(backup.slug)

    # Remove marker file and restore. Confirm it comes back
    marker.unlink()

    with (
        patch.object(DockerHomeAssistant, "is_running", return_value=True),
        patch.object(
            Backup,
            "restore_supervisor_config",
            new_callable=AsyncMock,
            return_value=(True, []),
        ),
    ):
        await coresys.backups.do_restore_full(backup)

    assert marker.exists()


@pytest.mark.usefixtures(
    "supervisor_internet",
    "tmp_supervisor_data",
    "path_extern",
    "mount_propagation",
    "mock_is_mount",
)
async def test_partial_backup_to_mount(coresys: CoreSys):
    """Test partial backup to and restoring from a mount."""
    (marker := coresys.config.path_homeassistant / "test.txt").touch()

    # Add a backup mount
    (mount_dir := coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)
    assert "backup_test" in coresys.backups.backup_locations
    assert coresys.backups.backup_locations["backup_test"] == mount_dir

    # Make a backup and add it to mounts. Confirm it exists in the right place
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with patch.object(
        HomeAssistant,
        "version",
        new=PropertyMock(return_value=AwesomeVersion("2023.1.1")),
    ):
        backup: Backup = await coresys.backups.do_backup_partial(
            "test", homeassistant=True, location=mount
        )

        assert (mount_dir / f"{backup.slug}.tar").exists()

        # Reload and check that backups in mounts are listed
        await coresys.backups.reload()
        assert coresys.backups.get(backup.slug)

        # Remove marker file and restore. Confirm it comes back
        marker.unlink()

        with (
            patch.object(DockerHomeAssistant, "is_running", return_value=True),
            patch.object(
                Backup,
                "restore_supervisor_config",
                new_callable=AsyncMock,
                return_value=(True, []),
            ),
        ):
            await coresys.backups.do_restore_partial(backup, homeassistant=True)

    assert marker.exists()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern", "mount_propagation")
async def test_backup_to_down_mount_error(coresys: CoreSys, mock_is_mount: MagicMock):
    """Test backup to mount when down raises error."""
    # Add a backup mount
    (mount_dir := coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)
    assert "backup_test" in coresys.backups.backup_locations
    assert coresys.backups.backup_locations["backup_test"] == mount_dir

    # Attempt to make a backup which fails because the probe (statvfs)
    # surfaces the server as unreachable.
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    with patch(
        "supervisor.mounts.mount._probe_mount",
        side_effect=OSError(errno.EHOSTDOWN, "Host is down"),
    ):
        with pytest.raises(BackupMountDownError):
            await coresys.backups.do_backup_full("test", location=mount)
        with pytest.raises(BackupMountDownError):
            await coresys.backups.do_backup_partial(
                "test", location=mount, homeassistant=True
            )


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern", "mount_propagation")
@pytest.mark.parametrize(
    ("probe", "copied", "error_types"),
    [
        pytest.param({"return_value": True}, True, [], id="mount_up"),
        pytest.param(
            {"side_effect": OSError(errno.EHOSTDOWN, "Host is down")},
            False,
            [BackupMountDownError],
            id="mount_unreachable",
        ),
        pytest.param(
            {"return_value": False}, False, [BackupMountDownError], id="not_mounted"
        ),
    ],
)
async def test_backup_copy_to_additional_mount(
    coresys: CoreSys,
    mock_is_mount: MagicMock,
    probe: dict[str, Any],
    copied: bool,
    error_types: list[type[Exception]],
):
    """Test copying a backup to an additional mount location checks the mount."""
    (mount_dir := coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)

    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    mock_is_mount.configure_mock(**probe)

    backup = await coresys.backups.do_backup_partial(
        "test", folders=[Folder.SHARE], additional_locations=[mount]
    )

    assert backup
    assert backup.location is None
    assert ("backup_test" in backup.all_locations) is copied
    assert (mount_dir / f"{backup.slug}.tar").exists() is copied
    job = next(
        job for job in coresys.jobs.jobs if job.name == "backup_copy_to_location"
    )
    assert [error.type_ for error in job.errors] == error_types


@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mount_propagation", "mock_is_mount"
)
async def test_backup_to_local_with_default(coresys: CoreSys):
    """Test making backup to local when a default mount is specified."""
    # Add a default backup mount
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)
    coresys.mounts.default_backup_mount = mount

    # Make a backup for local. Confirm it exists in the right place
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with patch.object(
        HomeAssistant,
        "version",
        new=PropertyMock(return_value=AwesomeVersion("2023.1.1")),
    ):
        backup: Backup = await coresys.backups.do_backup_partial(
            "test", homeassistant=True, location=None
        )

    assert (coresys.config.path_backup / f"{backup.slug}.tar").exists()


@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mount_propagation", "mock_is_mount"
)
async def test_backup_to_default(coresys: CoreSys):
    """Test making backup to default mount."""
    # Add a default backup mount
    (mount_dir := coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)
    coresys.mounts.default_backup_mount = mount

    # Make a backup for default. Confirm it exists in the right place
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with patch.object(
        HomeAssistant,
        "version",
        new=PropertyMock(return_value=AwesomeVersion("2023.1.1")),
    ):
        backup: Backup = await coresys.backups.do_backup_partial(
            "test", homeassistant=True
        )

    assert (mount_dir / f"{backup.slug}.tar").exists()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern", "mount_propagation")
async def test_backup_to_default_mount_down_error(
    coresys: CoreSys, mock_is_mount: MagicMock
):
    """Test making backup to default mount when it is down."""
    # Add a default backup mount
    (coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)
    coresys.mounts.default_backup_mount = mount

    # Attempt to make a backup which fails because the probe (statvfs)
    # surfaces the server as unreachable.
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with (
        patch(
            "supervisor.mounts.mount._probe_mount",
            side_effect=OSError(errno.EHOSTDOWN, "Host is down"),
        ),
        pytest.raises(BackupMountDownError),
    ):
        await coresys.backups.do_backup_partial("test", homeassistant=True)


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern", "mount_propagation")
async def test_load_network_error(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture, mock_is_mount: MagicMock
):
    """Test load of backup manager when there is a network error."""
    (coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)
    caplog.clear()

    # This should not raise, manager should just ignore backup locations with errors
    mock_is_mount.return_value = False
    mock_path = MagicMock()
    mock_path.is_dir.side_effect = OSError("Host is down")
    mock_path.as_posix.return_value = "/data/backup_test"
    with patch.object(Mount, "local_where", new=PropertyMock(return_value=mock_path)):
        await coresys.backups.load()

    assert "Could not list backups from /data/backup_test" in caplog.text


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup_with_healthcheck(
    coresys: CoreSys, install_app_ssh: App, container: DockerContainer
):
    """Test backup of app with healthcheck in cold mode."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    container.show.return_value["Config"] = {"Healthcheck": "exists"}
    install_app_ssh.path_data.mkdir()
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STARTUP

    state_changes: list[AppState] = []
    _container_events_task: asyncio.Task | None = None

    async def container_events():
        nonlocal state_changes
        await asyncio.sleep(0)

        await install_app_ssh.container_state_changed(
            DockerContainerStateEvent(
                name=f"app_{TEST_ADDON_SLUG}",
                state=ContainerState.STOPPED,
                id="abc123",
                time=1,
            )
        )

        state_changes.append(install_app_ssh.state)
        await install_app_ssh.container_state_changed(
            DockerContainerStateEvent(
                name=f"app_{TEST_ADDON_SLUG}",
                state=ContainerState.RUNNING,
                id="abc123",
                time=1,
            )
        )

        state_changes.append(install_app_ssh.state)
        await install_app_ssh.container_state_changed(
            DockerContainerStateEvent(
                name=f"app_{TEST_ADDON_SLUG}",
                state=ContainerState.HEALTHY,
                id="abc123",
                time=1,
            )
        )

    async def container_events_task(*args, **kwargs):
        nonlocal _container_events_task
        _container_events_task = asyncio.create_task(container_events())

    with (
        patch.object(DockerApp, "run", new=container_events_task),
        patch.object(
            AppModel,
            "backup_mode",
            new=PropertyMock(return_value=AppBackupMode.COLD),
        ),
        patch.object(DockerApp, "is_running", side_effect=[True, False, False]),
    ):
        backup = await coresys.backups.do_backup_partial(
            homeassistant=False, apps=["local_ssh"]
        )

    assert backup
    assert state_changes == [AppState.STOPPED, AppState.STARTUP]
    assert install_app_ssh.state == AppState.STARTED
    assert coresys.core.state == CoreState.RUNNING

    await _container_events_task


@pytest.mark.usefixtures("supervisor_internet", "tmp_supervisor_data", "path_extern")
async def test_restore_with_healthcheck(
    coresys: CoreSys, install_app_ssh: App, container: DockerContainer
):
    """Test backup of app with healthcheck in cold mode."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    container.show.return_value["Config"] = {"Healthcheck": "exists"}
    install_app_ssh.path_data.mkdir()
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    await install_app_ssh.load()
    await asyncio.sleep(0)
    assert install_app_ssh.state == AppState.STARTUP

    backup = await coresys.backups.do_backup_partial(
        homeassistant=False, apps=["local_ssh"]
    )
    state_changes: list[AppState] = []
    _container_events_task: asyncio.Task | None = None

    async def container_events():
        nonlocal state_changes

        await install_app_ssh.container_state_changed(
            DockerContainerStateEvent(
                name=f"app_{TEST_ADDON_SLUG}",
                state=ContainerState.STOPPED,
                id="abc123",
                time=1,
            )
        )

        state_changes.append(install_app_ssh.state)
        await install_app_ssh.container_state_changed(
            DockerContainerStateEvent(
                name=f"app_{TEST_ADDON_SLUG}",
                state=ContainerState.RUNNING,
                id="abc123",
                time=1,
            )
        )

        state_changes.append(install_app_ssh.state)
        await install_app_ssh.container_state_changed(
            DockerContainerStateEvent(
                name=f"app_{TEST_ADDON_SLUG}",
                state=ContainerState.HEALTHY,
                id="abc123",
                time=1,
            )
        )

    async def container_events_task(*args, **kwargs):
        nonlocal _container_events_task
        _container_events_task = asyncio.create_task(container_events())

    with (
        patch.object(DockerApp, "run", new=container_events_task),
        patch.object(DockerApp, "is_running", return_value=False),
        patch.object(AppModel, "_validate_availability"),
        patch.object(App, "with_ingress", new=PropertyMock(return_value=False)),
    ):
        await coresys.backups.do_restore_partial(backup, apps=["local_ssh"])

    assert state_changes == [AppState.STOPPED, AppState.STARTUP]
    assert install_app_ssh.state == AppState.STARTED
    assert coresys.core.state == CoreState.RUNNING

    await _container_events_task


def _make_backup_message_for_assert(
    *,
    action: str = "full_backup",
    reference: str,
    stage: str | None,
    done: bool = False,
    progress: float = 0.0,
):
    """Make a backup message to use for assert test."""
    return {
        "type": "supervisor/event",
        "data": {
            "event": "job",
            "data": {
                "name": f"backup_manager_{action}",
                "reference": reference,
                "uuid": ANY,
                "progress": progress,
                "stage": stage,
                "done": done,
                "parent_id": None,
                "errors": [],
                "created": ANY,
                "extra": None,
            },
        },
    }


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup_progress(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
    ha_ws_client: AsyncMock,
):
    """Test progress is tracked during backups."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    install_app_ssh.path_data.mkdir()
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with (
        patch.object(
            AppModel,
            "backup_mode",
            new=PropertyMock(return_value=AppBackupMode.COLD),
        ),
        patch("supervisor.apps.app.asyncio.Event.wait"),
    ):
        full_backup: Backup = await coresys.backups.do_backup_full()
    await asyncio.sleep(0)

    messages = [
        call.args[0]
        for call in ha_ws_client.async_send_command.call_args_list
        if call.args[0]["type"] == WSType.SUPERVISOR_EVENT
        and call.args[0]["data"].get("data", {}).get("name")
        == "backup_manager_full_backup"
    ]
    assert messages == [
        _make_backup_message_for_assert(reference=None, stage=None),
        _make_backup_message_for_assert(reference=full_backup.slug, stage=None),
        _make_backup_message_for_assert(
            reference=full_backup.slug, stage="addon_repositories"
        ),
        _make_backup_message_for_assert(
            reference=full_backup.slug, stage="home_assistant"
        ),
        _make_backup_message_for_assert(reference=full_backup.slug, stage="addons"),
        _make_backup_message_for_assert(reference=full_backup.slug, stage="folders"),
        _make_backup_message_for_assert(
            reference=full_backup.slug, stage="supervisor_config"
        ),
        _make_backup_message_for_assert(
            reference=full_backup.slug, stage="finishing_file"
        ),
        _make_backup_message_for_assert(
            reference=full_backup.slug, stage="await_addon_restarts"
        ),
        _make_backup_message_for_assert(
            reference=full_backup.slug,
            stage="await_addon_restarts",
            done=True,
            progress=100,
        ),
    ]

    ha_ws_client.async_send_command.reset_mock()
    partial_backup: Backup = await coresys.backups.do_backup_partial(
        apps=["local_ssh"], folders=[Folder.MEDIA, Folder.SHARE, Folder.SSL]
    )
    await asyncio.sleep(0)

    messages = [
        call.args[0]
        for call in ha_ws_client.async_send_command.call_args_list
        if call.args[0]["type"] == WSType.SUPERVISOR_EVENT
        and call.args[0]["data"].get("data", {}).get("name")
        == "backup_manager_partial_backup"
    ]
    assert messages == [
        _make_backup_message_for_assert(
            action="partial_backup", reference=None, stage=None
        ),
        _make_backup_message_for_assert(
            action="partial_backup", reference=partial_backup.slug, stage=None
        ),
        _make_backup_message_for_assert(
            action="partial_backup",
            reference=partial_backup.slug,
            stage="addon_repositories",
        ),
        _make_backup_message_for_assert(
            action="partial_backup", reference=partial_backup.slug, stage="addons"
        ),
        _make_backup_message_for_assert(
            action="partial_backup", reference=partial_backup.slug, stage="folders"
        ),
        _make_backup_message_for_assert(
            action="partial_backup",
            reference=partial_backup.slug,
            stage="supervisor_config",
        ),
        _make_backup_message_for_assert(
            action="partial_backup",
            reference=partial_backup.slug,
            stage="finishing_file",
        ),
        _make_backup_message_for_assert(
            action="partial_backup",
            reference=partial_backup.slug,
            stage="finishing_file",
            done=True,
            progress=100,
        ),
    ]


@pytest.mark.usefixtures("supervisor_internet", "tmp_supervisor_data", "path_extern")
async def test_restore_progress(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
    ha_ws_client: AsyncMock,
):
    """Test progress is tracked during backups."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    install_app_ssh.path_data.mkdir()
    force_app_state(install_app_ssh, AppState.STARTED)
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    full_backup: Backup = await coresys.backups.do_backup_full()
    await asyncio.sleep(0)
    ha_ws_client.async_send_command.reset_mock()

    # Install another app to be uninstalled
    # Duplicate code from install_addon_example fixture
    # Apparently request.getfixturevalue does not work with async fixtures: https://github.com/pytest-dev/pytest-asyncio/issues/112
    store = coresys.apps.store["local_example"]
    await coresys.apps.data.install(store)
    # pylint: disable-next=protected-access
    coresys.apps.data._data = coresys.apps.data._schema(coresys.apps.data._data)
    coresys.apps.local[store.slug] = App(coresys, store.slug)

    with (
        patch("supervisor.apps.app.asyncio.Event.wait"),
        patch.object(HomeAssistant, "restore"),
        patch.object(HomeAssistantCore, "update"),
        patch.object(AppModel, "_validate_availability"),
        patch.object(AppModel, "with_ingress", new=PropertyMock(return_value=False)),
    ):
        await coresys.backups.do_restore_full(full_backup)
    await asyncio.sleep(0)

    messages = [
        call.args[0]
        for call in ha_ws_client.async_send_command.call_args_list
        if call.args[0]["type"] == WSType.SUPERVISOR_EVENT
        and call.args[0]["data"].get("data", {}).get("name")
        == "backup_manager_full_restore"
    ]
    assert messages == [
        _make_backup_message_for_assert(
            action="full_restore", reference=None, stage=None
        ),
        _make_backup_message_for_assert(
            action="full_restore", reference=full_backup.slug, stage=None
        ),
        _make_backup_message_for_assert(
            action="full_restore", reference=full_backup.slug, stage="folders"
        ),
        _make_backup_message_for_assert(
            action="full_restore",
            reference=full_backup.slug,
            stage="home_assistant",
        ),
        _make_backup_message_for_assert(
            action="full_restore",
            reference=full_backup.slug,
            stage="remove_delta_addons",
        ),
        _make_backup_message_for_assert(
            action="full_restore",
            reference=full_backup.slug,
            stage="addon_repositories",
        ),
        _make_backup_message_for_assert(
            action="full_restore", reference=full_backup.slug, stage="addons"
        ),
        _make_backup_message_for_assert(
            action="full_restore",
            reference=full_backup.slug,
            stage="supervisor_config",
        ),
        _make_backup_message_for_assert(
            action="full_restore",
            reference=full_backup.slug,
            stage="await_addon_restarts",
        ),
        _make_backup_message_for_assert(
            action="full_restore",
            reference=full_backup.slug,
            stage="await_home_assistant_restart",
        ),
        _make_backup_message_for_assert(
            action="full_restore",
            reference=full_backup.slug,
            stage="await_home_assistant_restart",
            done=True,
            progress=100,
        ),
    ]

    folders_backup: Backup = await coresys.backups.do_backup_partial(
        folders=[Folder.MEDIA, Folder.SHARE, Folder.SSL]
    )
    ha_ws_client.async_send_command.reset_mock()
    await coresys.backups.do_restore_partial(
        folders_backup, folders=[Folder.MEDIA, Folder.SHARE, Folder.SSL]
    )
    await asyncio.sleep(0)

    messages = [
        call.args[0]
        for call in ha_ws_client.async_send_command.call_args_list
        if call.args[0]["type"] == WSType.SUPERVISOR_EVENT
        and call.args[0]["data"].get("data", {}).get("name")
        == "backup_manager_partial_restore"
    ]
    assert messages == [
        _make_backup_message_for_assert(
            action="partial_restore", reference=None, stage=None
        ),
        _make_backup_message_for_assert(
            action="partial_restore",
            reference=folders_backup.slug,
            stage=None,
        ),
        _make_backup_message_for_assert(
            action="partial_restore",
            reference=folders_backup.slug,
            stage="folders",
        ),
        _make_backup_message_for_assert(
            action="partial_restore",
            reference=folders_backup.slug,
            stage="supervisor_config",
        ),
        _make_backup_message_for_assert(
            action="partial_restore",
            reference=folders_backup.slug,
            stage="supervisor_config",
            done=True,
            progress=100,
        ),
    ]

    container.show.return_value["State"]["Status"] = "stopped"
    container.show.return_value["State"]["Running"] = False
    force_app_state(install_app_ssh, AppState.STOPPED)
    app_backup: Backup = await coresys.backups.do_backup_partial(apps=["local_ssh"])

    ha_ws_client.async_send_command.reset_mock()
    with (
        patch.object(AppModel, "_validate_availability"),
        patch.object(HomeAssistantCore, "start"),
    ):
        await coresys.backups.do_restore_partial(app_backup, apps=["local_ssh"])
    await asyncio.sleep(0)

    messages = [
        call.args[0]
        for call in ha_ws_client.async_send_command.call_args_list
        if call.args[0]["type"] == WSType.SUPERVISOR_EVENT
        and call.args[0]["data"].get("data", {}).get("name")
        == "backup_manager_partial_restore"
    ]
    assert messages == [
        _make_backup_message_for_assert(
            action="partial_restore", reference=None, stage=None
        ),
        _make_backup_message_for_assert(
            action="partial_restore",
            reference=app_backup.slug,
            stage=None,
        ),
        _make_backup_message_for_assert(
            action="partial_restore",
            reference=app_backup.slug,
            stage="addon_repositories",
        ),
        _make_backup_message_for_assert(
            action="partial_restore",
            reference=app_backup.slug,
            stage="addons",
        ),
        _make_backup_message_for_assert(
            action="partial_restore",
            reference=app_backup.slug,
            stage="supervisor_config",
        ),
        _make_backup_message_for_assert(
            action="partial_restore",
            reference=app_backup.slug,
            stage="supervisor_config",
            done=True,
            progress=100,
        ),
    ]


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_freeze_thaw(
    coresys: CoreSys,
    install_app_ssh: App,
    container: DockerContainer,
    ha_ws_client: AsyncMock,
):
    """Test manual freeze and thaw for external snapshots."""
    container.show.return_value["State"]["Status"] = "running"
    container.show.return_value["State"]["Running"] = True
    install_app_ssh.path_data.mkdir()
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    ha_ws_client.ha_version = AwesomeVersion("2022.1.0")

    with (
        patch.object(
            AppModel, "backup_pre", new=PropertyMock(return_value="pre_backup")
        ),
        patch.object(
            AppModel, "backup_post", new=PropertyMock(return_value="post_backup")
        ),
    ):
        # Run the freeze
        await coresys.backups.freeze_all()
        container.exec.assert_called_once_with("pre_backup")
        assert coresys.core.state == CoreState.FREEZE

        # Thaw job starts once the freeze job released the job group
        for _ in range(3):
            await asyncio.sleep(0)
        messages = [
            call.args[0]
            for call in ha_ws_client.async_send_command.call_args_list
            if call.args[0]["type"] in ["backup/start", "backup/end"]
            or call.args[0]["data"].get("data", {}).get("name")
            in ["backup_manager_freeze_all", "backup_manager_thaw_all"]
        ]
        assert messages == [
            _make_backup_message_for_assert(
                action="freeze_all", reference=None, stage=None
            ),
            {"type": "backup/start"},
            _make_backup_message_for_assert(
                action="freeze_all", reference=None, stage="home_assistant"
            ),
            _make_backup_message_for_assert(
                action="freeze_all", reference=None, stage="apps"
            ),
            _make_backup_message_for_assert(
                action="freeze_all",
                reference=None,
                stage="apps",
                done=True,
                progress=100,
            ),
            _make_backup_message_for_assert(
                action="thaw_all", reference=None, stage=None
            ),
        ]

        # Release the thaw task
        container.exec.reset_mock()
        ha_ws_client.async_send_command.reset_mock()
        await coresys.backups.thaw_all()
        container.exec.assert_called_once_with("post_backup")
        assert coresys.core.state == CoreState.RUNNING

        await asyncio.sleep(0)
        messages = [
            call.args[0]
            for call in ha_ws_client.async_send_command.call_args_list
            if call.args[0]["type"] in ["backup/start", "backup/end"]
            or call.args[0]["data"].get("data", {}).get("name")
            in ["backup_manager_freeze_all", "backup_manager_thaw_all"]
        ]
        assert messages == [
            {"type": "backup/end"},
            _make_backup_message_for_assert(
                action="thaw_all", reference=None, stage="home_assistant"
            ),
            _make_backup_message_for_assert(
                action="thaw_all", reference=None, stage="apps"
            ),
            _make_backup_message_for_assert(
                action="thaw_all",
                reference=None,
                stage="apps",
                done=True,
                progress=100,
            ),
        ]


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_freeze_thaw_timeout(
    coresys: CoreSys, ha_ws_client: AsyncMock, caplog: pytest.LogCaptureFixture
):
    """Test manual freeze ends due to timeout expiration."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    ha_ws_client.ha_version = AwesomeVersion("2022.1.0")

    await coresys.backups.freeze_all(timeout=0.01)
    assert coresys.core.state == CoreState.FREEZE
    await asyncio.sleep(0)
    assert any(
        call.args[0] == {"type": "backup/start"}
        for call in ha_ws_client.async_send_command.call_args_list
    )

    ha_ws_client.async_send_command.reset_mock()
    await asyncio.sleep(0.02)
    assert coresys.core.state == CoreState.RUNNING
    assert any(
        call.args[0] == {"type": "backup/end"}
        for call in ha_ws_client.async_send_command.call_args_list
    )
    assert "Timeout waiting for signal to thaw after manual freeze" in caplog.text


async def test_cannot_manually_thaw_normal_freeze(coresys: CoreSys):
    """Test thaw_all cannot be used unless freeze was started by freeze_all method."""
    await coresys.core.set_state(CoreState.FREEZE)
    with pytest.raises(BackupError):
        await coresys.backups.thaw_all()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_thaw_during_freeze_waits_for_freeze(
    coresys: CoreSys, ha_ws_client: AsyncMock
):
    """Test a thaw requested while the freeze is in progress waits for it."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    ha_ws_client.ha_version = AwesomeVersion("2022.1.0")

    begin_backup_started = asyncio.Event()
    finish_begin_backup = asyncio.Event()
    calls: list[str] = []

    async def mock_begin_backup(*_) -> None:
        calls.append("begin_backup started")
        begin_backup_started.set()
        await finish_begin_backup.wait()
        calls.append("begin_backup done")

    async def mock_end_backup(*_) -> None:
        calls.append("end_backup")

    with (
        patch.object(HomeAssistant, "begin_backup", new=mock_begin_backup),
        patch.object(HomeAssistant, "end_backup", new=mock_end_backup),
    ):
        freeze_task = asyncio.create_task(coresys.backups.freeze_all())
        await begin_backup_started.wait()

        # Thaw is neither rejected nor does it undo a freeze still in progress
        thaw_task = asyncio.create_task(coresys.backups.thaw_all())
        await asyncio.sleep(0.01)
        assert not thaw_task.done()
        assert calls == ["begin_backup started"]
        assert coresys.core.state == CoreState.FREEZE

        finish_begin_backup.set()
        await freeze_task
        await thaw_task

    assert calls == ["begin_backup started", "begin_backup done", "end_backup"]
    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_thaw_timeout_during_freeze_waits_for_freeze(
    coresys: CoreSys, ha_ws_client: AsyncMock
):
    """Test the thaw timeout does not undo a freeze still in progress."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    ha_ws_client.ha_version = AwesomeVersion("2022.1.0")

    begin_backup_started = asyncio.Event()
    finish_begin_backup = asyncio.Event()
    calls: list[str] = []

    async def mock_begin_backup(*_) -> None:
        begin_backup_started.set()
        await finish_begin_backup.wait()
        calls.append("begin_backup done")

    async def mock_end_backup(*_) -> None:
        calls.append("end_backup")

    with (
        patch.object(HomeAssistant, "begin_backup", new=mock_begin_backup),
        patch.object(HomeAssistant, "end_backup", new=mock_end_backup),
    ):
        freeze_task = asyncio.create_task(coresys.backups.freeze_all(timeout=0.01))
        await begin_backup_started.wait()
        await asyncio.sleep(0.05)
        assert not calls
        assert coresys.core.state == CoreState.FREEZE

        finish_begin_backup.set()
        await freeze_task
        await asyncio.sleep(0.05)

    assert calls == ["begin_backup done", "end_backup"]
    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_freeze_app_error_waits_for_other_apps(
    coresys: CoreSys,
    install_app_ssh: App,
    install_app_example: App,
    ha_ws_client: AsyncMock,
):
    """Test freeze waits for all apps if one fails, so thaw undoes all of them."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    ha_ws_client.ha_version = AwesomeVersion("2022.1.0")

    slow_started = asyncio.Event()
    finish_slow = asyncio.Event()
    calls: list[str] = []

    async def mock_begin_backup(app: App) -> bool:
        if app is install_app_example:
            raise AppsError("pre-backup command failed")
        slow_started.set()
        await finish_slow.wait()
        calls.append("begin_backup done")
        return True

    async def mock_end_backup(app: App) -> None:
        calls.append(f"end_backup {app.slug}")

    with (
        patch.object(App, "is_running", new=AsyncMock(return_value=True)),
        patch.object(App, "begin_backup", new=mock_begin_backup),
        patch.object(App, "end_backup", new=mock_end_backup),
    ):
        freeze_task = asyncio.create_task(coresys.backups.freeze_all())
        await slow_started.wait()
        thaw_task = asyncio.create_task(coresys.backups.thaw_all())
        await asyncio.sleep(0.01)

        # The failed app does not end the freeze while the other one is busy
        assert not freeze_task.done()
        assert not thaw_task.done()
        assert not calls

        finish_slow.set()
        with pytest.raises(AppsError):
            await freeze_task
        await thaw_task

    assert calls[0] == "begin_backup done"
    assert set(calls[1:]) == {
        f"end_backup {install_app_ssh.slug}",
        f"end_backup {install_app_example.slug}",
    }
    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_thaw_app_error_waits_for_other_apps(
    coresys: CoreSys,
    install_app_ssh: App,
    install_app_example: App,
    ha_ws_client: AsyncMock,
):
    """Test thaw waits for app restarts if another app fails to thaw."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    ha_ws_client.ha_version = AwesomeVersion("2022.1.0")

    finish_start = asyncio.Event()

    async def mock_begin_backup(_: App) -> bool:
        return True

    async def mock_end_backup(app: App) -> asyncio.Task | None:
        if app is install_app_example:
            raise AppsError("post-backup command failed")
        return asyncio.create_task(finish_start.wait())

    with (
        patch.object(App, "is_running", new=AsyncMock(return_value=True)),
        patch.object(App, "begin_backup", new=mock_begin_backup),
        patch.object(App, "end_backup", new=mock_end_backup),
    ):
        await coresys.backups.freeze_all()
        thaw_task = asyncio.create_task(coresys.backups.thaw_all())
        await asyncio.sleep(0.01)

        # The failed app does not end the thaw while the other one is starting
        assert not thaw_task.done()
        assert coresys.backups.active_job is not None

        finish_start.set()
        with pytest.raises(AppsError):
            await thaw_task

    assert coresys.backups.active_job is None
    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_thaw_during_backup_fails_immediately(coresys: CoreSys):
    """Test a thaw requested during a normal backup does not wait for the backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    backup_started = asyncio.Event()
    finish_backup = asyncio.Event()

    async def mock_do_backup(*_, **__) -> None:
        await coresys.core.set_state(CoreState.FREEZE)
        backup_started.set()
        await finish_backup.wait()
        await coresys.core.set_state(CoreState.RUNNING)

    with patch.object(BackupManager, "_do_backup", new=mock_do_backup):
        backup_task = asyncio.create_task(coresys.backups.do_backup_full())
        await backup_started.wait()
        assert coresys.core.state == CoreState.FREEZE

        with pytest.raises(BackupFreezeNotInitiatedByAPIError):
            await asyncio.wait_for(coresys.backups.thaw_all(), timeout=1)

        finish_backup.set()
        await backup_task


@pytest.mark.usefixtures("supervisor_internet", "tmp_supervisor_data", "path_extern")
async def test_restore_only_reloads_ingress_on_change(
    coresys: CoreSys, install_app_ssh: App
):
    """Test restore only tells core to reload ingress when something has changed."""
    install_app_ssh.path_data.mkdir()
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    backup_no_ingress: Backup = await coresys.backups.do_backup_partial(
        apps=["local_ssh"]
    )

    install_app_ssh.ingress_panel = True
    await install_app_ssh.save_persist()
    backup_with_ingress: Backup = await coresys.backups.do_backup_partial(
        apps=["local_ssh"]
    )

    async def mock_is_running(*_) -> bool:
        return True

    with (
        patch.object(HomeAssistantCore, "is_running", new=mock_is_running),
        patch.object(AppModel, "_validate_availability"),
        patch.object(DockerApp, "attach"),
        patch.object(HomeAssistantAPI, "make_request") as make_request,
    ):
        make_request.return_value.__aenter__.return_value.status = 200

        # Has ingress before and after - not called
        await coresys.backups.do_restore_partial(
            backup_with_ingress, apps=["local_ssh"]
        )
        make_request.assert_not_called()

        # Restore removes ingress - tell Home Assistant
        await coresys.backups.do_restore_partial(backup_no_ingress, apps=["local_ssh"])
        make_request.assert_called_once_with(
            "delete", "api/hassio_push/panel/local_ssh"
        )

        # No ingress before or after - not called
        make_request.reset_mock()
        await coresys.backups.do_restore_partial(backup_no_ingress, apps=["local_ssh"])
        make_request.assert_not_called()

        # Restore adds ingress - tell Home Assistant
        await coresys.backups.do_restore_partial(
            backup_with_ingress, apps=["local_ssh"]
        )
        make_request.assert_called_once_with("post", "api/hassio_push/panel/local_ssh")


@pytest.mark.usefixtures("supervisor_internet", "tmp_supervisor_data", "path_extern")
async def test_restore_new_app(coresys: CoreSys, install_app_example: App):
    """Test restore installing new app."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    assert not install_app_example.path_data.exists()
    assert not install_app_example.path_config.exists()

    backup: Backup = await coresys.backups.do_backup_partial(apps=["local_example"])
    await coresys.apps.uninstall("local_example")
    assert "local_example" not in coresys.apps.local

    with (
        patch.object(AppModel, "_validate_availability"),
        patch.object(DockerApp, "attach"),
    ):
        assert await coresys.backups.do_restore_partial(backup, apps=["local_example"])

    assert "local_example" in coresys.apps.local
    assert install_app_example.path_data.exists()
    assert install_app_example.path_config.exists()


@pytest.mark.usefixtures("supervisor_internet", "tmp_supervisor_data", "path_extern")
async def test_restore_app_image_missing(coresys: CoreSys, install_app_example: App):
    """Test restore when local image is missing installs from registry.

    Exercises the ``not instance.exists()`` branch in ``App.restore()`` which
    checks the extracted bundle for an ``image.tar`` to import. This path is
    skipped by other restore tests because the mocked Docker image inspect
    always reports the image as present.
    """
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    backup: Backup = await coresys.backups.do_backup_partial(apps=["local_example"])
    await coresys.apps.uninstall("local_example")
    assert "local_example" not in coresys.apps.local

    with (
        patch.object(AppModel, "_validate_availability"),
        patch.object(DockerApp, "attach"),
        patch.object(DockerApp, "exists", new=AsyncMock(return_value=False)),
        patch.object(DockerApp, "install", new=AsyncMock()) as install_mock,
        patch.object(DockerApp, "cleanup", new=AsyncMock()),
        patch.object(DockerApp, "import_image", new=AsyncMock()) as import_mock,
    ):
        assert await coresys.backups.do_restore_partial(backup, apps=["local_example"])

    import_mock.assert_called_once()
    install_mock.assert_not_called()


@pytest.mark.usefixtures("supervisor_internet", "tmp_supervisor_data", "path_extern")
async def test_restore_preserves_data_config(
    coresys: CoreSys, install_app_example: App
):
    """Test restore preserves data and config."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    install_app_example.path_data.mkdir()
    (test_data := install_app_example.path_data / "data.txt").touch()
    install_app_example.path_config.mkdir()
    (test_config := install_app_example.path_config / "config.yaml").touch()

    backup: Backup = await coresys.backups.do_backup_partial(apps=["local_example"])
    (test_config2 := install_app_example.path_config / "config2.yaml").touch()

    await coresys.apps.uninstall("local_example")
    assert not install_app_example.path_data.exists()
    assert install_app_example.path_config.exists()
    assert test_config2.exists()

    with (
        patch.object(AppModel, "_validate_availability"),
        patch.object(DockerApp, "attach"),
    ):
        assert await coresys.backups.do_restore_partial(backup, apps=["local_example"])

    assert test_data.exists()
    assert test_config.exists()
    assert not test_config2.exists()


@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mount_propagation", "mock_is_mount"
)
async def test_backup_to_mount_bypasses_free_space_condition(
    coresys: CoreSys, all_dbus_services: dict[str, DBusServiceMock]
):
    """Test backing up to a mount bypasses the check on local free space."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda _: 0.1

    # These fail due to lack of local free space
    with pytest.raises(BackupJobError):
        await coresys.backups.do_backup_full()
    with pytest.raises(BackupJobError):
        await coresys.backups.do_backup_partial(folders=[Folder.MEDIA])

    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_service.response_get_unit = [
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        DBusError("org.freedesktop.systemd1.NoSuchUnit", "error"),
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
        "/org/freedesktop/systemd1/unit/tmp_2dyellow_2emount",
    ]

    # Add a backup mount
    await coresys.mounts.load()
    await coresys.mounts.create_mount(
        Mount.from_dict(
            coresys,
            {
                "name": "backup_test",
                "usage": "backup",
                "type": "cifs",
                "server": "test.local",
                "share": "test",
            },
        )
    )
    mount = coresys.mounts.get("backup_test")

    # These succeed because local free space does not matter when using a mount
    await coresys.backups.do_backup_full(location=mount)
    await coresys.backups.do_backup_partial(folders=[Folder.MEDIA], location=mount)


@pytest.mark.parametrize(
    ("partial_backup", "exclude_db_setting"),
    [(False, True), (True, True), (False, False), (True, False)],
)
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_skip_homeassistant_database(
    coresys: CoreSys, partial_backup: bool, exclude_db_setting: bool | None
):
    """Test exclude database option skips database in backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    coresys.jobs.ignore_conditions = [
        JobCondition.INTERNET_HOST,
        JobCondition.INTERNET_SYSTEM,
    ]
    coresys.homeassistant.version = AwesomeVersion("2023.09.0")
    coresys.homeassistant.backups_exclude_database = exclude_db_setting

    test_file = coresys.config.path_homeassistant / "configuration.yaml"
    test_db = coresys.config.path_homeassistant / "home-assistant_v2.db"
    test_db_wal = coresys.config.path_homeassistant / "home-assistant_v2.db-wal"
    test_db_shm = coresys.config.path_homeassistant / "home-assistant_v2.db-shm"

    def setup_1():
        test_db.touch()
        test_db_wal.touch()
        test_db_shm.touch()
        write_json_file(test_file, {"default_config": {}})

    await coresys.run_in_executor(setup_1)

    kwargs = {} if exclude_db_setting else {"homeassistant_exclude_database": True}
    if partial_backup:
        backup: Backup = await coresys.backups.do_backup_partial(
            homeassistant=True, **kwargs
        )
    else:
        backup: Backup = await coresys.backups.do_backup_full(**kwargs)

    def setup_2():
        test_file.unlink()
        write_json_file(test_db, {"hello": "world"})
        write_json_file(test_db_wal, {"hello": "world"})

    await coresys.run_in_executor(setup_2)

    with (
        patch.object(HomeAssistantCore, "update"),
        patch.object(HomeAssistantCore, "start"),
    ):
        await coresys.backups.do_restore_partial(backup, homeassistant=True)

    def test_assertions():
        assert read_json_file(test_file) == {"default_config": {}}
        assert read_json_file(test_db) == {"hello": "world"}
        assert read_json_file(test_db_wal) == {"hello": "world"}
        assert not test_db_shm.exists()

    await coresys.run_in_executor(test_assertions)


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
@pytest.mark.parametrize(
    ("backup_locations", "location_name", "healthy_expected"),
    [
        (["test"], "test", True),
        ([None], None, False),
    ],
    indirect=["backup_locations"],
)
async def test_backup_remove_error(
    coresys: CoreSys,
    backup_locations: list[LOCATION_TYPE],
    location_name: str | None,
    healthy_expected: bool,
):
    """Test removing a backup error."""
    location: LOCATION_TYPE = backup_locations[0]
    backup_base_path = coresys.backups._get_base_path(location)  # pylint: disable=protected-access
    backup_base_path.mkdir(exist_ok=True)
    copy(get_fixture_path("backup_example.tar"), backup_base_path)

    await coresys.backups.reload()
    assert (backup := coresys.backups.get("7fed74c8"))

    assert location_name in backup.all_locations
    backup.all_locations[location_name].path = (tar_file_mock := MagicMock())
    tar_file_mock.unlink.side_effect = (err := OSError())

    err.errno = errno.EBUSY
    with pytest.raises(BackupError, match="Cannot delete backup at"):
        await coresys.backups.remove(backup)
    assert coresys.core.healthy is True

    err.errno = errno.EBADMSG
    with pytest.raises(BackupError, match="Cannot delete backup at"):
        await coresys.backups.remove(backup)
    assert coresys.core.healthy is healthy_expected


@pytest.mark.parametrize(
    ("error_path", "healthy_expected"),
    [(Path("/data/backup"), False), (Path("/data/mounts/backup_test"), True)],
)
@pytest.mark.usefixtures("path_extern", "mount_propagation")
async def test_reload_error(
    coresys: CoreSys,
    caplog: pytest.LogCaptureFixture,
    error_path: Path,
    healthy_expected: bool,
    mock_is_mount: MagicMock,
):
    """Test error during reload."""
    err = OSError()

    def mock_is_dir(path: Path) -> bool:
        """Mock of is_dir."""
        if path == error_path:
            raise err
        return True

    # Add a backup mount
    await coresys.mounts.load()
    await coresys.mounts.create_mount(
        Mount.from_dict(
            coresys,
            {
                "name": "backup_test",
                "usage": "backup",
                "type": "cifs",
                "server": "test.local",
                "share": "test",
            },
        )
    )

    mock_is_mount.return_value = False
    with (
        patch("supervisor.backups.manager.Path.is_dir", new=mock_is_dir),
        patch("supervisor.backups.manager.Path.glob", return_value=[]),
    ):
        err.errno = errno.EBUSY
        await coresys.backups.reload()

        assert "Could not list backups" in caplog.text
        assert coresys.core.healthy is True

        caplog.clear()
        err.errno = errno.EBADMSG
        await coresys.backups.reload()

        assert "Could not list backups" in caplog.text
        assert coresys.core.healthy is healthy_expected


@pytest.mark.parametrize(
    "pre_backup_error",
    [
        {
            "code": "pre_backup_actions_failed",
            "message": "Database migration in progress",
        },
        {"code": "unknown_command", "message": "Unknown command."},
    ],
)
@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_core_pre_backup_actions_failed(
    coresys: CoreSys,
    ha_ws_client: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    pre_backup_error: dict[str, str],
):
    """Test pre-backup actions failed in HA core stops backup."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    ha_ws_client.ha_version = AwesomeVersion("2024.7.0")
    ha_ws_client.async_send_command.return_value = {
        "error": pre_backup_error,
        "id": 1,
        "success": False,
        "type": "result",
    }

    assert not await coresys.backups.do_backup_full()
    assert (
        f"Preparing backup of Home Assistant Core failed due to: {pre_backup_error['message']}"
        in caplog.text
    )


@pytest.mark.usefixtures("mount_propagation", "mock_is_mount", "path_extern")
async def test_reload_multiple_locations(coresys: CoreSys, tmp_supervisor_data: Path):
    """Test reload with a backup that exists in multiple locations."""
    (mount_dir := coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)

    assert not coresys.backups.list_backups

    backup_file = get_fixture_path("backup_example.tar")
    copy(backup_file, tmp_supervisor_data / "core/backup")
    await coresys.backups.reload()

    assert coresys.backups.list_backups
    assert (backup := coresys.backups.get("7fed74c8"))
    assert backup.location == ".cloud_backup"
    assert backup.locations == [".cloud_backup"]
    assert backup.all_locations.keys() == {".cloud_backup"}

    copy(backup_file, tmp_supervisor_data / "backup")
    await coresys.backups.reload()

    assert coresys.backups.list_backups
    assert (backup := coresys.backups.get("7fed74c8"))
    assert backup.location is None
    assert backup.locations == [None]
    assert backup.all_locations.keys() == {".cloud_backup", None}

    copy(backup_file, mount_dir)
    await coresys.backups.reload()

    assert coresys.backups.list_backups
    assert (backup := coresys.backups.get("7fed74c8"))
    assert backup.location in {None, "backup_test"}
    assert None in backup.locations
    assert "backup_test" in backup.locations
    assert backup.all_locations.keys() == {".cloud_backup", None, "backup_test"}


@pytest.mark.usefixtures("mount_propagation", "mock_is_mount", "path_extern")
async def test_partial_reload_multiple_locations(
    coresys: CoreSys, tmp_supervisor_data: Path
):
    """Test a partial reload with a backup that exists in multiple locations."""
    (mount_dir := coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)

    assert not coresys.backups.list_backups

    backup_file = get_fixture_path("backup_example.tar")
    copy(backup_file, tmp_supervisor_data / "core/backup")
    await coresys.backups.reload()

    assert coresys.backups.list_backups
    assert (backup := coresys.backups.get("7fed74c8"))
    assert backup.location == ".cloud_backup"
    assert backup.locations == [".cloud_backup"]
    assert backup.all_locations.keys() == {".cloud_backup"}

    copy(backup_file, tmp_supervisor_data / "backup")
    await coresys.backups.reload()

    assert coresys.backups.list_backups
    assert (backup := coresys.backups.get("7fed74c8"))
    assert backup.location is None
    assert backup.locations == [None]
    assert backup.all_locations.keys() == {".cloud_backup", None}

    copy(backup_file, mount_dir)
    await coresys.backups.reload()

    assert coresys.backups.list_backups
    assert (backup := coresys.backups.get("7fed74c8"))
    assert backup.location is None
    assert backup.locations == [None, "backup_test"]
    assert backup.all_locations.keys() == {".cloud_backup", None, "backup_test"}


@pytest.fixture(name="backup_mount_backups")
async def fixture_backup_mount_backups(
    coresys: CoreSys,
    tmp_supervisor_data: Path,
    mount_propagation: None,
    mock_is_mount: MagicMock,
) -> Backup:
    """Load backups from the local folder and a backup mount."""
    (mount_dir := coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)

    copy(get_fixture_path("backup_example.tar"), tmp_supervisor_data / "backup")
    copy(get_fixture_path("backup_example.tar"), mount_dir)
    copy(get_fixture_path("test_consolidate.tar"), mount_dir)
    await coresys.backups.reload()

    assert (backup := coresys.backups.get("7fed74c8"))
    assert backup.all_locations.keys() == {None, "backup_test"}
    assert len(coresys.backups.list_backups) == 2
    return backup


@pytest.mark.parametrize(
    "location",
    [
        pytest.param("backup_test", id="mount_down"),
        pytest.param("unknown_mount", id="unknown_mount"),
    ],
)
@pytest.mark.usefixtures("path_extern")
async def test_partial_reload_unavailable_location(
    coresys: CoreSys, backup_mount_backups: Backup, location: str
):
    """Test a partial reload of an unavailable location raises."""
    with (
        patch.object(
            Mount, "state", new=PropertyMock(return_value=UnitActiveState.FAILED)
        ),
        pytest.raises(BackupMountDownError),
    ):
        await coresys.backups.reload(location)

    assert len(coresys.backups.list_backups) == 2
    assert backup_mount_backups.all_locations.keys() == {None, "backup_test"}


@pytest.mark.usefixtures("path_extern")
async def test_remove_missing_file_unavailable_location(
    coresys: CoreSys, backup_mount_backups: Backup, caplog: pytest.LogCaptureFixture
):
    """Test removing a missing file from an unavailable location logs the reload error."""
    backup_mount_backups.all_locations["backup_test"].path = (
        tar_file_mock := MagicMock()
    )
    tar_file_mock.unlink.side_effect = FileNotFoundError()

    with patch.object(
        Mount, "state", new=PropertyMock(return_value=UnitActiveState.FAILED)
    ):
        with pytest.raises(BackupFileNotFoundError):
            await coresys.backups.remove(
                backup_mount_backups, locations=[coresys.mounts.get("backup_test")]
            )
        await coresys.block_till_done()

    assert (
        "Background job backup_manager_reload failed: "
        "Backup mount 'backup_test' is down" in caplog.text
    )
    assert "Task exception was never retrieved" not in caplog.text
    assert backup_mount_backups.all_locations.keys() == {None, "backup_test"}


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_backup_remove_multiple_locations(coresys: CoreSys):
    """Test removing a backup that exists in multiple locations."""
    backup_file = get_fixture_path("backup_example.tar")
    location_1 = Path(copy(backup_file, coresys.config.path_backup))
    location_2 = Path(copy(backup_file, coresys.config.path_core_backup))

    await coresys.backups.reload()
    assert (backup := coresys.backups.get("7fed74c8"))
    assert backup.all_locations == {
        None: BackupLocation(path=location_1, protected=False, size_bytes=10240),
        ".cloud_backup": BackupLocation(
            path=location_2, protected=False, size_bytes=10240
        ),
    }

    await coresys.backups.remove(backup)
    assert not location_1.exists()
    assert not location_2.exists()
    assert not coresys.backups.get("7fed74c8")


@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_backup_remove_one_location_of_multiple(coresys: CoreSys):
    """Test removing a backup that exists in multiple locations from one location."""
    backup_file = get_fixture_path("backup_example.tar")
    location_1 = Path(copy(backup_file, coresys.config.path_backup))
    location_2 = Path(copy(backup_file, coresys.config.path_core_backup))

    await coresys.backups.reload()
    assert (backup := coresys.backups.get("7fed74c8"))
    assert backup.all_locations == {
        None: BackupLocation(path=location_1, protected=False, size_bytes=10240),
        ".cloud_backup": BackupLocation(
            path=location_2, protected=False, size_bytes=10240
        ),
    }

    await coresys.backups.remove(backup, locations=[".cloud_backup"])
    assert location_1.exists()
    assert not location_2.exists()
    assert coresys.backups.get("7fed74c8")
    assert backup.all_locations == {
        None: BackupLocation(path=location_1, protected=False, size_bytes=10240),
    }


@pytest.mark.usefixtures("tmp_supervisor_data", "supervisor_internet")
async def test_app_backup_excludes(coresys: CoreSys, install_app_example: App):
    """Test backup excludes option for apps."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    install_app_example.path_data.mkdir(parents=True)
    (test1 := install_app_example.path_data / "test1").touch()
    (test_dir := install_app_example.path_data / "test_dir").mkdir()
    (test2 := test_dir / "test2").touch()
    (test3 := test_dir / "test3").touch()

    install_app_example.data["backup_exclude"] = ["test1", "*/test2"]
    backup = await coresys.backups.do_backup_partial(apps=["local_example"])
    test1.unlink()
    test2.unlink()
    test3.unlink()
    test_dir.rmdir()

    await coresys.backups.do_restore_partial(backup, apps=["local_example"])
    assert not test1.exists()
    assert not test2.exists()
    assert test_dir.is_dir()
    assert test3.exists()


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_remove_non_existing_backup_raises(coresys: CoreSys):
    """Test removing a backup error."""
    location: LOCATION_TYPE = None
    backup_base_path = coresys.backups._get_base_path(location)  # pylint: disable=protected-access
    backup_base_path.mkdir(exist_ok=True)
    copy(get_fixture_path("backup_example.tar"), backup_base_path)

    await coresys.backups.reload()
    assert (backup := coresys.backups.get("7fed74c8"))

    assert None in backup.all_locations
    backup.all_locations[None].path = (tar_file_mock := MagicMock())
    tar_file_mock.unlink.side_effect = (err := FileNotFoundError())
    err.errno = errno.ENOENT

    with pytest.raises(BackupFileNotFoundError):
        await coresys.backups.remove(backup)


BACKUP_METHODS = [
    pytest.param("do_backup_full", {}, id="full"),
    pytest.param("do_backup_partial", {"folders": [Folder.SSL]}, id="partial"),
]
LOCATION_ORDERS = [(None, ".cloud_backup"), (".cloud_backup", None)]


def _open_failing_first(error: OSError) -> Callable[..., Any]:
    """Return a SecureTarArchive.open replacement which fails on its first call."""
    original_open = SecureTarArchive.open
    errors = [error]

    def _open(self: SecureTarArchive, *args: Any, **kwargs: Any) -> Any:
        if errors:
            raise errors.pop()
        return original_open(self, *args, **kwargs)

    return _open


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
@pytest.mark.parametrize(("method", "kwargs"), BACKUP_METHODS)
@pytest.mark.parametrize(("first_location", "second_location"), LOCATION_ORDERS)
async def test_backup_falls_back_when_first_location_permission_denied(
    coresys: CoreSys,
    method: str,
    kwargs: dict[str, Any],
    first_location: str | None,
    second_location: str | None,
):
    """Test backup falls back to the next location if the first is not writable."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    open_error = PermissionError(errno.EACCES, "Permission denied")

    with patch.object(SecureTarArchive, "open", _open_failing_first(open_error)):
        backup = await getattr(coresys.backups, method)(
            name="test",
            location=first_location,
            additional_locations=[second_location],
            **kwargs,
        )

    assert backup
    assert coresys.backups.get(backup.slug) == backup
    assert backup.location == second_location
    assert backup.locations == [second_location]
    assert backup.tarfile.is_file()
    assert list(backup.tarfile.parent.iterdir()) == [backup.tarfile]
    assert not any(job.errors for job in coresys.jobs.jobs)


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
@pytest.mark.parametrize(("method", "kwargs"), BACKUP_METHODS)
@pytest.mark.parametrize(("first_location", "second_location"), LOCATION_ORDERS)
async def test_backup_falls_back_when_first_location_unusable(
    coresys: CoreSys,
    method: str,
    kwargs: dict[str, Any],
    first_location: str | None,
    second_location: str | None,
):
    """Test backup falls back if the first location cannot be accessed at all."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    first_path = coresys.backups._get_base_path(first_location)  # pylint: disable=protected-access
    rmtree(first_path)
    first_path.write_text("not a directory")

    backup = await getattr(coresys.backups, method)(
        name="test",
        location=first_location,
        additional_locations=[second_location],
        **kwargs,
    )

    assert backup
    assert backup.location == second_location
    assert backup.locations == [second_location]
    assert backup.tarfile.is_file()
    assert not any(job.errors for job in coresys.jobs.jobs)


@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mount_propagation", "mock_is_mount"
)
@pytest.mark.parametrize(("method", "kwargs"), BACKUP_METHODS)
async def test_backup_falls_back_when_first_mount_down(
    coresys: CoreSys, mock_is_mount: MagicMock, method: str, kwargs: dict[str, Any]
):
    """Test backup falls back to the next location if the first mount is down."""
    (coresys.config.path_mounts / "backup_test").mkdir()
    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "backup_test",
            "usage": "backup",
            "type": "cifs",
            "server": "test.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)
    mock_is_mount.return_value = False

    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    backup = await getattr(coresys.backups, method)(
        name="test", location=mount, additional_locations=[None], **kwargs
    )

    assert backup
    assert backup.location is None
    assert backup.locations == [None]
    assert not any(job.errors for job in coresys.jobs.jobs)


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
@pytest.mark.parametrize("additional_locations", [None, [".cloud_backup"]])
async def test_backup_fails_when_no_location_writable(
    coresys: CoreSys, additional_locations: list[str] | None
):
    """Test backup fails if none of the locations are writable."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with patch.object(
        SecureTarArchive,
        "open",
        side_effect=PermissionError(errno.EACCES, "Permission denied"),
    ) as mock_open:
        backup = await coresys.backups.do_backup_full(
            name="test", location=None, additional_locations=additional_locations
        )

    assert backup is None
    assert mock_open.call_count == len(additional_locations or []) + 1
    assert not coresys.backups.list_backups
    assert [error.type_ for job in coresys.jobs.jobs for error in job.errors] == [
        BackupPermissionError
    ]


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
async def test_backup_fallback_not_enough_free_space(coresys: CoreSys):
    """Test an attempt failing validation after a fallback is captured on the job."""
    await coresys.core.set_state(CoreState.RUNNING)
    open_error = PermissionError(errno.EACCES, "Permission denied")
    validation_complete = asyncio.Event()

    with (
        patch.object(SecureTarArchive, "open", _open_failing_first(open_error)),
        patch.object(
            type(coresys.host.info), "free_space", AsyncMock(side_effect=[100, 0])
        ),
    ):
        backup = await coresys.backups.do_backup_full(
            name="test",
            location=".cloud_backup",
            additional_locations=[None],
            validation_complete=validation_complete,
        )

    assert backup is None
    assert validation_complete.is_set()
    assert [error.type_ for job in coresys.jobs.jobs for error in job.errors] == [
        JobConditionException
    ]
    assert not coresys.backups.list_backups


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
@pytest.mark.parametrize(
    ("error_num", "unhealthy", "default_location", "additional_location"),
    [
        (errno.EBUSY, False, None, ".cloud_backup"),
        (errno.EBUSY, False, ".cloud_backup", None),
        (errno.EBADMSG, True, None, ".cloud_backup"),
        (errno.EBADMSG, True, ".cloud_backup", None),
    ],
)
async def test_backup_multiple_locations_oserror(
    coresys: CoreSys,
    error_num: int,
    unhealthy: bool,
    default_location: str | None,
    additional_location: str | None,
):
    """Test backup to multiple locations raises oserror."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000

    with patch("supervisor.backups.manager.copy", side_effect=(err := OSError())):
        err.errno = error_num
        backup: Backup | None = await coresys.backups.do_backup_full(
            name="test",
            location=default_location,
            additional_locations=[additional_location],
        )

    assert backup
    assert coresys.backups.get(backup.slug) == backup
    assert backup.location == default_location
    assert additional_location not in backup.all_locations
    assert (
        UnhealthyReason.OSERROR_BAD_MESSAGE in coresys.resolution.unhealthy
    ) is unhealthy


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
@pytest.mark.parametrize(
    ("error_num", "unhealthy"),
    [(errno.EBUSY, False), (errno.EBADMSG, True)],
)
async def test_import_backup_invalid_unlink_oserror(
    coresys: CoreSys, error_num: int, unhealthy: bool
):
    """Test import backup where load fails and cleanup unlink raises OSError."""
    tar_file = Path(
        copy(get_fixture_path("backup_example.tar"), coresys.config.path_tmp)
    )

    err = OSError()
    err.errno = error_num

    with (
        patch.object(Backup, "load", side_effect=[True, False]),
        patch("pathlib.Path.unlink", side_effect=err),
    ):
        backup = await coresys.backups.import_backup(tar_file)

    assert backup is None
    assert (
        UnhealthyReason.OSERROR_BAD_MESSAGE in coresys.resolution.unhealthy
    ) is unhealthy


@pytest.mark.usefixtures("tmp_supervisor_data", "path_extern")
@pytest.mark.parametrize(
    ("error_num", "unhealthy"),
    [(errno.EBUSY, False), (errno.EBADMSG, True)],
)
async def test_import_backup_consolidate_unlink_oserror(
    coresys: CoreSys, error_num: int, unhealthy: bool
):
    """Test import backup where consolidate fails and cleanup unlink raises OSError."""
    copy(get_fixture_path("backup_example.tar"), coresys.config.path_backup)
    await coresys.backups.reload()
    assert coresys.backups.get("7fed74c8")

    tar_file = Path(
        copy(get_fixture_path("backup_example.tar"), coresys.config.path_tmp)
    )

    err = OSError()
    err.errno = error_num

    with (
        patch.object(
            Backup, "consolidate", side_effect=BackupInvalidError("Test error")
        ),
        patch("pathlib.Path.unlink", side_effect=err),
        pytest.raises(BackupInvalidError),
    ):
        await coresys.backups.import_backup(tar_file, location=".cloud_backup")

    assert (
        UnhealthyReason.OSERROR_BAD_MESSAGE in coresys.resolution.unhealthy
    ) is unhealthy


@pytest.mark.parametrize("same_mount", [True, False])
async def test_get_upload_path_for_backup_location(coresys: CoreSys, same_mount: bool):
    """Test get_upload_path_for_location with local backup location."""
    manager = BackupManager(coresys)

    target_path = coresys.config.path_backup
    tmp_path = coresys.config.path_tmp

    def make_stat_mock(target_path: Path, tmp_path: Path, same_mount: bool):
        def _mock_stat(self):
            if self == target_path:
                return SimpleNamespace(st_dev=1)
            if self == tmp_path:
                return SimpleNamespace(st_dev=1 if same_mount else 2)
            raise ValueError(f"Unexpected path: {self}")

        return _mock_stat

    with patch(
        "pathlib.Path.stat", new=make_stat_mock(target_path, tmp_path, same_mount)
    ):
        result = await manager.get_upload_path_for_location(None)

        if same_mount:
            assert result == tmp_path
        else:
            assert result == target_path


@pytest.mark.usefixtures(
    "tmp_supervisor_data", "path_extern", "mount_propagation", "mock_is_mount"
)
async def test_get_upload_path_for_mount_location(coresys: CoreSys):
    """Test get_upload_path_for_location with a Mount location."""
    manager = BackupManager(coresys)

    await coresys.mounts.load()
    mount = Mount.from_dict(
        coresys,
        {
            "name": "test_mount",
            "usage": "backup",
            "type": "cifs",
            "server": "server.local",
            "share": "test",
        },
    )
    await coresys.mounts.create_mount(mount)

    result = await manager.get_upload_path_for_location(mount)

    assert result == mount.local_where


@pytest.mark.usefixtures(
    "supervisor_internet", "tmp_supervisor_data", "path_extern", "install_app_example"
)
async def test_backup_app_skips_uninstalled(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test restore installing new app."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    assert "local_example" in coresys.apps.local
    orig_store_apps = Backup.store_apps

    async def mock_store_apps(*args, **kwargs):
        # Mock an uninstall during the backup process
        await coresys.apps.uninstall("local_example")
        await orig_store_apps(*args, **kwargs)

    with patch.object(Backup, "store_apps", new=mock_store_apps):
        backup: Backup = await coresys.backups.do_backup_partial(
            apps=["local_example"], folders=[Folder.SSL]
        )

    assert "local_example" not in coresys.apps.local
    assert not backup.apps
    assert (
        "Skipping backup of app local_example because it has been uninstalled"
        in caplog.text
    )


@pytest.mark.parametrize(
    "backup_method",
    [
        pytest.param("do_backup_full", id="full"),
        pytest.param("do_backup_partial", id="partial"),
    ],
)
async def test_backup_refused_while_supervisor_updating(
    coresys: CoreSys, backup_method: str
):
    """Test a backup is refused while a Supervisor update is running."""
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.hardware.disk.get_disk_free_space = lambda _: 5000

    with (
        patch.object(
            type(coresys.supervisor), "updating", new=PropertyMock(return_value=True)
        ),
        pytest.raises(BackupJobError, match="supervisor update is in progress"),
    ):
        await getattr(coresys.backups, backup_method)()

    assert coresys.core.state == CoreState.RUNNING
