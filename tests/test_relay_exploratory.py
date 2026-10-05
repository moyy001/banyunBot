from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from relay.content_policy import apply_content_policy, utf16_length, validate_content_settings
from relay.domain import MediaRef, MessageBatch, SourceMessage, TextEntity
from relay.queueing import materialize_batch

NOW = datetime(2026, 10, 3, tzinfo=UTC)


@pytest.mark.parametrize("kind", ["MessageEntityMentionName", "InputMessageEntityMentionName"])
def test_replaced_line_does_not_link_new_copy_to_the_old_named_user(kind):
    original = "😀联系旧用户\n正文 🚀"
    batch = MessageBatch(
        1,
        -1001,
        [
            SourceMessage(
                -1001,
                1,
                NOW,
                text=original,
                entities=[
                    TextEntity(kind, utf16_length("😀联系"), 3, {"user_id": 99}),
                    TextEntity("MessageEntityBold", 0, utf16_length("😀联系旧用户")),
                    TextEntity(
                        "MessageEntityCustomEmoji",
                        utf16_length("😀联系旧用户\n正文 "),
                        2,
                        {"document_id": 123},
                    ),
                ],
            )
        ],
    )
    result = apply_content_policy(
        batch,
        validate_content_settings(
            {"line_rules": [{"pattern": "旧用户", "replacement": "我的公告"}]}
        ),
        [],
    )
    post = result.batch.messages[0]
    assert not result.filtered
    assert post.text == "我的公告\n正文 🚀"
    assert post.entities == [
        TextEntity("MessageEntityBold", 0, utf16_length("我的公告\n")),
        TextEntity(
            "MessageEntityCustomEmoji",
            utf16_length("我的公告\n正文 "),
            2,
            {"document_id": 123},
        ),
    ]
    assert batch.messages[0].text == original
    assert batch.messages[0].entities[0].data == {"user_id": 99}


class SnapshotGateway:
    def __init__(self):
        self.downloads: list[tuple[int, int]] = []

    async def download_media_to(self, message, destination, max_bytes):
        self.downloads.append((message.chat_id, message.message_id))
        payload = bytes([message.message_id]) * 8
        assert len(payload) <= max_bytes
        destination.write_bytes(payload)
        return len(payload)


def album(task_id=1, source_chat_id=-1001):
    return MessageBatch(
        task_id,
        source_chat_id,
        [
            SourceMessage(
                source_chat_id,
                number,
                NOW,
                text="标题" if number == 1 else None,
                grouped_id=99,
                media=MediaRef("telegram", object(), "image/jpeg", 8),
            )
            for number in [1, 2]
        ],
    )


async def test_full_snapshot_directory_can_reuse_an_album_without_redownload(tmp_path):
    gateway = SnapshotGateway()
    original = album()
    first = await materialize_batch(
        gateway, original, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=16
    )
    assert gateway.downloads == [(-1001, 1), (-1001, 2)]
    repeated = await materialize_batch(
        gateway, original, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=16
    )
    assert gateway.downloads == [(-1001, 1), (-1001, 2)]
    assert [item.media.value for item in repeated.messages] == [
        item.media.value for item in first.messages
    ]
    assert [
        await asyncio.to_thread(Path(item.media.value).read_bytes) for item in repeated.messages
    ] == [
        b"\x01" * 8,
        b"\x02" * 8,
    ]


async def test_frozen_media_reuse_ignores_later_source_file_size(tmp_path):
    gateway = SnapshotGateway()
    original = album()
    frozen = await materialize_batch(
        gateway, original, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=16
    )
    edited = MessageBatch(
        original.task_id,
        original.source_chat_id,
        [replace(item, media=replace(item.media, size_bytes=1000)) for item in original.messages],
    )
    reused = await materialize_batch(
        gateway, edited, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=16
    )
    assert gateway.downloads == [(-1001, 1), (-1001, 2)]
    assert [
        await asyncio.to_thread(Path(item.media.value).read_bytes) for item in reused.messages
    ] == [await asyncio.to_thread(Path(item.media.value).read_bytes) for item in frozen.messages]
    assert [item.media.size_bytes for item in reused.messages] == [8, 8]


async def test_reusing_one_binding_snapshot_does_not_relax_other_binding_limits(tmp_path):
    gateway = SnapshotGateway()
    await materialize_batch(
        gateway, album(), tmp_path, max_media_bytes=16, max_task_snapshot_bytes=16
    )
    with pytest.raises(ValueError, match="MAX_TASK_SNAPSHOT_BYTES"):
        await materialize_batch(
            gateway,
            album(task_id=2, source_chat_id=-1002),
            tmp_path,
            max_media_bytes=16,
            max_task_snapshot_bytes=8,
        )
    assert gateway.downloads == [(-1001, 1), (-1001, 2), (-1002, 1)]
    assert len(list((tmp_path / "1").rglob("*.jpg"))) == 2
    assert len(list((tmp_path / "2").rglob("*.jpg"))) == 1


class OverlappingDownloadGateway:
    """Emulate the gateway's shared .part destination and an asynchronous download."""

    def __init__(self):
        self.downloads: list[int] = []
        self.entered = asyncio.Event()
        self.second_entered = asyncio.Event()
        self.release = asyncio.Event()

    async def download_media_to(self, message, destination, max_bytes):
        self.downloads.append(message.message_id)
        partial = destination.with_name(destination.name + ".part")
        partial.unlink(missing_ok=True)
        partial.write_bytes(b"")
        self.entered.set()
        if len(self.downloads) >= 2:
            self.second_entered.set()
        await self.release.wait()
        payload = bytes([message.message_id]) * 8
        assert len(payload) <= max_bytes
        partial.write_bytes(payload)
        size = partial.stat().st_size
        partial.replace(destination)
        return size


async def test_live_and_gap_discovery_share_one_snapshot_download(tmp_path):
    gateway = OverlappingDownloadGateway()
    batch = album()
    first = asyncio.create_task(
        materialize_batch(gateway, batch, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=16)
    )
    await gateway.entered.wait()
    second = asyncio.create_task(
        materialize_batch(gateway, batch, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=16)
    )
    try:
        # Give the second discovery a chance to reach the download while the first
        # is suspended; the lock should keep it waiting instead.
        await asyncio.wait_for(gateway.second_entered.wait(), timeout=0.1)
    except TimeoutError:
        pass
    finally:
        gateway.release.set()
    frozen_first, frozen_second = await asyncio.gather(first, second)
    assert gateway.downloads == [1, 2]
    assert [item.media.value for item in frozen_first.messages] == [
        item.media.value for item in frozen_second.messages
    ]


async def test_concurrent_new_batches_cannot_bypass_one_task_snapshot_limit(tmp_path):
    gateway = OverlappingDownloadGateway()
    batch = album()
    first_batch = MessageBatch(1, -1001, [replace(batch.messages[0], grouped_id=None)])
    second_batch = MessageBatch(1, -1001, [replace(batch.messages[1], grouped_id=None)])
    first = asyncio.create_task(
        materialize_batch(
            gateway, first_batch, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=8
        )
    )
    await gateway.entered.wait()
    second = asyncio.create_task(
        materialize_batch(
            gateway, second_batch, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=8
        )
    )
    try:
        await asyncio.wait_for(gateway.second_entered.wait(), timeout=0.1)
    except TimeoutError:
        pass
    finally:
        gateway.release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(results[0], MessageBatch)
    assert isinstance(results[1], ValueError)
    assert "MAX_TASK_SNAPSHOT_BYTES" in str(results[1])
    assert gateway.downloads == [1]
    assert sum(item.stat().st_size for item in (tmp_path / "1").rglob("*.jpg")) == 8


async def test_independent_binding_snapshots_can_still_download_in_parallel(tmp_path):
    gateway = OverlappingDownloadGateway()
    first_batch = album()
    other_batch = album(task_id=2, source_chat_id=-1002)
    first = asyncio.create_task(
        materialize_batch(
            gateway, first_batch, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=16
        )
    )
    await gateway.entered.wait()
    other = asyncio.create_task(
        materialize_batch(
            gateway, other_batch, tmp_path, max_media_bytes=16, max_task_snapshot_bytes=16
        )
    )
    try:
        # Both bindings reach the gateway before either download can complete.
        await asyncio.wait_for(gateway.second_entered.wait(), timeout=2)
        assert gateway.downloads == [1, 1]
    finally:
        gateway.release.set()
    first_result, other_result = await asyncio.gather(first, other)
    assert all(
        [await asyncio.to_thread(Path(item.media.value).is_file) for item in first_result.messages]
    )
    assert all(
        [await asyncio.to_thread(Path(item.media.value).is_file) for item in other_result.messages]
    )
    assert first_result.task_id != other_result.task_id
