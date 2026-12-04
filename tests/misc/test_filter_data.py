"""Test sentry data filter."""

import os
from unittest.mock import PropertyMock, patch

from awesomeversion import AwesomeVersion
import pytest

from supervisor.const import SUPERVISOR_VERSION, CoreState
from supervisor.coresys import CoreSys
from supervisor.exceptions import (
    AppConfigurationError,
    DockerHubRateLimitExceeded,
    GithubContainerRegistryRateLimitExceeded,
    SupervisorUpdateError,
)
from supervisor.misc.filter import (
    filter_data,
    sanitize_request_body,
    sanitize_sensitive_data,
)
from supervisor.resolution.const import (
    ContextType,
    IssueType,
    SuggestionType,
    UnhealthyReason,
    UnsupportedReason,
)

SAMPLE_EVENT = {"sample": "event", "extra": {"Test": "123"}}
SAMPLE_EVENT_AIOHTTP_INTERNAL = {
    "level": "error",
    "request": {
        "url": "http://172.30.32.2/supervisor/options",
        "query_string": "",
        "method": "POST",
        "env": {"REMOTE_ADDR": "172.30.32.1"},
        "headers": {
            "Host": "172.30.32.2",
            "User-Agent": "HomeAssistant/2025.3.0.dev202501310226 aiohttp/3.11.11 Python/3.13",
            "Authorization": "[Filtered]",
            "X-Hass-Source": "core.handler",
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate, br",
            "Content-Length": "20",
            "Content-Type": "application/json",
        },
        "data": '{"diagnostics":true}',
    },
    "platform": "python",
}
SAMPLE_EVENT_AIOHTTP_EXTERNAL = {
    "level": "error",
    "request": {
        "url": "http://debian-supervised-dev.lan:8123/ingress/SRtKwGqE15nF6jbzGCjkM7Nn3_uQlZ08RrJLzLJJQKc/ws",
        "query_string": "",
        "method": "GET",
        "env": {"REMOTE_ADDR": "172.30.32.1"},
        "headers": {
            "Host": "debian-supervised-dev.lan:8123",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:135.0) Gecko/20100101 Firefox/135.0",
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.5",
            "Origin": "http://debian-supervised-dev.lan:8123",
            "Connection": "keep-alive, Upgrade",
            "Cookie": "[Filtered]",
            "Pragma": "no-cache",
            "Cache-Control": "no-cache",
            "Upgrade": "websocket",
            "X-Hass-Source": "core.ingress",
            "X-Ingress-Path": "/api/hassio_ingress/SRtKwGqE15nF6jbzGCjkM7Nn3_uQlZ08RrJLzLJJQKc",
            "X-Forwarded-For": "",
            "X-Forwarded-Host": "debian-supervised-dev.lan:8123",
            "X-Forwarded-Proto": "http",
            "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": "BD239eBT8pDIxStE6QO+Qw==",
            "Sec-WebSocket-Protocol": "tty",
            "Accept-Encoding": "gzip, deflate, br",
            "Referer": "http://debian-supervised-dev.lan:8123/somewhere",
        },
        "data": None,
    },
    "platform": "python",
}


@pytest.fixture
def sys_env(autouse=True):
    """Fixture to inject hassio env."""
    with patch.dict(os.environ, {"Test": "123"}):
        yield


def _wrap(cause: BaseException, outer: BaseException) -> BaseException:
    """Attach cause to outer exception (mimicking `raise outer from cause`)."""
    outer.__cause__ = cause
    return outer


@pytest.mark.parametrize(
    "exc",
    [
        AppConfigurationError(),
        DockerHubRateLimitExceeded(),
        GithubContainerRegistryRateLimitExceeded(),
        # Rate limits are wrapped by supervisor.update() - filter should
        # still drop them via the __cause__ chain walk.
        _wrap(DockerHubRateLimitExceeded(), SupervisorUpdateError("update failed")),
    ],
)
def test_ignored_exception(coresys, exc):
    """Test exceptions that should not be sent to Sentry."""
    hint = {"exc_info": (type(exc), exc, None)}
    assert filter_data(coresys, SAMPLE_EVENT, hint) is None


def test_diagnostics_disabled(coresys):
    """Test if diagnostics is disabled."""
    coresys.config.diagnostics = False
    assert filter_data(coresys, SAMPLE_EVENT, {}) is None


def test_not_supported(coresys):
    """Test if not supported."""
    coresys.config.diagnostics = True
    coresys.resolution.add_unsupported_reason(UnsupportedReason.DOCKER_VERSION)
    assert filter_data(coresys, SAMPLE_EVENT, {}) is None


def test_is_dev(coresys):
    """Test if dev."""
    coresys.config.diagnostics = True
    with patch.dict(os.environ, {"SUPERVISOR_DEV": "1"}):
        assert filter_data(coresys, SAMPLE_EVENT, {}) is None


async def test_not_started(coresys):
    """Test if supervisor not fully started."""
    coresys.config.diagnostics = True

    await coresys.core.set_state(CoreState.INITIALIZE)
    assert filter_data(coresys, SAMPLE_EVENT, {}) == SAMPLE_EVENT

    await coresys.core.set_state(CoreState.SETUP)
    filtered = filter_data(coresys, SAMPLE_EVENT, {})
    # During SETUP, we should have basic system info available
    assert "contexts" in filtered
    assert "versions" in filtered["contexts"]
    assert "docker" in filtered["contexts"]["versions"]
    assert "supervisor" in filtered["contexts"]["versions"]
    assert "docker" in filtered["contexts"]
    assert "storage_driver" in filtered["contexts"]["docker"]
    assert "host" in filtered["contexts"]
    assert "machine" in filtered["contexts"]["host"]
    assert filtered["contexts"]["versions"]["docker"] == coresys.docker.info.version
    assert filtered["contexts"]["versions"]["supervisor"] == coresys.supervisor.version
    assert (
        filtered["contexts"]["docker"]["storage_driver"] == coresys.docker.info.storage
    )
    assert filtered["contexts"]["host"]["machine"] == coresys.machine
    assert filtered["tags"]["storage_driver"] == coresys.docker.info.storage


async def test_defaults(coresys):
    """Test event defaults."""
    coresys.config.diagnostics = True

    await coresys.core.set_state(CoreState.RUNNING)
    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        filtered = filter_data(coresys, SAMPLE_EVENT, {})

    assert filtered["tags"]["installation_type"] == "supervised"
    assert filtered["tags"]["storage_driver"] == coresys.docker.info.storage
    assert filtered["contexts"]["host"]["arch"] == "amd64"
    assert filtered["contexts"]["host"]["machine"] == "qemux86-64"
    assert filtered["contexts"]["versions"]["supervisor"] == AwesomeVersion(
        SUPERVISOR_VERSION
    )
    assert (
        filtered["contexts"]["docker"]["storage_driver"] == coresys.docker.info.storage
    )
    assert filtered["user"]["id"] == coresys.machine_id


@pytest.mark.parametrize("state", list(CoreState))
async def test_supervisor_state_tag(coresys: CoreSys, state: CoreState):
    """Test events are tagged with the Supervisor state."""
    coresys.config.diagnostics = True

    await coresys.core.set_state(state)
    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        filtered = filter_data(coresys, {"sample": "event"}, {})

    assert filtered["tags"]["supervisor_state"] == state.value


async def test_defaults_without_machine(coresys: CoreSys, sys_machine: PropertyMock):
    """Test event defaults when machine type is unknown."""
    coresys.config.diagnostics = True
    sys_machine.return_value = None

    await coresys.core.set_state(CoreState.RUNNING)
    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        filtered = filter_data(coresys, {"sample": "event"}, {})

    assert "machine" not in filtered["tags"]
    assert filtered["tags"]["installation_type"] == "supervised"
    assert filtered["tags"]["storage_driver"] == coresys.docker.info.storage
    assert filtered["contexts"]["host"]["machine"] is None


async def test_sanitize_url_credentials(coresys):
    """Test that URL credentials are removed from event strings."""
    coresys.config.diagnostics = True

    event = {
        "exception": {
            "values": [
                {
                    "type": "StoreGitCloneError",
                    "value": "Can't clone https://x-access-token:github_pat_secret@github.com/example/repo repository",
                }
            ]
        },
        "logentry": {
            "message": "Can't add repository %s due to %s",
            "params": ["https://user:pass@example.com/repo", "error"],
        },
        "breadcrumbs": {
            "values": [
                {
                    "message": "Cloning app repository from https://user:pass@example.com/repo"
                }
            ]
        },
    }

    await coresys.core.set_state(CoreState.RUNNING)
    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        filtered = filter_data(coresys, event, {})

    assert (
        filtered["exception"]["values"][0]["value"]
        == "Can't clone https://github.com/example/repo repository"
    )
    assert filtered["logentry"]["params"] == [
        "https://example.com/repo",
        "error",
    ]
    assert (
        filtered["breadcrumbs"]["values"][0]["message"]
        == "Cloning app repository from https://example.com/repo"
    )


async def test_sanitize_user_hostname(coresys):
    """Test user hostname event sanitation."""
    event = SAMPLE_EVENT_AIOHTTP_EXTERNAL
    coresys.config.diagnostics = True

    await coresys.core.set_state(CoreState.RUNNING)
    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        filtered = filter_data(coresys, event, {})

    assert "debian-supervised-dev.lan" not in filtered["request"]["url"]

    assert "debian-supervised-dev.lan" not in filtered["request"]["headers"]["Host"]
    assert "debian-supervised-dev.lan" not in filtered["request"]["headers"]["Referer"]
    assert (
        "debian-supervised-dev.lan"
        not in filtered["request"]["headers"]["X-Forwarded-Host"]
    )


async def test_sanitize_internal(coresys):
    """Test internal event sanitation."""
    event = SAMPLE_EVENT_AIOHTTP_INTERNAL
    coresys.config.diagnostics = True

    await coresys.core.set_state(CoreState.RUNNING)
    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        filtered = filter_data(coresys, event, {})

    assert filtered == event


async def test_issues_on_report(coresys):
    """Attach issue to report."""

    coresys.resolution.create_issue(IssueType.FATAL_ERROR, ContextType.SYSTEM)

    coresys.config.diagnostics = True
    await coresys.core.set_state(CoreState.RUNNING)

    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        event = filter_data(coresys, SAMPLE_EVENT, {})

    assert "issues" in event["contexts"]["resolution"]
    assert event["contexts"]["resolution"]["issues"][0]["type"] == IssueType.FATAL_ERROR
    assert event["contexts"]["resolution"]["issues"][0]["context"] == ContextType.SYSTEM


async def test_suggestions_on_report(coresys):
    """Attach suggestion to report."""

    coresys.resolution.create_issue(
        IssueType.FATAL_ERROR,
        ContextType.SYSTEM,
        suggestions=[SuggestionType.EXECUTE_RELOAD],
    )

    coresys.config.diagnostics = True
    await coresys.core.set_state(CoreState.RUNNING)

    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        event = filter_data(coresys, SAMPLE_EVENT, {})

    assert "issues" in event["contexts"]["resolution"]
    assert event["contexts"]["resolution"]["issues"][0]["type"] == IssueType.FATAL_ERROR
    assert event["contexts"]["resolution"]["issues"][0]["context"] == ContextType.SYSTEM
    assert (
        event["contexts"]["resolution"]["suggestions"][0]["type"]
        == SuggestionType.EXECUTE_RELOAD
    )
    assert (
        event["contexts"]["resolution"]["suggestions"][0]["context"]
        == ContextType.SYSTEM
    )


async def test_unhealthy_on_report(coresys):
    """Attach unhealthy to report."""

    coresys.config.diagnostics = True
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.resolution.add_unhealthy_reason(UnhealthyReason.DOCKER)

    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        event = filter_data(coresys, SAMPLE_EVENT, {})

    assert "issues" in event["contexts"]["resolution"]
    assert UnhealthyReason.DOCKER in event["contexts"]["resolution"]["unhealthy"]


async def test_images_report(coresys):
    """Attach image to report."""

    coresys.config.diagnostics = True
    await coresys.core.set_state(CoreState.RUNNING)
    coresys.resolution.evaluate.cached_images.add("my/test:image")

    with patch("shutil.disk_usage", return_value=(42, 42, 2 * (1024.0**3))):
        event = filter_data(coresys, SAMPLE_EVENT, {})

    assert "issues" in event["contexts"]["resolution"]
    assert event["contexts"]["host"]["images"] == ["my/test:image"]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            '{"name": "My backup", "password": "secret"}',
            '{"name": "My backup", "password": "[Filtered]"}',
            id="top-level",
        ),
        pytest.param(
            '{"registries": {"ghcr.io": {"username": "me", "password": "secret"}}}',
            '{"registries": {"ghcr.io": {"username": "[Filtered]", "password": "[Filtered]"}}}',
            id="nested",
        ),
        pytest.param(
            '{"wifi": {"mode": "infrastructure", "SSID": "home", "psk": "secret"}}',
            '{"wifi": {"mode": "infrastructure", "SSID": "[Filtered]", "psk": "[Filtered]"}}',
            id="case-insensitive",
        ),
        pytest.param(
            '[{"access_token": "secret"}, {"slug": "core_ssh"}]',
            '[{"access_token": "[Filtered]"}, {"slug": "core_ssh"}]',
            id="list",
        ),
        pytest.param('{"diagnostics": true}', '{"diagnostics": true}', id="harmless"),
        pytest.param("username=me&password=secret", "[Filtered]", id="not-json"),
    ],
)
def test_sanitize_request_body(body: str, expected: str):
    """Test sensitive values are removed from request bodies."""
    assert sanitize_request_body(body) == expected


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "access_token",
        "bearer",
        "psk",
        "ssids",
        "Set-Cookie",
        "_csrf",
        "XSRF-TOKEN",
        "connect.sid",
        "PHPSESSID",
        "ip_address",
        "REMOTE_ADDR",
        "X-Forwarded-For",
        "x_real_ip",
    ],
)
def test_sanitize_sensitive_data_key(key: str):
    """Test values of sensitive keys are removed."""
    assert sanitize_sensitive_data({key: "secret"}) == {key: "[Filtered]"}


@pytest.mark.parametrize("key", ["slug", "address", "inside", "ip", 1])
def test_sanitize_sensitive_data_harmless_key(key: str | int):
    """Test values of other keys are kept."""
    assert sanitize_sensitive_data({key: "value"}) == {key: "value"}


async def test_sanitize_sensitive_event_data(coresys: CoreSys):
    """Test sensitive values are sanitized in all sections of an event."""
    coresys.config.diagnostics = True
    event = {
        "exception": {
            "values": [
                {
                    "value": "boom",
                    "stacktrace": {
                        "frames": [
                            {"function": "no_vars"},
                            {
                                "function": "handler",
                                "vars": {
                                    "password": "'secret'",
                                    "body": {"password": "'secret'", "name": "'x'"},
                                    "slug": "'core_ssh'",
                                },
                            },
                        ]
                    },
                }
            ]
        },
        "threads": {
            "values": [
                {"id": 1},
                {
                    "id": 2,
                    "stacktrace": {
                        "frames": [{"vars": {"psk": "'secret'", "slug": "'x'"}}]
                    },
                },
            ]
        },
        "stacktrace": {"frames": [{"vars": {"token": "'secret'", "slug": "'x'"}}]},
        "breadcrumbs": {
            "values": [
                {"message": "no data"},
                {"message": "data", "data": {"password": "secret", "slug": "x"}},
            ]
        },
        "extra": {"password": "secret", "slug": "x"},
        "request": {
            "headers": {"X_Real_IP": "203.0.113.7", "Accept": "*/*"},
            "data": '{"password": "secret"}',
        },
    }

    with patch.dict(os.environ, {}, clear=True):
        filtered = filter_data(coresys, event, {})

    assert filtered["exception"]["values"][0]["stacktrace"]["frames"] == [
        {"function": "no_vars"},
        {
            "function": "handler",
            "vars": {
                "password": "[Filtered]",
                "body": {"password": "[Filtered]", "name": "'x'"},
                "slug": "'core_ssh'",
            },
        },
    ]
    assert filtered["threads"]["values"] == [
        {"id": 1},
        {
            "id": 2,
            "stacktrace": {"frames": [{"vars": {"psk": "[Filtered]", "slug": "'x'"}}]},
        },
    ]
    assert filtered["stacktrace"] == {
        "frames": [{"vars": {"token": "[Filtered]", "slug": "'x'"}}]
    }
    assert filtered["breadcrumbs"]["values"] == [
        {"message": "no data"},
        {"message": "data", "data": {"password": "[Filtered]", "slug": "x"}},
    ]
    assert filtered["extra"] == {
        "password": "[Filtered]",
        "slug": "x",
        "os.environ": {},
    }
    assert filtered["request"] == {
        "headers": {"X_Real_IP": "[Filtered]", "Accept": "*/*"},
        "data": '{"password": "[Filtered]"}',
    }
