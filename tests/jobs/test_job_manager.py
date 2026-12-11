"""Test the condition decorators."""

import asyncio
from unittest.mock import ANY, AsyncMock, Mock

import pytest

from supervisor.coresys import CoreSys
from supervisor.exceptions import JobStartException
from supervisor.jobs import SupervisorJob

TEST_JOB = "test"


async def test_add_job(coresys: CoreSys):
    """Test adding jobs."""
    job = coresys.jobs.new_job(TEST_JOB)

    assert job in coresys.jobs.jobs


async def test_remove_job_directly(coresys: CoreSys, caplog: pytest.LogCaptureFixture):
    """Test removing jobs  from manager."""
    job = coresys.jobs.new_job(TEST_JOB)
    assert job in coresys.jobs.jobs

    coresys.jobs.remove_job(job)
    assert job not in coresys.jobs.jobs
    assert f"Removing incomplete job {job.name}" not in caplog.text

    job = coresys.jobs.new_job(TEST_JOB)
    assert job in coresys.jobs.jobs

    with job.start():
        coresys.jobs.remove_job(job)
        assert job not in coresys.jobs.jobs
        assert f"Removing incomplete job {job.name}" in caplog.text


async def test_job_done(coresys: CoreSys):
    """Test done set correctly with jobs."""
    job = coresys.jobs.new_job(TEST_JOB)
    assert not job.done
    assert not coresys.jobs.is_job

    with job.start():
        assert coresys.jobs.is_job
        assert coresys.jobs.current == job
        assert not job.done

    assert not coresys.jobs.is_job
    assert job.done

    with pytest.raises(JobStartException), job.start():
        pass


async def test_job_start_bad_parent(coresys: CoreSys):
    """Test job cannot be started outside of parent."""
    job = coresys.jobs.new_job(TEST_JOB)
    job2 = coresys.jobs.new_job(f"{TEST_JOB}_2")

    with job.start(), pytest.raises(JobStartException), job2.start():
        pass

    with job2.start():
        assert coresys.jobs.current == job2


async def test_update_job(coresys: CoreSys):
    """Test updating jobs."""
    job = coresys.jobs.new_job(TEST_JOB)

    job.progress = 50
    assert job.progress == 50

    job.stage = "stage"
    assert job.stage == "stage"

    with pytest.raises(ValueError, match="must be <= 100"):
        job.progress = 110

    with pytest.raises(ValueError, match="must be >= 0"):
        job.progress = -10


async def test_notify_on_change(coresys: CoreSys, ha_ws_client: AsyncMock):
    """Test jobs notify Home Assistant on changes."""
    job = coresys.jobs.new_job(TEST_JOB)

    job.progress = 50
    await asyncio.sleep(0)
    # pylint: disable=protected-access
    ha_ws_client.async_send_command.assert_called_with(
        {
            "type": "supervisor/event",
            "data": {
                "event": "job",
                "data": {
                    "name": TEST_JOB,
                    "reference": None,
                    "uuid": ANY,
                    "progress": 50,
                    "stage": None,
                    "done": None,
                    "parent_id": None,
                    "errors": [],
                    "created": ANY,
                    "extra": None,
                },
            },
        }
    )

    job.stage = "test"
    await asyncio.sleep(0)
    ha_ws_client.async_send_command.assert_called_with(
        {
            "type": "supervisor/event",
            "data": {
                "event": "job",
                "data": {
                    "name": TEST_JOB,
                    "reference": None,
                    "uuid": ANY,
                    "progress": 50,
                    "stage": "test",
                    "done": None,
                    "parent_id": None,
                    "errors": [],
                    "created": ANY,
                    "extra": None,
                },
            },
        }
    )

    job.reference = "test"
    await asyncio.sleep(0)
    ha_ws_client.async_send_command.assert_called_with(
        {
            "type": "supervisor/event",
            "data": {
                "event": "job",
                "data": {
                    "name": TEST_JOB,
                    "reference": "test",
                    "uuid": ANY,
                    "progress": 50,
                    "stage": "test",
                    "done": None,
                    "parent_id": None,
                    "errors": [],
                    "created": ANY,
                    "extra": None,
                },
            },
        }
    )

    with job.start():
        await asyncio.sleep(0)
        ha_ws_client.async_send_command.assert_called_with(
            {
                "type": "supervisor/event",
                "data": {
                    "event": "job",
                    "data": {
                        "name": TEST_JOB,
                        "reference": "test",
                        "uuid": ANY,
                        "progress": 50,
                        "stage": "test",
                        "done": False,
                        "parent_id": None,
                        "errors": [],
                        "created": ANY,
                        "extra": None,
                    },
                },
            }
        )

        job.capture_error()
        await asyncio.sleep(0)
        ha_ws_client.async_send_command.assert_called_with(
            {
                "type": "supervisor/event",
                "data": {
                    "event": "job",
                    "data": {
                        "name": TEST_JOB,
                        "reference": "test",
                        "uuid": ANY,
                        "progress": 50,
                        "stage": "test",
                        "done": False,
                        "parent_id": None,
                        "errors": [
                            {
                                "type": "HassioError",
                                "message": "Unknown error, see Supervisor logs",
                                "stage": "test",
                                "error_key": None,
                                "extra_fields": None,
                            }
                        ],
                        "created": ANY,
                        "extra": None,
                    },
                },
            }
        )

    await asyncio.sleep(0)
    ha_ws_client.async_send_command.assert_called_with(
        {
            "type": "supervisor/event",
            "data": {
                "event": "job",
                "data": {
                    "name": TEST_JOB,
                    "reference": "test",
                    "uuid": ANY,
                    "progress": 100,
                    "stage": "test",
                    "done": True,
                    "parent_id": None,
                    "errors": [
                        {
                            "type": "HassioError",
                            "message": "Unknown error, see Supervisor logs",
                            "stage": "test",
                            "error_key": None,
                            "extra_fields": None,
                        }
                    ],
                    "created": ANY,
                    "extra": None,
                },
            },
        }
    )
    # pylint: enable=protected-access


async def test_job_change_listener(coresys: CoreSys):
    """Test a job change listener gets each change until the job is done."""
    job = coresys.jobs.new_job("test_job_change_listener")
    changes: list[tuple[float, bool | None]] = []
    coresys.jobs.add_job_change_listener(
        job, lambda data: changes.append((data["progress"], data["done"]))
    )

    with job.start():
        job.progress = 50
    job.reference = "after_done"

    assert changes == [(0, False), (50, False), (100, True)]


async def test_job_change_listener_removed(coresys: CoreSys):
    """Test a removed job change listener is no longer called."""
    job = coresys.jobs.new_job("test_job_change_listener_removed")
    listener = Mock()
    remove_listener = coresys.jobs.add_job_change_listener(job, listener)
    remove_listener()

    with job.start():
        pass

    listener.assert_not_called()


async def test_job_change_listener_error(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture, capture_exception: Mock
):
    """Test an error in a job change listener does not break the job."""
    job = coresys.jobs.new_job("test_job_change_listener_error")
    coresys.jobs.add_job_change_listener(job, Mock(side_effect=ValueError))

    with job.start():
        job.progress = 50
    await coresys.block_till_done()

    assert job.done is True
    capture_exception.assert_called()
    assert job.progress == 100
    assert "Error in change listener for job test_job_change_listener_error" in (
        caplog.text
    )


async def _run_job_until(job: SupervisorJob, release: asyncio.Event) -> None:
    """Keep a job running until released."""
    with job.start():
        await release.wait()


async def test_wait_for_jobs_before_stop(coresys: CoreSys):
    """Test waiting before a stop returns once all running jobs are done."""
    first = coresys.jobs.new_job("test_wait_first", parent_id=None)
    second = coresys.jobs.new_job("test_wait_second", parent_id=None)
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    first_task = coresys.create_task(_run_job_until(first, release_first))
    second_task = coresys.create_task(_run_job_until(second, release_second))
    await asyncio.sleep(0)

    wait_task = coresys.create_task(coresys.jobs.wait_for_jobs_before_stop(10))
    await asyncio.sleep(0)
    assert not wait_task.done()

    release_first.set()
    await first_task
    await asyncio.sleep(0)
    assert not wait_task.done()

    release_second.set()
    await second_task
    assert await asyncio.wait_for(wait_task, 1) is True


async def test_wait_for_jobs_before_stop_timeout(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test waiting before a stop gives up after the timeout."""
    job = coresys.jobs.new_job("test_wait_hung", parent_id=None)
    release = asyncio.Event()
    job_task = coresys.create_task(_run_job_until(job, release))
    await asyncio.sleep(0)

    assert await coresys.jobs.wait_for_jobs_before_stop(0.01) is False
    assert "stopping anyway: test_wait_hung" in caplog.text

    release.set()
    await job_task


async def test_wait_for_jobs_before_stop_ignores_jobs_not_running(coresys: CoreSys):
    """Test waiting before a stop ignores jobs not started or already done."""
    coresys.jobs.new_job("test_wait_not_started", parent_id=None)
    done = coresys.jobs.new_job("test_wait_done", parent_id=None)
    with done.start():
        pass

    assert await asyncio.wait_for(coresys.jobs.wait_for_jobs_before_stop(10), 1)


async def test_wait_for_jobs_before_stop_ignores_non_blocking_job(coresys: CoreSys):
    """Test waiting before a stop ignores a non-blocking job and its children."""
    parent = coresys.jobs.new_job("test_wait_non_blocking", parent_id=None)
    parent.blocks_stop = False
    release = asyncio.Event()

    async def run_with_child() -> None:
        with parent.start():
            child = coresys.jobs.new_job("test_wait_non_blocking_child")
            with child.start():
                await release.wait()

    job_task = coresys.create_task(run_with_child())
    await asyncio.sleep(0)

    assert await asyncio.wait_for(coresys.jobs.wait_for_jobs_before_stop(10), 1)

    release.set()
    await job_task


async def test_wait_for_jobs_before_stop_ignores_own_jobs(coresys: CoreSys):
    """Test waiting before a stop from within a job does not wait for that job."""
    other = coresys.jobs.new_job("test_wait_other", parent_id=None)
    release = asyncio.Event()
    other_task = coresys.create_task(_run_job_until(other, release))
    result: list[bool] = []

    async def wait_in_nested_job() -> None:
        parent = coresys.jobs.new_job("test_wait_own_parent", parent_id=None)
        with parent.start():
            child = coresys.jobs.new_job("test_wait_own_child")
            with child.start():
                result.append(await coresys.jobs.wait_for_jobs_before_stop(10))

    wait_task = coresys.create_task(wait_in_nested_job())
    await asyncio.sleep(0)
    assert not wait_task.done()

    release.set()
    await other_task
    await asyncio.wait_for(wait_task, 1)
    assert result == [True]


async def test_wait_for_jobs_before_stop_waiters_ignore_each_other(coresys: CoreSys):
    """Test two jobs waiting before a stop do not wait for each other."""
    other = coresys.jobs.new_job("test_wait_other", parent_id=None)
    release = asyncio.Event()
    other_task = coresys.create_task(_run_job_until(other, release))
    results: list[bool] = []

    async def wait_in_job(name: str) -> None:
        with coresys.jobs.new_job(name, parent_id=None).start():
            results.append(await coresys.jobs.wait_for_jobs_before_stop(10))

    wait_tasks = [
        coresys.create_task(wait_in_job("test_wait_update")),
        coresys.create_task(wait_in_job("test_wait_restart")),
    ]
    await asyncio.sleep(0)
    assert not any(task.done() for task in wait_tasks)

    release.set()
    await other_task
    await asyncio.wait_for(asyncio.gather(*wait_tasks), 1)
    assert results == [True, True]


async def test_wait_for_jobs_before_stop_child_jobs(
    coresys: CoreSys, caplog: pytest.LogCaptureFixture
):
    """Test child jobs coming and going are covered by their parent job."""
    parent = coresys.jobs.new_job("test_wait_parent", parent_id=None)
    run_children = asyncio.Event()
    release = asyncio.Event()

    async def run_with_children() -> None:
        with parent.start():
            await run_children.wait()
            for _ in range(3):
                with coresys.jobs.new_job("test_wait_child").start():
                    await asyncio.sleep(0)
            await release.wait()

    job_task = coresys.create_task(run_with_children())
    await asyncio.sleep(0)

    wait_task = coresys.create_task(coresys.jobs.wait_for_jobs_before_stop(10))
    await asyncio.sleep(0)
    run_children.set()
    await asyncio.sleep(0.05)
    assert not wait_task.done()

    release.set()
    await job_task
    assert await asyncio.wait_for(wait_task, 1) is True
    assert caplog.text.count("Waiting for running job(s)") == 1
    assert "before stopping: test_wait_parent\n" in caplog.text
