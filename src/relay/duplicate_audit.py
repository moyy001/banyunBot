from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import JSON, String, case, cast, func, literal, select

from relay.contracts import TelegramGateway
from relay.db import Database
from relay.domain import AuditIssue, AuditStatus, SourceMessage
from relay.models import RelayBatch, RelayTask

_NEARBY_IDS = 20
_NEARBY_SECONDS = 120
_MAX_SCAN_IDS = 500
_MAX_REPORTED = 20


def _signature(message: SourceMessage) -> str | None:
    if not message.supported:
        return None
    media_key = None
    if message.media is not None:
        raw = message.media.value
        for kind in ("photo", "document"):
            media_id = getattr(getattr(raw, kind, None), "id", None)
            if media_id is not None:
                media_key = (kind, media_id)
                break
        if media_key is None:
            return None
    if not message.text and media_key is None:
        return None
    return json.dumps(
        [
            message.text or "",
            media_key,
            message.grouped_id is not None,
            message.reply_to_message_id,
            [
                (entity.kind, entity.offset, entity.length, entity.data)
                for entity in message.entities
            ],
        ],
        sort_keys=True,
    )


async def _recorded_ids(database: Database, chat_id: int, ids: set[int]) -> set[int]:
    async with database.session() as session:
        receipts = RelayBatch.target_message_ids
        if session.get_bind().dialect.name == "postgresql":
            array = case(
                (func.json_typeof(receipts) == "array", receipts), else_=cast(literal("[]"), JSON)
            )
            elements = func.json_array_elements_text(array)
        else:
            elements = func.json_each(receipts)
        values = elements.table_valued("value", joins_implicitly=True)
        recorded = await session.scalars(
            select(values.c.value)
            .select_from(RelayBatch)
            .join(RelayTask, RelayTask.id == RelayBatch.task_id)
            .where(
                RelayTask.target_chat_id == chat_id,
                cast(values.c.value, String).in_(list(map(str, ids))),
            )
            .distinct()
        )
        return {int(value) for value in recorded}


async def audit_unrecorded_duplicates(
    database: Database,
    gateway: TelegramGateway,
    chat_id: int,
    target_ids: Sequence[int],
    target_messages: Sequence[SourceMessage],
) -> tuple[list[AuditIssue], dict[str, object]]:
    if not target_messages:
        return [], {}
    known_ids = set(target_ids)
    last = min(2_147_483_647, max(message.message_id for message in target_messages) + _NEARBY_IDS)
    first = max(1, last - _MAX_SCAN_IDS + 1, min(known_ids) - _NEARBY_IDS)
    anchors: defaultdict[str, list[SourceMessage]] = defaultdict(list)
    for message in target_messages:
        if first <= message.message_id <= last and (key := _signature(message)) is not None:
            anchors[key].append(message)
    if not anchors:
        return [], {}
    ids = [message_id for message_id in range(first, last + 1) if message_id not in known_ids]
    if not ids:
        return [], {}
    try:
        async with asyncio.timeout(15):
            candidates = await gateway.fetch_messages(chat_id, ids)
    except Exception as exc:
        return [
            AuditIssue("TARGET_DUPLICATE_SCAN_UNAVAILABLE", AuditStatus.WARNING, type(exc).__name__)
        ], {}

    matches: dict[int, int] = {}
    for candidate in candidates:
        key = _signature(candidate)
        if (
            key is None
            or candidate.message_id in known_ids
            or not first <= candidate.message_id <= last
        ):
            continue
        matching = (
            original
            for original in anchors.get(key, ())
            if abs(candidate.message_id - original.message_id) <= _NEARBY_IDS
            and abs((candidate.date - original.date).total_seconds()) <= _NEARBY_SECONDS
            and (candidate.grouped_id is None or candidate.grouped_id != original.grouped_id)
        )
        original = min(
            matching, key=lambda item: abs(item.message_id - candidate.message_id), default=None
        )
        if original is not None:
            matches[candidate.message_id] = original.message_id

    if matches:
        for message_id in await _recorded_ids(database, chat_id, set(matches)):
            matches.pop(message_id, None)
    issues = [
        AuditIssue(
            "TARGET_POSSIBLE_DUPLICATE_CONTENT",
            AuditStatus.WARNING,
            f"target_ids=[{matches[candidate]}] candidate_ids=[{candidate}]",
        )
        for candidate in sorted(matches)[:_MAX_REPORTED]
    ]
    return issues, {
        "target_duplicate_scan_first_id": first,
        "target_duplicate_scan_last_id": last,
        "target_duplicate_candidates_checked": len(candidates),
        "target_possible_duplicates": len(matches),
    }
