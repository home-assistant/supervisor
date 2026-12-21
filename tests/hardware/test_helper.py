"""Test hardware utils."""

from datetime import timedelta
import errno
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from supervisor.coresys import CoreSys
from supervisor.hardware.data import Device
from supervisor.hardware.helper import HwHelper
from supervisor.utils.dt import utcnow


def test_have_audio(coresys: CoreSys):
    """Test usb device filter."""
    assert not coresys.hardware.helper.support_audio

    coresys.hardware.update_device(
        Device(
            "sda",
            Path("/dev/sda"),
            Path("/sys/bus/usb/000"),
            "sound",
            None,
            [],
            {"ID_NAME": "xy"},
            [],
        )
    )

    assert coresys.hardware.helper.support_audio


def test_have_usb(coresys: CoreSys):
    """Test usb device filter."""
    assert not coresys.hardware.helper.support_usb

    coresys.hardware.update_device(
        Device(
            "sda",
            Path("/dev/sda"),
            Path("/sys/bus/usb/000"),
            "usb",
            None,
            [],
            {"ID_NAME": "xy"},
            [],
        )
    )

    assert coresys.hardware.helper.support_usb


def test_have_gpio(coresys: CoreSys):
    """Test usb device filter."""
    assert not coresys.hardware.helper.support_gpio

    coresys.hardware.update_device(
        Device(
            "sda",
            Path("/dev/sda"),
            Path("/sys/bus/usb/000"),
            "gpio",
            None,
            [],
            {"ID_NAME": "xy"},
            [],
        )
    )

    assert coresys.hardware.helper.support_gpio


def test_hide_virtual_device(coresys: CoreSys):
    """Test hiding virtual devices."""
    udev_device = MagicMock()

    udev_device.sys_path = "/sys/devices/platform/test"
    assert not coresys.hardware.helper.hide_virtual_device(udev_device)

    udev_device.sys_path = "/sys/devices/virtual/block/test"
    assert coresys.hardware.helper.hide_virtual_device(udev_device)

    udev_device.sys_path = "/sys/devices/virtual/tty/tty1"
    assert coresys.hardware.helper.hide_virtual_device(udev_device)

    udev_device.sys_path = "/sys/devices/virtual/vc/vcs1"
    assert coresys.hardware.helper.hide_virtual_device(udev_device)


async def test_last_boot_error(coresys: CoreSys, caplog: pytest.LogCaptureFixture):
    """Test error reading last boot."""
    with patch(
        "supervisor.hardware.helper.Path.read_text", side_effect=(err := OSError())
    ):
        err.errno = errno.EBADMSG
        assert await coresys.hardware.helper.last_boot() is None

        assert coresys.core.healthy is True
        assert "Can't read stat data" in caplog.text


async def test_boot_id(coresys: CoreSys):
    """Test the boot ID is read once and stripped."""
    with patch(
        "supervisor.hardware.helper.Path.read_text",
        return_value="9f1c2b6e-0c1d-4d2a-8f5e-3b7a1e2d4c5f\n",
    ) as read_text:
        assert (
            await coresys.hardware.helper.boot_id()
            == "9f1c2b6e-0c1d-4d2a-8f5e-3b7a1e2d4c5f"
        )
        assert (
            await coresys.hardware.helper.boot_id()
            == "9f1c2b6e-0c1d-4d2a-8f5e-3b7a1e2d4c5f"
        )

    read_text.assert_called_once()


async def test_boot_id_error(coresys: CoreSys, caplog: pytest.LogCaptureFixture):
    """Test error reading the boot ID."""
    with patch(
        "supervisor.hardware.helper.Path.read_text", side_effect=(err := OSError())
    ):
        err.errno = errno.EBADMSG
        assert await coresys.hardware.helper.boot_id() is None

    assert "Can't read boot ID" in caplog.text


@pytest.mark.parametrize(
    ("boot_offset", "boot_id", "stored_boot_id", "expected"),
    [
        pytest.param(timedelta(0), "a", "a", True, id="supervisor_restart"),
        pytest.param(
            timedelta(seconds=3), "a", "a", True, id="clock_stepped_since_boot"
        ),
        pytest.param(timedelta(0), "b", "a", False, id="host_reboot_same_btime"),
        pytest.param(timedelta(hours=1), "b", "a", False, id="host_reboot"),
        pytest.param(timedelta(0), "a", None, True, id="no_stored_boot_id_restart"),
        pytest.param(
            timedelta(hours=1), "a", None, False, id="no_stored_boot_id_reboot"
        ),
        pytest.param(timedelta(0), None, "a", True, id="no_boot_id_restart"),
        pytest.param(timedelta(hours=1), None, "a", False, id="no_boot_id_reboot"),
    ],
)
async def test_is_same_boot(
    coresys: CoreSys,
    boot_offset: timedelta,
    boot_id: str | None,
    stored_boot_id: str | None,
    expected: bool,
):
    """Test the boot ID decides when known, the boot time only as fallback."""
    stored_boot = utcnow()
    coresys.config.last_boot = stored_boot
    if stored_boot_id:
        coresys.config.last_boot_id = stored_boot_id

    with (
        patch.object(HwHelper, "last_boot", return_value=stored_boot + boot_offset),
        patch.object(HwHelper, "boot_id", return_value=boot_id),
    ):
        assert await coresys.hardware.helper.is_same_boot() is expected
