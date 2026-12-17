"""Evaluation class for custom update sources."""

from ...const import CoreState
from ...coresys import CoreSys
from ..const import UnsupportedReason
from .base import EvaluateBase


def setup(coresys: CoreSys) -> EvaluateBase:
    """Initialize evaluation-setup function."""
    return EvaluateCustomUpdateSource(coresys)


class EvaluateCustomUpdateSource(EvaluateBase):
    """Evaluate if updates come from a source other than Home Assistant."""

    @property
    def reason(self) -> UnsupportedReason:
        """Return a UnsupportedReason enum."""
        return UnsupportedReason.CUSTOM_UPDATE_SOURCE

    @property
    def on_failure(self) -> str:
        """Return a string that is printed when self.evaluate is True."""
        return "Updates are fetched from a custom source"

    @property
    def states(self) -> list[CoreState]:
        """Return a list of valid states when this evaluation can run."""
        return [CoreState.INITIALIZE]

    async def evaluate(self) -> bool:
        """Run evaluation."""
        return bool(self.sys_version_url or self.sys_os_update_repo)
