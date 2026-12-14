"""Test check for disk writes that wear out flash storage."""

# pylint: disable=import-error,protected-access
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest

from supervisor.const import CoreState
from supervisor.coresys import CoreSys
from supervisor.resolution.checks.disk_writes import CheckDiskWrites
from supervisor.resolution.const import ContextType, IssueType
from supervisor.resolution.data import Issue

DAY = 86400
# A 32 GiB eMMC, as on a Home Assistant Green, in 512-byte sectors
DISK_SECTORS = 67108864


@pytest.fixture(name="emmc_sysfs")
def fixture_emmc_sysfs(coresys: CoreSys, tmp_path: Path) -> Generator[Path]:
    """Mock an eMMC data disk.

    Only the sysfs and mountinfo reads are faked, so the check runs the real
    lookup from the Supervisor data path down to the disk's write counter.
    """
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        f"790 750 179:8 /supervisor {coresys.config.path_supervisor} rw,relatime "
        "master:118 - ext4 /dev/mmcblk0p8 rw,commit=30\n",
        encoding="utf-8",
    )
    (tmp_path / "size").write_text(f"{DISK_SECTORS}\n", encoding="utf-8")
    (tmp_path / "rotational").write_text("0\n", encoding="utf-8")
    with (
        patch("supervisor.hardware.disk._MOUNTINFO", mountinfo),
        patch("supervisor.hardware.disk.Path.is_block_device", return_value=True),
        patch(
            "supervisor.hardware.disk.Path.resolve",
            return_value=Path(
                "/sys/devices/platform/fe310000.mmc/mmc_host/mmc0/mmc0:0001/block/mmcblk0/mmcblk0p8"
            ),
        ),
        patch("supervisor.hardware.disk._BLOCK_DEVICE_STAT", str(tmp_path / "stat")),
        patch("supervisor.hardware.disk._BLOCK_DEVICE_SIZE", str(tmp_path / "size")),
        patch(
            "supervisor.hardware.disk._BLOCK_DEVICE_ROTATIONAL",
            str(tmp_path / "rotational"),
        ),
    ):
        yield tmp_path


def write_stat(sysfs: Path, full_writes: float) -> None:
    """Write a block device stat file with sectors written (field 7)."""
    sectors = int(full_writes * DISK_SECTORS)
    (sysfs / "stat").write_text(f"1 2 3 4 5 6 {sectors} 8 9 10 11\n", encoding="utf-8")


async def test_base(coresys: CoreSys):
    """Test check basics."""
    disk_writes = CheckDiskWrites(coresys)
    assert disk_writes.slug == "disk_writes"
    assert disk_writes.enabled


@pytest.mark.parametrize(
    ("full_writes", "uptime", "has_issue"),
    [
        pytest.param(2.0, 2 * DAY, True, id="1.0-per-day"),
        pytest.param(1.9, 2 * DAY, False, id="0.95-per-day"),
        pytest.param(5.0, DAY / 2, False, id="under-a-day-uptime"),
    ],
)
async def test_check(
    coresys: CoreSys,
    emmc_sysfs: Path,
    full_writes: float,
    uptime: float,
    has_issue: bool,
):
    """Test issue is created when the write rate reaches the threshold."""
    disk_writes = CheckDiskWrites(coresys)
    await coresys.core.set_state(CoreState.RUNNING)
    write_stat(emmc_sysfs, full_writes)

    with patch("time.clock_gettime", return_value=uptime):
        await disk_writes()

    assert (
        Issue(IssueType.HIGH_DISK_WRITES, ContextType.SYSTEM)
        in coresys.resolution.issues
    ) is has_issue


async def test_check_rotational_disk(coresys: CoreSys, emmc_sysfs: Path):
    """Test spinning disks are ignored, since writes don't wear them out."""
    disk_writes = CheckDiskWrites(coresys)
    await coresys.core.set_state(CoreState.RUNNING)
    write_stat(emmc_sysfs, 10.0)
    (emmc_sysfs / "rotational").write_text("1\n", encoding="utf-8")

    with patch("time.clock_gettime", return_value=2 * DAY):
        await disk_writes()

    assert not coresys.resolution.issues


async def test_issue_dismissed(coresys: CoreSys, emmc_sysfs: Path):
    """Test issue is dismissed once the write rate drops."""
    disk_writes = CheckDiskWrites(coresys)
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.resolution.create_issue(IssueType.HIGH_DISK_WRITES, ContextType.SYSTEM)
    write_stat(emmc_sysfs, 1.0)

    with patch("time.clock_gettime", return_value=10 * DAY):
        await disk_writes()

    assert not coresys.resolution.issues


async def test_did_run(coresys: CoreSys):
    """Test that the check ran as expected."""
    disk_writes = CheckDiskWrites(coresys)
    should_run = disk_writes.states
    should_not_run = [state for state in CoreState if state not in should_run]
    assert len(should_run) != 0
    assert len(should_not_run) != 0

    with patch(
        "supervisor.resolution.checks.disk_writes.CheckDiskWrites.run_check",
        return_value=None,
    ) as check:
        for state in should_run:
            await coresys.core.set_state(state)
            await disk_writes()
            check.assert_called_once()
            check.reset_mock()

        for state in should_not_run:
            await coresys.core.set_state(state)
            await disk_writes()
            check.assert_not_called()
            check.reset_mock()
