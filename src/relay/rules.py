from __future__ import annotations

import re as stdlib_re
from dataclasses import dataclass
from re import _parser as re_parser  # type: ignore[attr-defined]

import regex

from relay.domain import RuleKind, TextEntity

CUSTOM_EMOJI_KIND = "MessageEntityCustomEmoji"
REGEX_TIMEOUT_SECONDS = 0.05
MAX_PATTERN_LENGTH = 500
MAX_REPLACEMENT_LENGTH = 4000


@dataclass(slots=True, frozen=True)
class ReplacementRule:
    kind: RuleKind
    pattern: str
    replacement: str
    ignore_case: bool = True
    priority: int = 0
    enabled: bool = True


class InvalidRule(ValueError):
    pass


class CustomEmojiInvariantError(ValueError):
    """The source or transformed message cannot preserve a custom emoji entity exactly."""


def validate_rule(rule: ReplacementRule) -> None:
    if not rule.pattern:
        raise InvalidRule("pattern must not be empty")
    if len(rule.pattern) > MAX_PATTERN_LENGTH:
        raise InvalidRule(f"pattern must not exceed {MAX_PATTERN_LENGTH} characters")
    if len(rule.replacement) > MAX_REPLACEMENT_LENGTH:
        raise InvalidRule(f"replacement must not exceed {MAX_REPLACEMENT_LENGTH} characters")
    if rule.kind is RuleKind.REGEX:
        try:
            flags = stdlib_re.IGNORECASE if rule.ignore_case else 0
            compiled = stdlib_re.compile(rule.pattern, flags)
            # parse_template validates numbered/named backreferences even when the pattern does
            # not match the validation input. Keeping stdlib syntax also avoids engine drift.
            re_parser.parse_template(rule.replacement, compiled)
            if compiled.search("") is not None:
                raise InvalidRule("zero-width regular expressions are not allowed")
        except (stdlib_re.error, KeyError, IndexError) as exc:
            raise InvalidRule(str(exc)) from exc


def apply_replacements(text: str | None, rules: list[ReplacementRule]) -> str | None:
    """Apply enabled rules to message text/caption only, in stable priority order."""
    if text is None:
        return None

    result = text
    for rule in sorted((rule for rule in rules if rule.enabled), key=lambda item: item.priority):
        validate_rule(rule)
        pattern = _compile_rule(rule)
        matches = _find_matches(pattern, result)
        if any(match.start() == match.end() for match in matches):
            raise InvalidRule("zero-width replacement matches are not allowed")
        chunks: list[str] = []
        cursor = 0
        for match in matches:
            chunks.append(result[cursor : match.start()])
            chunks.append(
                rule.replacement if rule.kind is RuleKind.PLAIN else match.expand(rule.replacement)
            )
            cursor = match.end()
        chunks.append(result[cursor:])
        result = "".join(chunks)
    return result


def apply_replacements_with_entities(
    text: str | None,
    entities: list[TextEntity],
    rules: list[ReplacementRule],
) -> tuple[str | None, list[TextEntity]]:
    """Replace text while treating custom emoji spans as immutable UTF-16 ranges."""
    if text is None:
        return None, list(entities)
    result = text
    mapped = list(entities)
    validate_custom_emoji_entities(result, mapped)
    for rule in sorted((item for item in rules if item.enabled), key=lambda item: item.priority):
        validate_rule(rule)
        pattern = _compile_rule(rule)
        protected = _custom_emoji_ranges(mapped)
        matches = [
            match
            for match in _find_matches(pattern, result)
            if not _match_overlaps_utf16_ranges(result, match.start(), match.end(), protected)
        ]
        if any(match.start() == match.end() for match in matches):
            raise InvalidRule("zero-width replacement matches are not allowed")
        if not matches:
            continue
        chunks: list[str] = []
        replacements: list[tuple[int, int, int]] = []
        cursor = 0
        for match in matches:
            chunks.append(result[cursor : match.start()])
            replacement = (
                rule.replacement if rule.kind is RuleKind.PLAIN else match.expand(rule.replacement)
            )
            chunks.append(replacement)
            replacements.append(
                (
                    _utf16_length(result[: match.start()]),
                    _utf16_length(result[: match.end()]),
                    _utf16_length(replacement),
                )
            )
            cursor = match.end()
        chunks.append(result[cursor:])
        mapped = [_remap_entity(entity, replacements) for entity in mapped]
        mapped = [entity for entity in mapped if entity.length > 0]
        result = "".join(chunks)
        validate_custom_emoji_entities(result, mapped)
    return result, mapped


def custom_emoji_signature(text: str | None, entities: list[TextEntity]) -> list[dict[str, object]]:
    """Return the ordered identity and fallback glyph of every inline custom emoji."""
    value = text or ""
    boundaries = _utf16_boundaries(value)
    signature: list[dict[str, object]] = []
    for entity in sorted(
        (item for item in entities if item.kind == CUSTOM_EMOJI_KIND),
        key=lambda item: (item.offset, item.length),
    ):
        start = boundaries.get(entity.offset)
        end = boundaries.get(entity.offset + entity.length)
        fallback = value[start:end] if start is not None and end is not None else "<invalid-span>"
        signature.append(
            {
                "document_id": entity.data.get("document_id", "<missing>"),
                "fallback": fallback,
            }
        )
    return signature


def validate_custom_emoji_entities(text: str, entities: list[TextEntity]) -> None:
    """Reject malformed custom emoji before Telegram can silently strip or corrupt it."""
    boundaries = _utf16_boundaries(text)
    previous_end = -1
    for entity in sorted(
        (item for item in entities if item.kind == CUSTOM_EMOJI_KIND),
        key=lambda item: (item.offset, item.length),
    ):
        document_id = entity.data.get("document_id")
        if not isinstance(document_id, int) or document_id <= 0:
            raise CustomEmojiInvariantError("custom emoji document_id must be a positive integer")
        if entity.offset < 0 or entity.length <= 0:
            raise CustomEmojiInvariantError("custom emoji offset/length must be positive")
        start = boundaries.get(entity.offset)
        end = boundaries.get(entity.offset + entity.length)
        if start is None or end is None:
            raise CustomEmojiInvariantError("custom emoji span must align to UTF-16 boundaries")
        fallback = text[start:end]
        if not fallback or any(character.isspace() for character in fallback):
            raise CustomEmojiInvariantError("custom emoji must wrap one visible fallback glyph")
        if len(regex.findall(r"\X", fallback)) != 1:
            raise CustomEmojiInvariantError("custom emoji must wrap exactly one fallback grapheme")
        if entity.offset < previous_end:
            raise CustomEmojiInvariantError("custom emoji entities must not overlap")
        previous_end = entity.offset + entity.length


def _utf16_boundaries(value: str) -> dict[int, int]:
    result = {0: 0}
    offset = 0
    for index, character in enumerate(value, start=1):
        offset += _utf16_length(character)
        result[offset] = index
    return result


def _custom_emoji_ranges(entities: list[TextEntity]) -> list[tuple[int, int]]:
    return sorted(
        (entity.offset, entity.offset + entity.length)
        for entity in entities
        if entity.kind == CUSTOM_EMOJI_KIND
    )


def _match_overlaps_utf16_ranges(
    text: str,
    start: int,
    end: int,
    ranges: list[tuple[int, int]],
) -> bool:
    match_start = _utf16_length(text[:start])
    match_end = _utf16_length(text[:end])
    if match_start == match_end:
        return any(
            protected_start < match_start < protected_end
            for protected_start, protected_end in ranges
        )
    return any(
        match_start < protected_end and match_end > protected_start
        for protected_start, protected_end in ranges
    )


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def contains_custom_emoji(entities: list[TextEntity]) -> bool:
    return any(entity.kind == CUSTOM_EMOJI_KIND for entity in entities)


def _compile_rule(rule: ReplacementRule) -> regex.Pattern[str]:
    flags = regex.IGNORECASE if rule.ignore_case else 0
    source = regex.escape(rule.pattern) if rule.kind is RuleKind.PLAIN else rule.pattern
    try:
        return regex.compile(source, flags)
    except regex.error as exc:
        raise InvalidRule(str(exc)) from exc


def _find_matches(pattern: regex.Pattern[str], text: str) -> list[regex.Match[str]]:
    try:
        return list(pattern.finditer(text, timeout=REGEX_TIMEOUT_SECONDS))
    except TimeoutError as exc:
        raise InvalidRule("regular expression execution timed out") from exc


def _map_boundary(
    position: int,
    replacements: list[tuple[int, int, int]],
    *,
    is_end: bool,
) -> int:
    delta = 0
    for old_start, old_end, new_length in replacements:
        if position < old_start:
            break
        new_start = old_start + delta
        if position == old_start:
            return new_start
        if position == old_end:
            return new_start + new_length
        if position < old_end:
            return new_start + (new_length if is_end else 0)
        delta += new_length - (old_end - old_start)
    return position + delta


def _remap_entity(
    entity: TextEntity,
    replacements: list[tuple[int, int, int]],
) -> TextEntity:
    start = _map_boundary(entity.offset, replacements, is_end=False)
    end = _map_boundary(entity.offset + entity.length, replacements, is_end=True)
    return TextEntity(entity.kind, start, max(0, end - start), dict(entity.data))
