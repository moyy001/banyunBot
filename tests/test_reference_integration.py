from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import test_bot_commands as command_fixture
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from aiogram.types import MessageEntity, User
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from test_bot_commands import create_task
from test_bot_reference import click, message

from relay.admin_web import create_admin_app
from relay.authorization_models import DeliveryQuotaReservation
from relay.content_policy import utf16_length
from relay.detectors import DetectionPipeline
from relay.domain import (
    BatchPhase,
    BatchStatus,
    HistoryPacingMode,
    MessageBatch,
    SourceMessage,
    TaskStatus,
)
from relay.models import DeliveryOperation, RelayBatch, RelayTask
from relay.processing import BatchProcessor
from relay.queueing import BatchQueueRepository
from relay.scheduler import PersistentTaskScheduler, SchedulerResult

TEST_TOKEN = "reference-integration-admin-token"
CLIENT = User(id=99, is_bot=False, first_name="授权客户")


@pytest.fixture(name="environment")
async def integration_environment(tmp_path):
    async for env in command_fixture.environment.__wrapped__(tmp_path):
        env.wakes = []
        env.activations = []

        async def wake_task(task_id, active=env):
            active.wakes.append(task_id)

        async def activate_task(task_id, active=env):
            active.activations.append(task_id)

        env.supervisor.wake_task = wake_task
        env.supervisor.activate_task = activate_task
        yield env


def web_client(env):
    return TestClient(
        TestServer(
            create_admin_app(
                env.database,
                env.supervisor,
                SimpleNamespace(),
                env.gateway,
                token=TEST_TOKEN,
                settings=env.settings,
            )
        ),
        cookie_jar=CookieJar(unsafe=True),
    )


async def login(client):
    response = await client.post(
        "/admin/login", data={"token": TEST_TOKEN}, headers={"Accept": "application/json"}
    )
    assert response.status == 200
    return {"X-Relay-CSRF": (await response.json())["csrf"]}


@asynccontextmanager
async def authenticated_client(env):
    client = web_client(env)
    await client.start_server()
    try:
        yield client, await login(client)
    finally:
        await client.close()


async def task_pair(env, *, same_target=False):
    first = await create_task(env)
    async with env.database.session() as session:
        task = await session.get(RelayTask, first)
        task.source_title, task.target_title = "来源 A", "接收 B"
        other = RelayTask(
            source_chat_id=-303,
            source_title="来源 C",
            target_chat_id=-202 if same_target else -404,
            target_title="接收 B" if same_target else "接收 D",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(other)
        await session.flush()
        return first, other.id


async def get_settings(client, task_id):
    response = await client.get(f"/admin/api/tasks/{task_id}/content")
    assert response.status == 200
    return (await response.json())["settings"]


@pytest.mark.parametrize("same_target", [False, True])
async def test_web_and_bot_content_changes_are_bidirectional_and_binding_scoped(
    environment, same_target
):
    first, other = await task_pair(environment, same_target=same_target)
    async with authenticated_client(environment) as (client, headers):
        path = f"/admin/api/tasks/{first}/content"
        untouched = await get_settings(client, other)
        response = await client.post(
            path,
            json={
                "filter_mode": "block",
                "blocked_words": ["网页屏蔽词"],
                "line_rules": [
                    {"pattern": "广告行", "replacement": "网页删行替换", "enabled": True}
                ],
                "suffix_text": "网页后缀",
                "suffix_enabled": True,
            },
            headers=headers,
        )
        assert response.status == 200
        assert environment.wakes == [first]
        for section, expected in [
            ("blocked", "网页屏蔽词"),
            ("lines", "网页删行替换"),
            ("suffix", "网页后缀"),
        ]:
            requests = await click(environment, f"ref:content:{section}:{first}")
            page = [item for item in requests if isinstance(item, EditMessageText)][-1]
            assert expected in page.text and "来源 A → 接收 B" in page.text
        await click(environment, f"ref:input:trigger:{first}")
        await message(environment, "公告\n重要通知")
        await click(environment, f"ref:input:lines:{first}")
        await message(environment, "Bot广告 -> -")
        await click(environment, f"ref:input:suffix:{first}")
        await message(
            environment,
            "Bot网站",
            entities=[
                MessageEntity(type="text_link", offset=3, length=2, url="https://bot.example")
            ],
        )
        settings = await get_settings(client, first)
        assert settings["filter_mode"] == "trigger"
        assert settings["trigger_words"] == ["公告", "重要通知"]
        assert settings["blocked_words"] == ["网页屏蔽词"]
        assert settings["line_rules"][-1] == {
            "pattern": "Bot广告",
            "replacement": "",
            "enabled": True,
        }
        assert settings["suffix_text"] == "Bot网站"
        assert settings["suffix_entities"][0]["data"]["url"] == "https://bot.example"
        assert await get_settings(client, other) == untouched
        assert environment.activations == [first, first, first]


async def test_authenticated_preview_preserves_and_rewrites_entities_without_sending(environment):
    first, other = await task_pair(environment)
    async with authenticated_client(environment) as (client, headers):
        path = f"/admin/api/tasks/{first}/content"
        assert (
            await client.post(
                path,
                json={
                    "line_rules": [{"pattern": "旧广告", "replacement": "", "enabled": True}],
                },
                headers=headers,
            )
        ).status == 200
        # Save one real keyword replacement through the web and one through Bot input.
        assert (
            await client.post(
                f"/admin/api/management/tasks/{first}/text-rules",
                json={
                    "kind": "plain",
                    "pattern": "old.example",
                    "replacement": "new.example",
                },
                headers=headers,
            )
        ).status == 200
        await click(environment, f"ref:input:text:{first}")
        await message(environment, "旧链接 -> 新链接")
        await click(environment, f"ref:input:suffix:{first}")
        await message(
            environment,
            "🚀网站",
            entities=[
                MessageEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id="456"),
                MessageEntity(type="text_link", offset=2, length=2, url="https://suffix.example"),
            ],
        )
        original = "公告😀\n旧广告行\n旧链接"
        entities = [
            {
                "kind": "MessageEntityCustomEmoji",
                "offset": 2,
                "length": 2,
                "data": {"document_id": 123},
            },
            {
                "kind": "MessageEntityTextUrl",
                "offset": utf16_length("公告😀\n旧广告行\n"),
                "length": 3,
                "data": {"url": "https://old.example/path"},
            },
        ]
        before_requests = len(environment.session.requests)
        response = await client.post(
            path + "/preview",
            json={
                "text": original,
                "entities": entities,
            },
            headers=headers,
        )
        assert response.status == 200
        preview = await response.json()
        assert preview["original"] == original
        assert preview["result"] == "公告😀\n新链接\n\n🚀网站"
        assert preview["filtered"] is False
        custom = [
            item for item in preview["entities"] if item["kind"] == "MessageEntityCustomEmoji"
        ]
        assert [(item["offset"], item["data"]["document_id"]) for item in custom] == [
            (2, 123),
            (utf16_length("公告😀\n新链接\n\n"), 456),
        ]
        links = [item for item in preview["entities"] if item["kind"] == "MessageEntityTextUrl"]
        assert [item["data"]["url"] for item in links] == [
            "https://new.example/path",
            "https://suffix.example",
        ]
        assert len(environment.session.requests) == before_requests
        async with environment.database.session() as session:
            assert await session.scalar(select(func.count()).select_from(RelayBatch)) == 0
            assert await session.scalar(select(func.count()).select_from(DeliveryOperation)) == 0
            assert (await session.get(RelayTask, first)).today_success_count == 0
        assert (await get_settings(client, other))["suffix_text"] == ""


async def test_full_admin_app_protects_content_and_preview_with_session_and_csrf(environment):
    task_id = await create_task(environment)
    client = web_client(environment)
    await client.start_server()
    try:
        path = f"/admin/api/tasks/{task_id}/content"
        for method, target, payload in [
            ("get", path, None),
            ("post", path, {"suffix_text": "未经授权"}),
            ("post", path + "/preview", {"text": "原文"}),
        ]:
            response = await getattr(client, method)(target, json=payload)
            assert response.status == 401
            assert (await response.json())["error"] == "unauthorized"
        headers = await login(client)
        for target, payload in [
            (path, {"suffix_text": "无CSRF写入"}),
            (path + "/preview", {"text": "原文"}),
        ]:
            response = await client.post(target, json=payload)
            assert response.status == 403
            assert (await response.json())["error"] == "invalid_csrf"
        assert (await get_settings(client, task_id))["suffix_text"] == ""
        response = await client.post(
            path, json={"suffix_text": "已授权", "suffix_enabled": True}, headers=headers
        )
        assert response.status == 200
        assert (await get_settings(client, task_id))["suffix_text"] == "已授权"
    finally:
        await client.close()


async def test_username_removal_web_bot_roundtrip_and_preview_preserve_telegram_links(environment):
    own, other = await task_pair(environment, same_target=True)
    async with authenticated_client(environment) as (client, headers):
        path = f"/admin/api/tasks/{own}/content"
        assert (
            await client.post(
                path, json={"remove_mentions": True, "block_links": True}, headers=headers
            )
        ).status == 200
        requests = await click(environment, f"ref:content:mentions:{own}")
        page = [item for item in requests if isinstance(item, EditMessageText)][-1]
        assert "当前：开启" in page.text and "来源 A → 接收 B" in page.text
        await click(environment, f"ref:mentions:{own}")
        assert (await get_settings(client, own))["remove_mentions"] is False
        assert (await get_settings(client, other))["remove_mentions"] is False
        before = len(environment.session.requests)
        response = await client.post(
            path + "/preview",
            json={
                "text": "😀用户 正文 https://t.me/channel",
                "entities": [
                    {
                        "kind": "MessageEntityMentionName",
                        "offset": 2,
                        "length": 2,
                        "data": {"user_id": 99},
                    },
                    {
                        "kind": "MessageEntityCustomEmoji",
                        "offset": 0,
                        "length": 2,
                        "data": {"document_id": 123},
                    },
                ],
                "settings": {
                    "remove_mentions": True,
                    "suffix_enabled": True,
                    "suffix_text": "@own_channel",
                },
            },
            headers=headers,
        )
        assert response.status == 200
        preview = await response.json()
        assert not preview["filtered"]
        assert preview["result"] == "😀 正文 https://t.me/channel\n\n@own_channel"
        assert preview["entities"] == [
            {
                "kind": "MessageEntityCustomEmoji",
                "offset": 0,
                "length": 2,
                "data": {"document_id": 123},
            }
        ]
        assert len(environment.session.requests) == before
        assert (await get_settings(client, own))["remove_mentions"] is False
        response = await client.post(
            path + "/preview",
            json={"text": "https://t.me/channel https://outside.example"},
            headers=headers,
        )
        assert (await response.json())["filtered"] is True


async def test_html_suffix_web_bot_roundtrip_and_formatted_preview_use_shared_entities(environment):
    own, other = await task_pair(environment)
    async with authenticated_client(environment) as (client, headers):
        path = f"/admin/api/tasks/{own}/content"
        response = await client.post(
            path,
            json={
                "suffix_html": '<tg-emoji emoji-id="456">🚀</tg-emoji>'
                '<a href="https://t.me/own">@own</a>',
                "suffix_enabled": True,
                "remove_mentions": True,
            },
            headers=headers,
        )
        assert response.status == 200
        saved = (await response.json())["settings"]
        assert "suffix_html" not in saved and saved["suffix_text"] == "🚀@own"
        requests = await click(environment, f"ref:content:suffix:{own}")
        page = [item for item in requests if isinstance(item, EditMessageText)][-1]
        assert "🚀@own" in page.text
        response = await client.post(path + "/preview", json={"text": "正文@old"}, headers=headers)
        preview = await response.json()
        assert not preview["filtered"] and preview["result"] == "正文\n\n🚀@own"
        assert [(item["kind"], item["offset"]) for item in preview["entities"]] == [
            ("MessageEntityCustomEmoji", 4),
            ("MessageEntityTextUrl", 6),
        ]
        await click(environment, f"ref:input:suffix:{own}")
        await message(environment, '<b>Bot正文</b> <a href="https://bot.example">链接</a>')
        updated = await get_settings(client, own)
        assert updated["suffix_text"] == "Bot正文 链接"
        assert updated["suffix_entities"][0]["kind"] == "MessageEntityBold"
        assert updated["suffix_entities"][1]["data"]["url"] == "https://bot.example"
        assert (await get_settings(client, other))["suffix_text"] == ""
        response = await client.post(path, json={"suffix_html": "<b>未闭合"}, headers=headers)
        assert response.status == 400
        assert (await get_settings(client, own))["suffix_text"] == "Bot正文 链接"


async def assign_client(client, headers, task_id, *, limit=100):
    assert (
        await client.post(
            "/admin/api/authorization/users",
            json={
                "user_id": CLIENT.id,
                "label": "联调客户",
                "max_tasks": 2,
                "daily_post_limit": limit,
                "enabled": True,
            },
            headers=headers,
        )
    ).status == 200
    assert (
        await client.post(
            f"/admin/api/tasks/{task_id}/owner", json={"user_id": CLIENT.id}, headers=headers
        )
    ).status == 200


async def test_web_assigned_owner_can_edit_only_own_binding_in_bot(environment):
    own, other = await task_pair(environment)
    async with authenticated_client(environment) as (client, headers):
        await assign_client(client, headers, own)
        original_other = await get_settings(client, other)
        denied = await click(environment, f"ref:input:suffix:{other}", user=CLIENT)
        assert any(
            isinstance(item, AnswerCallbackQuery) and "没有权限" in item.text for item in denied
        )
        assert not any(isinstance(item, EditMessageText) for item in denied)
        await click(environment, f"ref:input:suffix:{own}", user=CLIENT)
        await message(environment, "客户自己的后缀", user=CLIENT)
        assert (await get_settings(client, own))["suffix_text"] == "客户自己的后缀"
        assert await get_settings(client, other) == original_other


class DeliveryGateway:
    def __init__(self):
        self.sent = []

    async def account_is_premium(self):
        return True

    async def send_batch(self, target, batch):
        self.sent.extend(
            replace(item, chat_id=target, message_id=item.message_id + 1000)
            for item in batch.messages
        )
        return [item.message_id + 1000 for item in batch.messages]


class NoFailureNotifier:
    async def failure(self, *_args):
        raise AssertionError("Filtering and authorization exhaustion are not send failures")


async def test_real_scheduler_filters_without_quota_then_pauses_at_success_limit(environment):
    task_id = await create_task(environment)
    async with authenticated_client(environment) as (client, headers):
        await assign_client(client, headers, task_id, limit=1)
        assert (
            await client.post(
                f"/admin/api/tasks/{task_id}/content",
                json={"filter_mode": "block", "blocked_words": ["广告"]},
                headers=headers,
            )
        ).status == 200
        async with environment.database.session() as session:
            task = await session.get(RelayTask, task_id)
            task.history_pacing_mode = HistoryPacingMode.IMMEDIATE
            queue = BatchQueueRepository(session)
            rows = []
            for number, body in [(1, "广告"), (2, "第一帖"), (3, "第二帖")]:
                rows.append(
                    await queue.enqueue(
                        MessageBatch(
                            task_id,
                            task.source_chat_id,
                            [
                                SourceMessage(
                                    task.source_chat_id, number, datetime.now(UTC), text=body
                                )
                            ],
                        ),
                        BatchPhase.BACKFILL,
                    )
                )
        gateway = DeliveryGateway()
        processor = BatchProcessor(
            environment.database,
            gateway,
            NoFailureNotifier(),
            DetectionPipeline([]),
            environment.settings,
        )
        worker = PersistentTaskScheduler(environment.database, processor)
        assert await worker.run_once(task_id, [], {}) is SchedulerResult.FILTERED
        quota = (await (await client.get(f"/admin/api/authorization/users/{CLIENT.id}")).json())[
            "user"
        ]
        assert quota["used_today"] == quota["reserved_today"] == 0
        async with environment.database.session() as session:
            assert (
                await session.scalar(select(func.count()).select_from(DeliveryQuotaReservation))
                == 0
            )
        assert await worker.run_once(task_id, [], {}) is SchedulerResult.SENT
        assert await worker.run_once(task_id, [], {}) is SchedulerResult.BLOCKED
        quota = (await (await client.get(f"/admin/api/authorization/users/{CLIENT.id}")).json())[
            "user"
        ]
        assert quota["used_today"] == 1 and quota["reserved_today"] == 0
        assert [item.text for item in gateway.sent] == ["第一帖"]
        async with environment.database.session() as session:
            skipped = await session.get(RelayBatch, rows[0].id)
            successful = await session.get(RelayBatch, rows[1].id)
            blocked = await session.get(RelayBatch, rows[2].id)
            current_task = await session.get(RelayTask, task_id)
            assert skipped.status is BatchStatus.SKIPPED and skipped.filter_reason
            assert successful.status is BatchStatus.SUCCESS
            assert (
                blocked.status is BatchStatus.QUEUED
                and blocked.error_code == "AUTHORIZATION_BLOCKED"
            )
            assert blocked.attempt_count == 0 and not blocked.sending_started_at
            assert current_task.paused and current_task.status is TaskStatus.PAUSED
            assert current_task.failure_count == 0 and current_task.today_success_count == 1
            assert current_task.delivery_cursor == 2
            assert await session.scalar(select(func.count()).select_from(DeliveryOperation)) == 1
