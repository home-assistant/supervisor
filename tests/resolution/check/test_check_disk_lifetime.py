"""Test check disk lifetime fixup."""

# pylint: disable=import-error,protected-access
from collections.abc import Generator
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest

from supervisor.const import CoreState
from supervisor.coresys import CoreSys
from supervisor.resolution.checks.disk_lifetime import CheckDiskLifetime
from supervisor.resolution.const import ContextType, IssueType
from supervisor.resolution.data import Issue


async def test_base(coresys: CoreSys):
    """Test check basics."""
    disk_lifetime = CheckDiskLifetime(coresys)
    assert disk_lifetime.slug == "disk_lifetime"
    assert disk_lifetime.enabled


async def test_check_no_data_disk(coresys: CoreSys):
    """Test check when no data disk is available."""
    disk_lifetime = CheckDiskLifetime(coresys)
    await coresys.core.set_state(CoreState.RUNNING)

    # Mock no data disk
    with patch.object(
        type(coresys.dbus.agent.datadisk),
        "current_device",
        new=PropertyMock(return_value=None),
    ):
        await disk_lifetime()

    assert len(coresys.resolution.issues) == 0


@pytest.fixture(name="emmc_life_time")
def fixture_emmc_life_time(coresys: CoreSys, tmp_path: Path) -> Generator[Path]:
    """Mock an eMMC data disk, as on a Home Assistant Green.

    Only the sysfs and mountinfo reads are faked, so the check runs the real
    lifetime lookup from the Supervisor data path down to the disk.
    """
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        f"790 750 179:8 /supervisor {coresys.config.path_supervisor} rw,relatime "
        "master:118 - ext4 /dev/mmcblk0p8 rw,commit=30\n",
        encoding="utf-8",
    )
    with (
        patch.object(
            type(coresys.dbus.agent.datadisk),
            "current_device",
            new=PropertyMock(return_value=Path("/dev/mmcblk0p8")),
        ),
        patch("supervisor.hardware.disk._MOUNTINFO", mountinfo),
        patch("supervisor.hardware.disk.Path.is_block_device", return_value=True),
        patch(
            "supervisor.hardware.disk.Path.resolve",
            return_value=Path(
                "/sys/devices/platform/fe310000.mmc/mmc_host/mmc0/mmc0:0001/block/mmcblk0/mmcblk0p8"
            ),
        ),
        patch(
            "supervisor.hardware.disk._BLOCK_DEVICE_EMMC_LIFE_TIME",
            str(tmp_path / "{}-life_time"),
        ),
    ):
        yield tmp_path / "mmcblk0-life_time"


# life_time holds the JEDEC type A and B estimates; type B steps are 10%
LIFE_TIME_CASES = [
    pytest.param("0x01 0x01", False, id="new"),
    pytest.param("0x01 0x09", False, id="80%"),
    pytest.param("0x01 0x0A", True, id="90%"),
    pytest.param("0x01 0x0B", True, id="exceeded"),
]


@pytest.mark.parametrize(("life_time", "has_issue"), LIFE_TIME_CASES)
async def test_check_lifetime_threshold(
    coresys: CoreSys, emmc_life_time: Path, life_time: str, has_issue: bool
):
    """Test check against the eMMC life_time thresholds."""
    disk_lifetime = CheckDiskLifetime(coresys)
    await coresys.core.set_state(CoreState.RUNNING)
    emmc_life_time.write_text(f"{life_time}\n", encoding="utf-8")

    await disk_lifetime()

    assert (
        Issue(IssueType.DISK_LIFETIME, ContextType.SYSTEM) in coresys.resolution.issues
    ) is has_issue


@pytest.mark.usefixtures("emmc_life_time")
async def test_check_no_life_time(coresys: CoreSys):
    """Test check when the disk reports no lifetime, as non-eMMC disks do."""
    disk_lifetime = CheckDiskLifetime(coresys)
    await coresys.core.set_state(CoreState.RUNNING)

    await disk_lifetime()

    assert len(coresys.resolution.issues) == 0


async def test_approve_no_data_disk(coresys: CoreSys):
    """Test approve when no data disk is available."""
    disk_lifetime = CheckDiskLifetime(coresys)

    # Mock no data disk
    with patch.object(
        type(coresys.dbus.agent.datadisk),
        "current_device",
        new=PropertyMock(return_value=None),
    ):
        assert not await disk_lifetime.approve_check(
            Issue(IssueType.DISK_LIFETIME, ContextType.SYSTEM)
        )


@pytest.mark.parametrize(("life_time", "approved"), LIFE_TIME_CASES)
async def test_approve_check_lifetime_threshold(
    coresys: CoreSys, emmc_life_time: Path, life_time: str, approved: bool
):
    """Test approve check against the eMMC life_time thresholds."""
    disk_lifetime = CheckDiskLifetime(coresys)
    await coresys.core.set_state(CoreState.RUNNING)
    emmc_life_time.write_text(f"{life_time}\n", encoding="utf-8")

    assert (
        await disk_lifetime.approve_check(
            Issue(IssueType.DISK_LIFETIME, ContextType.SYSTEM)
        )
        is approved
    )


async def test_did_run(coresys: CoreSys):
    """Test that the check ran as expected."""
    disk_lifetime = CheckDiskLifetime(coresys)
    should_run = disk_lifetime.states
    should_not_run = [state for state in CoreState if state not in should_run]
    assert len(should_run) != 0
    assert len(should_not_run) != 0

    with patch(
        "supervisor.resolution.checks.disk_lifetime.CheckDiskLifetime.run_check",
        return_value=None,
    ) as check:
        for state in should_run:
            await coresys.core.set_state(state)
            await disk_lifetime()
            check.assert_called_once()
            check.reset_mock()

        for state in should_not_run:
            await coresys.core.set_state(state)
            await disk_lifetime()
            check.assert_not_called()
            check.reset_mock()
