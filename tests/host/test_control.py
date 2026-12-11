"""Test host control."""

import asyncio
from unittest.mock import patch

from dbus_fast import DBusError, ErrorType
import pytest

from supervisor.coresys import CoreSys
from supervisor.exceptions import HostInvalidHostnameError

from tests.dbus_service_mocks.base import DBusServiceMock
from tests.dbus_service_mocks.hostname import Hostname as HostnameService
from tests.dbus_service_mocks.logind import Logind as LogindService
from tests.dbus_service_mocks.timedate import TimeDate as TimeDateService


async def test_set_hostname(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
):
    """Test set hostname."""
    hostname_service: HostnameService = all_dbus_services["hostname"]
    hostname_service.SetStaticHostname.calls.clear()

    assert coresys.dbus.hostname.hostname == "homeassistant-n2"

    await coresys.host.control.set_hostname("test")
    assert hostname_service.SetStaticHostname.calls == [("test", False)]
    await hostname_service.ping()
    assert coresys.dbus.hostname.hostname == "test"


async def test_set_hostname_rejected_by_host(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
):
    """A hostname rejected by hostnamed surfaces as HostInvalidHostnameError."""
    hostname_service: HostnameService = all_dbus_services["hostname"]
    hostname_service.response_set_static_hostname = DBusError(
        ErrorType.INVALID_ARGS, "Invalid static hostname 'bad name'"
    )

    with pytest.raises(HostInvalidHostnameError) as exc_info:
        await coresys.host.control.set_hostname("bad name")

    assert exc_info.value.error_key == "host_invalid_hostname"
    assert exc_info.value.extra_fields == {"hostname": "bad name"}
    assert str(exc_info.value) == "Invalid hostname 'bad name'"


@pytest.mark.parametrize("os_available", ["16.2"], indirect=True)
async def test_set_timezone(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
    os_available: str,
):
    """Test set timezone."""
    timedate_service: TimeDateService = all_dbus_services["timedate"]
    timedate_service.SetTimezone.calls.clear()

    assert coresys.dbus.timedate.timezone == "Etc/UTC"

    await coresys.host.control.set_timezone("Europe/Prague")
    assert timedate_service.SetTimezone.calls == [("Europe/Prague", False)]


@pytest.mark.parametrize("os_available", ["16.1"], indirect=True)
async def test_set_timezone_unsupported(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
    os_available: str,
):
    """Test DBus call is not made when OS doesn't support it."""
    timedate_service: TimeDateService = all_dbus_services["timedate"]
    timedate_service.SetTimezone.calls.clear()

    await coresys.host.control.set_timezone("Europe/Prague")
    assert timedate_service.SetTimezone.calls == []


@pytest.mark.parametrize(
    ("os_available", "in_process_shutdown"),
    [("18.0", False), ("17.3", True)],
    indirect=["os_available"],
    ids=["new-os", "old-os"],
)
async def test_reboot_graceful_shutdown_gating(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
    os_available: str,
    in_process_shutdown: bool,
):
    """reboot() stops Core in-process only on OS too old for coordinated shutdown."""
    logind_service: LogindService = all_dbus_services["logind"]
    logind_service.Reboot.calls.clear()

    with patch.object(coresys.core, "shutdown") as core_shutdown:
        await coresys.host.control.reboot()

    assert core_shutdown.called is in_process_shutdown
    assert len(logind_service.Reboot.calls) == 1


@pytest.mark.parametrize(
    ("os_available", "in_process_shutdown"),
    [("18.0", False), ("17.3", True)],
    indirect=["os_available"],
    ids=["new-os", "old-os"],
)
async def test_shutdown_graceful_shutdown_gating(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
    os_available: str,
    in_process_shutdown: bool,
):
    """shutdown() stops Core in-process only on OS too old for coordinated shutdown."""
    logind_service: LogindService = all_dbus_services["logind"]
    logind_service.PowerOff.calls.clear()

    with patch.object(coresys.core, "shutdown") as core_shutdown:
        await coresys.host.control.shutdown()

    assert core_shutdown.called is in_process_shutdown
    assert len(logind_service.PowerOff.calls) == 1


@pytest.mark.parametrize(
    ("power_method", "logind_method"),
    [
        pytest.param("reboot", "Reboot", id="reboot"),
        pytest.param("shutdown", "PowerOff", id="shutdown"),
    ],
)
@pytest.mark.parametrize("os_available", ["18.0"], indirect=True)
@pytest.mark.usefixtures("os_available")
async def test_power_waits_for_running_job(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
    power_method: str,
    logind_method: str,
):
    """Test reboot and power off only go to the host once a running job is done."""
    logind_service: LogindService = all_dbus_services["logind"]
    logind_calls = getattr(logind_service, logind_method).calls
    logind_calls.clear()
    job = coresys.jobs.new_job("test_power_running_job", parent_id=None)
    release = asyncio.Event()

    async def run_job() -> None:
        with job.start():
            await release.wait()

    job_task = coresys.create_task(run_job())
    await asyncio.sleep(0)

    power_task = coresys.create_task(getattr(coresys.host.control, power_method)())
    await asyncio.sleep(0.05)
    assert not power_task.done()
    assert not logind_calls

    release.set()
    await job_task
    await power_task
    assert len(logind_calls) == 1


@pytest.mark.parametrize("os_available", ["18.0"], indirect=True)
@pytest.mark.usefixtures("os_available")
async def test_reboot_from_job_does_not_wait_for_it(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
):
    """Test a job which reboots the host does not wait for itself."""
    logind_service: LogindService = all_dbus_services["logind"]
    logind_service.Reboot.calls.clear()

    with coresys.jobs.new_job("test_reboot_from_job", parent_id=None).start():
        await asyncio.wait_for(coresys.host.control.reboot(), 1)

    assert len(logind_service.Reboot.calls) == 1
