from __future__ import annotations

import pytest

from relay.domain import TextEntity
from relay.suffix_html import SuffixHtmlError, parse_suffix_html


def test_reference_video_bold_hyperlink_preserves_utf16_and_whitespace() -> None:
    text, entities = parse_suffix_html(
        '  😀\n<b><a href="https://t.me/example">🔥点击关注</a></b>\n'
    )
    assert text == "  😀\n🔥点击关注\n"
    assert entities == [
        TextEntity("MessageEntityBold", 5, 6),
        TextEntity("MessageEntityTextUrl", 5, 6, {"url": "https://t.me/example"}),
    ]


def test_supported_styles_entities_and_language_pre() -> None:
    text, entities = parse_suffix_html(
        "<strong>粗</strong><em>斜</em><ins>线</ins><del>删</del>"
        '<span class="tg-spoiler">藏</span><tg-spoiler>另</tg-spoiler>'
        "<code>x</code>\n<pre><code class='language-python'>print(&quot;😀&quot;)</code></pre>"
    )
    assert text == '粗斜线删藏另x\nprint("😀")'
    assert entities == [
        TextEntity("MessageEntityBold", 0, 1),
        TextEntity("MessageEntityItalic", 1, 1),
        TextEntity("MessageEntityUnderline", 2, 1),
        TextEntity("MessageEntityStrike", 3, 1),
        TextEntity("MessageEntitySpoiler", 4, 1),
        TextEntity("MessageEntitySpoiler", 5, 1),
        TextEntity("MessageEntityCode", 6, 1),
        TextEntity("MessageEntityPre", 8, 11, {"language": "python"}),
    ]


def test_nested_styles_and_entities_after_decoded_unicode() -> None:
    text, entities = parse_suffix_html("&#x1F600;&amp;<b>中<i>文</i></b>&lt;尾&gt;")
    assert text == "😀&中文<尾>"
    assert entities == [
        TextEntity("MessageEntityBold", 3, 2),
        TextEntity("MessageEntityItalic", 4, 1),
    ]


def test_custom_emoji_document_id_is_exact_and_fallback_is_one_grapheme() -> None:
    document_id = 5368324170671202286
    text, entities = parse_suffix_html(
        f'<b>甲<tg-emoji emoji-id="{document_id}">👩‍💻</tg-emoji>乙</b>'
    )
    assert text == "甲👩‍💻乙"
    custom = next(entity for entity in entities if entity.kind == "MessageEntityCustomEmoji")
    assert custom == TextEntity("MessageEntityCustomEmoji", 1, 5, {"document_id": document_id})
    assert isinstance(custom.data["document_id"], int)
    assert custom.data["document_id"] != int(float(document_id))


@pytest.mark.parametrize(
    "html",
    [
        "<b>未闭合",
        "<b>x</i>",
        "<b><i>x</b></i>",
        "</b>",
        "<b>x</b unexpected>",
        "<b>x</b",
        "<b>x<",
        "<b></b>",
        "<br>",
        "<br/>",
        "<div>x</div>",
        "<script>alert(1)</script>",
        '<b onclick="anything()">x</b>',
        "<a href=https://example.com>x</a>",
        '<a href="https://example.com" href="https://other.example">x</a>',
        "<a>x</a>",
        '<span class="other">x</span>',
        "<!--hidden-->x",
        "<!DOCTYPE html>x",
        "<![CDATA[x]]>",
        "<?processing instruction?>",
        "&unknown;",
        "&amp ",
        "&#x1F600 ",
        "&#0;",
        "&#xD800;",
        "&#x110000;",
        "x\x00",
        "x\ud800",
        "<code><b>x</b></code>",
        "<b><code>x</code></b>",
        "<pre><i>x</i></pre>",
        '<code class="language-python">x</code>',
        '<pre><code class="python">x</code></pre>',
        '<pre><code class="language-python">p</code><code class="language-js">j</code></pre>',
        '<a href="https://example.com"><a href="https://example.com">x</a></a>',
        '<tg-emoji emoji-id="0">😀</tg-emoji>',
        '<tg-emoji emoji-id="9223372036854775808">😀</tg-emoji>',
        '<tg-emoji emoji-id="5368324170671202286.0">😀</tg-emoji>',
        '<tg-emoji emoji-id="123">😀😀</tg-emoji>',
        '<tg-emoji emoji-id="123"> </tg-emoji>',
        '<tg-emoji emoji-id="123"><b>😀</b></tg-emoji>',
    ],
)
def test_invalid_fragments_raise_instead_of_silently_losing_format(html: str) -> None:
    with pytest.raises(SuffixHtmlError):
        parse_suffix_html(html)


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,bad",
        "file:///tmp/secret",
        "//example.com/path",
        "example.com/path",
        "https://",
        "https://user:password@example.com/",
        "https://example.com:99999/",
        "https://-invalid.example/",
        "https://example..com/",
        "https://example.com/with space",
        "https://example.com\\other",
        "https://example.com/\x7f",
        "mailto:invalid",
    ],
)
def test_invalid_link_targets_are_rejected_without_fetching(url: str) -> None:
    with pytest.raises(SuffixHtmlError):
        parse_suffix_html(f'<a href="{url}">文字</a>')


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/path?q=1&amp;x=2",
        "http://127.0.0.1:8080/",
        "https://[::1]:8080/",
        "https://例子.中国/内容",
        "tg://user?id=123",
        "tg://msg_url?url=https%3A%2F%2Fexample.com",
        "mailto:person@example.com",
    ],
)
def test_valid_link_targets_are_preserved(url: str) -> None:
    text, entities = parse_suffix_html(f'<a href="{url}">文字</a>')
    assert text == "文字"
    assert entities == [
        TextEntity("MessageEntityTextUrl", 0, 2, {"url": url.replace("&amp;", "&")})
    ]


def test_empty_plain_suffix_can_clear_content() -> None:
    assert parse_suffix_html("") == ("", [])
    assert parse_suffix_html("plain\n文本") == ("plain\n文本", [])


def test_limits_count_decoded_utf16_without_slicing_surrogate_pairs() -> None:
    assert parse_suffix_html("😀" * 2000) == ("😀" * 2000, [])
    with pytest.raises(SuffixHtmlError, match="4000"):
        parse_suffix_html("😀" * 2000 + "a")
    with pytest.raises(SuffixHtmlError, match="16000"):
        parse_suffix_html("&#65;" * 3201)
    with pytest.raises(SuffixHtmlError, match="256"):
        parse_suffix_html("<b>a</b>" * 257)
    with pytest.raises(SuffixHtmlError, match="嵌套"):
        parse_suffix_html("<b>" * 33 + "x" + "</b>" * 33)


def test_expandable_blockquote_is_supported_but_cannot_nest() -> None:
    assert parse_suffix_html("<blockquote expandable><b>引用</b></blockquote>") == (
        "引用",
        [
            TextEntity("MessageEntityBlockquote", 0, 2, {"collapsed": True}),
            TextEntity("MessageEntityBold", 0, 2),
        ],
    )
    with pytest.raises(SuffixHtmlError, match="嵌套"):
        parse_suffix_html("<blockquote><blockquote>x</blockquote></blockquote>")
