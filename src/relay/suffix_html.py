from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.entities import html5
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from relay.domain import TextEntity
from relay.rules import CustomEmojiInvariantError, validate_custom_emoji_entities

MAX_SUFFIX_UNITS = 4000
MAX_SOURCE_UNITS = 16000
MAX_ENTITIES = 256
MAX_NESTING = 32

_STYLE_TAGS = {
    "b": "MessageEntityBold",
    "strong": "MessageEntityBold",
    "i": "MessageEntityItalic",
    "em": "MessageEntityItalic",
    "u": "MessageEntityUnderline",
    "ins": "MessageEntityUnderline",
    "s": "MessageEntityStrike",
    "strike": "MessageEntityStrike",
    "del": "MessageEntityStrike",
}
_START_TAG = re.compile(
    r"<[a-z][a-z0-9-]*(?:\s+[a-z][a-z0-9-]*"
    r"(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'))?)*\s*>",
    re.IGNORECASE,
)
_END_TAG = re.compile(r"</[a-z][a-z0-9-]*\s*>", re.IGNORECASE)
_LANGUAGE = re.compile(r"language-([a-zA-Z0-9_+.-]{1,64})\Z")
_DECIMAL_ID = re.compile(r"[0-9]+\Z")


class SuffixHtmlError(ValueError):
    """The suffix cannot be represented safely as Telegram text and entities."""


def _utf16_length(value: str) -> int:
    try:
        return len(value.encode("utf-16-le")) // 2
    except UnicodeEncodeError as exc:
        raise SuffixHtmlError("后缀包含无效的 Unicode 字符") from exc


def _validate_url(value: str) -> str:
    if not value or any(
        character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value
    ):
        raise SuffixHtmlError("后缀超链接不能为空或包含空白、控制字符")
    if any(character in value for character in '\\<>"'):
        raise SuffixHtmlError("后缀超链接包含不合法字符")
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https", "tg", "mailto"}:
            raise SuffixHtmlError("后缀超链接仅支持 http、https、tg 或 mailto 地址")
        if parsed.scheme.lower() == "mailto":
            if (
                parsed.netloc
                or parsed.path.count("@") != 1
                or not all(parsed.path.split("@"))
                or parsed.query
                or parsed.fragment
            ):
                raise SuffixHtmlError("后缀 mailto 超链接必须是有效的邮箱地址")
            return value
        hostname = parsed.hostname
        if not hostname or parsed.username is not None or parsed.password is not None:
            raise SuffixHtmlError("后缀超链接必须包含有效主机，不能带登录凭据")
        # Accessing .port validates malformed/out-of-range ports without making a request.
        _ = parsed.port
        if parsed.scheme.lower() == "tg":
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", hostname):
                raise SuffixHtmlError("后缀 tg 超链接的操作名称不合法")
        elif ":" not in hostname:  # IPv6 literals are validated by urlsplit.
            labels = hostname.rstrip(".").encode("idna").decode("ascii").split(".")
            if any(
                not label
                or len(label) > 63
                or not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?", label)
                for label in labels
            ):
                raise SuffixHtmlError("后缀超链接的主机名称不合法")
    except (UnicodeError, ValueError) as exc:
        if isinstance(exc, SuffixHtmlError):
            raise
        raise SuffixHtmlError("后缀超链接地址不合法") from exc
    return value


@dataclass(slots=True)
class _OpenTag:
    tag: str
    kind: str | None
    offset: int
    data: dict[str, Any] = field(default_factory=dict)
    has_code_child: bool = False


class _SuffixParser(HTMLParser):
    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=False)
        self.source = source
        self.parts: list[str] = []
        self.stack: list[_OpenTag] = []
        self.entities: list[TextEntity] = []
        self.position = 0
        self.opened_entities = 0
        self.line_starts = [0]
        self.line_starts.extend(match.end() for match in re.finditer("\n", source))

    def _remaining_source(self) -> str:
        line, column = self.getpos()
        return self.source[self.line_starts[line - 1] + column :]

    def _append(self, value: str) -> None:
        if "\x00" in value:
            raise SuffixHtmlError("后缀不能包含空字符")
        self.position += _utf16_length(value)
        if self.position > MAX_SUFFIX_UNITS:
            raise SuffixHtmlError("转换后的后缀最多为 4000 个 UTF-16 字符单位")
        self.parts.append(value)

    def handle_data(self, data: str) -> None:
        # HTMLParser otherwise treats incomplete/invalid markup as ordinary text.
        if "<" in data:
            raise SuffixHtmlError("后缀 HTML 标签不完整；文本中的 < 请写成 &lt;")
        self._append(data)

    def handle_entityref(self, name: str) -> None:
        if not self._remaining_source().startswith(f"&{name};"):
            raise SuffixHtmlError("后缀 HTML 转义符必须以分号结束")
        decoded = html5.get(f"{name};")
        if decoded is None:
            raise SuffixHtmlError(f"后缀包含未知 HTML 转义符 &{name};")
        self._append(decoded)

    def handle_charref(self, name: str) -> None:
        if not self._remaining_source().startswith(f"&#{name};"):
            raise SuffixHtmlError("后缀 HTML 数字转义符必须以分号结束")
        try:
            number = int(name[1:], 16) if name[:1].lower() == "x" else int(name, 10)
            if number <= 0 or number > 0x10FFFF or 0xD800 <= number <= 0xDFFF:
                raise ValueError
        except ValueError as exc:
            raise SuffixHtmlError("后缀 HTML 数字转义符不是有效 Unicode 字符") from exc
        self._append(chr(number))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        raw = self.get_starttag_text()
        if raw is None or not _START_TAG.fullmatch(raw):
            raise SuffixHtmlError("后缀 HTML 标签格式不合法，属性值需要用引号括起来")
        if len(self.stack) >= MAX_NESTING:
            raise SuffixHtmlError("后缀 HTML 标签嵌套过深")
        if len({name for name, _ in attrs}) != len(attrs):
            raise SuffixHtmlError(f"后缀 <{tag}> 标签包含重复属性")
        attributes = dict(attrs)
        kind: str | None
        data: dict[str, Any] = {}
        parent = self.stack[-1] if self.stack else None
        if parent and parent.tag == "tg-emoji":
            raise SuffixHtmlError("自定义表情标签中只能填写一个备用表情")
        if any(item.tag in {"pre", "code"} for item in self.stack):
            if tag != "code" or not parent or parent.tag != "pre":
                raise SuffixHtmlError("code/pre 标签内不能嵌套其他格式标签")
        if tag in _STYLE_TAGS:
            self._require_attrs(tag, attributes, set())
            kind = _STYLE_TAGS[tag]
        elif tag == "a":
            self._require_attrs(tag, attributes, {"href"})
            if any(item.tag == "a" for item in self.stack):
                raise SuffixHtmlError("后缀超链接不能相互嵌套")
            href = attributes.get("href")
            if not isinstance(href, str):
                raise SuffixHtmlError("后缀 <a> 标签必须填写 href 超链接")
            kind = "MessageEntityTextUrl"
            data = {"url": _validate_url(href)}
        elif tag == "pre":
            self._require_attrs(tag, attributes, set())
            if self.stack:
                raise SuffixHtmlError("pre 标签不能嵌套在其他格式标签中")
            kind = "MessageEntityPre"
            data = {"language": ""}
        elif tag == "code":
            if parent and parent.tag == "pre":
                if parent.has_code_child:
                    raise SuffixHtmlError("pre 标签中只能使用一个 code 语言标签")
                parent.has_code_child = True
                self._require_attrs(tag, attributes, {"class"})
                language = attributes.get("class")
                if language is not None:
                    match = _LANGUAGE.fullmatch(language)
                    if match is None:
                        raise SuffixHtmlError("pre/code 的 class 请使用 language-python 等语言格式")
                    parent.data["language"] = match.group(1)
                kind = None
            else:
                self._require_attrs(tag, attributes, set())
                if self.stack:
                    raise SuffixHtmlError("code 标签不能嵌套在其他格式标签中")
                kind = "MessageEntityCode"
        elif tag == "tg-spoiler":
            self._require_attrs(tag, attributes, set())
            kind = "MessageEntitySpoiler"
        elif tag == "span":
            self._require_attrs(tag, attributes, {"class"})
            if attributes.get("class") != "tg-spoiler":
                raise SuffixHtmlError('后缀 span 标签仅支持 class="tg-spoiler"')
            kind = "MessageEntitySpoiler"
        elif tag == "tg-emoji":
            self._require_attrs(tag, attributes, {"emoji-id"})
            document_id = attributes.get("emoji-id")
            if (
                not isinstance(document_id, str)
                or not _DECIMAL_ID.fullmatch(document_id)
                or len(document_id.lstrip("0")) > 19
                or not 0 < int(document_id) <= (1 << 63) - 1
            ):
                raise SuffixHtmlError("自定义表情 emoji-id 必须为正整数且在 Telegram ID 范围内")
            kind = "MessageEntityCustomEmoji"
            data = {"document_id": int(document_id)}
        elif tag == "blockquote":
            self._require_attrs(tag, attributes, {"expandable"})
            if attributes.get("expandable") not in {None, ""}:
                raise SuffixHtmlError("blockquote 的 expandable 是无值属性")
            if any(item.tag == "blockquote" for item in self.stack):
                raise SuffixHtmlError("blockquote 标签不能相互嵌套")
            kind = "MessageEntityBlockquote"
            data = {"collapsed": "expandable" in attributes}
        else:
            raise SuffixHtmlError(f"后缀不支持 <{tag}> 标签，请使用 Telegram 文字格式标签")
        if kind is not None:
            self.opened_entities += 1
            if self.opened_entities > MAX_ENTITIES:
                raise SuffixHtmlError("后缀最多包含 256 个格式标签")
        self.stack.append(_OpenTag(tag, kind, self.position, data))

    @staticmethod
    def _require_attrs(tag: str, attributes: dict[str, str | None], allowed: set[str]) -> None:
        if set(attributes) - allowed:
            raise SuffixHtmlError(f"后缀 <{tag}> 标签包含不支持的属性")
        if any(value is None for name, value in attributes.items() if name != "expandable"):
            raise SuffixHtmlError(f"后缀 <{tag}> 标签的属性必须有值")

    def handle_endtag(self, tag: str) -> None:
        if _END_TAG.match(self._remaining_source()) is None:
            raise SuffixHtmlError("后缀 HTML 结束标签格式不合法")
        if not self.stack or self.stack[-1].tag != tag:
            raise SuffixHtmlError(f"后缀 </{tag}> 标签没有对应开头，或标签闭合顺序错误")
        opened = self.stack.pop()
        length = self.position - opened.offset
        if length <= 0:
            raise SuffixHtmlError(f"后缀 <{tag}> 标签中不能为空")
        if opened.kind is not None:
            self.entities.append(TextEntity(opened.kind, opened.offset, length, opened.data))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        raise SuffixHtmlError("后缀不支持自闭合标签；换行请直接输入回车")

    def handle_comment(self, data: str) -> None:
        raise SuffixHtmlError("后缀不支持 HTML 注释")

    def handle_decl(self, decl: str) -> None:
        raise SuffixHtmlError("后缀不支持 HTML 文档声明")

    def unknown_decl(self, data: str) -> None:
        raise SuffixHtmlError("后缀不支持 HTML 特殊声明")

    def handle_pi(self, data: str) -> None:
        raise SuffixHtmlError("后缀不支持 HTML 处理指令")


def parse_suffix_html(value: str) -> tuple[str, list[TextEntity]]:
    """Parse a strict Telegram HTML fragment without evaluating HTML or fetching links.

    The returned text is ready for the shared content-policy length validation. Entity
    offsets and lengths use UTF-16 units; custom emoji IDs remain exact Python integers.
    No HTML document, script, CSS, or arbitrary web element is accepted.
    """
    if not isinstance(value, str):
        raise SuffixHtmlError("HTML 后缀必须为文本")
    if _utf16_length(value) > MAX_SOURCE_UNITS:
        raise SuffixHtmlError("后缀 HTML 源码最多为 16000 个 UTF-16 字符单位")
    parser = _SuffixParser(value)
    try:
        parser.feed(value)
        parser.close()
    except SuffixHtmlError:
        raise
    except (ValueError, AssertionError) as exc:
        raise SuffixHtmlError("后缀 HTML 标签或字符格式不合法") from exc
    if parser.stack:
        raise SuffixHtmlError(f"后缀 <{parser.stack[-1].tag}> 标签没有闭合")
    text = "".join(parser.parts)
    entities = sorted(parser.entities, key=lambda item: (item.offset, -item.length, item.kind))
    try:
        validate_custom_emoji_entities(text, entities)
    except CustomEmojiInvariantError as exc:
        raise SuffixHtmlError("自定义表情必须包含一个完整、可见的备用表情") from exc
    return text, entities
