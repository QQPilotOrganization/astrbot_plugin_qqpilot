"""WebSocket client for QQPilot's WebSocket mode.

QQPilot is the *server* in this mode: it listens on ``ws://127.0.0.1:8765`` and
pushes a ``NewMessage`` frame whenever it reads an unread conversation. Replies
travel back with the ``SendMessage`` operation.

The protocol is documented in ``documentation/websocketAPI.md`` (QQPilot) and
``docs/WEBSOCKET_API.md`` (QQPilotLinux-Next).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable, Optional, Sequence

import aiohttp

# The operation QQPilot uses when it pushes new chat entries.
NEW_MESSAGE_OPERATION = "NewMessage"


class WebSocketError(RuntimeError):
    """A WebSocket request that could not be completed."""


class QQPilotWebSocketClient:
    """Keep one connection to QQPilot's WebSocket server alive.

    Args:
        url: The WebSocket URL of QQPilot, for example
            ``ws://127.0.0.1:8765``.
        on_new_message: Callback invoked with every ``NewMessage`` payload.
            It must not block, the reader loop delivers the frames.
        logger: Logger for connection problems.
        reconnect_sec: Delay between two connection attempts.
        request_timeout_sec: How long a request waits for its answer.
    """

    def __init__(
        self,
        url: str,
        *,
        on_new_message: Callable[[dict[str, Any]], None],
        logger: Optional[logging.Logger] = None,
        reconnect_sec: float = 5.0,
        request_timeout_sec: float = 60.0,
    ) -> None:
        self.url = url
        self._on_new_message = on_new_message
        self._logger = logger or logging.getLogger(__name__)
        self._reconnect_sec = max(float(reconnect_sec), 1.0)
        self._request_timeout_sec = max(float(request_timeout_sec), 1.0)
        self._responses: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._request_lock = asyncio.Lock()
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self._connected = False
        self._last_error = ""
        self._push_count = 0
        self._reply_count = 0

    # ------------------------------------------------------------------ state

    @property
    def connected(self) -> bool:
        """Whether the client currently holds a live connection."""

        return self._connected

    @property
    def status(self) -> dict[str, Any]:
        """Return non-secret connection status for the health endpoint."""

        return {
            "url": self.url,
            "connected": self._connected,
            "last_error": self._last_error,
            "pushes": self._push_count,
            "replies": self._reply_count,
        }

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Open the connection in the background and keep reconnecting."""

        self._stopping = False
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Close the connection and stop reconnecting."""

        self._stopping = True
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        ws = self._ws
        self._ws = None
        self._connected = False
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                self._logger.debug(
                    "Failed to close the QQPilot WebSocket", exc_info=True
                )

    async def _run(self) -> None:
        """Reconnect to QQPilot until the client is stopped."""

        while not self._stopping:
            try:
                await self._connect()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                self._logger.warning(
                    "Failed to connect to the QQPilot WebSocket at %s: %s",
                    self.url,
                    exc,
                )
            if self._stopping:
                break
            await asyncio.sleep(self._reconnect_sec)

    async def _connect(self) -> None:
        """Hold one connection open until it drops."""

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                # Base64 images easily exceed the default 4 MiB frame limit.
                async with session.ws_connect(
                    self.url, heartbeat=20.0, max_msg_size=0
                ) as ws:
                    self._ws = ws
                    self._connected = True
                    self._last_error = ""
                    self._logger.info(
                        "Connected to the QQPilot WebSocket at %s", self.url
                    )
                    async for message in ws:
                        self._handle_message(message)
        finally:
            self._connected = False
            self._ws = None
            if not self._stopping:
                self._logger.info(
                    "The QQPilot WebSocket connection ended, retrying in %.0fs",
                    self._reconnect_sec,
                )

    def _handle_message(self, message: aiohttp.WSMessage) -> None:
        """Route one frame: pushes go to the callback, answers to the queue."""

        if message.type != aiohttp.WSMsgType.TEXT:
            return
        try:
            payload = json.loads(message.data)
        except (TypeError, ValueError):
            self._logger.warning("QQPilot sent a WebSocket frame that is not JSON")
            return
        if not isinstance(payload, dict):
            return

        if str(payload.get("operation") or "") == NEW_MESSAGE_OPERATION:
            self._push_count += 1
            try:
                self._on_new_message(payload)
            except Exception:
                self._logger.exception("Failed to handle a QQPilot WebSocket push")
            return
        self._responses.put_nowait(payload)

    # ------------------------------------------------------------------ requests

    async def send_message(
        self, identifier: str, messages: Sequence[dict[str, Any]]
    ) -> dict[str, Any]:
        """Send one reply to a chat and wait for QQPilot's confirmation.

        Args:
            identifier: The chat name as it appears in the session list.
            messages: The messages of the request, built by
                :func:`protocol.build_ws_messages`.

        Returns:
            The answer of QQPilot.

        Raises:
            WebSocketError: The connection is down, the answer timed out, or
                QQPilot refused the request.
        """

        payload = {
            "operation": "SendMessage",
            "identifier": identifier,
            "messages": [dict(message) for message in messages],
        }
        async with self._request_lock:
            ws = self._ws
            if ws is None or ws.closed:
                raise WebSocketError("The QQPilot WebSocket is not connected")
            await ws.send_str(json.dumps(payload, ensure_ascii=False))
            try:
                response = await asyncio.wait_for(
                    self._responses.get(), timeout=self._request_timeout_sec
                )
            except asyncio.TimeoutError as exc:
                raise WebSocketError(
                    "Timed out while waiting for the QQPilot WebSocket answer"
                ) from exc

        self._reply_count += 1
        if response.get("ok") is False:
            raise WebSocketError(
                str(response.get("why") or "QQPilot rejected the request")
            )
        return response
