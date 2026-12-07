"""Validate functions."""

from typing import Any

import voluptuous as vol

from ..const import (
    ATTR_ACCESS_TOKEN,
    ATTR_ENABLED,
    ATTR_IMAGE,
    ATTR_SERVERS,
    ATTR_VERSION,
)
from ..validate import dns_server_list, docker_image, token, version_tag
from .const import ATTR_FALLBACK

# pylint: disable=no-value-for-parameter
SCHEMA_DNS_CONFIG = vol.Schema(
    {
        vol.Optional(ATTR_VERSION): version_tag,
        vol.Optional(ATTR_IMAGE): docker_image,
        vol.Optional(ATTR_SERVERS, default=list): dns_server_list,
        vol.Optional(ATTR_FALLBACK, default=True): vol.Boolean(),
    },
    extra=vol.REMOVE_EXTRA,
)


SCHEMA_AUDIO_CONFIG = vol.Schema(
    {vol.Optional(ATTR_VERSION): version_tag, vol.Optional(ATTR_IMAGE): docker_image},
    extra=vol.REMOVE_EXTRA,
)


SCHEMA_CLI_CONFIG = vol.Schema(
    {
        vol.Optional(ATTR_VERSION): version_tag,
        vol.Optional(ATTR_IMAGE): docker_image,
        vol.Optional(ATTR_ACCESS_TOKEN): token,
    },
    extra=vol.REMOVE_EXTRA,
)


def _multicast_enabled_default(config: dict[str, Any]) -> dict[str, Any]:
    """Enable the multicast plugin by default only where it is installed.

    The plugin is deprecated and no longer installed on new installations:
    https://contributors.home-assistant.io/blog/2026/11/17/multicast-plugin-deprecation/
    """
    config.setdefault(ATTR_ENABLED, config.get(ATTR_VERSION) is not None)
    return config


SCHEMA_MULTICAST_CONFIG = vol.Schema(
    vol.All(
        vol.Schema(
            {
                vol.Optional(ATTR_VERSION): version_tag,
                vol.Optional(ATTR_IMAGE): docker_image,
                vol.Optional(ATTR_ENABLED): vol.Boolean(),
            },
            extra=vol.REMOVE_EXTRA,
        ),
        _multicast_enabled_default,
    )
)


SCHEMA_OBSERVER_CONFIG = vol.Schema(
    {
        vol.Optional(ATTR_VERSION): version_tag,
        vol.Optional(ATTR_IMAGE): docker_image,
        vol.Optional(ATTR_ACCESS_TOKEN): token,
    },
    extra=vol.REMOVE_EXTRA,
)
