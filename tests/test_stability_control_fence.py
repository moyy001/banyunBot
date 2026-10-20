from __future__ import annotations

import asyncio

import pytest
from test_stability_runtime import add_task
from test_stability_runtime import database as _database_fixture

from relay.domain import HistoryPacingMode, RelayMode, TaskStatus
from relay.locks import LockRegistry
from relay.models import RelayTask
from relay.pacing import HistoryPacing
from relay.supervisor import RelaySupervisor, TaskRuntime
from relay.task_configuration import ConfigurationConflict, apply_task_configuration

database = _database_fixture


class BoundaryGateway:
    has_reader = True

    def __init__(self, *, fail=False):
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.fail = fail

    async def latest_message_id(self, _chat_id):
        self.entered.set()
        await self.release.wait()
        if self.fail:
            raise TimeoutError("synthetic boundary timeout")
        return 100

    async def expand_album_boundary(self, _chat_id, number):
        return number, number


class NoSenderSupervisor(RelaySupervisor):
    def __init__(self, database, gateway):
        super().__init__(database, gateway, None, None, LockRegistry(), max_task_concurrency=1)
        self.activations = []

    def _activate_runtime(self, runtime):
        self.activations.append(runtime.task.id)
        self.runtimes[runtime.task.id] = runtime


@pytest.mark.parametrize("action", ["pause", "resume"])
@pytest.mark.parametrize("boundary_failure", [False, True])
async def test_later_control_intent_fences_pending_mode_save(database, action, boundary_failure):
    task = await add_task(database)
    gateway = BoundaryGateway(fail=boundary_failure)
    supervisor = NoSenderSupervisor(database, gateway)
    job = asyncio.create_task(
        apply_task_configuration(
            database,
            gateway,
            supervisor,
            task.id,
            mode=RelayMode.LIVE_ONLY,
            history=HistoryPacing(HistoryPacingMode.FIXED_INTERVAL, fixed_delay_seconds=37),
            expected_revision=1,
        )
    )
    try:
        await asyncio.wait_for(gateway.entered.wait(), 2)
        if action == "pause":
            await supervisor.pause_task(task.id)
        else:
            await supervisor.resume_task(task.id)
        gateway.release.set()
        with pytest.raises(ConfigurationConflict):
            await asyncio.wait_for(job, 2)
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.version == 2
            assert stored.relay_mode is RelayMode.HISTORY_AND_LIVE
            assert stored.history_fixed_delay_seconds == 5
            assert stored.paused == (action == "pause")
        assert supervisor.activations == ([] if action == "pause" else [task.id])
        assert (task.id in supervisor.runtimes) == (action == "resume")
    finally:
        gateway.release.set()
        if not job.done():
            job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await supervisor.stop()


async def test_internal_mode_pause_does_not_invalidate_its_own_save(database):
    task = await add_task(database)
    gateway = BoundaryGateway()
    gateway.release.set()
    supervisor = NoSenderSupervisor(database, gateway)
    try:
        result = await apply_task_configuration(
            database, gateway, supervisor, task.id, mode=RelayMode.LIVE_ONLY, expected_revision=1
        )
        assert result["revision"] == 2 and not result["paused"]
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.version == 2 and not stored.paused
            assert stored.relay_mode is RelayMode.LIVE_ONLY
        assert supervisor.activations == [task.id]
    finally:
        await supervisor.stop()


@pytest.mark.parametrize("action", ["pause", "resume"])
async def test_explicit_control_invalidates_stale_form_even_when_already_in_state(database, action):
    task = await add_task(database)
    if action == "pause":
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            stored.paused, stored.status = True, TaskStatus.PAUSED
    supervisor = NoSenderSupervisor(database, BoundaryGateway())
    try:
        if action == "pause":
            await supervisor.pause_task(task.id)
        else:
            await supervisor.resume_task(task.id)
        with pytest.raises(ConfigurationConflict):
            await apply_task_configuration(
                database,
                None,
                supervisor,
                task.id,
                history=HistoryPacing(HistoryPacingMode.FIXED_INTERVAL, fixed_delay_seconds=37),
                expected_revision=1,
            )
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.version == 2 and stored.history_fixed_delay_seconds == 5
    finally:
        await supervisor.stop()


async def test_pause_during_runtime_read_prevents_stale_activation(database):
    task = await add_task(database)
    entered, release = asyncio.Event(), asyncio.Event()

    class DelayedLoad(NoSenderSupervisor):
        async def _load_runtimes(self, task_id=None):
            rows = await super()._load_runtimes(task_id)
            entered.set()
            await release.wait()
            return rows

    supervisor = DelayedLoad(database, BoundaryGateway())
    job = asyncio.create_task(supervisor.activate_task(task.id))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await supervisor.pause_task(task.id)
        release.set()
        await asyncio.wait_for(job, 2)
        assert not supervisor.activations and task.id not in supervisor.runtimes
        async with database.session() as session:
            assert (await session.get(RelayTask, task.id)).paused
    finally:
        release.set()
        await asyncio.gather(job, return_exceptions=True)
        await supervisor.stop()


@pytest.mark.parametrize("explicit", [False, True])
async def test_old_pause_join_cannot_undo_later_resume(database, explicit):
    task = await add_task(database)
    supervisor = NoSenderSupervisor(database, BoundaryGateway())
    entered, release = asyncio.Event(), asyncio.Event()

    async def old_send():
        entered.set()
        await release.wait()

    runtime = TaskRuntime(task, [], {})
    runtime.worker = asyncio.create_task(old_send())
    supervisor.runtimes[task.id] = runtime
    await entered.wait()
    pause = asyncio.create_task(supervisor.pause_task(task.id, invalidate_configuration=explicit))
    try:
        # The pause has synchronously removed the old runtime before waiting for it.
        await asyncio.wait_for(runtime.stop_event.wait(), 2)
        assert task.id not in supervisor.runtimes
        await supervisor.resume_task(task.id)
        release.set()
        await asyncio.wait_for(pause, 2)
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert not stored.paused and stored.version == 2
        assert task.id in supervisor.runtimes and supervisor.activations == [task.id]
    finally:
        release.set()
        await asyncio.gather(pause, return_exceptions=True)
        await supervisor.stop()


async def test_reload_failure_cannot_pause_newer_successful_resume(database):
    task = await add_task(database)

    class LateFailure(NoSenderSupervisor):
        fail_once = True

        async def activate_task(self, task_id):
            if self.fail_once:
                self.fail_once = False
                await self.resume_task(task_id)
                raise RuntimeError("older reload failed after a newer resume")
            await super().activate_task(task_id)

    supervisor = LateFailure(database, BoundaryGateway())
    try:
        result = await apply_task_configuration(
            database,
            None,
            supervisor,
            task.id,
            history=HistoryPacing(HistoryPacingMode.FIXED_INTERVAL, fixed_delay_seconds=37),
            expected_revision=1,
        )
        assert result["applied"] and result["superseded"] and not result["paused"]
        assert not result["reload_pending"]
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.version == 3 and not stored.paused
            assert stored.history_fixed_delay_seconds == 37
        assert task.id in supervisor.runtimes
    finally:
        await supervisor.stop()


async def test_explicit_resume_of_healthy_running_task_fences_without_worker_rebuild(database):
    task = await add_task(database)
    supervisor = NoSenderSupervisor(database, BoundaryGateway())
    runtime = TaskRuntime(task, [], {})
    runtime.worker = asyncio.create_task(asyncio.Event().wait())
    supervisor.runtimes[task.id] = runtime
    try:
        await supervisor.resume_task(task.id)
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.version == 2 and not stored.paused
            assert stored.status is TaskStatus.RUNNING
        assert supervisor.runtimes[task.id] is runtime
        assert not runtime.worker.done() and not supervisor.activations
        assert supervisor.control_generation(task.id) == 1
    finally:
        await supervisor.stop()


@pytest.mark.parametrize("action", ["pause", "resume"])
async def test_startup_read_cannot_override_later_explicit_control(database, action):
    task = await add_task(database)
    entered, release = asyncio.Event(), asyncio.Event()

    class StartupGateway(BoundaryGateway):
        def install_live_handler(self, _handler):
            pass

    class DelayedStartup(NoSenderSupervisor):
        async def _reconcile_notifications(self):
            pass

        async def _restore_history_finalizations(self):
            pass

        async def _load_runtimes(self, task_id=None):
            rows = await super()._load_runtimes(task_id)
            if task_id is None:
                entered.set()
                await release.wait()
            return rows

    supervisor = DelayedStartup(database, StartupGateway())
    startup = asyncio.create_task(supervisor.start())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if action == "pause":
            await supervisor.pause_task(task.id)
        else:
            await supervisor.resume_task(task.id)
        release.set()
        await asyncio.wait_for(startup, 2)
        async with database.session() as session:
            stored = await session.get(RelayTask, task.id)
            assert stored.version == 2 and stored.paused == (action == "pause")
        assert supervisor.activations == ([] if action == "pause" else [task.id])
        assert (task.id in supervisor.runtimes) == (action == "resume")
    finally:
        release.set()
        await asyncio.gather(startup, return_exceptions=True)
        await supervisor.stop()


async def test_concurrent_same_generation_activations_leave_one_managed_worker(database):
    task = await add_task(database)
    entered, release, second_requested = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class SerialActivation(NoSenderSupervisor):
        def __init__(self, database, gateway):
            super().__init__(database, gateway)
            self.requests = 0
            self.loads = 0
            self.installed = []

        async def activate_task(self, task_id):
            self.requests += 1
            if self.requests == 2:
                second_requested.set()
            await super().activate_task(task_id)

        async def _load_runtimes(self, task_id=None):
            rows = await super()._load_runtimes(task_id)
            self.loads += 1
            if self.loads == 1:
                entered.set()
                await release.wait()
            return rows

        def _activate_runtime(self, runtime):
            super()._activate_runtime(runtime)
            self.installed.append(runtime)
            self.by_source.setdefault(runtime.task.source_chat_id, []).append(runtime)
            runtime.worker = asyncio.create_task(runtime.stop_event.wait())

    supervisor = SerialActivation(database, BoundaryGateway())
    first = asyncio.create_task(supervisor.activate_task(task.id))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(supervisor.activate_task(task.id))
        await asyncio.wait_for(second_requested.wait(), 2)
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        assert supervisor.control_generation(task.id) == 0
        assert supervisor.loads == 2 and len(supervisor.installed) == 2
        retired, current = supervisor.installed
        assert retired.stop_requested and retired.worker.done()
        assert not current.stop_requested and not current.worker.done()
        assert supervisor.runtimes == {task.id: current}
        assert supervisor.by_source == {task.source_chat_id: [current]}
    finally:
        release.set()
        await asyncio.gather(
            first, *([second] if second is not None else []), return_exceptions=True
        )
        await supervisor.stop()
