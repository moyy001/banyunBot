from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from relay.domain import DetectionHit, MessageBatch, SourceMessage


@dataclass(slots=True, frozen=True)
class ChatAccess:
    chat_id: int
    title: str
    readable: bool
    can_send_messages: bool
    can_send_media: bool


@dataclass(slots=True, frozen=True)
class ResolvedChannel:
    chat_id: int
    title: str
    username: str | None = None


@dataclass(slots=True, frozen=True)
class ResolvedMessageLink:
    chat_id: int
    chat_title: str
    message_id: int
    grouped_id: int | None
    album_first_message_id: int | None
    album_last_message_id: int | None = None


class TelegramGateway(Protocol):
    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def account_is_premium(self) -> bool: ...

    async def resolve_message_link(self, link: str) -> ResolvedMessageLink: ...

    async def inspect_chat_access(self, chat_id: int) -> ChatAccess: ...

    async def list_writable_targets(self, limit: int = 40) -> list[ChatAccess]: ...

    async def latest_message_id(self, chat_id: int) -> int: ...

    async def expand_album_boundary(self, chat_id: int, message_id: int) -> tuple[int, int]: ...

    def iter_history(
        self, chat_id: int, *, min_message_id: int, max_message_id: int
    ) -> AsyncIterator[SourceMessage]: ...

    async def fetch_album(
        self, chat_id: int, grouped_id: int, around_id: int
    ) -> list[SourceMessage]: ...

    async def read_media_bytes(self, message: SourceMessage) -> bytes: ...

    async def download_media_to(
        self, message: SourceMessage, destination: Path, max_bytes: int
    ) -> int: ...

    async def send_batch(self, target_chat_id: int, batch: MessageBatch) -> list[int]: ...

    async def existing_message_ids(self, chat_id: int, message_ids: Sequence[int]) -> set[int]: ...

    async def fetch_messages(
        self, chat_id: int, message_ids: Sequence[int]
    ) -> list[SourceMessage]: ...


class FloodWait(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__(f"Telegram FloodWait: {seconds}s")
        self.seconds = seconds


class AmbiguousDeliveryError(RuntimeError):
    """Telegram may have accepted a send whose response was not received."""


class Detector(Protocol):
    name: str

    async def detect(
        self, message: SourceMessage, image_bytes: bytes, rules: Sequence[str]
    ) -> list[DetectionHit]: ...


class Notifier(Protocol):
    async def detection(self, task_id: int, hits: Sequence[DetectionHit]) -> None: ...

    async def failure(self, task_id: int, batch: MessageBatch, detail: str) -> None: ...

    async def album_anomaly(self, task_id: int, batch: MessageBatch, detail: str) -> None: ...
