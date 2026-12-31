"""AstrBot platform adapter for QQPilot.

The HTTP server lives in the Star plugin so plugin reloads restart it with the
latest configuration. This adapter supplies the AstrBot platform identity and
event queue that the server uses to commit incoming QQPilot messages.
"""

from __future__ import annotations

import asyncio

from astrbot.api import logger
from astrbot.api.platform import (
    Platform,
    PlatformMetadata,
    register_platform_adapter,
)

from .protocol import PLATFORM

ADAPTER_DESCRIPTION = "QQPilot / QQPilotLinux-Next 连接适配器。由插件设置中的 HTTP 服务或 WebSocket 客户端接收 QQPilot 请求。"


# AstrBot's WebUI builds the platform picker from default_config_tmpl, so this
# template must be truthy even though the adapter needs no extra fields. An
# empty/default None template makes the adapter invisible in「消息平台」.
@register_platform_adapter(
    PLATFORM,
    ADAPTER_DESCRIPTION,
    default_config_tmpl={"id": PLATFORM},
    adapter_display_name="QQPilot",
    logo_path="logo.png",
    support_streaming_message=False,
)
class QQPilotPlatformAdapter(Platform):
    """Minimal AstrBot platform representing QQPilot conversations."""

    def __init__(
        self,
        platform_config: dict,
        platform_settings: dict,
        event_queue: asyncio.Queue,
    ) -> None:
        super().__init__(platform_config, event_queue)
        self.settings = platform_settings
        self._stop_event: asyncio.Event | None = None
        self.metadata = PlatformMetadata(
            name=PLATFORM,
            description=ADAPTER_DESCRIPTION,
            id=str(platform_config.get("id") or PLATFORM),
            adapter_display_name="QQPilot",
            logo_path="logo.png",
            support_streaming_message=False,
            support_proactive_message=False,
        )

    def meta(self) -> PlatformMetadata:
        """Return the platform metadata AstrBot uses for routing."""

        return self.metadata

    async def run(self) -> None:
        """Stay running while AstrBot keeps this platform enabled."""

        self._stop_event = asyncio.Event()
        try:
            await self._stop_event.wait()
        except asyncio.CancelledError:
            raise

    async def terminate(self) -> None:
        """Release a running ``run`` coroutine during platform reload."""

        if self._stop_event is not None:
            self._stop_event.set()

    async def send_by_session(self, session, message_chain) -> None:
        """Proactive delivery is not supported; QQPilot replies use HTTP."""

        logger.debug(
            "QQPilot platform does not support proactive send_by_session; "
            "drop a message for %s",
            session,
        )
        await super().send_by_session(session, message_chain)
