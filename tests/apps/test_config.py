"""Validate App configs."""

import logging
from typing import Any
from unittest.mock import patch

from awesomeversion import AwesomeVersion
import pytest
import voluptuous as vol

from supervisor.apps import validate as vd
from supervisor.apps.const import AppBackupMode

from ..common import load_json_fixture


def test_basic_config():
    """Validate basic config and check the default values."""
    config = load_json_fixture("basic-app-config.json")

    valid_config = vd.SCHEMA_APP_CONFIG(config)

    assert valid_config["name"] == "Test Add-on"
    assert valid_config["image"] == "test/{arch}-my-custom-addon"

    assert valid_config["log_format"] == "plain"

    # Check defaults
    assert not valid_config["host_network"]
    assert not valid_config["host_ipc"]
    assert not valid_config["host_dbus"]
    assert not valid_config["host_pid"]
    assert not valid_config["host_uts"]

    assert not valid_config["hassio_api"]
    assert not valid_config["homeassistant_api"]
    assert not valid_config["docker_api"]


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(vd.SCHEMA_APP_CONFIG, id="store"),
        pytest.param(vd.SCHEMA_APP_SYSTEM, id="system"),
    ],
)
def test_config_without_version(schema: vol.Schema):
    """Reject an app config with a null version."""
    config = load_json_fixture("basic-app-config.json")
    config["repository"] = "local"
    schema(config)

    config["version"] = None
    with pytest.raises(vol.Invalid, match="version"):
        schema(config)


def test_user_config_without_version():
    """Reject installed app user data with a null version."""
    vd.SCHEMA_APP_USER({"version": "1.0.1"})

    with pytest.raises(vol.Invalid, match="version"):
        vd.SCHEMA_APP_USER({"version": None})


def test_migration_startup():
    """Migrate Startup Type."""
    config = load_json_fixture("basic-app-config.json")

    config["startup"] = "before"

    valid_config = vd.SCHEMA_APP_CONFIG(config)

    assert valid_config["startup"] == "services"

    config["startup"] = "after"

    valid_config = vd.SCHEMA_APP_CONFIG(config)

    assert valid_config["startup"] == "application"


def test_migration_auto_uart():
    """Migrate auto uart Type."""
    config = load_json_fixture("basic-app-config.json")

    config["auto_uart"] = True

    valid_config = vd.SCHEMA_APP_CONFIG(config)

    assert valid_config["uart"]
    assert "auto_uart" not in valid_config


def test_migration_devices():
    """Migrate devices Type."""
    config = load_json_fixture("basic-app-config.json")

    config["devices"] = ["test:test:rw", "bla"]

    valid_config = vd.SCHEMA_APP_CONFIG(config)

    assert valid_config["devices"] == ["test", "bla"]


def test_migration_tmpfs():
    """Migrate tmpfs Type."""
    config = load_json_fixture("basic-app-config.json")

    config["tmpfs"] = "test:test:rw"

    valid_config = vd.SCHEMA_APP_CONFIG(config)

    assert valid_config["tmpfs"]


def test_migration_backup():
    """Migrate snapshot to backup."""
    config = load_json_fixture("basic-app-config.json")

    config["snapshot"] = AppBackupMode.HOT
    config["snapshot_pre"] = "pre_command"
    config["snapshot_post"] = "post_command"
    config["snapshot_exclude"] = ["excludeed"]

    valid_config = vd.SCHEMA_APP_CONFIG(config)

    assert valid_config.get("snapshot") is None
    assert valid_config.get("snapshot_pre") is None
    assert valid_config.get("snapshot_post") is None
    assert valid_config.get("snapshot_exclude") is None

    assert valid_config["backup"] == AppBackupMode.HOT
    assert valid_config["backup_pre"] == "pre_command"
    assert valid_config["backup_post"] == "post_command"
    assert valid_config["backup_exclude"] == ["excludeed"]


def test_invalid_repository():
    """Validate basic config with invalid repositories."""
    config = load_json_fixture("basic-app-config.json")

    config["image"] = "-invalid-something"
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)

    config["image"] = "ghcr.io/home-assistant/no-valid-repo:no-tag-allow"
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)

    config["image"] = (
        "registry.gitlab.com/company/add-ons/test-example/text-example:no-tag-allow"
    )
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)


def test_dynamic_ingress_port_rejects_reserved_port():
    """Validate dynamic ingress port rejects mapping a reserved port."""
    config = load_json_fixture("basic-app-config.json")
    config["ingress"] = True
    config["ingress_port"] = 0

    # A port inside the dynamic ingress range is rejected.
    config["ports"] = {"63000/tcp": 8080}
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)

    # The range boundaries are inclusive.
    config["ports"] = {"62000/tcp": 8080}
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)

    config["ports"] = {"65500/tcp": 8080}
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)


def test_dynamic_ingress_port_allows_other_ports():
    """Validate dynamic ingress port allows ports outside the reserved range."""
    config = load_json_fixture("basic-app-config.json")
    config["ingress"] = True
    config["ingress_port"] = 0
    config["ports"] = {"8080/tcp": 8080, "61999/tcp": 61999, "65501/tcp": 65501}

    valid_config = vd.SCHEMA_APP_CONFIG(config)

    assert valid_config["ingress_port"] == 0


def test_static_ingress_port_allows_reserved_port():
    """Validate a static ingress port may still map a port in the range."""
    config = load_json_fixture("basic-app-config.json")
    config["ingress"] = True
    config["ingress_port"] = 8099
    config["ports"] = {"63000/tcp": 8080}

    valid_config = vd.SCHEMA_APP_CONFIG(config)

    assert valid_config["ingress_port"] == 8099


def test_valid_repository():
    """Validate basic config with different valid repositories."""
    config = load_json_fixture("basic-app-config.json")

    custom_registry = "registry.gitlab.com/company/add-ons/core/test-example"
    config["image"] = custom_registry
    valid_config = vd.SCHEMA_APP_CONFIG(config)
    assert valid_config["image"] == custom_registry


def test_valid_map():
    """Validate basic config with different valid maps."""
    config = load_json_fixture("basic-app-config.json")

    config["map"] = ["backup:rw", "ssl:ro", "config"]
    vd.SCHEMA_APP_CONFIG(config)


def test_malformed_map_entries():
    """Test that malformed map entries are handled gracefully (issue #6124)."""
    config = load_json_fixture("basic-app-config.json")

    # Test case 1: Empty dict in map (should be skipped with warning)
    config["map"] = [{}]
    valid_config = vd.SCHEMA_APP_CONFIG(config)
    assert valid_config["map"] == []

    # Test case 2: Dict missing required 'type' field (should be skipped with warning)
    config["map"] = [{"read_only": False, "path": "/custom"}]
    valid_config = vd.SCHEMA_APP_CONFIG(config)
    assert valid_config["map"] == []

    # Test case 3: Invalid string format that doesn't match regex
    config["map"] = ["invalid_format", "not:a:valid:mapping", "share:invalid_mode"]
    valid_config = vd.SCHEMA_APP_CONFIG(config)
    assert valid_config["map"] == []

    # Test case 4: Mix of valid and invalid entries (invalid should be filtered out)
    config["map"] = [
        "share:rw",  # Valid string format
        "invalid_string",  # Invalid string format
        {},  # Invalid empty dict
        {"type": "config", "read_only": True},  # Valid dict format
        {"read_only": False},  # Invalid - missing type
    ]
    valid_config = vd.SCHEMA_APP_CONFIG(config)
    # Should only keep the valid entries
    assert len(valid_config["map"]) == 2
    assert any(entry["type"] == "share" for entry in valid_config["map"])
    assert any(entry["type"] == "config" for entry in valid_config["map"])

    # Test case 5: The specific case from the UplandJacob repo (malformed YAML format)
    # This simulates what YAML "- addon_config: rw" creates
    config["map"] = [{"addon_config": "rw"}]  # Wrong structure, missing 'type' key
    valid_config = vd.SCHEMA_APP_CONFIG(config)
    assert valid_config["map"] == []


def test_valid_basic_build():
    """Validate basic build config."""
    config = load_json_fixture("basic-build-config.json")

    vd.SCHEMA_BUILD_CONFIG(config)


def test_valid_legacy_arch_values_for_migration():
    """Validate legacy arch values are accepted for migration compatibility."""
    config = load_json_fixture("basic-app-config.json")
    config["arch"] = ["armv7", "amd64"]

    assert vd.SCHEMA_APP_CONFIG(config)


def test_valid_legacy_build_from_keys_for_migration():
    """Validate legacy build_from keys are accepted for migration compatibility."""
    config = load_json_fixture("basic-build-config.json")
    config["build_from"]["i386"] = "mycustom/legacy-base:latest"

    assert vd.SCHEMA_BUILD_CONFIG(config)


def test_warn_legacy_arch_values(caplog: pytest.LogCaptureFixture):
    """Warn when deprecated architecture values are present."""
    config = load_json_fixture("basic-app-config.json")
    config["arch"] = ["armv7", "amd64"]

    vd.SCHEMA_APP_CONFIG(config)

    assert "uses deprecated 'arch' values" in caplog.text


def test_warn_legacy_machine_values(caplog: pytest.LogCaptureFixture):
    """Warn when deprecated machine values are present."""
    config = load_json_fixture("basic-app-config.json")
    config["machine"] = ["qemux86"]

    vd.SCHEMA_APP_CONFIG(config)

    assert "uses deprecated 'machine' values" in caplog.text


def test_warn_advanced_deprecated(caplog: pytest.LogCaptureFixture):
    """Warn when deprecated advanced field is present."""
    config = load_json_fixture("basic-app-config.json")
    config["advanced"] = True

    vd.SCHEMA_APP_CONFIG(config)

    assert "uses the deprecated 'advanced' config field" in caplog.text


@pytest.mark.parametrize(
    ("legacy_mapping", "app_mapping"),
    [
        ("addons", "local_apps"),
        ("all_addon_configs", "all_app_configs"),
        ("addon_config", "app_config"),
    ],
)
def test_warn_legacy_map_types(
    legacy_mapping: str,
    app_mapping: str,
    caplog: pytest.LogCaptureFixture,
):
    """Warn when legacy map types are used."""
    config = load_json_fixture("basic-app-config.json")
    config["map"] = [legacy_mapping]

    vd.SCHEMA_APP_CONFIG(config)

    assert f"uses legacy map type '{legacy_mapping}'" in caplog.text
    assert f"use '{app_mapping}' instead" in caplog.text


def test_quiet_schema_logs_advisories_at_debug(caplog: pytest.LogCaptureFixture):
    """SCHEMA_APP_CONFIG_QUIET emits the same advisories, but at debug level."""
    config = load_json_fixture("basic-app-config.json")
    config["advanced"] = True
    config["arch"] = ["armv7", "amd64"]

    with caplog.at_level(logging.DEBUG, logger="supervisor.apps.validate"):
        vd.SCHEMA_APP_CONFIG_QUIET(config)

    # The advisories are still emitted, so they remain available in debug logs.
    assert "uses the deprecated 'advanced' config field" in caplog.text
    assert "uses deprecated 'arch' values" in caplog.text

    # But never at warning level, so regular users don't see them.
    assert not [
        record
        for record in caplog.records
        if record.name == "supervisor.apps.validate"
        and record.levelno >= logging.WARNING
    ]


@pytest.mark.parametrize(
    ("legacy_mapping", "app_mapping"),
    [
        ("addons", "local_apps"),
        ("all_addon_configs", "all_app_configs"),
        ("addon_config", "app_config"),
    ],
)
def test_warn_incompatible_map_types_legacy_ignored(
    legacy_mapping: str,
    app_mapping: str,
    caplog: pytest.LogCaptureFixture,
):
    """Warn when both app and legacy map types are present; legacy is ignored."""
    config = load_json_fixture("basic-app-config.json")
    config["map"] = [legacy_mapping, app_mapping]

    vd.SCHEMA_APP_CONFIG(config)

    assert "uses incompatible map options" in caplog.text
    assert f"'{app_mapping}'" in caplog.text
    assert f"'{legacy_mapping}'" in caplog.text
    assert f"legacy option '{legacy_mapping}' will be ignored" in caplog.text


async def test_valid_manifest_build():
    """Validate build config with manifest build from."""
    config = load_json_fixture("build-config-manifest.json")

    vd.SCHEMA_BUILD_CONFIG(config)


def test_valid_machine():
    """Validate valid machine config."""
    config = load_json_fixture("basic-app-config.json")

    config["machine"] = [
        "intel-nuc",
        "khadas-vim3",
        "generic-aarch64",
        "odroid-c2",
        "odroid-n2",
        "odroid-xu",
        "qemuarm",
        "qemuarm-64",
        "qemux86",
        "qemux86-64",
        "raspberrypi",
        "raspberrypi2",
        "raspberrypi3",
        "raspberrypi3-64",
        "raspberrypi4",
        "raspberrypi4-64",
        "raspberrypi5-64",
        "tinker",
        "yellow",
        "green",
        "generic-x86-64",
    ]

    assert vd.SCHEMA_APP_CONFIG(config)

    config["machine"] = [
        "!intel-nuc",
        "!khadas-vim3",
        "!generic-aarch64",
        "!odroid-c2",
        "!odroid-n2",
        "!odroid-xu",
        "!qemuarm",
        "!qemuarm-64",
        "!qemux86",
        "!qemux86-64",
        "!raspberrypi",
        "!raspberrypi2",
        "!raspberrypi3",
        "!raspberrypi3-64",
        "!raspberrypi4",
        "!raspberrypi4-64",
        "!raspberrypi5-64",
        "!tinker",
        "!yellow",
        "!green",
        "!generic-x86-64",
    ]

    assert vd.SCHEMA_APP_CONFIG(config)

    config["machine"] = [
        "odroid-n2",
        "odroid-xu",
        "qemuarm",
        "qemuarm-64",
        "qemux86",
        "qemux86-64",
        "raspberrypi",
        "raspberrypi4",
        "raspberrypi4-64",
        "raspberrypi5-64",
        "!tinker",
    ]

    assert vd.SCHEMA_APP_CONFIG(config)


def test_invalid_machine():
    """Validate invalid machine config."""
    config = load_json_fixture("basic-app-config.json")

    config["machine"] = [
        "intel-nuc",
        "raspberrypi4-64",
        "raspberrypi7-64",
        "generic-armv7",
    ]

    with pytest.raises(vol.Invalid):
        assert vd.SCHEMA_APP_CONFIG(config)

    config["machine"] = [
        "intel-nuc",
        "intel-nuc",
    ]

    with pytest.raises(vol.Invalid):
        assert vd.SCHEMA_APP_CONFIG(config)


def test_watchdog_url():
    """Test Valid watchdog options."""
    config = load_json_fixture("basic-app-config.json")

    for test_options in (
        "tcp://[HOST]:[PORT:8123]",
        "http://[HOST]:[PORT:8080]/health",
        "https://[HOST]:[PORT:80]/",
    ):
        config["watchdog"] = test_options
        assert vd.SCHEMA_APP_CONFIG(config)


def test_valid_slug():
    """Test valid and invalid app slugs."""
    config = load_json_fixture("basic-app-config.json")

    # All examples pulled from https://analytics.home-assistant.io/apps.json
    config["slug"] = "uptime-kuma"
    assert vd.SCHEMA_APP_CONFIG(config)

    config["slug"] = "hassio_google_drive_backup"
    assert vd.SCHEMA_APP_CONFIG(config)

    config["slug"] = "paradox_alarm_interface_3.x"
    assert vd.SCHEMA_APP_CONFIG(config)

    config["slug"] = "Lupusec2Mqtt"
    assert vd.SCHEMA_APP_CONFIG(config)

    # No whitespace
    config["slug"] = "my addon"
    with pytest.raises(vol.Invalid):
        assert vd.SCHEMA_APP_CONFIG(config)

    # No url control chars (or other non-word ascii characters)
    config["slug"] = "a/b_&_c\\d_@ddon$:_test=#2?"
    with pytest.raises(vol.Invalid):
        assert vd.SCHEMA_APP_CONFIG(config)

    # No unicode
    config["slug"] = "complemento telefónico"
    with pytest.raises(vol.Invalid):
        assert vd.SCHEMA_APP_CONFIG(config)


def test_valid_schema():
    """Test valid and invalid app slugs."""
    config = load_json_fixture("basic-app-config.json")

    # Basic types
    config["schema"] = {
        "bool_basic": "bool",
        "mail_basic": "email",
        "url_basic": "url",
        "port_basic": "port",
        "match_basic": "match(.*@.*)",
        "list_basic": "list(option1|option2|option3)",
        # device
        "device_basic": "device",
        "device_filter": "device(subsystem=tty)",
        # str
        "str_basic": "str",
        "str_basic2": "str(,)",
        "str_min": "str(5,)",
        "str_max": "str(,10)",
        "str_minmax": "str(5,10)",
        # password
        "password_basic": "password",
        "password_basic2": "password(,)",
        "password_min": "password(5,)",
        "password_max": "password(,10)",
        "password_minmax": "password(5,10)",
        # int
        "int_basic": "int",
        "int_basic2": "int(,)",
        "int_min": "int(5,)",
        "int_max": "int(,10)",
        "int_minmax": "int(5,10)",
        # float
        "float_basic": "float",
        "float_basic2": "float(,)",
        "float_min": "float(5,)",
        "float_max": "float(,10)",
        "float_minmax": "float(5,10)",
    }
    assert vd.SCHEMA_APP_CONFIG(config)

    # Different valid ways of nesting dicts and lists
    config["schema"] = {
        "str_list": ["str"],
        "dict_in_list": [
            {
                "required": "str",
                "optional": "str?",
            }
        ],
        "dict": {
            "required": "str",
            "optional": "str?",
            "str_list_in_dict": ["str"],
            "dict_in_list_in_dict": [
                {
                    "required": "str",
                    "optional": "str?",
                    "str_list_in_dict_in_list_in_dict": ["str"],
                }
            ],
            "dict_in_dict": {
                "str_list_in_dict_in_dict": ["str"],
                "dict_in_list_in_dict_in_dict": [
                    {
                        "required": "str",
                        "optional": "str?",
                    }
                ],
                "dict_in_dict_in_dict": {
                    "required": "str",
                    "optional": "str",
                },
            },
        },
    }
    assert vd.SCHEMA_APP_CONFIG(config)

    # List nested within dict within list
    config["schema"] = {"field": [{"subfield": ["str"]}]}
    assert vd.SCHEMA_APP_CONFIG(config)

    # No lists directly nested within each other
    config["schema"] = {"field": [["str"]]}
    with pytest.raises(vol.Invalid):
        assert vd.SCHEMA_APP_CONFIG(config)

    # Field types must be valid
    config["schema"] = {"field": "invalid"}
    with pytest.raises(vol.Invalid):
        assert vd.SCHEMA_APP_CONFIG(config)


def test_ulimits_simple_format():
    """Test ulimits simple format validation."""
    config = load_json_fixture("basic-app-config.json")

    config["ulimits"] = {"nofile": 65535, "nproc": 32768, "memlock": 134217728}

    valid_config = vd.SCHEMA_APP_CONFIG(config)
    assert valid_config["ulimits"]["nofile"] == 65535
    assert valid_config["ulimits"]["nproc"] == 32768
    assert valid_config["ulimits"]["memlock"] == 134217728


def test_ulimits_detailed_format():
    """Test ulimits detailed format validation."""
    config = load_json_fixture("basic-app-config.json")

    config["ulimits"] = {
        "nofile": {"soft": 20000, "hard": 40000},
        "nproc": 32768,  # Mixed format should work
        "memlock": {"soft": 67108864, "hard": 134217728},
    }

    valid_config = vd.SCHEMA_APP_CONFIG(config)
    assert valid_config["ulimits"]["nofile"]["soft"] == 20000
    assert valid_config["ulimits"]["nofile"]["hard"] == 40000
    assert valid_config["ulimits"]["nproc"] == 32768
    assert valid_config["ulimits"]["memlock"]["soft"] == 67108864
    assert valid_config["ulimits"]["memlock"]["hard"] == 134217728


def test_ulimits_empty_dict():
    """Test ulimits with empty dict (default)."""
    config = load_json_fixture("basic-app-config.json")

    valid_config = vd.SCHEMA_APP_CONFIG(config)
    assert valid_config["ulimits"] == {}


def test_ulimits_invalid_values():
    """Test ulimits with invalid values."""
    config = load_json_fixture("basic-app-config.json")

    # Invalid string values
    config["ulimits"] = {"nofile": "invalid"}
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)

    # Invalid detailed format
    config["ulimits"] = {"nofile": {"invalid_key": 1000}}
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)

    # Missing hard value in detailed format
    config["ulimits"] = {"nofile": {"soft": 1000}}
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)

    # Missing soft value in detailed format
    config["ulimits"] = {"nofile": {"hard": 1000}}
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)

    # Empty dict in detailed format
    config["ulimits"] = {"nofile": {}}
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)


def test_non_dict_config_raises_invalid():
    """Test that a non-dict config raises vol.Invalid, not AttributeError."""
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG("not a dict")

    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(["list", "not", "dict"])


@pytest.mark.parametrize(
    "log_format",
    [pytest.param(value, id=value) for value in ("plain", "timestamp", "verbose")],
)
def test_log_format(log_format: str):
    """Validate supported default log formats."""
    config = load_json_fixture("basic-app-config.json")
    config["log_format"] = log_format
    assert vd.SCHEMA_APP_CONFIG(config)["log_format"] == log_format


@pytest.mark.parametrize(
    "log_format", [pytest.param("invalid", id="unknown"), pytest.param(None, id="null")]
)
def test_invalid_log_format(log_format: str | None):
    """Reject unsupported default log formats."""
    config = load_json_fixture("basic-app-config.json")
    config["log_format"] = log_format
    with pytest.raises(vol.Invalid):
        vd.SCHEMA_APP_CONFIG(config)


def test_slug_too_long_installed():
    """Test installed apps with a long slug are kept in apps.json."""
    config = load_json_fixture("basic-app-config.json")
    config["slug"] = "a" * 61
    config["repository"] = "local"

    assert vd.SCHEMA_APP_SYSTEM(config)["slug"] == "a" * 61


def test_supervisor_api_tcp_not_stored_by_default():
    """Test an unset supervisor_api_tcp is not stored, so its default can change."""
    config = load_json_fixture("basic-app-config.json")

    assert "supervisor_api_tcp" not in vd.SCHEMA_APP_CONFIG(config)


@pytest.mark.parametrize("value", [True, False])
def test_supervisor_api_tcp_kept(value: bool):
    """Test a declared supervisor_api_tcp is kept."""
    config = load_json_fixture("basic-app-config.json")
    config["supervisor_api_tcp"] = value

    assert vd.SCHEMA_APP_CONFIG(config)["supervisor_api_tcp"] is value


def test_homeassistant_api_proxy_not_stored_by_default():
    """Test an unset homeassistant_api_proxy is not stored, so its default can change."""
    config = load_json_fixture("basic-app-config.json")

    assert "homeassistant_api_proxy" not in vd.SCHEMA_APP_CONFIG(config)


@pytest.mark.parametrize("value", [True, False])
def test_homeassistant_api_proxy_kept(value: bool):
    """Test a declared homeassistant_api_proxy is kept."""
    config = load_json_fixture("basic-app-config.json")
    config["homeassistant_api_proxy"] = value

    assert vd.SCHEMA_APP_CONFIG(config)["homeassistant_api_proxy"] is value


NOT_RELEASED_WARNING = "without 'homeassistant' set to at least TBD"
MIN_VERSION_WARNING = "without 'homeassistant' set to at least 2027.1.0"


@pytest.mark.parametrize(
    ("min_version", "config", "warning", "warned"),
    [
        pytest.param(
            "TBD",
            {"homeassistant": "2030.1.0", "homeassistant_api_proxy": False},
            NOT_RELEASED_WARNING,
            True,
            id="core-unreleased",
        ),
        pytest.param(
            "TBD",
            {"homeassistant": "TBD", "homeassistant_api_proxy": False},
            NOT_RELEASED_WARNING,
            True,
            id="core-unreleased-placeholder-required",
        ),
        pytest.param(
            "2027.1.0",
            {"homeassistant_api_proxy": False},
            MIN_VERSION_WARNING,
            True,
            id="no-requirement",
        ),
        pytest.param(
            "2027.1.0",
            {"homeassistant": "2026.12.0", "homeassistant_api_proxy": False},
            MIN_VERSION_WARNING,
            True,
            id="requirement-too-low",
        ),
        pytest.param(
            "2027.1.0",
            {"homeassistant": "2027.1.0", "homeassistant_api_proxy": False},
            "homeassistant_api_proxy",
            False,
            id="requirement-met",
        ),
        pytest.param(
            "2027.1.0",
            {"homeassistant_api_proxy": True},
            "homeassistant_api_proxy",
            False,
            id="proxy-kept",
        ),
    ],
)
def test_homeassistant_api_proxy_requires_core(
    caplog: pytest.LogCaptureFixture,
    min_version: str,
    config: dict[str, Any],
    warning: str,
    warned: bool,
):
    """Test leaving the proxy is only accepted with a Core that binds app sockets."""
    app_config = load_json_fixture("basic-app-config.json") | config

    with patch(
        "supervisor.homeassistant.const.CORE_APP_SOCKET_MIN_VERSION",
        AwesomeVersion(min_version),
    ):
        vd.SCHEMA_APP_CONFIG(app_config)

    assert (warning in caplog.text) is warned
