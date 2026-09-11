from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from telethon.tl.types import MessageEntityCustomEmoji

from relay.admin_web import _DASHBOARD_HTML
from relay.bot_ui import task_settings_keyboard
from relay.domain import MediaRef, MessageBatch, RuleKind, SourceMessage, TextEntity
from relay.queueing import deserialize_message, serialize_message
from relay.rules import (
    CustomEmojiInvariantError,
    InvalidRule,
    ReplacementRule,
    apply_replacements,
    apply_replacements_with_entities,
    custom_emoji_signature,
    validate_rule,
)
from relay.telegram_gateway import TelethonGateway


def u16(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def custom_entity(text: str, glyph: str, document_id: int) -> TextEntity:
    start = text.index(glyph)
    return TextEntity(
        "MessageEntityCustomEmoji",
        u16(text[:start]),
        u16(glyph),
        {"document_id": document_id},
    )


def test_replacement_around_custom_emoji_preserves_identity_and_moves_offset() -> None:
    text = "Buy 👉 😀 @old"
    entity = custom_entity(text, "😀", 900000000000000001)
    replaced, entities = apply_replacements_with_entities(
        text,
        [entity],
        [
            ReplacementRule(RuleKind.PLAIN, "Buy", "购买"),
            ReplacementRule(RuleKind.PLAIN, "@old", "@new_account"),
        ],
    )

    assert replaced == "购买 👉 😀 @new_account"
    assert custom_emoji_signature(replaced, entities) == [
        {"document_id": 900000000000000001, "fallback": "😀"}
    ]
    assert entities[0].offset == u16("购买 👉 ")


def test_replacement_that_touches_custom_emoji_is_skipped() -> None:
    text = "A😀B"
    entity = custom_entity(text, "😀", 91)
    replaced, entities = apply_replacements_with_entities(
        text,
        [entity],
        [ReplacementRule(RuleKind.REGEX, r"A😀|😀B|😀", "X")],
    )

    assert replaced == text
    assert entities == [entity]


def test_zero_width_regex_is_rejected_before_it_can_shift_custom_emoji() -> None:
    rule = ReplacementRule(RuleKind.REGEX, r"^", "X")
    with pytest.raises(InvalidRule, match="zero-width"):
        validate_rule(rule)


def test_invalid_regex_backreference_is_rejected_at_save_time() -> None:
    rule = ReplacementRule(RuleKind.REGEX, r"(a)", r"\2")
    with pytest.raises(InvalidRule, match="group reference"):
        validate_rule(rule)


def test_pathological_regex_is_bounded_by_timeout() -> None:
    rule = ReplacementRule(RuleKind.REGEX, r"(a+)+$", "X")
    with pytest.raises(InvalidRule, match="timed out"):
        apply_replacements("a" * 50_000 + "!", [rule])


def test_two_hundred_user_created_custom_emoji_keep_document_order() -> None:
    glyphs = ["😀"] * 200
    body = " ".join(glyphs)
    text = f"old {body} tail"
    entities: list[TextEntity] = []
    cursor = len("old ")
    for index, glyph in enumerate(glyphs):
        entities.append(
            TextEntity(
                "MessageEntityCustomEmoji",
                u16(text[:cursor]),
                u16(glyph),
                {"document_id": 10_000 + index},
            )
        )
        cursor += len(glyph) + (1 if index < len(glyphs) - 1 else 0)

    replaced, mapped = apply_replacements_with_entities(
        text,
        entities,
        [ReplacementRule(RuleKind.PLAIN, "old", "new-long-prefix")],
    )

    assert replaced is not None and replaced.startswith("new-long-prefix ")
    assert [item["document_id"] for item in custom_emoji_signature(replaced, mapped)] == [
        10_000 + index for index in range(200)
    ]


def test_malformed_custom_emoji_is_rejected_before_send() -> None:
    with pytest.raises(CustomEmojiInvariantError, match="document_id"):
        apply_replacements_with_entities(
            "😀",
            [TextEntity("MessageEntityCustomEmoji", 0, 2, {})],
            [],
        )


def test_multi_codepoint_fallback_emoji_is_accepted_as_one_grapheme() -> None:
    text = "❤️"
    replaced, entities = apply_replacements_with_entities(
        text,
        [TextEntity("MessageEntityCustomEmoji", 0, u16(text), {"document_id": 777})],
        [],
    )
    assert replaced == text
    assert custom_emoji_signature(replaced, entities)[0]["fallback"] == text


def test_gateway_rebuilds_telethon_custom_emoji_entity() -> None:
    entity = TextEntity(
        "MessageEntityCustomEmoji",
        3,
        2,
        {"document_id": 1234567890123456789},
    )
    converted = TelethonGateway._to_telethon_entities([entity])

    assert converted == [MessageEntityCustomEmoji(3, 2, document_id=1234567890123456789)]


def test_custom_emoji_survives_durable_queue_round_trip() -> None:
    original = SourceMessage(
        -1001,
        7,
        datetime(2026, 9, 9, tzinfo=UTC),
        text="😀",
        entities=[custom_entity("😀", "😀", 778899)],
    )

    restored = deserialize_message(serialize_message(original))

    assert restored.text == "😀"
    assert restored.entities == original.entities


def test_sticker_metadata_survives_durable_queue_round_trip() -> None:
    attributes = [
        {
            "kind": "DocumentAttributeSticker",
            "alt": "😀",
            "stickerset_short_name": "member_pack",
        }
    ]
    original = SourceMessage(
        -1001,
        8,
        datetime(2026, 9, 9, tzinfo=UTC),
        media=MediaRef("snapshot", "C:/snapshot/8.webp", "image/webp", 1234, attributes),
    )

    restored = deserialize_message(serialize_message(original))

    assert restored.media is not None
    assert restored.media.size_bytes == 1234
    assert restored.media.attributes == attributes
    converted = TelethonGateway._to_telethon_media_attributes(attributes)
    assert type(converted[0]).__name__ == "DocumentAttributeSticker"


class RecordingTelegramClient:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, list[object] | None]] = []

    async def send_message(self, target: int, text: str, *, formatting_entities=None):
        self.sent.append((target, text, formatting_entities))
        return SimpleNamespace(id=8001)


class PremiumTelegramClient:
    def __init__(self, premium: bool) -> None:
        self.premium = premium
        self.calls = 0

    async def get_me(self):
        self.calls += 1
        return SimpleNamespace(premium=self.premium)


@pytest.mark.asyncio
async def test_text_post_is_reposted_without_forward_header_with_custom_emoji() -> None:
    client = RecordingTelegramClient()
    gateway = object.__new__(TelethonGateway)
    gateway.client = client
    text = "Buy 😀 @new"
    message = SourceMessage(
        -1001,
        9,
        datetime(2026, 9, 9, tzinfo=UTC),
        text=text,
        entities=[custom_entity(text, "😀", 445566)],
    )

    target_ids = await gateway.send_batch(-2001, MessageBatch(1, -1001, [message]))

    assert target_ids == [8001]
    assert len(client.sent) == 1
    target, sent_text, entities = client.sent[0]
    assert (target, sent_text) == (-2001, text)
    assert entities == [MessageEntityCustomEmoji(4, 2, document_id=445566)]


@pytest.mark.asyncio
async def test_gateway_reads_and_caches_sender_premium_status() -> None:
    client = PremiumTelegramClient(True)
    gateway = object.__new__(TelethonGateway)
    gateway.client = client
    gateway._premium_cache = None

    assert await gateway.account_is_premium() is True
    assert await gateway.account_is_premium() is True
    assert client.calls == 1


def test_bot_and_web_expose_custom_emoji_protection() -> None:
    markup = task_settings_keyboard(7)
    buttons = [button for row in markup.inline_keyboard for button in row]

    assert any(button.text == "✨ 自定义表情搬运" for button in buttons)
    assert any(button.callback_data == "task:custom_emoji:7" for button in buttons)
    assert "搬运账号会员" in _DASHBOARD_HTML
    assert "自定义表情" in _DASHBOARD_HTML
