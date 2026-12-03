"""Unit tests for Sentry."""

from collections.abc import Generator
from functools import partial
import logging
import threading
from typing import Any
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient
import pytest
from pytest_aiohttp import AiohttpClient
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sentry_sdk.worker import BackgroundWorker

from supervisor.bootstrap import initialize_coresys, warning_handler
from supervisor.coresys import CoreSys
from supervisor.utils.sentry import async_capture_message, close_sentry, init_sentry


@pytest.fixture(name="sentry_items")
def fixture_sentry_items(coresys: CoreSys) -> Generator[list[tuple[str, Any]]]:
    """Initialize the real Sentry client and collect what it would send."""
    items: list[tuple[str, Any]] = []

    class CaptureTransport(Transport):
        """Transport collecting envelope items instead of sending them."""

        def capture_envelope(self, envelope: Envelope) -> None:
            items.extend(
                (item.type, item.payload.json) for item in envelope.items if item.type
            )

    coresys.config.diagnostics = True
    with patch(
        "supervisor.utils.sentry.sentry_sdk.init",
        partial(sentry_sdk.init, transport=CaptureTransport),
    ):
        init_sentry(coresys)
        try:
            # Keep breadcrumbs from leaking between tests
            with sentry_sdk.isolation_scope():
                yield items
                close_sentry()
        finally:
            sentry_sdk.get_global_scope().set_client(None)


@pytest.mark.usefixtures("supervisor_name", "docker")
async def test_sentry_disabled_by_default():
    """Test diagnostics off by default."""
    with (
        patch("supervisor.bootstrap.initialize_system"),
        patch("sentry_sdk.init") as sentry_init,
    ):
        await initialize_coresys()
        sentry_init.assert_not_called()


def test_sentry_sdk_background_worker_thread_name():
    """Test that the Sentry SDK background worker thread name starts with 'sentry-sdk.'.

    The warning_handler in bootstrap.py skips capture_exception for warnings
    originating from threads named 'sentry-sdk.*' to prevent a feedback loop.
    This test ensures the SDK still uses the expected naming convention.
    """
    worker = BackgroundWorker()
    worker.submit(lambda: None)
    try:
        assert worker._thread is not None
        assert worker._thread.name.startswith("sentry-sdk.")
    finally:
        worker.kill()


def test_warning_handler_suppresses_on_sentry_thread():
    """Test that warning_handler does not call capture_exception on Sentry threads."""
    with patch("supervisor.bootstrap.capture_exception") as mock_capture:
        # Simulate being called from a Sentry SDK background thread
        original_name = threading.current_thread().name
        try:
            threading.current_thread().name = "sentry-sdk.BackgroundWorker"
            warning_handler(UserWarning("test"), UserWarning, "test.py", 1, None, None)
            mock_capture.assert_not_called()
        finally:
            threading.current_thread().name = original_name


def test_warning_handler_captures_on_main_thread():
    """Test that warning_handler calls capture_exception on non-Sentry threads."""
    with patch("supervisor.bootstrap.capture_exception") as mock_capture:
        warning = UserWarning("test")
        warning_handler(warning, UserWarning, "test.py", 1, None, None)
        mock_capture.assert_called_once_with(warning)


async def test_async_capture_message(capture_message):
    """Test async capture message helper sends expected message."""
    await async_capture_message("systemd unit failed", level="error")

    capture_message.assert_called_once_with("systemd unit failed", level="error")


def _raise_with_locals() -> None:
    """Raise with local variables which must and must not be scrubbed."""
    psk = "secret-psk"  # noqa: F841 pylint: disable=unused-variable
    access_token = "secret-token"  # noqa: F841 pylint: disable=unused-variable
    body = {"wifi": {"ssid": "secret-ssid"}}  # noqa: F841 pylint: disable=unused-variable
    slug = "core_ssh"  # noqa: F841 pylint: disable=unused-variable
    raise ValueError("boom")


def test_init_sentry_scrubs_stack_frame_variables(
    sentry_items: list[tuple[str, Any]],
):
    """Test sensitive local variables are scrubbed from stack frames."""
    with pytest.raises(ValueError, match="boom") as exc_info:
        _raise_with_locals()
    sentry_sdk.capture_exception(exc_info.value)

    assert [item_type for item_type, _ in sentry_items] == ["event"]
    frame_vars = sentry_items[0][1]["exception"]["values"][0]["stacktrace"]["frames"][
        -1
    ]["vars"]
    assert frame_vars == {
        "psk": "[Filtered]",
        "access_token": "[Filtered]",
        "body": {"wifi": {"ssid": "[Filtered]"}},
        "slug": "'core_ssh'",
    }


def test_init_sentry_log_records(sentry_items: list[tuple[str, Any]]):
    """Test log records become breadcrumbs or events but never Sentry logs."""
    logger = logging.getLogger("supervisor.test_sentry")
    logger.info("Info message")
    logger.error("Error message")
    logger.critical("Critical message")
    sentry_sdk.flush()

    assert [item_type for item_type, _ in sentry_items] == ["event"]
    event = sentry_items[0][1]
    assert event["logentry"]["message"] == "Critical message"
    assert [crumb["message"] for crumb in event["breadcrumbs"]["values"]] == [
        "Info message",
        "Error message",
    ]


def test_init_sentry_scrubs_log_record_data(sentry_items: list[tuple[str, Any]]):
    """Test sensitive log record extras and stack info variables are scrubbed."""
    logger = logging.getLogger("supervisor.test_sentry")
    psk = "secret-psk"  # noqa: F841 pylint: disable=unused-variable
    logger.info("Info message", extra={"password": "secret", "slug": "core_ssh"})
    logger.critical(
        "Critical message",
        extra={"password": "secret", "slug": "core_ssh"},
        stack_info=True,
    )
    sentry_sdk.flush()

    assert [item_type for item_type, _ in sentry_items] == ["event"]
    event = sentry_items[0][1]
    assert event["extra"]["password"] == "[Filtered]"
    assert event["extra"]["slug"] == "core_ssh"
    crumb_data = event["breadcrumbs"]["values"][0]["data"]
    assert crumb_data["password"] == "[Filtered]"
    assert crumb_data["slug"] == "core_ssh"
    frame_vars = {
        frame["function"]: frame["vars"]
        for frame in event["threads"]["values"][0]["stacktrace"]["frames"]
    }
    assert frame_vars["test_init_sentry_scrubs_log_record_data"]["psk"] == "[Filtered]"
    assert frame_vars["_log"]["extra"] == {
        "password": "[Filtered]",
        "slug": "'core_ssh'",
    }


def test_init_sentry_message_without_stacktrace(sentry_items: list[tuple[str, Any]]):
    """Test message events carry no stack trace which would change grouping."""
    sentry_sdk.capture_message("Unknown value", level="warning")

    assert [item_type for item_type, _ in sentry_items] == ["event"]
    event = sentry_items[0][1]
    assert event["message"] == "Unknown value"
    assert "threads" not in event


async def test_init_sentry_request_data(
    aiohttp_client: AiohttpClient, sentry_items: list[tuple[str, Any]]
):
    """Test sensitive request headers, query parameters and body are scrubbed."""

    async def handler(request: web.Request) -> web.Response:
        await request.json()
        raise RuntimeError("boom")

    app = web.Application()
    app.router.add_post("/backups/new/full", handler)
    client: TestClient = await aiohttp_client(app)

    resp = await client.post(
        "/backups/new/full?token=secret&plain=1",
        json={"name": "My backup", "password": "secret"},
        headers={
            "Authorization": "Bearer secret",
            "X-Supervisor-Token": "secret",
            "X-Hassio-Key": "secret",
            "X-Forwarded-For": "203.0.113.7",
            "Cookie": "ingress_session=secret",
            "PSK": "secret",
            "SSID": "secret",
            "Remote-Addr": "203.0.113.7",
            "Symfony": "secret",
            "X-Hass-Source": "core.handler",
        },
    )
    assert resp.status == 500

    request = next(
        payload["request"]
        for item_type, payload in sentry_items
        if item_type == "event"
    )
    assert request["headers"]["Authorization"] == "[Filtered]"
    assert request["headers"]["X-Supervisor-Token"] == "[Filtered]"
    assert request["headers"]["X-Hassio-Key"] == "[Filtered]"
    assert request["headers"]["X-Forwarded-For"] == "[Filtered]"
    assert request["headers"]["Cookie"] == "[Filtered]"
    assert request["headers"]["PSK"] == "[Filtered]"
    assert request["headers"]["SSID"] == "[Filtered]"
    assert request["headers"]["Remote-Addr"] == "[Filtered]"
    assert request["headers"]["Symfony"] == "[Filtered]"
    assert request["headers"]["X-Hass-Source"] == "core.handler"
    assert request["query_string"] == "token=%5BFiltered%5D&plain=1"
    assert request["data"] == '{"name": "My backup", "password": "[Filtered]"}'
