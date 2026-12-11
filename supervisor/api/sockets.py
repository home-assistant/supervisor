"""Unix sockets the Supervisor API listens on."""

import asyncio
import logging
import os
from pathlib import Path, PurePath

from aiohttp import web

from ..coresys import CoreSys, CoreSysAttributes
from ..exceptions import (
    APISocketAlreadyRegisteredError,
    APISocketListenError,
    APISocketPrepareError,
)
from ..utils.sockets import prepare_socket_dir

_LOGGER: logging.Logger = logging.getLogger(__name__)


def _socket_path(request: web.BaseRequest) -> str | None:
    """Return the path of the Unix socket a request arrived on."""
    if request.transport is None:
        return None
    # A Unix listener reports its bound path, a TCP listener a host/port tuple
    sockname = request.transport.get_extra_info("sockname")
    return sockname if isinstance(sockname, str) else None


def is_unix_socket_request(request: web.BaseRequest) -> bool:
    """Return True if the request arrived on a Unix socket."""
    return _socket_path(request) is not None


class SocketRegistry(CoreSysAttributes):
    """Unix sockets the API listens on, each identifying one principal."""

    def __init__(self, coresys: CoreSys, runner: web.BaseRunner) -> None:
        """Initialize the socket registry."""
        self.coresys: CoreSys = coresys
        self._runner: web.BaseRunner = runner
        # Not a job lock: stop_all() has to run while Supervisor is stopping
        self._lock: asyncio.Lock = asyncio.Lock()
        self._sites: dict[str, web.UnixSite] = {}
        self._principals: dict[str, CoreSysAttributes] = {}

    @property
    def paths(self) -> list[str]:
        """Return paths of all registered sockets."""
        return list(self._sites)

    async def register(
        self,
        principal: CoreSysAttributes,
        path: Path,
        runner: web.BaseRunner | None = None,
    ) -> None:
        """Listen on a Unix socket and identify every request on it as principal."""
        key = path.as_posix()
        async with self._lock:
            if key in self._sites:
                raise APISocketAlreadyRegisteredError(path=key)

            try:
                await self.sys_run_in_executor(prepare_socket_dir, path)
            except OSError as err:
                _LOGGER.error("Can't prepare path for API socket %s: %s", key, err)
                raise APISocketPrepareError(path=key) from err

            site = web.UnixSite(runner or self._runner, key)
            try:
                # Connections inherit the listener's context, so start it in a
                # new task to keep requests from running as children of a job
                # the caller is in
                await self.sys_create_task(site.start())
                # Mounts decide who can reach it, keep the mode strict like Core's
                await self.sys_run_in_executor(os.chmod, key, 0o600)
            except OSError as err:
                # The runner keeps a site whose start failed, drop it so a retry is clean
                await site.stop()
                _LOGGER.error("Can't listen on API socket %s: %s", key, err)
                raise APISocketListenError(path=key) from err

            self._sites[key] = site
            self._principals[key] = principal

    async def unregister(self, path: PurePath) -> None:
        """Stop listening on a Unix socket and remove its file."""
        async with self._lock:
            await self._unregister(path.as_posix())

    async def _unregister(self, key: str) -> None:
        """Stop listening on a Unix socket, the caller holds the lock."""
        # Drop the principal first so lingering connections are rejected
        self._principals.pop(key, None)
        if site := self._sites.pop(key, None):
            await site.stop()

    def principal_for(self, request: web.BaseRequest) -> CoreSysAttributes | None:
        """Return the principal of the socket a request arrived on.

        None for a request on the TCP site or on a socket no longer registered.
        """
        if (path := _socket_path(request)) is None:
            return None
        return self._principals.get(path)

    async def stop_all(self) -> None:
        """Stop listening on all registered sockets."""
        async with self._lock:
            for key in self.paths:
                await self._unregister(key)
