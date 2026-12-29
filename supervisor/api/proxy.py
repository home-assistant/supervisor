"""Utils for Home Assistant Proxy."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
import re
from typing import Any, Final

import aiohttp
from aiohttp import WSCloseCode, WSMessageTypeError, web
from aiohttp.client_ws import ClientWebSocketResponse
from aiohttp.hdrs import AUTHORIZATION, CONTENT_TYPE
from aiohttp.http_websocket import WSMsgType
from aiohttp.web_exceptions import HTTPBadGateway, HTTPForbidden, HTTPUnauthorized

from ..apps.app import App
from ..const import REQUEST_FROM, STOPPING_STATES
from ..coresys import CoreSysAttributes
from ..exceptions import APIError, HomeAssistantAPIError, HomeAssistantAuthError
from ..utils.json import json_dumps, json_loads
from ..utils.logging import AppLoggerAdapter
from .const import WEBSOCKETS
from .middleware.security import recursive_unquote
from .sockets import is_unix_socket_request
from .utils import stop_on_disconnect

_LOGGER: logging.Logger = logging.getLogger(__name__)


# Request header names keep the case the client sent
FORWARD_HEADERS = frozenset(
    name.lower()
    for name in (
        "X-Speech-Content",
        "Accept",
        "Last-Event-ID",
        "Mcp-Session-Id",
        "MCP-Protocol-Version",
        "Mcp-Method",
        "Mcp-Name",
    )
)
# Tools define the rest of the name (MCP protocol version 2026-07-28).
FORWARD_HEADER_PREFIXES = ("mcp-param-",)
HEADER_HA_ACCESS = "X-Ha-Access"

# Core's "hassio" API endpoints (loopback, hassio_auth, ...) run as the
# Supervisor user and must never be reachable by an add-on through this proxy.
# The security middleware blacklist already blocks them; this is a redundant
# guard so the proxy can't become a confused deputy if that ever regresses.
CORE_API_DENY: Final = re.compile(r"^hassio(?:/|_)")
# Command types that only Home Assistant's own frontend may use, reserved for the
# `hassio` integration in Core. Apps proxying to the Home Assistant WebSocket API
# only ever need normal HA commands (e.g. call_service, subscribe_events) and must
# never be able to reach these, since Core executes them by calling back into the
# Supervisor with its own, fully privileged token.
DENIED_WS_TYPE_PREFIXES = ("supervisor/", "hassio/")


def _forward_header(name: str) -> bool:
    """Return whether a request header is forwarded to Core."""
    name = name.lower()
    return name in FORWARD_HEADERS or name.startswith(FORWARD_HEADER_PREFIXES)


def _command_type(command: Any) -> str | None:
    """Return the type of a command, or None if it isn't a well-formed command."""
    if isinstance(command, dict) and isinstance(
        command_type := command.get("type"), str
    ):
        return command_type
    return None


def _denied_command_types(parsed: Any) -> list[str | None]:
    """Return the types of commands apps must not send, None for malformed ones.

    An empty list means the frame may be forwarded.
    """
    # Core dispatches each element of a JSON array as a separate command
    commands = parsed if isinstance(parsed, list) else [parsed]
    return [
        command_type
        for command in commands
        if (command_type := _command_type(command)) is None
        or command_type.startswith(DENIED_WS_TYPE_PREFIXES)
    ]


class APIProxy(CoreSysAttributes):
    """API Proxy for Home Assistant."""

    async def _stream_client_response(
        self,
        request: web.Request,
        client: aiohttp.ClientResponse,
        *,
        content_type: str,
        headers_to_copy: tuple[str, ...] = (),
    ) -> web.StreamResponse:
        """Stream an upstream aiohttp response to the caller.

        Used for event streams (e.g. Home Assistant /api/stream) and for SSE endpoints
        such as MCP (text/event-stream).
        """
        response = web.StreamResponse(status=client.status)
        response.content_type = content_type

        for header in headers_to_copy:
            if header in client.headers:
                response.headers[header] = client.headers[header]

        response.headers["X-Accel-Buffering"] = "no"

        async with stop_on_disconnect(request):
            try:
                await response.prepare(request)
                async for data in client.content:
                    await response.write(data)
            except aiohttp.ClientError, aiohttp.ClientPayloadError:
                # Client disconnected or upstream closed
                pass

        return response

    def _moved_off_proxy(self, app: App) -> bool:
        """Return True and log if the app declared it no longer uses the proxy."""
        if app.homeassistant_api_proxy:
            return False
        _LOGGER.warning(
            "Home Assistant API proxy access from %s denied, it sets "
            "'homeassistant_api_proxy: false'",
            app.slug,
        )
        return True

    def _socket_app(self, request: web.Request) -> App:
        """Return the app a socket request is from if it may use the API."""
        # Forbidden, not Unauthorized: the socket already proved who the caller
        # is, and no credentials it could send would change the answer
        principal = request.get(REQUEST_FROM)
        if not isinstance(principal, App):
            _LOGGER.warning("Home Assistant API access from %s denied", principal)
            raise HTTPForbidden
        if not principal.access_homeassistant_api:
            _LOGGER.warning("Not permitted API access: %s", principal.slug)
            raise HTTPForbidden
        if self._moved_off_proxy(principal):
            raise HTTPForbidden
        _LOGGER.debug("%s access from %s", request.path, principal.slug)
        return principal

    def _check_access(self, request: web.Request) -> App:
        """Return the calling app if it may use the Home Assistant API."""
        # The socket identifies the caller, a token is never read on one
        if is_unix_socket_request(request):
            return self._socket_app(request)

        if AUTHORIZATION in request.headers:
            bearer = request.headers[AUTHORIZATION]
            supervisor_token = bearer.split(" ")[-1]
        else:
            supervisor_token = request.headers.get(HEADER_HA_ACCESS, "")

        app = self.sys_apps.from_token(supervisor_token)
        if not app:
            _LOGGER.warning("Unknown Home Assistant API access!")
        elif not app.access_homeassistant_api:
            _LOGGER.warning("Not permitted API access: %s", app.slug)
        elif self._moved_off_proxy(app):
            raise HTTPForbidden
        else:
            _LOGGER.debug("%s access from %s", request.path, app.slug)
            return app

        raise HTTPUnauthorized

    @asynccontextmanager
    async def _api_client(
        self,
        request: web.Request,
        app: App,
        path: str,
        timeout: int | None = 300,
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        """Return a client request with proxy origin for Home Assistant."""
        try:
            async with self.sys_homeassistant.api.make_request(
                request.method.lower(),
                f"api/{path}",
                headers={
                    name: value
                    for name, value in request.headers.items()
                    if _forward_header(name)
                },
                content_type=request.headers.get(CONTENT_TYPE),
                data=request.content,
                timeout=timeout,
                params=request.query,
                app=app,
            ) as resp:
                yield resp
                return

        except HomeAssistantAuthError as err:
            _LOGGER.error("Authenticate error on API for request %s: %s", path, err)
        except HomeAssistantAPIError as err:
            _LOGGER.error("Error on API for request %s: %s", path, err)
        except aiohttp.ClientError as err:
            _LOGGER.error("Client error on API %s request %s", path, err)
        except TimeoutError:
            _LOGGER.error("Client timeout error on API request %s", path)

        raise HTTPBadGateway

    async def stream(self, request: web.Request):
        """Proxy HomeAssistant EventStream Requests."""
        app = self._check_access(request)
        if not await self.sys_homeassistant.api.check_api_state():
            raise HTTPBadGateway

        _LOGGER.info("Home Assistant EventStream start")
        async with self._api_client(request, app, "stream", timeout=None) as client:
            response = await self._stream_client_response(
                request,
                client,
                content_type=request.headers.get(CONTENT_TYPE, ""),
            )

            _LOGGER.info("Home Assistant EventStream close")
            return response

    async def api(self, request: web.Request):
        """Proxy Home Assistant API Requests."""
        app = self._check_access(request)

        # Forward the path exactly as the app sent it on the wire. The route's
        # match_info is percent-decoded once already, and re-encoding a decoded
        # path is lossy (e.g. %2F becomes a path separator, and a second decode
        # downstream turns hassio%5Fauth into hassio_auth). Both routes end in
        # "/api/" right before the captured path.
        path = request.url.raw_path.partition("/api/")[2]
        if CORE_API_DENY.match(recursive_unquote(path)):
            _LOGGER.warning("Blocked proxied add-on access to Core API path %s", path)
            raise HTTPForbidden

        if not await self.sys_homeassistant.api.check_api_state():
            raise HTTPBadGateway

        async with self._api_client(request, app, path) as client:
            # Check if this is a streaming response (e.g., MCP SSE endpoints)
            if client.content_type == "text/event-stream":
                return await self._stream_client_response(
                    request,
                    client,
                    content_type=client.content_type,
                    headers_to_copy=(
                        "Cache-Control",
                        "Mcp-Session-Id",
                    ),
                )

            # Non-streaming response
            data = await client.read()
            response = web.Response(
                body=data, status=client.status, content_type=client.content_type
            )
            # Copy selected headers from the upstream response
            for header in (
                "Cache-Control",
                "Mcp-Session-Id",
            ):
                if header in client.headers:
                    response.headers[header] = client.headers[header]
            return response

    async def _websocket_client(self, app: App) -> ClientWebSocketResponse:
        """Initialize a WebSocket API connection."""
        try:
            ws_client = await self.sys_homeassistant.api.connect_websocket(app)
            return ws_client.client
        except HomeAssistantAPIError as err:
            raise APIError(
                f"Error connecting to Home Assistant WebSocket: {err}",
                _LOGGER.error,
            ) from err

    async def _proxy_app_text(
        self,
        data: str,
        source: web.WebSocketResponse | ClientWebSocketResponse,
        target: web.WebSocketResponse | ClientWebSocketResponse,
        logger: AppLoggerAdapter,
    ) -> None:
        """Forward a TEXT message from an app to Core unless it must be rejected.

        Commands whose type is reserved for Home Assistant's own frontend (see
        DENIED_WS_TYPE_PREFIXES) are rejected to prevent apps from using this proxy
        to reach the Supervisor API at full privilege through Home Assistant Core.
        Anything that can't be verified as allowed is rejected as well.
        """
        try:
            parsed = json_loads(data)
        except ValueError:
            # Core closes the connection on invalid JSON too
            logger.warning("Received invalid JSON from app, closing connection")
            await target.close()
            await source.close()
            return

        if not (denied_types := _denied_command_types(parsed)):
            await target.send_str(data)
            return

        logger.warning(
            "Blocked WebSocket message with disallowed or malformed command types: %r",
            denied_types,
        )
        # Batches and other non-dict frames get a single result without an id
        await source.send_json(
            {
                "id": parsed.get("id") if isinstance(parsed, dict) else None,
                "type": "result",
                "success": False,
                "error": {"code": "unauthorized", "message": "Unauthorized"},
            },
            dumps=json_dumps,
        )

    async def _proxy_message(
        self,
        source: web.WebSocketResponse | ClientWebSocketResponse,
        target: web.WebSocketResponse | ClientWebSocketResponse,
        logger: AppLoggerAdapter,
        *,
        filter_app_commands: bool = False,
    ) -> None:
        """Proxy a message from client to server or vice versa.

        If filter_app_commands is set, TEXT messages are passed through
        _proxy_app_text to keep apps from reaching commands reserved for Home
        Assistant's own frontend.
        """
        while not source.closed and not target.closed:
            msg = await source.receive()
            match msg.type:
                case WSMsgType.TEXT if filter_app_commands:
                    await self._proxy_app_text(msg.data, source, target, logger)
                case WSMsgType.TEXT:
                    await target.send_str(msg.data)
                case WSMsgType.BINARY:
                    await target.send_bytes(msg.data)
                # CLOSING is received when the source is closed locally from another
                # task (e.g. on API stop), the other leg must be closed as well then
                case WSMsgType.CLOSE | WSMsgType.CLOSING | WSMsgType.CLOSED:
                    logger.debug(
                        "Received WebSocket message type %r from %s.",
                        msg.type,
                        "app" if type(source) is web.WebSocketResponse else "Core",
                    )
                    await target.close()
                case WSMsgType.ERROR:
                    logger.warning(
                        "Error WebSocket message received while proxying: %r", msg.data
                    )
                    await target.close(
                        code=source.close_code or WSCloseCode.INTERNAL_ERROR
                    )
                case _:
                    logger.warning(
                        "Cannot proxy WebSocket message of unsupported type: %r",
                        msg.type,
                    )
                    await source.close()
                    await target.close()

    async def websocket(self, request: web.Request):
        """Initialize a WebSocket API connection."""
        socket_app = (
            self._socket_app(request) if is_unix_socket_request(request) else None
        )
        if not await self.sys_homeassistant.api.check_api_state():
            raise HTTPBadGateway
        _LOGGER.info("Home Assistant WebSocket API request initialize")

        # Check if transport is still valid before WebSocket upgrade
        if request.transport is None:
            _LOGGER.warning("WebSocket connection lost before upgrade")
            raise web.HTTPBadRequest(reason="Connection closed")

        # init server
        server = web.WebSocketResponse(heartbeat=30)
        await server.prepare(request)
        request.config_dict[WEBSOCKETS].add(server)
        # The upgrade may complete after API stop closed the tracked websockets
        if self.sys_core.state in STOPPING_STATES:
            await server.close(code=WSCloseCode.GOING_AWAY)
            return server
        app_name = None

        # handle authentication
        try:
            await server.send_json(
                {"type": "auth_required", "ha_version": self.sys_homeassistant.version},
                dumps=json_dumps,
            )

            # Check API access, wait up to 10s just like _async_handle_auth_phase in Core
            response = await server.receive_json(timeout=10)
            app: App | None
            # Kept for protocol compatibility, the socket already identified the app
            if socket_app:
                app = socket_app
            else:
                supervisor_token = response.get("api_password") or response.get(
                    "access_token"
                )
                app = self.sys_apps.from_token(supervisor_token)

            if not app or not app.access_homeassistant_api:
                _LOGGER.warning("Unauthorized WebSocket access!")
                await server.send_json(
                    {"type": "auth_invalid", "message": "Invalid access"},
                    dumps=json_dumps,
                )
                return server
            if self._moved_off_proxy(app):
                await server.send_json(
                    {"type": "auth_invalid", "message": "Invalid access"},
                    dumps=json_dumps,
                )
                return server

            app_name = app.slug
            _LOGGER.info("WebSocket access from %s", app_name)

            await server.send_json(
                {"type": "auth_ok", "ha_version": self.sys_homeassistant.version},
                dumps=json_dumps,
            )
        except TimeoutError:
            _LOGGER.error("Timeout during authentication for WebSocket API")
            return server
        except WSMessageTypeError as err:
            # Closed on API stop while waiting for the auth message
            if self.sys_core.state in STOPPING_STATES:
                return server
            _LOGGER.error(
                "Unexpected message during authentication for WebSocket API: %s", err
            )
            return server
        except (RuntimeError, ValueError) as err:
            _LOGGER.error("Can't initialize handshake: %s", err)
            return server

        # init connection to hass
        try:
            client = await self._websocket_client(app)
        except APIError:
            return server

        logger = AppLoggerAdapter(_LOGGER, {"app_name": app_name})
        logger.info("Home Assistant WebSocket API proxy running")

        client_task = self.sys_create_background_task(
            self._proxy_message(client, server, logger)
        )
        server_task = self.sys_create_background_task(
            self._proxy_message(server, client, logger, filter_app_commands=True)
        )

        # Typically, this will return with an empty pending set. However, if one of
        # the directions has an exception, make sure to close both connections and
        # wait for the other proxy task to exit gracefully. Using this over try-except
        # handling makes it easier to wait for the other direction to complete.
        _, pending = await asyncio.wait(
            (client_task, server_task), return_when=asyncio.FIRST_EXCEPTION
        )

        if not client.closed:
            await client.close()
        if not server.closed:
            await server.close()

        if pending:
            _, pending = await asyncio.wait(
                pending, timeout=10, return_when=asyncio.ALL_COMPLETED
            )
            for task in pending:
                task.cancel()
                logger.critical("WebSocket proxy task: %s did not end gracefully", task)

        logger.info("Home Assistant WebSocket API closed")
        return server
