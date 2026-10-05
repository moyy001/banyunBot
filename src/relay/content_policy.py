from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from relay.domain import MessageBatch, TextEntity
from relay.models import RelayTask, TaskContentSetting
from relay.rules import (
    CUSTOM_EMOJI_KIND,
    ReplacementRule,
    apply_replacements,
    apply_replacements_with_entities,
    validate_custom_emoji_entities,
)
from relay.suffix_html import parse_suffix_html

CONTENT_DEFAULTS: dict[str, Any] = {
    "filter_mode": "off",
    "blocked_words": [],
    "trigger_words": [],
    "ignore_case": True,
    "block_links": False,
    "remove_mentions": False,
    "line_rules": [],
    "suffix_text": "",
    "suffix_entities": [],
    "suffix_enabled": False,
}
LINK_PATTERN = re.compile(
    r"(?i)(?:https?://|tg://|www\.|(?:t|telegram)\.me/|"
    r"(?<![\w@])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:[^\W\d_]{2,63}|xn--[a-z0-9-]{2,59})(?:/|\b))"
)
LINK_TOKEN_PATTERN = re.compile(LINK_PATTERN.pattern + r"[^\s<>\"']*")
TELEGRAM_LINK_HOSTS = {"t.me", "telegram.me", "telegram.dog"}
MENTION_KINDS = {
    "MessageEntityMention",
    "MessageEntityMentionName",
    "InputMessageEntityMentionName",
}
MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9_@/])@[A-Za-z][A-Za-z0-9_]{0,31}(?![A-Za-z0-9_])")
EMAIL_PATTERN = re.compile(r"[\w.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
ENTITY_KINDS = {
    "MessageEntity" + name
    for name in (
        "Bold",
        "Italic",
        "Code",
        "Pre",
        "TextUrl",
        "Url",
        "Mention",
        "Hashtag",
        "Cashtag",
        "BotCommand",
        "Email",
        "Phone",
        "Spoiler",
        "Underline",
        "Strike",
        "Blockquote",
        "CustomEmoji",
        "MentionName",
    )
}
ENTITY_KINDS.add("InputMessageEntityMentionName")


class ContentPolicyError(ValueError):
    pass


@dataclass(slots=True, frozen=True)
class FilteredBatch:
    reason: str


@dataclass(slots=True, frozen=True)
class ContentTransform:
    batch: MessageBatch
    reason: str | None = None

    @property
    def filtered(self) -> bool:
        return self.reason is not None


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def entity_payload(entity: TextEntity) -> dict[str, object]:
    return {
        "kind": entity.kind,
        "offset": entity.offset,
        "length": entity.length,
        "data": dict(entity.data),
    }


def parse_entities(text: str, value: object) -> list[TextEntity]:
    if not isinstance(value, list) or len(value) > 256:
        raise ContentPolicyError("格式实体必须为数组，最多 256 个")
    boundaries = {utf16_length(text[:index]) for index in range(len(text) + 1)}
    result = []
    for item in value:
        if not isinstance(item, dict) or item.get("kind") not in ENTITY_KINDS:
            raise ContentPolicyError("格式实体类型无效")
        offset, length = item.get("offset"), item.get("length")
        if type(offset) is not int or type(length) is not int or length <= 0:
            raise ContentPolicyError("格式实体位置或长度无效")
        if offset not in boundaries or offset + length not in boundaries:
            raise ContentPolicyError("格式实体超出文字范围或未对齐 UTF-16")
        data = item.get("data", {})
        if not isinstance(data, dict):
            raise ContentPolicyError("格式实体数据必须为对象")
        data = dict(data)
        if item["kind"] == "MessageEntityTextUrl":
            if not isinstance(data.get("url"), str) or not data["url"].strip():
                raise ContentPolicyError("超链接实体缺少链接地址")
        if item["kind"] == CUSTOM_EMOJI_KIND:
            if isinstance(data.get("document_id"), str) and data["document_id"].isdigit():
                data["document_id"] = int(data["document_id"])
        result.append(TextEntity(item["kind"], offset, length, data))
    validate_custom_emoji_entities(text, result)
    return result


def validate_content_settings(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ContentPolicyError("内容配置必须为对象")
    unknown = set(value) - set(CONTENT_DEFAULTS) - {"suffix_html"}
    if unknown:
        raise ContentPolicyError("不支持的内容配置字段：" + ", ".join(sorted(unknown)))
    settings = {**CONTENT_DEFAULTS, **value}
    if "suffix_html" in settings:
        try:
            text, entities = parse_suffix_html(settings.pop("suffix_html"))
        except ValueError as exc:
            raise ContentPolicyError(str(exc)) from exc
        settings["suffix_text"] = text
        settings["suffix_entities"] = [entity_payload(item) for item in entities]
    if settings["filter_mode"] not in ("off", "block", "trigger"):
        raise ContentPolicyError("过滤模式必须为关闭、屏蔽词或触发词，不能同时开启两种模式")
    for key in ("ignore_case", "block_links", "remove_mentions", "suffix_enabled"):
        if type(settings[key]) is not bool:
            raise ContentPolicyError(f"{key} 必须为开关")
    for key in ("blocked_words", "trigger_words"):
        words = settings[key]
        if not isinstance(words, list) or len(words) > 500:
            raise ContentPolicyError("词语列表最多 500 条")
        if any(not isinstance(word, str) or not word.strip() or len(word) > 200 for word in words):
            raise ContentPolicyError("词语不能为空，每条最多 200 字")
        settings[key] = list(dict.fromkeys(word.strip() for word in words))
    if settings["filter_mode"] == "trigger" and not settings["trigger_words"]:
        raise ContentPolicyError("请先添加触发词，再开启触发词模式")
    lines = settings["line_rules"]
    if not isinstance(lines, list) or len(lines) > 100:
        raise ContentPolicyError("删行替换最多 100 条")
    settings["line_rules"] = []
    for item in lines:
        if not isinstance(item, dict):
            raise ContentPolicyError("删行规则必须为对象")
        pattern, replacement = item.get("pattern"), item.get("replacement", "")
        enabled = item.get("enabled", True)
        if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 200:
            raise ContentPolicyError("删行匹配词不能为空，最多 200 字")
        if not isinstance(replacement, str) or utf16_length(replacement) > 4096:
            raise ContentPolicyError("删行替换内容必须为文字，最多 4096 个 UTF-16 单位")
        if type(enabled) is not bool:
            raise ContentPolicyError("删行启用状态必须为开关")
        settings["line_rules"].append(
            {"pattern": pattern, "replacement": replacement, "enabled": enabled}
        )
    suffix = settings["suffix_text"]
    if not isinstance(suffix, str) or utf16_length(suffix) > 4096:
        raise ContentPolicyError("后缀最多 4096 个 UTF-16 单位；媒体说明总长度最多 1024")
    if settings["suffix_enabled"] and not suffix.strip():
        raise ContentPolicyError("请先填写后缀文案，再启用后缀")
    settings["suffix_entities"] = [
        entity_payload(item) for item in parse_entities(suffix, settings["suffix_entities"])
    ]
    return settings


async def load_content_settings(session: AsyncSession, task_id: int) -> dict[str, Any]:
    row = await session.get(TaskContentSetting, task_id)
    values = {key: getattr(row, key) for key in CONTENT_DEFAULTS} if row else {}
    return validate_content_settings(values)


async def save_content_settings(
    session: AsyncSession, task_id: int, payload: object
) -> dict[str, Any]:
    if await session.get(RelayTask, task_id) is None:
        raise ContentPolicyError("任务不存在")
    if not isinstance(payload, dict):
        raise ContentPolicyError("内容配置必须为对象")
    settings = validate_content_settings(
        {**await load_content_settings(session, task_id), **payload}
    )
    row = await session.get(TaskContentSetting, task_id)
    if row is None:
        row = TaskContentSetting(task_id=task_id)
        session.add(row)
    for key, value in settings.items():
        setattr(row, key, value)
    await session.flush()
    return settings


def _contains(text: str, word: str, ignore_case: bool) -> bool:
    return word.casefold() in text.casefold() if ignore_case else word in text


def _utf16_boundaries(text: str) -> dict[int, int]:
    result = {0: 0}
    offset = 0
    for index, character in enumerate(text, 1):
        offset += utf16_length(character)
        result[offset] = index
    return result


def _entity_text(text: str, entity: TextEntity) -> str | None:
    boundaries = _utf16_boundaries(text)
    start, stop = boundaries.get(entity.offset), boundaries.get(entity.offset + entity.length)
    if start is None or stop is None or stop <= start:
        return None
    return text[start:stop]


def _is_telegram_link(value: str) -> bool:
    value = value.strip().rstrip(".,;:!?)]}，。；：！？）】》")
    try:
        parsed = urlsplit(value if "://" in value else "https://" + value.lstrip("/"))
        if parsed.scheme.lower() == "tg":
            return True
        return (
            parsed.scheme.lower() in {"http", "https"}
            and (parsed.hostname or "").lower() in TELEGRAM_LINK_HOSTS
        )
    except ValueError:
        return False


def _contains_blocked_link(text: str, entities: list[TextEntity]) -> bool:
    if any(not _is_telegram_link(match.group()) for match in LINK_TOKEN_PATTERN.finditer(text)):
        return True
    for entity in entities:
        if entity.kind == "MessageEntityTextUrl":
            value = entity.data.get("url")
        elif entity.kind == "MessageEntityUrl":
            value = _entity_text(text, entity)
        else:
            continue
        if not isinstance(value, str) or not _is_telegram_link(value):
            return True
    return False


def filter_batch_reason(batch: MessageBatch, settings: dict[str, Any]) -> str | None:
    # Check each original caption independently; concatenating could invent a word at a boundary.
    texts = [message.text or "" for message in batch.messages]
    if settings["block_links"] and any(
        _contains_blocked_link(text, message.entities)
        for text, message in zip(texts, batch.messages, strict=True)
    ):
        return "来源帖子含链接，已按屏蔽链接规则跳过"
    mode = settings["filter_mode"]
    if mode == "block":
        for word in settings["blocked_words"]:
            if any(_contains(text, word, settings["ignore_case"]) for text in texts):
                return f"来源帖子命中屏蔽词：{word}"
    elif mode == "trigger" and not any(
        _contains(text, word, settings["ignore_case"])
        for text in texts
        for word in settings["trigger_words"]
    ):
        return "来源帖子未命中任何触发词，已跳过"
    return None


def _map_boundary(position: int, edits: list[tuple[int, int, int]], *, end: bool) -> int:
    delta = 0
    for start, stop, size in edits:
        if position < start:
            break
        if position == start:
            return start + delta
        if position <= stop:
            return start + delta + (size if position == stop or end else 0)
        delta += size - (stop - start)
    return position + delta


def replace_lines(
    text: str | None, entities: list[TextEntity], settings: dict[str, Any]
) -> tuple[str | None, list[TextEntity]]:
    if text is None or not settings["line_rules"]:
        return text, list(entities)
    edits: list[tuple[int, int, int]] = []
    chunks = []
    offset = 0
    for segment in text.splitlines(keepends=True):
        value = segment
        for rule in settings["line_rules"]:
            if rule["enabled"] and _contains(segment, rule["pattern"], settings["ignore_case"]):
                value = rule["replacement"]
                if value and segment.endswith("\r\n"):
                    value += "\r\n"
                elif value and segment.endswith(("\n", "\r")):
                    value += segment[-1]
                break
        size = utf16_length(segment)
        if value != segment:
            edits.append((offset, offset + size, utf16_length(value)))
        chunks.append(value)
        offset += size
    mapped = []
    for entity in entities:
        if entity.kind in {
            CUSTOM_EMOJI_KIND,
            "MessageEntityTextUrl",
            "MessageEntityUrl",
            "MessageEntityMention",
            "MessageEntityMentionName",
            "InputMessageEntityMentionName",
            "MessageEntityEmail",
            "MessageEntityPhone",
            "MessageEntityBotCommand",
            "MessageEntityHashtag",
            "MessageEntityCashtag",
        } and any(
            entity.offset < stop and entity.offset + entity.length > start
            for start, stop, _ in edits
        ):
            # New line content must not inherit an old hyperlink, mention or inline emoji.
            continue
        start = _map_boundary(entity.offset, edits, end=False)
        stop = _map_boundary(entity.offset + entity.length, edits, end=True)
        if stop > start:
            mapped.append(
                replace(entity, offset=start, length=stop - start, data=dict(entity.data))
            )
    result = "".join(chunks)
    validate_custom_emoji_entities(result, mapped)
    return result, mapped


def remove_mentions(
    text: str | None, entities: list[TextEntity]
) -> tuple[str | None, list[TextEntity]]:
    if text is None:
        return text, list(entities)
    boundaries = _utf16_boundaries(text)
    ranges = []
    for entity in entities:
        if entity.kind not in MENTION_KINDS:
            continue
        start, stop = entity.offset, entity.offset + entity.length
        if start not in boundaries or stop not in boundaries or stop <= start:
            raise ContentPolicyError("用户名实体位置无效或未对齐 UTF-16")
        ranges.append((start, stop))
    protected = [
        (entity.offset, entity.offset + entity.length)
        for entity in entities
        if entity.kind in {"MessageEntityUrl", "MessageEntityEmail", CUSTOM_EMOJI_KIND}
    ]
    for pattern in (LINK_TOKEN_PATTERN, EMAIL_PATTERN):
        protected.extend(
            (utf16_length(text[: match.start()]), utf16_length(text[: match.end()]))
            for match in pattern.finditer(text)
        )
    for match in MENTION_PATTERN.finditer(text):
        start, stop = utf16_length(text[: match.start()]), utf16_length(text[: match.end()])
        if not any(start < end and stop > begin for begin, end in protected):
            ranges.append((start, stop))
    merged: list[tuple[int, int]] = []
    for start, stop in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], stop))
        else:
            merged.append((start, stop))
    if not merged:
        return text, list(entities)
    chunks = []
    cursor = 0
    for start, stop in merged:
        chunks.append(text[cursor : boundaries[start]])
        cursor = boundaries[stop]
    chunks.append(text[cursor:])
    edits = [(start, stop, 0) for start, stop in merged]
    mapped = []
    for entity in entities:
        start = _map_boundary(entity.offset, edits, end=False)
        stop = _map_boundary(entity.offset + entity.length, edits, end=True)
        if stop > start:
            mapped.append(
                replace(entity, offset=start, length=stop - start, data=dict(entity.data))
            )
    result = "".join(chunks)
    validate_custom_emoji_entities(result, mapped)
    return result, mapped


def apply_content_policy(
    batch: MessageBatch, settings: dict[str, Any], rules: list[ReplacementRule]
) -> ContentTransform:
    reason = filter_batch_reason(batch, settings)
    if reason:
        return ContentTransform(batch, reason)
    messages = []
    for message in batch.messages:
        text, entities = replace_lines(message.text, message.entities, settings)
        text, entities = apply_replacements_with_entities(text, entities, rules)
        updated_entities = []
        for entity in entities:
            data = dict(entity.data)
            if entity.kind == "MessageEntityTextUrl" and isinstance(data.get("url"), str):
                url = apply_replacements(data["url"], rules)
                if not url:
                    continue
                data["url"] = url
            updated_entities.append(replace(entity, data=data))
        if settings["remove_mentions"]:
            text, updated_entities = remove_mentions(text, updated_entities)
        messages.append(replace(message, text=text, entities=updated_entities))
    if settings["suffix_enabled"] and messages:
        index = next((i for i, message in enumerate(messages) if message.text), 0)
        message = messages[index]
        original = message.text or ""
        separator = (
            ""
            if not original or original.endswith("\n\n")
            else ("\n" if original.endswith("\n") else "\n\n")
        )
        prefix = original + separator
        suffix_entities = parse_entities(settings["suffix_text"], settings["suffix_entities"])
        entities = list(message.entities) + [
            replace(entity, offset=entity.offset + utf16_length(prefix))
            for entity in suffix_entities
        ]
        messages[index] = replace(message, text=prefix + settings["suffix_text"], entities=entities)
    transformed = MessageBatch(batch.task_id, batch.source_chat_id, messages).ordered()
    if messages and all(
        (not message.text or (settings["remove_mentions"] and not message.text.strip()))
        and message.media is None
        for message in messages
    ):
        return ContentTransform(transformed, "内容处理后没有可发送的文字，已跳过")
    changed_policy = bool(settings["suffix_enabled"] or settings["line_rules"])
    for message in messages:
        validate_custom_emoji_entities(message.text or "", message.entities)
        source = next(item for item in batch.messages if item.message_id == message.message_id)
        if changed_policy or message.text != source.text:
            limit = 1024 if message.media is not None else 4096
            if utf16_length(message.text or "") > limit:
                raise ContentPolicyError(
                    f"处理后{'媒体说明' if message.media else '文字'}超出 {limit} 个 UTF-16 单位；"
                    "请缩短后缀或替换内容，系统不会截断帖子"
                )
    return ContentTransform(transformed)
