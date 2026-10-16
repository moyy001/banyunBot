from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.admin_web import create_admin_app
from relay.authorization_models import (
    CommercialGrant,
    DailyPostUsage,
    DeliveryQuotaReservation,
    TaskOwnership,
)
from relay.config import Settings
from relay.domain import BatchPhase, BatchStatus, MediaRef, MessageBatch, SourceMessage, TaskStatus
from relay.image_api import (
    ImageApiError,
    ImageApiService,
    ImageApiStore,
    _canonical,
    _restore_size,
    can_edit_media,
    cleanup_image_api_cache,
    rule_options,
)
from relay.models import AuditLog, Base, DeliveryOperation, DetectorRule, RelayBatch, RelayTask
from relay.queueing import BatchQueueRepository, deserialize_message
from relay.scheduler import PersistentTaskScheduler, SchedulerResult

NOW = datetime.now(UTC)
KEY = "test-only-api-key"
RULE = {"pattern": "旧标识", "action": "replace_text", "replacement": "新标识"}


def picture(color="white", size=(640, 480)):
    output = BytesIO()
    Image.new("RGB", size, color).save(output, "PNG")
    return output.getvalue()


class LocalDatabase:
    def __init__(self, factory):
        self.factory = factory

    @asynccontextmanager
    async def session(self):
        async with self.factory() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise


@pytest.fixture
async def environment(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'image.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    database = LocalDatabase(async_sessionmaker(engine, expire_on_commit=False))
    settings = Settings(
        _env_file=None,
        telegram_bot_token="test-token",
        database_url="sqlite+aiosqlite://",
        account_store_path=tmp_path / "accounts/accounts.json",
        media_snapshot_dir=tmp_path / "snapshots",
        admin_user_ids_raw="7",
    )
    service = ImageApiService(database, settings)
    await service.store.save({"api_key": KEY, "enabled": True})
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-101,
            source_title="来源",
            target_chat_id=-202,
            target_title="接收",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(task)
        await session.flush()
        task_id = task.id
    yield SimpleNamespace(
        database=database, settings=settings, service=service, task_id=task_id, tmp_path=tmp_path
    )
    await engine.dispose()


def mock_provider(service, *, result_text="新标识"):
    async def post(options, path, body):
        if "chat/completions" in path:
            image = base64.b64decode(
                body["messages"][0]["content"][0]["image_url"]["url"].split(",", 1)[1]
            )
            with Image.open(BytesIO(image)) as decoded:
                text = (
                    "旧 标识"
                    if decoded.getpixel((1, 1))[2] > 240 and decoded.getpixel((1, 1))[0] > 240
                    else result_text
                )
            return {"choices": [{"message": {"content": text}}]}
        return {
            "output": {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"image": "https://result.oss-cn-beijing.aliyuncs.com/test.png"}
                            ]
                        }
                    }
                ]
            }
        }

    service._post = AsyncMock(side_effect=post)
    service._download = AsyncMock(return_value=picture("blue"))


async def add_rule(env, *, enabled=True, action="replace_text"):
    async with env.database.session() as session:
        row = DetectorRule(
            task_id=env.task_id,
            detector="ocr",
            pattern="旧标识",
            options={"action": action, "replacement": "新标识"},
            enabled=enabled,
        )
        session.add(row)
        await session.flush()
        return row.id


async def queued_picture(env, count=1):
    env.settings.media_snapshot_dir.mkdir(parents=True, exist_ok=True)
    messages = []
    for number in range(1, count + 1):
        path = env.settings.media_snapshot_dir / f"image-{number}.png"
        path.write_bytes(picture())
        messages.append(
            SourceMessage(
                -101,
                number,
                NOW,
                text="原文说明",
                grouped_id=77 if count > 1 else None,
                media=MediaRef("snapshot", str(path), "image/png"),
            )
        )
    batch = MessageBatch(env.task_id, -101, messages)
    async with env.database.session() as session:
        row = await BatchQueueRepository(session).enqueue(batch, BatchPhase.LIVE)
        return row.id, batch


async def test_config_never_returns_key_and_preserves_it_on_partial_save(environment):
    store = environment.service.store
    public = await store.save({"daily_limit": 8, "enabled": False})
    assert KEY not in json.dumps(public)
    assert public["api_key_configured"] is True
    assert (await store.load()).api_key == KEY
    restored = ImageApiStore(environment.settings)
    assert (await restored.load()).daily_limit == 8
    cleared = await store.save({"clear_api_key": True})
    assert cleared["enabled"] is False and cleared["api_key_configured"] is False
    with pytest.raises(ValueError, match="Key"):
        await store.save({"enabled": True})


@pytest.mark.parametrize(
    "key", ["test-only-secret\ninjected", "test only secret", "test-only-密钥"]
)
async def test_api_key_rejects_unsafe_header_characters_without_echoing_it(environment, key):
    with pytest.raises(ValueError) as caught:
        await environment.service.store.save({"api_key": key})
    assert key not in str(caught.value)
    assert (await environment.service.store.load()).api_key == KEY
    options = replace(await environment.service.store.load(), api_key=key)
    with pytest.raises(ImageApiError) as caught:
        await environment.service._post(options, "/unused", {})
    assert key not in str(caught.value)


@pytest.mark.parametrize(
    "payload",
    [
        {"region": "bad"},
        {"workspace": "http://localhost"},
        {"daily_limit": True},
        {"edit_model": "bad"},
        {"enabled": "true"},
    ],
)
async def test_invalid_configuration_is_not_saved(environment, payload):
    before = await environment.service.store.load()
    with pytest.raises(ValueError):
        await environment.service.store.save(payload)
    assert await environment.service.store.load() == before


async def test_daily_call_limit_is_atomic_and_persistent(environment):
    results = await asyncio.gather(
        *(environment.service.store.reserve_call(2) for _ in range(8)), return_exceptions=True
    )
    assert sum(isinstance(item, ImageApiError) for item in results) == 6
    assert (await environment.service.store.status())["daily_used"] == 2
    with pytest.raises(ImageApiError, match="上限"):
        await ImageApiStore(environment.settings).reserve_call(2)


async def test_edit_cache_and_preview_reuse_rules_without_rule_id(environment):
    mock_provider(environment.service)
    first = await environment.service.process(picture(), [RULE], preview=True)
    assert first["edited"] and first["verified"]
    assert environment.service._post.await_count == 3
    result = await environment.service.process(picture(), [{"id": 5, **RULE}])
    assert result["image"] == first["image"]
    assert environment.service._post.await_count == 3
    assert result["path"].is_file()
    assert Image.open(BytesIO(result["image"])).size == (640, 480)


async def test_no_match_does_not_call_editor(environment):
    mock_provider(environment.service)
    result = await environment.service.process(picture(), [{**RULE, "pattern": "不匹配"}])
    assert result["image"] == picture() and not result["edited"]
    assert environment.service._post.await_count == 1
    environment.service._download.assert_not_awaited()


@pytest.mark.parametrize("recognized", ["旧标识 新标识", "没有完整结果"])
async def test_unverified_result_preview_visible_but_delivery_blocked(environment, recognized):
    mock_provider(environment.service, result_text=recognized)
    result = await environment.service.process(picture(), [RULE], preview=True)
    assert result["image"] and result["warning"] and not result["verified"]
    assert not result["path"].exists()
    with pytest.raises(ImageApiError, match="阻止发送"):
        await environment.service.process(picture(), [RULE])


async def test_erase_rule_checks_old_text_is_gone(environment):
    mock_provider(environment.service, result_text="")
    result = await environment.service.process(
        picture(), [{**RULE, "action": "erase_text", "replacement": ""}]
    )
    assert result["edited"] and result["verified"]


async def test_disabled_api_blocks_edit_but_allows_explicit_preview(environment):
    mock_provider(environment.service)
    await environment.service.store.save({"enabled": False})
    with pytest.raises(ImageApiError, match="尚未启用"):
        await environment.service.process(picture(), [RULE])
    environment.service._post.assert_not_awaited()
    assert (await environment.service.process(picture(), [RULE], preview=True))["edited"]


async def test_album_keeps_original_order_caption_and_original_files(environment):
    mock_provider(environment.service)
    await add_rule(environment)
    _, batch = await queued_picture(environment, 2)
    result = await environment.service.prepare_batch(batch)
    assert [m.message_id for m in result.messages] == [1, 2]
    assert [m.grouped_id for m in result.messages] == [77, 77]
    assert [m.text for m in result.messages] == ["原文说明", "原文说明"]
    assert result.messages[0].media.value != batch.messages[0].media.value
    assert environment.service._post.await_count == 3
    for message in batch.messages:
        assert message.media is not None
        assert await asyncio.to_thread(Path(message.media.value).read_bytes) == picture()


async def test_sticker_and_non_image_are_not_edited(environment):
    await add_rule(environment)
    media = MediaRef(
        "snapshot",
        "/missing/sticker.webp",
        "image/webp",
        attributes=[{"kind": "DocumentAttributeSticker"}],
    )
    assert not can_edit_media(media)
    batch = MessageBatch(environment.task_id, -101, [SourceMessage(-101, 1, NOW, media=media)])
    assert (await environment.service.prepare_batch(batch)).messages[0] is batch.messages[0]


@pytest.mark.parametrize(
    "url",
    [
        "http://result.aliyuncs.com/x",
        "https://localhost/x",
        "https://evil.example/x",
        "https://u:p@result.aliyuncs.com/x",
        "https://result.aliyuncs.com:444/x",
    ],
)
async def test_result_download_rejects_unsafe_hosts_before_network(environment, url):
    with pytest.raises(ImageApiError):
        await environment.service._download(url, await environment.service.store.load())


def test_invalid_image_and_changed_aspect_ratio_are_rejected():
    with pytest.raises(ImageApiError):
        _canonical(b"not-image")
    with pytest.raises(ImageApiError, match="比例"):
        _restore_size(picture(size=(640, 640)), (640, 480))


def test_rule_edit_options_require_ocr_and_nonempty_replacement():
    for detector, value in [
        ("logo", {"action": "erase_text"}),
        ("ocr", {"action": "replace_text"}),
        ("ocr", {"action": "bad"}),
    ]:
        with pytest.raises(ValueError):
            rule_options(detector, value)


async def scheduler_for(env, *, prepare=None):
    api = env.service
    if prepare is not None:
        api.prepare_batch = prepare
    sent = []

    async def deliver(task, batch, replacement_rules, detector_rules, **kwargs):
        sent.append(kwargs["prepared_batch"])
        return [900 + m.message_id for m in batch.messages]

    processor = SimpleNamespace(image_api=api, deliver=deliver, settings=env.settings)
    return PersistentTaskScheduler(env.database, processor), sent


async def test_scheduler_records_actual_edited_payload_for_readback(environment):
    mock_provider(environment.service)
    await add_rule(environment)
    row_id, _ = await queued_picture(environment, 2)
    scheduler, sent = await scheduler_for(environment)
    assert await scheduler.run_once(environment.task_id, [], {}) == SchedulerResult.SENT
    async with environment.database.session() as session:
        row = await session.get(RelayBatch, row_id)
        expected = [deserialize_message(item) for item in row.delivered_payload]
        assert expected[0].media.value == sent[0].messages[0].media.value
        assert row.status == BatchStatus.SUCCESS and row.attempt_count == 1


async def test_api_failure_is_not_ambiguous_and_never_calls_telegram(environment):
    await add_rule(environment)
    row_id, _ = await queued_picture(environment)
    scheduler, sent = await scheduler_for(
        environment, prepare=AsyncMock(side_effect=ImageApiError("API 限流"))
    )
    assert await scheduler.run_once(environment.task_id, [], {}) == SchedulerResult.BLOCKED
    assert not sent
    async with environment.database.session() as session:
        row = await session.get(RelayBatch, row_id)
        assert row.status == BatchStatus.FAILED and row.error_code == "IMAGE_API_FAILED"
        assert row.attempt_count == 0 and row.sending_started_at is None
        assert await session.scalar(select(DeliveryOperation)) is None


async def test_image_api_failure_releases_customer_post_quota_without_counting_success(environment):
    await add_rule(environment)
    await queued_picture(environment)
    async with environment.database.session() as session:
        session.add(
            CommercialGrant(
                user_id=9, label="测试客户", enabled=True, max_tasks=1, daily_post_limit=1
            )
        )
        session.add(TaskOwnership(task_id=environment.task_id, user_id=9))
    scheduler, sent = await scheduler_for(
        environment, prepare=AsyncMock(side_effect=ImageApiError("API 限流"))
    )
    assert await scheduler.run_once(environment.task_id, [], {}) == SchedulerResult.BLOCKED
    assert not sent
    async with environment.database.session() as session:
        usage = await session.scalar(select(DailyPostUsage).where(DailyPostUsage.user_id == 9))
        reservation = await session.scalar(select(DeliveryQuotaReservation))
        assert usage.successful_posts == 0 and usage.reserved_posts == 0
        assert reservation.state == "released"


async def test_pause_cancels_slow_edit_before_any_telegram_send(environment):
    await add_rule(environment)
    row_id, _ = await queued_picture(environment)
    async with environment.database.session() as session:
        session.add(
            CommercialGrant(user_id=9, label="暂停测试客户", enabled=True, daily_post_limit=1)
        )
        session.add(TaskOwnership(task_id=environment.task_id, user_id=9))
    started, stopped = asyncio.Event(), asyncio.Event()

    async def prepare(batch):
        started.set()
        await asyncio.Event().wait()
        return batch

    scheduler, sent = await scheduler_for(environment, prepare=prepare)
    operation = asyncio.create_task(
        scheduler.run_once(environment.task_id, [], {}, stop_event=stopped)
    )
    await asyncio.wait_for(started.wait(), 2)
    stopped.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(operation, 2)
    assert not sent
    async with environment.database.session() as session:
        row = await session.get(RelayBatch, row_id)
        assert row.status == BatchStatus.QUEUED and row.error_code is None
        usage = await session.scalar(select(DailyPostUsage).where(DailyPostUsage.user_id == 9))
        reservation = await session.scalar(select(DeliveryQuotaReservation))
        assert usage.successful_posts == 0 and usage.reserved_posts == 0
        assert reservation.state == "released"


async def test_web_configuration_requires_auth_and_csrf_and_masks_key(environment):
    supervisor = SimpleNamespace(
        processor=SimpleNamespace(image_api=environment.service), runtimes={}
    )
    app = create_admin_app(
        environment.database,
        supervisor,
        SimpleNamespace(),
        token="a" * 32,
        settings=environment.settings,
    )
    client = TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True))
    await client.start_server()
    try:
        assert (await client.get("/admin/api/image-api/config")).status == 401
        response = await client.post(
            "/admin/login", data={"token": "a" * 32}, headers={"Accept": "application/json"}
        )
        csrf = (await response.json())["csrf"]
        assert (
            await client.post("/admin/api/image-api/config", json={"api_key": "test-other-key"})
        ).status == 403
        changed = await client.post(
            "/admin/api/image-api/config",
            json={"api_key": "test-other-key", "enabled": False},
            headers={"X-Relay-CSRF": csrf},
        )
        assert changed.status == 200
        assert "test-other-key" not in await changed.text()
        public = await client.get("/admin/api/image-api/config")
        assert "test-other-key" not in await public.text()
        async with environment.database.session() as session:
            audit = await session.scalar(
                select(AuditLog).where(AuditLog.action == "web.image_api_config")
            )
            assert "test-other-key" not in json.dumps(audit.after)
    finally:
        await client.close()


def test_cache_cleanup_only_removes_own_expired_files(tmp_path):
    import os

    cache = tmp_path / ".image-api"
    cache.mkdir()
    old = cache / ("a" * 64 + ".png")
    old.write_bytes(picture())
    os.utime(old, (0, 0))
    unrelated = cache / "keep.png"
    unrelated.write_bytes(picture())
    assert cleanup_image_api_cache(tmp_path, NOW - timedelta(days=7)) == 1
    assert unrelated.exists()


@pytest.mark.parametrize("status", [200, 401, 429])
async def test_http_adapter_assembles_streamed_json_and_hides_upstream_errors(
    environment, monkeypatch, status
):
    payload = json.dumps({"choices": [{"message": {"content": "识别文字"}}], "echo": KEY}).encode()
    captured = []

    class Response:
        def __init__(self):
            self.status = status
            self.content = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def iter_chunked(self, size):
            for offset in range(0, len(payload), 3):
                yield payload[offset : offset + 3]

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def post(self, url, **kwargs):
            captured.append((url, kwargs))
            return Response()

    monkeypatch.setattr("relay.image_api.aiohttp.ClientSession", Session)
    options = await environment.service.store.load()
    if status == 200:
        result = await environment.service._post(
            options, "/compatible-mode/v1/chat/completions", {"model": options.ocr_model}
        )
        assert result["choices"][0]["message"]["content"] == "识别文字"
    else:
        with pytest.raises(ImageApiError) as caught:
            await environment.service._post(options, "/compatible-mode/v1/chat/completions", {})
        assert KEY not in str(caught.value)
    assert captured[0][1]["allow_redirects"] is False
    assert captured[0][1]["headers"]["Authorization"] == "Bearer " + KEY


async def test_http_timeout_is_bounded_and_operator_error_is_safe(environment, monkeypatch):
    class Session:
        def __init__(self, **kwargs):
            assert kwargs["timeout"].total == 180

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def post(self, *args, **kwargs):
            raise TimeoutError(KEY)

    monkeypatch.setattr("relay.image_api.aiohttp.ClientSession", Session)
    with pytest.raises(ImageApiError) as caught:
        await environment.service._post(await environment.service.store.load(), "/test", {})
    assert "超时" in str(caught.value) and KEY not in str(caught.value)


async def test_preview_uses_draft_rule_without_saving_or_sending(environment):
    mock_provider(environment.service)
    supervisor = SimpleNamespace(
        processor=SimpleNamespace(image_api=environment.service), runtimes={}
    )
    client = TestClient(
        TestServer(
            create_admin_app(
                environment.database,
                supervisor,
                SimpleNamespace(),
                token="a" * 32,
                settings=environment.settings,
            )
        ),
        cookie_jar=CookieJar(unsafe=True),
    )
    await client.start_server()
    try:
        response = await client.post(
            "/admin/login", data={"token": "a" * 32}, headers={"Accept": "application/json"}
        )
        csrf = (await response.json())["csrf"]
        response = await client.post(
            f"/admin/api/tasks/{environment.task_id}/image-preview",
            json={"image": base64.b64encode(picture()).decode(), "rule": RULE},
            headers={"X-Relay-CSRF": csrf},
        )
        assert response.status == 200
        result = await response.json()
        assert result["edited"] and result["verified"] and result["image"]
        assert KEY not in json.dumps(result)
        async with environment.database.session() as session:
            assert await session.scalar(select(DetectorRule)) is None
            assert await session.scalar(select(RelayBatch)) is None
    finally:
        await client.close()
