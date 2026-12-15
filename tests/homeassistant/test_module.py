"""Test Homeassistant module."""

import asyncio
import errno
import io
import logging
from pathlib import Path, PurePath
import tarfile
from unittest.mock import AsyncMock, patch

import pytest
from securetar import SecureTarArchive, SecureTarError, SecureTarFile

from supervisor.backups.backup import Backup
from supervisor.backups.const import (
    SECURETAR_CREATE_VERSION,
    SECURETAR_V3_CREATE_VERSION,
    BackupType,
)
from supervisor.const import (
    ATTR_HOMEASSISTANT,
    ATTR_IMAGE,
    ATTR_PORT,
    BusEvent,
    CoreState,
)
from supervisor.coresys import CoreSys
from supervisor.docker.const import ContainerState
from supervisor.docker.interface import DockerInterface
from supervisor.docker.monitor import DockerContainerStateEvent
from supervisor.exceptions import (
    BackupInvalidError,
    HomeAssistantBackupError,
    HomeAssistantWSConnectionError,
)
from supervisor.homeassistant.module import HomeAssistant
from supervisor.homeassistant.secrets import HomeAssistantSecrets
from supervisor.homeassistant.validate import SCHEMA_HASS_CONFIG
from supervisor.homeassistant.websocket import HomeAssistantWebSocket
from supervisor.utils.dt import utcnow


async def test_load(
    coresys: CoreSys, tmp_supervisor_data: Path, ha_ws_client: AsyncMock
):
    """Test homeassistant module load."""
    with (tmp_supervisor_data / "homeassistant" / "secrets.yaml").open(
        "w", encoding="utf-8"
    ) as secrets:
        secrets.write("hello: world\n")

    # Unwrap read_secrets to prevent throttling between tests
    with (
        patch.object(DockerInterface, "attach") as attach,
        patch.object(DockerInterface, "check_image") as check_image,
        patch.object(
            HomeAssistantSecrets,
            "_read_secrets",
            new=HomeAssistantSecrets._read_secrets.__wrapped__,  # pylint: disable=protected-access,no-member
        ),
    ):
        await coresys.homeassistant.load()

        attach.assert_called_once()
        check_image.assert_called_once()

    assert coresys.homeassistant.secrets.secrets == {"hello": "world"}

    await coresys.core.set_state(CoreState.SETUP)
    await coresys.homeassistant.websocket._async_send_command({"lorem": "ipsum"})
    ha_ws_client.async_send_command.assert_not_called()

    await coresys.core.set_state(CoreState.RUNNING)
    await asyncio.sleep(0)
    assert ha_ws_client.async_send_command.call_args_list[0][0][0] == {"lorem": "ipsum"}


@pytest.mark.usefixtures("tmp_supervisor_data", "ha_ws_client")
async def test_load_receives_initial_core_container_state(coresys: CoreSys):
    """Test the Core API sees the container state fired while attaching."""

    def attach(*_args, **_kwargs) -> None:
        coresys.bus.fire_event(
            BusEvent.DOCKER_CONTAINER_STATE_CHANGE,
            DockerContainerStateEvent(
                name="homeassistant",
                state=ContainerState.RUNNING,
                id="abc123",
                time=1234567890,
            ),
        )

    with (
        patch.object(DockerInterface, "attach", side_effect=attach),
        patch.object(DockerInterface, "check_image"),
    ):
        await coresys.homeassistant.load()
    await asyncio.sleep(0)

    # pylint: disable-next=protected-access
    assert coresys.homeassistant.api._core_container_running is True


async def test_api_port_default(coresys: CoreSys):
    """Test a fresh config defaults to the port Core and the landingpage serve on."""
    assert coresys.homeassistant.api_port == 80


def test_api_port_kept_from_config():
    """Test an existing installation keeps the port it was set up with."""
    assert SCHEMA_HASS_CONFIG({"port": 8123})[ATTR_PORT] == 8123


async def test_list_users_none(coresys: CoreSys, ha_ws_client: AsyncMock):
    """Test list users raises on unexpected None response from Core."""
    ha_ws_client.async_send_command.return_value = None
    with pytest.raises(TypeError):
        await coresys.homeassistant.list_users()


async def test_write_pulse_error(coresys: CoreSys, caplog: pytest.LogCaptureFixture):
    """Test errors writing pulse config."""
    with patch(
        "supervisor.homeassistant.module.Path.write_text",
        side_effect=(err := OSError()),
    ):
        err.errno = errno.EBUSY
        await coresys.homeassistant.write_pulse()

        assert "can't write pulse/client.config" in caplog.text
        assert coresys.core.healthy is True

        caplog.clear()
        err.errno = errno.EBADMSG
        await coresys.homeassistant.write_pulse()

        assert "can't write pulse/client.config" in caplog.text
        assert coresys.core.healthy is False


async def test_begin_backup_ws_error(coresys: CoreSys):
    """Test WS error when beginning backup."""
    coresys.homeassistant.websocket.client.async_send_command.side_effect = (
        HomeAssistantWSConnectionError("Connection was closed")
    )
    with (
        patch.object(HomeAssistantWebSocket, "_ensure_connected", return_value=None),
        pytest.raises(
            HomeAssistantBackupError,
            match="Preparing backup of Home Assistant Core failed. Failed to inform HA Core: Connection was closed.",
        ),
    ):
        await coresys.homeassistant.begin_backup()


async def test_end_backup_ws_error(coresys: CoreSys, caplog: pytest.LogCaptureFixture):
    """Test WS error when ending backup."""
    coresys.homeassistant.websocket.client.async_send_command.side_effect = (
        HomeAssistantWSConnectionError("Connection was closed")
    )
    with patch.object(HomeAssistantWebSocket, "_ensure_connected", return_value=None):
        await coresys.homeassistant.end_backup()

    assert (
        "Error resuming normal operations after backup of Home Assistant Core. Failed to inform HA Core: Connection was closed."
        in caplog.text
    )


@pytest.mark.parametrize(
    ("filename", "exclude_db", "expect_excluded", "subfolder"),
    [
        ("home-assistant.log", False, True, None),
        ("home-assistant.log.1", False, True, None),
        ("home-assistant.log.fault", False, True, None),
        ("home-assistant.log", False, False, "subfolder"),
        ("OZW_Log.txt", False, True, None),
        ("OZW_Log.txt", False, False, "subfolder"),
        ("home-assistant_v2.db-shm", False, True, None),
        ("home-assistant_v2.db-shm", False, False, "subfolder"),
        ("home-assistant_v2.db", False, False, None),
        ("home-assistant_v2.db", True, True, None),
        ("home-assistant_v2.db", True, False, "subfolder"),
        ("home-assistant_v2.db-wal", False, False, None),
        ("home-assistant_v2.db-wal", True, True, None),
        ("home-assistant_v2.db-wal", True, False, "subfolder"),
        ("test.tar", False, True, "backups"),
        ("test.tar", False, False, "subfolder/backups"),
        ("test.tar", False, True, "tmp_backups"),
        ("test.tar", False, False, "subfolder/tmp_backups"),
        ("test", False, True, "tts"),
        ("test", False, False, "subfolder/tts"),
        ("test.cpython-312.pyc", False, True, "__pycache__"),
        ("test.cpython-312.pyc", False, True, "subfolder/__pycache__"),
        (".DS_Store", False, True, None),
        (".DS_Store", False, True, "subfolder"),
        (
            "core.restore_state.corrupt.2025-03-26T20:55:45.635297+00:00",
            False,
            True,
            ".storage",
        ),
    ],
)
@pytest.mark.usefixtures("tmp_supervisor_data")
async def test_backup_excludes(
    coresys: CoreSys,
    caplog: pytest.LogCaptureFixture,
    filename: str,
    exclude_db: bool,
    expect_excluded: bool,
    subfolder: str | None,
):
    """Test excludes in backup."""
    parent = coresys.config.path_homeassistant
    if subfolder:
        test_path = PurePath(subfolder, filename)
        parent = coresys.config.path_homeassistant / subfolder
        parent.mkdir(parents=True)
    else:
        test_path = PurePath(filename)

    (parent / filename).touch()

    backup = Backup(coresys, coresys.config.path_backup / "test.tar", "test", None)
    backup.new("test", utcnow().isoformat(), BackupType.PARTIAL)
    async with backup.create():
        with (
            patch.object(HomeAssistant, "begin_backup"),
            patch.object(HomeAssistant, "end_backup"),
            caplog.at_level(logging.DEBUG, logger="supervisor.homeassistant.module"),
        ):
            await backup.store_homeassistant(exclude_database=exclude_db)

    assert (
        f"Ignoring data/{test_path.as_posix()} because of " in caplog.text
    ) is expect_excluded


@pytest.mark.parametrize(
    "create_version",
    [
        pytest.param(SECURETAR_CREATE_VERSION, id="securetar_v2"),
        pytest.param(SECURETAR_V3_CREATE_VERSION, id="securetar_v3"),
    ],
)
async def test_restore_wrong_password(
    coresys: CoreSys, tmp_supervisor_data: Path, create_version: int
):
    """Test restore with a wrong password raises BackupInvalidError."""
    existing = coresys.config.path_homeassistant / "configuration.yaml"
    existing.write_text("keep")

    backup_file = tmp_supervisor_data / "backup.tar"
    with (
        SecureTarArchive(
            backup_file, "w", password="right", create_version=create_version
        ) as archive,
        archive.create_tar("./homeassistant.tar.gz") as inner_tar,
    ):
        info = tarfile.TarInfo("data/configuration.yaml")
        info.size = 7
        inner_tar.addfile(info, io.BytesIO(b"restore"))

    with tarfile.open(backup_file, "r:") as outer_tar:
        tar_file = SecureTarFile(
            fileobj=outer_tar.extractfile(outer_tar.getmembers()[0]),
            password="wrong",
            gzip=True,
        )
        with pytest.raises(BackupInvalidError) as exc_info:
            await coresys.homeassistant.restore(tar_file)

    assert isinstance(exc_info.value.__cause__, SecureTarError)
    assert existing.read_text() == "keep"


@pytest.mark.parametrize(
    ("env", "updater_images", "expected"),
    [
        pytest.param(
            {},
            {ATTR_HOMEASSISTANT: "ghcr.io/example/{machine}-homeassistant"},
            "ghcr.io/home-assistant/qemux86-64-homeassistant",
            id="default",
        ),
        pytest.param(
            {"SUPERVISOR_VERSION_URL": "https://example.org/{channel}.json"},
            {ATTR_HOMEASSISTANT: "ghcr.io/example/{machine}-homeassistant"},
            "ghcr.io/example/qemux86-64-homeassistant",
            id="version_url",
        ),
        pytest.param(
            {"SUPERVISOR_VERSION_URL": "https://example.org/{channel}.json"},
            {},
            "ghcr.io/home-assistant/qemux86-64-homeassistant",
            id="version_url_no_image",
        ),
    ],
)
async def test_default_image(
    coresys: CoreSys,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    updater_images: dict[str, str],
    expected: str,
) -> None:
    """Test the default Core image follows a custom version file."""
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    coresys.init_update_sources()
    coresys.updater._data[ATTR_IMAGE] = updater_images  # pylint: disable=protected-access

    assert coresys.homeassistant.default_image == expected
