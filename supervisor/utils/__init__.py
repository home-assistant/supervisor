"""Tools file for Supervisor."""

import asyncio
import errno
from functools import lru_cache
from ipaddress import IPv4Address
import logging
import os
from pathlib import Path
import re
import socket
import string
import subprocess
from tempfile import TemporaryDirectory

from awesomeversion import AwesomeVersion

_LOGGER: logging.Logger = logging.getLogger(__name__)

RE_STRING: re.Pattern = re.compile(r"\x1b(\[.*?[@-~]|\].*?(\x07|\x1b\\))")


def has_only_field(template: str, field: str) -> bool:
    """Return True if the field is the only replacement field in a format string.

    The field must have no index, attribute, conversion or format spec.
    """
    try:
        return all(
            name is None or (name == field and not spec and conversion is None)
            for _, name, spec, conversion in string.Formatter().parse(template)
        )
    except ValueError:
        return False


def remove_colors(log: str) -> str:
    """Remove color characters from log."""
    return RE_STRING.sub("", log)


def process_lock(method):
    """Wrap function with only run once."""

    async def wrap_api(api, *args, **kwargs):
        """Return api wrapper."""
        if api.lock.locked():
            _LOGGER.error(
                "Can't execute %s while a task is in progress", method.__name__
            )
            return False

        async with api.lock:
            return await method(api, *args, **kwargs)

    return wrap_api


async def check_port(address: IPv4Address, port: int) -> bool:
    """Check if port is mapped."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        async with asyncio.timeout(0.5):
            await asyncio.get_running_loop().sock_connect(sock, (str(address), port))
    except OSError, TimeoutError:
        return False
    finally:
        if sock is not None:
            sock.close()
    return True


def check_exception_chain(
    err: BaseException,
    object_type: type[BaseException] | tuple[type[BaseException], ...],
) -> bool:
    """Check if exception chain contains the target type.

    Walks the __cause__ chain, which Python sets when code explicitly chains
    exceptions via `raise B() from a`. Our codebase consistently uses that
    pattern for re-raises, so __cause__ reliably reflects the "caused by"
    relationship we want to match. __context__ is not used because it can
    include unrelated in-flight exceptions from surrounding except blocks.

    Not fully recursive because we mostly only need access to the latest.
    """
    if isinstance(err, object_type):
        return True

    if err.__cause__ is None:
        return False

    return check_exception_chain(err.__cause__, object_type)


def get_message_from_exception_chain(err: BaseException) -> str:
    """Get the first message from the exception chain."""
    if str(err):
        return str(err)

    if not err.__context__:
        return ""

    return get_message_from_exception_chain(err.__context__)


def remove_folder(
    folder: Path,
    content_only: bool = False,
) -> None:
    """Remove folder and reset privileged.

    Is needed to avoid issue with:
        - CAP_DAC_OVERRIDE
        - CAP_DAC_READ_SEARCH
    Must be run in executor.
    """
    find_args = []
    if content_only:
        find_args.extend(["-mindepth", "1"])
    try:
        subprocess.run(
            ["/usr/bin/find", str(folder), "-xdev", *find_args, "-delete"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=clean_env(),
            text=True,
            check=True,
        )
    except OSError as err:
        _LOGGER.exception("Can't remove folder %s: %s", folder, err)
    except subprocess.CalledProcessError as procerr:
        _LOGGER.critical("Can't remove folder %s: %s", folder, procerr.stderr.strip())


def remove_folder_with_excludes(
    folder: Path,
    excludes: list[str],
    tmp_dir: Path | None = None,
) -> None:
    """Remove folder with excludes.

    Must be run in executor.
    """
    with TemporaryDirectory(dir=tmp_dir) as temp_path_str:
        temp_path = Path(temp_path_str)
        moved_files: list[Path] = []
        for item in folder.iterdir():
            if any(item.match(exclude) for exclude in excludes):
                moved_files.append(item.rename(temp_path / item.name))

        remove_folder(folder, content_only=True)
        for item in moved_files:
            item.rename(folder / item.name)


def get_latest_mtime(directory: Path) -> tuple[float, Path]:
    """Get the last modification time of directories and files in a directory.

    Must be run in an executor. The root directory is included too, this means
    that often the root directory is returned as the last modified file if a
    new file is created in it.
    """
    latest_mtime = directory.stat().st_mtime
    latest_path = directory
    for path in directory.rglob("*"):
        try:
            mtime = path.stat().st_mtime
            if mtime > latest_mtime:
                latest_mtime = mtime
                latest_path = path
        except OSError as err:
            if err.errno in (errno.ENOENT, errno.ELOOP):
                _LOGGER.debug("Could not stat %s, skipping", path)
                continue
            raise
    return latest_mtime, latest_path


def clean_env() -> dict[str, str]:
    """Return a clean env from system."""
    new_env = {}
    for key in ("HOME", "PATH", "PWD", "CWD", "SHLVL"):
        if value := os.environ.get(key):
            new_env[key] = value
    return new_env


@lru_cache
def version_is_new_enough(
    version: AwesomeVersion, want_version: AwesomeVersion
) -> bool:
    """Return True if the given version is new enough."""
    return version >= want_version


def directory_missing_or_empty(path: Path) -> bool:
    """Return true if path is not a directory or is empty.

    Must be run in executor.
    """
    if not path.is_dir():
        return True

    # Efficiently check if directory is empty
    return next(os.scandir(path), None) is None
