from __future__ import annotations

from types import SimpleNamespace

import pytest
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_bot_commands import Database

from relay.admin_web import create_admin_app
from relay.authorization_models import TaskOwnership
from relay.config import Settings
from relay.contracts import ChatAccess, ResolvedChannel, ResolvedMessageLink
from relay.domain import RelayMode, TaskStatus
from relay.models import Base, ChannelCatalogEntry, RelayTask

TOKEN = "channel-web-test-local-admin-token"


class Gateway:
    has_reader = True

    def __init__(self):
        self.joined = []
        self.inspected = []
        self.send_allowed = True
        self.media_allowed = True
        self.latest = 10
        self.channels = {
            "@source_a": ResolvedChannel(-101, "来源同名", "source_a"),
            "@receiver_b": ResolvedChannel(-202, "接收 B", "receiver_b"),
            "@source_c": ResolvedChannel(-303, "来源同名", "source_c"),
            "@receiver_d": ResolvedChannel(-404, "接收 D", "receiver_d"),
        }

    async def resolve_channel(self, reference, *, join=True):
        self.joined.append((reference, join))
        return self.channels[reference]

    async def inspect_chat_access(self, chat_id):
        self.inspected.append(chat_id)
        title = next(item.title for item in self.channels.values() if item.chat_id == chat_id)
        return ChatAccess(chat_id, title, True, self.send_allowed, self.media_allowed)

    async def latest_message_id(self, chat_id):
        return self.latest

    async def expand_album_boundary(self, chat_id, message_id):
        return message_id, message_id

    async def resolve_message_link(self, reference):
        channel = self.channels["@source_c" if "source_c" in reference else "@source_a"]
        return ResolvedMessageLink(channel.chat_id, channel.title, 2, None, None)

    async def account_is_premium(self):
        return False


@pytest.fixture
async def environment(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'channel_web.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    database = Database(async_sessionmaker(engine, expire_on_commit=False))
    gateway = Gateway()
    supervisor = SimpleNamespace(runtimes={})
    settings = Settings(
        _env_file=None,
        TELEGRAM_BOT_TOKEN="test-token",
        DATABASE_URL="sqlite+aiosqlite://",
        ADMIN_USER_IDS="7",
        ADMIN_WEB_ENABLED=True,
    )
    client = TestClient(
        TestServer(
            create_admin_app(
                database,
                supervisor,
                SimpleNamespace(),
                gateway,
                token=TOKEN,
                settings=settings,
            )
        ),
        cookie_jar=CookieJar(unsafe=True),
    )
    await client.start_server()
    yield SimpleNamespace(client=client, database=database, gateway=gateway)
    await client.close()
    await engine.dispose()


async def login(env):
    response = await env.client.post(
        "/admin/login", data={"token": TOKEN}, headers={"Accept": "application/json"}
    )
    assert response.status == 200
    return {"X-Relay-CSRF": (await response.json())["csrf"]}


async def add(env, headers, kind, reference):
    response = await env.client.post(
        "/admin/api/channels/catalog", json={"kind": kind, "ref": reference}, headers=headers
    )
    assert response.status == 200, await response.text()
    return (await response.json())["item"]


async def pair(env, headers, source="@source_a", receiver="@receiver_b"):
    return await add(env, headers, "source", source), await add(env, headers, "receiver", receiver)


async def bind(env, headers, source, receiver, **extra):
    return await env.client.post(
        "/admin/api/channels/bindings",
        json={"source_id": source["id"], "receiver_id": receiver["id"], **extra},
        headers=headers,
    )


async def test_channel_endpoints_require_admin_session_and_mutation_csrf(environment):
    env = environment
    assert (await env.client.get("/admin/api/channels/catalog")).status == 401
    assert (
        await env.client.post(
            "/admin/api/channels/catalog", json={"kind": "source", "ref": "@source_a"}
        )
    ).status == 401
    headers = await login(env)
    assert (
        await env.client.post(
            "/admin/api/channels/catalog", json={"kind": "source", "ref": "@source_a"}
        )
    ).status == 403
    assert env.gateway.joined == []
    await add(env, headers, "source", "@source_a")


async def test_add_directory_does_not_create_or_start_relay(environment):
    env = environment
    headers = await login(env)
    await pair(env, headers)
    response = await env.client.get("/admin/api/channels/catalog?kind=source")
    item = (await response.json())["items"][0]
    assert item["binding_ids"] == [] and item["binding_count"] == 0
    assert env.gateway.joined == [("@source_a", True), ("@receiver_b", True)]
    async with env.database.session() as session:
        assert await session.scalar(select(func.count(RelayTask.id))) == 0


async def test_web_bindings_remain_independent_and_paused(environment):
    env = environment
    headers = await login(env)
    source_a, receiver_b = await pair(env, headers)
    source_c, receiver_d = await pair(env, headers, "@source_c", "@receiver_d")
    first = await bind(env, headers, source_a, receiver_b, actor_id=99)
    second = await bind(env, headers, source_c, receiver_d)
    assert first.status == second.status == 200
    assert (await first.json())["paused"] and (await second.json())["paused"]
    async with env.database.session() as session:
        tasks = list(await session.scalars(select(RelayTask).order_by(RelayTask.id)))
        assert [(task.source_chat_id, task.target_chat_id) for task in tasks] == [
            (-101, -202),
            (-303, -404),
        ]
        assert all(task.paused and task.status == TaskStatus.PAUSED for task in tasks)
        assert all(task.relay_mode == RelayMode.LIVE_ONLY for task in tasks)
        assert list(await session.scalars(select(TaskOwnership.user_id))) == [7, 7]
    response = await env.client.get("/admin/api/channels/catalog?kind=source")
    entries = (await response.json())["items"]
    assert entries[0]["title"] == entries[1]["title"]
    assert entries[0]["binding_ids"] != entries[1]["binding_ids"]


async def test_binding_cannot_skip_actual_send_permissions(environment):
    env = environment
    headers = await login(env)
    source, receiver = await pair(env, headers)
    env.gateway.send_allowed = False
    response = await bind(env, headers, source, receiver)
    assert response.status == 400
    assert "权限" in (await response.json())["error"]
    async with env.database.session() as session:
        assert await session.scalar(select(func.count(RelayTask.id))) == 0


async def test_delete_catalog_cannot_silently_delete_binding(environment):
    env = environment
    headers = await login(env)
    source, receiver = await pair(env, headers)
    assert (await bind(env, headers, source, receiver)).status == 200
    response = await env.client.post(
        f"/admin/api/channels/catalog/{receiver['id']}/delete", json={}, headers=headers
    )
    assert response.status == 400
    assert "先删除频道绑定" in (await response.json())["error"]
    async with env.database.session() as session:
        assert await session.scalar(select(func.count(RelayTask.id))) == 1
        assert await session.scalar(select(func.count(ChannelCatalogEntry.id))) == 2


async def test_unbound_directory_can_be_deleted_without_removing_telegram_channel(environment):
    env = environment
    headers = await login(env)
    source, _ = await pair(env, headers)
    response = await env.client.post(
        f"/admin/api/channels/catalog/{source['id']}/delete", json={}, headers=headers
    )
    assert response.status == 200
    assert len(env.gateway.joined) == 2
    response = await env.client.get("/admin/api/channels/catalog?kind=source")
    assert (await response.json())["items"] == []


async def test_catalog_search_and_pagination_use_channel_identity(environment):
    env = environment
    headers = await login(env)
    await pair(env, headers)
    await pair(env, headers, "@source_c", "@receiver_d")
    first = await env.client.get("/admin/api/channels/catalog?kind=source&limit=1")
    assert (await first.json())["has_more"]
    second = await env.client.get("/admin/api/channels/catalog?kind=source&limit=1&offset=1")
    assert not (await second.json())["has_more"]
    search = await env.client.get(
        "/admin/api/channels/catalog", params={"kind": "source", "search": "@source_c"}
    )
    assert [(item["chat_id"]) for item in (await search.json())["items"]] == [-303]
    wildcard = await env.client.get(
        "/admin/api/channels/catalog", params={"kind": "source", "search": "%"}
    )
    assert (await wildcard.json())["items"] == []


async def test_history_link_is_source_scoped_and_preserves_original_mode(environment):
    env = environment
    headers = await login(env)
    source, receiver = await pair(env, headers)
    wrong = await bind(env, headers, source, receiver, start_link="https://t.me/source_c/2")
    assert wrong.status == 400
    valid = await bind(env, headers, source, receiver, start_link="https://t.me/source_a/2")
    assert valid.status == 200
    async with env.database.session() as session:
        task = await session.get(RelayTask, (await valid.json())["task_id"])
        assert task.start_message_id == 2 and task.normalized_end_message_id == 10
        assert task.relay_mode == RelayMode.HISTORY_AND_LIVE and task.paused


async def test_duplicate_or_swapped_binding_rejected_without_extra_task(environment):
    env = environment
    headers = await login(env)
    source, receiver = await pair(env, headers)
    assert (await bind(env, headers, source, receiver)).status == 200
    assert (await bind(env, headers, source, receiver)).status == 400
    assert (await bind(env, headers, receiver, source)).status == 400
    async with env.database.session() as session:
        assert await session.scalar(select(func.count(RelayTask.id))) == 1


async def test_login_is_required_before_channel_registration_or_check(environment):
    env = environment
    headers = await login(env)
    source, _ = await pair(env, headers)
    env.gateway.has_reader = False
    response = await env.client.get("/admin/api/channels/catalog")
    assert (await response.json())["account_ready"] is False
    for path, payload in [
        ("catalog", {"kind": "source", "ref": "@source_c"}),
        (f"catalog/{source['id']}/check", {}),
    ]:
        response = await env.client.post(
            f"/admin/api/channels/{path}", json=payload, headers=headers
        )
        assert response.status == 400
        assert "先登录搬运账号" in (await response.json())["error"]
    assert len(env.gateway.joined) == 2


async def test_permission_check_is_real_and_receiver_registration_is_not_permission_success(
    environment,
):
    env = environment
    headers = await login(env)
    source, receiver = await pair(env, headers)
    env.gateway.send_allowed = env.gateway.media_allowed = False
    before = len(env.gateway.inspected)
    assert (
        await env.client.post(f"/admin/api/channels/catalog/{source['id']}/check", json={})
    ).status == 403
    assert len(env.gateway.inspected) == before
    check_source = await env.client.post(
        f"/admin/api/channels/catalog/{source['id']}/check", json={}, headers=headers
    )
    assert (await check_source.json())["permissions"]["passed"] is True
    check_receiver = await env.client.post(
        f"/admin/api/channels/catalog/{receiver['id']}/check", json={}, headers=headers
    )
    permissions = (await check_receiver.json())["permissions"]
    assert not permissions["passed"] and not permissions["can_send_messages"]
    assert "权限不足" in permissions["message"]
    env.gateway.send_allowed = env.gateway.media_allowed = True
    check_receiver = await env.client.post(
        f"/admin/api/channels/catalog/{receiver['id']}/check", json={}, headers=headers
    )
    assert (await check_receiver.json())["permissions"]["passed"] is True
