from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text

from relay.config import Settings
from relay.content_policy import apply_content_policy, load_content_settings, parse_entities
from relay.domain import BatchStatus, MessageBatch, RuleKind, SourceMessage, TaskStatus, TextEntity
from relay.models import RelayBatch, RelayTask, TextRule
from relay.rules import (
    InvalidRule,
    ReplacementRule,
    custom_emoji_signature,
    validate_rule,
)
from relay.runtime_health import read_health
from relay.snapshot_storage import inspect_usage

PENDING = (BatchStatus.QUEUED, BatchStatus.SENDING)
BLOCKING = (BatchStatus.FAILED, BatchStatus.AMBIGUOUS, BatchStatus.UNSUPPORTED)
ACTIVE = (TaskStatus.BACKFILLING, TaskStatus.CATCHING_UP, TaskStatus.RUNNING)


class PreviewNotFound(LookupError):
    """An expected missing preview task or source message."""


def utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def iso(value: datetime | None) -> str | None:
    normalized = utc(value)
    return normalized.isoformat() if normalized else None


def page_args(query: Mapping[str, str]) -> tuple[int, int]:
    try:
        offset = int(query.get("offset", "0"))
        limit = int(query.get("limit", "20"))
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid_pagination") from exc
    if not 0 <= offset <= 1_000_000 or not 1 <= limit <= 50:
        raise ValueError("invalid_pagination")
    return offset, limit


def task_health(
    task: RelayTask,
    head: Mapping[str, Any] | None,
    *,
    loaded: bool,
    now: datetime,
    stale_seconds: int = 300,
) -> dict[str, object]:
    state, label, wait = "idle", "无待发消息", 0
    if task.status == TaskStatus.ERROR:
        state, label = (
            "blocked",
            "任务异常已暂停，请查看运行日志" if task.paused else "任务异常，请查看运行日志",
        )
    elif task.paused or task.status == TaskStatus.PAUSED:
        state, label = "paused", "已暂停"
    elif task.blocked_batch_id is not None:
        state, label = "blocked", "任务异常，请查看失败批次"
    elif head and head["status"] in BLOCKING:
        state, label = "blocked", "失败批次阻塞"
    elif task.status == TaskStatus.COMPLETED:
        state, label = ("inconsistent", "已完成但仍有待发批次") if head else ("completed", "已完成")
    elif task.status not in ACTIVE:
        state, label = "initializing", "创建或停止中"
    elif not loaded:
        state, label = "unloaded", "调度器未加载，请检查主账号与启动状态"
    elif head:
        due = utc(head.get("due_at"))
        started = utc(head.get("sending_started_at"))
        if head.get("error_code") == "IMAGE_PROCESSING":
            state, label = "image_processing", "正在识别和编辑图片"
        elif head["status"] == BatchStatus.SENDING:
            stale = started is not None and (now - started).total_seconds() > stale_seconds
            state, label = (
                ("suspected_stalled", "发送时间过长，请检查") if stale else ("sending", "正在发送")
            )
        elif due and due > now:
            state, label, wait = (
                "scheduled",
                "正常定时等待",
                max(1, int((due - now).total_seconds())),
            )
        else:
            reference = max(
                (
                    value
                    for value in (
                        due or utc(head.get("created_at")),
                        utc(task.last_delivery_succeeded_at),
                    )
                    if value
                ),
                default=now,
            )
            stale = (now - reference).total_seconds() > stale_seconds
            state, label = (
                ("suspected_stalled", "待发批次长时间无进展，请检查")
                if stale
                else ("queued", "等待调度")
            )
    return {"state": state, "label": label, "wait_seconds": wait}


def storage_status(path: Path) -> dict[str, object]:
    existing = path
    while not existing.exists() and existing.parent != existing:
        existing = existing.parent
    try:
        disk = shutil.disk_usage(existing)
        low = disk.free < max(1024**3, int(disk.total * 0.05))
        return {
            "path": str(path),
            "exists": path.exists(),
            "free_bytes": disk.free,
            "total_bytes": disk.total,
            "status": "low" if low else "ok",
            "writable": os.access(existing, os.W_OK),
        }
    except OSError:
        return {"path": str(path), "status": "unknown", "writable": False}


async def health_payload(
    database: Any, supervisor: Any, settings: Settings | None, gateway: Any, offset: int, limit: int
) -> dict[str, object]:
    now = datetime.now(UTC)
    async with database.session() as session:
        counts = {
            str(status): int(count)
            for status, count in (
                await session.execute(
                    select(RelayBatch.status, func.count()).group_by(RelayBatch.status)
                )
            ).all()
        }
        total = int(await session.scalar(select(func.count()).select_from(RelayTask)) or 0)
        tasks = list(
            await session.scalars(
                select(RelayTask).order_by(RelayTask.id.desc()).offset(offset).limit(limit)
            )
        )
        ids = [task.id for task in tasks]
        ranked = (
            select(
                RelayBatch.task_id,
                RelayBatch.status,
                RelayBatch.due_at,
                RelayBatch.created_at,
                RelayBatch.sending_started_at,
                RelayBatch.error_code,
                func.row_number()
                .over(
                    partition_by=RelayBatch.task_id,
                    order_by=(RelayBatch.source_first_message_id, RelayBatch.id),
                )
                .label("position"),
            )
            .where(RelayBatch.task_id.in_(ids), RelayBatch.status.in_((*PENDING, *BLOCKING)))
            .subquery()
        )
        heads = {
            row["task_id"]: row
            for row in (
                await session.execute(select(ranked).where(ranked.c.position == 1))
            ).mappings()
        }
        rows = (
            await session.execute(
                select(RelayBatch.task_id, RelayBatch.status, func.count())
                .where(RelayBatch.task_id.in_(ids))
                .group_by(RelayBatch.task_id, RelayBatch.status)
            )
        ).all()
        filtered_total = int(
            await session.scalar(
                select(func.count())
                .select_from(RelayBatch)
                .where(
                    RelayBatch.status == BatchStatus.SKIPPED, RelayBatch.filter_reason.is_not(None)
                )
            )
            or 0
        )
        filtered_tasks = dict(
            (
                await session.execute(
                    select(RelayBatch.task_id, func.count())
                    .where(
                        RelayBatch.task_id.in_(ids),
                        RelayBatch.status == BatchStatus.SKIPPED,
                        RelayBatch.filter_reason.is_not(None),
                    )
                    .group_by(RelayBatch.task_id)
                )
            ).all()
        )
    task_counts: dict[int, dict[str, int]] = {}
    for task_id, status, count in rows:
        task_counts.setdefault(task_id, {})[str(status)] = int(count)
    storage: list[dict[str, object]] = []
    resources: dict[str, object] | None = None
    heartbeat: dict[str, object] = {"status": "unknown"}
    if settings:
        usage = await asyncio.to_thread(inspect_usage, settings.media_snapshot_dir)
        resources = {
            "scope": "managed_task_snapshots_and_derived_images",
            "usage": usage,
            "limits": {
                "max_total_bytes": settings.max_total_snapshot_bytes,
                "max_task_bytes": settings.max_task_snapshot_bytes,
                "max_media_bytes": settings.max_media_bytes,
                "min_free_disk_bytes": settings.snapshot_min_free_bytes,
                "download_concurrency": settings.snapshot_download_concurrency,
            },
            "shared_image_cache_in_total": False,
            "shared_image_cache_disk_reserve_protected": True,
        }
        storage = list(
            await asyncio.gather(
                *(
                    asyncio.to_thread(storage_status, path)
                    for path in (
                        settings.temp_dir,
                        settings.media_snapshot_dir,
                        settings.backup_dir,
                        settings.account_store_path.parent,
                    )
                )
            )
        )
        try:
            age = max(0, now.timestamp() - settings.health_file.stat().st_mtime)
            heartbeat = {
                "status": "fresh" if age <= settings.maintenance_interval_seconds * 3 else "stale",
                "age_seconds": int(age),
            }
        except OSError:
            heartbeat = {"status": "missing"}
        process = read_health(
            settings.health_file, max(90, settings.maintenance_interval_seconds * 3), now=now
        )
        if process.get("state") != "legacy":
            heartbeat.update(
                {
                    "status": "fresh" if process["live"] else "unhealthy",
                    "live": process["live"],
                    "ready": process["ready"],
                    "process_state": process.get("state"),
                    "components": process.get("components", {}),
                    "version": process.get("version"),
                }
            )
            if process["live"] and process.get("state") == "degraded":
                checks = process.get("readiness_checks", {})
                heartbeat["status"] = (
                    "reader_unavailable"
                    if isinstance(checks, dict) and checks.get("reader") is False
                    else "degraded"
                )
        if gateway is not None and getattr(gateway, "has_reader", None) is False:
            if process.get("live") or process.get("state") == "heartbeat_missing_or_invalid":
                heartbeat["status"] = "waiting_account"
    return {
        "ok": True,
        "generated_at": now.isoformat(),
        "offset": offset,
        "limit": limit,
        "total_tasks": total,
        "has_more": offset + limit < total,
        "summary": {
            "pending": sum(counts.get(str(status), 0) for status in PENDING),
            "blocked": sum(counts.get(str(status), 0) for status in BLOCKING),
            "successful": counts.get(str(BatchStatus.SUCCESS), 0),
            "filtered": filtered_total,
        },
        "heartbeat": heartbeat,
        "storage": storage,
        "resources": resources,
        "tasks": [
            {
                "id": task.id,
                "source": task.source_title,
                "target": task.target_title,
                "pending": sum(
                    task_counts.get(task.id, {}).get(str(status), 0) for status in PENDING
                ),
                "blocked": sum(
                    task_counts.get(task.id, {}).get(str(status), 0) for status in BLOCKING
                ),
                "filtered": filtered_tasks.get(task.id, 0),
                "last_success_at": iso(task.last_delivery_succeeded_at),
                "oldest_pending_at": iso(heads[task.id]["created_at"])
                if task.id in heads
                else None,
                **task_health(
                    task,
                    heads.get(task.id),
                    loaded=(
                        task.id in supervisor.runtimes
                        and (
                            getattr(supervisor.runtimes[task.id], "worker", None) is None
                            or not supervisor.runtimes[task.id].worker.done()
                        )
                    ),
                    now=now,
                    stale_seconds=settings.stale_processing_minutes * 60 if settings else 300,
                ),
                "worker_state": getattr(
                    supervisor.runtimes.get(task.id), "worker_state", "not_loaded"
                ),
                "worker_error": getattr(supervisor.runtimes.get(task.id), "worker_error", None),
                "worker_restarts": getattr(supervisor.runtimes.get(task.id), "worker_restarts", 0),
            }
            for task in tasks
        ],
    }


async def setup_payload(
    database: Any,
    gateway: Any,
    account_login: Any,
    settings: Settings | None,
    bot_probe: Callable[[], Awaitable[object]] | None,
    offset: int,
    limit: int,
    *,
    force: bool = False,
) -> dict[str, object]:
    checks: list[dict[str, object]] = []

    def check(key: str, label: str, status: str, detail: str) -> None:
        checks.append({"key": key, "label": label, "status": status, "detail": detail})

    try:
        async with database.session() as session:
            await session.execute(text("SELECT 1"))
            total = int(await session.scalar(select(func.count()).select_from(RelayTask)) or 0)
            tasks = list(
                await session.scalars(
                    select(RelayTask).order_by(RelayTask.id.desc()).offset(offset).limit(limit)
                )
            )
        check("database", "数据库与任务表", "passed", "连接和查询正常")
    except Exception:
        check("database", "数据库与任务表", "failed", "查询失败，请查看服务器日志")
        return {
            "ok": True,
            "checks": checks,
            "tasks": [],
            "accounts": [],
            "total_tasks": 0,
            "has_more": False,
            "offset": offset,
            "limit": limit,
        }
    if settings:
        try:
            admins_ok = bool(settings.admin_user_ids) and all(
                value > 0 for value in settings.admin_user_ids
            )
        except ValueError:
            admins_ok = False
        check(
            "admins",
            "管理员数字 ID",
            "passed" if admins_ok else "failed",
            "已配置" if admins_ok else "请在部署配置中填写正确的管理员数字 ID",
        )
        fields = (
            settings.telegram_api_id > 0,
            bool(settings.telegram_api_hash.get_secret_value()),
            bool(settings.telegram_user_session.get_secret_value()),
        )
        check(
            "credentials",
            "环境变量主账号",
            "passed" if all(fields) else "warning" if not any(fields) else "failed",
            "已完整配置"
            if all(fields)
            else "留空时请在账号中心登录"
            if not any(fields)
            else "API ID、API Hash、Session 必须全部填写或全部留空",
        )
    else:
        check("settings", "部署配置", "unknown", "当前未注入配置，请检查安装器生成的 .env")
    if bot_probe:
        try:
            await asyncio.wait_for(bot_probe(), timeout=5)
            check("bot", "管理 Bot 身份验证", "passed", "Bot API 验证成功")
        except Exception:
            check(
                "bot", "管理 Bot 身份验证", "failed", "身份验证或网络连接失败，请核对 Token 与网络"
            )
    else:
        check("bot", "管理 Bot 身份验证", "unknown", "未执行远程身份验证")
    accounts: list[dict[str, object]] = []
    if account_login:
        try:
            raw = await asyncio.wait_for(account_login.pool.public_accounts(), timeout=10)
            keys = ("id", "label", "connected", "enabled", "reader", "premium", "frozen", "status")
            accounts = [{key: item.get(key) for key in keys} for item in raw]
            ready = any(
                item.get("reader") is True
                and item.get("connected") is True
                and item.get("enabled") is not False
                and item.get("frozen") is not True
                for item in accounts
            )
            check(
                "reader",
                "来源监听主账号",
                "passed" if ready else "failed",
                "主账号在线" if ready else "请在账号中心登录或修复监听主账号",
            )
        except Exception:
            check("reader", "来源监听主账号", "unknown", "账号状态检测超时或失败")
    else:
        check("reader", "来源监听主账号", "unknown", "账号中心未连接")
    semaphore = asyncio.Semaphore(3)

    async def inspect(task: RelayTask) -> dict[str, object]:
        result: dict[str, object] = {
            "id": task.id,
            "source": task.source_title,
            "target": task.target_title,
            "status": "unknown",
            "premium_status": "unknown",
        }
        if not gateway or not account_login:
            result["detail"] = "请先登录搬运账号"
            return result
        async with semaphore:
            try:
                source, assignment = await asyncio.wait_for(
                    asyncio.gather(
                        gateway.inspect_chat_access(task.source_chat_id),
                        account_login.pool.route_assignment(
                            task.source_chat_id, task.target_chat_id, task_id=task.id, force=force
                        ),
                    ),
                    timeout=8,
                )
                eligible = [item for item in assignment.accounts if item.get("eligible") is True]
                premium = sum(item.get("premium") is True for item in eligible)
                result.update(
                    {
                        "reader_readable": source.readable,
                        "eligible_accounts": len(eligible),
                        "premium_accounts": premium,
                        "status": "passed" if source.readable and eligible else "failed",
                        "premium_status": "passed" if premium else "warning",
                        "detail": "普通消息权限就绪"
                        if source.readable and eligible
                        else "监听主号来源不可读或没有合格发送账号",
                        "checked_at": assignment.checked_at,
                    }
                )
            except Exception:
                result["detail"] = "权限检测超时或失败，请重新检测"
        return result

    results = list(await asyncio.gather(*(inspect(task) for task in tasks)))
    return {
        "ok": True,
        "generated_at": datetime.now(UTC).isoformat(),
        "checks": checks,
        "accounts": accounts,
        "tasks": results,
        "total_tasks": total,
        "has_more": offset + limit < total,
        "offset": offset,
        "limit": limit,
        "permission_cache_seconds": settings.account_assignment_ttl_seconds if settings else 300,
    }


def candidate_rules(value: object) -> list[ReplacementRule]:
    if not isinstance(value, list) or len(value) > 20:
        raise InvalidRule("preview requires at most 20 candidate rules")
    result: list[ReplacementRule] = []
    for item in value:
        if not isinstance(item, dict):
            raise InvalidRule("invalid candidate rule")
        if not isinstance(item.get("pattern"), str) or not isinstance(
            item.get("replacement", ""), str
        ):
            raise InvalidRule("pattern and replacement must be strings")
        if (
            type(item.get("ignore_case", True)) is not bool
            or type(item.get("enabled", True)) is not bool
        ):
            raise InvalidRule("rule switches must be booleans")
        priority = item.get("priority", len(result))
        if type(priority) is not int or not 0 <= priority <= 1000:
            raise InvalidRule("invalid rule priority")
        try:
            kind = RuleKind(item.get("kind", "plain"))
        except (ValueError, TypeError) as exc:
            raise InvalidRule("invalid rule kind") from exc
        rule = ReplacementRule(
            kind,
            item["pattern"],
            item.get("replacement", ""),
            item.get("ignore_case", True),
            priority,
            item.get("enabled", True),
        )
        validate_rule(rule)
        result.append(rule)
    return result


async def preview_payload(database: Any, gateway: Any, body: object) -> dict[str, object]:
    if not isinstance(body, dict) or type(body.get("task_id")) is not int or body["task_id"] <= 0:
        raise ValueError("invalid_task_id")
    async with database.session() as session:
        task = await session.get(RelayTask, body["task_id"])
        if task is None:
            raise PreviewNotFound("task_not_found")
        content_settings = await load_content_settings(session, task.id)
        stored = list(
            await session.scalars(
                select(TextRule)
                .where(TextRule.task_id == task.id, TextRule.enabled.is_(True))
                .order_by(TextRule.priority)
                .limit(21)
            )
        )
    rules = (
        candidate_rules(body["rules"])
        if "rules" in body
        else [
            ReplacementRule(
                item.kind,
                item.pattern,
                item.replacement,
                item.ignore_case,
                item.priority,
                item.enabled,
            )
            for item in stored
        ]
    )
    if len(rules) > 20:
        raise InvalidRule("preview supports at most 20 rules")
    entities: list[TextEntity] = []
    media = None
    mode = body.get("input_mode", "manual")
    if mode == "source":
        message_id = body.get("message_id")
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("invalid_message_id")
        if gateway is None:
            raise ValueError("reader_unavailable")
        messages = await asyncio.wait_for(
            gateway.fetch_messages(task.source_chat_id, [message_id]), timeout=10
        )
        message = next(
            (
                item
                for item in messages
                if item.chat_id == task.source_chat_id and item.message_id == message_id
            ),
            None,
        )
        if message is None:
            raise PreviewNotFound("source_message_not_found")
        original, entities = message.text, list(message.entities)
        media = message.media
    elif mode == "manual":
        original = body.get("text")
        if not isinstance(original, str):
            raise ValueError("text_must_be_string")
        entities = parse_entities(original, body.get("entities", []))
    else:
        raise ValueError("invalid_input_mode")
    if original is not None and len(original.encode("utf-16-le")) > 16_384:
        raise ValueError("preview_text_too_long")
    if len(entities) > 256:
        raise ValueError("too_many_entities")

    batch = MessageBatch(
        task.id,
        task.source_chat_id,
        [
            SourceMessage(
                task.source_chat_id,
                1,
                datetime.now(UTC),
                text=original,
                media=media,
                entities=entities,
            )
        ],
    )
    transformed = await asyncio.to_thread(apply_content_policy, batch, content_settings, rules)
    result, mapped = transformed.batch.messages[0].text, transformed.batch.messages[0].entities
    before = custom_emoji_signature(original, entities)
    after = custom_emoji_signature(result, mapped)
    return {
        "ok": True,
        "task_id": task.id,
        "input_mode": mode,
        "rule_source": "candidate" if "rules" in body else "saved",
        "rule_count": len(rules),
        "original": original,
        "result": result,
        "changed": result != original,
        "filtered": transformed.filtered,
        "filter_reason": transformed.reason,
        "original_entities": [
            {
                "kind": item.kind,
                "offset": item.offset,
                "length": item.length,
                "document_id": str(item.data["document_id"])
                if "document_id" in item.data
                else None,
            }
            for item in entities
        ],
        "result_entities": [
            {
                "kind": item.kind,
                "offset": item.offset,
                "length": item.length,
                "document_id": str(item.data["document_id"])
                if "document_id" in item.data
                else None,
            }
            for item in mapped
        ],
        "custom_emoji_count": len(before),
        "custom_emoji_preserved": before == after,
        "side_effects": False,
    }
