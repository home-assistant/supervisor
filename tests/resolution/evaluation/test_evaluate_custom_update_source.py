"""Test custom update source evaluation."""

from unittest.mock import patch

import pytest

from supervisor.const import CoreState
from supervisor.coresys import CoreSys
from supervisor.resolution.evaluations.custom_update_source import (
    EvaluateCustomUpdateSource,
)


@pytest.mark.parametrize(
    ("env", "unsupported"),
    [
        pytest.param({}, False, id="none"),
        pytest.param(
            {"SUPERVISOR_VERSION_URL": "https://example.org/{channel}.json"},
            True,
            id="version_url",
        ),
        pytest.param(
            {"SUPERVISOR_OS_UPDATE_REPO": "example/haos"}, True, id="os_update_repo"
        ),
        pytest.param(
            {
                "SUPERVISOR_VERSION_URL": "https://example.org/{channel}.json",
                "SUPERVISOR_OS_UPDATE_REPO": "example/haos",
            },
            False,
            id="both",
        ),
    ],
)
async def test_evaluation(
    coresys: CoreSys,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    unsupported: bool,
) -> None:
    """Test evaluation."""
    custom_update_source = EvaluateCustomUpdateSource(coresys)
    await coresys.core.set_state(CoreState.INITIALIZE)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    coresys.init_update_sources()

    await custom_update_source()

    assert (custom_update_source.reason in coresys.resolution.unsupported) is (
        unsupported
    )


async def test_did_run(coresys: CoreSys) -> None:
    """Test that the evaluation ran as expected."""
    custom_update_source = EvaluateCustomUpdateSource(coresys)
    should_run = custom_update_source.states
    should_not_run = [state for state in CoreState if state not in should_run]
    assert len(should_run) != 0
    assert len(should_not_run) != 0

    with patch(
        "supervisor.resolution.evaluations.custom_update_source.EvaluateCustomUpdateSource.evaluate",
        return_value=None,
    ) as evaluate:
        for state in should_run:
            await coresys.core.set_state(state)
            await custom_update_source()
            evaluate.assert_called_once()
            evaluate.reset_mock()

        for state in should_not_run:
            await coresys.core.set_state(state)
            await custom_update_source()
            evaluate.assert_not_called()
            evaluate.reset_mock()
