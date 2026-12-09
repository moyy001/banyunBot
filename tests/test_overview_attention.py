from datetime import UTC, datetime

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from test_admin_web import TOKEN, FakeReconciler, FakeSupervisor, login
from test_admin_web import database as database  # noqa: F401

from relay.admin_web import create_admin_app
from relay.delivery_timing import DeliveryTimings
from relay.domain import BatchPhase, BatchStatus, TaskStatus
from relay.models import RelayBatch, RelayTask


async def add_task(database, serial, *statuses):
    async with database.session() as session:
        task = RelayTask(
            source_chat_id=-1000 - serial,
            target_chat_id=-2000 - serial,
            source_title=f"source-{serial}",
            target_title=f"target-{serial}",
            start_message_id=1,
            normalized_start_message_id=1,
            status=TaskStatus.RUNNING,
        )
        session.add(task)
        await session.flush()
        for i, status in enumerate(statuses, 1):
            session.add(
                RelayBatch(
                    task_id=task.id,
                    source_chat_id=task.source_chat_id,
                    batch_key=f"message:{i}",
                    source_first_message_id=i,
                    source_last_message_id=i,
                    source_time=datetime.now(UTC),
                    member_message_ids=[i],
                    payload=[],
                    phase=BatchPhase.LIVE,
                    status=status,
                    operation_key=f"attention:{serial}:{i}",
                    error_detail="not exposed on overview attention",
                )
            )
        return task.id


async def test_front_page_prioritizes_ambiguity_and_limits_list(database):
    uncertain = await add_task(database, 1, BatchStatus.FAILED, BatchStatus.AMBIGUOUS)
    for i in range(2, 8):
        await add_task(database, i, BatchStatus.FAILED)
    await add_task(database, 8, BatchStatus.UNSUPPORTED)
    app = create_admin_app(database, FakeSupervisor(database), FakeReconciler(), token=TOKEN)
    async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
        path = "/admin/api/overview"
        assert (await client.get(path)).status == 401
        await login(client)
        data = await (await client.get(path)).json()
        rows = data["attention"]["items"]
        assert data["attention"]["limited"] is True
        assert len(rows) == len({row["task_id"] for row in rows}) == 5
        assert rows[0] == {
            "task_id": uncertain,
            "source": "source-1",
            "target": "target-1",
            "reason": "ambiguous",
        }
        assert [row["reason"] for row in rows[1:]] == ["failed"] * 4
        assert "not exposed" not in str(data["attention"])


async def test_only_current_explicit_rate_wait_appears_without_counting_it_as_failure(database):
    current = await add_task(database, 1, BatchStatus.SENDING)
    prior = await add_task(database, 2, BatchStatus.SENDING)
    paused = await add_task(database, 3, BatchStatus.SENDING)
    async with database.session() as session:
        (await session.get(RelayTask, paused)).paused = True
    timings = DeliveryTimings()
    with timings.measure(prior, 2, "telegram_wait"):
        pass
    supervisor = FakeSupervisor(database)
    supervisor.timings = timings
    app = create_admin_app(database, supervisor, FakeReconciler(), token=TOKEN)
    async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
        await login(client)
        with (
            timings.measure(current, 1, "telegram_wait"),
            timings.measure(paused, 3, "telegram_wait"),
        ):
            data = await (await client.get("/admin/api/overview")).json()
        assert data["summary"]["failed_batches"] == 0
        assert [(r["task_id"], r["reason"]) for r in data["attention"]["items"]] == [
            (current, "telegram_wait")
        ]
