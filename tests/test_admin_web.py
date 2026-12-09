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

import relay.admin_web as admin_web_module
from relay.admin_web import create_admin_app
from relay.bot_menu import BotMenuService
from relay.bot_ui import NOTIFICATION_PRESETS
from relay.config import Settings
from relay.domain import (
    AuditScope,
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
from relay.models import (
    AuditLog,
    Base,
    DetectorRule,
    NotificationSetting,
    RelayAuditRun,
    RelayBatch,
    RelayTask,
    TextRule,
)

TOKEN = "0123456789abcdef0123456789abcdef"


@pytest.mark.asyncio
async def test_vue_login_uses_server_session_and_csrf(database) -> None:
    client = await client_for(database)
    try:
        assert (await client.get("/admin/api/session")).status == 401
        rejected = await client.post(
            "/admin/login", data={"token": "wrong"}, headers={"Accept": "application/json"}
        )
        assert rejected.status == 401
        assert (await rejected.json())["error"] == "invalid_admin_token"
        response = await client.post(
            "/admin/login", data={"token": TOKEN}, headers={"Accept": "application/json"}
        )
        assert response.status == 200
        data = await response.json()
        assert data["ok"] is True
        assert response.cookies["relay_admin_session"]["httponly"]
        session = await client.get("/admin/api/session")
        assert (await session.json())["csrf"] == data["csrf"]
        rejected = await client.post("/admin/logout", data={"csrf": "wrong"})
        assert rejected.status == 403
        assert (await client.get("/admin/api/session")).status == 200
        await client.post("/admin/logout", data={"csrf": data["csrf"]})
        assert (await client.get("/admin/api/session")).status == 401
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_vue_assets_public_but_business_data_and_page_protected(
    database, monkeypatch, tmp_path
) -> None:
    assets = tmp_path / "app"
    assets.mkdir()
    (assets / "index.html").write_text(
        '<html><head><title>Telegram Relay</title></head><body><div id="app"></div></body></html>',
        encoding="utf-8",
    )
    (assets / "application.css").write_text("body { margin: 0; }", encoding="utf-8")
    monkeypatch.setattr(admin_web_module, "FRONTEND_DIRECTORY", assets)
    client = await client_for(database)
    try:
        asset = await client.get("/admin/app/application.css")
        assert asset.status == 200
        assert "text/css" in asset.headers["Content-Type"]
        assert (await client.get("/admin/api/overview")).status == 401
        page = await client.get("/admin/accounts", allow_redirects=False)
        assert page.status == 302
        await login(client)
        for path in ("/admin/", "/admin/accounts", "/admin/tools"):
            page = await client.get(path)
            body = await page.text()
            assert page.status == 200
            assert '<div id="app">' in body
            assert TOKEN not in body
            assert re.search(r"const csrf='[^']+'", body)
        assert (await client.get("/admin/app/missing.js")).status == 404
    finally:
        await client.close()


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
        self.activated: list[int] = []
        self.notifier = None

    async def activate_task(self, task_id: int) -> None:
        self.activated.append(task_id)

    async def pause_task(
        self,
        task_id: int,
        *,
        persist: bool = True,
        invalidate_configuration: bool = True,
        expected_generation: int | None = None,
    ) -> None:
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

        self.assignment_cache = {}
        self.probed_tasks = []
        self.cache_reads = []

    def cached_route_assignment(self, source_chat_id, target_chat_id, *, task_id):
        self.cache_reads.append(task_id)
        return self.assignment_cache.get((task_id, source_chat_id, target_chat_id))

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
        self.probed_tasks.append(task_id)
        result = SimpleNamespace(
            expires_at=float("inf"),
            task_id=task_id,
            source_chat_id=source_chat_id,
            target_chat_id=target_chat_id,
            checked_at="2026-09-11T00:00:00+00:00",
            accounts=[],
        )
        self.assignment_cache[(task_id, source_chat_id, target_chat_id)] = result
        return result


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
    bot_menu: BotMenuService | None = None,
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
        bot_menu=bot_menu,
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
@pytest.mark.parametrize("stage", ["history", "live"])
async def test_random_pacing_rejects_zero_max_below_minimum_without_changing_task(
    database, stage
) -> None:
    task = await create_task(database)
    client = await client_for(database)
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        base = f"/admin/api/management/tasks/{task.id}"
        before = (await (await client.get(base)).json())["task"]
        payload = {
            "mode": before["mode"],
            "history": before["history"],
            "live": before["live"],
        }
        payload[stage] = {
            **payload[stage],
            "mode": "random_interval",
            "min_delay_seconds": 10,
            "max_delay_seconds": 0,
        }
        response = await client.post(base + "/settings", json=payload, headers=headers)
        assert response.status == 400
        assert "最大等待不能小于最小等待" in (await response.json())["error"]
        after = (await (await client.get(base)).json())["task"]
        assert after == before
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_web_settings_rules_notifications_share_persisted_bot_state(database) -> None:
    from relay.bot_ui import task_card
    from relay.pacing import IMMEDIATE_PACING, ORIGINAL_PACING, pacing_payload

    task = await create_task(database)
    async with database.session() as session:
        session.add(NotificationSetting(task_id=task.id, private_user_id=123))
    client = await client_for(database)
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        base = f"/admin/api/management/tasks/{task.id}"
        assert (await client.post(base + "/settings", json={})).status == 403
        response = await client.post(
            base + "/settings",
            json={
                "mode": "history_and_live",
                "revision": 1,
                "history": {
                    **pacing_payload(ORIGINAL_PACING),
                    "mode": "fixed_interval",
                    "fixed_delay_seconds": 37,
                },
                "live": pacing_payload(IMMEDIATE_PACING),
            },
            headers=headers,
        )
        assert response.status == 200
        card = await task_card(database, task.id)
        assert card is not None and "37 秒" in card[0]
        invalid = await client.post(
            base + "/text-rules",
            json={"kind": "regex", "pattern": "^", "replacement": "bad"},
            headers=headers,
        )
        assert invalid.status == 400
        response = await client.post(
            base + "/text-rules",
            json={
                "kind": "plain",
                "pattern": "old",
                "replacement": "new",
                "enabled": True,
                "ignore_case": False,
            },
            headers=headers,
        )
        assert response.status == 200
        detail = await (await client.get(base)).json()
        assert len(detail["texts"]) == 1
        rule = detail["texts"][0]
        response = await client.post(
            base + "/text-rules", json={**rule, "replacement": "updated"}, headers=headers
        )
        assert response.status == 200
        async with database.session() as session:
            stored = await session.get(TextRule, rule["id"])
            assert stored.replacement == "updated" and not stored.ignore_case
        notification = detail["notifications"]
        notification.update(
            mode="both",
            channel_id="-1001234567890",
            message_thread_id=42,
            notify_live_delivered=False,
        )
        assert (
            await client.post(base + "/notifications", json=notification, headers=headers)
        ).status == 200
        async with database.session() as session:
            stored = await session.get(NotificationSetting, task.id)
            assert stored.channel_id == -1001234567890 and stored.message_thread_id == 42
            assert stored.notify_live_delivered is False
        assert (
            await client.post(
                base + "/image-rules", json={"detector": "qr", "pattern": "*"}, headers=headers
            )
        ).status == 200
        detail = await (await client.get(base)).json()
        assert detail["images"][0]["pattern"] == "*"
        assert (
            await client.post(
                base + "/text-rules", json={"id": rule["id"], "action": "delete"}, headers=headers
            )
        ).status == 200
        assert (await (await client.get(base)).json())["texts"] == []
        bad = await client.post(
            base + "/notifications", json={**notification, "channel_id": ""}, headers=headers
        )
        assert bad.status == 400 and (await bad.json())["ok"] is False
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("start_paused", [False, True])
async def test_web_creation_uses_permission_and_album_validation(
    database, monkeypatch, start_paused
) -> None:
    from relay.contracts import ChatAccess, ResolvedMessageLink

    class Gateway:
        async def resolve_message_link(self, link):
            return ResolvedMessageLink(-101, "source", 11, 900, 10, 12)

        async def inspect_chat_access(self, chat_id):
            return ChatAccess(chat_id, "target", True, chat_id != -300, chat_id != -300)

        async def latest_message_id(self, chat_id):
            return 99

        async def expand_album_boundary(self, chat_id, message_id):
            return 98, 100

    activated: list[int] = []

    async def track_activation(self, task_id):
        activated.append(task_id)

    monkeypatch.setattr(FakeSupervisor, "activate_task", track_activation)
    client = await client_for(database, gateway=Gateway())
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        payload = {
            "source_link": "https://t.me/source/11",
            "target_id": "-300",
            "mode": "history_and_live",
        }
        if start_paused:
            payload["start_paused"] = True
        response = await client.post("/admin/api/management/tasks", json=payload, headers=headers)
        assert response.status == 400
        payload["target_id"] = "-200"
        response = await client.post("/admin/api/management/tasks", json=payload, headers=headers)
        assert response.status == 200
        task_id = (await response.json())["task_id"]
        assert activated == ([] if start_paused else [task_id])
        async with database.session() as session:
            stored = await session.get(RelayTask, task_id)
            assert stored.normalized_start_message_id == 10
            assert stored.normalized_end_message_id == 100
            assert stored.history_end_message_id == 99
            assert stored.paused is start_paused
            if start_paused:
                assert stored.status == TaskStatus.PAUSED
        if start_paused:
            resumed = await client.post(
                f"/admin/api/tasks/{task_id}/resume", json={}, headers=headers
            )
            assert resumed.status == 200
            async with database.session() as session:
                stored = await session.get(RelayTask, task_id)
                assert stored.paused is False
                assert stored.normalized_start_message_id == 10
        payload["target_id"] = "-101"
        assert (
            await client.post("/admin/api/management/tasks", json=payload, headers=headers)
        ).status == 400
        payload["start_paused"] = "false"
        response = await client.post("/admin/api/management/tasks", json=payload, headers=headers)
        assert response.status == 400
        assert "布尔值" in (await response.json())["error"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_web_logo_rule_creation_and_deletion_remove_owned_template(
    database, tmp_path
) -> None:
    import base64
    from io import BytesIO

    from PIL import Image

    task = await create_task(database)
    settings = Settings(
        _env_file=None,
        telegram_bot_token="TEST_TOKEN",
        database_url="sqlite://",
        logo_template_dir=tmp_path / "logos",
    )
    client = await client_for(database, settings=settings)
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        base = f"/admin/api/management/tasks/{task.id}"
        raw = BytesIO()
        Image.new("RGB", (32, 32), "white").save(raw, format="PNG")
        response = await client.post(
            base + "/image-rules",
            json={
                "detector": "logo",
                "pattern": "own",
                "template": base64.b64encode(raw.getvalue()).decode(),
            },
            headers=headers,
        )
        assert response.status == 200
        async with database.session() as session:
            rule = await session.scalar(select(DetectorRule).where(DetectorRule.task_id == task.id))
            rule_id = rule.id
            from pathlib import Path

            path = Path(rule.options["template_path"])
        assert await asyncio.to_thread(path.is_file)
        response = await client.post(
            base + "/image-rules", json={"id": rule_id, "action": "delete"}, headers=headers
        )
        assert response.status == 200 and not await asyncio.to_thread(path.exists)
        async with database.session() as session:
            assert await session.get(DetectorRule, rule_id) is None
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("template_kind", ["outside", "other_task", "shared"])
async def test_web_logo_deletion_preserves_unowned_or_shared_files(
    database, tmp_path, template_kind
) -> None:
    task = await create_task(database)
    root = tmp_path / "logos"
    directory = root / str(task.id)
    directory.mkdir(parents=True)
    path = directory / "shared.png"
    if template_kind == "outside":
        path = tmp_path / "unrelated.png"
    elif template_kind == "other_task":
        path = root / "another-task" / "unrelated.png"
        path.parent.mkdir()
    path.write_bytes(b"preserve this file")
    async with database.session() as session:
        rule = DetectorRule(
            task_id=task.id, detector="logo", pattern="delete", options={"template_path": str(path)}
        )
        session.add(rule)
        await session.flush()
        rule_id = rule.id
        if template_kind == "shared":
            session.add(
                DetectorRule(
                    task_id=task.id,
                    detector="logo",
                    pattern="keep",
                    options={"template_path": str(path)},
                )
            )
    settings = Settings(
        _env_file=None,
        telegram_bot_token="TEST_TOKEN",
        database_url="sqlite://",
        logo_template_dir=root,
    )
    client = await client_for(database, settings=settings)
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        response = await client.post(
            f"/admin/api/management/tasks/{task.id}/image-rules",
            json={"id": rule_id, "action": "delete"},
            headers=headers,
        )
        assert response.status == 200 and path.read_bytes() == b"preserve this file"
        async with database.session() as session:
            assert await session.get(DetectorRule, rule_id) is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_web_mode_switch_discards_only_unsent_pre_switch_content(database) -> None:
    from relay.pacing import IMMEDIATE_PACING, ORIGINAL_PACING, pacing_payload

    class Gateway:
        async def latest_message_id(self, chat_id):
            return 99

        async def expand_album_boundary(self, chat_id, message_id):
            return 98, 100

    task = await create_task(database)
    async with database.session() as session:
        session.add(
            RelayBatch(
                task_id=task.id,
                source_chat_id=task.source_chat_id,
                batch_key="old",
                source_first_message_id=5,
                source_last_message_id=5,
                source_time=datetime.now(UTC),
                member_message_ids=[5],
                payload=[],
                phase=BatchPhase.BACKFILL,
                status=BatchStatus.QUEUED,
                operation_key="old",
            )
        )
    client = await client_for(database, gateway=Gateway())
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        response = await client.post(
            f"/admin/api/management/tasks/{task.id}/settings",
            json={
                "mode": "live_only",
                "revision": 1,
                "history": pacing_payload(ORIGINAL_PACING),
                "live": pacing_payload(IMMEDIATE_PACING),
            },
            headers=headers,
        )
        assert response.status == 200
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.latest_processed_message_id == stored.delivery_cursor == 100
            assert stored.normalized_end_message_id == 100 and stored.paused is False
            rows = list(
                await session.scalars(
                    select(RelayBatch)
                    .where(RelayBatch.task_id == task.id)
                    .order_by(RelayBatch.source_first_message_id)
                )
            )
            assert rows[0].status is BatchStatus.SUCCESS
            assert rows[1].status is BatchStatus.SKIPPED
            assert rows[1].error_code == "MODE_SWITCH_LIVE_ONLY"
    finally:
        await client.close()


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
        assert "telegram" in (await dashboard.text()).lower()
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
        assert TOKEN not in body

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
async def test_account_center_reads_only_current_page_cache_until_explicit_refresh(
    database,
) -> None:
    task = await create_task(database)
    async with database.session() as session:
        second = RelayTask(
            source_chat_id=-1002,
            target_chat_id=-2002,
            source_title="S2",
            target_title="T2",
            start_message_id=1,
            normalized_start_message_id=1,
        )
        session.add(second)
        await session.flush()
        second_id = second.id
    account_login = FakeAccountLogin()
    pool = account_login.pool
    client = await client_for(database, account_login=account_login)
    path = "/admin/api/accounts/assignments"
    try:
        await login(client)
        payload = await (await client.get("/admin/api/accounts")).json()
        assert payload["rotation_enabled"] is True
        assert "assignments" not in payload
        assert pool.probed_tasks == pool.cache_reads == []

        cached = await (await client.get(path + "?limit=1&offset=1")).json()
        assert cached["total"] == 2 and cached["limit"] == cached["offset"] == 1
        assert [row["task_id"] for row in cached["assignments"]] == [second_id]
        assert cached["assignments"][0]["checked_at"] is None
        assert cached["assignments"][0]["accounts"] == []
        assert pool.cache_reads == [second_id] and pool.probed_tasks == []
        for query in ("limit=51", "offset=-1", "limit=bad"):
            assert (await client.get(path + "?" + query)).status == 400

        headers = {"X-Relay-CSRF": await csrf_token(client)}
        for body in ({}, {"task_id": True}, {"task_id": -3}, {"task_id": "1"}):
            assert (await client.post(path + "/refresh", json=body, headers=headers)).status == 400
        assert (
            await client.post(path + "/refresh", json={"task_id": 999}, headers=headers)
        ).status == 404
        assert (await client.post(path + "/refresh", json={"task_id": task.id})).status == 403
        assert not pool.probed_tasks

        refreshed = await client.post(path + "/refresh", json={"task_id": task.id}, headers=headers)
        row = (await refreshed.json())["assignment"]
        assert row["task_id"] == task.id and row["target"] == "目标频道"
        assert row["checked_at"] and not row["stale"]
        pool.assignment_cache[(task.id, task.source_chat_id, task.target_chat_id)].expires_at = 0
        cached = await (await client.get(path + "?limit=1")).json()
        assert cached["assignments"][0] == {**row, "stale": True}
        assert pool.probed_tasks == [task.id]
    finally:
        await client.close()


async def test_account_refresh_does_not_queue_probes_or_block_cached_reads(database, monkeypatch):
    task = await create_task(database)
    login_service = FakeAccountLogin()
    pool = login_service.pool
    original_probe = pool.route_assignment
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_probe(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_probe(*args, **kwargs)

    pool.route_assignment = slow_probe
    client = await client_for(database, account_login=login_service)
    path = "/admin/api/accounts/assignments"
    first = None
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        body = {"task_id": task.id}
        first = asyncio.create_task(client.post(path + "/refresh", json=body, headers=headers))
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert (await client.post(path + "/refresh", json=body, headers=headers)).status == 409
        assert (await (await client.get(path)).json())["assignments"][0]["checked_at"] is None
        release.set()
        assert (await first).status == 200

        release.clear()
        monkeypatch.setattr(admin_web_module, "ASSIGNMENT_REFRESH_TIMEOUT_SECONDS", 0.01)
        timed_out = await client.post(path + "/refresh", json=body, headers=headers)
        assert timed_out.status == 504
        assert (await (await client.get(path)).json())["assignments"][0]["checked_at"]
        release.set()
        assert (await client.post(path + "/refresh", json=body, headers=headers)).status == 200
    finally:
        release.set()
        if first is not None:
            await first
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
@pytest.mark.parametrize("premium_result", ["timeout", "failure", True, False])
async def test_overview_returns_local_data_when_optional_premium_probe_stalls_or_fails(
    database, monkeypatch, premium_result
) -> None:
    task = await create_task(database)
    monkeypatch.setattr(admin_web_module, "OVERVIEW_PREMIUM_TIMEOUT_SECONDS", 0.02)
    cancelled = False

    async def premium():
        nonlocal cancelled
        if premium_result == "timeout":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
        if premium_result == "failure":
            raise RuntimeError("Telegram metadata unavailable")
        return premium_result

    client = await client_for(
        database, gateway=SimpleNamespace(has_reader=True, account_is_premium=premium)
    )
    try:
        await login(client)
        response = await asyncio.wait_for(client.get("/admin/api/overview"), timeout=1.0)
        assert response.status == 200
        payload = await response.json()
        assert payload["tasks"][0]["id"] == task.id
        assert payload["summary"]["tasks"] == 1
        assert payload["onboarding"]["account_ready"] is True
        expected = premium_result if isinstance(premium_result, bool) else None
        assert payload["summary"]["telegram_premium"] is expected
        assert cancelled is (premium_result == "timeout")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_admin_overview_localizes_old_audit_issues_and_keeps_raw_evidence(database) -> None:
    task = await create_task(database)
    issue = {
        "code": "SOURCE_MESSAGES_NOT_QUEUED",
        "severity": "failed",
        "detail": "missing=[140]",
        "batch_id": None,
    }
    async with database.session() as session:
        session.add(
            RelayAuditRun(
                task_id=task.id,
                scope=AuditScope.FINAL,
                status=AuditStatus.FAILED,
                checked_batches=44,
                checked_messages=51,
                issues=[issue],
                metrics={},
                completed_at=datetime.now(UTC),
            )
        )
    client = await client_for(database)
    try:
        await login(client)
        response = await client.get("/admin/api/overview")
        assert response.status == 200
        audit = (await response.json())["audits"][0]
        assert audit["status"] == "failed" and audit["status_label"] == "未通过"
        assert audit["scope_label"] == "历史完成总核对"
        display = audit["issue_details"][0]
        assert {key: display[key] for key in issue} == issue
        assert display["code_label"] == "未进入搬运队列的来源帖子"
        assert display["detail_label"] == "未找到的帖子编号：[140]"
        async with database.session() as session:
            stored = await session.scalar(select(RelayAuditRun))
            assert stored is not None and stored.issues == [issue]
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
        assert TOKEN not in body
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
        assert data["summary"] == {"pending": 2, "blocked": 0, "successful": 1, "filtered": 0}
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


async def test_web_rejects_stale_revision_without_overwriting_latest_settings(database):
    task = await create_task(database)
    client = await client_for(database)
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        base = f"/admin/api/management/tasks/{task.id}"
        original = (await (await client.get(base)).json())["task"]
        first = {
            **original,
            "history": {**original["history"], "mode": "fixed_interval", "fixed_delay_seconds": 30},
        }
        saved = await client.post(base + "/settings", json=first, headers=headers)
        assert saved.status == 200
        assert (await saved.json())["revision"] == original["revision"] + 1
        stale = {
            **original,
            "history": {**original["history"], "mode": "fixed_interval", "fixed_delay_seconds": 5},
        }
        rejected = await client.post(base + "/settings", json=stale, headers=headers)
        assert rejected.status == 409
        assert (await rejected.json())["code"] == "configuration_changed"
        current = (await (await client.get(base)).json())["task"]
        assert current["history"]["fixed_delay_seconds"] == 30
    finally:
        await client.close()


async def test_web_requires_revision_for_a_valid_settings_write(database):
    task = await create_task(database)
    client = await client_for(database)
    try:
        await login(client)
        headers = {"X-Relay-CSRF": await csrf_token(client)}
        base = f"/admin/api/management/tasks/{task.id}"
        original = (await (await client.get(base)).json())["task"]
        payload = {key: value for key, value in original.items() if key != "revision"}
        rejected = await client.post(base + "/settings", json=payload, headers=headers)
        assert rejected.status == 409
        assert (await (await client.get(base)).json())["task"] == original
    finally:
        await client.close()
