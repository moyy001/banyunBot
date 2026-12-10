from __future__ import annotations

import re
from collections.abc import Mapping

from relay.domain import AuditIssue

_STATUS_LABELS = {"passed": "通过", "warning": "警告", "failed": "未通过"}
_SCOPE_LABELS = {
    "inline": "发送后即时核对",
    "final": "历史完成总核对",
    "manual": "手动总核对",
}
_ISSUE_LABELS = {
    "BATCH_NOT_FOUND": "搬运批次不存在",
    "TASK_NOT_FOUND": "搬运任务不存在",
    "TARGET_COUNT_MISMATCH": "接收帖子数量不一致",
    "TARGET_ID_ORDER_MISMATCH": "本批接收帖子顺序异常",
    "TARGET_READBACK_UNAVAILABLE": "暂时无法读取接收帖子",
    "TARGET_MESSAGES_MISSING": "未找到已发送的接收帖子",
    "ALBUM_MEDIA_ORDER_MISMATCH": "相册媒体顺序不一致",
    "MEDIA_SEQUENCE_MISMATCH": "帖子媒体内容不一致",
    "TARGET_ALBUM_SPLIT": "接收相册被拆分",
    "CROSS_BATCH_ORDER_MISMATCH": "相邻批次发送顺序异常",
    "INTERVAL_READBACK_UNAVAILABLE": "暂时无法核对发送间隔",
    "AUDIT_RANGE_LIMIT_EXCEEDED": "核对范围超过上限",
    "SOURCE_RESCAN_UNAVAILABLE": "暂时无法重新读取来源帖子",
    "SOURCE_MESSAGES_NOT_QUEUED": "未进入搬运队列的来源帖子",
    "SOURCE_MESSAGES_NO_LONGER_VISIBLE": "来源帖子已删除或不可见",
    "SOURCE_MESSAGE_DUPLICATED": "来源帖子重复进入队列",
    "BLOCKING_BATCHES_PRESENT": "存在阻塞搬运的批次",
    "SKIPPED_BATCHES_PRESENT": "主动跳过的批次",
    "TARGET_MESSAGE_DUPLICATED": "接收帖子编号重复",
    "TARGET_POSSIBLE_DUPLICATE_CONTENT": "接收频道有疑似重复内容",
    "TARGET_DUPLICATE_SCAN_UNAVAILABLE": "暂时无法扫描接收频道的疑似重复内容",
    "GLOBAL_TARGET_ORDER_MISMATCH": "接收帖子整体顺序异常",
    "TARGET_RESCAN_UNAVAILABLE": "暂时无法重新读取接收帖子",
    "SOURCE_ALBUM_MEMBERS_MISMATCH": "来源相册与队列成员不一致",
    "CUSTOM_EMOJI_COUNT_MISMATCH": "自定义表情数量不一致",
    "CUSTOM_EMOJI_ORDER_MISMATCH": "自定义表情顺序不一致",
    "CUSTOM_EMOJI_FALLBACK_MISMATCH": "自定义表情替代文字不一致",
    "IMAGE_FINGERPRINT_UNAVAILABLE": "暂时无法核对图片内容",
    "ALBUM_IMAGE_CONTENT_MISMATCH": "相册图片内容不一致",
    "ALBUM_IMAGE_ORDER_MISMATCH": "相册图片顺序不一致",
    "TIME_INTERVAL_TOO_SHORT": "发送间隔短于设定值",
    "TIME_INTERVAL_LATE": "发送间隔超出预期",
}
_KEY_LABELS = {
    "missing": "未找到的帖子编号",
    "batch_ids": "批次编号",
    "target_ids": "接收帖子编号",
    "snapshot_preserved": "已保留来源快照的帖子编号",
    "duplicates": "重复编号",
    "candidate_ids": "疑似帖子编号",
    "expected": "预期",
    "actual": "实际",
    "previous": "上一批帖子编号",
    "current": "本批帖子编号",
    "batch_limit": "批次上限",
    "message_limit": "帖子上限",
    "grouped_id": "相册编号",
    "target_grouped_ids": "接收相册编号",
    "source": "来源成员",
    "queued": "队列成员",
    "position_distances": "各位置图片差异值",
    "expected_positions": "预期图片位置",
    "actual_positions": "实际图片位置",
}
_TIME_PATTERN = re.compile(
    r"previous_batch=(\d+) expected=([\d.]+)s actual=([\d.]+)s"
    r"(?: tolerance=([\d.]+)s)?"
)
_KEY_PATTERN = re.compile(r"\b(" + "|".join(_KEY_LABELS) + r")=")


def audit_status_label(value: object) -> str:
    return _STATUS_LABELS.get(str(getattr(value, "value", value)), "未知状态")


def audit_scope_label(value: object) -> str:
    return _SCOPE_LABELS.get(str(getattr(value, "value", value)), "其他核对")


def audit_issue_label(code: str) -> str:
    return _ISSUE_LABELS.get(code, "其他核对问题")


def audit_issue_detail_label(code: str, detail: str) -> str:
    """Localize persisted diagnostic text without changing the original evidence."""
    if code not in _ISSUE_LABELS:
        return "请查看运行日志中的技术详情。"
    if code.endswith("_UNAVAILABLE"):
        return "读取或校验暂时未完成，请检查账号权限和网络后重新核对。"
    if code == "BATCH_NOT_FOUND":
        return f"批次编号：{detail}"
    if code == "TASK_NOT_FOUND":
        return f"任务编号：{detail}"
    if code in {"TIME_INTERVAL_LATE", "TIME_INTERVAL_TOO_SHORT"}:
        match = _TIME_PATTERN.fullmatch(detail)
        if match is not None:
            previous, expected, actual, tolerance = match.groups()

            def seconds(value: str) -> str:
                return value.rstrip("0").rstrip(".") if "." in value else value

            text = (
                f"上一批次 {previous}；计划间隔 {seconds(expected)} 秒，"
                f"实际间隔 {seconds(actual)} 秒"
            )
            if tolerance is not None:
                text += f"，允许偏差 {seconds(tolerance)} 秒"
            return text
    text = _KEY_PATTERN.sub(lambda match: _KEY_LABELS[match.group(1)] + "：", detail)
    text = re.sub(r"\bNone\b", "无", text)
    for name, label in {
        "text": "文字",
        "image": "图片",
        "photo": "图片",
        "video": "视频",
        "audio": "音频",
        "application": "文件",
        "document": "文件",
    }.items():
        text = text.replace(f"'{name}'", f"'{label}'")
    for name, label in {
        "document_id": "表情文档编号",
        "offset": "文字位置",
        "length": "文字长度",
        "fallback": "替代文字",
    }.items():
        text = text.replace(f"'{name}':", f"'{label}':")
    text = text.replace("<invalid-span>", "<文字位置无效>").replace("<missing>", "<缺失>")
    return text


def localize_audit_issue(issue: Mapping[str, object]) -> dict[str, object]:
    """Add display labels to old and new database records, keeping raw fields intact."""
    code = str(issue.get("code", ""))
    return {
        **issue,
        "code_label": audit_issue_label(code),
        "detail_label": audit_issue_detail_label(code, str(issue.get("detail", ""))),
        "severity_label": audit_status_label(issue.get("severity")),
    }


def audit_issue_payload(issue: AuditIssue) -> dict[str, object]:
    return localize_audit_issue(
        {
            "code": issue.code,
            "severity": issue.severity.value,
            "detail": issue.detail,
            "batch_id": issue.batch_id,
        }
    )
