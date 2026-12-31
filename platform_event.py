"""AstrBot message event and asynchronous reply collector for QQPilot."""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import (
    At,
    AtAll,
    File as FileComponent,
    Image,
    Plain,
    Record,
    Video,
)
from astrbot.api.platform import (
    AstrBotMessage,
    Group,
    MessageMember,
    MessageType,
    PlatformMetadata,
)

from .conversation_store import Conversation
from .helpers import HelperRunner
from .protocol import InboundMessage, stable_user_id


@dataclass
class ReplyPiece:
    """One message sent by AstrBot while handling a QQPilot request."""

    text: str = ""
    images: list[str] = field(default_factory=list)
    audios: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)

    @property
    def has_content(self) -> bool:
        """Whether this piece carries anything QQPilot can deliver."""

        return bool(self.text or self.images or self.audios or self.files)


class ReplyCollector:
    """Collect the asynchronous replies belonging to one HTTP request."""

    def __init__(self) -> None:
        self._pieces: list[ReplyPiece] = []
        self._closed = False
        self._last_reply_at = 0.0
        self._event = asyncio.Event()

    def add(self, piece: ReplyPiece) -> None:
        """Append a reply if this request is still accepting replies."""

        if self._closed or not piece.has_content:
            return
        self._pieces.append(piece)
        self._last_reply_at = asyncio.get_running_loop().time()
        self._event.set()

    async def wait(
        self, total_timeout_sec: float, idle_timeout_sec: float
    ) -> list[ReplyPiece]:
        """Wait for replies with an overall deadline and an idle deadline."""

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(float(total_timeout_sec), 0.1)
        idle_timeout = max(float(idle_timeout_sec), 0.1)

        while not self._closed:
            now = loop.time()
            if self._pieces:
                target = min(deadline, self._last_reply_at + idle_timeout)
            else:
                target = deadline
            remaining = target - now
            if remaining <= 0:
                break
            self._event.clear()
            try:
                await asyncio.wait_for(self._event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                break
        return list(self._pieces)

    @property
    def pieces(self) -> list[ReplyPiece]:
        """Return a shallow copy of collected replies."""

        return list(self._pieces)

    def parts(self) -> tuple[list[str], list[str], list[str], list[str]]:
        """Split the collected replies into texts and attachment URLs.

        Returns:
            The text pieces, the image URLs, the audio URLs and the file URLs.
        """

        texts: list[str] = []
        images: list[str] = []
        audios: list[str] = []
        files: list[str] = []
        for piece in self._pieces:
            if piece.text:
                texts.append(piece.text)
            images.extend(piece.images)
            audios.extend(piece.audios)
            files.extend(piece.files)
        return texts, images, audios, files

    @property
    def closed(self) -> bool:
        """Whether the collector no longer accepts replies."""

        return self._closed

    def close(self) -> None:
        """Wake waiters and reject any later reply."""

        self._closed = True
        self._event.set()


def build_astrbot_message(
    conversation: Conversation, messages: Sequence[InboundMessage]
) -> AstrBotMessage:
    """Build one AstrBot message representing a batch of new chat entries."""

    if not messages:
        raise ValueError("messages 不能为空")

    last = messages[-1]
    multiple = len(messages) > 1
    abm = AstrBotMessage()
    abm.type = (
        MessageType.GROUP_MESSAGE
        if conversation.kind == "group"
        else MessageType.FRIEND_MESSAGE
    )
    abm.self_id = "qqpilot"
    abm.session_id = conversation.conversation_id
    abm.message_id = f"qqpilot-{uuid.uuid4().hex[:24]}"
    abm.sender = MessageMember(
        user_id=last.user_id or stable_user_id(last.username),
        nickname=last.display_username,
    )
    abm.raw_message = {
        "platform": "qqpilot",
        "conversation_id": conversation.conversation_id,
        "conversation_kind": conversation.kind,
        "conversation_title": conversation.title,
    }
    abm.timestamp = int(last.timestamp_seconds or time.time())
    if conversation.kind == "group":
        abm.group = Group(
            group_id=conversation.conversation_id,
            group_name=conversation.title,
        )

    chain: list[object] = []
    plain_lines: list[str] = []
    for message in messages:
        line = message.plain_text
        if multiple:
            line = f"{message.display_username}: {line}"
        if line:
            plain_lines.append(line)
            chain.append(Plain(line))
        for image_url in message.images:
            chain.append(Image(file=image_url, url=image_url))

    abm.message = chain
    abm.message_str = "\n".join(plain_lines)
    return abm


class QQPilotMessageEvent(AstrMessageEvent):
    """An AstrBot event whose outgoing messages are returned to QQPilot."""

    def __init__(
        self,
        *args,
        collector: ReplyCollector,
        helper_runner: Optional[HelperRunner] = None,
        upload_files_enabled: bool = False,
        logger=None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.collector = collector
        self.helper_runner = helper_runner
        self.upload_files_enabled = upload_files_enabled
        self.logger = logger

    async def send(self, message: MessageChain | None) -> None:
        """Convert an AstrBot message chain and deliver it to the collector."""

        if message is not None:
            try:
                piece = await self._convert_message(message)
                if piece.has_content:
                    self.collector.add(piece)
            except Exception:
                if self.logger is not None:
                    self.logger.exception("Failed to convert an AstrBot reply for QQPilot")
        await super().send(message)

    async def send_streaming(self, generator, use_fallback: bool = False) -> None:
        """Fallback for platforms that do not advertise streaming support."""

        async for message in generator:
            await self.send(message)

    async def _convert_message(self, message: MessageChain) -> ReplyPiece:
        piece = ReplyPiece()
        texts: list[str] = []
        for component in message.chain:
            if isinstance(component, Plain):
                texts.append(component.text or "")
            elif isinstance(component, Image):
                url = await _to_data_url(component, default_mime="image/png")
                if url:
                    piece.images.append(url)
            elif isinstance(component, Record):
                url = await _to_data_url(component, default_mime="audio/wav")
                if url:
                    piece.audios.append(url)
            elif isinstance(component, FileComponent):
                await self._handle_file_component(component, piece)
            elif isinstance(component, Video):
                await self._handle_file_component(component, piece)
            elif isinstance(component, (At, AtAll)):
                # Mentions are reconstructed by QQPilot's own sending code;
                # there is no reliable nickname here for a plain-text @.
                continue
        piece.text = "".join(texts).strip()
        return piece

    async def _handle_file_component(self, component, piece: ReplyPiece) -> None:
        """Try UploadFiles first, then keep the file as a response attachment."""

        local_path = ""
        url = ""
        if isinstance(component, FileComponent):
            url = component.url or ""
            try:
                local_path = await component.get_file()
            except Exception:
                local_path = ""
            if not local_path:
                local_path = _existing_path(component.file_)
        else:
            url = component.url or ""
            try:
                local_path = await component.convert_to_file_path()
            except Exception:
                local_path = ""

        if (
            self.upload_files_enabled
            and self.helper_runner is not None
            and self.helper_runner.has_upload_files
            and local_path
            and Path(local_path).is_file()
        ):
            ok, detail = await self.helper_runner.upload_files([local_path])
            if ok:
                if self.logger is not None:
                    self.logger.info(
                        "UploadFiles sent a file from an AstrBot reply: %s",
                        Path(local_path).name,
                    )
                return
            if self.logger is not None:
                self.logger.warning(
                    "UploadFiles failed; keeping the file in the ChatCompletion response: %s",
                    detail,
                )

        data_url = ""
        if local_path:
            data_url = _file_to_data_url(Path(local_path), "application/octet-stream")
        if not data_url:
            data_url = _existing_url(url)
        if data_url:
            piece.files.append(data_url)
        elif self.logger is not None:
            self.logger.warning("Skipped an empty or unresolved file attachment")


async def _to_data_url(component, *, default_mime: str) -> str:
    """Resolve an Image/Record component to a URL QQPilot can consume."""

    url = getattr(component, "url", "") or ""
    if isinstance(url, str) and url.startswith("data:"):
        return url
    try:
        local_path = await component.convert_to_file_path()
    except Exception:
        local_path = ""
    if local_path:
        data_url = _file_to_data_url(Path(local_path), default_mime)
        if data_url:
            return data_url
    return _existing_url(url or getattr(component, "file", "") or "")


def _existing_url(value: str) -> str:
    url = (value or "").strip()
    if url.startswith(("http://", "https://", "data:")):
        return url
    return ""


def _existing_path(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    candidate = Path(text)
    try:
        return str(candidate) if candidate.is_file() else ""
    except OSError:
        return ""


def _file_to_data_url(path: Path, default_mime: str) -> str:
    """Read a local file into a base64 Data URL."""

    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if not data:
        return ""
    mime = mimetypes.guess_type(path.name)[0] or default_mime
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"
