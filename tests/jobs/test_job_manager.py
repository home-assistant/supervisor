"""Test the condition decorators."""

import asyncio
from pathlib import Path
from unittest.mock import ANY, AsyncMock, Mock

import pytest

import supervisor
from supervisor.backups.const import (
    JOB_FULL_BACKUP,
    JOB_FULL_RESTORE,
    JOB_PARTIAL_BACKUP,
    JOB_PARTIAL_RESTORE,
)
from supervisor.coresys import CoreSys
from supervisor.exceptions import JobStartException
from supervisor.jobs import SupervisorJob
from supervisor.jobs.const import JOBS_BLOCKING_SUPERVISOR_STOP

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


async def test_wait_for_jobs(coresys: CoreSys):
    """Test waiting for named jobs returns once all of them are done."""
    first = coresys.jobs.new_job("test_wait_first")
    second = coresys.jobs.new_job("test_wait_second", parent_id=None)
    other = coresys.jobs.new_job("test_wait_other", parent_id=None)
    release_first = asyncio.Event()
    release_second = asyncio.Event()
    release_other = asyncio.Event()

    async def run(job: SupervisorJob, release: asyncio.Event) -> None:
        with job.start():
            await release.wait()

    tasks = [
        coresys.create_task(run(first, release_first)),
        coresys.create_task(run(second, release_second)),
        coresys.create_task(run(other, release_other)),
    ]
    await asyncio.sleep(0)

    wait_task = coresys.create_task(
        coresys.jobs.wait_for_jobs({"test_wait_first", "test_wait_second"})
    )
    await asyncio.sleep(0)
    assert not wait_task.done()

    release_first.set()
    await tasks[0]
    await asyncio.sleep(0)
    assert not wait_task.done()

    release_second.set()
    await tasks[1]
    await asyncio.wait_for(wait_task, 1)
    assert other.done is False

    release_other.set()
    await tasks[2]


async def test_wait_for_jobs_ignores_jobs_not_running(coresys: CoreSys):
    """Test waiting for named jobs ignores jobs not started or already done."""
    coresys.jobs.new_job("test_wait_not_started")
    done = coresys.jobs.new_job("test_wait_done")
    with done.start():
        pass

    await asyncio.wait_for(
        coresys.jobs.wait_for_jobs({"test_wait_not_started", "test_wait_done"}), 1
    )


def test_jobs_blocking_supervisor_stop_are_job_names():
    """Test every job a Supervisor stop waits for is the name of a real job."""
    source = "".join(
        path.read_text(encoding="utf-8")
        for path in Path(supervisor.__file__).parent.rglob("*.py")
        if path.name != "const.py"
    )
    backup_jobs = {
        JOB_FULL_BACKUP,
        JOB_FULL_RESTORE,
        JOB_PARTIAL_BACKUP,
        JOB_PARTIAL_RESTORE,
    }
    assert backup_jobs <= JOBS_BLOCKING_SUPERVISOR_STOP
    assert {
        name
        for name in JOBS_BLOCKING_SUPERVISOR_STOP - backup_jobs
        if f'name="{name}"' not in source
    } == set()
