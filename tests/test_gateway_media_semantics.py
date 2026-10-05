from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.client.uploads import UploadMethods
from telethon.tl.types import (
    DocumentAttributeFilename,
    DocumentAttributeImageSize,
    DocumentAttributeSticker,
    InputFile,
    InputMediaUploadedDocument,
    InputStickerSetID,
)

from relay.domain import MediaRef, MessageBatch, SourceMessage
from relay.queueing import deserialize_message, serialize_message
from relay.telegram_gateway import TelethonGateway


class OfflineUploadClient:
    """Exercise Telethon's actual upload-media construction without network calls."""

    def __init__(self):
        self.uploaded_media = None

    async def upload_file(self, file, **kwargs):
        return InputFile(id=100, parts=1, name=Path(file).name, md5_checksum="0" * 32)

    async def send_file(self, target, file, **kwargs):
        _, self.uploaded_media, _ = await UploadMethods._file_to_media(
            self,
            file,
            mime_type=kwargs["mime_type"],
            attributes=kwargs["attributes"],
            force_document=kwargs["force_document"],
            voice_note=kwargs["voice_note"],
            video_note=kwargs["video_note"],
        )
        return SimpleNamespace(id=8001)


def source_sticker_attributes():
    return [
        DocumentAttributeImageSize(w=512, h=384),
        DocumentAttributeSticker(alt="🦆", stickerset=InputStickerSetID(123, 456)),
        DocumentAttributeFilename("source-sticker.tgs"),
    ]


def test_sticker_dimensions_and_pack_survive_snapshot_serialization():
    raw = SimpleNamespace(
        media=SimpleNamespace(document=SimpleNamespace(attributes=source_sticker_attributes()))
    )
    captured = TelethonGateway._media_attributes(raw)
    message = SourceMessage(
        -1001,
        7,
        datetime(2026, 10, 4, tzinfo=UTC),
        media=MediaRef("snapshot", "frozen.bin", "application/x-tgsticker", 123, captured),
    )

    restored = deserialize_message(serialize_message(message))
    assert restored.media is not None
    assert restored.media.mime_type == "application/x-tgsticker"
    rebuilt = TelethonGateway._to_telethon_media_attributes(restored.media.attributes)
    assert rebuilt == source_sticker_attributes()


@pytest.mark.parametrize(
    ("suffix", "mime_type"),
    [
        (".tgs", "application/x-tgsticker"),
        (".bin", "application/x-tgsticker"),
        (".webp", "image/webp"),
        (".webm", "video/webm"),
        (".png", "image/png"),
    ],
)
async def test_snapshot_sticker_upload_preserves_type_mime_and_dimensions(
    tmp_path, suffix, mime_type
):
    snapshot = tmp_path / ("frozen" + suffix)
    snapshot.write_bytes(b"offline uploaded file placeholder")
    raw = SimpleNamespace(
        media=SimpleNamespace(document=SimpleNamespace(attributes=source_sticker_attributes()))
    )
    captured = TelethonGateway._media_attributes(raw)
    source = SourceMessage(
        -1001,
        7,
        datetime(2026, 10, 4, tzinfo=UTC),
        media=MediaRef("snapshot", str(snapshot), mime_type, 123, captured),
    )
    # Real delivery uses the frozen payload, not the live Telegram media object.
    restored = deserialize_message(serialize_message(source))
    client = OfflineUploadClient()
    gateway = object.__new__(TelethonGateway)
    gateway.client = client

    assert await gateway.send_batch(-2001, MessageBatch(1, -1001, [restored])) == [8001]

    media = client.uploaded_media
    assert isinstance(media, InputMediaUploadedDocument), "sticker must not become a photo"
    assert not media.force_file, "sticker must not be forced into an ordinary document"
    assert media.mime_type == mime_type
    assert next(
        item for item in media.attributes if isinstance(item, DocumentAttributeImageSize)
    ) == DocumentAttributeImageSize(512, 384)
    assert next(
        item for item in media.attributes if isinstance(item, DocumentAttributeSticker)
    ) == DocumentAttributeSticker(alt="🦆", stickerset=InputStickerSetID(123, 456))
    assert (
        next(
            item for item in media.attributes if isinstance(item, DocumentAttributeFilename)
        ).file_name
        == "source-sticker.tgs"
    )
