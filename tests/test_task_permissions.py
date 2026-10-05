from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_bot_commands import Database

from relay.contracts import ChatAccess
from relay.domain import TaskStatus
from relay.models import Base, RelayTask
from relay.task_permissions import check_task_permissions


class Gateway:
    has_reader = True

    def __init__(self):
        self.calls = []
        self.states = {
            -101: ChatAccess(-101, "来源 A", True, False, False),
            -202: ChatAccess(-202, "接收 B", True, True, True),
            -303: ChatAccess(-303, "来源 C", True, False, False),
            -404: ChatAccess(-404, "接收 D", True, True, True),
        }

    async def inspect_chat_access(self, chat_id):
        self.calls.append(chat_id)
        state = self.states[chat_id]
        if isinstance(state, Exception):
            raise state
        return state


@pytest.fixture
async def environment(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'task_permissions.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    database = Database(async_sessionmaker(engine, expire_on_commit=False))
    ids = []
    async with database.session() as session:
        for source, target, label in [(-101, -202, "A"), (-303, -404, "C")]:
            task = RelayTask(
                source_chat_id=source,
                target_chat_id=target,
                source_title=f"来源 {label}",
                target_title=f"接收 {target}",
                start_message_id=1,
                normalized_start_message_id=1,
                paused=True,
                status=TaskStatus.PAUSED,
            )
            session.add(task)
            await session.flush()
            ids.append(task.id)
    yield SimpleNamespace(database=database, gateway=Gateway(), ids=ids)
    await engine.dispose()


async def test_permissions_use_real_channel_pair_and_do_not_change_task(environment):
    env = environment
    result = await check_task_permissions(env.database, env.gateway, env.ids[0])
    assert result == {
        "task_id": env.ids[0],
        "source": "来源 A",
        "target": "接收 -202",
        "source_readable": True,
        "target_can_send_messages": True,
        "target_can_send_media": True,
        "passed": True,
        "message": "权限检查通过：来源可读取，接收可发送文字和媒体",
    }
    assert env.gateway.calls == [-101, -202]
    async with env.database.session() as session:
        tasks = list(await session.scalars(select(RelayTask)))
        assert len(tasks) == 2 and all(
            task.paused and task.status == TaskStatus.PAUSED for task in tasks
        )


@pytest.mark.parametrize(
    "readable,messages,media,expected",
    [
        (False, True, True, "来源频道不可读取"),
        (True, False, True, "接收频道不能发送文字"),
        (True, True, False, "接收频道不能发送媒体"),
        (False, False, False, "来源频道不可读取"),
    ],
)
async def test_each_inspected_permission_has_accurate_chinese_result(
    environment, readable, messages, media, expected
):
    env = environment
    env.gateway.states[-101] = ChatAccess(-101, "source", readable, False, False)
    env.gateway.states[-202] = ChatAccess(-202, "target", True, messages, media)
    result = await check_task_permissions(env.database, env.gateway, env.ids[0])
    assert result["source_readable"] is readable
    assert result["target_can_send_messages"] is messages
    assert result["target_can_send_media"] is media
    assert result["passed"] is False and expected in result["message"]


async def test_independent_task_permissions_are_never_mixed_or_cached(environment):
    env = environment
    env.gateway.states[-202] = ChatAccess(-202, "target", True, False, False)
    first = await check_task_permissions(env.database, env.gateway, env.ids[0])
    second = await check_task_permissions(env.database, env.gateway, env.ids[1])
    assert not first["passed"] and second["passed"]
    assert env.gateway.calls == [-101, -202, -303, -404]
    env.gateway.states[-202] = ChatAccess(-202, "target", True, True, True)
    renewed = await check_task_permissions(env.database, env.gateway, env.ids[0])
    assert renewed["passed"]
    assert env.gateway.calls[-2:] == [-101, -202]


@pytest.mark.parametrize("task_id", [9999, 0, -1, True, "1"])
async def test_unknown_or_invalid_task_has_no_sdk_calls(environment, task_id):
    env = environment
    with pytest.raises(ValueError, match="任务不存在"):
        await check_task_permissions(env.database, env.gateway, task_id)
    assert env.gateway.calls == []


@pytest.mark.parametrize("gateway_missing", [True, False])
async def test_account_login_is_required_before_permission_requests(environment, gateway_missing):
    env = environment
    env.gateway.has_reader = False
    with pytest.raises(ValueError, match="先点击登录账号"):
        await check_task_permissions(
            env.database, None if gateway_missing else env.gateway, env.ids[0]
        )
    assert env.gateway.calls == []


@pytest.mark.parametrize("failed_peer", [-101, -202])
async def test_sdk_exception_is_fixed_chinese_without_private_error_or_cause(
    environment, failed_peer
):
    env = environment
    secret_marker = "private_account_secret_should_never_be_public"
    env.gateway.states[failed_peer] = RuntimeError(secret_marker)
    with pytest.raises(ValueError) as raised:
        await check_task_permissions(env.database, env.gateway, env.ids[0])
    assert str(raised.value) == "无法完成频道权限检查，请确认搬运账号已加入来源和接收频道，稍后重试"
    assert secret_marker not in str(raised.value)
    assert raised.value.__suppress_context__ is True
    assert raised.value.__cause__ is None
