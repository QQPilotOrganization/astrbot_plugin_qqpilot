"""AstrBot plugin connecting QQPilot to AstrBot.

QQPilot and QQPilotLinux-Next have two integration modes and this plugin
supports both:

* HTTP mode: QQPilot posts its visible chat history as a
  ``/v1/chat/completions`` request to the server of this plugin. The new
  chat entries become an AstrBot message event and AstrBot's reply is returned
  in the ChatCompletion response.
* WebSocket mode: QQPilot is the server and pushes its chat entries to this
  plugin, which sends AstrBot's reply back with the ``SendMessage`` operation.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from pathlib import Path
from typing import Any, Optional

from aiohttp import web

from astrbot.api import AstrBotConfig, logger
from astrbot.api.star import Context, Star, StarTools

from . import platform_adapter as _platform_adapter  # noqa: F401
from .conversation_store import ConversationStore
from .helpers import HelperRunner
from .platform_event import (
    QQPilotMessageEvent,
    ReplyCollector,
    build_astrbot_message,
)
from .protocol import (
    PLATFORM,
    REPLY_SEPARATOR,
    RequestError,
    build_completion,
    build_empty_completion,
    build_stream_chunks,
    build_ws_messages,
    encode_sse,
    parse_chat_request,
    parse_new_message,
)
from .websocket_client import QQPilotWebSocketClient

PLUGIN_NAME = "astrbot_plugin_qqpilot"
PLUGIN_VERSION = "1.1.0"

_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Cache-Control": "no-store",
}


class QQPilotPlugin(Star):
    """QQPilot adapter plugin, HTTP server and WebSocket client owner."""

    def __init__(self, context: Context, config: Optional[AstrBotConfig] = None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self._app_runner: Optional[web.AppRunner] = None
        self._bound_host = ""
        self._bound_port = 0
        self._store: Optional[ConversationStore] = None
        self._helpers: Optional[HelperRunner] = None
        self._collectors: set[ReplyCollector] = set()
        self._active_conversations: set[str] = set()
        self._started = False
        self._ws_client: Optional[QQPilotWebSocketClient] = None
        self._ws_queues: dict[str, asyncio.Queue] = {}
        self._ws_tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ config

    def _section(self, name: str) -> dict[str, Any]:
        value = self.config.get(name)
        return value if isinstance(value, dict) else {}

    def _get(self, section: str, key: str, default: Any) -> Any:
        value = self._section(section).get(key, default)
        return default if value is None else value

    @property
    def _data_dir(self) -> Path:
        return StarTools.get_data_dir(getattr(self, "name", None) or PLUGIN_NAME)

    @property
    def _upload_files_enabled(self) -> bool:
        return bool(self._get("qqpilot", "use_upload_files", True))

    @property
    def _chat_name_enabled(self) -> bool:
        return bool(self._get("qqpilot", "use_get_chat_name", True))

    @property
    def _mode(self) -> str:
        """Return the configured integration mode."""

        value = str(self._get("connection", "mode", "http") or "").strip().lower()
        return "websocket" if value in ("websocket", "ws") else "http"

    # ------------------------------------------------------------------ lifecycle

    async def initialize(self) -> None:
        """Initialize storage and start the QQPilot HTTP server."""

        try:
            data_dir = self._data_dir
            data_dir.mkdir(parents=True, exist_ok=True)
            store = ConversationStore(
                data_dir / "qqpilot.sqlite3",
                overlap_threshold=float(
                    self._get("conversation", "overlap_threshold", 0.1)
                ),
                member_overlap_threshold=float(
                    self._get("conversation", "member_overlap_threshold", 0.8)
                ),
                single_user_as_private=bool(
                    self._get("conversation", "single_user_as_private", True)
                ),
            )
            store.initialize()
            self._store = store
            retention_days = int(self._get("conversation", "retention_days", 0))
            if retention_days > 0:
                removed = store.prune(retention_days)
                if removed:
                    logger.info(
                        "Pruned %s QQPilot conversations older than %s days",
                        removed,
                        retention_days,
                    )
        except Exception:
            logger.exception("Failed to initialize QQPilot conversation storage")
            return

        self._helpers = HelperRunner(
            str(self._get("qqpilot", "qqpilot_dir", "") or ""),
            timeout_sec=float(self._get("qqpilot", "helper_timeout_sec", 90)),
            logger=logger,
        )
        if self._helpers.directory:
            logger.info(
                "QQPilot helper programs: get_chat_name=%s, UploadFiles=%s "
                "(directory: %s)",
                self._helpers.get_chat_name_path or "not found",
                self._helpers.upload_files_path or "not found",
                self._helpers.directory,
            )
        else:
            logger.info(
                "QQPilot directory is not configured; using history-based "
                "conversation classification and response attachments"
            )

        await self._start_http_server()

        if self._mode == "websocket":
            await self._start_websocket_client()

    async def terminate(self) -> None:
        """Close waiting requests, stop the HTTP server, and clear storage."""

        for collector in list(self._collectors):
            collector.close()
        self._collectors.clear()
        self._active_conversations.clear()

        client = self._ws_client
        self._ws_client = None
        if client is not None:
            await client.stop()
        for task in list(self._ws_tasks):
            task.cancel()
        if self._ws_tasks:
            await asyncio.gather(*self._ws_tasks, return_exceptions=True)
        self._ws_tasks.clear()
        self._ws_queues.clear()

        runner = self._app_runner
        self._app_runner = None
        self._started = False
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception:
                logger.exception("Failed to stop the QQPilot HTTP server")
        if self._store is not None:
            self._store.close()
            self._store = None
        self._helpers = None
        self._bound_host = ""
        self._bound_port = 0

    # ------------------------------------------------------------------ HTTP server

    async def _start_http_server(self) -> None:
        max_body_mb = max(1, int(self._get("server", "max_body_mb", 32)))
        app = web.Application(client_max_size=max_body_mb * 1024 * 1024)
        app.router.add_route("*", "/{tail:.*}", self._handle_http)

        host = str(self._get("server", "host", "127.0.0.1") or "127.0.0.1").strip()
        port = int(self._get("server", "port", 7749))
        runner = web.AppRunner(app, access_log=None)
        try:
            await runner.setup()
            site = web.TCPSite(runner, host, port)
            await site.start()
        except OSError as exc:
            logger.error(
                "Failed to start the QQPilot HTTP server on %s:%s: %s. "
                "Check whether the port is already in use and change server.port.",
                host,
                port,
                exc,
            )
            try:
                await runner.cleanup()
            except Exception:
                logger.debug("Failed to clean up the HTTP runner", exc_info=True)
            return
        except Exception:
            logger.exception("Failed to start the QQPilot HTTP server")
            try:
                await runner.cleanup()
            except Exception:
                logger.debug("Failed to clean up the HTTP runner", exc_info=True)
            return

        self._app_runner = runner
        self._bound_host = host
        addresses = runner.addresses
        try:
            self._bound_port = int(addresses[0][1]) if addresses else port
        except (IndexError, TypeError, ValueError):
            self._bound_port = port
        self._started = True
        display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        logger.info(
            "QQPilot adapter is ready for AstrBot: set QQPilot's server URL to "
            "http://%s:%s/v1",
            display_host,
            self._bound_port,
        )

    async def _handle_http(self, request: web.Request) -> web.StreamResponse:
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=_CORS_HEADERS)

        path = request.path
        if request.method == "GET":
            if path == "/health":
                return self._json_response(self._health_payload())
            if path in ("/", ""):
                return web.Response(
                    text="QQPilot Adapter for AstrBot",
                    content_type="text/plain",
                    headers=_CORS_HEADERS,
                )
            if path in ("/v1/models", "/models"):
                return self._json_response(
                    {
                        "object": "list",
                        "data": [
                            {
                                "id": "qqpilot-astrbot",
                                "object": "model",
                                "created": 0,
                                "owned_by": "AstrBot",
                            }
                        ],
                    }
                )
            return self._error_response(404, f"未找到路径：{path}", "not_found_error")

        if request.method != "POST":
            return self._error_response(405, "不支持的请求方法", "method_not_allowed")

        if path not in ("/v1/chat/completions", "/chat/completions"):
            return self._error_response(404, f"未找到路径：{path}", "not_found_error")

        try:
            self._check_auth(request)
            body = await self._read_json(request)
            completion = await self.handle_completion_request(body)
        except RequestError as exc:
            logger.warning("QQPilot request rejected: %s", exc.message)
            return self._error_response(
                exc.status_code, exc.message, "invalid_request_error"
            )
        except web.HTTPRequestEntityTooLarge:
            return self._error_response(413, "请求体过大", "invalid_request_error")
        except (BrokenPipeError, ConnectionResetError) as exc:
            logger.debug("QQPilot client disconnected before the response: %s", exc)
            return web.Response(status=499, headers=_CORS_HEADERS)
        except Exception:
            logger.exception("Failed to handle a QQPilot ChatCompletion request")
            return self._error_response(500, "适配器内部错误", "server_error")

        if bool(body.get("stream", False)):
            chunks = build_stream_chunks(completion)
            return web.Response(
                body=encode_sse(chunks),
                content_type="text/event-stream",
                headers={**_CORS_HEADERS, "Connection": "close"},
            )
        return self._json_response(completion)

    def _check_auth(self, request: web.Request) -> None:
        token = str(self._get("server", "auth_token", "") or "").strip()
        if not token:
            return
        actual = request.headers.get("Authorization", "").strip()
        if not hmac.compare_digest(actual, f"Bearer {token}"):
            raise RequestError(
                401, "鉴权失败：请在 QQPilot 中填写正确的 api_key"
            )

    async def _read_json(self, request: web.Request) -> dict[str, Any]:
        try:
            text = await request.text()
        except web.HTTPRequestEntityTooLarge:
            raise
        if not text.strip():
            raise RequestError(400, "请求体为空")
        try:
            body = json.loads(text)
        except json.JSONDecodeError as exc:
            raise RequestError(400, f"请求体不是合法 JSON：{exc.msg}") from exc
        if not isinstance(body, dict):
            raise RequestError(400, "请求体必须是 JSON 对象")
        return body

    @staticmethod
    def _json_response(payload: dict[str, Any], status: int = 200) -> web.Response:
        return web.Response(
            text=json.dumps(payload, ensure_ascii=False),
            status=status,
            content_type="application/json",
            headers=_CORS_HEADERS,
        )

    @classmethod
    def _error_response(cls, status: int, message: str, error_type: str) -> web.Response:
        return cls._json_response(
            {
                "error": {
                    "message": message,
                    "type": error_type,
                    "code": status,
                }
            },
            status=status,
        )

    # ------------------------------------------------------------------ request flow

    def _find_platform(self):
        manager = getattr(self.context, "platform_manager", None)
        instances = getattr(manager, "platform_insts", None) or []
        for instance in instances:
            try:
                if instance.meta().name == PLATFORM:
                    return instance
            except Exception:
                continue
        return None

    async def handle_completion_request(self, body: dict[str, Any]) -> dict[str, Any]:
        """Process one QQPilot request and return a ChatCompletion payload."""

        if self._store is None or self._helpers is None or not self._started:
            raise RequestError(503, "QQPilot 适配器尚未就绪，请查看 AstrBot 日志")

        parsed = parse_chat_request(body)
        store = self._store

        if self._get("debug", "log_requests", False):
            logger.info(
                "Received QQPilot request: model=%s, messages=%s, stream=%s",
                parsed.model,
                len(parsed.messages),
                parsed.stream,
            )

        fingerprints = [message.fingerprint for message in parsed.messages]
        known = store.known_fingerprints_global(fingerprints)
        new_messages = [
            message for message in parsed.messages if message.fingerprint not in known
        ]

        if not new_messages:
            logger.debug(
                "QQPilot request has no new chat entries; returning an empty reply"
            )
            return build_empty_completion(parsed.model)

        platform = self._find_platform()
        if platform is None:
            raise RequestError(
                503,
                "未找到已启用的 QQPilot 平台适配器，请在 AstrBot 的「消息平台」中添加并启用 QQPilot",
            )

        chat_name: Optional[str] = None
        if self._chat_name_enabled and self._helpers.has_get_chat_name:
            chat_name = await self._helpers.get_chat_name()
            if chat_name:
                logger.debug("get_chat_name returned: %s", chat_name)
            else:
                logger.info(
                    "get_chat_name did not return a title; using history-based classification"
                )

        conversation = store.resolve(parsed.messages, chat_name=chat_name)
        conversation_id = conversation.conversation_id
        if conversation_id in self._active_conversations:
            raise RequestError(
                409,
                "该会话正在处理上一条 QQPilot 请求，请稍后重试",
            )

        self._active_conversations.add(conversation_id)
        collector = ReplyCollector()
        self._collectors.add(collector)
        unloaded = False
        try:
            message = build_astrbot_message(conversation, new_messages)
            event = QQPilotMessageEvent(
                message_str=message.message_str,
                message_obj=message,
                platform_meta=platform.meta(),
                session_id=conversation_id,
                collector=collector,
                helper_runner=self._helpers,
                upload_files_enabled=self._upload_files_enabled,
                logger=logger,
            )
            # QQPilot already decided that this chat needs an AI reply. Mark all
            # messages in the request's new batch as addressed to AstrBot so the
            # normal group wake-prefix check does not silently discard them.
            event.is_wake = True
            event.is_at_or_wake_command = True

            platform.commit_event(event)
            store.record_messages(conversation_id, new_messages)

            pieces = await collector.wait(
                float(self._get("reply", "total_timeout_sec", 120.0)),
                float(self._get("reply", "idle_timeout_sec", 15.0)),
            )
        finally:
            unloaded = collector.closed
            self._collectors.discard(collector)
            self._active_conversations.discard(conversation_id)
            collector.close()

        if not pieces:
            if unloaded:
                logger.debug(
                    "QQPilot request ended because the plugin is unloading: %s",
                    conversation_id,
                )
            else:
                logger.warning(
                    "Timed out waiting for AstrBot to reply: conversation=%s title=%s messages=%s",
                    conversation_id,
                    conversation.title,
                    len(new_messages),
                )
            return build_empty_completion(parsed.model)

        return self._build_reply(parsed.model, collector.parts())

    def _build_reply(
        self,
        model: str,
        parts: tuple[list[str], list[str], list[str], list[str]],
    ) -> dict[str, Any]:
        texts, images, audios, files = parts

        text = REPLY_SEPARATOR.join(texts)
        logger.info(
            "AstrBot reply for QQPilot: %s text characters, %s images, %s audios, %s files",
            len(text),
            len(images),
            len(audios),
            len(files),
        )
        return build_completion(
            model,
            text,
            images=images,
            audios=audios,
            files=files,
        )

    # ------------------------------------------------------------------ websocket

    async def _start_websocket_client(self) -> None:
        """Connect to QQPilot's WebSocket server in the background."""

        url = str(self._get("websocket", "url", "ws://127.0.0.1:8765") or "").strip()
        if not url:
            logger.error(
                "WebSocket mode needs websocket.url, the client was not started"
            )
            return
        api_key = str(self._get("websocket", "api_key", "") or "").strip()
        if not api_key:
            # QQPilot reads its api_key from the environment as well.
            api_key = os.environ.get("QQPILOT_LLM_API_KEY", "").strip()
        if not api_key:
            logger.info(
                "No websocket.api_key is configured; QQPilot must not require "
                "authorization for this connection to receive messages"
            )

        client = QQPilotWebSocketClient(
            url,
            on_new_message=self._enqueue_ws_push,
            logger=logger,
            reconnect_sec=float(self._get("websocket", "reconnect_sec", 5)),
            request_timeout_sec=float(
                self._get("websocket", "request_timeout_sec", 60)
            ),
            api_key=api_key,
        )
        self._ws_client = client
        await client.start()
        logger.info("QQPilot WebSocket mode is active, connecting to %s", url)

    def _enqueue_ws_push(self, payload: dict[str, Any]) -> None:
        """Queue one ``NewMessage`` push for the chat it belongs to.

        One worker per chat keeps the replies of a chat in order while
        different chats are still handled at the same time.
        """

        chat_name = str(payload.get("chatName") or "").strip()
        queue = self._ws_queues.get(chat_name)
        if queue is None:
            queue = asyncio.Queue()
            self._ws_queues[chat_name] = queue
            task = asyncio.create_task(self._ws_chat_worker(chat_name, queue))
            self._ws_tasks.add(task)
            task.add_done_callback(self._ws_tasks.discard)
        queue.put_nowait(payload)

    async def _ws_chat_worker(self, chat_name: str, queue: asyncio.Queue) -> None:
        """Handle the queued pushes of one chat one after another."""

        while True:
            payload = await queue.get()
            try:
                await self._handle_ws_push(payload)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "Failed to handle a QQPilot WebSocket push for %s", chat_name
                )

    async def _handle_ws_push(self, payload: dict[str, Any]) -> None:
        """Turn one QQPilot push into an AstrBot reply and send it back."""

        push = parse_new_message(payload)
        if not push.messages:
            return

        # QQPilot reports our own replies as well, answering them would start
        # a loop.
        incoming = [message for message in push.messages if not message.own_by_self]
        if not incoming:
            return

        store = self._store
        if store is None or self._helpers is None:
            return

        fingerprints = [message.fingerprint for message in incoming]
        known = store.known_fingerprints_global(fingerprints)
        new_messages = [
            message for message in incoming if message.fingerprint not in known
        ]
        if not new_messages:
            return

        platform = self._find_platform()
        if platform is None:
            logger.error(
                "No enabled QQPilot platform adapter was found, the WebSocket "
                "push is ignored"
            )
            return

        conversation = store.resolve(new_messages, chat_name=push.chat_name)
        logger.info(
            "QQPilot WebSocket push: chat=%s messages=%s",
            push.chat_name or conversation.title,
            len(new_messages),
        )

        collector = ReplyCollector()
        self._collectors.add(collector)
        try:
            message = build_astrbot_message(conversation, new_messages)
            event = QQPilotMessageEvent(
                message_str=message.message_str,
                message_obj=message,
                platform_meta=platform.meta(),
                session_id=conversation.conversation_id,
                collector=collector,
                helper_runner=self._helpers,
                # QQPilot leaves the conversation after reading it, so the
                # UploadFiles helper would send into the wrong chat. Files go
                # through the SendMessage reply instead.
                upload_files_enabled=False,
                logger=logger,
            )
            event.is_wake = True
            event.is_at_or_wake_command = True

            platform.commit_event(event)
            store.record_messages(conversation.conversation_id, new_messages)

            await collector.wait(
                float(self._get("reply", "total_timeout_sec", 120.0)),
                float(self._get("reply", "idle_timeout_sec", 15.0)),
            )
        finally:
            self._collectors.discard(collector)
            collector.close()

        texts, images, audios, files = collector.parts()
        messages = build_ws_messages(texts, images, audios, files)
        if not messages:
            return
        await self._send_ws_reply(push.chat_name, messages)

    async def _send_ws_reply(
        self, identifier: str, messages: list[dict[str, Any]]
    ) -> None:
        """Send the AstrBot reply back to QQPilot."""

        client = self._ws_client
        if client is None:
            logger.warning("The QQPilot WebSocket client is not running")
            return
        if not identifier:
            logger.warning("The QQPilot push carried no chat name, reply skipped")
            return
        try:
            await client.send_message(identifier, messages)
        except Exception as exc:
            logger.error("Failed to send the reply over the QQPilot WebSocket: %s", exc)
            return
        logger.info(
            "QQPilot WebSocket reply sent: chat=%s messages=%s",
            identifier,
            len(messages),
        )

    # ------------------------------------------------------------------ health

    def _health_payload(self) -> dict[str, Any]:
        platform = self._find_platform()
        platform_info: dict[str, Any] = {"available": platform is not None}
        if platform is not None:
            try:
                meta = platform.meta()
                platform_info["id"] = meta.id
                platform_info["name"] = meta.name
            except Exception:
                pass

        return {
            "status": "ok" if self._started and self._store is not None else "not_ready",
            "plugin": PLUGIN_NAME,
            "version": PLUGIN_VERSION,
            "mode": self._mode,
            "listen": {"host": self._bound_host, "port": self._bound_port},
            "platform": platform_info,
            "active_requests": len(self._collectors),
            "store": self._store.stats() if self._store is not None else {},
            "helpers": self._helpers.describe() if self._helpers is not None else {},
            "websocket": self._ws_client.status if self._ws_client is not None else {},
        }
