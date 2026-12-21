"""Util app functions."""

from collections.abc import Iterable
import hashlib
import logging
import os
from pathlib import Path
import re
import tarfile

from ..exceptions import BackupInvalidError

_LOGGER: logging.Logger = logging.getLogger(__name__)

RE_DIGITS = re.compile(r"\d+")


def create_slug(name: str, date_str: str) -> str:
    """Generate a hash from repository."""
    key = f"{date_str} - {name}".lower().encode()
    return hashlib.sha1(key).hexdigest()[:8]


def backup_tar_filter(member: tarfile.TarInfo, dest_path: str) -> tarfile.TarInfo:
    """Filter backup tar members on extraction.

    Applies tarfile.tar_filter, which keeps ownership and permissions, and
    additionally rejects hard links to a target outside of the destination.
    """
    filtered = tarfile.tar_filter(member, dest_path)
    if not member.islnk():
        return filtered

    # Depending on the Python version, data_filter checks the link target as
    # given or normalized. Normalize first so it checks what gets extracted.
    linkname = os.path.normpath(member.linkname)
    # Only called for its link target check, tar_filter has none
    tarfile.data_filter(member.replace(linkname=linkname, deep=False), dest_path)
    return filtered.replace(linkname=linkname, deep=False)


def reject_extracted_symlinks(path: Path, names: Iterable[str]) -> None:
    """Raise if an entry Supervisor reads from an extracted backup is a symlink.

    Must be run in executor.
    """
    for name in names:
        if (path / name).is_symlink():
            raise BackupInvalidError(
                f"Backup entry {name} must not be a symlink", _LOGGER.error
            )
