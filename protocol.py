"""Pure data handling for the QQPilot wire protocols.

QQPilot has two integration modes:

* HTTP mode posts the visible chat window to the configured OpenAI-compatible
  endpoint. Each chat line is encoded as ``[time] ... [username] ... [content]``
  text, and images are attached as OpenAI ``image_url`` content parts.
* WebSocket mode makes QQPilot the server. It pushes ``NewMessage`` frames
  that carry structured chat entries and accepts ``SendMessage`` requests.

This module has no AstrBot dependency so it can be unit tested directly.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Sequence

PLATFORM = "qqpilot"
REPLY_SEPARATOR = "[[NEXT]]"

# QQPilot's ChatContent.to_string() inserts newlines between tags, so arbitrary
# whitespace is allowed around the square-bracket labels.
_MESSAGE_PATTERN = re.compile(
    r"\[\s*time\s*\]\s*(?P<time>.*?)\s*"
    r"\[\s*username\s*\]\s*(?P<username>.*?)\s*"
    r"\[\s*content\s*\]\s*(?P<content>.*?)"
    r"(?=\s*\[\s*time\s*\]|$)",
    re.DOTALL | re.IGNORECASE,
)

TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%m-%d %H:%M:%S",
    "%m-%d %H:%M",
    "%m月-%d日 %H:%M:%S",
    "%m月%d日 %H:%M:%S",
    "%m月-%d日 %H:%M",
    "%m月%d日 %H:%M",
    "%H:%M:%S",
    "%H:%M",
)


class RequestError(ValueError):
    """A request error that can be mapped directly to an HTTP response."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass
class InboundMessage:
    """One chat entry parsed from a QQPilot request."""

    timestamp_text: str
    username: str
    content: str
    timestamp_seconds: float
    images: list[str] = field(default_factory=list)
    fingerprint: str = ""
    user_id: str = ""
    own_by_self: bool = False

    @property
    def display_username(self) -> str:
        """Return the name shown to AstrBot."""

        return self.username.strip() or "未知用户"

    @property
    def plain_text(self) -> str:
        """Return text suitable for AstrBot, with an image placeholder."""
        try:
            text = self.content.strip()
            if text:
                return text
            if self.images:
                return "[图片]"
            return ""
        except:
            return str(self.content)


@dataclass
class ParsedChatRequest:
    """The parsed form of one QQPilot ChatCompletion request."""

    model: str
    stream: bool
    messages: list[InboundMessage]


def stable_user_id(username: str) -> str:
    """Build a stable AstrBot user ID from a QQPilot nickname."""

    normalized = (username or "").strip().casefold()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"qqpilot_user_{digest}"


def message_fingerprint(
    timestamp_text: str,
    username: str,
    content: str,
    images: Sequence[str] = (),
) -> str:
    """Build a stable fingerprint used to suppress replayed chat history."""

    raw = "\x1f".join(
        [
            (timestamp_text or "").strip(),
            (username or "").strip(),
            (content or "").strip(),
            *images,
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_timestamp(timestamp_text: str, *, now: Optional[datetime] = None) -> float:
    """Parse one of QQPilot's timestamp formats into Unix seconds.

    An unparseable timestamp falls back to the current time so a malformed
    clock value does not make the whole chat entry disappear.
    """

    text = (timestamp_text or "").strip()
    if not text:
        return time.time()

    current = now or datetime.now()
    normalized = (
        text.replace("年", "-").replace("月", "-").replace("日", " ").strip()
    )
    normalized = re.sub(r"\s+", " ", normalized)

    for candidate in (normalized, normalized.replace("Z", "+00:00")):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed.year == 1900:
            parsed = parsed.replace(year=current.year)
        return parsed.timestamp()

    for fmt in TIME_FORMATS:
        try:
            if fmt in ("%H:%M:%S", "%H:%M"):
                parsed = datetime.strptime(
                    f"{current:%Y-%m-%d} {normalized}", f"%Y-%m-%d {fmt}"
                )
            elif "%Y" not in fmt:
                parsed = datetime.strptime(
                    f"{current.year}-{normalized}", f"%Y-{fmt}"
                )
            else:
                parsed = datetime.strptime(normalized, fmt)
        except ValueError:
            continue
        return parsed.timestamp()

    return time.time()


def parse_message_entries(
    text: str, *, now: Optional[datetime] = None
) -> list[tuple[str, str, str, float]]:
    """Extract all ``[time] [username] [content]`` entries from text."""

    if not text:
        return []

    entries: list[tuple[str, str, str, float]] = []
    for match in _MESSAGE_PATTERN.finditer(text):
        timestamp_text = match.group("time").strip()
        username = match.group("username").strip()
        content = match.group("content").strip()
        if not username:
            # AstrBot requires a sender; drop entries that have no username.
            continue
        entries.append(
            (
                timestamp_text,
                username,
                content,
                parse_timestamp(timestamp_text, now=now),
            )
        )
    return entries


def _extract_content_parts(content: Any) -> tuple[list[str], list[str]]:
    """Split an OpenAI content field into text parts and image URLs."""

    if isinstance(content, str):
        return [content], []

    texts: list[str] = []
    images: list[str] = []
    if not isinstance(content, list):
        return texts, images

    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = str(part.get("type") or "").strip().lower()
        if part_type == "text":
            value = part.get("text")
            if value is None:
                value = part.get("content")
            if value is not None:
                texts.append(str(value))
            continue
        if part_type != "image_url":
            continue
        image_url = part.get("image_url")
        if isinstance(image_url, dict):
            url = str(image_url.get("url") or "").strip()
        else:
            url = str(image_url or "").strip()
        if url:
            images.append(url)
    return texts, images


def parse_chat_request(
    body: dict[str, Any], *, now: Optional[datetime] = None
) -> ParsedChatRequest:
    """Parse a QQPilot ``/v1/chat/completions`` request body."""

    if not isinstance(body, dict):
        raise RequestError(400, "请求体必须是 JSON 对象")
    model = str(body.get("model") or "").strip()
    if not model:
        raise RequestError(400, "缺少 model 字段")
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise RequestError(400, "缺少非空的 messages 字段")

    messages: list[InboundMessage] = []
    seen: set[str] = set()

    for raw_message in raw_messages:
        if (
            not isinstance(raw_message, dict)
            or str(raw_message.get("role") or "").strip() != "user"
        ):
            continue
        texts, images = _extract_content_parts(raw_message.get("content"))

        records: list[InboundMessage] = []
        for text in texts:
            for timestamp_text, username, content, timestamp_seconds in (
                parse_message_entries(text, now=now)
            ):
                record = InboundMessage(
                    timestamp_text=timestamp_text,
                    username=username,
                    content=content,
                    timestamp_seconds=timestamp_seconds,
                    images=list(images),
                )
                # Images belong to the last chat entry in this content part.
                if records:
                    records[-1].images = []
                records.append(record)

        for record in records:
            fingerprint = message_fingerprint(
                record.timestamp_text,
                record.username,
                record.content,
                record.images,
            )
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            record.fingerprint = fingerprint
            record.user_id = stable_user_id(record.username)
            messages.append(record)

    if not messages:
        incoming_messages2: list[InboundMessage] =[]
        for raw_msg in raw_messages:
            incoming_messages2.append(InboundMessage(str(time.time()),username="",content=str(raw_msg) ,timestamp_seconds=time.time() )  )
        return ParsedChatRequest(
                model=model,
                stream=bool(body.get("stream", False)),
                messages=incoming_messages2,
        )
        # raise RequestError(
        #     400,
        #     "messages 中没有可识别的 [time] [username] [content] 聊天记录",
        # )

    return ParsedChatRequest(
        model=model,
        stream=bool(body.get("stream", False)),
        messages=messages,
    )


@dataclass
class NewMessagePush:
    """One ``NewMessage`` push received from QQPilot's WebSocket server."""

    chat_name: str
    messages: list[InboundMessage]


def _string_list(payload: dict[str, Any], key: str) -> list[str]:
    """Read one list of strings from a WebSocket payload."""

    value = payload.get(key)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item.strip()]


def _sniff_image_mime(prefix: bytes) -> str:
    """Guess the MIME type of an image from its first bytes."""

    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if prefix.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if prefix.startswith(b"GIF8"):
        return "image/gif"
    if prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP":
        return "image/webp"
    if prefix.startswith(b"BM"):
        return "image/bmp"
    return "image/png"


def base64_to_data_url(data: str) -> str:
    """Turn one base64 image into a data URL that AstrBot can consume.

    QQPilot sends images as bare base64 in WebSocket mode. A data URL also
    carries the MIME type, which is recovered from the magic bytes.

    Args:
        data: The image as base64 or already as a data URL.

    Returns:
        The data URL, or an empty string when the input is unusable.
    """

    text = (data or "").strip()
    if not text:
        return ""
    if text.startswith("data:"):
        return text

    cleaned = "".join(text.split())
    head = cleaned[:16]
    try:
        prefix = base64.b64decode(head + "=" * (-len(head) % 4))
    except (binascii.Error, ValueError):
        return ""
    return f"data:{_sniff_image_mime(prefix)};base64,{cleaned}"


def parse_new_message(payload: dict[str, Any]) -> NewMessagePush:
    """Parse one ``NewMessage`` push from QQPilot's WebSocket server.

    QQPilot does not deduplicate, the same chat entry can show up in several
    consecutive pushes. The fingerprint of every entry stays stable so the
    caller can suppress the repeats.

    Args:
        payload: The decoded frame.

    Returns:
        The chat name and the parsed chat entries.

    Raises:
        RequestError: The frame is not a JSON object.
    """

    if not isinstance(payload, dict):
        raise RequestError(400, "WebSocket 推送必须是 JSON 对象")

    chat_name = str(payload.get("chatName") or "").strip()
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list):
        raw_messages = []

    messages: list[InboundMessage] = []
    seen: set[str] = set()
    for raw in raw_messages:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        real_name = str(raw.get("realName") or "").strip()
        username = name or real_name
        if not username:
            continue
        content = str(raw.get("content") or "")
        timestamp_text = str(raw.get("time") or "").strip()
        images: list[str] = []
        for item in _string_list(raw, "image") + _string_list(raw, "images"):
            url = base64_to_data_url(item)
            if url:
                images.append(url)

        fingerprint = message_fingerprint(timestamp_text, username, content, images)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        messages.append(
            InboundMessage(
                timestamp_text=timestamp_text,
                username=username,
                content=content,
                timestamp_seconds=parse_timestamp(timestamp_text),
                images=images,
                fingerprint=fingerprint,
                user_id=stable_user_id(real_name or username),
                own_by_self=bool(raw.get("ownByMySelf")),
            )
        )

    return NewMessagePush(chat_name=chat_name, messages=messages)


def build_ws_request(
    operation: str,
    api_key: str = "",
    **fields: Any,
) -> dict[str, Any]:
    """Build one WebSocket request payload.

    QQPilot checks the ``authorization`` field of every request against its
    ``api_key``. The field is left out when no key is configured, which keeps
    the client usable with servers that do not require one.

    Args:
        operation: The operation of the request.
        api_key: QQPilot's ``api_key``, empty when the server needs none.
        **fields: The remaining fields of the request.

    Returns:
        The request payload.
    """

    payload: dict[str, Any] = {"operation": operation}
    payload.update(fields)
    key = (api_key or "").strip()
    if key:
        payload["authorization"] = key
    return payload


def build_ws_messages(
    texts: Sequence[str],
    images: Sequence[str] = (),
    audios: Sequence[str] = (),
    files: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Build the ``messages`` array of a WebSocket ``SendMessage`` request.

    Every text piece becomes its own message so QQPilot sends them one by
    one, and the attachments travel with the first message.

    Args:
        texts: The text pieces of the reply.
        images: The image attachments as data URLs.
        audios: The audio attachments as data URLs.
        files: The file attachments as data URLs.

    Returns:
        The messages of the request, empty when there is nothing to send.
    """

    messages: list[dict[str, Any]] = [{"content": text} for text in texts if text]
    if not messages:
        if not (images or audios or files):
            return []
        messages.append({"content": ""})
    if images:
        messages[0]["image"] = list(images)
    if audios:
        messages[0]["audios"] = list(audios)
    if files:
        messages[0]["files"] = list(files)
    return messages


def _attachment_list(kind: str, urls: Sequence[str]) -> list[dict[str, Any]]:
    """Build an OpenAI-style attachment list accepted by QQPilot."""

    return [
        {
            "type": f"{kind}_url",
            f"{kind}_url": {"url": url},
        }
        for url in urls
    ]


def build_empty_completion(
    model: str, *, created: Optional[int] = None
) -> dict[str, Any]:
    """Build a structurally valid ChatCompletion with empty content."""

    return build_completion(model, "", [], created=created)


def build_completion(
    model: str,
    text: str,
    images: Sequence[str] = (),
    audios: Sequence[str] = (),
    files: Sequence[str] = (),
    *,
    created: Optional[int] = None,
    completion_id: Optional[str] = None,
) -> dict[str, Any]:
    """Build a non-streaming ChatCompletion response for QQPilot."""

    message: dict[str, Any] = {"role": "assistant", "content": text}
    if images:
        message["images"] = _attachment_list("image", images)
    if audios:
        message["audios"] = _attachment_list("audio", audios)
    if files:
        message["files"] = _attachment_list("file", files)

    return {
        "id": completion_id or f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": created if created is not None else int(time.time()),
        "model": model,
        "system_fingerprint": "fp_qqpilot_astrbot",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": len(text),
            "total_tokens": len(text),
        },
    }


def build_stream_chunks(completion: dict[str, Any]) -> list[dict[str, Any]]:
    """Split a complete response into OpenAI-compatible SSE chunks."""

    completion_id = str(completion.get("id") or f"chatcmpl-{uuid.uuid4().hex[:12]}")
    created = int(completion.get("created") or time.time())
    model = str(completion.get("model") or "")
    message = completion.get("choices", [{}])[0].get("message", {})
    content = str(message.get("content") or "")
    delta: dict[str, Any] = {"content": content}
    for key in ("images", "audios", "files"):
        if message.get(key):
            delta[key] = message[key]

    return [
        {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": ""},
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {},
                    "finish_reason": "stop",
                }
            ],
        },
    ]


def encode_sse(chunks: Sequence[dict[str, Any]]) -> bytes:
    """Encode chunks as an SSE response body terminated by ``[DONE]``."""

    lines = [
        f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks
    ]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")
