"""Test cli plugin."""

import asyncio
from collections.abc import Generator
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

from awesomeversion import AwesomeVersion
import pytest

from supervisor.coresys import CoreSys
from supervisor.docker.cli import DockerCli
from supervisor.docker.manager import DockerAPI
from supervisor.exceptions import (
    CliDisabledError,
    CliNotRunningError,
    CliStartError,
    CliStatsTimeoutError,
    CliUnknownError,
    DockerContainerNotFoundError,
    DockerContainerNotRunningError,
    DockerError,
    DockerStatsTimeoutError,
)


async def test_stats_not_running(coresys: CoreSys):
    """Test stats raises CliNotRunningError when the container isn't running."""
    with (
        patch.object(
            DockerCli,
            "stats",
            AsyncMock(side_effect=DockerContainerNotRunningError(name="hassio_cli")),
        ),
        pytest.raises(CliNotRunningError),
    ):
        await coresys.plugins.cli.stats()

    with (
        patch.object(
            DockerCli,
            "stats",
            AsyncMock(side_effect=DockerContainerNotFoundError(name="hassio_cli")),
        ),
        pytest.raises(CliNotRunningError),
    ):
        await coresys.plugins.cli.stats()


async def test_stats_timeout(coresys: CoreSys):
    """Test stats raises CliStatsTimeoutError on timeout."""
    with (
        patch.object(
            DockerCli,
            "stats",
            AsyncMock(side_effect=DockerStatsTimeoutError(name="hassio_cli")),
        ),
        pytest.raises(CliStatsTimeoutError),
    ):
        await coresys.plugins.cli.stats()


async def test_stats_unknown_error(coresys: CoreSys):
    """Test stats raises CliUnknownError on an unexpected Docker error."""
    with (
        patch.object(DockerCli, "stats", AsyncMock(side_effect=DockerError("boom"))),
        pytest.raises(CliUnknownError),
    ):
        await coresys.plugins.cli.stats()


@pytest.fixture(name="host_cli")
def fixture_host_cli(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Generator[None]:
    """Set SUPERVISOR_HOST_CLI as given in the param dict, unset if missing."""
    monkeypatch.delenv("SUPERVISOR_HOST_CLI", raising=False)
    with patch.dict(os.environ, request.param):
        yield


@pytest.mark.parametrize(
    ("host_cli", "enabled"),
    [
        pytest.param({"SUPERVISOR_HOST_CLI": "1"}, False, id="host-cli"),
        pytest.param({"SUPERVISOR_HOST_CLI": "0"}, True, id="host-cli-off"),
        pytest.param({"SUPERVISOR_HOST_CLI": ""}, True, id="host-cli-empty"),
        pytest.param({}, True, id="host-cli-unset"),
    ],
    indirect=["host_cli"],
)
@pytest.mark.usefixtures("host_cli")
async def test_enabled_by_host_cli(coresys: CoreSys, enabled: bool):
    """Test the cli plugin is disabled when the host OS ships ha itself."""
    assert coresys.plugins.cli.enabled is enabled


@pytest.mark.parametrize("host_cli", [{"SUPERVISOR_HOST_CLI": "1"}], indirect=True)
@pytest.mark.usefixtures("host_cli")
async def test_load_with_host_cli(coresys: CoreSys):
    """Test load removes the cli container and image and drops the token."""
    cli = coresys.plugins.cli
    cli._data["access_token"] = "c_123456"  # pylint: disable=protected-access
    cli.version = AwesomeVersion("2026.11.0")

    with (
        patch.object(DockerCli, "attach") as attach,
        patch.object(DockerCli, "stop") as stop,
        patch.object(DockerAPI, "remove_image") as remove_image,
        patch.object(type(cli), "start") as start,
        patch.object(type(cli), "save_data"),
    ):
        await cli.load()

    attach.assert_not_called()
    start.assert_not_called()
    stop.assert_called_once()
    remove_image.assert_called_once_with(cli.image, AwesomeVersion("2026.11.0"))
    assert cli.version is None
    assert cli.supervisor_token is None


@pytest.mark.parametrize("host_cli", [{}], indirect=True)
@pytest.mark.usefixtures("host_cli")
async def test_load_without_host_cli_installs(coresys: CoreSys):
    """Test load installs the cli plugin again when the host OS has no ha."""
    cli = coresys.plugins.cli
    cli.version = None

    with (
        patch.object(
            DockerCli,
            "get_latest_version",
            return_value=AwesomeVersion("2026.11.0"),
        ),
        patch.object(DockerCli, "attach", side_effect=DockerError()),
        patch.object(DockerCli, "is_running", return_value=False),
        patch.object(type(cli), "install") as install,
        patch.object(type(cli), "start") as start,
    ):
        await cli.load()

    install.assert_called_once()
    start.assert_called_once()


async def test_start_socket_folder_error(coresys: CoreSys, tmp_run_dir: Path):
    """Test start fails without the folder the host OS socket mount needs."""
    # A file in the way makes creating the folder fail
    await asyncio.get_running_loop().run_in_executor(
        None, (tmp_run_dir / "supervisor").write_text, ""
    )

    with (
        patch.object(DockerCli, "run") as run,
        pytest.raises(CliStartError),
    ):
        await coresys.plugins.cli.start()

    run.assert_not_called()


@pytest.mark.parametrize("host_cli", [{"SUPERVISOR_HOST_CLI": "1"}], indirect=True)
@pytest.mark.usefixtures("host_cli")
async def test_rebuild_with_host_cli(coresys: CoreSys):
    """Test rebuild of a disabled cli keeps it without a token."""
    cli = coresys.plugins.cli

    with (
        patch.object(DockerCli, "stop"),
        patch.object(DockerCli, "run") as run,
        patch.object(type(cli), "save_data") as save_data,
        pytest.raises(CliDisabledError),
    ):
        await cli.rebuild()

    run.assert_not_called()
    save_data.assert_not_called()
    assert cli.supervisor_token is None
