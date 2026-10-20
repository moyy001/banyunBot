from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from relay.config import Settings
from relay.domain import MediaRef, MessageBatch, SourceMessage
from relay.image_api import ImageApiService
from relay.snapshot_storage import inspect_usage


def image_bytes(color: str) -> bytes:
    output = BytesIO()
    Image.new("RGB", (64, 48), color).save(output, "PNG")
    return output.getvalue()


def service(tmp_path: Path, **limits: int) -> ImageApiService:
    settings = Settings(
        _env_file=None,
        telegram_bot_token="test-token",
        database_url="sqlite+aiosqlite://",
        account_store_path=tmp_path / "accounts/accounts.json",
        media_snapshot_dir=tmp_path / "snapshots",
        snapshot_min_free_bytes=0,
        **limits,
    )
    result = ImageApiService(None, settings)
    result.rules = AsyncMock(return_value=[{"pattern": "old"}])
    result.process = AsyncMock(return_value={"edited": True, "image": b"after"})
    return result


def batch(api: ImageApiService, *, legacy: bool = False) -> MessageBatch:
    root = api.settings.media_snapshot_dir
    source = root / "legacy.png" if legacy else root / "1/message-1/1.png"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"base")
    return MessageBatch(
        1,
        -101,
        [
            SourceMessage(
                -101,
                1,
                datetime.now(UTC),
                text="caption",
                media=MediaRef("snapshot", str(source), "image/png", 4),
            )
        ],
    )


@pytest.mark.asyncio
async def test_edited_output_obeys_task_budget_and_keeps_source(tmp_path):
    api = service(tmp_path, max_task_snapshot_bytes=8)
    source = batch(api)
    with pytest.raises(ValueError, match="MAX_TASK_SNAPSHOT_BYTES"):
        await api.prepare_batch(source)
    assert await asyncio.to_thread(Path(source.messages[0].media.value).read_bytes) == b"base"
    usage = inspect_usage(api.settings.media_snapshot_dir)
    assert usage["used_bytes"] == 4
    assert usage["reserved_bytes"] == 0
    assert not list((api.settings.media_snapshot_dir / "1/image-edits").glob("*.png"))
    assert not list(api.settings.media_snapshot_dir.rglob("*.part"))


@pytest.mark.asyncio
async def test_edited_output_obeys_global_budget_across_tasks(tmp_path):
    api = service(tmp_path, max_total_snapshot_bytes=13)
    other = api.settings.media_snapshot_dir / "2/message-2/2.png"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"other")
    source = batch(api)
    with pytest.raises(ValueError, match="MAX_TOTAL_SNAPSHOT_BYTES"):
        await api.prepare_batch(source)
    assert other.read_bytes() == b"other"
    usage = inspect_usage(api.settings.media_snapshot_dir)
    assert usage["used_bytes"] == 9
    assert usage["reserved_bytes"] == 0


@pytest.mark.asyncio
async def test_repeat_edit_reuses_full_content_hash_without_double_charge(tmp_path):
    api = service(tmp_path, max_task_snapshot_bytes=9, max_total_snapshot_bytes=9)
    source = batch(api)
    first = await api.prepare_batch(source)
    second = await api.prepare_batch(source)
    path = Path(first.messages[0].media.value)
    assert second.messages[0].media.value == str(path)
    assert path.name == "1-" + hashlib.sha256(b"after").hexdigest() + ".png"
    assert path.parent == api.settings.media_snapshot_dir / "1/image-edits"
    assert await asyncio.to_thread(path.read_bytes) == b"after"
    assert first.messages[0].text == "caption"
    assert await asyncio.to_thread(Path(source.messages[0].media.value).read_bytes) == b"base"
    usage = inspect_usage(api.settings.media_snapshot_dir)
    assert usage["used_bytes"] == 9
    assert usage["file_count"] == 2
    assert usage["reserved_bytes"] == 0


@pytest.mark.asyncio
async def test_different_edited_bytes_do_not_overwrite_existing_snapshot(tmp_path):
    api = service(tmp_path)
    api.process.side_effect = [
        {"edited": True, "image": b"after"},
        {"edited": True, "image": b"next!"},
    ]
    source = batch(api)
    first = await api.prepare_batch(source)
    second = await api.prepare_batch(source)
    first_path = Path(first.messages[0].media.value)
    second_path = Path(second.messages[0].media.value)
    assert first_path != second_path
    assert await asyncio.to_thread(first_path.read_bytes) == b"after"
    assert await asyncio.to_thread(second_path.read_bytes) == b"next!"
    assert inspect_usage(api.settings.media_snapshot_dir)["used_bytes"] == 14


@pytest.mark.asyncio
async def test_legacy_source_still_writes_edited_copy_to_managed_task(tmp_path):
    api = service(tmp_path, max_task_snapshot_bytes=5, max_total_snapshot_bytes=5)
    source = batch(api, legacy=True)
    result = await api.prepare_batch(source)
    path = Path(result.messages[0].media.value)
    assert path.parent == api.settings.media_snapshot_dir / "1/image-edits"
    assert await asyncio.to_thread(Path(source.messages[0].media.value).read_bytes) == b"base"
    assert inspect_usage(api.settings.media_snapshot_dir)["used_bytes"] == 5


@pytest.mark.asyncio
async def test_ocr_cache_respects_minimum_free_disk_without_charging_task(tmp_path, monkeypatch):
    api = service(tmp_path)
    api.settings.snapshot_min_free_bytes = 100
    api._post = AsyncMock(return_value={"choices": [{"message": {"content": "old"}}]})
    monkeypatch.setattr(
        "relay.snapshot_storage.shutil.disk_usage", lambda _path: SimpleNamespace(free=100)
    )
    with pytest.raises(OSError, match="disk"):
        await api.recognize(image_bytes("white"), await api.store.load())
    assert not list(api.root.glob("*.json"))
    monkeypatch.setattr(
        "relay.snapshot_storage.shutil.disk_usage", lambda _path: SimpleNamespace(free=100_000)
    )
    assert await api.recognize(image_bytes("white"), await api.store.load()) == "old"
    assert len(list(api.root.glob("*.json"))) == 1
    assert inspect_usage(api.settings.media_snapshot_dir)["used_bytes"] == 0


@pytest.mark.asyncio
async def test_shared_edit_cache_is_disk_guarded_but_excluded_from_snapshot_totals(tmp_path):
    api = service(tmp_path, max_task_snapshot_bytes=1, max_total_snapshot_bytes=1)
    api.recognize = AsyncMock(side_effect=["old", "new"])
    api._post = AsyncMock(
        return_value={
            "output": {
                "choices": [
                    {"message": {"content": [{"image": "https://test.aliyuncs.com/edit.png"}]}}
                ]
            }
        }
    )
    api._download = AsyncMock(return_value=image_bytes("blue"))
    result = await ImageApiService.process(
        api,
        image_bytes("white"),
        [{"pattern": "old", "action": "replace_text", "replacement": "new"}],
        preview=True,
    )
    assert result["edited"] is True
    assert result["path"].is_file()
    assert inspect_usage(api.settings.media_snapshot_dir)["used_bytes"] == 0
