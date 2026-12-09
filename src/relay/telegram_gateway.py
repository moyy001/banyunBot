from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC
from io import BytesIO
from pathlib import Path
from typing import Protocol, cast
from urllib.parse import parse_qs, urlparse

from telethon import TelegramClient, events, utils
from telethon.errors import (
    ChannelPrivateError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    UserAlreadyParticipantError,
)
from telethon.sessions import StringSession
from telethon.tl import types as tl_types
from telethon.tl.custom import Message
from telethon.tl.functions.channels import DeleteMessagesRequest, JoinChannelRequest
from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
from telethon.tl.types import PeerChannel

from relay.config import Settings
from relay.contracts import ChatAccess, FloodWait, ResolvedChannel, ResolvedMessageLink
from relay.domain import MediaRef, MessageBatch, SourceMessage, TextEntity

_MESSAGE_LINK = re.compile(
    r"^https?://(?:www\.)?t\.me/(?:(?:c/(?P<private>\d+))|(?P<public>[A-Za-z0-9_]+))/(?P<message>\d+)(?:\?.*)?$"
)


class InvalidMessageLink(ValueError):
    pass


class MediaTooLargeError(RuntimeError):
    pass


class _EntityLike(Protocol):
    offset: int
    length: int


class TelethonGateway:
    def __init__(self, settings: Settings) -> None:
        self.client = TelegramClient(
            StringSession(settings.telegram_user_session.get_secret_value()),
            settings.telegram_api_id,
            settings.telegram_api_hash.get_secret_value(),
        )
        self._live_handler: Callable[[SourceMessage], Awaitable[None]] | None = None
        self._premium_cache: tuple[float, bool] | None = None
        self.label = "primary"

    @classmethod
    def from_credentials(
        cls, api_id: int, api_hash: str, string_session: str, *, label: str
    ) -> TelethonGateway:
        gateway = cls.__new__(cls)
        gateway.client = TelegramClient(StringSession(string_session), api_id, api_hash)
        gateway._live_handler = None
        gateway._premium_cache = None
        gateway.label = label
        return gateway

    async def connect(self) -> None:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            raise RuntimeError("TELEGRAM_USER_SESSION is not an authorized user session")

    async def disconnect(self) -> None:
        await self.client.disconnect()

    async def account_is_premium(self) -> bool:
        """Return the sender account's Premium state with a short API cache."""
        now = time.monotonic()
        if self._premium_cache is not None and now - self._premium_cache[0] < 300:
            return self._premium_cache[1]
        me = await self.client.get_me()
        premium = bool(getattr(me, "premium", False))
        self._premium_cache = (now, premium)
        return premium

    @staticmethod
    def _channel_reference(ref: str) -> tuple[str | int | PeerChannel | None, str | None]:
        text = ref.strip()
        if re.fullmatch(r"-?\d+", text):
            number = int(text)
            if number == 0:
                raise ValueError("频道 ID 不能为 0")
            return number if number < 0 else PeerChannel(number), None
        if text.startswith("@"):
            text = text[1:]
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", text):
            return text, None
        if text.startswith(("t.me/", "telegram.me/", "www.t.me/")):
            text = "https://" + text
        parsed = urlparse(text)
        invite: str | None
        if parsed.scheme == "tg" and parsed.netloc == "join":
            invite = parse_qs(parsed.query).get("invite", [""])[0]
            if re.fullmatch(r"[A-Za-z0-9_-]+", invite):
                return None, invite
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "t.me",
            "www.t.me",
            "telegram.me",
            "www.telegram.me",
        }:
            raise ValueError("请发送 @频道用户名、t.me 频道链接、频道 ID 或邀请链接")
        if parsed.username or parsed.password:
            raise ValueError("频道链接格式不正确")
        path = parsed.path.strip("/")
        invite = (
            path[1:] if path.startswith("+") else path[9:] if path.startswith("joinchat/") else None
        )
        if invite is not None:
            if re.fullmatch(r"[A-Za-z0-9_-]+", invite):
                return None, invite
            raise ValueError("频道邀请链接格式不正确")
        pieces = path.split("/")
        if pieces[0] == "c" and len(pieces) in {2, 3} and pieces[1].isdigit():
            if len(pieces) == 3 and not pieces[2].isdigit():
                raise ValueError("频道链接格式不正确")
            return PeerChannel(int(pieces[1])), None
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", pieces[0]) and (
            len(pieces) == 1 or len(pieces) == 2 and pieces[1].isdigit()
        ):
            return pieces[0], None
        raise ValueError("频道链接格式不正确")

    async def resolve_channel(self, ref: str, *, join: bool = True) -> ResolvedChannel:
        """Resolve an explicitly supplied channel and join it before registration."""
        entity_ref, invite = self._channel_reference(ref)
        try:
            if invite is not None:
                checked = await self.client(CheckChatInviteRequest(invite))
                if isinstance(checked, tl_types.ChatInviteAlready):
                    entity = checked.chat
                elif join:
                    result = await self.client(ImportChatInviteRequest(invite))
                    channels = [chat for chat in result.chats if isinstance(chat, tl_types.Channel)]
                    if not channels:
                        raise ValueError("邀请未返回可读取频道，可能还需要管理员审批")
                    entity = channels[0]
                else:
                    raise ValueError("搬运账号尚未加入这个私有频道")
            else:
                entity = await self.client.get_entity(entity_ref)
                if not isinstance(entity, tl_types.Channel):
                    raise ValueError("请添加频道或超级群，不能使用普通用户或机器人账号")
                if join:
                    try:
                        await self.client(JoinChannelRequest(entity))
                    except UserAlreadyParticipantError:
                        pass
            if not isinstance(entity, tl_types.Channel):
                raise ValueError("此邀请不是频道或超级群")
            # Confirm actual history access; approval requests and inaccessible cached peers
            # must not be reported as a successfully added channel.
            await self.client.get_messages(entity, limit=1)
            return ResolvedChannel(
                chat_id=utils.get_peer_id(entity),
                title=entity.title,
                username=entity.username,
            )
        except InviteRequestSentError as exc:
            raise ValueError("已提交加入申请，等待频道管理员审批后再添加；目前尚未加入") from exc
        except (InviteHashExpiredError, InviteHashInvalidError) as exc:
            raise ValueError("频道邀请链接无效或已过期，请重新取得有效邀请") from exc
        except ChannelPrivateError as exc:
            raise ValueError("搬运账号无法访问该私有频道，请提供有效邀请或先加入频道") from exc
        except FloodWaitError as exc:
            raise FloodWait(exc.seconds) from exc

    async def resolve_message_link(self, link: str) -> ResolvedMessageLink:
        match = _MESSAGE_LINK.fullmatch(link.strip())
        if not match:
            raise InvalidMessageLink("消息链接格式应为 t.me/<username>/<id> 或 t.me/c/<id>/<id>")

        entity_ref: str | PeerChannel
        if match.group("public"):
            entity_ref = match.group("public")
        else:
            # t.me/c/ links omit the -100 channel prefix; PeerChannel accepts the bare id.
            entity_ref = PeerChannel(int(match.group("private")))
        entity = await self.client.get_entity(entity_ref)
        message_id = int(match.group("message"))
        raw = await self.client.get_messages(entity, ids=message_id)
        if raw is None:
            raise InvalidMessageLink("用户账号读取不到该消息")

        grouped_id = int(raw.grouped_id) if raw.grouped_id is not None else None
        first = None
        if grouped_id is not None:
            album = await self.fetch_album(utils.get_peer_id(entity), grouped_id, message_id)
            first = min(message.message_id for message in album)
            last = max(message.message_id for message in album)
        else:
            last = None

        return ResolvedMessageLink(
            chat_id=utils.get_peer_id(entity),
            chat_title=getattr(entity, "title", None)
            or getattr(entity, "username", None)
            or str(entity.id),
            message_id=message_id,
            grouped_id=grouped_id,
            album_first_message_id=first,
            album_last_message_id=last,
        )

    async def inspect_chat_access(self, chat_id: int) -> ChatAccess:
        entity = await self.client.get_entity(chat_id)
        # A successful entity lookup does not prove that history is readable (for example,
        # membership may have been revoked while the peer remains in the local cache).
        await self.client.get_messages(entity, limit=1)
        readable = True
        me = await self.client.get_me()
        permissions = await self.client.get_permissions(entity, me)
        can_send_messages, can_send_media = self._derive_send_access(entity, permissions)
        return ChatAccess(
            chat_id=chat_id,
            title=getattr(entity, "title", None) or str(chat_id),
            readable=readable,
            can_send_messages=can_send_messages,
            can_send_media=can_send_media,
        )

    @staticmethod
    def _derive_send_access(entity: object, permissions: object) -> tuple[bool, bool]:
        """Interpret Telethon ParticipantPermissions for broadcasts and megagroups."""
        is_creator = bool(getattr(permissions, "is_creator", False))
        is_admin = bool(getattr(permissions, "is_admin", False))
        if bool(getattr(entity, "broadcast", False)):
            can_post = is_creator or bool(getattr(permissions, "post_messages", False))
            return can_post, can_post
        if not bool(getattr(entity, "megagroup", False)):
            return False, False
        if is_creator or is_admin:
            return True, True
        if bool(getattr(permissions, "has_left", False)):
            return False, False

        participant = getattr(permissions, "participant", None)
        rights = (
            getattr(participant, "banned_rights", None)
            if bool(getattr(permissions, "is_banned", False))
            else getattr(entity, "default_banned_rights", None)
        )
        if rights is None:
            return True, True
        message_blocked = bool(getattr(rights, "send_messages", False)) or bool(
            getattr(rights, "send_plain", False)
        )
        media_fields = (
            "send_media",
            "send_photos",
            "send_videos",
            "send_roundvideos",
            "send_audios",
            "send_voices",
            "send_docs",
        )
        media_blocked = any(bool(getattr(rights, field, False)) for field in media_fields)
        return not message_blocked, not message_blocked and not media_blocked

    async def list_writable_targets(self, limit: int = 40) -> list[ChatAccess]:
        targets: list[ChatAccess] = []
        async for dialog in self.client.iter_dialogs():
            entity = dialog.entity
            if not (getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False)):
                continue
            access = await self.inspect_chat_access(utils.get_peer_id(entity))
            if access.can_send_messages and access.can_send_media:
                targets.append(access)
            if len(targets) >= limit:
                break
        return targets

    async def latest_message_id(self, chat_id: int) -> int:
        messages = await self.client.get_messages(chat_id, limit=1)
        return int(messages[0].id) if messages else 0

    async def expand_album_boundary(self, chat_id: int, message_id: int) -> tuple[int, int]:
        if message_id <= 0:
            return message_id, message_id
        raw = await self.client.get_messages(chat_id, ids=message_id)
        if raw is None or raw.grouped_id is None:
            return message_id, message_id
        album = await self.fetch_album(chat_id, int(raw.grouped_id), message_id)
        if not album:
            return message_id, message_id
        return min(item.message_id for item in album), max(item.message_id for item in album)

    async def iter_history(
        self, chat_id: int, *, min_message_id: int, max_message_id: int
    ) -> AsyncIterator[SourceMessage]:
        try:
            async for raw in self.client.iter_messages(
                chat_id,
                reverse=True,
                min_id=max(0, min_message_id - 1),
                max_id=max_message_id + 1,
            ):
                yield self._convert(raw, chat_id)
        except FloodWaitError as exc:
            raise FloodWait(exc.seconds) from exc

    async def existing_message_ids(self, chat_id: int, message_ids: Sequence[int]) -> set[int]:
        """Return only message ids that Telegram still reports as existing."""
        existing: set[int] = set()
        ordered = list(dict.fromkeys(int(item) for item in message_ids))
        for offset in range(0, len(ordered), 100):
            raw_messages = await self.client.get_messages(
                chat_id, ids=ordered[offset : offset + 100]
            )
            candidates = raw_messages if isinstance(raw_messages, list) else [raw_messages]
            existing.update(
                int(message.id)
                for message in candidates
                if message is not None and getattr(message, "id", None) is not None
            )
        return existing

    async def fetch_messages(self, chat_id: int, message_ids: Sequence[int]) -> list[SourceMessage]:
        """Fetch target messages in the exact requested id order, omitting deleted ids."""
        ordered = list(dict.fromkeys(int(item) for item in message_ids))
        by_id: dict[int, SourceMessage] = {}
        for offset in range(0, len(ordered), 100):
            raw_messages = await self.client.get_messages(
                chat_id, ids=ordered[offset : offset + 100]
            )
            candidates = raw_messages if isinstance(raw_messages, list) else [raw_messages]
            for raw in candidates:
                if raw is not None and getattr(raw, "id", None) is not None:
                    converted = self._convert(raw, chat_id)
                    by_id[converted.message_id] = converted
        return [by_id[item] for item in ordered if item in by_id]

    async def fetch_album(
        self, chat_id: int, grouped_id: int, around_id: int
    ) -> list[SourceMessage]:
        # Telegram album members have adjacent ids. A symmetric window also handles the case
        # where the supplied link points to a middle member.
        raw_messages = await self.client.get_messages(
            chat_id,
            limit=25,
            min_id=max(0, around_id - 13),
            max_id=around_id + 13,
        )
        result = [
            self._convert(raw, chat_id)
            for raw in raw_messages
            if raw.grouped_id is not None and int(raw.grouped_id) == grouped_id
        ]
        return sorted(result, key=lambda item: item.message_id)

    async def read_media_bytes(self, message: SourceMessage) -> bytes:
        if message.media is None:
            return b""
        if message.media.kind == "snapshot":
            return await asyncio.to_thread(Path(str(message.media.value)).read_bytes)
        raw: Message = message.media.value
        buffer = BytesIO()
        await self.client.download_media(raw, file=buffer)
        return buffer.getvalue()

    async def download_media_to(
        self, message: SourceMessage, destination: Path, max_bytes: int
    ) -> int:
        """Stream Telegram media to disk and abort before it exceeds the configured cap."""
        if message.media is None:
            return 0
        expected = message.media.size_bytes
        if expected is not None and expected > max_bytes:
            raise MediaTooLargeError(f"media size {expected} exceeds limit {max_bytes}")
        raw: Message = message.media.value
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = destination.with_name(destination.name + ".part")
        partial.unlink(missing_ok=True)

        async def progress(current: int, _total: int) -> None:
            if current > max_bytes:
                raise MediaTooLargeError(f"media download exceeds limit {max_bytes}")

        try:
            await self.client.download_media(raw, file=str(partial), progress_callback=progress)
            size = partial.stat().st_size
            if size > max_bytes:
                raise MediaTooLargeError(f"media size {size} exceeds limit {max_bytes}")
            partial.replace(destination)
            return size
        except BaseException:
            partial.unlink(missing_ok=True)
            raise

    async def send_batch(self, target_chat_id: int, batch: MessageBatch) -> list[int]:
        batch.ordered()
        try:
            if len(batch.messages) == 1:
                message = batch.messages[0]
                entities = self._to_telethon_entities(message.entities)
                if message.media is None:
                    sent = await self.client.send_message(
                        target_chat_id,
                        message.text or "",
                        formatting_entities=entities or None,
                    )
                else:
                    media_value = (
                        str(message.media.value)
                        if message.media.kind == "snapshot"
                        else utils.get_input_media(message.media.value.media)
                    )
                    attributes = self._to_telethon_media_attributes(message.media.attributes)
                    voice_note = any(
                        item.get("kind") == "DocumentAttributeAudio" and item.get("voice")
                        for item in message.media.attributes
                    )
                    video_note = any(
                        item.get("kind") == "DocumentAttributeVideo" and item.get("round_message")
                        for item in message.media.attributes
                    )
                    is_sticker = any(
                        item.get("kind") == "DocumentAttributeSticker"
                        for item in message.media.attributes
                    )
                    sent = await self.client.send_file(
                        target_chat_id,
                        media_value,
                        caption=message.text or "",
                        formatting_entities=entities or None,
                        mime_type=message.media.mime_type,
                        attributes=attributes or None,
                        voice_note=voice_note,
                        video_note=video_note,
                        # PNG stickers must avoid the photo upload path. For other sticker
                        # formats force_document sets Telegram's force_file flag, which
                        # requests an ordinary document instead of preserving the sticker.
                        force_document=is_sticker and utils.is_image(media_value),
                    )
                return [int(sent.id)]

            files = []
            captions = []
            formatting_entities = []
            for message in batch.messages:
                if message.media is None:
                    raise ValueError("Telegram albums cannot contain a text-only member")
                if message.media.kind == "snapshot":
                    files.append(str(message.media.value))
                else:
                    raw = message.media.value
                    files.append(utils.get_input_media(raw.media))
                captions.append(message.text or "")
                formatting_entities.append(self._to_telethon_entities(message.entities))
            sent_album = await self.client.send_file(
                target_chat_id,
                files,
                caption=captions,
                formatting_entities=formatting_entities,
            )
            sent_list = sent_album if isinstance(sent_album, list) else [sent_album]
            return [int(item.id) for item in sent_list]
        except FloodWaitError as exc:
            raise FloodWait(exc.seconds) from exc

    def install_delete_handler(self, callback: Callable[[int, list[int]], Awaitable[None]]) -> None:
        # Unscoped UpdateDeleteMessages has account-wide IDs, not a safe chat identity.
        @self.client.on(events.Raw(types=tl_types.UpdateDeleteChannelMessages))  # type: ignore[untyped-decorator]
        async def on_deleted(update: tl_types.UpdateDeleteChannelMessages) -> None:
            if type(update.channel_id) is int and update.channel_id > 0:
                await callback(
                    utils.get_peer_id(PeerChannel(update.channel_id)), list(update.messages)
                )

    async def delete_channel_messages(self, target: int, ids: list[int]) -> None:
        # Do not use client.delete_messages: its non-channel variant accepts global IDs.
        peer = await self.client.get_input_entity(target)
        if not isinstance(peer, tl_types.InputPeerChannel) or utils.get_peer_id(peer) != target:
            raise ValueError("target is not the exact bound channel")
        if not ids or len(ids) > 100 or any(type(i) is not int or i <= 0 for i in ids):
            raise ValueError("invalid target message IDs")
        await self.client(
            DeleteMessagesRequest(channel=utils.get_input_channel(peer), id=ids),
            flood_sleep_threshold=0,
        )
        remaining = await self.client.get_messages(peer, ids=ids)
        if (
            not isinstance(remaining, list)
            or len(remaining) != len(ids)
            or any(
                item is not None and not isinstance(item, tl_types.MessageEmpty)
                for item in remaining
            )
        ):
            raise RuntimeError("target deletion not confirmed by readback")

    def install_live_handler(self, callback: Callable[[SourceMessage], Awaitable[None]]) -> None:
        """Install one global NewMessage handler; the supervisor routes events by source chat id."""
        self._live_handler = callback

        # Channel posts authored by the reader account are outgoing updates too. The
        # supervisor selects registered source chat IDs and rejects cyclic bindings.
        @self.client.on(events.NewMessage())  # type: ignore[untyped-decorator]
        async def on_new_message(event: events.NewMessage.Event) -> None:
            converted = self._convert(event.message, event.chat_id)
            await callback(converted)

    @staticmethod
    def _convert(raw: Message, chat_id: int) -> SourceMessage:
        media_type = type(raw.media).__name__ if raw.media is not None else None
        is_service = raw.action is not None
        file = raw.file
        supported = not is_service
        unsupported_reason = f"service message: {type(raw.action).__name__}" if is_service else None
        media = None
        if raw.media is not None and file is not None:
            media = MediaRef(
                "telegram",
                raw,
                getattr(file, "mime_type", None),
                int(file.size) if getattr(file, "size", None) is not None else None,
                TelethonGateway._media_attributes(raw),
            )
        elif raw.media is not None and media_type not in {"MessageMediaWebPage"}:
            supported = False
            unsupported_reason = f"unsupported Telegram media: {media_type}"
        date = raw.date if raw.date.tzinfo is not None else raw.date.replace(tzinfo=UTC)
        return SourceMessage(
            chat_id=chat_id,
            message_id=int(raw.id),
            date=date,
            text=raw.message or None,
            media=media,
            grouped_id=int(raw.grouped_id) if raw.grouped_id is not None else None,
            reply_to_message_id=raw.reply_to_msg_id,
            entities=[
                TelethonGateway._entity_from_telethon(entity) for entity in raw.entities or []
            ],
            supported=supported,
            unsupported_reason=unsupported_reason,
        )

    @staticmethod
    def _entity_from_telethon(entity: object) -> TextEntity:
        positioned = cast(_EntityLike, entity)
        data: dict[str, object] = {}
        for name in ("url", "user_id", "language", "document_id", "collapsed"):
            value = getattr(entity, name, None)
            if value is not None:
                data[name] = value
        return TextEntity(
            kind=type(entity).__name__,
            offset=int(positioned.offset),
            length=int(positioned.length),
            data=data,
        )

    @staticmethod
    def _to_telethon_entities(entities: list[TextEntity]) -> list[object]:
        result: list[object] = []
        for entity in entities:
            entity_type = getattr(tl_types, entity.kind, None)
            if entity_type is None:
                continue
            values: dict[str, object] = {
                "offset": entity.offset,
                "length": entity.length,
            }
            values.update(entity.data)
            try:
                result.append(entity_type(**values))
            except TypeError:
                # Unknown future constructor fields are observable in the durable payload but do
                # not prevent delivery of the message itself.
                result.append(entity_type(offset=entity.offset, length=entity.length))
        return result

    @staticmethod
    def _media_attributes(raw: Message) -> list[dict[str, object]]:
        """Persist common Telegram document semantics needed after snapshot re-upload."""
        document = getattr(getattr(raw, "media", None), "document", None)
        result: list[dict[str, object]] = []
        for attribute in getattr(document, "attributes", None) or []:
            name = type(attribute).__name__
            values: dict[str, object] = {"kind": name}
            if name == "DocumentAttributeFilename":
                values["file_name"] = str(getattr(attribute, "file_name", ""))
            elif name == "DocumentAttributeImageSize":
                values["w"] = int(getattr(attribute, "w", 0))
                values["h"] = int(getattr(attribute, "h", 0))
            elif name == "DocumentAttributeAudio":
                for key in ("duration", "voice", "title", "performer"):
                    value = getattr(attribute, key, None)
                    if value is not None:
                        values[key] = value
            elif name == "DocumentAttributeVideo":
                for key in ("duration", "w", "h", "round_message", "supports_streaming", "nosound"):
                    value = getattr(attribute, key, None)
                    if value is not None:
                        values[key] = value
            elif name == "DocumentAttributeAnimated":
                pass
            elif name == "DocumentAttributeSticker":
                values["alt"] = str(getattr(attribute, "alt", ""))
                stickerset = getattr(attribute, "stickerset", None)
                if isinstance(stickerset, tl_types.InputStickerSetID):
                    values["stickerset_id"] = int(stickerset.id)
                    values["stickerset_access_hash"] = int(stickerset.access_hash)
                elif isinstance(stickerset, tl_types.InputStickerSetShortName):
                    values["stickerset_short_name"] = str(stickerset.short_name)
            else:
                continue
            result.append(values)
        return result

    @staticmethod
    def _to_telethon_media_attributes(attributes: list[dict[str, object]]) -> list[object]:
        result: list[object] = []
        for item in attributes:
            kind = str(item.get("kind", ""))
            if kind == "DocumentAttributeFilename":
                result.append(
                    tl_types.DocumentAttributeFilename(str(item.get("file_name", "file")))
                )
            elif kind == "DocumentAttributeImageSize":
                result.append(
                    tl_types.DocumentAttributeImageSize(
                        w=int(str(item.get("w", 0))),
                        h=int(str(item.get("h", 0))),
                    )
                )
            elif kind == "DocumentAttributeAnimated":
                result.append(tl_types.DocumentAttributeAnimated())
            elif kind == "DocumentAttributeAudio":
                result.append(
                    tl_types.DocumentAttributeAudio(
                        duration=int(str(item.get("duration", 0))),
                        voice=bool(item.get("voice", False)),
                        title=str(item["title"]) if item.get("title") is not None else None,
                        performer=(
                            str(item["performer"]) if item.get("performer") is not None else None
                        ),
                    )
                )
            elif kind == "DocumentAttributeVideo":
                result.append(
                    tl_types.DocumentAttributeVideo(
                        duration=float(str(item.get("duration", 0))),
                        w=int(str(item.get("w", 0))),
                        h=int(str(item.get("h", 0))),
                        round_message=bool(item.get("round_message", False)),
                        supports_streaming=bool(item.get("supports_streaming", False)),
                        nosound=bool(item.get("nosound", False)),
                    )
                )
            elif kind == "DocumentAttributeSticker":
                stickerset: object = tl_types.InputStickerSetEmpty()
                if (
                    item.get("stickerset_id") is not None
                    and item.get("stickerset_access_hash") is not None
                ):
                    stickerset = tl_types.InputStickerSetID(
                        int(str(item["stickerset_id"])),
                        int(str(item["stickerset_access_hash"])),
                    )
                elif item.get("stickerset_short_name"):
                    stickerset = tl_types.InputStickerSetShortName(
                        str(item["stickerset_short_name"])
                    )
                result.append(
                    tl_types.DocumentAttributeSticker(
                        alt=str(item.get("alt", "")), stickerset=stickerset
                    )
                )
        return result
