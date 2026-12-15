"""Test Core image evaluation."""

from unittest.mock import patch

import pytest

from supervisor.const import ATTR_HOMEASSISTANT, ATTR_IMAGE, CoreState
from supervisor.coresys import CoreSys
from supervisor.resolution.evaluations.home_assistant_core_custom_image import (
    EvaluateHomeAssistantCoreCustomImage,
)

IMAGES = {ATTR_HOMEASSISTANT: "ghcr.io/example/{machine}-homeassistant"}


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        (None, False),  # Unset, default image is used
        ("ghcr.io/home-assistant/qemux86-64-homeassistant", False),  # Default image
        ("myorg/qemux86-64-homeassistant", True),  # Fork on another registry
        ("ghcr.io/myorg/qemux86-64-homeassistant", True),  # Fork on same registry
    ],
)
async def test_core_image_evaluation(
    coresys: CoreSys, image: str | None, expected: bool
):
    """Test evaluation logic on Core image."""
    evaluation = EvaluateHomeAssistantCoreCustomImage(coresys)
    await coresys.core.set_state(CoreState.RUNNING)

    coresys.homeassistant.set_image(image)

    assert evaluation.reason not in coresys.resolution.unsupported
    await evaluation()
    assert (evaluation.reason in coresys.resolution.unsupported) is expected


@pytest.mark.parametrize(
    ("env", "updater_images", "expected"),
    [
        pytest.param({}, IMAGES, True, id="default"),
        pytest.param(
            {"SUPERVISOR_VERSION_URL": "https://example.org/{channel}.json"},
            IMAGES,
            False,
            id="version_url",
        ),
        pytest.param(
            {"SUPERVISOR_VERSION_URL": "https://example.org/{channel}.json"},
            {},
            False,
            id="version_url_not_fetched",
        ),
    ],
)
async def test_core_image_evaluation_version_url(
    coresys: CoreSys,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    updater_images: dict[str, str],
    expected: bool,
) -> None:
    """Test the Core image from a custom version file counts as default.

    Before the first fetch of a custom version file, no image counts as custom.
    """
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    coresys.init_update_sources()
    coresys.updater._data[ATTR_IMAGE] = updater_images  # pylint: disable=protected-access
    evaluation = EvaluateHomeAssistantCoreCustomImage(coresys)
    await coresys.core.set_state(CoreState.RUNNING)

    coresys.homeassistant.set_image("ghcr.io/example/qemux86-64-homeassistant")

    await evaluation()
    assert (evaluation.reason in coresys.resolution.unsupported) is expected


async def test_core_image_evaluation_resolves(coresys: CoreSys):
    """Test the unsupported state is removed when the image is set back."""
    evaluation = EvaluateHomeAssistantCoreCustomImage(coresys)
    await coresys.core.set_state(CoreState.RUNNING)

    coresys.homeassistant.set_image("myorg/qemux86-64-homeassistant")
    await evaluation()
    assert evaluation.reason in coresys.resolution.unsupported

    coresys.homeassistant.set_image(None)
    await evaluation()
    assert evaluation.reason not in coresys.resolution.unsupported


async def test_did_run(coresys: CoreSys):
    """Test that the evaluation ran as expected."""
    evaluation = EvaluateHomeAssistantCoreCustomImage(coresys)
    should_run = evaluation.states
    should_not_run = [state for state in CoreState if state not in should_run]
    assert len(should_run) != 0
    assert len(should_not_run) != 0

    with patch(
        "supervisor.resolution.evaluations.home_assistant_core_custom_image.EvaluateHomeAssistantCoreCustomImage.evaluate",
        return_value=None,
    ) as evaluate:
        for state in should_run:
            await coresys.core.set_state(state)
            await evaluation()
            evaluate.assert_called_once()
            evaluate.reset_mock()

        for state in should_not_run:
            await coresys.core.set_state(state)
            await evaluation()
            evaluate.assert_not_called()
            evaluate.reset_mock()
