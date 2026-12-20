"""Metadata extraction tests: header rules, newest-wins resolution, links."""

import email.policy
import re
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser

from email_syndicator.models import (
    FEED_LINK_RULES,
    Body,
    Category,
    EntryLink,
    EntryLinkPattern,
    Header,
    Language,
    Link,
    LinkRule,
    Metadata,
    MIMEType,
    Scope,
)

T0 = datetime(2025, 1, 13, 12, 0, tzinfo=UTC)


def feed_link(name: str, href: str, rel: str = "related") -> Link:
    return Link(Header(name), href, Scope.FEED, rel)


def _message(*headers: str):
    raw = ("\r\n".join(headers) + "\r\n\r\nbody\r\n").encode()
    return BytesParser(policy=email.policy.default).parsebytes(raw)


def test_extract_metadata_parses_all_rfc_2369_list_headers():
    msg = _message(
        "List-Url: <https://lists.example.com/url>",
        "List-Archive: <https://lists.example.com/archive>, "
        "<mailto:archive@lists.example.com>",
        "List-Help: <https://lists.example.com/help>",
        "List-Post: NO",
        "List-Subscribe: <https://lists.example.com/subscribe>",
        "List-Owner: <https://lists.example.com/owner>",
    )

    assert Metadata.from_message(msg).links == (
        feed_link("List-Url", "https://lists.example.com/url", "alternate"),
        feed_link("List-Archive", "https://lists.example.com/archive"),
        feed_link("List-Help", "https://lists.example.com/help"),
        feed_link("List-Subscribe", "https://lists.example.com/subscribe"),
        feed_link("List-Owner", "https://lists.example.com/owner"),
    )


def test_extract_metadata_preserves_order_and_deduplicates_values():
    msg = _message(
        "List-Archive: <https://lists.example.com/two>, "
        "<https://lists.example.com/one>, "
        "<https://lists.example.com/two>",
        "list-archive: <https://lists.example.com/three>",
    )

    assert Metadata.from_message(msg).links == (
        feed_link("List-Archive", "https://lists.example.com/two"),
        feed_link("List-Archive", "https://lists.example.com/one"),
        feed_link("List-Archive", "https://lists.example.com/three"),
    )


def test_extract_metadata_tolerates_bare_list_url_but_ignores_empty_values():
    msg = _message(
        "List-Url:",
        "List-Url: https://lists.example.com/plain",
        "List-Archive: not-a-url",
    )

    assert Metadata.from_message(msg).links == (
        feed_link("List-Url", "https://lists.example.com/plain", "alternate"),
    )


def test_newest_feed_metadata_wins_per_header_and_keeps_older_others():
    older = Metadata(
        links=(
            feed_link("List-Url", "https://lists.example.com/old-url", "alternate"),
            feed_link("List-Archive", "https://lists.example.com/old-archive"),
            feed_link("List-Help", "https://lists.example.com/old-help"),
        )
    )
    newer = Metadata(
        links=(
            feed_link("List-Archive", "https://lists.example.com/new-archive"),
            feed_link("List-Help", "https://lists.example.com/new-help-one"),
            feed_link("List-Help", "https://lists.example.com/new-help-two"),
        )
    )

    resolved = Metadata.newest_feed(
        [(T0, older), (T0 + timedelta(hours=1), newer)], Metadata()
    )

    assert resolved.links == (
        feed_link("List-Url", "https://lists.example.com/old-url", "alternate"),
        feed_link("List-Archive", "https://lists.example.com/new-archive"),
        feed_link("List-Help", "https://lists.example.com/new-help-one"),
        feed_link("List-Help", "https://lists.example.com/new-help-two"),
    )


def test_newest_feed_metadata_falls_back_to_previous_link_per_header():
    previous = Metadata(
        links=(
            feed_link("List-Url", "https://lists.example.com/url", "alternate"),
            feed_link("List-Archive", "https://lists.example.com/archive"),
        )
    )
    fresh = Metadata(
        links=(feed_link("List-Archive", "https://lists.example.com/new"),)
    )

    resolved = Metadata.newest_feed([(T0, fresh)], previous)

    assert resolved.links == (
        feed_link("List-Url", "https://lists.example.com/url", "alternate"),
        feed_link("List-Archive", "https://lists.example.com/new"),
    )


def test_rule_order_is_used_even_when_headers_arrive_in_another_order():
    msg = _message(
        "List-Owner: <https://lists.example.com/owner>",
        "List-Url: <https://lists.example.com/url>",
    )
    metadata = Metadata.from_message(msg)

    assert metadata.links == (
        feed_link("List-Url", "https://lists.example.com/url", "alternate"),
        feed_link("List-Owner", "https://lists.example.com/owner"),
    )
    assert [rule.source.name for rule in FEED_LINK_RULES] == [
        "List-Url",
        "List-Archive",
        "List-Help",
        "List-Post",
        "List-Subscribe",
        "List-Owner",
    ]


def test_extract_metadata_includes_entry_scoped_header_rules():
    rules = FEED_LINK_RULES + (
        LinkRule(Header("X-Newsletter"), Scope.ENTRY, "alternate"),
        LinkRule(Header("X-Discussion"), Scope.ENTRY, "related"),
    )
    msg = _message(
        "List-Url: <https://lists.example.com/url>",
        "X-Newsletter: <https://example.com/one>, <https://example.com/two>",
        "x-discussion: https://example.com/discuss",
    )

    assert Metadata.from_message(msg, rules).links == (
        feed_link("List-Url", "https://lists.example.com/url", "alternate"),
        Link(Header("X-Newsletter"), "https://example.com/one", Scope.ENTRY, "alternate"),
        Link(Header("X-Newsletter"), "https://example.com/two", Scope.ENTRY, "alternate"),
        Link(Header("X-Discussion"), "https://example.com/discuss", Scope.ENTRY, "related"),
    )


def test_newest_feed_metadata_ignores_entry_scoped_links():
    entry_link = Link(
        Header("X-Newsletter"), "https://example.com/one", Scope.ENTRY, "alternate"
    )
    metadata = Metadata(links=(entry_link,))

    assert Metadata.newest_feed([(T0, metadata)], Metadata()) == Metadata()


def test_from_entry_parsed_rehydrates_only_titled_links():
    parsed = {
        "links": [
            {
                "title": "X-Newsletter",
                "href": "https://example.com/newsletter",
                "rel": "alternate",
            },
            {"href": "https://example.com/from-body", "rel": "alternate"},
        ]
    }

    assert Metadata.from_entry_parsed(parsed) == Metadata(
        links=(
            Link(
                Header("X-Newsletter"),
                "https://example.com/newsletter",
                Scope.ENTRY,
                "alternate",
            ),
        )
    )


def test_from_feed_links_recovers_rule_rel_not_demoted_rendered_rel():
    parsed = [
        {
            "title": "List-Url",
            "href": "https://lists.example.com/url",
            "rel": "related",
        }
    ]

    assert Metadata.from_feed_links(parsed) == Metadata(
        links=(
            feed_link("List-Url", "https://lists.example.com/url", "alternate"),
        )
    )


def test_entry_links_from_metadata_take_first_single_and_dedupe_repeatable():
    metadata = Metadata(
        links=(
            Link(Header("X-Newsletter"), "https://example.com/alt1", Scope.ENTRY, "alternate"),
            Link(Header("X-Newsletter"), "https://example.com/alt2", Scope.ENTRY, "alternate"),
            Link(Header("X-Discussion"), "https://example.com/rel1", Scope.ENTRY, "related"),
            Link(Header("X-Discussion"), "https://example.com/rel2", Scope.ENTRY, "related"),
            Link(Header("X-Discussion"), "https://example.com/rel1", Scope.ENTRY, "related"),
            feed_link("List-Url", "https://lists.example.com/url", "alternate"),
        )
    )

    assert EntryLink.from_metadata(metadata) == (
        EntryLink("alternate", "https://example.com/alt1", title="X-Newsletter"),
        EntryLink("related", "https://example.com/rel1", title="X-Discussion"),
        EntryLink("related", "https://example.com/rel2", title="X-Discussion"),
    )


def test_entry_links_header_wins_per_relation_and_body_is_fallback():
    metadata = Metadata(
        links=(
            Link(
                Header("X-Discussion"),
                "https://header.example/related",
                Scope.ENTRY,
                "related",
            ),
        )
    )
    patterns = (
        EntryLinkPattern("alternate", re.compile(r"https://body\.example/alternate")),
        EntryLinkPattern("related", re.compile(r"https://body\.example/related")),
        EntryLinkPattern("via", re.compile(r"https://body\.example/via")),
    )
    body = (
        "https://body.example/alternate "
        "https://body.example/related "
        "https://body.example/via"
    )

    assert EntryLink.for_entry(metadata, "text", body, patterns) == (
        EntryLink("alternate", "https://body.example/alternate"),
        EntryLink(
            "related",
            "https://header.example/related",
            title="X-Discussion",
        ),
        EntryLink("via", "https://body.example/via"),
    )


def test_keywords_are_parsed_as_quoted_phrase_lists_and_deduplicated():
    msg = _message(
        'Keywords: one, "two, with comma", "escaped \\"quote\\"", , three',
        "Keywords: one, FOUR",
    )

    assert Metadata.from_message(msg).categories == (
        Category("one"),
        Category("two, with comma"),
        Category('escaped "quote"'),
        Category("three"),
        Category("FOUR"),
    )


def test_content_language_uses_first_valid_tag_across_headers():
    msg = _message(
        "Content-Language: *, not a tag, fr-CA, en",
        "Content-Language: de",
    )

    assert Metadata.from_message(msg).language == Language("fr-CA")


def test_content_language_ignores_invalid_or_empty_values():
    msg = _message("Content-Language: *, not a tag, ")

    assert Metadata.from_message(msg).language is None


def test_html_lang_wins_over_content_language_header():
    msg = _message("Content-Language: fr")
    body = Body(
        MIMEType.HTML,
        '<html lang="en-US"><body>HTML body</body></html>',
    )

    assert Metadata.from_message(msg, body=body).language == Language("en-US")


def test_html_xml_lang_is_used_when_lang_is_absent():
    msg = _message("Content-Language: fr")
    body = Body(
        MIMEType.HTML,
        '<html xml:lang="de-DE"><body>HTML body</body></html>',
    )

    assert Metadata.from_message(msg, body=body).language == Language("de-DE")


def test_invalid_html_lang_falls_back_to_content_language_header():
    msg = _message("Content-Language: fr")
    body = Body(
        MIMEType.HTML,
        '<html lang="not a tag"><body>HTML body</body></html>',
    )

    assert Metadata.from_message(msg, body=body).language == Language("fr")


def test_plain_body_ignores_html_lang_markup_and_uses_header():
    msg = _message("Content-Language: fr")
    body = Body(
        MIMEType.TEXT,
        '<html lang="en-US">plain text pretending to be HTML</html>',
    )

    assert Metadata.from_message(msg, body=body).language == Language("fr")


def test_from_entry_parsed_rehydrates_categories_and_content_language():
    parsed = {
        "tags": [{"term": "alpha"}, {"term": "beta"}],
        "links": [],
    }

    assert Metadata.from_entry_parsed(parsed, content_language="en-US") == Metadata(
        categories=(Category("alpha"), Category("beta")),
        language=Language("en-US"),
    )
