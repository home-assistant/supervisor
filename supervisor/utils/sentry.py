"""Utilities for sentry."""

import asyncio
from functools import partial
import logging
from typing import Literal

from aiohttp.web_exceptions import HTTPBadGateway, HTTPServiceUnavailable
import sentry_sdk
from sentry_sdk.integrations.aiohttp import AioHttpIntegration
from sentry_sdk.integrations.atexit import AtexitIntegration
from sentry_sdk.integrations.dedupe import DedupeIntegration
from sentry_sdk.integrations.excepthook import ExcepthookIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.threading import ThreadingIntegration

from ..const import SUPERVISOR_VERSION
from ..coresys import CoreSys
from ..misc.filter import filter_data

_LOGGER: logging.Logger = logging.getLogger(__name__)

only_once_events: set[str] = set()


def init_sentry(coresys: CoreSys) -> None:
    """Initialize sentry client."""
    if not sentry_sdk.is_initialized():
        _LOGGER.info("Initializing Supervisor Sentry")
        # Don't use AsyncioIntegration(). We commonly handle task exceptions
        # outside of tasks. This would cause exception we gracefully handle to
        # be captured by sentry.
        sentry_sdk.init(
            dsn="https://9c6ea70f49234442b4746e447b24747e@o427061.ingest.sentry.io/5370612",
            before_send=partial(filter_data, coresys),
            auto_enabling_integrations=False,
            default_integrations=False,
            # Keep message events grouped by message instead of by the
            # executor thread stack trace they are captured from.
            attach_stacktrace=False,
            # Terms are matched as case-insensitive substrings on top of the
            # SDK's built-in sensitive terms (token, password, key, ...).
            data_collection={
                "http_headers": {
                    "request": {
                        "mode": "denylist",
                        "terms": ["psk", "ssid", "x-forwarded-for", "x-real-ip"],
                    }
                },
            },
            integrations=[
                AioHttpIntegration(
                    failed_request_status_codes=frozenset(range(500, 600))
                    - set(
                        {
                            HTTPBadGateway.status_code,
                            HTTPServiceUnavailable.status_code,
                        }
                    )
                ),
                ExcepthookIntegration(),
                DedupeIntegration(),
                AtexitIntegration(),
                ThreadingIntegration(),
                # level=None keeps log records from being sent as Sentry logs,
                # which do not pass through before_send.
                LoggingIntegration(
                    level=None,
                    breadcrumb_level=logging.INFO,
                    event_level=logging.CRITICAL,
                ),
            ],
            release=SUPERVISOR_VERSION,
            max_breadcrumbs=30,
        )


def capture_exception(err: BaseException) -> None:
    """Capture an exception and send to sentry.

    Must be called in executor.
    """
    if sentry_sdk.is_initialized():
        sentry_sdk.capture_exception(err)


async def async_capture_exception(err: BaseException) -> None:
    """Capture an exception and send to sentry.

    Safe to call in event loop.
    """
    if sentry_sdk.is_initialized():
        await asyncio.get_running_loop().run_in_executor(
            None, sentry_sdk.capture_exception, err
        )


async def async_capture_message(
    msg: str,
    level: Literal["fatal", "critical", "error", "warning", "info", "debug"]
    | None = "warning",
) -> None:
    """Capture a message and send to sentry.

    Safe to call in event loop.
    """
    if sentry_sdk.is_initialized():
        await asyncio.get_running_loop().run_in_executor(
            None,
            partial(sentry_sdk.capture_message, msg, level=level),
        )


def fire_and_forget_capture_message(
    msg: str,
    level: Literal["fatal", "critical", "error", "warning", "info", "debug"]
    | None = "warning",
) -> None:
    """Capture a message and send to sentry without blocking the event loop.

    Safe to call from sync code running in the event loop. The executor future
    is intentionally not awaited (fire-and-forget).
    """
    if not sentry_sdk.is_initialized():
        return

    def _capture() -> None:
        try:
            sentry_sdk.capture_message(msg, level=level)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug("Failed to send message to Sentry: %s", msg)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _capture()
    else:
        loop.run_in_executor(None, _capture)


def close_sentry() -> None:
    """Close the current sentry client.

    This method is irreversible. A new client will have to be initialized to re-open connection.
    """
    if sentry_sdk.is_initialized():
        _LOGGER.info("Closing connection to Supervisor Sentry")
        sentry_sdk.get_client().close()
