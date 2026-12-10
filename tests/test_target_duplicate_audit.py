from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

from test_reconciliation import NOW, AuditGateway, batch_row, create_task, database, text_message

from relay.domain import AuditScope, AuditStatus, MediaRef, TextEntity
from relay.models import RelayTask
from relay.reconciliation import RelayReconciler

__all__ = ["database"]


async def test_manual_audit_reports_unrecorded_duplicate_but_ignores_valid_receipts(database):
    task = await create_task(database)
    source = text_message(-1001, 1, NOW)
    original = text_message(-2001, 101, NOW)
    async with database.session() as session:
        other = RelayTask(
            source_chat_id=-1002,
            source_title="other source",
            target_chat_id=-2001,
            target_title="target",
            start_message_id=1,
            normalized_start_message_id=1,
        )
        session.add(other)
        await session.flush()
        session.add_all([batch_row(task.id, [source], [101]), batch_row(other.id, [source], [103])])
    gateway = AuditGateway(
        [source],
        [
            original,
            replace(original, message_id=102),
            replace(original, message_id=103),
            replace(original, message_id=104, date=NOW + timedelta(minutes=3)),
            replace(original, message_id=105, entities=[TextEntity("MessageEntityBold", 0, 1)]),
            replace(original, message_id=140),
        ],
    )
    reconciler = RelayReconciler(database, gateway)
    report = await reconciler.audit_task(task.id, end_message_id=1)
    assert report.status is AuditStatus.WARNING
    assert [(issue.code, issue.detail) for issue in report.issues] == [
        ("TARGET_POSSIBLE_DUPLICATE_CONTENT", "target_ids=[101] candidate_ids=[102]")
    ]
    assert report.metrics["target_possible_duplicates"] == 1
    assert (await reconciler.audit_task(task.id, AuditScope.FINAL, end_message_id=1)).status is (
        AuditStatus.PASSED
    )


async def test_manual_scan_uses_media_identity_and_bounds_recent_ids(database):
    task = await create_task(database)
    media = MediaRef("telegram", SimpleNamespace(document=SimpleNamespace(id=444)), "video/mp4")
    source = replace(
        text_message(-1001, 2, NOW), media=replace(media, kind="snapshot", value="/video.mp4")
    )
    original = replace(text_message(-2001, 800, NOW), media=media)
    earlier = text_message(-1001, 1, NOW)
    async with database.session() as session:
        session.add_all([batch_row(task.id, [earlier], [101]), batch_row(task.id, [source], [800])])
    gateway = AuditGateway(
        [source, earlier],
        [
            original,
            replace(text_message(-2001, 101, NOW), text=earlier.text),
            replace(text_message(-2001, 102, NOW), text=earlier.text),
            replace(original, message_id=801),
            replace(
                original,
                message_id=802,
                media=replace(media, value=SimpleNamespace(document=SimpleNamespace(id=777))),
            ),
        ],
    )
    report = await RelayReconciler(database, gateway).audit_task(task.id, end_message_id=2)
    duplicates = [
        issue.detail for issue in report.issues if issue.code.endswith("DUPLICATE_CONTENT")
    ]
    assert duplicates == ["target_ids=[800] candidate_ids=[801]"]
    assert report.metrics["target_duplicate_scan_first_id"] == 321
    assert report.metrics["target_duplicate_scan_last_id"] == 820
