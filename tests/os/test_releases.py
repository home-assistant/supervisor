"""Test OS releases from a GitHub repository."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from awesomeversion import AwesomeVersion
import pytest

from supervisor.const import CoreState, UpdateChannel
from supervisor.coresys import CoreSys
from supervisor.exceptions import HassOSReleaseError
from supervisor.os.releases import OSRelease
from supervisor.utils.json import json_dumps

from tests.common import MockResponse

# pylint: disable=protected-access

REPO = "example/haos"
URL_RELEASES = "https://api.github.com/repos/example/haos/releases?per_page=100"
BOARD = "generic-x86-64"


def _release(
    tag: str,
    *,
    prerelease: bool = False,
    draft: bool = False,
    board: str = BOARD,
) -> dict[str, Any]:
    """Return a GitHub release object with an update bundle for the board."""
    name = f"haos_{board}-{tag}.raucb"
    return {
        "tag_name": tag,
        "prerelease": prerelease,
        "draft": draft,
        "assets": [
            {"name": f"haos_{board}-{tag}.img.xz", "browser_download_url": "x"},
            {
                "name": name,
                "browser_download_url": f"https://github.com/{REPO}/releases/download/{tag}/{name}",
            },
        ],
    }


def _url(tag: str) -> str:
    """Return the download URL of the update bundle in a release."""
    return f"https://github.com/{REPO}/releases/download/{tag}/haos_{BOARD}-{tag}.raucb"


RELEASES = [
    _release("17.2.rc1", prerelease=True),
    _release("17.1"),
    _release("17.0"),
    _release("18.0.dev1", draft=True),
    _release("17.3", board="rpi4-64"),
    {"tag_name": "not-a-version", "prerelease": False, "assets": []},
]


@pytest.fixture(name="os_update_repo")
def fixture_os_update_repo(
    coresys: CoreSys, websession: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> MagicMock:
    """Set up SUPERVISOR_OS_UPDATE_REPO and return the mocked GET method."""
    monkeypatch.setenv("SUPERVISOR_OS_UPDATE_REPO", REPO)
    coresys.init_update_sources()
    coresys.os._board = BOARD
    websession.get = MagicMock(
        return_value=MockResponse(text=json_dumps(RELEASES), headers={"ETag": '"a"'})
    )
    return websession.get


@pytest.mark.parametrize(
    ("channel", "expected"),
    [
        pytest.param(UpdateChannel.STABLE, "17.1", id="stable"),
        pytest.param(UpdateChannel.BETA, "17.2.rc1", id="beta"),
        pytest.param(UpdateChannel.DEV, "17.2.rc1", id="dev"),
    ],
)
async def test_latest_per_channel(
    coresys: CoreSys,
    os_update_repo: MagicMock,
    channel: UpdateChannel,
    expected: str,
) -> None:
    """Test the newest release is picked per channel."""
    release = await coresys.os.releases.latest(channel)

    assert release == OSRelease(
        version=AwesomeVersion(expected),
        prerelease=channel != UpdateChannel.STABLE,
        url=_url(expected),
    )
    assert os_update_repo.call_args.args[0] == URL_RELEASES
    assert "If-None-Match" not in os_update_repo.call_args.kwargs["headers"]


async def test_latest_skips_release_without_asset(
    coresys: CoreSys, os_update_repo: MagicMock
) -> None:
    """Test a release without the update bundle for the board is skipped."""
    os_update_repo.return_value = MockResponse(
        text=json_dumps([_release("17.2", board="rpi4-64"), _release("17.1")])
    )

    release = await coresys.os.releases.latest(UpdateChannel.STABLE)

    assert release
    assert release.version == AwesomeVersion("17.1")


@pytest.mark.parametrize(
    "tag", ["latest", "stable", "beta", "dev", "v17.2", "18", "17.1.fork1"]
)
async def test_latest_skips_non_version_tag(
    coresys: CoreSys, os_update_repo: MagicMock, tag: str
) -> None:
    """Test a release with a tag that is not an OS version is skipped."""
    os_update_repo.return_value = MockResponse(
        text=json_dumps([_release(tag), _release("17.1")])
    )

    release = await coresys.os.releases.latest(UpdateChannel.STABLE)

    assert release
    assert release.version == AwesomeVersion("17.1")


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("17.2", id="not_a_dict"),
        pytest.param({"tag_name": 17.2, "assets": []}, id="tag_not_a_string"),
        pytest.param({"tag_name": "17.2", "assets": None}, id="assets_null"),
        pytest.param({"tag_name": "17.2", "assets": {}}, id="assets_not_a_list"),
        pytest.param({"tag_name": "17.2", "assets": ["x"]}, id="asset_not_a_dict"),
        pytest.param(
            {
                "tag_name": "17.2",
                "assets": [
                    {"name": f"haos_{BOARD}-17.2.raucb", "browser_download_url": 1}
                ],
            },
            id="url_not_a_string",
        ),
    ],
)
async def test_latest_skips_malformed_release(
    coresys: CoreSys, os_update_repo: MagicMock, raw: Any
) -> None:
    """Test a release with unexpected data is skipped."""
    os_update_repo.return_value = MockResponse(text=json_dumps([raw, _release("17.1")]))

    release = await coresys.os.releases.latest(UpdateChannel.STABLE)

    assert release
    assert release.version == AwesomeVersion("17.1")


async def test_latest_no_release(coresys: CoreSys, os_update_repo: MagicMock) -> None:
    """Test no release is returned if none has an asset for the board."""
    os_update_repo.return_value = MockResponse(
        text=json_dumps([_release("17.2", board="rpi4-64")])
    )

    assert await coresys.os.releases.latest(UpdateChannel.STABLE) is None


async def test_latest_etag_not_modified(
    coresys: CoreSys, os_update_repo: MagicMock
) -> None:
    """Test the cached releases are used when GitHub answers 304."""
    await coresys.os.releases.latest(UpdateChannel.STABLE)

    os_update_repo.return_value = MockResponse(status=304)
    release = await coresys.os.releases.latest(UpdateChannel.BETA)

    assert os_update_repo.call_args.kwargs["headers"]["If-None-Match"] == '"a"'
    assert release
    assert release.version == AwesomeVersion("17.2.rc1")


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(MockResponse(status=403), id="rate_limited"),
        pytest.param(MockResponse(text="{}"), id="not_a_list"),
        pytest.param(MockResponse(text="<html>"), id="invalid_json"),
    ],
)
async def test_latest_error(
    coresys: CoreSys, os_update_repo: MagicMock, response: MockResponse
) -> None:
    """Test errors from the releases endpoint."""
    os_update_repo.return_value = response

    with pytest.raises(HassOSReleaseError):
        await coresys.os.releases.latest(UpdateChannel.STABLE)


async def test_get_by_tag(coresys: CoreSys, os_update_repo: MagicMock) -> None:
    """Test a specific version is looked up by its tag."""
    os_update_repo.return_value = MockResponse(text=json_dumps(_release("16.3")))

    release = await coresys.os.releases.get(AwesomeVersion("16.3"))

    assert release.url == _url("16.3")
    assert (
        os_update_repo.call_args.args[0]
        == "https://api.github.com/repos/example/haos/releases/tags/16.3"
    )


async def test_get_from_cached_releases(
    coresys: CoreSys, os_update_repo: MagicMock
) -> None:
    """Test a version from the cached release list is not requested again."""
    await coresys.os.releases.latest(UpdateChannel.STABLE)
    os_update_repo.reset_mock()

    release = await coresys.os.releases.get(AwesomeVersion("17.0"))

    assert release.url == _url("17.0")
    os_update_repo.assert_not_called()


@pytest.mark.parametrize(
    ("response", "match"),
    [
        pytest.param(MockResponse(status=404), "No release 16.3", id="not_found"),
        pytest.param(
            MockResponse(text=json_dumps(_release("16.3", board="rpi4-64"))),
            "has no asset haos_generic-x86-64-16.3.raucb",
            id="missing_asset",
        ),
        pytest.param(MockResponse(text="[]"), "Invalid release data", id="not_a_dict"),
        pytest.param(
            MockResponse(text=json_dumps({"tag_name": "16.3", "assets": None})),
            "has no asset",
            id="assets_null",
        ),
    ],
)
async def test_get_by_tag_error(
    coresys: CoreSys, os_update_repo: MagicMock, response: MockResponse, match: str
) -> None:
    """Test errors when looking up a specific version."""
    os_update_repo.return_value = response

    with pytest.raises(HassOSReleaseError, match=match):
        await coresys.os.releases.get(AwesomeVersion("16.3"))


@pytest.mark.usefixtures("supervisor_internet", "path_extern", "tmp_supervisor_data")
async def test_os_update_downloads_release_asset(
    coresys: CoreSys, os_update_repo: MagicMock
) -> None:
    """Test an OS update downloads the bundle from the release of that version."""
    os_update_repo.return_value = MockResponse(text=json_dumps(_release("17.0")))
    coresys.os._available = True
    coresys.os._version = AwesomeVersion("16.3")
    coresys.os._download_raucb = AsyncMock(side_effect=HassOSReleaseError("stop"))
    await coresys.core.set_state(CoreState.RUNNING)

    with pytest.raises(HassOSReleaseError, match="stop"):
        await coresys.os.update(AwesomeVersion("17.0"))

    coresys.os._download_raucb.assert_awaited_once()
    assert coresys.os._download_raucb.call_args.args[0] == _url("17.0")
