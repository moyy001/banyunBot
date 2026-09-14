from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from relay.admin_web import create_admin_app
from relay.bot_ui import NOTIFICATION_PRESETS
from relay.config import Settings
from relay.domain import (
    AuditStatus,
    BatchPhase,
    BatchStatus,
    RelayMode,
    RuleKind,
    SourceMessage,
    TaskPhase,
    TaskStatus,
    TextEntity,
)
from relay.models import AuditLog, Base, RelayBatch, RelayTask, TextRule

TOKEN = "0123456789abcdef0123456789abcdef"


class LocalDatabase:
    def __init__(self, factory: async_sessionmaker) -> None:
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


class FakeSupervisor:
    def __init__(self, database: LocalDatabase) -> None:
        self.database = database
        self.runtimes: dict[int, object] = {}

    async def pause_task(self, task_id: int, *, persist: bool = True) -> None:
        if persist:
            async with self.database.session() as session:
                task = await session.get(RelayTask, task_id)
                assert task is not None
                task.paused = True
                task.status = TaskStatus.PAUSED

    async def resume_task(self, task_id: int) -> None:
        async with self.database.session() as session:
            task = await session.get(RelayTask, task_id)
            assert task is not None
            task.paused = False
            task.status = TaskStatus.BACKFILLING

    async def wake_task(self, _task_id: int) -> None:
        return None


class FakeReconciler:
    async def audit_task(self, *_args, **_kwargs):
        raise AssertionError("audit is not used in this test")


class TrackingReconciler:
    def __init__(self) -> None:
        self.active = 0
        self.maximum_active = 0

    async def audit_task(self, *_args, **_kwargs):
        self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        await asyncio.sleep(0.03)
        self.active -= 1
        return SimpleNamespace(
            status=AuditStatus.PASSED,
            checked_batches=1,
            checked_messages=1,
            issues=[],
        )


class FakeAccountPool:
    def __init__(self) -> None:
        self.enabled = True
        self.rotation_enabled = True

    async def public_accounts(self):
        return [
            {
                "id": "42",
                "label": "会员账号 <一>",
                "phone_hint": "***0000",
                "enabled": self.enabled,
                "connected": True,
                "status": "restricted",
                "premium": True,
                "premium_expires_at": "2027-02-03",
                "frozen": False,
                "receive_restricted": True,
                "send_restricted": True,
                "restriction_reason": "test restriction",
                "checked_at": "2026-09-11T00:00:00+00:00",
            }
        ]

    async def set_enabled(self, account_id: str, enabled: bool) -> bool:
        if account_id != "42":
            return False
        self.enabled = enabled
        return True

    async def set_rotation_enabled(self, enabled: bool) -> None:
        self.rotation_enabled = enabled

    async def route_assignment(
        self,
        source_chat_id: int,
        target_chat_id: int,
        *,
        task_id: int = 0,
        force: bool = False,
    ):
        return SimpleNamespace(
            task_id=task_id,
            source_chat_id=source_chat_id,
            target_chat_id=target_chat_id,
            checked_at="2026-09-11T00:00:00+00:00",
            accounts=[],
        )


class FakeAccountLogin:
    def __init__(self) -> None:
        self.pool = FakeAccountPool()


@pytest.fixture
async def database(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'admin.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    database = LocalDatabase(factory)
    yield database
    await engine.dispose()


async def create_task(database: LocalDatabase) -> RelayTask:
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1001,
            source_title="来源频道",
            target_chat_id=-2001,
            target_title="目标频道",
            start_message_id=1,
            normalized_start_message_id=1,
            normalized_end_message_id=10,
            history_end_message_id=10,
            relay_mode=RelayMode.HISTORY_AND_LIVE,
            phase=TaskPhase.LIVE,
            status=TaskStatus.RUNNING,
            paused=False,
        )
        session.add(task)
        await session.flush()
        session.add(
            RelayBatch(
                task_id=task.id,
                source_chat_id=-1001,
                batch_key="message:1",
                source_first_message_id=1,
                source_last_message_id=1,
                source_time=datetime(2026, 9, 1, tzinfo=UTC),
                member_message_ids=[1],
                payload=[],
                phase=BatchPhase.LIVE,
                status=BatchStatus.SUCCESS,
                target_message_ids=[101],
                operation_key=f"admin-test:{task.id}:1",
            )
        )
        return task


async def client_for(
    database: LocalDatabase,
    reconciler: object | None = None,
    account_login: object | None = None,
    gateway: object | None = None,
    settings: Settings | None = None,
    bot_probe=None,
    loaded_ids: tuple[int, ...] = (),
) -> TestClient:
    supervisor = FakeSupervisor(database)
    supervisor.runtimes = dict.fromkeys(loaded_ids)
    app = create_admin_app(
        database,  # type: ignore[arg-type]
        supervisor,  # type: ignore[arg-type]
        reconciler or FakeReconciler(),  # type: ignore[arg-type]
        account_login=account_login,  # type: ignore[arg-type]
        gateway=gateway,  # type: ignore[arg-type]
        token=TOKEN,
        settings=settings,
        bot_probe=bot_probe,
    )
    client = TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True))
    await client.start_server()
    return client


async def login(client: TestClient) -> None:
    response = await client.post("/admin/login", data={"token": TOKEN}, allow_redirects=False)
    assert response.status == 302
    assert response.headers["Location"] == "/admin/"


async def csrf_token(client: TestClient) -> str:
    response = await client.get("/admin/")
    body = await response.text()
    match = re.search(r"const csrf='([^']+)'", body)
    assert match is not None
    return match.group(1)


@pytest.mark.asyncio
async def test_admin_login_rotates_server_side_session(database) -> None:
    client = await client_for(database)
    try:
        await login(client)
        first = client.session.cookie_jar.filter_cookies(client.make_url("/admin/"))[
            "relay_admin_session"
        ].value
        await login(client)
        second = client.session.cookie_jar.filter_cookies(client.make_url("/admin/"))[
            "relay_admin_session"
        ].value
        assert first != second
        assert len(first) >= 32 and len(second) >= 32
    finally:
        await client.close()


@pytest.mark.parametrize(
    "failure,status,error",
    [
        (TimeoutError("SECRET_SESSION"), 504, "source_read_timeout"),
        (RuntimeError("SECRET_TOKEN"), 500, "preview_failed"),
        (KeyError("SECRET_HASH"), 500, "preview_failed"),
    ],
)
async def test_preview_remote_failure_redacted(database, failure, status, error):
    class BrokenGateway(PreviewGateway):
        async def fetch_messages(self, chat_id, ids):
            raise failure

    task = await create_task(database)
    client = await client_for(database, gateway=BrokenGateway())
    try:
        await login(client)
        csrf = await csrf_token(client)
        response = await client.post(
            "/admin/api/operations/preview",
            json={"task_id": task.id, "input_mode": "source", "message_id": 7},
            headers={"X-Relay-CSRF": csrf},
        )
        assert response.status == status
        assert await response.json() == {"ok": False, "error": error}
    finally:
        await client.close()


async def test_preview_concurrency_and_lock_release(database):
    entered, release = asyncio.Event(), asyncio.Event()

    class SlowGateway(PreviewGateway):
        async def fetch_messages(self, chat_id, ids):
            entered.set()
            await release.wait()
            return await super().fetch_messages(chat_id, ids)

    task = await create_task(database)
    client = await client_for(database, gateway=SlowGateway())
    first = None
    try:
        await login(client)
        csrf = await csrf_token(client)
        headers = {"X-Relay-CSRF": csrf}
        first = asyncio.create_task(
            client.post(
                "/admin/api/operations/preview",
                json={"task_id": task.id, "input_mode": "source", "message_id": 7},
                headers=headers,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        second = await client.post(
            "/admin/api/operations/preview",
            json={"task_id": task.id, "text": "test"},
            headers=headers,
        )
        assert second.status == 409
        assert await second.json() == {"ok": False, "error": "preview_busy"}
        release.set()
        assert (await first).status == 200
        third = await client.post(
            "/admin/api/operations/preview",
            json={"task_id": task.id, "text": "test"},
            headers=headers,
        )
        assert third.status == 200
    finally:
        release.set()
        if first is not None:
            await first
        await client.close()


@pytest.mark.asyncio
async def test_admin_login_protects_dashboard_and_sets_security_headers(database) -> None:
    client = await client_for(database)
    try:
        response = await client.get("/admin/", allow_redirects=False)
        assert response.status == 302
        assert response.headers["Location"] == "/admin/login"
        assert response.headers["X-Frame-Options"] == "DENY"

        health = await client.get("/admin/health")
        assert health.status == 200
        assert (await health.json())["status"] == "ok"

        rejected = await client.post("/admin/login", data={"token": "wrong"}, allow_redirects=False)
        assert rejected.status == 302
        assert rejected.headers["Location"] == "/admin/login?error=1"

        await login(client)
        dashboard = await client.get("/admin/")
        assert dashboard.status == 200
        assert "搬运系统总览" in await dashboard.text()
        assert dashboard.headers["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in dashboard.headers["Content-Security-Policy"]

        for _ in range(5):
            rejected = await client.post(
                "/admin/login", data={"token": "wrong"}, allow_redirects=False
            )
            assert rejected.status == 302
        throttled = await client.post(
            "/admin/login", data={"token": "wrong"}, allow_redirects=False
        )
        assert throttled.status == 429
        assert throttled.headers["Retry-After"] == "300"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_account_center_shows_health_and_validates_toggle(database) -> None:
    account_login = FakeAccountLogin()
    client = await client_for(database, account_login=account_login)
    try:
        await login(client)
        page = await client.get("/admin/accounts")
        body = await page.text()
        assert page.status == 200
        assert "冻结" in body and "Premium 到期日" in body
        assert "部署推荐" in body
        assert "2 核 / 4 GB / 20 GB SSD" in body
        assert "香港、新加坡或日本" in body
        assert "账号手机号地区不必与服务器地区一致" in body
        assert "const esc=" in body

        response = await client.get("/admin/api/accounts")
        account = (await response.json())["accounts"][0]
        assert account["premium"] is True
        assert account["receive_restricted"] is True
        assert account["send_restricted"] is True
        assert account["premium_expires_at"] == "2027-02-03"

        csrf = await csrf_token(client)
        rotation = await client.post(
            "/admin/api/accounts/rotation",
            json={"enabled": False},
            headers={"X-Relay-CSRF": csrf},
        )
        assert rotation.status == 200
        assert account_login.pool.rotation_enabled is False

        invalid = await client.post(
            "/admin/api/accounts/42/toggle",
            json={"enabled": "false"},
            headers={"X-Relay-CSRF": csrf},
        )
        assert invalid.status == 400
        changed = await client.post(
            "/admin/api/accounts/42/toggle",
            json={"enabled": False},
            headers={"X-Relay-CSRF": csrf},
        )
        assert changed.status == 200
        assert account_login.pool.enabled is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_account_center_returns_and_refreshes_task_assignments(database) -> None:
    task = await create_task(database)
    account_login = FakeAccountLogin()
    client = await client_for(database, account_login=account_login)
    try:
        await login(client)
        response = await client.get("/admin/api/accounts")
        payload = await response.json()
        assert payload["rotation_enabled"] is True
        assert payload["assignments"][0]["task_id"] == task.id
        assert payload["assignments"][0]["source"] == "来源频道"

        csrf = await csrf_token(client)
        refreshed = await client.post(
            "/admin/api/accounts/assignments/refresh",
            headers={"X-Relay-CSRF": csrf},
        )
        assert refreshed.status == 200
        assert (await refreshed.json())["assignments"][0]["target"] == "目标频道"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_admin_overview_returns_task_and_batch_metrics(database) -> None:
    task = await create_task(database)
    client = await client_for(database)
    try:
        await login(client)
        response = await client.get("/admin/api/overview")
        assert response.status == 200
        payload = await response.json()
        assert payload["summary"]["tasks"] == 1
        assert payload["summary"]["successful_batches"] == 1
        assert payload["tasks"][0]["id"] == task.id
        assert payload["tasks"][0]["source"] == "来源频道"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_admin_action_requires_csrf_and_records_pause(database) -> None:
    task = await create_task(database)
    client = await client_for(database)
    try:
        await login(client)
        rejected = await client.post(f"/admin/api/tasks/{task.id}/pause")
        assert rejected.status == 403

        csrf = await csrf_token(client)
        response = await client.post(
            f"/admin/api/tasks/{task.id}/pause", headers={"X-Relay-CSRF": csrf}
        )
        assert response.status == 200
        assert (await response.json())["task"]["paused"] is True
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            audit = await session.scalar(select(AuditLog).where(AuditLog.object_id == str(task.id)))
            assert stored is not None and stored.paused is True
            assert audit is not None and audit.action == "web.pause"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_admin_serializes_same_task_actions(database) -> None:
    task = await create_task(database)
    reconciler = TrackingReconciler()
    client = await client_for(database, reconciler)
    try:
        await login(client)
        csrf = await csrf_token(client)
        responses = await asyncio.gather(
            client.post(
                f"/admin/api/tasks/{task.id}/audit",
                headers={"X-Relay-CSRF": csrf},
            ),
            client.post(
                f"/admin/api/tasks/{task.id}/audit",
                headers={"X-Relay-CSRF": csrf},
            ),
        )
        assert [response.status for response in responses] == [200, 200]
        assert reconciler.maximum_active == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_admin_limits_task_cards_but_keeps_global_totals(database) -> None:
    async with database.session() as session:
        session.add_all(
            [
                RelayTask(
                    source_chat_id=-(10_000 + index),
                    source_title=f"来源 {index}",
                    target_chat_id=-(20_000 + index),
                    target_title=f"目标 {index}",
                    start_message_id=1,
                    normalized_start_message_id=1,
                    normalized_end_message_id=1,
                    history_end_message_id=1,
                    relay_mode=RelayMode.HISTORY_ONLY,
                    phase=TaskPhase.BACKFILL,
                    status=TaskStatus.COMPLETED,
                    paused=False,
                )
                for index in range(201)
            ]
        )
    client = await client_for(database)
    try:
        await login(client)
        response = await client.get("/admin/api/overview")
        payload = await response.json()
        assert response.status == 200
        assert payload["summary"]["tasks"] == 201
        assert len(payload["tasks"]) == 200
    finally:
        await client.close()


def test_notification_presets_have_complete_distinct_profiles() -> None:
    assert set(NOTIFICATION_PRESETS) == {"essential", "standard", "all"}
    fields = {frozenset(values) for values in NOTIFICATION_PRESETS.values()}
    assert len(fields) == 1
    assert not NOTIFICATION_PRESETS["essential"]["notify_live_delivered"]
    assert NOTIFICATION_PRESETS["standard"]["notify_live_delivered"]
    assert all(NOTIFICATION_PRESETS["all"].values())


class PreviewGateway:
    def __init__(self, *, readable: bool = True) -> None:
        self.readable = readable
        self.requests: list[tuple[int, list[int]]] = []

    async def inspect_chat_access(self, chat_id: int):
        return SimpleNamespace(readable=self.readable)

    async def fetch_messages(self, chat_id: int, ids: list[int]):
        self.requests.append((chat_id, ids))
        return [
            SourceMessage(
                chat_id,
                ids[0],
                datetime.now(UTC),
                "Buy 😀 hello",
                entities=[
                    TextEntity(
                        "MessageEntityCustomEmoji", 4, 2, {"document_id": 987654321012345678}
                    )
                ],
            )
        ]


@pytest.mark.asyncio
async def test_operator_page_and_apis_require_authentication(database) -> None:
    client = await client_for(database)
    try:
        page = await client.get("/admin/tools", allow_redirects=False)
        assert page.status == 302
        health = await client.get("/admin/api/operations/health")
        assert health.status == 401
        await login(client)
        page = await client.get("/admin/tools")
        body = await page.text()
        assert page.status == 200
        assert all(label in body for label in ("配置检查向导", "运行健康中心", "文字替换预览"))
        assert TOKEN not in body
        assert 'role="tabpanel"' in body
        rejected = await client.post("/admin/api/operations/preview", json={"task_id": 1})
        assert rejected.status == 403
        rejected = await client.post("/admin/api/operations/setup/refresh", json={})
        assert rejected.status == 403
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_health_counts_scheduled_head_and_pagination(database) -> None:
    task = await create_task(database)
    now = datetime.now(UTC)
    async with database.session() as session:
        session.add_all(
            [
                RelayBatch(
                    task_id=task.id,
                    source_chat_id=-1001,
                    batch_key=f"message:{i}",
                    source_first_message_id=i,
                    source_last_message_id=i,
                    source_time=now,
                    member_message_ids=[i],
                    payload=[],
                    phase=BatchPhase.LIVE,
                    status=BatchStatus.QUEUED,
                    due_at=now + timedelta(seconds=seconds),
                    operation_key=f"health:{i}",
                )
                for i, seconds in ((2, 86400), (3, 5))
            ]
        )
    client = await client_for(database, loaded_ids=(task.id,))
    try:
        await login(client)
        response = await client.get("/admin/api/operations/health?limit=1")
        data = await response.json()
        assert response.status == 200
        assert data["summary"] == {"pending": 2, "blocked": 0, "successful": 1}
        assert data["tasks"][0]["state"] == "scheduled"
        assert data["tasks"][0]["wait_seconds"] > 86000
        assert data["has_more"] is False
        for query in ("limit=0", "offset=-1", "limit=51", "limit=bad"):
            assert (await client.get("/admin/api/operations/health?" + query)).status == 400
        empty = await client.get("/admin/api/operations/health?offset=1")
        assert (await empty.json())["tasks"] == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_setup_checks_reader_separately_and_redacts_credentials(database, tmp_path) -> None:
    task = await create_task(database)
    account_login = FakeAccountLogin()

    async def public_accounts():
        return [
            {
                "id": "42",
                "label": "reader",
                "reader": True,
                "connected": True,
                "premium": True,
                "api_hash": "SECRET_HASH",
                "string_session": "SECRET_SESSION",
            }
        ]

    async def assignment(*args, **kwargs):
        return SimpleNamespace(accounts=[{"eligible": True, "premium": True}], checked_at="now")

    async def bot_probe():
        return SimpleNamespace(token="SECRET_TOKEN")

    account_login.pool.public_accounts = public_accounts
    account_login.pool.route_assignment = assignment
    settings = Settings(
        _env_file=None,
        telegram_bot_token="SECRET_TOKEN",
        database_url="sqlite://",
        ADMIN_USER_IDS="123",
        temp_dir=tmp_path,
    )
    client = await client_for(
        database,
        account_login=account_login,
        gateway=PreviewGateway(readable=False),
        settings=settings,
        bot_probe=bot_probe,
    )
    try:
        await login(client)
        response = await client.get("/admin/api/operations/setup")
        data = await response.json()
        assert response.status == 200
        assert data["tasks"][0]["id"] == task.id
        assert data["tasks"][0]["status"] == "failed"
        assert data["tasks"][0]["premium_accounts"] == 1
        assert all(
            secret not in str(data) for secret in ("SECRET_HASH", "SECRET_SESSION", "SECRET_TOKEN")
        )
        assert next(c for c in data["checks"] if c["key"] == "bot")["status"] == "passed"
        assert next(c for c in data["checks"] if c["key"] == "admins")["status"] == "passed"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_preview_preserves_custom_emoji_and_has_no_writes(database) -> None:
    task = await create_task(database)
    async with database.session() as session:
        session.add(
            TextRule(
                task_id=task.id,
                kind=RuleKind.PLAIN,
                pattern="Buy",
                replacement="欢迎购买",
                priority=0,
            )
        )
    gateway = PreviewGateway()
    client = await client_for(database, gateway=gateway)
    try:
        await login(client)
        csrf = await csrf_token(client)
        response = await client.post(
            "/admin/api/operations/preview",
            json={
                "task_id": task.id,
                "input_mode": "source",
                "message_id": 7,
                "source_chat_id": -99999,
            },
            headers={"X-Relay-CSRF": csrf},
        )
        data = await response.json()
        assert response.status == 200
        assert data["result"] == "欢迎购买 😀 hello"
        assert data["result_entities"][0]["offset"] == 5
        assert data["result_entities"][0]["document_id"] == "987654321012345678"
        assert data["custom_emoji_preserved"] is True
        assert data["side_effects"] is False
        assert gateway.requests == [(-1001, [7])]
        response = await client.post(
            "/admin/api/operations/preview",
            json={
                "task_id": task.id,
                "input_mode": "source",
                "message_id": 7,
                "rules": [{"kind": "plain", "pattern": "😀", "replacement": "删除"}],
            },
            headers={"X-Relay-CSRF": csrf},
        )
        assert (await response.json())["result"] == "Buy 😀 hello"
        async with database.session() as session:
            rules = list(await session.scalars(select(TextRule).where(TextRule.task_id == task.id)))
            batches = list(
                await session.scalars(select(RelayBatch).where(RelayBatch.task_id == task.id))
            )
            assert len(rules) == 1 and rules[0].replacement == "欢迎购买"
            assert len(batches) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        {"rules": [{"kind": "regex", "pattern": "a*", "replacement": "x"}]},
        {"rules": [{"kind": "plain", "pattern": "a", "replacement": "x", "ignore_case": "false"}]},
        {"rules": [{"kind": "plain", "pattern": "a", "replacement": "x", "priority": True}]},
        {"rules": [{"kind": "bad", "pattern": "a"}]},
        {"text": "a" * 9000},
        {
            "text": "aa",
            "rules": [
                {"kind": "plain", "pattern": "a", "replacement": "x" * 4000},
                {"kind": "plain", "pattern": "x", "replacement": "yy"},
            ],
        },
        {"input_mode": "source", "message_id": True},
        {"input_mode": "other"},
    ],
)
async def test_preview_rejects_invalid_or_unbounded_input(database, extra) -> None:
    task = await create_task(database)
    client = await client_for(database)
    try:
        await login(client)
        csrf = await csrf_token(client)
        body = {"task_id": task.id, "text": "a", **extra}
        response = await client.post(
            "/admin/api/operations/preview", json=body, headers={"X-Relay-CSRF": csrf}
        )
        assert response.status == 400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_preview_manual_draft_and_not_found(database) -> None:
    task = await create_task(database)
    client = await client_for(database)
    try:
        await login(client)
        csrf = await csrf_token(client)
        response = await client.post(
            "/admin/api/operations/preview",
            json={
                "task_id": task.id,
                "text": "Hello",
                "rules": [{"kind": "plain", "pattern": "hello", "replacement": "你好"}],
            },
            headers={"X-Relay-CSRF": csrf},
        )
        data = await response.json()
        assert response.status == 200
        assert data["result"] == "你好"
        assert data["rule_source"] == "candidate"
        assert data["custom_emoji_count"] == 0
        response = await client.post(
            "/admin/api/operations/preview",
            json={"task_id": 999, "text": "test"},
            headers={"X-Relay-CSRF": csrf},
        )
        assert response.status == 404
    finally:
        await client.close()
