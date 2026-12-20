"""Rendering tests: Atom via feedparser round-trip, OPML via ElementTree."""

import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path

import feedparser
import pytest
from maildir_fixture import make_maildir

from email_syndicator.atom_render import (
    feed_id,
    feed_url,
    render_feed,
    slug_for,
    write_feed,
)
from email_syndicator.config import Config
from email_syndicator.manifest import FeedLink, FeedManifest
from email_syndicator.models import (
    Author,
    Body,
    Category,
    Entry,
    EntryLinkPattern,
    FeedMeta,
    FeedState,
    Header,
    Language,
    Link,
    Metadata,
    MIMEType,
    Scope,
    UnreadableFeedState,
)
from email_syndicator.opml import Outline, render_opml

SYNC_TIME = datetime(2025, 1, 13, 12, 0, tzinfo=UTC)


def feed_link(name: str, href: str, rel: str = "related") -> Link:
    return Link(Header(name), href, Scope.FEED, rel)


def make_config(tmp_path: Path, entry_limit: int = 50) -> Config:
    return Config(
        engine="maildir",
        base_url="http://feeds.example.com",
        output_path=tmp_path / "out",
        maildir_root=tmp_path,
        entry_limit=entry_limit,
    )


def make_entry(
    entry_id: str,
    title: str = "hello world",
    *,
    updated: datetime = SYNC_TIME,
    published: datetime | None = None,
    body: Body | None = None,
    author: Author | None = None,
    metadata: Metadata | None = None,
) -> Entry:
    return Entry(
        id=entry_id,
        title=title,
        author=author,
        published=published,
        updated=updated,
        body=body or Body(mime_type=MIMEType.TEXT, text="plain body line one"),
        metadata=metadata or Metadata(),
    )


def as_utc(struct) -> datetime:
    return datetime(*struct[:6], tzinfo=UTC)


def test_slug_for_paths():
    assert slug_for("INBOX") == "inbox"
    assert slug_for("Lists/notmuch") == "lists/notmuch"
    assert slug_for("Archive 2024") == "archive-2024"
    assert slug_for("Foo&Bar") == "foobar"
    assert slug_for("日本語") == "日本語"
    # names slugify erases entirely fall back to a stable hash segment
    assert len(slug_for("***")) == 16 and slug_for("***") == slug_for("***")


def test_feed_id_is_stable_and_folder_specific():
    assert feed_id("INBOX").startswith("urn:email-syndicator:")
    assert len(feed_id("INBOX")) == len("urn:email-syndicator:") + 16
    assert feed_id("INBOX") == feed_id("INBOX")
    assert feed_id("INBOX") != feed_id("Lists/notmuch")


def test_feed_url_uses_nested_slug():
    assert feed_url(make_config(Path("/tmp")), "Lists/notmuch") == (
        "http://feeds.example.com/lists/notmuch.xml"
    )


def test_render_entry_categories_and_content_language_round_trip(tmp_path: Path):
    entry = make_entry(
        "cat-lang@example.com",
        metadata=Metadata(
            categories=(Category("alpha"), Category("beta")),
            language=Language("en-US"),
        ),
    )

    xml = render_feed(make_config(tmp_path), "INBOX", [entry], updated=SYNC_TIME)
    root = ET.fromstring(xml)
    entry_el = root.find("{http://www.w3.org/2005/Atom}entry")
    assert entry_el is not None
    cats = [
        el.get("term")
        for el in entry_el.findall("{http://www.w3.org/2005/Atom}category")
    ]
    assert cats == ["alpha", "beta"]
    content_el = entry_el.find("{http://www.w3.org/2005/Atom}content")
    assert content_el is not None
    assert content_el.get("{http://www.w3.org/XML/1998/namespace}lang") == "en-US"
    assert entry_el.get("{http://www.w3.org/XML/1998/namespace}lang") is None

    parsed = feedparser.parse(xml)
    assert not parsed.bozo
    item = parsed.entries[0]
    assert [tag["term"] for tag in item.tags] == ["alpha", "beta"]
    assert item.content[0].language == "en-US"


def test_render_feed_round_trip_from_real_file(tmp_path: Path):
    path, _ = make_maildir(tmp_path, folder="INBOX")
    entry = Entry.from_file(path, "INBOX")

    xml = render_feed(make_config(tmp_path), "INBOX", [entry], updated=SYNC_TIME)
    parsed = feedparser.parse(xml)

    assert not parsed.bozo
    assert parsed.feed.title == "INBOX"  # Maildir path basename
    assert parsed.feed.id == feed_id("INBOX")
    assert as_utc(parsed.feed.updated_parsed) == SYNC_TIME
    assert parsed.feed.link == "http://feeds.example.com"  # alternate
    links = {link["rel"]: link["href"] for link in parsed.feed.links}
    assert links["self"] == "http://feeds.example.com/inbox.xml"

    (item,) = parsed.entries
    assert item.id == "test-001@example.com"
    assert item.title == "hello world"
    assert item.author == "Alice Example (alice@example.com)"
    assert as_utc(item.published_parsed) == SYNC_TIME
    assert as_utc(item.updated_parsed) == SYNC_TIME
    assert item.content[0].value == "plain body line one"

    # feedparser normalizes the content type to a full MIME; assert the spec's
    # exact emitted attribute on the raw XML instead.
    entry_el = ET.fromstring(xml).find("{http://www.w3.org/2005/Atom}entry")
    assert (
        entry_el.findtext("{http://www.w3.org/2005/Atom}content")
        == "plain body line one"
    )
    assert entry_el.find("{http://www.w3.org/2005/Atom}content").get("type") == "text"


def test_manifest_alternate_link_replaces_default_feed_link(tmp_path: Path):
    config = make_config(tmp_path)
    entry = [make_entry("id-x")]
    atom_ns = "{http://www.w3.org/2005/Atom}"

    def feed_links(xml: str) -> list[tuple[str, str]]:
        feed = ET.fromstring(xml)
        return [
            (link.attrib["rel"], link.attrib["href"])
            for link in feed.findall(f"{atom_ns}link")
        ]

    default = render_feed(config, "INBOX", entry, updated=SYNC_TIME)
    assert ("alternate", "http://feeds.example.com") in feed_links(default)

    custom = render_feed(
        config,
        "INBOX",
        entry,
        updated=SYNC_TIME,
        manifest=FeedManifest(links=(FeedLink(href="https://custom.example/"),)),
    )
    assert feed_links(custom) == [
        ("self", "http://feeds.example.com/inbox.xml"),
        ("alternate", "https://custom.example/"),
    ]

    explicit = render_feed(
        config,
        "INBOX",
        entry,
        updated=SYNC_TIME,
        manifest=FeedManifest(
            links=(FeedLink(href="https://custom.example/", rel="alternate"),)
        ),
    )
    assert ("alternate", "https://custom.example/") in feed_links(explicit)
    assert ("alternate", "http://feeds.example.com") not in feed_links(explicit)

    related_only = render_feed(
        config,
        "INBOX",
        entry,
        updated=SYNC_TIME,
        manifest=FeedManifest(
            links=(FeedLink(href="https://related.example/", rel="related"),)
        ),
    )
    assert feed_links(related_only) == [
        ("alternate", "http://feeds.example.com"),
        ("self", "http://feeds.example.com/inbox.xml"),
        ("related", "https://related.example/"),
    ]


def test_render_feed_emits_harvested_list_url_link(tmp_path: Path):
    xml = render_feed(
        make_config(tmp_path),
        "INBOX",
        [make_entry("id-x")],
        updated=SYNC_TIME,
        manifest=FeedManifest(
            links=(FeedLink(href="https://lists.example.com/manifest"),)
        ),
        feed_metadata=Metadata(
            links=(feed_link("List-Url", "https://lists.example.com/archive", "alternate"),)
        ),
    )
    parsed = feedparser.parse(xml)
    assert not parsed.bozo
    harvested = [
        link for link in parsed.feed.links if link.get("title") == "List-Url"
    ]
    assert [(l["rel"], l["href"]) for l in harvested] == [
        ("related", "https://lists.example.com/archive")
    ]
    # Harvested link sits after the self link and before manifest extras.
    assert (
        xml.index('rel="self"')
        < xml.index('title="List-Url"')
        < xml.index("https://lists.example.com/manifest")
    )

    plain = render_feed(
        make_config(tmp_path), "INBOX", [make_entry("id-x")], updated=SYNC_TIME
    )
    assert all(
        link.get("title") != "List-Url" for link in feedparser.parse(plain).feed.links
    )

    no_manifest = render_feed(
        make_config(tmp_path),
        "INBOX",
        [make_entry("id-x")],
        updated=SYNC_TIME,
        feed_metadata=Metadata(
            links=(feed_link("List-Url", "https://lists.example.com/archive", "alternate"),)
        ),
    )
    harvested_no_manifest = [
        link
        for link in feedparser.parse(no_manifest).feed.links
        if link.get("title") == "List-Url"
    ]
    assert [(l["rel"], l["href"]) for l in harvested_no_manifest] == [
        ("alternate", "https://lists.example.com/archive")
    ]


def test_manifest_alternate_only_demotes_list_url(tmp_path: Path):
    xml = render_feed(
        make_config(tmp_path),
        "INBOX",
        [make_entry("id-x")],
        updated=SYNC_TIME,
        manifest=FeedManifest(
            links=(FeedLink(href="https://lists.example.com/manifest"),)
        ),
        feed_metadata=Metadata(
            links=(
                feed_link("List-Url", "https://lists.example.com/url", "alternate"),
                feed_link("List-Archive", "https://lists.example.com/archive"),
            )
        ),
    )
    links = {
        link["title"]: (link["rel"], link["href"])
        for link in feedparser.parse(xml).feed.links
        if link.get("title") in {"List-Url", "List-Archive"}
    }
    assert links == {
        "List-Url": ("related", "https://lists.example.com/url"),
        "List-Archive": ("related", "https://lists.example.com/archive"),
    }


def test_entry_fields_round_trip(tmp_path: Path):
    entry = make_entry(
        "id-x",
        "A & B <subject>",
        published=SYNC_TIME - timedelta(days=1),
        updated=SYNC_TIME,
        body=Body(mime_type=MIMEType.HTML, text="<b>hi &amp; bye</b>"),
        author=Author(name="Alice & Bob", email="a@example.com"),
        metadata=Metadata(
            links=(
                Link(
                    Header("X-Newsletter"),
                    "https://example.com/newsletter",
                    Scope.ENTRY,
                    "alternate",
                ),
            )
        ),
    )

    xml = render_feed(make_config(tmp_path), "INBOX", [entry], updated=SYNC_TIME)
    # HTML body: emitted as content type="html" so readers treat it as markup.
    entry_el = ET.fromstring(xml).find("{http://www.w3.org/2005/Atom}entry")
    assert entry_el.find("{http://www.w3.org/2005/Atom}content").get("type") == "html"

    parsed = feedparser.parse(xml)
    (item,) = parsed.entries
    assert item.title == "A & B <subject>"
    assert item.author == "Alice & Bob (a@example.com)"
    assert as_utc(item.published_parsed) == SYNC_TIME - timedelta(days=1)
    assert as_utc(item.updated_parsed) == SYNC_TIME
    assert item.content[0].value == "<b>hi &amp; bye</b>"


def test_entry_without_author_and_published(tmp_path: Path):
    parsed = feedparser.parse(
        render_feed(
            make_config(tmp_path), "INBOX", [make_entry("id-x")], updated=SYNC_TIME
        )
    )
    (item,) = parsed.entries
    assert not parsed.bozo
    assert item.get("author") is None
    assert item.get("published") is None


def test_truncation_keeps_newest_entries(tmp_path: Path):
    oldest = make_entry("old", updated=SYNC_TIME - timedelta(days=2))
    middle = make_entry("mid", updated=SYNC_TIME - timedelta(days=1))
    newest = make_entry("new", updated=SYNC_TIME)

    parsed = feedparser.parse(
        render_feed(
            make_config(tmp_path, entry_limit=2),
            "INBOX",
            [oldest, newest, middle],
            updated=SYNC_TIME,
        )
    )
    assert [e.id for e in parsed.entries] == ["new", "mid"]  # newest first, oldest cut

    parsed = feedparser.parse(
        render_feed(
            make_config(tmp_path), "INBOX", [oldest, middle, newest], updated=SYNC_TIME
        )
    )
    assert len(parsed.entries) == 3  # default limit from config


def test_feed_updated_is_sync_time_not_entry_time(tmp_path: Path):
    old_mail = make_entry("old", updated=SYNC_TIME - timedelta(days=365))
    parsed = feedparser.parse(
        render_feed(make_config(tmp_path), "INBOX", [old_mail], updated=SYNC_TIME)
    )
    assert as_utc(parsed.feed.updated_parsed) == SYNC_TIME


def test_write_feed_keeps_only_newest_dated_file(tmp_path: Path):
    config = make_config(tmp_path)
    first = write_feed(config, "Lists/notmuch", "<first/>", now=SYNC_TIME)
    assert (
        first
        == tmp_path / "out" / "feeds" / "lists" / "notmuch" / "20250113T120000Z.xml"
    )
    later = write_feed(
        config, "Lists/notmuch", "<second/>", now=SYNC_TIME + timedelta(hours=2)
    )

    assert later.name == "20250113T140000Z.xml"
    assert later.read_text() == "<second/>"
    assert list(later.parent.glob("*.xml")) == [later]


def test_write_feed_same_second_replaces(tmp_path: Path):
    config = make_config(tmp_path)
    path = write_feed(config, "INBOX", "<a/>", now=SYNC_TIME)
    write_feed(config, "INBOX", "<b/>", now=SYNC_TIME)
    assert list(path.parent.glob("*")) == [path]
    assert path.read_text() == "<b/>"


def test_feed_state_round_trips_rendered_file(tmp_path: Path):
    config = make_config(tmp_path)
    entry = make_entry(
        "id-x",
        "A & B <subject>",
        published=SYNC_TIME - timedelta(days=1),
        updated=SYNC_TIME,
        body=Body(mime_type=MIMEType.HTML, text="<b>hi &amp; bye</b>"),
        author=Author(name="Alice & Bob", email="a@example.com"),
        metadata=Metadata(
            links=(
                Link(
                    Header("X-Newsletter"),
                    "https://example.com/newsletter",
                    Scope.ENTRY,
                    "alternate",
                ),
            )
        ),
    )
    xml = render_feed(
        config,
        "INBOX",
        [entry],
        updated=SYNC_TIME,
        feed_metadata=Metadata(
            links=(
                feed_link("List-Url", "https://lists.example.com/one", "alternate"),
                feed_link("List-Archive", "https://lists.example.com/archive"),
            )
        ),
    )
    path = write_feed(config, "INBOX", xml, now=SYNC_TIME)

    state = FeedState.from_file(path)
    assert state.path == path
    assert state.raw == path.read_bytes()
    assert state.title == "INBOX"
    assert state.xml_url == "http://feeds.example.com/inbox.xml"
    assert state.metadata.links == (
        feed_link("List-Url", "https://lists.example.com/one", "alternate"),
        feed_link("List-Archive", "https://lists.example.com/archive"),
    )
    assert state.entries == (
        Entry(
            id="id-x",
            title="A & B <subject>",
            author=Author(name="Alice & Bob", email="a@example.com"),
            published=SYNC_TIME - timedelta(days=1),
            updated=SYNC_TIME,
            body=Body(mime_type=MIMEType.HTML, text="<b>hi &amp; bye</b>"),
            metadata=Metadata(
                links=(
                    Link(
                        Header("X-Newsletter"),
                        "https://example.com/newsletter",
                        Scope.ENTRY,
                        "alternate",
                    ),
                )
            ),
        ),
    )


def test_feed_state_read_rejects_unreadable_file(tmp_path: Path):
    path = tmp_path / "20250113T120000Z.xml"
    path.write_bytes(b"<broken")
    with pytest.raises(UnreadableFeedState, match="unreadable feed state") as exc:
        FeedState.from_file(path)
    assert str(path) in str(exc.value)


def test_feed_meta_reads_feed_children_not_entries(tmp_path: Path):
    config = make_config(tmp_path)
    entry = make_entry(
        "id-x",
        "entry title, not feed title",
        body=Body(mime_type=MIMEType.HTML, text="<p>body</p>"),
    )
    xml = render_feed(config, "INBOX", [entry], updated=SYNC_TIME)
    path = write_feed(config, "INBOX", xml, now=SYNC_TIME)

    assert FeedMeta.from_file(path) == FeedMeta(
        title="INBOX",
        xml_url="http://feeds.example.com/inbox.xml",
    )


def test_feed_meta_read_rejects_unreadable_file(tmp_path: Path):
    path = tmp_path / "20250113T120000Z.xml"
    path.write_bytes(b"<broken")
    with pytest.raises(UnreadableFeedState, match="unreadable feed state") as exc:
        FeedMeta.from_file(path)
    assert str(path) in str(exc.value)


def entry_links_manifest(*specs: tuple[str, str]) -> FeedManifest:
    return FeedManifest(
        entry_link_patterns=tuple(
            EntryLinkPattern(rel, re.compile(pattern)) for rel, pattern in specs
        )
    )


def entry_link_attrs(xml: str) -> list[tuple[str, str]]:
    entry = ET.fromstring(xml).find("{http://www.w3.org/2005/Atom}entry")
    assert entry is not None
    return [
        (link.attrib["rel"], link.attrib["href"])
        for link in entry.findall("{http://www.w3.org/2005/Atom}link")
    ]


def test_entry_link_pattern_extracts_html_href(tmp_path: Path):
    config = make_config(tmp_path)
    entry = make_entry(
        "id-link",
        body=Body(
            mime_type=MIMEType.HTML,
            text='<p><a href="https://example.com/post?a=1&amp;b=2">read</a></p>',
        ),
    )
    manifest = entry_links_manifest(("alternate", r"https://example\.com/\S+"))
    xml = render_feed(config, "INBOX", [entry], updated=SYNC_TIME, manifest=manifest)

    parsed = feedparser.parse(xml)
    assert not parsed.bozo
    assert parsed.entries[0].link == "https://example.com/post?a=1&b=2"


def test_entry_link_pattern_extracts_url_from_text_body(tmp_path: Path):
    config = make_config(tmp_path)
    entry = make_entry(
        "id-text-link",
        body=Body(
            mime_type=MIMEType.TEXT,
            text="read online at https://example.com/news/1 today",
        ),
    )
    manifest = entry_links_manifest(("alternate", r"https://example\.com/\S+"))
    xml = render_feed(config, "INBOX", [entry], updated=SYNC_TIME, manifest=manifest)

    parsed = feedparser.parse(xml)
    assert not parsed.bozo
    assert parsed.entries[0].link == "https://example.com/news/1"


def test_entry_link_omitted_for_non_http_match_or_no_match(tmp_path: Path):
    config = make_config(tmp_path)
    entries = [
        make_entry(
            "id-mailto",
            body=Body(
                mime_type=MIMEType.HTML,
                text='<a href="mailto:someone@example.com">mail</a>',
            ),
        ),
        make_entry(
            "id-relative",
            body=Body(
                mime_type=MIMEType.HTML,
                text='<a href="/relative/path">relative</a>',
            ),
        ),
    ]
    manifest = entry_links_manifest(("alternate", r".+"))
    xml = render_feed(config, "INBOX", entries, updated=SYNC_TIME, manifest=manifest)

    root = ET.fromstring(xml)
    entries = root.findall("{http://www.w3.org/2005/Atom}entry")
    assert len(entries) == 2
    assert all(entry.find("{http://www.w3.org/2005/Atom}link") is None for entry in entries)


def test_entry_link_renders_all_relations(tmp_path: Path):
    config = make_config(tmp_path)
    entry = make_entry(
        "id-all-links",
        body=Body(
            mime_type=MIMEType.HTML,
            text=(
                '<a href="https://example.com/article">article</a>'
                '<a href="https://example.com/discuss/1">discussion</a>'
                '<a href="https://example.com/entries/1">self</a>'
                '<a href="https://cdn.example.com/audio.mp3">audio</a>'
                '<a href="https://lists.example.com/archive/1">archive</a>'
            ),
        ),
    )
    manifest = entry_links_manifest(
        ("alternate", r"https://example\.com/article"),
        ("related", r"https://example\.com/discuss/\S+"),
        ("self", r"https://example\.com/entries/\S+"),
        ("enclosure", r"https://cdn\.example\.com/\S+\.mp3"),
        ("via", r"https://lists\.example\.com/archive/\S+"),
    )
    xml = render_feed(config, "INBOX", [entry], updated=SYNC_TIME, manifest=manifest)

    assert entry_link_attrs(xml) == [
        ("alternate", "https://example.com/article"),
        ("related", "https://example.com/discuss/1"),
        ("self", "https://example.com/entries/1"),
        ("enclosure", "https://cdn.example.com/audio.mp3"),
        ("via", "https://lists.example.com/archive/1"),
    ]


def test_entry_link_repeatable_relations_emit_per_pattern_and_dedupe(tmp_path: Path):
    config = make_config(tmp_path)
    entry = make_entry(
        "id-repeat-links",
        body=Body(
            mime_type=MIMEType.HTML,
            text=(
                '<a href="https://example.com/related/a">a</a>'
                '<a href="https://example.com/related/b">b</a>'
                '<a href="https://example.com/source">source</a>'
            ),
        ),
    )
    manifest = entry_links_manifest(
        ("related", r"https://example\.com/related/\S+"),
        ("related", r"https://example\.com/related/b"),
        ("related", r"https://example\.com/related/\S+"),
        ("via", r"https://example\.com/source"),
    )
    xml = render_feed(config, "INBOX", [entry], updated=SYNC_TIME, manifest=manifest)

    assert entry_link_attrs(xml) == [
        ("related", "https://example.com/related/a"),
        ("related", "https://example.com/related/b"),
        ("via", "https://example.com/source"),
    ]


def test_entry_link_single_relations_use_first_matching_pattern(tmp_path: Path):
    config = make_config(tmp_path)
    entry = make_entry(
        "id-single-links",
        body=Body(
            mime_type=MIMEType.HTML,
            text=(
                '<a href="https://example.com/one">one</a>'
                '<a href="https://example.com/two">two</a>'
                '<a href="https://example.com/self">self</a>'
            ),
        ),
    )
    manifest = entry_links_manifest(
        ("alternate", r"does-not-match"),
        ("alternate", r"https://example\.com/one"),
        ("alternate", r"https://example\.com/two"),
        ("self", r"no-self-match"),
        ("self", r"https://example\.com/self"),
    )
    xml = render_feed(config, "INBOX", [entry], updated=SYNC_TIME, manifest=manifest)

    assert entry_link_attrs(xml) == [
        ("alternate", "https://example.com/one"),
        ("self", "https://example.com/self"),
    ]


def entry_link_details(xml: str) -> list[tuple[str, str, str | None]]:
    entry = ET.fromstring(xml).find("{http://www.w3.org/2005/Atom}entry")
    assert entry is not None
    return [
        (
            link.attrib["rel"],
            link.attrib["href"],
            link.attrib.get("title"),
        )
        for link in entry.findall("{http://www.w3.org/2005/Atom}link")
    ]


def test_entry_header_link_rendered_with_title_and_feed_links_not_leaked(
    tmp_path: Path,
):
    config = make_config(tmp_path)
    entry = make_entry(
        "id-header-link",
        metadata=Metadata(
            links=(
                feed_link("List-Url", "https://lists.example.com/url", "alternate"),
                Link(
                    Header("X-Newsletter"),
                    "https://example.com/newsletter",
                    Scope.ENTRY,
                    "alternate",
                ),
            )
        ),
    )
    xml = render_feed(config, "INBOX", [entry], updated=SYNC_TIME)

    assert entry_link_details(xml) == [
        (
            "alternate",
            "https://example.com/newsletter",
            "X-Newsletter",
        )
    ]


def test_entry_header_link_wins_per_relation_with_body_fallback(tmp_path: Path):
    config = make_config(tmp_path)
    entry = make_entry(
        "id-header-fallback",
        body=Body(
            mime_type=MIMEType.TEXT,
            text=(
                "alt https://body.example/alternate "
                "rel https://body.example/related "
                "via https://body.example/via"
            ),
        ),
        metadata=Metadata(
            links=(
                Link(
                    Header("X-Discussion"),
                    "https://header.example/related",
                    Scope.ENTRY,
                    "related",
                ),
            )
        ),
    )
    manifest = entry_links_manifest(
        ("related", r"https://body\.example/related"),
        ("alternate", r"https://body\.example/alternate"),
        ("via", r"https://body\.example/via"),
    )
    xml = render_feed(config, "INBOX", [entry], updated=SYNC_TIME, manifest=manifest)

    assert entry_link_details(xml) == [
        ("alternate", "https://body.example/alternate", None),
        ("related", "https://header.example/related", "X-Discussion"),
        ("via", "https://body.example/via", None),
    ]


def test_render_opml_document():
    xml = render_opml(
        [Outline(text='Lists & "such"', xml_url="http://h.example/lists.xml")],
        now=SYNC_TIME,
    )
    assert xml.startswith("<?xml")

    root = ET.fromstring(xml)
    assert root.tag == "opml" and root.get("version") == "2.0"
    assert root.findtext("head/title") == "Feeds"
    assert root.findtext("head/dateCreated") == "Mon, 13 Jan 2025 12:00:00 +0000"

    (outline,) = root.find("body")
    assert outline.get("type") == "atom"
    assert outline.get("text") == 'Lists & "such"'
    assert outline.get("xmlUrl") == "http://h.example/lists.xml"


def test_render_opml_empty_body_is_valid():
    root = ET.fromstring(render_opml([], now=SYNC_TIME))
    assert root.find("body") is not None
    assert root.find("body").findall("outline") == []
