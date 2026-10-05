from __future__ import annotations

import asyncio
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from relay.authorization_models import (
    CommercialGrant,
    DailyPostUsage,
    DeliveryQuotaReservation,
    TaskOwnership,
)
from relay.db import Database
from relay.models import RelayTask

BUSINESS_TIMEZONE = timezone(timedelta(hours=8))
_quota_locks: dict[tuple[int, int], asyncio.Lock] = {}


def _quota_lock(database: Database, user_id: int) -> asyncio.Lock:
    identity = getattr(database, "engine", getattr(database, "session_factory", None))
    if identity is None:
        identity = getattr(database, "factory", database)
    return _quota_locks.setdefault((id(identity), user_id), asyncio.Lock())


class AuthorizationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    allowed: bool
    reason: str = ""


@dataclass(frozen=True, slots=True)
class DeliveryQuotaDecision:
    allowed: bool
    reason: str = ""
    user_id: int | None = None
    day: str = ""
    successful_posts: int = 0
    reserved_posts: int = 0
    limit: int = 0
    state: str = ""
    existing: bool = False


def business_day(now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(BUSINESS_TIMEZONE).date()


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _grant_decision(
    grant: CommercialGrant | None, now: datetime | None = None
) -> AuthorizationDecision:
    if grant is None:
        return AuthorizationDecision(False, "尚未获得商业授权，请联系管理员")
    if not grant.enabled:
        return AuthorizationDecision(False, "商业授权已停用，请联系管理员")
    if grant.expires_at and _aware(grant.expires_at) <= (now or datetime.now(UTC)):
        return AuthorizationDecision(False, "商业授权已到期，请联系管理员续期")
    return AuthorizationDecision(True)


def _nonnegative_integer(value: object, label: str) -> int:
    if isinstance(value, bool):
        raise AuthorizationError(f"{label}必须为非负整数")
    try:
        number = int(str(value))
    except (TypeError, ValueError) as exc:
        raise AuthorizationError(f"{label}必须为非负整数") from exc
    maximum = 2**63 - 1 if label == "用户 ID" else 10_000_000
    if number < 0 or number > maximum:
        raise AuthorizationError(f"{label}必须在 0 到 {maximum} 之间")
    return number


def _expiry(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        raw = str(value)
        if len(raw) == 10:
            return datetime.combine(
                date.fromisoformat(raw), time.max, BUSINESS_TIMEZONE
            ).astimezone(UTC)
        result = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if result.tzinfo is None:
            result = result.replace(tzinfo=BUSINESS_TIMEZONE)
        return result.astimezone(UTC)
    except ValueError as exc:
        raise AuthorizationError("授权有效期不是有效日期或时间") from exc


async def _lock_grant(session: AsyncSession, user_id: int) -> CommercialGrant | None:
    # PostgreSQL holds this write lock through commit. SQLite also serializes writers.
    await session.execute(
        update(CommercialGrant)
        .where(CommercialGrant.user_id == user_id)
        .values(version=CommercialGrant.version + 1)
    )
    return await session.get(CommercialGrant, user_id, populate_existing=True)


async def ensure_can_create(
    session: AsyncSession, user_id: int, admin_ids: Collection[int]
) -> None:
    if user_id in admin_ids:
        return
    grant = await _lock_grant(session, user_id)
    decision = _grant_decision(grant)
    if not decision.allowed:
        raise AuthorizationError(decision.reason)
    assert grant is not None
    count = int(
        await session.scalar(
            select(func.count()).select_from(TaskOwnership).where(TaskOwnership.user_id == user_id)
        )
        or 0
    )
    if grant.max_tasks and count >= grant.max_tasks:
        raise AuthorizationError(
            f"任务数量已达授权上限（{count}/{grant.max_tasks}），请删除旧绑定或联系管理员"
        )


class AuthorizationService:
    def __init__(self, database: Database, admin_ids: Collection[int] = ()) -> None:
        self.database = database
        self.admin_ids = frozenset(admin_ids)

    async def can_manage(self, user_id: int, task_id: int | None = None) -> AuthorizationDecision:
        if user_id in self.admin_ids:
            return AuthorizationDecision(True)
        async with self.database.session() as session:
            decision = _grant_decision(await session.get(CommercialGrant, user_id))
            if not decision.allowed:
                return decision
            if task_id is not None:
                owner = await session.get(TaskOwnership, task_id)
                if owner is None or owner.user_id != user_id:
                    return AuthorizationDecision(False, "没有权限操作这个任务")
            return decision

    async def owns_task(self, user_id: int, task_id: int) -> bool:
        async with self.database.session() as session:
            owner = await session.get(TaskOwnership, task_id)
            return owner is not None and owner.user_id == user_id

    async def list_owned_tasks(self, user_id: int) -> list[RelayTask]:
        async with self.database.session() as session:
            return list(
                await session.scalars(
                    select(RelayTask)
                    .join(TaskOwnership, TaskOwnership.task_id == RelayTask.id)
                    .where(TaskOwnership.user_id == user_id)
                    .order_by(RelayTask.id.desc())
                )
            )

    async def get_grant(self, user_id: int) -> dict[str, Any] | None:
        async with self.database.session() as session:
            grant = await session.get(CommercialGrant, user_id)
            return await self._payload(session, grant) if grant is not None else None

    async def list_grants(self) -> list[dict[str, Any]]:
        async with self.database.session() as session:
            grants = list(
                await session.scalars(select(CommercialGrant).order_by(CommercialGrant.user_id))
            )
            return [await self._payload(session, grant) for grant in grants]

    async def _payload(self, session: AsyncSession, grant: CommercialGrant) -> dict[str, Any]:
        day = business_day()
        usage = await session.get(DailyPostUsage, (grant.user_id, day))
        tasks = list(
            await session.scalars(
                select(RelayTask)
                .join(TaskOwnership, TaskOwnership.task_id == RelayTask.id)
                .where(TaskOwnership.user_id == grant.user_id)
                .order_by(RelayTask.id)
            )
        )
        decision = _grant_decision(grant)
        return {
            "user_id": grant.user_id,
            "label": grant.label,
            "enabled": grant.enabled,
            "expires_at": _aware(grant.expires_at).isoformat() if grant.expires_at else None,
            "max_tasks": grant.max_tasks,
            "daily_post_limit": grant.daily_post_limit,
            "active": decision.allowed,
            "reason": decision.reason,
            "task_count": len(tasks),
            "used_today": usage.successful_posts if usage else 0,
            "reserved_today": usage.reserved_posts if usage else 0,
            "status": "active"
            if decision.allowed
            else "disabled"
            if not grant.enabled
            else "expired",
            "tasks": [
                {
                    "id": task.id,
                    "source": task.source_title,
                    "target": task.target_title,
                    "paused": task.paused,
                }
                for task in tasks
            ],
            "usage": {
                "day": day.isoformat(),
                "timezone": "Asia/Shanghai",
                "successful_posts": usage.successful_posts if usage else 0,
                "reserved_posts": usage.reserved_posts if usage else 0,
                "remaining": max(
                    0, grant.daily_post_limit - (usage.successful_posts + usage.reserved_posts)
                )
                if grant.daily_post_limit and usage
                else grant.daily_post_limit or None,
                "limit": grant.daily_post_limit,
            },
            "is_admin": grant.user_id in self.admin_ids,
        }

    async def save_grant(self, payload: dict[str, Any]) -> dict[str, Any]:
        user_id = _nonnegative_integer(payload.get("user_id"), "用户 ID")
        if user_id <= 0:
            raise AuthorizationError("用户 ID 必须为正整数")
        label = str(payload.get("label", "")).strip()
        if not label or len(label) > 80:
            raise AuthorizationError("用户名称必须为 1 到 80 个字符")
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise AuthorizationError("授权状态必须为开启或关闭")
        values = {
            "label": label,
            "enabled": enabled,
            "expires_at": _expiry(payload.get("expires_at")),
            "max_tasks": _nonnegative_integer(payload.get("max_tasks", 0), "任务数量"),
            "daily_post_limit": _nonnegative_integer(
                payload.get("daily_post_limit", 0), "每日成功帖子数"
            ),
        }
        async with self.database.session() as session:
            grant = await _lock_grant(session, user_id)
            if grant is None:
                grant = CommercialGrant(user_id=user_id, **values)
                session.add(grant)
            else:
                for name, value in values.items():
                    setattr(grant, name, value)
            await session.flush()
            return await self._payload(session, grant)

    async def claim_owner(self, task_id: int, user_id: int) -> dict[str, Any]:
        async with self.database.session() as session:
            if (
                await session.scalar(
                    select(RelayTask).where(RelayTask.id == task_id).with_for_update()
                )
                is None
            ):
                raise AuthorizationError("任务不存在")
            owner = await session.get(TaskOwnership, task_id)
            if owner is None or owner.user_id != user_id:
                pending = await session.scalar(
                    select(DeliveryQuotaReservation.id)
                    .where(
                        DeliveryQuotaReservation.task_id == task_id,
                        DeliveryQuotaReservation.state.in_(["reserved", "ambiguous"]),
                    )
                    .limit(1)
                )
                if pending is not None:
                    raise AuthorizationError("这个任务还有发送预占或待核对批次，请核对后再更改归属")
                await ensure_can_create(session, user_id, self.admin_ids)
                if owner is None:
                    session.add(TaskOwnership(task_id=task_id, user_id=user_id))
                else:
                    owner.user_id = user_id
        return {"ok": True, "task_id": task_id, "user_id": user_id}


async def reserve_delivery(
    database: Database,
    task_id: int,
    key: str,
    admin_ids: Collection[int],
    *,
    now: datetime | None = None,
) -> DeliveryQuotaDecision:
    if not key or len(key) > 160:
        raise AuthorizationError("发送批次标识不能为空或超过 160 个字符")
    async with database.session() as session:
        owner = await session.get(TaskOwnership, task_id)
        user_id = owner.user_id if owner is not None else None
    if user_id is None or user_id in admin_ids:
        return DeliveryQuotaDecision(True, state="exempt")
    # The local lock also keeps SQLite regression tests equivalent to PostgreSQL row locks.
    lock = _quota_lock(database, user_id)
    async with lock, database.session() as session:
        await session.scalar(select(RelayTask.id).where(RelayTask.id == task_id).with_for_update())
        current_owner = await session.get(TaskOwnership, task_id, populate_existing=True)
        if current_owner is None or current_owner.user_id != user_id:
            return DeliveryQuotaDecision(False, "任务归属已经变更，请刷新后恢复任务")
        grant = await _lock_grant(session, user_id)
        decision = _grant_decision(grant, now)
        if not decision.allowed:
            return DeliveryQuotaDecision(False, decision.reason, user_id=user_id)
        assert grant is not None
        existing = await session.scalar(
            select(DeliveryQuotaReservation).where(
                DeliveryQuotaReservation.task_id == task_id,
                DeliveryQuotaReservation.delivery_key == key,
            )
        )
        if existing is not None and existing.state in {"success", "ambiguous"}:
            reason = (
                "该批次已经成功，不得重复发送"
                if existing.state == "success"
                else "该批次发送结果待核对，不能重复发送"
            )
            return DeliveryQuotaDecision(
                False, reason, user_id=user_id, state=existing.state, existing=True
            )
        day = business_day(now)
        usage = await session.get(DailyPostUsage, (user_id, day))
        if usage is None:
            usage = DailyPostUsage(user_id=user_id, day=day, successful_posts=0, reserved_posts=0)
            session.add(usage)
        if existing is not None and existing.state == "reserved" and existing.day == day:
            return DeliveryQuotaDecision(
                True,
                user_id=user_id,
                day=day.isoformat(),
                successful_posts=usage.successful_posts,
                reserved_posts=usage.reserved_posts,
                limit=grant.daily_post_limit,
                state="reserved",
                existing=True,
            )
        if (
            grant.daily_post_limit
            and usage.successful_posts + usage.reserved_posts >= grant.daily_post_limit
        ):
            return DeliveryQuotaDecision(
                False,
                f"今日搬运额度已用完（{usage.successful_posts} 已成功、"
                f"{usage.reserved_posts} 待确认，限额 {grant.daily_post_limit} 帖），"
                "请联系管理员或次日恢复",
                user_id=user_id,
                day=day.isoformat(),
                successful_posts=usage.successful_posts,
                reserved_posts=usage.reserved_posts,
                limit=grant.daily_post_limit,
                state="limited",
            )
        usage.reserved_posts += 1
        if existing is None:
            session.add(
                DeliveryQuotaReservation(
                    task_id=task_id, delivery_key=key, user_id=user_id, day=day, state="reserved"
                )
            )
        else:
            if existing.state == "reserved" and existing.day != day:
                previous = await session.get(DailyPostUsage, (user_id, existing.day))
                if previous is not None:
                    previous.reserved_posts = max(0, previous.reserved_posts - 1)
            existing.day, existing.state, existing.user_id = day, "reserved", user_id
        return DeliveryQuotaDecision(
            True,
            user_id=user_id,
            day=day.isoformat(),
            successful_posts=usage.successful_posts,
            reserved_posts=usage.reserved_posts,
            limit=grant.daily_post_limit,
            state="reserved",
        )


async def finish_delivery(
    database: Database,
    task_id: int,
    key: str,
    *,
    success: bool,
    ambiguous: bool = False,
    confirmed_not_delivered: bool = False,
    now: datetime | None = None,
) -> None:
    async with database.session() as session:
        reservation = await session.scalar(
            select(DeliveryQuotaReservation).where(
                DeliveryQuotaReservation.task_id == task_id,
                DeliveryQuotaReservation.delivery_key == key,
            )
        )
        user_id = reservation.user_id if reservation else None
    if user_id is None:
        return
    lock = _quota_lock(database, user_id)
    async with lock, database.session() as session:
        await settle_delivery(
            session,
            task_id,
            key,
            success=success,
            ambiguous=ambiguous,
            confirmed_not_delivered=confirmed_not_delivered,
            now=now,
        )


async def settle_delivery(
    session: AsyncSession,
    task_id: int,
    key: str,
    *,
    success: bool,
    ambiguous: bool = False,
    confirmed_not_delivered: bool = False,
    now: datetime | None = None,
) -> str | None:
    """Settle with queue changes; uncertain receipts release only after explicit checking."""
    reservation = await session.scalar(
        select(DeliveryQuotaReservation).where(
            DeliveryQuotaReservation.task_id == task_id,
            DeliveryQuotaReservation.delivery_key == key,
        )
    )
    if reservation is None:
        return None
    # Keep lock order identical to reservation/ownership changes: task, then customer.
    await session.scalar(select(RelayTask.id).where(RelayTask.id == task_id).with_for_update())
    await _lock_grant(session, reservation.user_id)
    await session.refresh(reservation)
    if reservation.state in {"success", "released"}:
        return reservation.state
    usage = await session.get(DailyPostUsage, (reservation.user_id, reservation.day))
    if usage is None:
        raise AuthorizationError("发送额度记录缺失，请先核对再恢复")
    if success:
        usage.reserved_posts = max(0, usage.reserved_posts - 1)
        day = business_day(now)
        success_usage = usage
        if reservation.day != day:
            current_usage = await session.get(DailyPostUsage, (reservation.user_id, day))
            if current_usage is None:
                current_usage = DailyPostUsage(
                    user_id=reservation.user_id, day=day, successful_posts=0, reserved_posts=0
                )
                session.add(current_usage)
            success_usage = current_usage
            reservation.day = day
        success_usage.successful_posts += 1
        reservation.state = "success"
    elif ambiguous or (reservation.state == "ambiguous" and not confirmed_not_delivered):
        reservation.state = "ambiguous"
    else:
        usage.reserved_posts = max(0, usage.reserved_posts - 1)
        reservation.state = "released"
    return reservation.state
