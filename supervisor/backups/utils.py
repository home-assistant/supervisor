"""Util app functions."""

from collections.abc import Iterable
import hashlib
import logging
from pathlib import Path
import re

from ..exceptions import BackupInvalidError

_LOGGER: logging.Logger = logging.getLogger(__name__)

RE_DIGITS = re.compile(r"\d+")


def create_slug(name: str, date_str: str) -> str:
    """Generate a hash from repository."""
    key = f"{date_str} - {name}".lower().encode()
    return hashlib.sha1(key).hexdigest()[:8]


def reject_unexpected_entries(
    path: Path, *, files: Iterable[str] = (), folders: Iterable[str] = ()
) -> None:
    """Raise if an entry Supervisor reads from an extracted backup has the wrong type.

    Entries may be missing, but must not be a symlink or a special file. Must
    be run in executor.
    """
    for names, kind, is_kind in (
        (files, "file", Path.is_file),
        (folders, "folder", Path.is_dir),
    ):
        for name in names:
            entry = path / name
            if entry.exists(follow_symlinks=False) and not is_kind(
                entry, follow_symlinks=False
            ):
                raise BackupInvalidError(
                    f"Backup entry {name} must be a regular {kind}", _LOGGER.error
                )
