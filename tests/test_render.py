"""Rendering tests: Atom via feedparser round-trip, OPML via ElementTree."""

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
    Entry,
    FeedMeta,
    FeedState,
    MIMEType,
    UnreadableFeedState,
)
from email_syndicator.opml import Outline, render_opml

SYNC_TIME = datetime(2025, 1, 13, 12, 0, tzinfo=UTC)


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
) -> Entry:
    return Entry(
        id=entry_id,
        title=title,
        author=author,
        published=published,
        updated=updated,
        body=body or Body(mime_type=MIMEType.TEXT, text="plain body line one"),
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


def test_render_feed_emits_harvested_list_url_link(tmp_path: Path):
    xml = render_feed(
        make_config(tmp_path),
        "INBOX",
        [make_entry("id-x")],
        updated=SYNC_TIME,
        manifest=FeedManifest(
            links=(FeedLink(href="https://lists.example.com/manifest"),)
        ),
        list_url="https://lists.example.com/archive",
    )
    parsed = feedparser.parse(xml)
    assert not parsed.bozo
    harvested = [
        link for link in parsed.feed.links if link.get("title") == "List-Url"
    ]
    assert [(l["rel"], l["href"]) for l in harvested] == [
        ("alternate", "https://lists.example.com/archive")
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


def test_entry_fields_round_trip(tmp_path: Path):
    entry = make_entry(
        "id-x",
        "A & B <subject>",
        published=SYNC_TIME - timedelta(days=1),
        updated=SYNC_TIME,
        body=Body(mime_type=MIMEType.HTML, text="<b>hi &amp; bye</b>"),
        author=Author(name="Alice & Bob", email="a@example.com"),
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
    )
    xml = render_feed(
        config,
        "INBOX",
        [entry],
        updated=SYNC_TIME,
        list_url="https://lists.example.com/archive",
    )
    path = write_feed(config, "INBOX", xml, now=SYNC_TIME)

    state = FeedState.from_file(path)
    assert state.path == path
    assert state.raw == path.read_bytes()
    assert state.title == "INBOX"
    assert state.xml_url == "http://feeds.example.com/inbox.xml"
    assert state.list_url == "https://lists.example.com/archive"
    assert state.entries == (
        Entry(
            id="id-x",
            title="A & B <subject>",
            author=Author(name="Alice & Bob", email="a@example.com"),
            published=SYNC_TIME - timedelta(days=1),
            updated=SYNC_TIME,
            body=Body(mime_type=MIMEType.HTML, text="<b>hi &amp; bye</b>"),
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
