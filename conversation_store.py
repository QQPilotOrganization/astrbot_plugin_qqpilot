"""Conversation classification and message deduplication for QQPilot.

QQPilot does not send a QQ group number. When the optional ``get_chat_name``
program is available, its OCR result is used as the conversation identity.
When that program is disabled, missing, or fails, the older approach based on
message fingerprints and participant overlap is used as a fallback.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .protocol import InboundMessage

_MEMBER_COUNT_RE = re.compile(r"\s*[\(（]\s*(\d+)\s*[\)）]\s*$")


@dataclass(frozen=True)
class Conversation:
    """One AstrBot-side conversation identified from QQPilot chat text."""

    conversation_id: str
    kind: str
    title: str


def split_chat_name(raw: str) -> tuple[str, Optional[int]]:
    """Split an OCR chat name into its title and optional member count.

    Group titles seen in QQ often end with ``(53)``. The count is a strong
    signal that the chat is a group; the returned title has it removed so the
    title stays stable even when the member count changes.
    """

    text = " ".join((raw or "").strip().split())
    if not text:
        return "", None
    match = _MEMBER_COUNT_RE.search(text)
    if match is None:
        return text, None
    title = text[: match.start()].strip()
    return (title or text), int(match.group(1))


class ConversationStore:
    """SQLite-backed conversation lookup and message deduplication."""

    def __init__(
        self,
        db_path: Path,
        *,
        overlap_threshold: float = 0.1,
        member_overlap_threshold: float = 0.8,
        single_user_as_private: bool = True,
    ) -> None:
        self.db_path = Path(db_path)
        self.overlap_threshold = float(overlap_threshold)
        self.member_overlap_threshold = float(member_overlap_threshold)
        self.single_user_as_private = bool(single_user_as_private)
        self._lock = threading.RLock()

    def initialize(self) -> None:
        """Create the database directory and tables if needed."""

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, closing(self._connect()) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    conversation_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS conversation_messages (
                    conversation_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    timestamp_text TEXT NOT NULL,
                    username TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY (conversation_id, fingerprint)
                );
                CREATE TABLE IF NOT EXISTS conversation_users (
                    conversation_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    last_seen INTEGER NOT NULL,
                    PRIMARY KEY (conversation_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_conversation_messages_fp
                    ON conversation_messages(fingerprint);
                CREATE INDEX IF NOT EXISTS idx_conversation_users_user
                    ON conversation_users(user_id);
                CREATE INDEX IF NOT EXISTS idx_conversations_updated
                    ON conversations(kind, updated_at);
                """
            )
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def resolve(
        self,
        messages: Sequence[InboundMessage],
        *,
        chat_name: Optional[str] = None,
    ) -> Conversation:
        """Find or create the conversation for a request.

        ``chat_name`` is the optional result of ``get_chat_name``. It takes
        precedence over history-based classification. If it is empty, or lacks
        the member-count marker, participant information is still used to tell
        a private chat from a group chat.
        """

        if not messages:
            raise ValueError("messages 不能为空")

        clean_name, member_count = split_chat_name(chat_name or "")
        if clean_name:
            return self._resolve_by_chat_name(messages, clean_name, member_count)

        usernames = {
            message.username.strip().casefold()
            for message in messages
            if message.username.strip()
        }
        if self.single_user_as_private and len(usernames) == 1:
            return self._ensure_private(messages[0], title=None)

        return self._resolve_by_history(messages)

    def _resolve_by_chat_name(
        self,
        messages: Sequence[InboundMessage],
        title: str,
        member_count: Optional[int],
    ) -> Conversation:
        usernames = {
            message.username.strip().casefold()
            for message in messages
            if message.username.strip()
        }
        if member_count is not None or len(usernames) > 1 or not self.single_user_as_private:
            kind = "group"
        else:
            kind = "private"

        if kind == "private":
            # Keep the username-derived ID so private chats retain the same
            # session even when OCR succeeds on some requests and fails on
            # others. The OCR title still improves what AstrBot displays.
            return self._ensure_private(messages[0], title=title)

        normalized = title.casefold()
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
        conversation_id = f"qqpilot_group_{digest}"
        now = int(time.time())

        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO conversations "
                "(conversation_id, kind, title, created_at, updated_at) "
                "VALUES (?, 'group', ?, ?, ?) "
                "ON CONFLICT(conversation_id) DO UPDATE SET "
                "title = excluded.title, updated_at = excluded.updated_at",
                (conversation_id, title, now, now),
            )
            conversation = Conversation(
                conversation_id=conversation_id, kind="group", title=title
            )
            self._touch(conn, conversation, messages, now)
            conn.commit()
            return conversation

    def _resolve_by_history(
        self, messages: Sequence[InboundMessage]
    ) -> Conversation:
        """Legacy fallback: classify a group using history overlap."""

        now = int(time.time())
        fingerprints = {message.fingerprint for message in messages}
        incoming_user_ids = {message.user_id for message in messages}
        total = max(len(fingerprints), 1)

        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT conversation_id, title, updated_at FROM conversations "
                "WHERE kind = 'group' AND updated_at >= ? "
                "ORDER BY updated_at DESC LIMIT 200",
                (now - 90 * 86400,),
            ).fetchall()

            best: Optional[tuple[float, float, int, str, str]] = None
            for row in rows:
                conversation_id = str(row["conversation_id"])
                matched = self._count_matching(conn, conversation_id, fingerprints)
                matched_ratio = matched / total
                member_ratio = self._member_ratio(
                    conn, conversation_id, incoming_user_ids
                )
                age = now - int(row["updated_at"])
                accepted = matched_ratio >= self.overlap_threshold or (
                    member_ratio >= self.member_overlap_threshold
                    and age <= 7 * 86400
                )
                if not accepted:
                    continue
                score = (
                    matched_ratio,
                    member_ratio,
                    int(row["updated_at"]),
                    conversation_id,
                    str(row["title"]),
                )
                if best is None or score[:3] > best[:3]:
                    best = score

            if best is not None:
                conversation = Conversation(
                    conversation_id=best[3], kind="group", title=best[4]
                )
                self._touch(conn, conversation, messages, now)
                conn.commit()
                return conversation

            conversation_id = f"qqpilot_group_{uuid.uuid4().hex[:16]}"
            title = self._build_group_title(messages)
            conn.execute(
                "INSERT INTO conversations "
                "(conversation_id, kind, title, created_at, updated_at) "
                "VALUES (?, 'group', ?, ?, ?)",
                (conversation_id, title, now, now),
            )
            conversation = Conversation(
                conversation_id=conversation_id, kind="group", title=title
            )
            self._touch(conn, conversation, messages, now)
            conn.commit()
            return conversation

    def _ensure_private(
        self, message: InboundMessage, *, title: Optional[str]
    ) -> Conversation:
        """Create or update a private conversation keyed by username."""

        normalized = message.username.strip().casefold()
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
        conversation_id = f"qqpilot_private_{digest}"
        now = int(time.time())
        conversation_title = title or message.display_username

        with self._lock, closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO conversations "
                "(conversation_id, kind, title, created_at, updated_at) "
                "VALUES (?, 'private', ?, ?, ?) "
                "ON CONFLICT(conversation_id) DO UPDATE SET "
                "title = excluded.title, updated_at = excluded.updated_at",
                (conversation_id, conversation_title, now, now),
            )
            conversation = Conversation(
                conversation_id=conversation_id,
                kind="private",
                title=conversation_title,
            )
            self._touch(conn, conversation, [message], now)
            conn.commit()
            return conversation

    @staticmethod
    def _build_group_title(messages: Sequence[InboundMessage]) -> str:
        names: list[str] = []
        for message in messages:
            name = message.display_username
            if name not in names:
                names.append(name)
        if not names:
            return "QQPilot 群聊"
        visible = "、".join(names[:3])
        if len(names) > 3:
            return f"{visible} 等{len(names)}人"
        return visible

    @staticmethod
    def _count_matching(
        conn: sqlite3.Connection, conversation_id: str, fingerprints: set[str]
    ) -> int:
        if not fingerprints:
            return 0
        placeholders = ",".join("?" for _ in fingerprints)
        row = conn.execute(
            f"SELECT COUNT(*) AS matched FROM conversation_messages "
            f"WHERE conversation_id = ? AND fingerprint IN ({placeholders})",
            (conversation_id, *fingerprints),
        ).fetchone()
        return int(row["matched"] if row is not None else 0)

    @staticmethod
    def _member_ratio(
        conn: sqlite3.Connection, conversation_id: str, user_ids: set[str]
    ) -> float:
        if not user_ids:
            return 0.0
        rows = conn.execute(
            "SELECT user_id FROM conversation_users WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchall()
        existing = {str(row["user_id"]) for row in rows}
        return len(existing & user_ids) / len(user_ids)

    def _touch(
        self,
        conn: sqlite3.Connection,
        conversation: Conversation,
        messages: Sequence[InboundMessage],
        now: int,
    ) -> None:
        conn.execute(
            "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
            (now, conversation.conversation_id),
        )
        for message in messages:
            conn.execute(
                "INSERT INTO conversation_users "
                "(conversation_id, user_id, username, last_seen) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(conversation_id, user_id) DO UPDATE SET "
                "username = excluded.username, last_seen = excluded.last_seen",
                (
                    conversation.conversation_id,
                    message.user_id,
                    message.display_username,
                    now,
                ),
            )

    def known_fingerprints(self, conversation_id: str, fingerprints: Iterable[str]) -> set[str]:
        """Return fingerprints already recorded for one conversation."""

        values = list(fingerprints)
        if not values:
            return set()
        known: set[str] = set()
        with self._lock, closing(self._connect()) as conn:
            for start in range(0, len(values), 500):
                chunk = values[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT fingerprint FROM conversation_messages "
                    f"WHERE conversation_id = ? AND fingerprint IN ({placeholders})",
                    (conversation_id, *chunk),
                ).fetchall()
                known.update(str(row["fingerprint"]) for row in rows)
        return known

    def known_fingerprints_global(self, fingerprints: Iterable[str]) -> set[str]:
        """Return fingerprints already recorded in any conversation.

        This prevents replaying old messages when a conversation's identity
        changes, for example when OCR becomes available after a fallback run.
        """

        values = list(fingerprints)
        if not values:
            return set()
        known: set[str] = set()
        with self._lock, closing(self._connect()) as conn:
            for start in range(0, len(values), 500):
                chunk = values[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT DISTINCT fingerprint FROM conversation_messages "
                    f"WHERE fingerprint IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                known.update(str(row["fingerprint"]) for row in rows)
        return known

    def record_messages(
        self, conversation_id: str, messages: Sequence[InboundMessage]
    ) -> None:
        """Record messages that were handed to AstrBot."""

        if not messages:
            return
        now = int(time.time())
        with self._lock, closing(self._connect()) as conn:
            for message in messages:
                conn.execute(
                    "INSERT OR IGNORE INTO conversation_messages "
                    "(conversation_id, fingerprint, message_id, timestamp_text, "
                    "username, content, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        conversation_id,
                        message.fingerprint,
                        f"qqpilot-{message.fingerprint[:24]}",
                        message.timestamp_text,
                        message.username,
                        message.content,
                        now,
                    ),
                )
                conn.execute(
                    "INSERT INTO conversation_users "
                    "(conversation_id, user_id, username, last_seen) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(conversation_id, user_id) DO UPDATE SET "
                    "username = excluded.username, last_seen = excluded.last_seen",
                    (
                        conversation_id,
                        message.user_id,
                        message.display_username,
                        now,
                    ),
                )
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                (now, conversation_id),
            )
            conn.commit()

    def get(self, conversation_id: str) -> Optional[Conversation]:
        """Read one conversation by ID."""

        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT conversation_id, kind, title FROM conversations "
                "WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        if row is None:
            return None
        return Conversation(
            conversation_id=str(row["conversation_id"]),
            kind=str(row["kind"]),
            title=str(row["title"]),
        )

    def prune(self, retention_days: int) -> int:
        """Delete conversations older than the retention period."""

        if retention_days <= 0:
            return 0
        cutoff = int(time.time()) - retention_days * 86400
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT conversation_id FROM conversations WHERE updated_at < ?",
                (cutoff,),
            ).fetchall()
            conversation_ids = [str(row["conversation_id"]) for row in rows]
            for conversation_id in conversation_ids:
                conn.execute(
                    "DELETE FROM conversation_messages WHERE conversation_id = ?",
                    (conversation_id,),
                )
                conn.execute(
                    "DELETE FROM conversation_users WHERE conversation_id = ?",
                    (conversation_id,),
                )
                conn.execute(
                    "DELETE FROM conversations WHERE conversation_id = ?",
                    (conversation_id,),
                )
            conn.commit()
        return len(conversation_ids)

    def stats(self) -> dict[str, int]:
        """Return small counters useful for the health endpoint."""

        with self._lock, closing(self._connect()) as conn:
            conversations = conn.execute(
                "SELECT COUNT(*) AS count FROM conversations"
            ).fetchone()
            messages = conn.execute(
                "SELECT COUNT(*) AS count FROM conversation_messages"
            ).fetchone()
        return {
            "conversations": int(conversations["count"])
            if conversations is not None
            else 0,
            "messages": int(messages["count"]) if messages is not None else 0,
        }

    def close(self) -> None:
        """Reserved cleanup hook; each operation uses its own connection."""
