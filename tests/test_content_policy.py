from __future__ import annotations

import asyncio
import importlib.util
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.content_admin import register_content_routes
from relay.content_policy import (
    ContentPolicyError,
    apply_content_policy,
    entity_payload,
    load_content_settings,
    parse_entities,
    save_content_settings,
    utf16_length,
    validate_content_settings,
)
from relay.detectors import DetectionPipeline
from relay.domain import (
    AuditStatus,
    BatchPhase,
    BatchStatus,
    HistoryPacingMode,
    MediaRef,
    MessageBatch,
    RuleKind,
    SourceMessage,
    TaskStatus,
    TextEntity,
)
from relay.models import Base, DeliveryOperation, RelayBatch, RelayTask
from relay.processing import BatchProcessor
from relay.queueing import BatchQueueRepository
from relay.reconciliation import RelayReconciler
from relay.rules import ReplacementRule
from relay.scheduler import PersistentTaskScheduler, SchedulerResult

NOW = datetime(2026, 10, 2, tzinfo=UTC)


def message(text: str | None, message_id: int = 1, **kwargs) -> SourceMessage:
    return SourceMessage(-1001, message_id, NOW, text=text, **kwargs)


def transform(text: str | None, settings=None, rules=None, **kwargs):
    return apply_content_policy(
        MessageBatch(1, -1001, [message(text, **kwargs)]),
        validate_content_settings(settings or {}),
        rules or [],
    )


def test_default_policy_preserves_media_caption_entities_and_empty_caption():
    text = "标题 😀 链接"
    entities = [TextEntity("MessageEntityCustomEmoji", 3, 2, {"document_id": 123})]
    result = transform(text, entities=entities)
    assert result.batch.messages[0].text == text
    assert result.batch.messages[0].entities == entities
    assert not result.filtered
    result = transform(None, media=MediaRef("snapshot", "image.jpg", "image/jpeg"))
    assert result.batch.messages[0].text is None
    assert not result.filtered


def test_filters_check_original_before_deletion_replacement_and_suffix():
    result = transform(
        "原广告",
        {
            "filter_mode": "block",
            "blocked_words": ["广告"],
            "line_rules": [{"pattern": "广告", "replacement": "正常", "enabled": True}],
            "suffix_enabled": True,
            "suffix_text": "自己的 https://example.com 广告",
        },
        [ReplacementRule(RuleKind.PLAIN, "广告", "")],
    )
    assert result.filtered and "屏蔽词" in result.reason
    result = transform(
        "正常帖子",
        {
            "filter_mode": "block",
            "blocked_words": ["广告"],
            "block_links": True,
            "suffix_enabled": True,
            "suffix_text": "自己的 https://example.com 广告",
        },
    )
    assert not result.filtered
    assert result.batch.messages[0].text.endswith("https://example.com 广告")


def test_trigger_words_are_or_and_case_switch_is_respected():
    assert not transform(
        "aBc", {"filter_mode": "trigger", "trigger_words": ["ABC", "其他"]}
    ).filtered
    assert transform(
        "aBc",
        {
            "filter_mode": "trigger",
            "trigger_words": ["ABC"],
            "ignore_case": False,
        },
    ).filtered
    with pytest.raises(ContentPolicyError, match="过滤模式"):
        validate_content_settings({"filter_mode": "block,trigger"})
    with pytest.raises(ContentPolicyError, match="触发词"):
        validate_content_settings({"filter_mode": "trigger"})


@pytest.mark.parametrize(
    "text",
    [
        "http://example.com",
        "example.org/path",
        "WWW.EXAMPLE.COM",
        "example.co.uk/news",
        "example.edu",
        "example.中国",
        "example.xn--fiqs8s",
    ],
)
def test_block_links_detects_visible_links(text):
    assert transform(text, {"block_links": True}).filtered


@pytest.mark.parametrize(
    "url",
    [
        "https://t.me/channel/3",
        "http://telegram.me/+invite",
        "telegram.dog/name",
        "T.ME/name",
        "https://TELEGRAM.DOG/name",
        "tg://resolve?domain=channel",
    ],
)
def test_block_links_preserves_telegram_links_for_visible_and_hidden_entities(url):
    assert not transform(f"正文 {url}", {"block_links": True}).filtered
    assert not transform(
        url,
        {"block_links": True},
        entities=[TextEntity("MessageEntityUrl", 0, utf16_length(url))],
    ).filtered
    assert not transform(
        "点这里",
        {"block_links": True},
        entities=[TextEntity("MessageEntityTextUrl", 0, 3, {"url": url})],
    ).filtered


@pytest.mark.parametrize(
    "url",
    [
        "https://t.me.evil.com/channel",
        "https://telegram.me.evil.com/name",
        "https://eviltelegram.dog/name",
        "https://t.me@evil.example/name",
        "https://sub.t.me/name",
    ],
)
def test_telegram_link_exemption_requires_actual_exact_host(url):
    assert transform(url, {"block_links": True}).filtered
    assert transform(
        "https://t.me/channel",
        {"block_links": True},
        entities=[TextEntity("MessageEntityTextUrl", 0, 20, {"url": url})],
    ).filtered


def test_mixed_external_and_telegram_links_filter_entire_original_post():
    result = transform(
        "https://t.me/channel https://outside.example",
        {"block_links": True},
        rules=[ReplacementRule(RuleKind.PLAIN, "outside.example", "t.me/channel")],
    )
    assert result.filtered and "链接" in result.reason


def test_remove_mentions_keeps_adjacent_body_email_and_url_usernames():
    source = (
        "前@alice后 @Bob_99， @x!\n"
        "mail@example.com x+@example.com 用户@example.com\n"
        "https://site.example/@alice?q=@other t.me/@bob"
    )
    assert transform(source).batch.messages[0].text == source
    post = transform(source, {"remove_mentions": True}).batch.messages[0]
    assert post.text == (
        "前后 ， !\n"
        "mail@example.com x+@example.com 用户@example.com\n"
        "https://site.example/@alice?q=@other t.me/@bob"
    )


@pytest.mark.parametrize(
    "kind", ["MessageEntityMention", "MessageEntityMentionName", "InputMessageEntityMentionName"]
)
def test_remove_username_entities_remaps_surrounding_utf16_formats(kind):
    source = "😀前用户昵称后 🚀"
    result = transform(
        source,
        {"remove_mentions": True},
        entities=[
            TextEntity(kind, utf16_length("😀前"), 4, {"user_id": 99}),
            TextEntity("MessageEntityBold", 2, utf16_length("前用户昵称后")),
            TextEntity(
                "MessageEntityCustomEmoji",
                utf16_length("😀前用户昵称后 "),
                2,
                {"document_id": 123},
            ),
        ],
    )
    post = result.batch.messages[0]
    assert post.text == "😀前后 🚀"
    assert post.entities == [
        TextEntity("MessageEntityBold", 2, 2),
        TextEntity("MessageEntityCustomEmoji", 5, 2, {"document_id": 123}),
    ]


def test_remove_mentions_uses_original_filter_and_does_not_remove_own_suffix():
    assert transform(
        "@source", {"remove_mentions": True, "filter_mode": "block", "blocked_words": ["@source"]}
    ).filtered
    result = transform(
        "来源 @source",
        {"remove_mentions": True, "suffix_text": "@my_channel", "suffix_enabled": True},
    )
    assert result.batch.messages[0].text == "来源 \n\n@my_channel"
    assert transform("@source", {"remove_mentions": True}).filtered
    assert transform(" @source \n", {"remove_mentions": True}).filtered


def test_remove_mentions_applies_to_every_album_caption_and_suffix_only_once():
    batch = MessageBatch(
        1,
        -1001,
        [
            message("甲@first", 1, grouped_id=9, media=MediaRef("snapshot", "a.jpg")),
            message("乙@second", 2, grouped_id=9, media=MediaRef("snapshot", "b.jpg")),
        ],
    )
    result = apply_content_policy(
        batch,
        validate_content_settings(
            {"remove_mentions": True, "suffix_enabled": True, "suffix_text": "@own"}
        ),
        [],
    )
    assert [item.text for item in result.batch.messages] == ["甲\n\n@own", "乙"]
    assert not result.filtered


def test_remove_mentions_rejects_non_boolean_toggle_and_malformed_entity():
    with pytest.raises(ContentPolicyError, match="remove_mentions"):
        validate_content_settings({"remove_mentions": 1})
    with pytest.raises(ContentPolicyError, match="UTF-16"):
        transform(
            "😀正文",
            {"remove_mentions": True},
            entities=[TextEntity("MessageEntityMentionName", 1, 2, {"user_id": 99})],
        )


def test_hidden_hyperlink_filters_entire_album_without_splitting_members():
    messages = [
        message("正常", 1, grouped_id=99),
        message(
            "点这里",
            2,
            grouped_id=99,
            entities=[TextEntity("MessageEntityTextUrl", 0, 3, {"url": "https://example.com"})],
        ),
    ]
    result = apply_content_policy(
        MessageBatch(1, -1001, messages), validate_content_settings({"block_links": True}), []
    )
    assert result.filtered
    assert len(result.batch.messages) == 2
    assert result.batch.grouped_id == 99


def test_line_replacement_removes_whole_line_and_remaps_custom_emoji_utf16():
    text = "广告 😀\n正文 🚀\n结尾"
    first = TextEntity("MessageEntityCustomEmoji", utf16_length("广告 "), 2, {"document_id": 123})
    second = TextEntity(
        "MessageEntityCustomEmoji", utf16_length("广告 😀\n正文 "), 2, {"document_id": 456}
    )
    result = transform(
        text,
        {"line_rules": [{"pattern": "广告", "replacement": "", "enabled": True}]},
        entities=[first, second],
    )
    changed = result.batch.messages[0]
    assert changed.text == "正文 🚀\n结尾"
    assert changed.entities == [TextEntity("MessageEntityCustomEmoji", 3, 2, {"document_id": 456})]
    result = transform(
        "广告说明\n正文",
        {"line_rules": [{"pattern": "广告", "replacement": "我的内容", "enabled": True}]},
        entities=[TextEntity("MessageEntityTextUrl", 0, 4, {"url": "https://old.example"})],
    )
    assert result.batch.messages[0].text == "我的内容\n正文"
    assert result.batch.messages[0].entities == []


@pytest.mark.parametrize(
    "prefix,expected",
    [
        ("😀正文", "😀正文\n\n点击"),
        ("😀正文\n", "😀正文\n\n点击"),
        ("😀正文\n\n", "😀正文\n\n点击"),
        (None, "点击"),
    ],
)
def test_suffix_entities_move_by_utf16_and_newline_prefix(prefix, expected):
    result = transform(
        prefix,
        {
            "suffix_text": "点击",
            "suffix_enabled": True,
            "suffix_entities": [
                {
                    "kind": "MessageEntityTextUrl",
                    "offset": 0,
                    "length": 2,
                    "data": {"url": "https://new.example"},
                }
            ],
        },
        media=MediaRef("snapshot", "a.jpg", "image/jpeg"),
    )
    post = result.batch.messages[0]
    assert post.text == expected
    assert post.entities[0].offset == utf16_length(expected[:-2])
    assert post.entities[0].data["url"] == "https://new.example"


def test_album_suffix_is_once_on_first_member_with_caption():
    messages = [
        message(None, 1, grouped_id=7, media=MediaRef("snapshot", "1.jpg", "image/jpeg")),
        message("标题", 2, grouped_id=7, media=MediaRef("snapshot", "2.jpg", "image/jpeg")),
    ]
    result = apply_content_policy(
        MessageBatch(1, -1001, messages),
        validate_content_settings(
            {
                "suffix_enabled": True,
                "suffix_text": "自己的后缀",
            }
        ),
        [],
    )
    assert [item.text for item in result.batch.messages] == [None, "标题\n\n自己的后缀"]


def test_text_url_replacement_changes_visible_text_and_real_link_target():
    result = transform(
        "旧标题",
        rules=[
            ReplacementRule(RuleKind.PLAIN, "旧", "新"),
            ReplacementRule(RuleKind.PLAIN, "old.example", "new.example"),
        ],
        entities=[TextEntity("MessageEntityTextUrl", 0, 3, {"url": "https://old.example/path"})],
    )
    post = result.batch.messages[0]
    assert post.text == "新标题"
    assert post.entities == [
        TextEntity("MessageEntityTextUrl", 0, 3, {"url": "https://new.example/path"})
    ]


def test_html_suffix_input_normalizes_to_shared_dto_and_native_entities_remain_compatible():
    settings = validate_content_settings(
        {
            "suffix_html": '<b>🚀公告</b> <a href="https://t.me/own">@own</a>',
            "suffix_text": "旧文本",
            "suffix_entities": [],
            "suffix_enabled": True,
        }
    )
    assert "suffix_html" not in settings
    assert settings["suffix_text"] == "🚀公告 @own"
    assert settings["suffix_entities"] == [
        {"kind": "MessageEntityBold", "offset": 0, "length": 4, "data": {}},
        {
            "kind": "MessageEntityTextUrl",
            "offset": 5,
            "length": 4,
            "data": {"url": "https://t.me/own"},
        },
    ]
    assert validate_content_settings(settings) == settings
    assert validate_content_settings({"suffix_text": "<b>原纯文字</b>"})["suffix_text"] == (
        "<b>原纯文字</b>"
    )
    with pytest.raises(ContentPolicyError, match="闭合"):
        validate_content_settings({"suffix_html": "<b>未结束"})


async def test_html_suffix_saves_only_parsed_text_and_entities_and_partial_toggle_keeps_them(
    database,
):
    task = await add_task(database)
    async with database.session() as session:
        settings = await save_content_settings(
            session,
            task.id,
            {
                "suffix_html": '<b>我的</b><a href="https://example.com">链接</a>',
                "suffix_enabled": True,
            },
        )
        assert "suffix_html" not in settings
    async with database.session() as session:
        stored = await load_content_settings(session, task.id)
        assert stored["suffix_text"] == "我的链接"
        assert len(stored["suffix_entities"]) == 2
        updated = await save_content_settings(session, task.id, {"remove_mentions": True})
        assert updated["suffix_entities"] == stored["suffix_entities"]
        result = apply_content_policy(
            MessageBatch(task.id, -1001, [message("正文@source")]), updated, []
        )
        assert result.batch.messages[0].text == "正文\n\n我的链接"


def test_oversize_media_caption_fails_explicitly_and_invalid_entity_is_rejected():
    with pytest.raises(ContentPolicyError, match="1024"):
        transform(
            "a" * 1020,
            {"suffix_enabled": True, "suffix_text": "b" * 10},
            media=MediaRef("snapshot", "a.jpg", "image/jpeg"),
        )
    with pytest.raises(ContentPolicyError, match="UTF-16"):
        parse_entities("😀", [{"kind": "MessageEntityBold", "offset": 1, "length": 1}])
    assert transform("删掉这行", {"line_rules": [{"pattern": "删掉", "replacement": ""}]}).filtered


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
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'content.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield LocalDatabase(async_sessionmaker(engine, expire_on_commit=False))
    await engine.dispose()


async def add_task(database, number=1):
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1000 - number,
            target_chat_id=-2000 - number,
            source_title="来源",
            target_title="接收",
            start_message_id=1,
            normalized_start_message_id=1,
            normalized_end_message_id=2,
            history_end_message_id=2,
            history_pacing_mode=HistoryPacingMode.IMMEDIATE,
            status=TaskStatus.BACKFILLING,
        )
        session.add(task)
        await session.flush()
        return task


@pytest.mark.asyncio
async def test_partial_content_updates_are_task_independent(database):
    task = await add_task(database)
    other = await add_task(database, 2)
    async with database.session() as session:
        await save_content_settings(
            session, task.id, {"blocked_words": ["广告"], "filter_mode": "block"}
        )
        settings = await save_content_settings(session, task.id, {"block_links": True})
        assert settings["blocked_words"] == ["广告"] and settings["block_links"]
        assert (await load_content_settings(session, other.id))["filter_mode"] == "off"
        with pytest.raises(ContentPolicyError, match="任务不存在"):
            await save_content_settings(session, 999, {})


async def test_remove_mentions_persists_across_sessions_without_changing_line_rules(database):
    task = await add_task(database)
    other = await add_task(database, 2)
    async with database.session() as session:
        await save_content_settings(
            session,
            task.id,
            {"remove_mentions": True, "line_rules": [{"pattern": "广告", "replacement": ""}]},
        )
    async with database.session() as session:
        stored = await load_content_settings(session, task.id)
        assert stored["remove_mentions"] is True
        assert stored["line_rules"] == [{"pattern": "广告", "replacement": "", "enabled": True}]
        assert (await load_content_settings(session, other.id))["remove_mentions"] is False
        await save_content_settings(session, task.id, {"suffix_text": "以后使用"})
    async with database.session() as session:
        assert (await load_content_settings(session, task.id))["remove_mentions"] is True


class Gateway:
    def __init__(self, source_messages):
        self.source_messages = source_messages
        self.sent = []

    async def account_is_premium(self):
        return True

    async def send_batch(self, target, batch):
        self.sent.extend(
            replace(item, chat_id=target, message_id=item.message_id + 1000)
            for item in batch.messages
        )
        return [item.message_id + 1000 for item in batch.messages]

    async def fetch_messages(self, _chat, message_ids):
        return [item for item in self.sent if item.message_id in message_ids]

    async def existing_message_ids(self, _chat, message_ids):
        return {item.message_id for item in self.sent if item.message_id in message_ids}

    async def iter_history(self, _chat, *, min_message_id, max_message_id):
        for item in self.source_messages:
            if min_message_id <= item.message_id <= max_message_id:
                yield item


class Notifier:
    async def failure(self, *_args):
        raise AssertionError("normal filtering must not notify failure")


def scheduler(database, gateway, reconciler=None):
    processor = BatchProcessor(
        database,
        gateway,
        Notifier(),
        DetectionPipeline([]),
        SimpleNamespace(max_retry_attempts=1, retry_max_seconds=1, retry_base_seconds=0.1),
    )
    return PersistentTaskScheduler(database, processor, reconciler=reconciler)


@pytest.mark.asyncio
async def test_normal_filter_advances_queue_without_send_operation_or_failure(database):
    task = await add_task(database)
    sources = [message("广告", 1), message("正常", 2)]
    gateway = Gateway(sources)
    reconciler = RelayReconciler(database, gateway)
    async with database.session() as session:
        await save_content_settings(
            session, task.id, {"filter_mode": "block", "blocked_words": ["广告"]}
        )
        for source in sources:
            await BatchQueueRepository(session).enqueue(
                MessageBatch(task.id, -1001, [source]), BatchPhase.BACKFILL
            )
    worker = scheduler(database, gateway, reconciler)
    assert await worker.run_once(task.id, [], {}, now=NOW) == SchedulerResult.FILTERED
    async with database.session() as session:
        queue = BatchQueueRepository(session)
        assert await queue.count_filtered(task.id) == 1
        assert await session.scalar(select(func.count()).select_from(DeliveryOperation)) == 0
        current = await session.get(RelayTask, task.id)
        assert current.delivery_cursor == 1
        assert current.failure_count == current.today_success_count == 0
    assert not gateway.sent
    assert await worker.run_once(task.id, [], {}, now=NOW) == SchedulerResult.SENT
    report = await reconciler.audit_task(task.id)
    assert report.status is AuditStatus.PASSED
    assert report.metrics["filtered_batches"] == 1
    assert report.metrics["successful_batches"] == 1


async def test_username_only_post_skips_but_next_post_sends_and_reconciles_new_entities(database):
    task = await add_task(database)
    sources = [
        message("@source", 1),
        message(
            "正文@source 🚀",
            2,
            entities=[
                TextEntity(
                    "MessageEntityCustomEmoji",
                    utf16_length("正文@source "),
                    2,
                    {"document_id": 123},
                ),
            ],
        ),
    ]
    gateway = Gateway(sources)
    async with database.session() as session:
        await save_content_settings(session, task.id, {"remove_mentions": True})
        queue = BatchQueueRepository(session)
        rows = [
            await queue.enqueue(MessageBatch(task.id, -1001, [source]), BatchPhase.BACKFILL)
            for source in sources
        ]
    reconciler = RelayReconciler(database, gateway)
    worker = scheduler(database, gateway, reconciler)
    assert await worker.run_once(task.id, [], {}, now=NOW) is SchedulerResult.FILTERED
    assert not gateway.sent
    async with database.session() as session:
        assert await session.scalar(select(func.count()).select_from(DeliveryOperation)) == 0
    assert await worker.run_once(task.id, [], {}, now=NOW) is SchedulerResult.SENT
    assert gateway.sent[0].text == "正文 🚀"
    assert gateway.sent[0].entities == [
        TextEntity("MessageEntityCustomEmoji", 3, 2, {"document_id": 123})
    ]
    async with database.session() as session:
        skipped = await session.get(RelayBatch, rows[0].id)
        assert skipped.status is BatchStatus.SKIPPED and "没有可发送" in skipped.filter_reason
        saved = await session.get(RelayBatch, rows[1].id)
        assert saved.delivered_payload[0]["text"] == "正文 🚀"
        assert saved.audit_status is AuditStatus.PASSED
        task = await session.get(RelayTask, task.id)
        assert task.failure_count == 0 and task.today_success_count == 1
    assert (await reconciler.audit_task(task.id)).status is AuditStatus.PASSED


@pytest.mark.asyncio
async def test_reconciliation_uses_delivered_entity_snapshot_after_line_and_suffix(database):
    task = await add_task(database)
    original = message(
        "广告😀\n正文",
        entities=[TextEntity("MessageEntityCustomEmoji", 2, 2, {"document_id": 123})],
    )
    gateway = Gateway([original])
    async with database.session() as session:
        await save_content_settings(
            session,
            task.id,
            {
                "line_rules": [{"pattern": "广告", "replacement": ""}],
                "suffix_enabled": True,
                "suffix_text": "🚀",
                "suffix_entities": [
                    entity_payload(
                        TextEntity("MessageEntityCustomEmoji", 0, 2, {"document_id": 456})
                    )
                ],
            },
        )
        row = await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, -1001, [original]), BatchPhase.BACKFILL
        )
    reconciler = RelayReconciler(database, gateway)
    assert (
        await scheduler(database, gateway, reconciler).run_once(task.id, [], {}, now=NOW)
        == SchedulerResult.SENT
    )
    async with database.session() as session:
        saved = await session.get(RelayBatch, row.id)
        assert saved.payload[0]["text"] == "广告😀\n正文"
        assert saved.delivered_payload[0]["text"] == "正文\n\n🚀"
        assert saved.audit_status is AuditStatus.PASSED


@pytest.mark.asyncio
async def test_content_api_save_and_preview_share_actual_complete_policy(database):
    task = await add_task(database)
    wakes = []

    class Supervisor:
        async def wake_task(self, task_id):
            wakes.append(task_id)

    app = web.Application()
    register_content_routes(
        app, database, Supervisor(), None, defaultdict(asyncio.Lock), lambda: None
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        path = f"/admin/api/tasks/{task.id}/content"
        response = await client.get(path)
        assert (await response.json())["settings"]["filter_mode"] == "off"
        response = await client.post(
            path,
            json={
                "filter_mode": "block",
                "blocked_words": ["广告"],
                "line_rules": [{"pattern": "旧行", "replacement": "新行"}],
                "suffix_text": "尾部",
                "suffix_enabled": True,
            },
        )
        assert response.status == 200
        assert wakes == [task.id]
        response = await client.post(path + "/preview", json={"text": "旧行\n正文"})
        preview = await response.json()
        assert preview["result"] == "新行\n正文\n\n尾部"
        assert not preview["filtered"]
        response = await client.post(path + "/preview", json={"text": "广告"})
        assert (await response.json())["filtered"]
        response = await client.post(path, json={"filter_mode": "trigger"})
        assert response.status == 400
        response = await client.get(path)
        assert (await response.json())["settings"]["filter_mode"] == "block"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_album_filter_skips_all_snapshot_members_with_no_send_or_anomaly(database):
    task = await add_task(database)
    sources = [
        message(
            "正常标题", 1, grouped_id=9, media=MediaRef("snapshot", "missing-one.jpg", "image/jpeg")
        ),
        message(
            "带广告", 2, grouped_id=9, media=MediaRef("snapshot", "missing-two.jpg", "image/jpeg")
        ),
    ]
    gateway = Gateway(sources)
    async with database.session() as session:
        await save_content_settings(
            session, task.id, {"filter_mode": "block", "blocked_words": ["广告"]}
        )
        row = await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, -1001, sources), BatchPhase.BACKFILL
        )
    assert (
        await scheduler(database, gateway).run_once(task.id, [], {}, now=NOW)
        == SchedulerResult.FILTERED
    )
    async with database.session() as session:
        stored = await session.get(RelayBatch, row.id)
        assert stored.status is BatchStatus.SKIPPED and stored.filter_reason
        assert stored.member_message_ids == [1, 2]
        assert (await session.get(RelayTask, task.id)).delivery_cursor == 2
    reconciler = RelayReconciler(database, gateway)
    assert (await reconciler.audit_batch(row.id)).status is AuditStatus.PASSED
    report = await reconciler.audit_task(task.id)
    assert report.status is AuditStatus.PASSED
    assert report.metrics["filtered_messages"] == 2
    assert not gateway.sent


@pytest.mark.asyncio
async def test_caption_overflow_blocks_before_creating_a_delivery_operation(database):
    task = await add_task(database)
    original = message("a" * 1020, media=MediaRef("snapshot", "missing.jpg", "image/jpeg"))
    gateway = Gateway([original])
    async with database.session() as session:
        await save_content_settings(
            session, task.id, {"suffix_enabled": True, "suffix_text": "b" * 20}
        )
        row = await BatchQueueRepository(session).enqueue(
            MessageBatch(task.id, -1001, [original]), BatchPhase.BACKFILL
        )
    assert (
        await scheduler(database, gateway).run_once(task.id, [], {}, now=NOW)
        == SchedulerResult.BLOCKED
    )
    async with database.session() as session:
        stored = await session.get(RelayBatch, row.id)
        assert stored.status is BatchStatus.FAILED
        assert "1024" in stored.error_detail and "不会截断" in stored.error_detail
        assert stored.filter_reason is None
        assert await session.scalar(select(func.count()).select_from(DeliveryOperation)) == 0
    assert not gateway.sent


def test_content_migration_preserves_existing_batches_and_is_reversible(tmp_path):
    path = Path(__file__).resolve().parents[1] / "migrations/versions/0008_content_policy.py"
    spec = importlib.util.spec_from_file_location("content_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "0008_content_policy" and module.down_revision == "0007"
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE relay_tasks (id INTEGER PRIMARY KEY)"))
        connection.execute(
            text("CREATE TABLE relay_batches (id INTEGER PRIMARY KEY, payload JSON)")
        )
        connection.execute(text("INSERT INTO relay_batches (id, payload) VALUES (1, '[]')"))
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
        assert "task_content_settings" in inspect(connection).get_table_names()
        columns = {item["name"] for item in inspect(connection).get_columns("relay_batches")}
        assert {"filter_reason", "delivered_payload"} <= columns
        assert connection.scalar(text("SELECT payload FROM relay_batches WHERE id=1")) == "[]"
        with Operations.context(MigrationContext.configure(connection)):
            module.downgrade()
        assert "task_content_settings" not in inspect(connection).get_table_names()
        assert connection.scalar(text("SELECT payload FROM relay_batches WHERE id=1")) == "[]"
    engine.dispose()


def test_username_policy_migration_defaults_old_rows_off_and_preserves_rules(tmp_path):
    path = Path(__file__).resolve().parents[1] / "migrations/versions/0010_mention_policy.py"
    spec = importlib.util.spec_from_file_location("mention_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "0010_mention_policy"
    assert module.down_revision == "0009_commercial_authorization"
    engine = create_engine(f"sqlite:///{tmp_path / 'mention_migration.db'}")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE task_content_settings (task_id INTEGER PRIMARY KEY, line_rules JSON)"
            )
        )
        connection.execute(
            text("INSERT INTO task_content_settings (task_id,line_rules) VALUES (1,'[]')")
        )
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
        assert not connection.scalar(
            text("SELECT remove_mentions FROM task_content_settings WHERE task_id=1")
        )
        connection.execute(
            text("UPDATE task_content_settings SET remove_mentions=1 WHERE task_id=1")
        )
        with Operations.context(MigrationContext.configure(connection)):
            module.downgrade()
        assert "remove_mentions" not in {
            item["name"] for item in inspect(connection).get_columns("task_content_settings")
        }
        assert (
            connection.scalar(text("SELECT line_rules FROM task_content_settings WHERE task_id=1"))
            == "[]"
        )
    engine.dispose()
