"""Test updater files."""

import asyncio
from copy import deepcopy
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from awesomeversion import AwesomeVersion
import pytest

from supervisor.const import (
    ATTR_HASSOS_UNRESTRICTED,
    ATTR_HASSOS_UPGRADE,
    CoreState,
    UpdateChannel,
)
from supervisor.coresys import CoreSys
from supervisor.dbus.const import ConnectivityState
from supervisor.exceptions import UpdaterError, UpdaterJobError
from supervisor.resolution.const import UnsupportedReason
from supervisor.supervisor import Supervisor
from supervisor.updater import CHANNEL_FETCH_ATTEMPTS, Updater

from tests.common import MockResponse, load_binary_fixture
from tests.dbus_service_mocks.network_manager import (
    NetworkManager as NetworkManagerService,
)

URL_TEST = "https://version.home-assistant.io/stable.json"


@pytest.mark.usefixtures("no_job_throttle")
async def test_fetch_versions(
    coresys: CoreSys, mock_update_data: MockResponse, supervisor_internet: AsyncMock
) -> None:
    """Test download and sync version."""

    coresys.security.force = True
    task = await coresys.updater.fetch_data()
    assert task
    await task

    data = json.loads(await mock_update_data.text())
    assert coresys.updater.version_supervisor == data["supervisor"]
    assert coresys.updater.version_homeassistant == data["homeassistant"]["default"]

    assert coresys.updater.version_audio == data["audio"]
    assert coresys.updater.version_cli == data["cli"]
    assert coresys.updater.version_dns == data["dns"]
    assert coresys.updater.version_multicast == data["multicast"]
    assert coresys.updater.version_observer == data["observer"]

    assert coresys.updater.image_homeassistant == data["images"]["core"].format(
        machine=coresys.machine
    )

    assert coresys.updater.image_supervisor == data["images"]["supervisor"].format(
        arch=coresys.arch.supervisor
    )
    assert coresys.updater.image_cli == data["images"]["cli"].format(
        arch=coresys.arch.supervisor
    )
    assert coresys.updater.image_audio == data["images"]["audio"].format(
        arch=coresys.arch.supervisor
    )
    assert coresys.updater.image_dns == data["images"]["dns"].format(
        arch=coresys.arch.supervisor
    )
    assert coresys.updater.image_observer == data["images"]["observer"].format(
        arch=coresys.arch.supervisor
    )
    assert coresys.updater.image_multicast == data["images"]["multicast"].format(
        arch=coresys.arch.supervisor
    )


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
@pytest.mark.parametrize(
    ("env", "url"),
    [
        pytest.param({}, URL_TEST, id="default"),
        pytest.param(
            {"SUPERVISOR_VERSION_URL": "https://example.org/{channel}.json"},
            "https://example.org/stable.json",
            id="version_url",
        ),
        pytest.param(
            {
                "SUPERVISOR_VERSION_URL": "https://example.org/{channel}.json",
                "SUPERVISOR_OS_UPDATE_REPO": "example/haos",
            },
            URL_TEST,
            id="both_set",
        ),
    ],
)
async def test_fetch_versions_url(
    coresys: CoreSys,
    mock_update_data: MockResponse,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    url: str,
) -> None:
    """Test the version file is fetched from the override URL if set."""
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    coresys.init_update_sources()

    task = await coresys.updater.fetch_data()
    assert task
    assert await task == UpdateChannel.STABLE

    assert coresys.websession.get.call_args_list[0].args[0] == url
    assert coresys.updater.version_supervisor == AwesomeVersion("2024.10.0")


def _fetch_result(channel: UpdateChannel) -> asyncio.Future[UpdateChannel]:
    """Return a finished fetch task that stored data of the channel."""
    future: asyncio.Future[UpdateChannel] = asyncio.get_running_loop().create_future()
    future.set_result(channel)
    return future


def _fetch_error() -> asyncio.Future[UpdateChannel]:
    """Return a finished fetch task that failed."""
    future: asyncio.Future[UpdateChannel] = asyncio.get_running_loop().create_future()
    future.set_exception(UpdaterError("Can't fetch versions"))
    return future


async def test_fetch_data_for_channel_retries(coresys: CoreSys) -> None:
    """Test fetching for a new channel retries until it stores data of that channel."""
    coresys.updater.channel = UpdateChannel.BETA
    fetches = [
        None,
        _fetch_error(),
        _fetch_result(UpdateChannel.STABLE),
        _fetch_result(UpdateChannel.BETA),
    ]

    with (
        patch.object(Updater, "fetch_data", side_effect=fetches) as fetch_data,
        patch("supervisor.updater.asyncio.sleep") as sleep,
        patch.object(Updater, "reload") as reload,
    ):
        await coresys.updater.fetch_data_for_channel()

    assert fetch_data.call_count == 4
    assert sleep.call_count == 3
    reload.assert_not_called()


async def test_fetch_data_for_channel_gives_up(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
) -> None:
    """Test fetching for a new channel stops after a limited number of attempts."""
    coresys.updater.channel = UpdateChannel.BETA

    with (
        patch.object(Updater, "fetch_data", return_value=None) as fetch_data,
        patch("supervisor.updater.asyncio.sleep"),
    ):
        await coresys.updater.fetch_data_for_channel()

    assert fetch_data.call_count == CHANNEL_FETCH_ATTEMPTS
    assert "Can't fetch update data for the beta channel" in caplog.text


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
async def test_fetch_versions_url_channel_mismatch(
    coresys: CoreSys,
    mock_update_data: MockResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test a version file from the override URL must match the channel."""
    monkeypatch.setenv("SUPERVISOR_VERSION_URL", "https://example.org/version.json")
    coresys.init_update_sources()
    coresys.updater.channel = UpdateChannel.BETA

    task = await coresys.updater.fetch_data()
    assert task
    with pytest.raises(UpdaterError, match="Invalid data"):
        await task


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
async def test_fetch_versions_missing_key_keeps_data(
    coresys: CoreSys, mock_update_data: MockResponse
) -> None:
    """Test version data is left unchanged when the version file misses a key."""
    task = await coresys.updater.fetch_data()
    assert task
    await task
    data_before = deepcopy(coresys.updater._data)  # pylint: disable=protected-access

    version_data = json.loads(await mock_update_data.text())
    version_data["supervisor"] = "2099.1.0"
    del version_data["images"]["multicast"]
    mock_update_data.update_text(json.dumps(version_data))

    task = await coresys.updater.fetch_data()
    assert task
    with pytest.raises(UpdaterError, match="Can't process version data"):
        await task

    assert coresys.updater._data == data_before  # pylint: disable=protected-access


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
@pytest.mark.parametrize(
    ("image", "value"),
    [
        pytest.param("core", "ghcr.io/example/{arch}-homeassistant", id="core_arch"),
        pytest.param(
            "supervisor",
            "ghcr.io/example/{machine}-supervisor",
            id="supervisor_machine",
        ),
        pytest.param("cli", "ghcr.io/example/{arch[0]}-cli", id="cli_index"),
        pytest.param("dns", None, id="dns_not_a_string"),
    ],
)
async def test_fetch_versions_invalid_image_keeps_data(
    coresys: CoreSys,
    mock_update_data: MockResponse,
    monkeypatch: pytest.MonkeyPatch,
    image: str,
    value: str | None,
) -> None:
    """Test a custom version file with an invalid image template is rejected."""
    monkeypatch.setenv("SUPERVISOR_VERSION_URL", "https://example.org/{channel}.json")
    coresys.init_update_sources()
    task = await coresys.updater.fetch_data()
    assert task
    await task
    data_before = deepcopy(coresys.updater._data)  # pylint: disable=protected-access

    version_data = json.loads(await mock_update_data.text())
    version_data["supervisor"] = "2099.1.0"
    version_data["images"][image] = value
    mock_update_data.update_text(json.dumps(version_data))

    task = await coresys.updater.fetch_data()
    assert task
    with pytest.raises(UpdaterError, match=f"Invalid {image} image"):
        await task

    assert coresys.updater._data == data_before  # pylint: disable=protected-access


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
async def test_fetch_versions_upstream_accepts_new_placeholder(
    coresys: CoreSys, mock_update_data: MockResponse
) -> None:
    """Test the upstream version file is stored with a placeholder this version lacks."""
    version_data = json.loads(await mock_update_data.text())
    version_data["supervisor"] = "2099.1.0"
    version_data["images"]["core"] = "ghcr.io/home-assistant/{arch}-homeassistant"
    mock_update_data.update_text(json.dumps(version_data))

    task = await coresys.updater.fetch_data()
    assert task
    await task

    assert coresys.updater.version_supervisor == AwesomeVersion("2099.1.0")


@pytest.mark.usefixtures("no_job_throttle")
@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("3.1", "3.13"),
        ("4.5", "4.20"),
        ("5.0", "5.13"),
        ("6.4", "6.6"),
        ("4.20", "5.13"),
        ("4.21", "5.13"),
        ("5.14", "6.6"),
        ("11.5", "15.2"),
        ("11.6", "15.2"),
        ("13.1", "15.2"),
        ("15.2", "18.4"),
        ("16.3", "18.4"),
        ("18.3", "18.4"),
        ("18.4", "19.1"),
        ("18.5", "19.1"),
        ("19.0", "19.1"),
    ],
)
async def test_os_update_path(
    coresys: CoreSys,
    version: str,
    expected: str,
    mock_update_data: AsyncMock,
    supervisor_internet: AsyncMock,
):
    """Test OS upgrade path across major versions."""
    coresys.os._board = "rpi4-64"  # pylint: disable=protected-access
    coresys.os._version = AwesomeVersion(version)  # pylint: disable=protected-access
    task = await coresys.updater.fetch_data()
    assert task
    await task

    assert coresys.updater.version_hassos == AwesomeVersion(expected)


@pytest.mark.usefixtures("no_job_throttle")
async def test_delayed_fetch_for_connectivity(
    coresys: CoreSys,
    network_manager_service: NetworkManagerService,
    websession: MagicMock,
):
    """Test initial version fetch waits for connectivity on load."""
    coresys.websession.get = MagicMock()
    coresys.websession.get.return_value.__aenter__.return_value.status = 200
    coresys.websession.get.return_value.__aenter__.return_value.read.return_value = (
        load_binary_fixture("version_stable.json")
    )
    coresys.websession.head = AsyncMock()

    # Start with no connectivity and confirm there is no version fetch on load
    coresys.supervisor._connectivity = False  # pylint: disable=protected-access
    network_manager_service.connectivity = ConnectivityState.CONNECTIVITY_NONE.value
    await coresys.host.network.load()
    await coresys.host.network.check_connectivity()

    await coresys.updater.load()
    await coresys.updater.reload()
    coresys.websession.get.assert_not_called()

    # Now signal host has connectivity. This causes a series of async tasks to
    # eventually do a version fetch, wait for all of them to complete to assert
    network_manager_service.emit_properties_changed(
        {"Connectivity": ConnectivityState.CONNECTIVITY_FULL}
    )
    await network_manager_service.ping()
    await coresys.block_till_done()

    coresys.websession.get.assert_called_once()
    assert (
        coresys.websession.get.call_args[0][0]
        == "https://version.home-assistant.io/stable.json"
    )


@pytest.mark.usefixtures("no_job_throttle")
async def test_load_calls_reload_when_os_board_without_version(
    coresys: CoreSys, mock_update_data: MockResponse, supervisor_internet: AsyncMock
) -> None:
    """Test load calls reload when OS board exists but no version_hassos_unrestricted."""
    # Set up OS board but no version data
    coresys.os._board = "rpi4-64"  # pylint: disable=protected-access
    coresys.security.force = True

    # Mock reload to verify it gets called
    with patch.object(coresys.updater, "reload", new_callable=AsyncMock) as mock_reload:
        await coresys.updater.load()
        mock_reload.assert_called_once()


@pytest.mark.usefixtures("no_job_throttle")
async def test_load_skips_reload_when_os_board_with_version(
    coresys: CoreSys, mock_update_data: MockResponse, supervisor_internet: AsyncMock
) -> None:
    """Test load skips reload when OS board exists and version_hassos_unrestricted is set."""
    # Set up OS board and version data
    coresys.os._board = "rpi4-64"  # pylint: disable=protected-access
    coresys.security.force = True

    # Pre-populate version_hassos_unrestricted by setting it directly on the data dict
    # Use the same approach as other tests that modify internal state
    coresys.updater._data[ATTR_HASSOS_UNRESTRICTED] = AwesomeVersion("13.1")  # pylint: disable=protected-access

    # Mock reload to verify it doesn't get called
    with patch.object(coresys.updater, "reload", new_callable=AsyncMock) as mock_reload:
        await coresys.updater.load()
        mock_reload.assert_not_called()


@pytest.mark.usefixtures("no_job_throttle")
async def test_load_skips_reload_when_no_os_board(
    coresys: CoreSys, mock_update_data: MockResponse, supervisor_internet: AsyncMock
) -> None:
    """Test load skips reload when no OS board is set."""
    # Ensure no OS board is set
    coresys.os._board = None  # pylint: disable=protected-access

    # Mock reload to verify it doesn't get called
    with patch.object(coresys.updater, "reload", new_callable=AsyncMock) as mock_reload:
        await coresys.updater.load()
        mock_reload.assert_not_called()


async def test_fetch_data_no_update_when_os_unsupported(
    coresys: CoreSys, websession: MagicMock
) -> None:
    """Test that fetch_data doesn't update data when OS is unsupported."""
    # Store initial versions to compare later
    initial_supervisor_version = coresys.updater.version_supervisor
    initial_homeassistant_version = coresys.updater.version_homeassistant
    initial_hassos_version = coresys.updater.version_hassos

    coresys.websession.head = AsyncMock()

    # Mark OS as unsupported by adding UnsupportedReason.OS_VERSION
    coresys.resolution.unsupported.add(UnsupportedReason.OS_VERSION)

    # Attempt to fetch data should fail due to OS_SUPPORTED condition
    with pytest.raises(
        UpdaterJobError, match="blocked from execution, unsupported OS version"
    ):
        await coresys.updater.fetch_data()

    # Verify that versions were not updated
    assert coresys.updater.version_supervisor == initial_supervisor_version
    assert coresys.updater.version_homeassistant == initial_homeassistant_version
    assert coresys.updater.version_hassos == initial_hassos_version


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
async def test_reload_triggers_supervisor_update(
    coresys: CoreSys, mock_update_data: MockResponse
) -> None:
    """Test a reload starts the supervisor update when a newer version is found."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    await coresys.core.set_state(CoreState.RUNNING)

    with (
        patch.object(
            Supervisor,
            "version",
            new=PropertyMock(return_value=AwesomeVersion("2024.10.0")),
        ),
        patch.object(Supervisor, "update") as update,
    ):
        await coresys.updater.reload()
        assert coresys.supervisor.latest_version == AwesomeVersion("2024.10.0")
        await coresys.block_till_done()
        update.assert_not_called()

        version_data = await mock_update_data.text()
        mock_update_data.update_text(version_data.replace("2024.10.0", "2024.10.1"))
        await coresys.updater.reload()
        await coresys.block_till_done()
        update.assert_called_once()


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
async def test_reload_without_supervisor_auto_update(
    coresys: CoreSys, mock_update_data: MockResponse
) -> None:
    """Test a reload can leave a found supervisor update to the next reload."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    await coresys.core.set_state(CoreState.RUNNING)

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
        await coresys.updater.reload(auto_update_supervisor=False)
        assert coresys.supervisor.need_update
        await coresys.block_till_done()
        update.assert_not_called()

        await coresys.updater.reload()
        await coresys.block_till_done()
        update.assert_called_once()


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
async def test_reload_skips_supervisor_update_during_startup(
    coresys: CoreSys, mock_update_data: MockResponse
) -> None:
    """Test a reload during startup leaves the supervisor update to the startup."""
    coresys.hardware.disk.get_disk_free_space = lambda x: 5000
    await coresys.core.set_state(CoreState.STARTUP)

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
        await coresys.updater.reload()
        assert coresys.supervisor.need_update
        await coresys.block_till_done()
        update.assert_not_called()


def _github_release(
    tag: str, board: str = "rpi4-64", prerelease: bool = False
) -> dict[str, Any]:
    """Return a GitHub release object with an update bundle for the board."""
    name = f"haos_{board}-{tag}.raucb"
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "draft": False,
        "assets": [{"name": name, "browser_download_url": f"https://example/{name}"}],
    }


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
@pytest.mark.parametrize(
    ("releases", "expected"),
    [
        pytest.param(
            MockResponse(text=json.dumps([_github_release("11.0")])),
            AwesomeVersion("11.0"),
            id="release",
        ),
        pytest.param(
            MockResponse(text=json.dumps([_github_release("11.0", "ova")])),
            None,
            id="missing_asset",
        ),
        pytest.param(
            MockResponse(
                text=json.dumps([_github_release("12.0.rc1", prerelease=True)])
            ),
            None,
            id="prerelease_only",
        ),
        pytest.param(MockResponse(status=403), AwesomeVersion("10.1"), id="error"),
    ],
)
async def test_fetch_versions_os_update_repo(
    coresys: CoreSys,
    mock_update_data: MockResponse,
    monkeypatch: pytest.MonkeyPatch,
    releases: MockResponse,
    expected: AwesomeVersion | None,
) -> None:
    """Test the OS version comes from GitHub releases with an OS update repo.

    A fetch error keeps the cached version.
    """
    monkeypatch.setenv("SUPERVISOR_OS_UPDATE_REPO", "example/haos")
    coresys.init_update_sources()
    coresys.os._board = "rpi4-64"  # pylint: disable=protected-access
    coresys.os._version = AwesomeVersion("10.0")  # pylint: disable=protected-access
    coresys.updater._data[ATTR_HASSOS_UNRESTRICTED] = AwesomeVersion("10.1")  # pylint: disable=protected-access
    coresys.websession.get = MagicMock(side_effect=[mock_update_data, releases])

    task = await coresys.updater.fetch_data()
    assert task
    await task

    assert (
        coresys.websession.get.call_args.args[0]
        == "https://api.github.com/repos/example/haos/releases?per_page=100"
    )
    assert coresys.updater.version_supervisor == AwesomeVersion("2024.10.0")
    assert coresys.updater.version_hassos_unrestricted == expected
    assert coresys.updater.version_hassos == expected
    assert coresys.updater.ota_url is None


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
async def test_fetch_versions_os_update_repo_channel_change(
    coresys: CoreSys, mock_update_data: MockResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a channel change while fetching OS releases discards the data."""
    monkeypatch.setenv("SUPERVISOR_OS_UPDATE_REPO", "example/haos")
    coresys.init_update_sources()
    coresys.os._board = "rpi4-64"  # pylint: disable=protected-access
    releases = MockResponse(
        text=json.dumps([_github_release("12.0.rc1", prerelease=True)])
    )

    responses = iter([mock_update_data, releases])

    def get(url: str, **_kwargs: Any) -> MockResponse:
        if url.startswith("https://api.github.com"):
            coresys.updater.channel = UpdateChannel.BETA
        return next(responses)

    coresys.websession.get = MagicMock(side_effect=get)

    task = await coresys.updater.fetch_data()
    assert task
    with pytest.raises(UpdaterError, match="Channel changed"):
        await task

    assert coresys.updater.version_supervisor is None
    assert coresys.updater.version_hassos_unrestricted is None


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param({}, AwesomeVersion("12.0.rc1"), id="version_file"),
        pytest.param(
            {"SUPERVISOR_OS_UPDATE_REPO": "example/haos"}, None, id="os_update_repo"
        ),
    ],
)
async def test_channel_change_clears_os_version(
    coresys: CoreSys,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    expected: AwesomeVersion | None,
) -> None:
    """Test a channel change drops the OS version from GitHub releases."""
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    coresys.init_update_sources()
    coresys.updater.channel = UpdateChannel.BETA
    coresys.updater._data[ATTR_HASSOS_UNRESTRICTED] = AwesomeVersion("12.0.rc1")  # pylint: disable=protected-access

    coresys.updater.channel = UpdateChannel.BETA
    assert coresys.updater.version_hassos_unrestricted == AwesomeVersion("12.0.rc1")

    coresys.updater.channel = UpdateChannel.STABLE
    assert coresys.updater.version_hassos_unrestricted == expected


@pytest.mark.usefixtures("no_job_throttle", "supervisor_internet")
async def test_fetch_versions_os_update_repo_error_after_channel_change(
    coresys: CoreSys, mock_update_data: MockResponse, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a failed fetch after a channel change offers no OS version."""
    monkeypatch.setenv("SUPERVISOR_OS_UPDATE_REPO", "example/haos")
    coresys.init_update_sources()
    coresys.os._board = "rpi4-64"  # pylint: disable=protected-access
    coresys.updater.channel = UpdateChannel.BETA
    coresys.updater._data[ATTR_HASSOS_UNRESTRICTED] = AwesomeVersion("12.0.rc1")  # pylint: disable=protected-access
    coresys.updater.channel = UpdateChannel.STABLE
    coresys.websession.get = MagicMock(
        side_effect=[mock_update_data, MockResponse(status=403)]
    )

    task = await coresys.updater.fetch_data()
    assert task
    await task

    assert coresys.updater.version_supervisor == AwesomeVersion("2024.10.0")
    assert coresys.updater.version_hassos_unrestricted is None


async def test_os_update_repo_ignores_upgrade_map(
    coresys: CoreSys, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the upgrade map is ignored with an OS update repo."""
    monkeypatch.setenv("SUPERVISOR_OS_UPDATE_REPO", "example/haos")
    coresys.init_update_sources()
    coresys.os._version = AwesomeVersion("15.2")  # pylint: disable=protected-access
    coresys.updater._data[ATTR_HASSOS_UNRESTRICTED] = AwesomeVersion("19.1")  # pylint: disable=protected-access
    coresys.updater._data[ATTR_HASSOS_UPGRADE] = {"15": "15.2", "16": "16.3"}  # pylint: disable=protected-access

    assert coresys.updater.version_hassos == AwesomeVersion("19.1")
