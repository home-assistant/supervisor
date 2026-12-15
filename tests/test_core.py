"""Testing handling with CoreState."""

# pylint: disable=W0212
import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
import errno
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from awesomeversion import AwesomeVersion
from dbus_fast import DBusError, ErrorType, Variant
import pytest

from supervisor.const import AppStartup, CoreState
from supervisor.core import Core
from supervisor.coresys import CoreSys, CoreSysAttributes
from supervisor.dbus.const import DBUS_ERR_SYSTEMD_NO_SUCH_UNIT
from supervisor.docker.supervisor import DockerSupervisor
from supervisor.exceptions import (
    AppFileReadError,
    DockerError,
    HassioError,
    HomeAssistantCrashError,
    HomeAssistantError,
    JobException,
    SupervisorUpdateError,
    WhoamiSSLError,
)
from supervisor.hardware.helper import HwHelper
from supervisor.homeassistant.core import HomeAssistantCore
from supervisor.host.control import SystemControl
from supervisor.host.info import InfoCenter
from supervisor.jobs import SupervisorJob
from supervisor.jobs.decorator import Job
from supervisor.resolution.const import (
    ContextType,
    IssueType,
    SuggestionType,
    UnhealthyReason,
)
from supervisor.resolution.data import Issue
from supervisor.supervisor import Supervisor
from supervisor.utils.dt import utcnow
from supervisor.utils.whoami import WhoamiData

from tests.dbus_service_mocks.base import DBusServiceMock
from tests.dbus_service_mocks.systemd import Systemd as SystemdService
from tests.dbus_service_mocks.systemd_unit import SystemdUnit as SystemdUnitService


@pytest.mark.parametrize("run_supervisor_state", ["test_file"], indirect=True)
async def test_write_state(run_supervisor_state: MagicMock, coresys: CoreSys):
    """Test write corestate to /run/supervisor."""
    run_supervisor_state.reset_mock()

    await coresys.core.set_state(CoreState.RUNNING)

    run_supervisor_state.write_text.assert_called_with(
        str(CoreState.RUNNING), encoding="utf-8"
    )

    await coresys.core.set_state(CoreState.SHUTDOWN)

    run_supervisor_state.write_text.assert_called_with(
        str(CoreState.SHUTDOWN), encoding="utf-8"
    )


async def test_adjust_system_datetime(coresys: CoreSys, websession: MagicMock):
    """Test _adjust_system_datetime method with successful retrieve_whoami."""
    utc_ts = datetime.now().replace(tzinfo=UTC)
    with patch(
        "supervisor.core.retrieve_whoami",
        new_callable=AsyncMock,
        side_effect=[WhoamiData("Europe/Zurich", utc_ts)],
    ) as mock_retrieve_whoami:
        await coresys.core._adjust_system_datetime()
        mock_retrieve_whoami.assert_called_once()
        assert coresys.core.sys_config.timezone == "Europe/Zurich"

        # Validate we don't retrieve whoami once timezone has been set
        mock_retrieve_whoami.reset_mock()
        await coresys.core._adjust_system_datetime()
        mock_retrieve_whoami.assert_not_called()


async def test_adjust_system_datetime_without_ssl(
    coresys: CoreSys, websession: MagicMock
):
    """Test _adjust_system_datetime method when retrieve_whoami raises WhoamiSSLError."""
    utc_ts = datetime.now().replace(tzinfo=UTC)
    with patch(
        "supervisor.core.retrieve_whoami",
        new_callable=AsyncMock,
        side_effect=[WhoamiSSLError("SSL error"), WhoamiData("Europe/Zurich", utc_ts)],
    ) as mock_retrieve_whoami:
        await coresys.core._adjust_system_datetime()
        assert mock_retrieve_whoami.call_count == 2
        assert mock_retrieve_whoami.call_args_list[0].args[1]
        assert not mock_retrieve_whoami.call_args_list[1].args[1]
        assert coresys.core.sys_config.timezone == "Europe/Zurich"


async def test_adjust_system_datetime_if_time_behind(
    coresys: CoreSys,
    websession: MagicMock,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
):
    """Test _adjust_system_datetime method when current time is ahead more than 1 hour."""
    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_service.StopUnit.calls.clear()
    systemd_unit_service: SystemdUnitService = all_dbus_services["systemd_unit"]
    systemd_unit_service.active_state = "active"
    systemd_unit_service.active_state_read.clear()

    utc_ts = datetime.now().replace(tzinfo=UTC) + timedelta(hours=1, minutes=1)
    with (
        patch(
            "supervisor.core.retrieve_whoami",
            new_callable=AsyncMock,
            side_effect=[WhoamiData("Europe/Zurich", utc_ts)],
        ) as mock_retrieve_whoami,
        patch.object(SystemControl, "set_datetime") as mock_set_datetime,
        patch.object(SystemControl, "set_timezone") as mock_set_timezone,
        patch.object(
            InfoCenter, "dt_synchronized", new=PropertyMock(return_value=False)
        ),
        patch.object(InfoCenter, "use_ntp", new=PropertyMock(return_value=True)),
        patch.object(
            Supervisor, "check_and_update_connectivity"
        ) as mock_check_connectivity,
    ):
        # Start the time adjustment which will wait for timesyncd to stop
        task = asyncio.create_task(coresys.core._adjust_system_datetime())
        # wait_for_active_state installs the PropertiesChanged subscription and
        # then reads ActiveState. Waiting for that read guarantees the client is
        # subscribed before we emit, so the signal cannot be lost to a race.
        await systemd_unit_service.active_state_read.wait()
        # Simulate timesyncd stopping via D-Bus signal
        systemd_unit_service.emit_properties_changed({"ActiveState": "inactive"})
        await task

        mock_retrieve_whoami.assert_called_once()
        mock_set_datetime.assert_called_once()
        mock_check_connectivity.assert_called_once()
        mock_set_timezone.assert_called_once_with("Europe/Zurich")

        # Verify timesyncd was stopped before setting time
        assert systemd_service.StopUnit.calls == [
            ("systemd-timesyncd.service", "replace")
        ]

        # Verify issue was created
        assert any(
            issue.type == IssueType.NTP_SYNC_FAILED
            for issue in coresys.resolution.issues
        )
        assert any(
            suggestion.type == SuggestionType.ENABLE_NTP
            for suggestion in coresys.resolution.suggestions
        )


async def test_adjust_system_datetime_sync_timezone_to_host(
    coresys: CoreSys, websession: MagicMock
):
    """Test _adjust_system_datetime method syncs timezone to host when different."""
    await coresys.core.sys_config.set_timezone("Europe/Prague")

    with (
        patch.object(SystemControl, "set_timezone") as mock_set_timezone,
        patch.object(InfoCenter, "timezone", new=PropertyMock(return_value="Etc/UTC")),
    ):
        await coresys.core._adjust_system_datetime()
        mock_set_timezone.assert_called_once_with("Europe/Prague")


async def test_write_state_failure(
    run_supervisor_state: MagicMock, coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test failure to write corestate to /run/supervisor."""
    err = OSError()
    err.errno = errno.EBADMSG
    run_supervisor_state.write_text.side_effect = err
    await coresys.core.set_state(CoreState.RUNNING)

    assert "Can't update the Supervisor state" in caplog.text
    assert coresys.core.state == CoreState.RUNNING


# Components whose load() method is awaited from Core.setup().
_SETUP_LOAD_COMPONENTS = (
    "api",
    "hardware",
    "dbus",
    "host",
    "os",
    "mounts",
    "docker",
    "updater",
    "plugins",
    "homeassistant",
    "arch",
    "store",
    "apps",
    "backups",
    "services",
    "discovery",
    "ingress",
    "resolution",
)


@pytest.fixture
def mocked_setup_loads(coresys: CoreSys):
    """Replace all load() calls in Core.setup() with AsyncMock."""
    with (
        patch.object(coresys, "init_websession", new=AsyncMock()),
        patch.object(Supervisor, "check_and_update_connectivity", new=AsyncMock()),
        patch.object(coresys.core, "_adjust_system_datetime", new=AsyncMock()),
    ):
        patches = [
            patch.object(getattr(coresys, attr), "load", new=AsyncMock())
            for attr in _SETUP_LOAD_COMPONENTS
        ]
        for p in patches:
            p.start()
        try:
            yield
        finally:
            for p in patches:
                p.stop()


@pytest.mark.usefixtures("mocked_setup_loads")
async def test_setup_app_file_read_error_not_captured(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test setup does not capture AppFileReadError to Sentry but marks unhealthy."""
    coresys.apps.load.side_effect = AppFileReadError(
        app="local_example", error="[Errno 74] Bad message"
    )
    with patch("supervisor.core.async_capture_exception") as capture_mock:
        await coresys.core.setup()

    capture_mock.assert_not_called()
    assert "Fatal error happening on load Task" not in caplog.text
    assert "Error on load Task" in caplog.text
    assert UnhealthyReason.SETUP in coresys.resolution.unhealthy


async def test_connect_failed_supervisor_update_creates_rollback_issue(
    coresys: CoreSys,
):
    """Test a Supervisor update that did not take raises a rollback issue."""
    coresys.config.version = AwesomeVersion("2099.1.0")
    with (
        patch.object(Supervisor, "load", new=AsyncMock()),
        patch.object(Supervisor, "need_update", new=PropertyMock(return_value=True)),
        patch.object(type(coresys.resolution.evaluate), "evaluate_system"),
    ):
        await coresys.core.connect()

    assert (
        Issue(IssueType.UPDATE_ROLLBACK, ContextType.SUPERVISOR, reference="2099.1.0")
        in coresys.resolution.issues
    )
    assert UnhealthyReason.SUPERVISOR in coresys.resolution.unhealthy
    assert coresys.config.version == coresys.supervisor.version


@pytest.mark.usefixtures("mocked_setup_loads")
async def test_setup_unhandled_exception_captured(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test setup captures unhandled exceptions to Sentry and marks unhealthy."""
    coresys.apps.load.side_effect = HassioError("boom")
    with patch("supervisor.core.async_capture_exception") as capture_mock:
        await coresys.core.setup()

    capture_mock.assert_called_once()
    assert "Fatal error happening on load Task" in caplog.text
    assert UnhealthyReason.SETUP in coresys.resolution.unhealthy


@pytest.mark.usefixtures("mocked_setup_loads")
async def test_setup_loads_discovery_before_apps(coresys: CoreSys):
    """Test discovery loads before the apps, whose state changes push its messages."""
    loaded: list[str] = []
    coresys.discovery.load.side_effect = lambda: loaded.append("discovery")
    coresys.apps.load.side_effect = lambda: loaded.append("apps")

    await coresys.core.setup()

    assert loaded == ["discovery", "apps"]


async def test_shutdown_reentrant_waits(coresys: CoreSys):
    """Concurrent shutdown() calls await the in-flight shutdown rather than re-running."""
    call_count = 0
    shutdown_started = asyncio.Event()
    proceed = asyncio.Event()

    original_shutdown = coresys.apps.shutdown

    async def slow_app_shutdown(startup):
        nonlocal call_count
        call_count += 1
        shutdown_started.set()
        await proceed.wait()
        return await original_shutdown(startup)

    await coresys.core.set_state(CoreState.RUNNING)

    with patch.object(coresys.apps, "shutdown", side_effect=slow_app_shutdown):
        task1 = asyncio.create_task(coresys.core.shutdown())
        await shutdown_started.wait()

        # Second call should wait, not start a new shutdown
        task2 = asyncio.create_task(coresys.core.shutdown())
        await asyncio.sleep(0.05)

        proceed.set()
        await asyncio.gather(task1, task2)

    # AppStartup has 4 levels (APPLICATION/SERVICES/SYSTEM/INITIALIZE); a single
    # shutdown call iterates them. A re-entered shutdown would double the count.
    assert call_count == 4
    assert coresys.core._shutdown_event.is_set()


async def test_shutdown_releases_event_when_set_state_cancelled(coresys: CoreSys):
    """Cancellation mid set_state() must still release waiters.

    set_state() updates Core._state before awaiting the run-state file write.
    If cancellation hits during that await, in-memory state is already
    SHUTDOWN. Without the try/finally around set_state(), _shutdown_event
    would never be set and concurrent callers would deadlock on wait().
    """
    await coresys.core.set_state(CoreState.RUNNING)

    cancel_during_write = asyncio.Event()

    async def cancel_during_set_state(*_args, **_kwargs):
        cancel_during_write.set()
        await asyncio.sleep(3600)  # wait long enough to be cancelled

    with patch.object(
        coresys.core, "_write_run_state", side_effect=cancel_during_set_state
    ):
        task = asyncio.create_task(coresys.core.shutdown())
        await cancel_during_write.wait()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    # In-memory state moved to SHUTDOWN before the cancellation point
    assert coresys.core.state == CoreState.SHUTDOWN
    # finally must have run so any future caller does not deadlock
    assert coresys.core._shutdown_event.is_set()


async def test_shutdown_transitions_state(coresys: CoreSys):
    """Shutdown moves Core into SHUTDOWN state so HA Core/WS observers react."""
    await coresys.core.set_state(CoreState.RUNNING)
    await coresys.core.shutdown()
    assert coresys.core.state == CoreState.SHUTDOWN


async def test_teardown_services_does_not_change_state(coresys: CoreSys):
    """Teardown leaves Core state alone so callers (e.g. backup restore) control it."""
    await coresys.core.set_state(CoreState.FREEZE)
    await coresys.core.teardown_services()
    assert coresys.core.state == CoreState.FREEZE


async def test_teardown_services_does_not_stop_plugins(coresys: CoreSys):
    """Plugins must keep running across teardown so restore can talk to them."""
    await coresys.core.set_state(CoreState.FREEZE)
    with patch.object(coresys.plugins, "shutdown") as mock_plugins_shutdown:
        await coresys.core.teardown_services()
    mock_plugins_shutdown.assert_not_called()


async def test_shutdown_stops_plugins(coresys: CoreSys):
    """Real shutdown stops plugins as the final step."""
    await coresys.core.set_state(CoreState.RUNNING)
    with patch.object(coresys.plugins, "shutdown") as mock_plugins_shutdown:
        await coresys.core.shutdown()
    mock_plugins_shutdown.assert_called_once()


@pytest.mark.parametrize(
    "state", [CoreState.STOPPING, CoreState.CLOSE], ids=["stopping", "close"]
)
async def test_shutdown_ignored_during_stop(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture, state: CoreState
):
    """Shutdown is ignored when Supervisor is already stopping."""
    await coresys.core.set_state(state)

    with patch.object(coresys.apps, "shutdown") as mock_app_shutdown:
        await coresys.core.shutdown()

    mock_app_shutdown.assert_not_called()
    assert "Ignoring shutdown request, Supervisor is already stopping" in caplog.text


@pytest.mark.parametrize(
    "state",
    [CoreState.INITIALIZE, CoreState.STARTUP, CoreState.SETUP],
    ids=["initialize", "startup", "setup"],
)
async def test_shutdown_skipped_during_startup(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture, state: CoreState
):
    """Shutdown returns early when Supervisor has not finished starting yet."""
    await coresys.core.set_state(state)

    with patch.object(coresys.apps, "shutdown") as mock_app_shutdown:
        await coresys.core.shutdown()

    mock_app_shutdown.assert_not_called()
    assert (
        "Ignoring shutdown request, Supervisor has not finished starting" in caplog.text
    )


@contextmanager
def _mock_teardown(coresys: CoreSys) -> Generator[MagicMock]:
    """Mock what Core tears down while stopping, return the loop stop mock.

    Not a fixture: the event loop running the test is stopped through
    loop.stop() as well, so the patch must end before the test returns.
    """
    coresys._websession = AsyncMock()  # pylint: disable=protected-access
    with (
        patch.object(coresys.api, "stop", new=AsyncMock()),
        patch.object(coresys.scheduler, "shutdown", new=AsyncMock()),
        patch.object(coresys.docker, "unload", new=AsyncMock()),
        patch.object(coresys.homeassistant.api, "close", new=AsyncMock()),
        patch.object(coresys.ingress, "unload", new=AsyncMock()),
        patch.object(coresys.hardware, "unload", new=AsyncMock()),
        patch.object(coresys.dbus, "unload", new=AsyncMock()),
        patch.object(coresys.loop, "stop") as loop_stop,
    ):
        yield loop_stop


async def test_stop(coresys: CoreSys):
    """Test stop() tears down in STOPPING state without waiting for jobs."""
    await coresys.core.set_state(CoreState.RUNNING)
    job = coresys.jobs.new_job("test_stop_running_job")
    seen_at_api_stop: list[CoreState] = []

    async def api_stop():
        seen_at_api_stop.append(coresys.core.state)

    with (
        _mock_teardown(coresys) as loop_stop,
        patch.object(coresys.api, "stop", new=api_stop),
        job.start(),
    ):
        await coresys.core.stop()

    assert coresys.core.state == CoreState.CLOSE
    assert seen_at_api_stop == [CoreState.STOPPING]
    loop_stop.assert_called_once()


@pytest.mark.parametrize(
    "state", [CoreState.STOPPING, CoreState.CLOSE], ids=["stopping", "close"]
)
@pytest.mark.parametrize(
    "stop_method",
    [
        pytest.param(lambda core: core.stop(), id="stop"),
        pytest.param(lambda core: core.graceful_stop(1), id="graceful_stop"),
    ],
)
async def test_stop_reentry_without_teardown(
    coresys: CoreSys,
    state: CoreState,
    stop_method: Callable[[Core], Awaitable[None]],
):
    """Test stopping while already stopping does nothing."""
    await coresys.core.set_state(state)

    with patch.object(coresys.api, "stop", new=(api_stop := AsyncMock())):
        await stop_method(coresys.core)
        await asyncio.sleep(0)

    api_stop.assert_not_called()
    assert coresys.core.state == state


async def _run_job_until(job: SupervisorJob, release: asyncio.Event) -> None:
    """Keep a job running until released."""
    with job.start():
        await release.wait()


async def test_graceful_stop_waits_for_running_job(coresys: CoreSys):
    """Test graceful_stop() enters STOPPING only once a running job is done."""
    await coresys.core.set_state(CoreState.RUNNING)
    job = coresys.jobs.new_job("test_graceful_stop_job", parent_id=None)
    release = asyncio.Event()
    job_task = coresys.create_task(_run_job_until(job, release))
    await asyncio.sleep(0)

    with _mock_teardown(coresys) as loop_stop:
        stop_task = coresys.create_task(coresys.core.graceful_stop(10))
        await asyncio.sleep(0.05)
        assert not stop_task.done()
        assert coresys.core.state == CoreState.RUNNING

        release.set()
        await job_task
        await stop_task
        await coresys.block_till_done()

    assert coresys.core.state == CoreState.CLOSE
    loop_stop.assert_called_once()


async def test_graceful_stop_returns_in_stopping_before_teardown(coresys: CoreSys):
    """Test graceful_stop() returns in STOPPING while the teardown still runs.

    The API responds to /supervisor/restart once it returns. The state must
    already be STOPPING then, so the system validation middleware rejects
    requests sent after the response.
    """
    await coresys.core.set_state(CoreState.RUNNING)
    teardown_release = asyncio.Event()

    async def blocked_api_stop():
        await teardown_release.wait()

    with (
        _mock_teardown(coresys) as loop_stop,
        patch.object(coresys.api, "stop", new=blocked_api_stop),
        patch.object(
            type(coresys.core), "_update_last_boot", new=AsyncMock()
        ) as update_last_boot,
    ):
        await coresys.core.graceful_stop(10)
        assert coresys.core.state == CoreState.STOPPING
        loop_stop.assert_not_called()

        teardown_release.set()
        await coresys.block_till_done()

    update_last_boot.assert_awaited_once()
    assert coresys.core.state == CoreState.CLOSE
    loop_stop.assert_called_once()


async def test_graceful_stop_after_timeout(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test graceful_stop() stops anyway if a running job does not finish."""
    await coresys.core.set_state(CoreState.RUNNING)
    job = coresys.jobs.new_job("test_graceful_stop_hung_job", parent_id=None)
    release = asyncio.Event()
    job_task = coresys.create_task(_run_job_until(job, release))
    await asyncio.sleep(0)

    with _mock_teardown(coresys) as loop_stop:
        await coresys.core.graceful_stop(0.01)
        assert coresys.core.state == CoreState.STOPPING
        assert (
            "Job(s) still running after waiting 0 seconds, stopping anyway: "
            "test_graceful_stop_hung_job" in caplog.text
        )

        release.set()
        await job_task
        await coresys.block_till_done()

    loop_stop.assert_called_once()


async def test_no_job_starts_between_graceful_stop_wait_and_stopping(coresys: CoreSys):
    """Test a job started right as the last running job ends is refused.

    The second job is started by the task that finishes the first one, in
    the same step that wakes graceful_stop() up. It must not slip in between
    graceful_stop() seeing no running job and Supervisor stopping.
    """

    class TestClass(CoreSysAttributes):
        """Test class."""

        def __init__(self, coresys: CoreSys) -> None:
            """Initialize the test class."""
            self.coresys = coresys
            self.states: list[CoreState] = []

        @Job(name="test_no_job_starts_second", on_condition=JobException)
        async def second(self) -> None:
            """Record the state the job ran in."""
            self.states.append(self.coresys.core.state)

    await coresys.core.set_state(CoreState.RUNNING)
    test = TestClass(coresys)
    first = coresys.jobs.new_job("test_no_job_starts_first", parent_id=None)
    release = asyncio.Event()
    results: list[BaseException | None] = []

    async def first_then_second() -> None:
        with first.start():
            await release.wait()
        results.extend(await asyncio.gather(test.second(), return_exceptions=True))

    with _mock_teardown(coresys):
        chain_task = coresys.create_task(first_then_second())
        await asyncio.sleep(0)
        stop_task = coresys.create_task(coresys.core.graceful_stop(10))
        await asyncio.sleep(0)

        release.set()
        await chain_task
        await stop_task
        await coresys.block_till_done()

    assert len(results) == 1
    assert isinstance(results[0], JobException)
    assert "Supervisor is stopping" in str(results[0])
    assert not test.states
    assert coresys.core.state == CoreState.CLOSE


@pytest.fixture
def core_start_base_mocks(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
):
    """Set up boilerplate mocks for Core.start() that are not under test."""
    # Default config.last_boot is epoch (1970); HwHelper.last_boot returns now →
    # the two differ, so the supervisor-restart early-return is not triggered.

    # By default simulate a fresh boot with no leftover port reservation
    # units: the socket and paired service unit are each checked once during
    # stale-unit cleanup (both raise NoSuchUnit), then the socket unit is
    # checked again while waiting for it to come up, then both units are
    # checked again during the real release before Core starts. Sized
    # generously since a single reservation cycle makes several GetUnit
    # calls across both units.
    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_unit_service: SystemdUnitService = all_dbus_services["systemd_unit"]
    systemd_service.response_get_unit = [
        DBusError(DBUS_ERR_SYSTEMD_NO_SUCH_UNIT, "no such unit"),
        DBusError(DBUS_ERR_SYSTEMD_NO_SUCH_UNIT, "no such unit"),
    ] + [SystemdService.response_get_unit] * 20
    # Link the unit mock so Start/StopUnit calls flip its ActiveState the
    # same way real systemd would, letting wait_for_active_state resolve
    # immediately instead of waiting on a signal that never comes.
    systemd_service.mock_systemd_unit = systemd_unit_service

    with (
        patch.object(coresys.os, "mark_healthy", new=AsyncMock()),
        patch.object(coresys.updater, "reload", new=AsyncMock()),
        patch.object(Supervisor, "need_update", new=PropertyMock(return_value=False)),
        patch.object(
            Supervisor,
            "image",
            new=PropertyMock(
                return_value="ghcr.io/home-assistant/amd64-hassio-supervisor"
            ),
        ),
        patch.object(HwHelper, "last_boot", return_value=utcnow()),
        patch.object(coresys.services, "reset", new=AsyncMock()),
        patch.object(coresys.tasks, "load", new=AsyncMock()),
        patch.object(coresys.host, "reload", new=AsyncMock()),
        patch.object(coresys.resolution, "healthcheck", new=AsyncMock()),
        patch.object(
            HomeAssistantCore,
            "error_state",
            new=PropertyMock(return_value=False),
        ),
        patch.object(coresys.core, "_update_last_boot", new=AsyncMock()),
        patch.object(coresys.homeassistant.websocket, "supervisor_update_event"),
        patch.object(coresys.apps, "boot", new=AsyncMock()),
        patch.object(
            coresys.homeassistant.core, "is_running", new=AsyncMock(return_value=False)
        ),
        patch.object(coresys.homeassistant.core, "start", new=AsyncMock()),
    ):
        coresys.homeassistant.version = AwesomeVersion("2023.8.1")
        yield


@pytest.mark.usefixtures("core_start_base_mocks")
@pytest.mark.parametrize(
    ("http_server_host", "expected_listen"),
    [
        (None, ["0.0.0.0:80", "[::]:80"]),
        (["192.0.2.1", "0.0.0.0"], ["192.0.2.1:80", "0.0.0.0:80"]),
        (["::"], ["[::]:80"]),
    ],
    ids=["no_server_host", "with_server_host", "ipv6_only"],
)
async def test_start_reserves_core_port(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
    http_server_host: list[str] | None,
    expected_listen: list[str],
):
    """On fresh boot, Core's port is reserved on every configured bind address.

    When http_server_host is None the reservation falls back to protecting
    both 0.0.0.0 and :: (both address families); when it is set, every listed
    host is reserved, not just the first one.
    """
    coresys.homeassistant.http_server_host = http_server_host
    assert coresys.homeassistant.api_port == 80

    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_service.StartTransientUnit.calls.clear()
    systemd_service.StopUnit.calls.clear()

    await coresys.core.start()

    # A transient socket unit must be created listening on every address
    assert len(systemd_service.StartTransientUnit.calls) == 1
    unit_name, mode, properties, aux = systemd_service.StartTransientUnit.calls[0]
    assert unit_name == "homeassistant-core-port-reserve.socket"
    assert mode == "replace"
    listen_property = next(value for key, value in properties if key == "Listen")
    assert listen_property == Variant(
        "a(ss)", [("Stream", entry) for entry in expected_listen]
    )
    ipv6_only_property = next(
        value for key, value in properties if key == "BindIPv6Only"
    )
    assert ipv6_only_property == Variant("s", "ipv6-only")

    # The socket must be paired atomically with a holder service, or the
    # first incoming connection during boot would tear the reservation down
    assert len(aux) == 1
    service_name, service_properties = aux[0]
    assert service_name == "homeassistant-core-port-reserve.service"
    service_properties_dict = dict(service_properties)
    assert service_properties_dict["Type"] == Variant("s", "oneshot")
    assert service_properties_dict["RemainAfterExit"] == Variant("b", True)

    # Reservation must be released before Core starts
    assert (
        "homeassistant-core-port-reserve.socket",
        "replace",
    ) in systemd_service.StopUnit.calls
    assert (
        "homeassistant-core-port-reserve.service",
        "replace",
    ) in systemd_service.StopUnit.calls

    # Core must have started
    coresys.homeassistant.core.start.assert_awaited_once()


@pytest.mark.usefixtures("core_start_base_mocks")
async def test_start_port_held_during_app_boot_released_before_core_start(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
):
    """Port reservation unit exists during SYSTEM/SERVICES boot and is stopped before Core starts.

    This verifies that an app attempting to bind Core's port during SYSTEM or
    SERVICES boot would be blocked by the reservation unit, and that the unit
    is stopped in time for Core to bind its own port.
    """
    coresys.homeassistant.http_server_host = None

    call_sequence: list[str] = []

    orig_reserve = coresys.homeassistant.core.reserve_port
    orig_release = coresys.homeassistant.core.release_port

    async def tracking_reserve() -> None:
        await orig_reserve()
        call_sequence.append("port_reserved")

    async def tracking_release() -> None:
        await orig_release()
        call_sequence.append("port_released")

    async def tracking_boot(stage: AppStartup) -> None:
        call_sequence.append(f"boot:{stage}")

    async def tracking_core_start() -> None:
        call_sequence.append("core_start")

    with (
        patch.object(
            coresys.homeassistant.core, "reserve_port", side_effect=tracking_reserve
        ),
        patch.object(
            coresys.homeassistant.core, "release_port", side_effect=tracking_release
        ),
        patch.object(coresys.apps, "boot", side_effect=tracking_boot),
        patch.object(
            coresys.homeassistant.core, "start", side_effect=tracking_core_start
        ),
    ):
        await coresys.core.start()

    assert "port_reserved" in call_sequence
    assert f"boot:{AppStartup.SYSTEM}" in call_sequence
    assert f"boot:{AppStartup.SERVICES}" in call_sequence
    assert "port_released" in call_sequence
    assert "core_start" in call_sequence

    reserved_idx = call_sequence.index("port_reserved")
    system_boot_idx = call_sequence.index(f"boot:{AppStartup.SYSTEM}")
    services_boot_idx = call_sequence.index(f"boot:{AppStartup.SERVICES}")
    released_idx = call_sequence.index("port_released")
    core_start_idx = call_sequence.index("core_start")

    # Reservation unit must be active before any pre-Core app stage boots
    assert reserved_idx < system_boot_idx
    assert reserved_idx < services_boot_idx
    # Unit must be stopped before Core starts
    assert released_idx < core_start_idx


@pytest.mark.usefixtures("core_start_base_mocks")
async def test_start_skips_port_reservation_when_core_already_running(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
):
    """When Core is already running (Supervisor restart), no reservation unit is created."""
    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_service.StartTransientUnit.calls.clear()

    with patch.object(
        coresys.homeassistant.core,
        "is_running",
        new=AsyncMock(return_value=True),
    ):
        await coresys.core.start()

    assert systemd_service.StartTransientUnit.calls == []


@pytest.mark.parametrize(
    ("boot", "container_exists", "core_started"),
    [
        pytest.param(True, False, True, id="container_missing"),
        pytest.param(True, True, False, id="container_stopped"),
        pytest.param(False, False, False, id="boot_disabled"),
    ],
)
@pytest.mark.usefixtures("core_start_base_mocks")
async def test_start_after_supervisor_restart_starts_core_if_container_missing(
    coresys: CoreSys, boot: bool, container_exists: bool, core_started: bool
):
    """Core is started on a Supervisor restart only if its container is gone.

    A stopped container means the user stopped Core and must stay stopped. A
    missing container means an update, rebuild or restore was interrupted by
    the Supervisor restart, since those start Core again when they complete.
    """
    coresys.config.last_boot = await coresys.hardware.helper.last_boot()
    coresys.homeassistant.boot = boot

    with patch.object(
        coresys.homeassistant.core.instance,
        "is_initialize",
        new=AsyncMock(return_value=container_exists),
    ):
        await coresys.core.start()

    coresys.services.reset.assert_not_awaited()
    assert coresys.homeassistant.core.start.await_count == int(core_started)


@pytest.mark.usefixtures("core_start_base_mocks")
async def test_start_after_supervisor_restart_releases_port_before_core_start(
    coresys: CoreSys,
):
    """The port reservation is released before Core is started on a Supervisor restart."""
    coresys.config.last_boot = await coresys.hardware.helper.last_boot()
    coresys.homeassistant.http_server_host = None

    call_sequence: list[str] = []

    async def tracking_release() -> None:
        call_sequence.append("port_released")

    async def tracking_core_start() -> None:
        call_sequence.append("core_start")

    # Reservation is mocked so its stale-unit cleanup does not call the release
    # helper itself, leaving only the release that precedes the Core start.
    with (
        patch.object(
            coresys.homeassistant.core.instance,
            "is_initialize",
            new=AsyncMock(return_value=False),
        ),
        patch.object(coresys.homeassistant.core, "reserve_port", new=AsyncMock()),
        patch.object(
            coresys.homeassistant.core, "release_port", side_effect=tracking_release
        ),
        patch.object(
            coresys.homeassistant.core, "start", side_effect=tracking_core_start
        ),
    ):
        await coresys.core.start()

    # The boot flow's final release is a no-op on an already released port
    assert call_sequence == ["port_released", "core_start", "port_released"]


@pytest.mark.parametrize(
    ("start_error", "rebuild_called"),
    [
        pytest.param(HomeAssistantCrashError(), True, id="crash_rebuilds"),
        pytest.param(HomeAssistantError(), False, id="error_captured"),
    ],
)
@pytest.mark.usefixtures("core_start_base_mocks")
async def test_start_core_start_failure(
    coresys: CoreSys, start_error: HomeAssistantError, rebuild_called: bool
):
    """A Core crash on start triggers a rebuild, other errors are only captured."""
    coresys.homeassistant.core.start.side_effect = start_error

    with (
        patch.object(coresys.homeassistant.core, "rebuild", new=AsyncMock()),
        patch("supervisor.core.async_capture_exception") as capture_mock,
    ):
        await coresys.core.start()

        capture_mock.assert_awaited_once_with(start_error)
        assert coresys.homeassistant.core.rebuild.await_count == int(rebuild_called)

    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("core_start_base_mocks")
async def test_start_continues_when_port_reservation_fails(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
):
    """Core boot continues even if the port reservation could not be made."""
    coresys.homeassistant.http_server_host = None

    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_service.response_start_transient_unit = DBusError(
        ErrorType.FAILED, "unit already exists"
    )

    await coresys.core.start()

    coresys.homeassistant.core.start.assert_awaited_once()


@pytest.mark.usefixtures("core_start_base_mocks")
async def test_start_still_starts_core_when_release_not_confirmed(
    coresys: CoreSys,
):
    """Core is still started even if the reservation release can't be confirmed.

    Core's port is only used for its own API/frontend bind, so failing to
    confirm the release must never stop Core from starting -- worst case
    Core just logs and retries the bind itself, which beats leaving users
    without a running Core at all.
    """
    coresys.homeassistant.http_server_host = None

    orig_stop = coresys.homeassistant.core._stop_port_reserve_units
    stop_calls = 0

    async def flaky_stop() -> bool:
        nonlocal stop_calls
        stop_calls += 1
        if stop_calls == 1:
            # Pre-cleanup inside reserve_port succeeds normally
            return await orig_stop()
        # The real release before Core starts can't be confirmed
        return False

    with patch.object(
        coresys.homeassistant.core, "_stop_port_reserve_units", side_effect=flaky_stop
    ):
        await coresys.core.start()

    coresys.homeassistant.core.start.assert_awaited_once()


@pytest.mark.usefixtures("core_start_base_mocks")
async def test_start_cleans_up_stale_active_unit_before_reserving(
    coresys: CoreSys,
    all_dbus_services: dict[str, DBusServiceMock | dict[str, DBusServiceMock]],
):
    """A reservation unit left active by a previous crashed boot is stopped first.

    Systemd refuses to redefine a transient unit that is still loaded (in any
    state), even with mode=replace, so a unit left active by a Supervisor
    crash must be stopped -- and that stop waited out -- before a new
    reservation can be started under the same name.
    """
    coresys.homeassistant.http_server_host = None

    systemd_service: SystemdService = all_dbus_services["systemd"]
    systemd_unit_service: SystemdUnitService = all_dbus_services["systemd_unit"]

    # Simulate a leftover unit from a previous crashed boot: GetUnit finds it
    # and it is still active (mock_systemd_unit is already linked by the base
    # fixture so StopUnit/StartTransientUnit flip its ActiveState like real
    # systemd would).
    systemd_service.response_get_unit = SystemdService.response_get_unit
    systemd_unit_service.active_state = "active"
    systemd_service.StopUnit.calls.clear()
    systemd_service.StartTransientUnit.calls.clear()
    systemd_service.ResetFailedUnit.calls.clear()

    await coresys.core.start()

    # The stale unit must have been stopped before the new one was started
    assert (
        "homeassistant-core-port-reserve.socket",
        "replace",
    ) in systemd_service.StopUnit.calls
    assert len(systemd_service.StartTransientUnit.calls) == 1
    # It cleanly reached INACTIVE, so there was nothing to reset
    assert systemd_service.ResetFailedUnit.calls == []
    coresys.homeassistant.core.start.assert_awaited_once()


@pytest.mark.usefixtures("core_start_base_mocks")
@pytest.mark.parametrize(
    ("install_side_effect", "startup_continues", "expected_state"),
    [
        pytest.param(None, False, CoreState.STARTUP, id="update_succeeds"),
        pytest.param(DockerError(), True, CoreState.RUNNING, id="update_fails"),
    ],
)
async def test_start_awaits_supervisor_auto_update(
    coresys: CoreSys,
    install_side_effect: Exception | None,
    startup_continues: bool,
    expected_state: CoreState,
):
    """Startup only stops after a successful Supervisor auto update.

    A failed update must not leave the Supervisor stuck in STARTUP without
    apps, Core or scheduled tasks.
    """
    coresys.updater.auto_update = True
    # pylint: disable-next=protected-access
    coresys.updater._data.setdefault("image", {})["supervisor"] = (
        "ghcr.io/home-assistant/amd64-hassio-supervisor"
    )
    with (
        patch.object(Supervisor, "need_update", new=PropertyMock(return_value=True)),
        patch.object(
            Supervisor,
            "latest_version",
            new=PropertyMock(return_value=AwesomeVersion("2099.1.0")),
        ),
        patch.object(Supervisor, "update_apparmor", new=AsyncMock()),
        patch.object(
            DockerSupervisor, "install", side_effect=install_side_effect
        ) as install,
        patch.object(DockerSupervisor, "update_start_tag", new=AsyncMock()),
        patch.object(type(coresys.core), "graceful_stop", new=AsyncMock()),
    ):
        await coresys.core.start()

    install.assert_called_once()
    assert coresys.apps.boot.called is startup_continues
    assert coresys.tasks.load.called is startup_continues
    assert coresys.homeassistant.core.start.called is startup_continues
    assert coresys.core.state == expected_state


@pytest.mark.usefixtures("core_start_base_mocks")
async def test_start_continues_when_supervisor_update_refused(coresys: CoreSys):
    """Startup continues when the Supervisor update job is refused."""
    coresys.updater.auto_update = True
    with (
        patch.object(Supervisor, "need_update", new=PropertyMock(return_value=True)),
        patch.object(Supervisor, "update", return_value=None) as update,
    ):
        await coresys.core.start()

    update.assert_awaited_once()
    coresys.tasks.load.assert_awaited_once()
    coresys.homeassistant.core.start.assert_awaited_once()
    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("core_start_base_mocks")
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(SupervisorUpdateError(), id="update_error"),
        pytest.param(JobException(), id="job_error"),
    ],
)
async def test_start_continues_when_supervisor_update_task_fails(
    coresys: CoreSys, error: HassioError
):
    """Startup continues when the detached Supervisor update task fails."""

    async def _failing_update() -> None:
        raise error

    coresys.updater.auto_update = True
    with (
        patch.object(Supervisor, "need_update", new=PropertyMock(return_value=True)),
        patch.object(
            Supervisor,
            "update",
            new=AsyncMock(return_value=asyncio.create_task(_failing_update())),
        ),
    ):
        await coresys.core.start()

    coresys.tasks.load.assert_awaited_once()
    coresys.homeassistant.core.start.assert_awaited_once()
    assert coresys.core.state == CoreState.RUNNING


@pytest.mark.usefixtures("core_start_base_mocks")
@pytest.mark.parametrize(
    ("finish_healthcheck", "expected_order"),
    [
        pytest.param(
            True,
            ["healthcheck running", "healthcheck done", "startup complete"],
            id="finished",
        ),
        pytest.param(
            False, ["healthcheck running", "startup complete"], id="timed_out"
        ),
    ],
)
async def test_start_completes_after_healthcheck(
    coresys: CoreSys, finish_healthcheck: bool, expected_order: list[str]
) -> None:
    """Test startup complete is sent once the healthcheck finished or timed out."""
    order: list[str] = []
    release = asyncio.Event()
    if finish_healthcheck:
        release.set()

    async def mock_healthcheck() -> None:
        order.append(f"healthcheck {coresys.core.state}")
        await release.wait()
        order.append("healthcheck done")

    def mock_update_event(key: str, data: dict) -> None:
        if data == {"startup": "complete"}:
            order.append("startup complete")

    coresys.homeassistant.websocket.supervisor_update_event.side_effect = (
        mock_update_event
    )
    with (
        patch.object(coresys.resolution, "healthcheck", new=mock_healthcheck),
        patch("supervisor.core._STARTUP_HEALTHCHECK_TIMEOUT", 0.01),
    ):
        await coresys.core.start()
        assert order == expected_order

        release.set()
        await asyncio.sleep(0)
