from __future__ import annotations

import pytest

from relay.audit_labels import (
    audit_issue_detail_label,
    audit_issue_payload,
    audit_scope_label,
    audit_status_label,
    localize_audit_issue,
)
from relay.domain import AuditIssue, AuditScope, AuditStatus


@pytest.mark.parametrize(
    ("code", "detail", "expected"),
    [
        (
            "SOURCE_MESSAGES_NOT_QUEUED",
            "missing=[140]",
            "未找到的帖子编号：[140]",
        ),
        ("SKIPPED_BATCHES_PRESENT", "batch_ids=[33]", "批次编号：[33]"),
        (
            "TIME_INTERVAL_LATE",
            "previous_batch=38 expected=6.000s actual=314.000s tolerance=10.000s",
            "上一批次 38；计划间隔 6 秒，实际间隔 314 秒，允许偏差 10 秒",
        ),
        (
            "TIME_INTERVAL_TOO_SHORT",
            "previous_batch=9 expected=6.125s actual=4.500s",
            "上一批次 9；计划间隔 6.125 秒，实际间隔 4.5 秒",
        ),
        (
            "SOURCE_ALBUM_MEMBERS_MISMATCH",
            "grouped_id=99 source=[1, 2, 3] queued=[1, 3]",
            "相册编号：99 来源成员：[1, 2, 3] 队列成员：[1, 3]",
        ),
        (
            "MEDIA_SEQUENCE_MISMATCH",
            "expected=['text', 'image', 'video', 'application'] actual=['image']",
            "预期：['文字', '图片', '视频', '文件'] 实际：['图片']",
        ),
        (
            "CUSTOM_EMOJI_FALLBACK_MISMATCH",
            "expected=[[{'document_id': 123, 'fallback': '😀'}]] actual=[[]]",
            "预期：[[{'表情文档编号': 123, '替代文字': '😀'}]] 实际：[[]]",
        ),
    ],
)
def test_audit_details_are_chinese_and_preserve_evidence_numbers(
    code: str, detail: str, expected: str
) -> None:
    assert audit_issue_detail_label(code, detail) == expected


def test_persisted_issue_is_not_mutated_or_stripped_when_localized() -> None:
    stored = {
        "code": "TIME_INTERVAL_LATE",
        "detail": "previous_batch=38 expected=6.000s actual=314.000s tolerance=10.000s",
        "severity": "warning",
        "batch_id": 39,
    }
    original = dict(stored)
    display = localize_audit_issue(stored)
    assert stored == original
    assert {key: display[key] for key in original} == original
    assert display["code_label"] == "发送间隔超出预期"
    assert display["severity_label"] == "警告"
    assert "314 秒" in str(display["detail_label"])


def test_new_domain_issue_keeps_machine_fields_and_adds_chinese_display() -> None:
    issue = AuditIssue("SOURCE_MESSAGES_NOT_QUEUED", AuditStatus.FAILED, "missing=[140]")
    payload = audit_issue_payload(issue)
    assert payload["code"] == issue.code
    assert payload["detail"] == issue.detail
    assert payload["severity"] == "failed"
    assert payload["code_label"] == "未进入搬运队列的来源帖子"
    assert payload["severity_label"] == "未通过"
    assert audit_status_label(AuditStatus.PASSED) == "通过"
    assert audit_scope_label(AuditScope.FINAL) == "历史完成总核对"


def test_readback_errors_and_future_issue_codes_have_chinese_fallbacks() -> None:
    assert "请检查账号权限和网络" in audit_issue_detail_label(
        "TARGET_READBACK_UNAVAILABLE", "TimeoutError: request timed out"
    )
    unknown = localize_audit_issue({"code": "FUTURE_ISSUE", "detail": "internal=123"})
    assert unknown["code_label"] == "其他核对问题"
    assert unknown["detail_label"] == "请查看运行日志中的技术详情。"
    assert unknown["code"] == "FUTURE_ISSUE"
    assert unknown["detail"] == "internal=123"
