"""OS releases from a GitHub repository."""

from dataclasses import dataclass
import logging
import re
from typing import Any

import aiohttp
from aiohttp import hdrs
from awesomeversion import AwesomeVersion, AwesomeVersionException

from ..const import URL_GITHUB_RELEASE_BY_TAG, URL_GITHUB_RELEASES, UpdateChannel
from ..coresys import CoreSys, CoreSysAttributes
from ..exceptions import HassOSReleaseError
from ..utils.json import json_loads

_LOGGER: logging.Logger = logging.getLogger(__name__)

OTA_ASSET_NAME = "haos_{board}-{version}.raucb"
RE_OS_VERSION = re.compile(r"\d+\.\d+(?:\.(?:dev|rc)\d+)?")
GITHUB_HEADERS = {
    hdrs.ACCEPT: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}


def _load_json(url: str, data: bytes) -> Any:
    """Parse a JSON response body."""
    try:
        return json_loads(data)
    except ValueError as err:
        raise HassOSReleaseError(
            f"Can't parse response from {url}: {err}", _LOGGER.warning
        ) from err


@dataclass(slots=True, frozen=True)
class OSRelease:
    """OS release with an update bundle for this board."""

    version: AwesomeVersion
    prerelease: bool
    url: str


class GitHubReleases(CoreSysAttributes):
    """Find OS releases in the GitHub repository from SUPERVISOR_OS_UPDATE_REPO."""

    def __init__(self, coresys: CoreSys) -> None:
        """Initialize GitHub releases."""
        self.coresys = coresys
        self._etag: str | None = None
        self._releases: list[OSRelease] = []

    @property
    def repo(self) -> str:
        """Return the GitHub repository."""
        if not self.sys_os_update_repo:
            raise HassOSReleaseError("No OS update repository set", _LOGGER.error)
        return self.sys_os_update_repo

    async def latest(self, channel: UpdateChannel) -> OSRelease | None:
        """Return the newest release for the channel."""
        releases = await self._fetch_releases()
        # Dev has no own releases and follows beta
        if channel == UpdateChannel.STABLE:
            releases = [release for release in releases if not release.prerelease]

        try:
            return max(releases, key=lambda release: release.version, default=None)
        except AwesomeVersionException as err:
            raise HassOSReleaseError(
                f"Can't compare release versions from {self.repo}: {err}",
                _LOGGER.warning,
            ) from err

    async def get(self, version: AwesomeVersion) -> OSRelease:
        """Return the release with the version as its tag."""
        for cached in self._releases:
            if cached.version == version:
                return cached

        url = URL_GITHUB_RELEASE_BY_TAG.format(repo=self.repo, tag=version)
        status, _, data = await self._request(url)
        if status == 404:
            raise HassOSReleaseError(
                f"No release {version} in {self.repo}", _LOGGER.error
            )
        if status != 200:
            raise HassOSReleaseError(
                f"Fetching release from {url} response with {status}", _LOGGER.error
            )

        raw = _load_json(url, data)
        if not isinstance(raw, dict):
            raise HassOSReleaseError(f"Invalid release data from {url}", _LOGGER.error)
        if not (release := self._parse_release(raw)):
            raise HassOSReleaseError(
                f"Release {version} in {self.repo} has no asset "
                f"{self._asset_name(str(version))}",
                _LOGGER.error,
            )
        return release

    async def _fetch_releases(self) -> list[OSRelease]:
        """Fetch the releases, reusing the cached list if unchanged."""
        url = URL_GITHUB_RELEASES.format(repo=self.repo)
        status, etag, data = await self._request(url, self._etag)
        if status == 304:
            _LOGGER.debug("OS releases in %s unchanged", self.repo)
            return self._releases
        if status != 200:
            raise HassOSReleaseError(
                f"Fetching releases from {url} response with {status}",
                _LOGGER.warning,
            )

        releases = _load_json(url, data)
        if not isinstance(releases, list):
            raise HassOSReleaseError(
                f"Invalid releases data from {url}", _LOGGER.warning
            )

        self._releases = [
            release
            for raw in releases
            if isinstance(raw, dict) and (release := self._parse_release(raw))
        ]
        self._etag = etag
        return self._releases

    async def _request(
        self, url: str, etag: str | None = None
    ) -> tuple[int, str | None, bytes]:
        """Send a GET request to the GitHub API.

        Return the status, the ETag and the body of the response.
        """
        headers = dict(GITHUB_HEADERS)
        if etag:
            headers[hdrs.IF_NONE_MATCH] = etag

        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with self.sys_websession.get(
                url, headers=headers, timeout=timeout
            ) as request:
                return (
                    request.status,
                    request.headers.get(hdrs.ETAG),
                    await request.read(),
                )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HassOSReleaseError(
                f"Can't fetch OS releases from {url}: {str(err) or 'Timeout'}",
                _LOGGER.warning,
            ) from err

    def _asset_name(self, version: str) -> str:
        """Return the name of the update bundle asset."""
        return OTA_ASSET_NAME.format(board=self.sys_os.board, version=version)

    def _parse_release(self, raw: dict[str, Any]) -> OSRelease | None:
        """Return the release if it has an update bundle for this board."""
        tag = raw.get("tag_name")
        if raw.get("draft") or not isinstance(tag, str):
            return None

        if not RE_OS_VERSION.fullmatch(tag):
            _LOGGER.debug("Skipping release %s with invalid version", tag)
            return None

        asset_name = self._asset_name(tag)
        assets = raw.get("assets")
        for asset in assets if isinstance(assets, list) else []:
            if not isinstance(asset, dict) or asset.get("name") != asset_name:
                continue
            if isinstance(url := asset.get("browser_download_url"), str) and url:
                return OSRelease(
                    version=AwesomeVersion(tag),
                    prerelease=bool(raw.get("prerelease")),
                    url=url,
                )

        _LOGGER.debug("Skipping release %s without asset %s", tag, asset_name)
        return None
