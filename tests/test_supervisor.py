"""Test supervisor object."""

import asyncio
import errno
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from aiohttp import ClientTimeout
from aiohttp.client_exceptions import ClientError
from awesomeversion import AwesomeVersion
import pytest

from supervisor.const import BusEvent, CoreState, UpdateChannel
from supervisor.coresys import CoreSys
from supervisor.docker.supervisor import DockerSupervisor
from supervisor.exceptions import (
    DockerError,
    SupervisorAppArmorError,
    SupervisorUpdateError,
)
from supervisor.host.apparmor import AppArmorControl
from supervisor.jobs import SupervisorJob
from supervisor.resolution.const import ContextType, IssueType
from supervisor.resolution.data import Issue

from tests.common import MockResponse


@pytest.mark.parametrize(
    ("side_effect", "connectivity"), [(ClientError(), False), (None, True)]
)
async def test_connectivity_check(
    coresys: CoreSys,
    websession: MagicMock,
    side_effect: Exception | None,
    connectivity: bool,
):
    """Test connectivity check updates state based on probe outcome."""
    assert coresys.supervisor.connectivity is True

    websession.head = AsyncMock(side_effect=side_effect)
    await coresys.supervisor.check_and_update_connectivity(force=True)

    assert coresys.supervisor.connectivity is connectivity


async def test_connectivity_check_min_interval_when_connected(
    coresys: CoreSys, websession: MagicMock
):
    """Non-forced checks within the min-interval use the cached state."""
    websession.head = AsyncMock()

    # First call runs the probe.
    await coresys.supervisor.check_and_update_connectivity()
    assert websession.head.call_count == 1

    # Second call within the (10 min) window should not hit the network.
    await coresys.supervisor.check_and_update_connectivity()
    assert websession.head.call_count == 1


async def test_connectivity_check_force_bypasses_min_interval(
    coresys: CoreSys, websession: MagicMock
):
    """force=True skips the min-interval short-circuit."""
    websession.head = AsyncMock()

    await coresys.supervisor.check_and_update_connectivity()
    assert websession.head.call_count == 1

    await coresys.supervisor.check_and_update_connectivity(force=True)
    assert websession.head.call_count == 2


async def test_connectivity_check_coalesces_concurrent_callers(
    coresys: CoreSys, websession: MagicMock
):
    """Concurrent callers await the same in-flight probe instead of each firing one."""
    probe_started = asyncio.Event()
    probe_release = asyncio.Event()

    async def slow_head(*args, **kwargs):
        probe_started.set()
        await probe_release.wait()

    websession.head = AsyncMock(side_effect=slow_head)

    first = asyncio.create_task(
        coresys.supervisor.check_and_update_connectivity(force=True)
    )
    await probe_started.wait()

    # Kick off a pile of additional callers while the first probe is in flight.
    concurrent = [
        asyncio.create_task(coresys.supervisor.check_and_update_connectivity())
        for _ in range(5)
    ]
    # Let them all reach the in-flight await.
    await asyncio.sleep(0)

    probe_release.set()
    await asyncio.gather(first, *concurrent)

    assert websession.head.call_count == 1


async def test_connectivity_check_force_during_in_flight_triggers_rerun(
    coresys: CoreSys, websession: MagicMock
):
    """A force signal arriving while a probe is in flight queues exactly one rerun."""
    probe_started = asyncio.Event()
    probe_release = asyncio.Event()

    async def first_then_fast(*args, **kwargs):
        if websession.head.call_count == 1:
            probe_started.set()
            await probe_release.wait()

    websession.head = AsyncMock(side_effect=first_then_fast)

    first = asyncio.create_task(
        coresys.supervisor.check_and_update_connectivity(force=True)
    )
    await probe_started.wait()

    # Forced call while a probe is in flight should set the rerun flag.
    forced = asyncio.create_task(
        coresys.supervisor.check_and_update_connectivity(force=True)
    )
    # Non-forced calls must NOT queue a rerun.
    cheap = asyncio.create_task(coresys.supervisor.check_and_update_connectivity())
    await asyncio.sleep(0)

    probe_release.set()
    await asyncio.gather(first, forced, cheap)

    assert websession.head.call_count == 2


async def test_connectivity_check_owner_cancellation_cancels_probe(
    coresys: CoreSys, websession: MagicMock
):
    """Owner cancellation propagates to the probe and skips updating last-check."""
    probe_started = asyncio.Event()
    probe_release = asyncio.Event()

    async def slow_head(*args, **kwargs):
        probe_started.set()
        await probe_release.wait()

    websession.head = AsyncMock(side_effect=slow_head)
    last_check_before = coresys.supervisor._connectivity_last_check  # pylint: disable=protected-access

    owner = asyncio.create_task(
        coresys.supervisor.check_and_update_connectivity(force=True)
    )
    await probe_started.wait()

    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner

    # Owner cancellation must cancel the spawned probe, not orphan it,
    # and the cached last-check timestamp must NOT advance.
    assert coresys.supervisor._connectivity_check is None  # pylint: disable=protected-access
    assert coresys.supervisor._connectivity_last_check == last_check_before  # pylint: disable=protected-access

    # A subsequent non-forced call must therefore still run a probe.
    websession.head = AsyncMock()
    await coresys.supervisor.check_and_update_connectivity()
    assert websession.head.call_count == 1


async def test_update_connectivity_fires_event_on_change(coresys: CoreSys):
    """SUPERVISOR_CONNECTIVITY_CHANGE fires only when the cached value changes."""
    events: list[bool] = []

    async def listener(state: bool) -> None:
        events.append(state)

    coresys.bus.register_event(BusEvent.SUPERVISOR_CONNECTIVITY_CHANGE, listener)

    # Same value: no event.
    coresys.supervisor._update_connectivity(True)  # pylint: disable=protected-access
    # Change to False: one event.
    coresys.supervisor._update_connectivity(False)  # pylint: disable=protected-access
    # Change back to True: another event.
    coresys.supervisor._update_connectivity(True)  # pylint: disable=protected-access
    await asyncio.sleep(0)

    assert events == [False, True]


async def test_request_connectivity_check_is_fire_and_forget(
    coresys: CoreSys, websession: MagicMock
):
    """request_connectivity_check schedules a check that runs asynchronously."""
    websession.head = AsyncMock()

    # Synchronous call must return without awaiting the HTTP probe.
    result = coresys.supervisor.request_connectivity_check(force=True)
    assert result is None

    # Yield until the scheduled task has had a chance to complete.
    for _ in range(5):
        await asyncio.sleep(0)

    assert websession.head.call_count == 1


async def test_update_failed(coresys: CoreSys, capture_exception: Mock):
    """Test update failure."""
    # pylint: disable-next=protected-access
    coresys.updater._data.setdefault("image", {})["supervisor"] = (
        "ghcr.io/home-assistant/aarch64-hassio-supervisor"
    )
    err = DockerError()
    with (
        patch.object(DockerSupervisor, "install", side_effect=err),
        patch.object(type(coresys.supervisor), "update_apparmor"),
    ):
        task = await coresys.supervisor.update(AwesomeVersion("1.0"))
        assert task
        with pytest.raises(SupervisorUpdateError):
            await task

    capture_exception.assert_called_once_with(err)
    assert (
        Issue(IssueType.UPDATE_FAILED, ContextType.SUPERVISOR, reference="1.0")
        in coresys.resolution.issues
    )


async def test_update_returns_running_task_for_concurrent_call(coresys: CoreSys):
    """Test a second update call while one is running gets back the same task."""
    # pylint: disable-next=protected-access
    coresys.updater._data.setdefault("image", {})["supervisor"] = (
        "ghcr.io/home-assistant/aarch64-hassio-supervisor"
    )
    install_started = asyncio.Event()
    install_finish = asyncio.Event()

    async def install(*args, **kwargs):
        install_started.set()
        await install_finish.wait()

    with (
        patch.object(DockerSupervisor, "install", side_effect=install),
        patch.object(DockerSupervisor, "update_start_tag"),
        patch.object(type(coresys.supervisor), "update_apparmor"),
        patch.object(type(coresys.core), "stop"),
    ):
        first_task = await coresys.supervisor.update(AwesomeVersion("1.0"))
        await install_started.wait()
        assert first_task
        assert not first_task.done()

        second_task = await coresys.supervisor.update(AwesomeVersion("1.0"))
        assert second_task is first_task

        install_finish.set()
        await first_task


async def _run_job_until(job: SupervisorJob, release: asyncio.Event) -> None:
    """Keep a job running until released."""
    with job.start():
        await release.wait()


async def test_update_waits_for_running_job_before_stop(coresys: CoreSys):
    """Test update only stops Supervisor once a running Core update is done."""
    # pylint: disable-next=protected-access
    coresys.updater._data.setdefault("image", {})["supervisor"] = (
        "ghcr.io/home-assistant/aarch64-hassio-supervisor"
    )
    core_update = coresys.jobs.new_job("home_assistant_core_update")
    release = asyncio.Event()
    job_task = coresys.create_task(_run_job_until(core_update, release))
    await asyncio.sleep(0)

    with (
        patch.object(DockerSupervisor, "install") as install,
        patch.object(DockerSupervisor, "update_start_tag"),
        patch.object(type(coresys.supervisor), "update_apparmor"),
        patch.object(type(coresys.core), "stop") as stop,
    ):
        task = await coresys.supervisor.update(AwesomeVersion("1.0"))
        assert task
        await asyncio.sleep(0.1)
        install.assert_called_once()
        assert not task.done()
        stop.assert_not_called()

        release.set()
        await job_task
        await task
        stop.assert_called_once()


async def test_update_stops_after_wait_for_jobs_timeout(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test update stops Supervisor anyway if a running job does not finish."""
    # pylint: disable-next=protected-access
    coresys.updater._data.setdefault("image", {})["supervisor"] = (
        "ghcr.io/home-assistant/aarch64-hassio-supervisor"
    )
    core_update = coresys.jobs.new_job("home_assistant_core_update")
    release = asyncio.Event()
    job_task = coresys.create_task(_run_job_until(core_update, release))
    await asyncio.sleep(0)

    with (
        patch.object(DockerSupervisor, "install"),
        patch.object(DockerSupervisor, "update_start_tag"),
        patch.object(type(coresys.supervisor), "update_apparmor"),
        patch.object(type(coresys.core), "stop") as stop,
        patch("supervisor.supervisor._STOP_WAIT_FOR_JOBS_TIMEOUT_SEC", 0.01),
    ):
        task = await coresys.supervisor.update(AwesomeVersion("1.0"))
        assert task
        await task
        stop.assert_called_once()

    assert "Timeout waiting for running jobs to finish" in caplog.text
    assert core_update.done is False
    release.set()
    await job_task


async def test_restart_waits_for_running_job_before_stop(coresys: CoreSys):
    """Test restart only stops Supervisor once a running Core update is done."""
    await coresys.core.set_state(CoreState.RUNNING)
    core_update = coresys.jobs.new_job("home_assistant_core_update")
    release = asyncio.Event()
    job_task = coresys.create_task(_run_job_until(core_update, release))
    await asyncio.sleep(0)

    async def stop(*, stopping_complete: asyncio.Event) -> None:
        stopping_complete.set()

    with patch.object(type(coresys.core), "stop", side_effect=stop) as mock_stop:
        restart_task = coresys.create_task(coresys.supervisor.restart())
        await asyncio.sleep(0.1)
        assert not restart_task.done()
        mock_stop.assert_not_called()
        assert coresys.core.exit_code == 0

        release.set()
        await job_task
        await restart_task
        mock_stop.assert_called_once()
        assert coresys.core.exit_code == 100


@pytest.mark.parametrize(
    "channel", [UpdateChannel.STABLE, UpdateChannel.BETA, UpdateChannel.DEV]
)
async def test_update_apparmor(
    coresys: CoreSys, channel: UpdateChannel, websession: MagicMock, tmp_supervisor_data
):
    """Test updating apparmor."""
    websession.get = Mock(return_value=MockResponse())
    coresys.updater.channel = channel
    with (
        patch.object(AppArmorControl, "load_profile") as load_profile,
    ):
        await coresys.supervisor.update_apparmor()

        websession.get.assert_called_once_with(
            f"https://version.home-assistant.io/apparmor_{channel}.txt",
            timeout=ClientTimeout(total=10),
        )
        load_profile.assert_called_once()


async def test_update_apparmor_error(
    coresys: CoreSys, websession: MagicMock, tmp_supervisor_data
):
    """Test error updating apparmor profile."""
    websession.get = Mock(return_value=MockResponse())
    with (
        patch.object(AppArmorControl, "load_profile"),
        patch("supervisor.supervisor.Path.write_text", side_effect=(err := OSError())),
    ):
        err.errno = errno.EBUSY
        with pytest.raises(SupervisorAppArmorError):
            await coresys.supervisor.update_apparmor()
        assert coresys.core.healthy is True

        err.errno = errno.EBADMSG
        with pytest.raises(SupervisorAppArmorError):
            await coresys.supervisor.update_apparmor()
        assert coresys.core.healthy is False


async def test_restart_returns_once_requests_rejected(coresys: CoreSys):
    """Test restart returns while stopping, after STOPPING state is entered.

    The API responds to /supervisor/restart once restart() returns. The state
    must already be STOPPING at that point so the system validation middleware
    rejects requests sent after the response instead of accepting work that
    the stop sequence kills mid-request.
    """
    await coresys.core.set_state(CoreState.RUNNING)

    teardown_release = asyncio.Event()
    loop_stop_called = asyncio.Event()

    async def blocked_api_stop():
        await teardown_release.wait()

    def blocked_loop_stop() -> None:
        loop_stop_called.set()

    coresys._websession = AsyncMock()  # pylint: disable=protected-access
    with (
        patch.object(coresys.api, "stop", new=blocked_api_stop),
        patch.object(coresys.scheduler, "shutdown", new=AsyncMock()),
        patch.object(coresys.docker, "unload", new=AsyncMock()),
        patch.object(coresys.homeassistant.api, "close", new=AsyncMock()),
        patch.object(coresys.ingress, "unload", new=AsyncMock()),
        patch.object(coresys.hardware, "unload", new=AsyncMock()),
        patch.object(coresys.dbus, "unload", new=AsyncMock()),
        patch.object(coresys.loop, "stop", side_effect=blocked_loop_stop),
    ):
        await coresys.supervisor.restart()

        # Restart returned while the teardown is still in flight
        assert coresys.core.state == CoreState.STOPPING
        assert coresys.core.exit_code == 100

        # Let the stop sequence finish
        teardown_release.set()
        async with asyncio.timeout(1):
            while coresys.core.state != CoreState.CLOSE:
                await asyncio.sleep(0)

        # Ensure the stop task reaches loop.stop while it is still patched,
        # otherwise the real loop.stop can run after this context exits.
        async with asyncio.timeout(1):
            await loop_stop_called.wait()
