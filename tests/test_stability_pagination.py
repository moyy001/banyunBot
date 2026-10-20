from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from test_admin_web import client_for, login
from test_admin_web import database as _database_fixture

from relay.domain import AuditScope, AuditStatus, BatchPhase, BatchStatus, TaskStatus
from relay.models import RelayAuditRun, RelayBatch, RelayTask

database = _database_fixture


async def seed(database, count=205):
    async with database.session() as session:
        tasks = [
            RelayTask(
                source_chat_id=-10000 - index,
                source_title=f"Source {index}",
                target_chat_id=-20000 - index,
                target_title=f"Target {index}",
                start_message_id=1,
                normalized_start_message_id=1,
                status=TaskStatus.RUNNING,
                paused=False,
            )
            for index in range(1, count + 1)
        ]
        session.add_all(tasks)
        await session.flush()
        return [task.id for task in tasks]


@pytest.mark.asyncio
async def test_more_than_200_tasks_are_reachable_without_loading_every_task(database):
    await seed(database)
    client = await client_for(database)
    try:
        assert (await client.get("/admin/api/tasks?offset=200&limit=20")).status == 401
        await login(client)
        overview = await (await client.get("/admin/api/overview")).json()
        assert overview["summary"]["tasks"] == 205
        assert len(overview["tasks"]) == 200
        first = await (await client.get("/admin/api/tasks?limit=20")).json()
        last = await (await client.get("/admin/api/tasks?offset=200&limit=20")).json()
        assert first["total"] == last["total"] == 205
        assert [item["id"] for item in first["items"]] == list(range(205, 185, -1))
        assert len(first["items"]) == 20 and first["has_more"] is True
        assert [item["id"] for item in last["items"]] == [5, 4, 3, 2, 1]
        assert last["offset"] == 200 and last["limit"] == 20
        assert last["has_more"] is False
        empty = await (await client.get("/admin/api/tasks?offset=1000")).json()
        assert empty["total"] == 205 and empty["items"] == [] and not empty["has_more"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_selected_task_is_pinned_even_when_not_in_page_or_search(database):
    await seed(database)
    client = await client_for(database)
    try:
        await login(client)
        result = await (await client.get("/admin/api/tasks?limit=20&selected_id=1")).json()
        assert len(result["items"]) == 20 and result["selected"]["id"] == 1
        result = await (await client.get("/admin/api/tasks?q=no-match&selected_id=1")).json()
        assert result["total"] == 0 and result["items"] == []
        assert result["selected"]["id"] == 1
        result = await (await client.get("/admin/api/tasks?selected_id=99999")).json()
        assert result["selected"] is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_task_search_is_server_side_case_insensitive_literal_and_id_exact(database):
    await seed(database, 5)
    async with database.session() as session:
        task = await session.get(RelayTask, 1)
        task.source_title = "Literal 100%_match"
        task.target_title = "A接收B"
    client = await client_for(database)
    try:
        await login(client)
        for query in ("100%_", "literal", "接收", "1"):
            result = await (await client.get("/admin/api/tasks", params={"q": query})).json()
            assert [item["id"] for item in result["items"]] == [1]
        missing = await (await client.get("/admin/api/tasks", params={"q": "Source%"})).json()
        assert missing["items"] == []
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_filter_matches_effective_frontend_status_and_keeps_bindings_independent(database):
    await seed(database, 5)
    async with database.session() as session:
        tasks = [await session.get(RelayTask, index) for index in range(1, 6)]
        tasks[0].paused = True
        tasks[1].paused = True
        tasks[1].status = TaskStatus.ERROR
        tasks[2].paused = True
        tasks[2].status = TaskStatus.COMPLETED
        tasks[3].status = TaskStatus.BACKFILLING
    client = await client_for(database)
    try:
        await login(client)
        for status, ids in {
            "paused": [1],
            "error": [2],
            "completed": [3],
            "backfilling": [4],
            "running": [5],
        }.items():
            result = await (await client.get("/admin/api/tasks", params={"status": status})).json()
            assert [item["id"] for item in result["items"]] == ids
            item = result["items"][0]
            assert item["source"] == f"Source {ids[0]}"
            assert item["target"] == f"Target {ids[0]}"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_page_aggregates_and_latest_audits_include_only_selected_tasks(database):
    await seed(database, 30)
    now = datetime.now(UTC)
    async with database.session() as session:
        for task_id in (1, 29, 30):
            for index, status in enumerate(
                (BatchStatus.SUCCESS, BatchStatus.QUEUED, BatchStatus.AMBIGUOUS), 1
            ):
                session.add(
                    RelayBatch(
                        task_id=task_id,
                        source_chat_id=-10000 - task_id,
                        batch_key=f"message:{index}",
                        source_first_message_id=index,
                        source_last_message_id=index,
                        source_time=now,
                        member_message_ids=[index],
                        payload=[],
                        phase=BatchPhase.LIVE,
                        status=status,
                        operation_key=f"page:{task_id}:{index}",
                    )
                )
            for index, status in enumerate((AuditStatus.PASSED, AuditStatus.FAILED)):
                session.add(
                    RelayAuditRun(
                        task_id=task_id,
                        scope=AuditScope.FINAL,
                        checked_batches=3,
                        checked_messages=3,
                        metrics={},
                        completed_at=now,
                        status=status,
                        issues=[] if index == 0 else [{"code": "TEST"}],
                        created_at=now + timedelta(seconds=index),
                    )
                )
    statements = []
    engine = database.factory.kw["bind"]

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        statements.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    client = await client_for(database)
    try:
        await login(client)
        result = await (await client.get("/admin/api/tasks?limit=2&selected_id=1")).json()
        assert len(result["items"]) == 2
        for item in result["items"] + [result["selected"]]:
            assert item["batches"] == {"total": 3, "success": 1, "pending": 1, "failed": 1}
            assert item["audit"]["status"] == "failed" and item["audit"]["issues"] == 1
        main_select = next(
            sql for sql, _ in statements if "FROM relay_tasks" in sql and "ORDER BY" in sql
        )
        assert "LIMIT" in main_select and "OFFSET" in main_select
        batch_select = next(
            (sql, params) for sql, params in statements if "FROM relay_batches" in sql
        )
        assert set(batch_select[1]) == {1, 29, 30}
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "offset=-1",
        "offset=10000001",
        "offset=no",
        "limit=0",
        "limit=101",
        "limit=1.5",
        "selected_id=-1",
        "selected_id=no",
        "selected_id=9223372036854775808",
        "status=unknown",
        "q=" + "x" * 129,
    ],
)
async def test_task_page_rejects_invalid_or_unbounded_query(database, query):
    client = await client_for(database)
    try:
        await login(client)
        response = await client.get("/admin/api/tasks?" + query)
        assert response.status == 400
        result = await response.json()
        assert result["code"] == "invalid_task_page"
    finally:
        await client.close()
