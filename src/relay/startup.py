from __future__ import annotations

from dataclasses import dataclass

import structlog
from sqlalchemy import select, text, update

from relay.config import Settings
from relay.contracts import TelegramGateway
from relay.db import Database
from relay.domain import TaskStatus
from relay.models import RelayTask
from relay.security import redact_secret
from relay.task_permissions import inspect_task_route

log = structlog.get_logger()


@dataclass(slots=True, frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str


class StartupCheckError(RuntimeError):
    pass


class StartupChecker:
    def __init__(self, settings: Settings, database: Database, gateway: TelegramGateway) -> None:
        self.settings = settings
        self.database = database
        self.gateway = gateway

    async def run(self) -> list[CheckResult]:
        results: list[CheckResult] = []
        if not self.settings.admin_user_ids:
            raise StartupCheckError("ADMIN_USER_IDS 为空")
        results.append(
            CheckResult("admin_whitelist", True, f"{len(self.settings.admin_user_ids)} admin(s)")
        )

        self.settings.temp_dir.mkdir(parents=True, exist_ok=True)
        self.settings.backup_dir.mkdir(parents=True, exist_ok=True)
        self.settings.logo_template_dir.mkdir(parents=True, exist_ok=True)
        results.append(CheckResult("directories", True, "temp/backup ready"))

        async with self.database.session() as session:
            await session.execute(text("SELECT 1"))
            all_tasks = list(await session.scalars(select(RelayTask).order_by(RelayTask.id)))
            self._validate_mapping_graph(all_tasks)
            tasks = [
                task
                for task in all_tasks
                if not task.paused
                and task.status
                in (TaskStatus.BACKFILLING, TaskStatus.CATCHING_UP, TaskStatus.RUNNING)
            ]
        results.append(CheckResult("database", True, "connected and schema readable"))

        await self.gateway.connect()
        results.append(CheckResult("mtproto_session", True, redact_secret("configured")))
        premium = await self.gateway.account_is_premium()
        results.append(
            CheckResult(
                "telegram_premium",
                premium,
                "active; premium custom emoji enabled"
                if premium
                else "inactive; only free custom emoji can be guaranteed",
            )
        )

        permission_failures: list[str] = []
        for task in tasks:
            failure: str | None = None
            try:
                source, target = await inspect_task_route(
                    self.gateway, task.source_chat_id, task.target_chat_id, task_id=task.id
                )
                if not source.readable:
                    failure = "source_unreadable"
                elif not target.can_send_messages or not target.can_send_media:
                    failure = "target_not_writable"
            except Exception as exc:
                failure = type(exc).__name__
            if failure is not None:
                permission_failures.append(f"task={task.id}:{failure}")
                async with self.database.session() as session:
                    await session.execute(
                        update(RelayTask)
                        .where(RelayTask.id == task.id)
                        .values(status=TaskStatus.ERROR)
                    )
        if permission_failures:
            results.append(CheckResult("task_permissions", False, ", ".join(permission_failures)))
        else:
            results.append(CheckResult("task_permissions", True, f"validated {len(tasks)} task(s)"))

        for result in results:
            await log.ainfo("startup_check", name=result.name, ok=result.ok, detail=result.detail)
        return results

    @staticmethod
    def _validate_mapping_graph(tasks: list[RelayTask]) -> None:
        graph: dict[int, set[int]] = {}
        for task in tasks:
            graph.setdefault(task.source_chat_id, set()).add(task.target_chat_id)

        visiting: set[int] = set()
        visited: set[int] = set()

        def visit(node: int) -> None:
            if node in visiting:
                raise StartupCheckError(f"映射图存在循环，涉及频道 {node}")
            if node in visited:
                return
            visiting.add(node)
            for target in graph.get(node, ()):
                visit(target)
            visiting.remove(node)
            visited.add(node)

        for source in graph:
            visit(source)
