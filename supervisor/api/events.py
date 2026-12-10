"""Supervisor event stream API."""

import asyncio
from typing import Any

from aiohttp import WSCloseCode, web

from ..const import STOPPING_STATES, BusEvent
from ..coresys import CoreSysAttributes
from ..utils.json import json_dumps
from .const import WEBSOCKETS
from .utils import require_home_assistant


class APIEvents(CoreSysAttributes):
    """Handle the Supervisor event stream."""

    @require_home_assistant
    async def events(self, request: web.Request) -> web.WebSocketResponse:
        """Send Supervisor events to the client until it disconnects."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def enqueue(message: dict[str, Any]) -> None:
            queue.put_nowait(message)

        # Listen before the upgrade completes, so a client that fetches the
        # current state once connected misses no change
        listener = self.sys_bus.register_event(BusEvent.SUPERVISOR_EVENT, enqueue)
        sender: asyncio.Task | None = None
        try:
            server = web.WebSocketResponse(heartbeat=30)
            await server.prepare(request)
            request.config_dict[WEBSOCKETS].add(server)
            # The upgrade may complete after API stop closed the tracked websockets
            if self.sys_core.state in STOPPING_STATES:
                await server.close(code=WSCloseCode.GOING_AWAY)
                return server

            sender = self.sys_create_task(self._send_events(server, queue))
            # The client only listens, reading handles its pings and close
            async for _ in server:
                pass
        finally:
            self.sys_bus.remove_listener(listener)
            if sender:
                sender.cancel()
        return server

    async def _send_events(
        self, server: web.WebSocketResponse, queue: asyncio.Queue[dict[str, Any]]
    ) -> None:
        """Send queued events to the client."""
        while True:
            message = await queue.get()
            try:
                await server.send_json(message, dumps=json_dumps)
            except ConnectionError:
                return
