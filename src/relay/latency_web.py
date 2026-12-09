"""Read-only, per-task latency diagnostics shared by both operator dashboards."""

from __future__ import annotations

from datetime import UTC, datetime
from html import escape
from time import monotonic
from typing import Any

from aiohttp import web
from sqlalchemy import select
from sqlalchemy.orm import load_only

from relay.db import Database
from relay.delivery_timing import DeliveryTimings
from relay.domain import BatchStatus
from relay.models import RelayBatch, RelayTask
from relay.queueing import BLOCKING_BATCH_STATUSES, TERMINAL_BATCH_STATUSES

LABELS = {
    "album": "收集相册",
    "prepare": "入队准备",
    "snapshot": "媒体快照（含读取、下载与保存）",
    "image": "图片规则处理",
    "processing": "投递准备与结果处理",
    "send": "发送调用（含上传、网络与回执）",
    "account_wait": "账号发送间隔 / 共享冷却",
    "telegram_wait": "Telegram 明确限流等待",
    "retry_wait": "重试退避等待",
    "success": "已确认送达",
    "ambiguous": "发送结果不明，等待核对",
    "failed": "投递失败，等待处理",
    "unsupported": "不支持的内容，等待处理",
    "paused": "任务已暂停",
    "behind": "等待前序批次",
    "pacing": "等待设置的发送间隔",
    "queued": "已入队，等待调度",
    "sending": "投递中（细分阶段未知）",
}

BATCH_FIELDS = (
    RelayBatch.id,
    RelayBatch.source_first_message_id,
    RelayBatch.source_last_message_id,
    RelayBatch.created_at,
    RelayBatch.due_at,
    RelayBatch.sending_started_at,
    RelayBatch.completed_at,
    RelayBatch.status,
    RelayBatch.phase,
)


def seconds(start: datetime, end: datetime) -> float | None:
    def utc(dt: datetime) -> datetime:
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)

    value = (utc(end) - utc(start)).total_seconds()
    return round(value, 3) if value >= 0 else None


async def latency_payload(
    database: Database, timings: DeliveryTimings | None, task_id: int
) -> dict[str, Any] | None:
    async with database.session() as session:
        paused = await session.scalar(select(RelayTask.paused).where(RelayTask.id == task_id))
        if paused is None:
            return None
        # Never load message contents/media snapshots, lock queue rows, count the entire
        # queue, or query Telegram. Match the scheduler's non-terminal order and tie breaker.
        base = (
            select(RelayBatch)
            .options(load_only(*BATCH_FIELDS, raiseload=True))
            .where(RelayBatch.task_id == task_id)
        )
        pending = list(
            await session.scalars(
                base.where(RelayBatch.status.not_in(TERMINAL_BATCH_STATUSES))
                .order_by(RelayBatch.source_first_message_id, RelayBatch.id)
                .limit(20)
            )
        )
        sent = list(
            await session.scalars(
                base.where(RelayBatch.status == BatchStatus.SUCCESS)
                .order_by(RelayBatch.source_first_message_id.desc(), RelayBatch.id.desc())
                .limit(10)
            )
        )
        now = datetime.now(UTC)
        head_id = pending[0].id if pending else None

        def item(row: RelayBatch) -> dict[str, Any]:
            key = task_id, row.id
            active = timings.active.get(key) if timings else None
            sample = active
            if (
                sample is None
                and timings
                and (row.status is BatchStatus.SUCCESS or row.status in BLOCKING_BATCH_STATUSES)
            ):
                sample = timings.recent.get(key)
            if row.status is BatchStatus.SUCCESS or row.status in BLOCKING_BATCH_STATUSES:
                stage = row.status.value
            elif active and active.stage:
                stage = active.stage
            elif row.status is BatchStatus.SENDING:
                stage = "sending"
            elif paused:
                stage = "paused"
            elif row.id != head_id:
                stage = "behind"
            elif row.due_at and (seconds(now, row.due_at) or 0) > 0:
                stage = "pacing"
            else:
                stage = "queued"
            # A blocked batch has not completed: its age still grows while awaiting action.
            end = row.completed_at if row.status is BatchStatus.SUCCESS else now
            return {
                "batch_id": row.id,
                "first": row.source_first_message_id,
                "last": row.source_last_message_id,
                "phase": row.phase.value,
                "stage": stage,
                "label": LABELS[stage],
                "elapsed_seconds": seconds(row.created_at, end) if end else None,
                "pre_send_seconds": seconds(row.created_at, row.sending_started_at)
                if row.sending_started_at
                else None,
                "due_in_seconds": seconds(now, row.due_at)
                if stage == "pacing" and row.due_at
                else None,
                "sample_seconds": sample.snapshot() if sample else None,
            }

        entries = []
        prepared = []
        if timings:
            for prep in timings.preparing.values():
                if prep.task_id == task_id:
                    entries.append(
                        {
                            "first": prep.first,
                            "last": prep.last,
                            "label": LABELS[prep.stage],
                            "stage": prep.stage,
                            "elapsed_seconds": round(monotonic() - prep.since, 3),
                        }
                    )
                    if len(entries) == 20:
                        break
            for prep, duration, completed in reversed(timings.prepared):
                if prep.task_id == task_id:
                    prepared.append(
                        {
                            "first": prep.first,
                            "last": prep.last,
                            "stage": prep.stage,
                            "label": LABELS[prep.stage] + (" · 已结束" if completed else " · 中断"),
                            "elapsed_seconds": round(duration, 3),
                        }
                    )
                    if len(prepared) == 10:
                        break
        return {
            "task_id": task_id,
            "sampled_at": now.isoformat(),
            "preparing": entries,
            "recent_preparations": prepared,
            "pending": [item(row) for row in pending],
            "sent": [item(row) for row in sent],
        }


def _duration(value: float | None) -> str:
    return "—" if value is None else f"{value:,.3f}".rstrip("0").rstrip(".") + " 秒"


def latency_html(data: dict[str, Any]) -> str:
    def section(title: str, items: list[dict[str, Any]], *, pre: bool = False) -> str:
        chunks = []
        for i in items:
            span = f"#{i['first']}" if i["first"] == i["last"] else f"#{i['first']}–{i['last']}"
            phase = {"live": "实时", "backfill": "历史"}.get(str(i.get("phase")), "")
            stage = escape(i["label"])
            if i.get("due_in_seconds") is not None:
                stage += f" · 还需 {_duration(i['due_in_seconds'])}"
            sample = i.get("sample_seconds")
            detail = "；".join(f"{LABELS[k]} {_duration(v)}" for k, v in (sample or {}).items())
            if i.get("pre_send_seconds") is not None:
                detail = f"入队到本次发送开始 {_duration(i['pre_send_seconds'])}；" + (
                    detail or "细分未采样"
                )
            chunks.append(
                f"<tr><td>{span} {phase}</td><td>{stage}</td>"
                f"<td>{_duration(i['elapsed_seconds'])}</td>"
                + ("" if pre else f"<td>{escape(detail or '细分未采样')}</td>")
                + "</tr>"
            )
        if not chunks:
            return f"<section><h2>{title}</h2><p>暂无记录</p></section>"
        age = "步骤用时" if pre else "入队后耗时"
        return (
            f"<section><h2>{title}</h2><div><table><thead><tr><th>来源消息</th><th>阶段</th>"
            f"<th>{age}</th>"
            + ("" if pre else "<th>本次尝试计时</th>")
            + "</tr></thead><tbody>"
            + "".join(chunks)
            + "</tbody></table></div></section>"
        )

    identifier = int(data["task_id"])
    return (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>投递延迟诊断</title><style>"
        "body{font:16px/1.6 system-ui;margin:2rem auto;max-width:1100px;padding:0 1rem;"
        "color:#172033}h2{font-size:1.1rem}section{margin:1.5rem 0}section>div{overflow:auto}"
        "table{width:100%;border-collapse:collapse}td,th{text-align:left;vertical-align:top;"
        "padding:.5rem;border-bottom:1px solid #ddd}a{color:#1255ad}</style><main>"
        f'<header><a href="/admin/">回到后台</a> · <a href="/admin/tasks/{identifier}/latency">'
        f"刷新诊断</a><h1>任务 #{identifier} · 投递延迟</h1></header>"
        f"<p>采样时间：{escape(data['sampled_at'])}（UTC）。这是快照，点击刷新查看进展。</p>"
        + section("入队前进行中（最多 20 个样本）", data["preparing"], pre=True)
        + section("未完成（按队首顺序，最多 20 批）", data["pending"])
        + section("已送达（按源消息倒序，最多 10 批）", data["sent"])
        + section("近期入队前步骤（最近 10 个样本）", data["recent_preparations"], pre=True)
        + "<p>相册按批显示。入队后耗时从本地持久化入队开始，到送达确认或本次刷新为止；"
        "不含源帖年龄、入队前相册收集或媒体下载。入队到本次发送开始包含暂停、重试和图片处理等等待，"
        "不是纯排队时间。入队前步骤列出独立观测，同一相册可能被多次发现，不应相加。"
        "细分计时只保留本进程近期样本，重启后不保留；未采样不代表 0。"
        "发送调用可能包含库内部的等待，只有服务实际收到的限流等待会单列。</p></main></html>"
    )


def register_latency_routes(
    app: web.Application, database: Database, timings: DeliveryTimings | None
) -> None:
    async def diagnose(request: web.Request) -> web.Response:
        raw = request.match_info["task_id"]
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or not 0 < int(raw) < 2**63:
            return web.json_response({"ok": False, "error": "invalid_task_id"}, status=400)
        data = await latency_payload(database, timings, int(raw))
        if data is None:
            return web.json_response({"ok": False, "error": "task_not_found"}, status=404)
        if request.path.startswith("/admin/api/"):
            return web.json_response(data)
        return web.Response(text=latency_html(data), content_type="text/html")

    app.router.add_get("/admin/api/tasks/{task_id}/latency", diagnose)
    app.router.add_get("/admin/tasks/{task_id}/latency", diagnose)
