"""Sync tests: full pipeline (engine -> merge -> render) on the real filesystem.

The sync clock is pinned by patching ``email_syndicator.sync._utcnow`` so
dated output filenames are deterministic; message mtimes are set explicitly
via os.utime, which is what mtime-cutoff semantics run against.
"""

import base64
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path

import feedparser
import pytest
from maildir_fixture import make_corpus, make_maildir, make_notmuch_db, message_bytes

import email_syndicator.prune as prune_module
import email_syndicator.sync as sync_module
from email_syndicator.config import Config
from email_syndicator.manifest import ManifestError
from email_syndicator.models import MIMEType

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-png"

requires_notmuch = pytest.mark.skipif(
    shutil.which("notmuch") is None, reason="notmuch CLI not available"
)

T0 = datetime(2025, 1, 13, 14, 0, tzinfo=UTC)


def make_config(tmp_path: Path, root: Path, **overrides) -> Config:
    return Config(
        engine="maildir",
        base_url="http://feeds.example.com",
        output_path=tmp_path / "out",
        maildir_root=root,
        **overrides,
    )


def make_mailbox(tmp_path: Path) -> Path:
    root = tmp_path / "Mail"
    root.mkdir()
    make_corpus(root)
    return root


def pin_clock(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(sync_module, "_utcnow", lambda: moment)


def entry_ids(xml_path: Path) -> list[str]:
    with xml_path.open("rb") as handle:
        parsed = feedparser.parse(handle)
    assert not parsed.bozo
    return [e.id for e in parsed.entries]


def feed_text(tmp_path: Path, slug: str) -> str:
    (feed,) = (feeds_dir(tmp_path) / slug).glob("*.xml")
    return feed.read_text(encoding="utf-8")


def deliver(root: Path, name: str, raw: bytes, when: datetime) -> None:
    """Add a message to INBOX with an explicit post-cutoff mtime."""
    path = make_maildir(root, folder="INBOX", name=name, raw=raw)[0]
    os.utime(path, (when.timestamp(),) * 2)


def feeds_dir(tmp_path: Path) -> Path:
    return tmp_path / "out" / "feeds"


def test_first_sync_writes_one_dated_feed_per_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    pin_clock(monkeypatch, T0)

    assert sync_module.run_sync(make_config(tmp_path, root)) == 3

    assert {p.name for p in feeds_dir(tmp_path).iterdir()} == {
        "inbox",
        "lists",
        "archive",
    }
    inbox_files = sorted((feeds_dir(tmp_path) / "inbox").glob("*.xml"))
    assert len(inbox_files) == 1
    assert inbox_files[0].name == "20250113T140000Z.xml"  # the pinned sync time

    assert set(entry_ids(inbox_files[0])) == {"id-a", "id-b"}
    (nested,) = sorted((feeds_dir(tmp_path) / "lists" / "notmuch").glob("*.xml"))
    assert set(entry_ids(nested)) == {"id-c"}


def test_second_sync_without_new_mail_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    pin_clock(monkeypatch, T0)
    config = make_config(tmp_path, root)

    assert sync_module.run_sync(config) == 3
    before = sorted(
        (p.name, p.read_bytes()) for p in feeds_dir(tmp_path).rglob("*.xml")
    )

    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 0
    after = sorted((p.name, p.read_bytes()) for p in feeds_dir(tmp_path).rglob("*.xml"))

    assert before == after


def test_new_mail_is_merged_into_existing_feed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    inbox_dir = feeds_dir(tmp_path) / "inbox"
    (first,) = inbox_dir.glob("*.xml")
    # Deliver a new message after the previous pass's cutoff.
    make_maildir(
        root,
        folder="INBOX",
        name="c.eml",
        raw=message_bytes("id-c2"),
    )
    os.utime(
        root / "INBOX" / "new" / "c.eml", ((T0 + timedelta(hours=1)).timestamp(),) * 2
    )

    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1

    (second,) = inbox_dir.glob("*.xml")
    assert second.name == "20250113T160000Z.xml"
    assert first != second and not first.exists()  # old dated state replaced
    assert set(entry_ids(second)) == {"id-a", "id-b", "id-c2"}

    # Pre-existing entries survive the re-hydration with their recorded fields.
    with open(second, "rb") as handle:
        parsed = feedparser.parse(handle)
    by_id = {e.id: e for e in parsed.entries}
    assert by_id["id-a"].title == "hello world"
    (a,) = by_id["id-a"].authors
    assert a["name"] == "Alice Example"
    assert a["email"] == "alice@example.com"
    assert datetime(*by_id["id-a"].updated_parsed[:6], tzinfo=UTC) == (
        datetime(2025, 1, 13, 12, tzinfo=UTC)
    )  # the maildir mtime, not the second sync time


def test_deleted_messages_stay_until_the_limit_evicts_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    os.unlink(root / "INBOX" / "new" / "a.new.eml")
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 0  # nothing new; feed untouched
    (feed,) = (feeds_dir(tmp_path) / "inbox").glob("*.xml")
    assert set(entry_ids(feed)) == {"id-a", "id-b"}  # id-a remains in the feed


def test_limit_truncates_to_newest_entries_on_remerge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(make_config(tmp_path, root)) == 3

    # Deliver three more, then re-sync with a limit of two.
    for i in range(3):
        path = make_maildir(
            root, folder="INBOX", name=f"x{i}.eml", raw=message_bytes(f"id-x{i}")
        )[0]
        os.utime(
            path, ((T0 + timedelta(hours=1) + timedelta(minutes=i)).timestamp(),) * 2
        )

    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    config = make_config(tmp_path, root, entry_limit=2)
    assert sync_module.run_sync(config) == 1
    (feed,) = (feeds_dir(tmp_path) / "inbox").glob("*.xml")
    # Newest two survive, newest first; id-a/id-b and the oldest delivery evicted.
    assert entry_ids(feed) == ["id-x2", "id-x1"]


def test_mtime_cutoff_filters_candidates_before_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    # Narrow the pass to the one feed this test pre-seeds state for.
    config = make_config(tmp_path, root, ignore=("Lists", "Archive"))

    # Pre-seed feed state as if a previous pass had only recorded id-a.
    from email_syndicator.atom_render import render_feed, write_feed
    from email_syndicator.models import Entry

    (a,) = [p for p in sorted((root / "INBOX" / "new").iterdir())]
    # Exactly the corpus' fixed maildir mtime: both files sit at the cutoff,
    # so neither is re-extracted until one of them crosses it.
    predate = T0 - timedelta(hours=2)
    write_feed(
        config,
        "INBOX",
        render_feed(config, "INBOX", [Entry.from_file(a, "INBOX")], updated=predate),
        now=predate,
    )

    # Neither file crosses the cutoff yet...
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 0
    (feed,) = (feeds_dir(tmp_path) / "inbox").glob("*.xml")
    assert set(entry_ids(feed)) == {"id-a"}

    # ...until the file's mtime crosses it.
    os.utime(
        root / "INBOX" / "cur" / "b.cur.eml",
        ((T0 + timedelta(hours=1)).timestamp(),) * 2,
    )
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1
    (feed,) = (feeds_dir(tmp_path) / "inbox").glob("*.xml")
    assert set(entry_ids(feed)) == {"id-a", "id-b"}


def test_prune_removes_feeds_for_deleted_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3
    inbox = feed_text(tmp_path, "inbox")
    archive_dir = feeds_dir(tmp_path) / "archive" / "2024"

    shutil.rmtree(root / "Archive" / "2024")
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 0  # sync never deletes feeds
    assert list(archive_dir.glob("*.xml"))

    assert prune_module.run_prune(config, dry_run=True) == ["archive/2024"]
    assert list(archive_dir.glob("*.xml"))

    assert prune_module.run_prune(config) == ["archive/2024"]
    assert not (feeds_dir(tmp_path) / "archive").exists()
    assert feed_text(tmp_path, "inbox") == inbox
    assert prune_module.run_prune(config) == []


def test_prune_keeps_feed_for_existing_folder_without_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    for leaf in ("new", "cur"):
        for message in (root / "INBOX" / leaf).iterdir():
            message.unlink()
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 0
    assert prune_module.run_prune(config) == []
    (feed,) = (feeds_dir(tmp_path) / "inbox").glob("*.xml")
    assert set(entry_ids(feed)) == {"id-a", "id-b"}


def test_prune_preserves_unrelated_files_in_feed_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3
    archive_dir = feeds_dir(tmp_path) / "archive" / "2024"
    keep = archive_dir / "keep.txt"
    keep.write_text("keep")

    shutil.rmtree(root / "Archive" / "2024")

    assert prune_module.run_prune(config) == ["archive/2024"]
    assert not list(archive_dir.glob("*.xml"))
    assert keep.read_text() == "keep"
    assert archive_dir.is_dir()


def test_state_file_deletion_self_heals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    shutil.rmtree(feeds_dir(tmp_path).parent)  # wipe the whole output tree

    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 3
    (feed,) = (feeds_dir(tmp_path) / "inbox").glob("*.xml")
    assert set(entry_ids(feed)) == {"id-a", "id-b"}


def test_corrupt_state_file_fails_loud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    (feed,) = (feeds_dir(tmp_path) / "inbox").glob("*.xml")
    feed.write_text("<not-an-atom-feed", encoding="utf-8")

    with pytest.raises(ValueError, match="unreadable feed state"):
        sync_module.run_sync(config)


def test_html_body_survives_rehydration_and_rerender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import xml.etree.ElementTree as ET

    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    html_raw = (
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/alternative; boundary=bb\r\n"
        b"Message-ID: <html-1@example.com>\r\n"
        b"From: Alice Example <alice@example.com>\r\n"
        b"To: bob@example.org\r\n"
        b"Date: Mon, 13 Jan 2025 12:00:00 +0000\r\n"
        b"Subject: rich text\r\n"
        b"\r\n"
        b"--bb\r\n"
        b"Content-Type: text/html\r\n"
        b"\r\n"
        b"<b>hi</b>\r\n"
        b"--bb--\r\n"
    )
    make_maildir(root, folder="INBOX", name="h.eml", raw=html_raw)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    inbox = feeds_dir(tmp_path) / "inbox"

    def content_type_of(xml: Path, entry_id: str) -> tuple[str, str]:
        ns = "{http://www.w3.org/2005/Atom}"
        for entry in ET.fromstring(xml.read_text()).findall(f"{ns}entry"):
            if entry.findtext(f"{ns}id") == entry_id:
                content = entry.find(f"{ns}content")
                return content.get("type"), (content.text or "")
        raise AssertionError(f"no entry {entry_id!r} in {xml}")

    (first,) = inbox.glob("*.xml")
    assert content_type_of(first, "html-1@example.com") == ("html", "<b>hi</b>")

    # Add a second message so the feed re-renders from re-hydrated state.
    make_maildir(root, folder="INBOX", name="p.eml", raw=message_bytes("id-p"))
    os.utime(
        root / "INBOX" / "new" / "p.eml", ((T0 + timedelta(hours=1)).timestamp(),) * 2
    )
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1

    (second,) = inbox.glob("*.xml")
    # feedparser's text/plain normalization must not leak into a re-render.
    assert content_type_of(second, "html-1@example.com") == ("html", "<b>hi</b>")
    assert content_type_of(second, "id-p")[0] == "text"


def list_message(
    msg_id: str,
    url: str | None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    """A message with (or without) list headers."""
    headers = [
        f"Message-ID: <{msg_id}>",
        "From: Alice Example <alice@example.com>",
        "To: bob@example.org",
        "Date: Mon, 13 Jan 2025 12:00:00 +0000",
        "Subject: list mail",
    ]
    if url is not None:
        headers.append(f"List-Url: <{url}>")
    if extra_headers:
        headers.extend(f"{name}: {value}" for name, value in extra_headers.items())
    return ("\r\n".join(headers) + "\r\n\r\nbody\r\n").encode()


def header_message(
    msg_id: str,
    headers: list[tuple[str, str]] | None = None,
    *,
    body: str = "plain body line one",
) -> bytes:
    lines = [
        f"Message-ID: <{msg_id}>",
        "From: Alice Example <alice@example.com>",
        "To: bob@example.org",
        "Date: Mon, 13 Jan 2025 12:00:00 +0000",
        "Subject: header mail",
        *(f"{name}: <{value}>" for name, value in headers or ()),
    ]
    return ("\r\n".join(lines) + f"\r\n\r\n{body}\r\n").encode()


def entry_links_by_id(xml: str) -> dict[str, list[tuple[str, str, str | None]]]:
    ns = "{http://www.w3.org/2005/Atom}"
    root = ET.fromstring(xml)
    out: dict[str, list[tuple[str, str, str | None]]] = {}
    for entry in root.findall(f"{ns}entry"):
        entry_id = entry.findtext(f"{ns}id")
        assert entry_id is not None
        out[entry_id] = [
            (link.attrib["rel"], link.attrib["href"], link.attrib.get("title"))
            for link in entry.findall(f"{ns}link")
        ]
    return out


def feed_links_by_title(xml: str) -> dict[str, list[tuple[str, str]]]:
    parsed = feedparser.parse(xml)
    assert not parsed.bozo
    out: dict[str, list[tuple[str, str]]] = {}
    for link in parsed.feed.get("links", []):
        title = link.get("title")
        if title in {
            "List-Url",
            "List-Archive",
            "List-Help",
            "List-Post",
            "List-Subscribe",
            "List-Owner",
        }:
            out.setdefault(title, []).append((link["rel"], link["href"]))
    return out


def list_url_links(xml: str) -> list[str]:
    parsed = feedparser.parse(xml)
    assert not parsed.bozo
    return [
        link["href"]
        for link in parsed.feed.get("links", [])
        if link.get("title") == "List-Url"
    ]


def test_list_url_header_is_harvested_into_the_feed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "Mail"
    root.mkdir()
    config = make_config(tmp_path, root)
    deliver(
        root,
        "l1.eml",
        list_message("list-1", "https://lists.example.com/one"),
        T0 - timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 1

    assert list_url_links(feed_text(tmp_path, "inbox")) == [
        "https://lists.example.com/one"
    ]


def test_folder_without_list_url_has_no_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3
    assert list_url_links(feed_text(tmp_path, "inbox")) == []


def test_list_url_link_survives_quiet_passes_and_manifest_rewrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "Mail"
    root.mkdir()
    config = make_config(tmp_path, root)
    deliver(
        root,
        "l1.eml",
        list_message("list-1", "https://lists.example.com/one"),
        T0 - timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 1

    # A quiet pass must neither drop the link (rehydrated entries carry no
    # List-Url) nor rewrite the feed.
    before = feed_text(tmp_path, "inbox")
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 0
    assert feed_text(tmp_path, "inbox") == before

    # A manifest rewrite keeps the harvested link (and its own link is not
    # mistaken for the harvested one on the following quiet pass).
    (root / "INBOX" / "feed.toml").write_text(
        '[feed]\nlinks = ["https://lists.example.com/manifest"]\n'
    )
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1
    xml = feed_text(tmp_path, "inbox")
    assert list_url_links(xml) == ["https://lists.example.com/one"]
    assert "https://lists.example.com/manifest" in xml

    pin_clock(monkeypatch, T0 + timedelta(hours=3))
    assert sync_module.run_sync(config) == 0
    assert list_url_links(feed_text(tmp_path, "inbox")) == [
        "https://lists.example.com/one"
    ]


def test_newer_message_with_new_list_url_replaces_the_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "Mail"
    root.mkdir()
    config = make_config(tmp_path, root)
    deliver(
        root,
        "l1.eml",
        list_message("list-1", "https://lists.example.com/one"),
        T0 - timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 1

    deliver(
        root,
        "l2.eml",
        list_message("list-2", "https://lists.example.com/two"),
        T0 + timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1
    assert list_url_links(feed_text(tmp_path, "inbox")) == [
        "https://lists.example.com/two"
    ]


def test_newer_message_without_list_url_keeps_the_recorded_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "Mail"
    root.mkdir()
    config = make_config(tmp_path, root)
    deliver(
        root,
        "l1.eml",
        list_message("list-1", "https://lists.example.com/one"),
        T0 - timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 1

    deliver(root, "plain.eml", message_bytes("plain-2"), T0 + timedelta(hours=1))
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1
    assert list_url_links(feed_text(tmp_path, "inbox")) == [
        "https://lists.example.com/one"
    ]


def test_rfc_2369_list_headers_are_harvested_into_feed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "Mail"
    root.mkdir()
    config = make_config(tmp_path, root)
    deliver(
        root,
        "l1.eml",
        list_message(
            "list-1",
            "https://lists.example.com/url",
            extra_headers={
                "List-Archive": "<https://lists.example.com/archive>",
                "List-Help": "<https://lists.example.com/help>",
                "List-Post": "NO",
                "List-Subscribe": "<https://lists.example.com/subscribe>",
                "List-Owner": "<https://lists.example.com/owner>",
            },
        ),
        T0 - timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 1

    assert feed_links_by_title(feed_text(tmp_path, "inbox")) == {
        "List-Url": [("alternate", "https://lists.example.com/url")],
        "List-Archive": [("related", "https://lists.example.com/archive")],
        "List-Help": [("related", "https://lists.example.com/help")],
        "List-Subscribe": [("related", "https://lists.example.com/subscribe")],
        "List-Owner": [("related", "https://lists.example.com/owner")],
    }


def test_list_header_multiple_values_keep_http_urls_and_drop_other_schemes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "Mail"
    root.mkdir()
    config = make_config(tmp_path, root)
    deliver(
        root,
        "l1.eml",
        list_message(
            "list-1",
            None,
            extra_headers={
                "List-Archive": (
                    "<mailto:archive@lists.example.com>, "
                    "<https://lists.example.com/two>, "
                    "<http://lists.example.com/one>"
                ),
            },
        ),
        T0 - timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 1

    assert feed_links_by_title(feed_text(tmp_path, "inbox")) == {
        "List-Archive": [
            ("related", "https://lists.example.com/two"),
            ("related", "http://lists.example.com/one"),
        ],
    }


def test_newer_message_updates_only_the_list_headers_it_supplies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "Mail"
    root.mkdir()
    config = make_config(tmp_path, root)
    deliver(
        root,
        "l1.eml",
        list_message(
            "list-1",
            "https://lists.example.com/old-url",
            extra_headers={
                "List-Archive": "<https://lists.example.com/old-archive>",
                "List-Help": "<https://lists.example.com/old-help>",
            },
        ),
        T0 - timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 1

    deliver(
        root,
        "l2.eml",
        list_message(
            "list-2",
            None,
            extra_headers={
                "List-Archive": "<https://lists.example.com/new-archive>",
            },
        ),
        T0 + timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1

    assert feed_links_by_title(feed_text(tmp_path, "inbox")) == {
        "List-Url": [("alternate", "https://lists.example.com/old-url")],
        "List-Archive": [("related", "https://lists.example.com/new-archive")],
        "List-Help": [("related", "https://lists.example.com/old-help")],
    }


def test_ignore_patterns_are_applied_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    make_maildir(root, folder="Spam", name="s.eml", raw=message_bytes("id-spam"))
    pin_clock(monkeypatch, T0)

    assert sync_module.run_sync(make_config(tmp_path, root, ignore=("Spam",))) == 3
    assert not (feeds_dir(tmp_path) / "spam").exists()


@requires_notmuch
def test_notmuch_prune_removes_feed_for_deleted_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    make_notmuch_db(root)
    config = Config(
        engine="notmuch",
        base_url="http://feeds.example.com",
        output_path=tmp_path / "out",
        notmuch_database=root,
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    shutil.rmtree(root / "Archive" / "2024")
    subprocess.run(
        ["notmuch", "new"],
        env={**os.environ, "NOTMUCH_CONFIG": str(root.parent / "nm-index.cfg")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert prune_module.run_prune(config) == ["archive/2024"]
    assert not (feeds_dir(tmp_path) / "archive").exists()


@requires_notmuch
def test_notmuch_split_database_syncs_and_prunes_with_maildir_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    database = tmp_path / "xapian"
    make_notmuch_db(root, database)
    config = Config(
        engine="notmuch",
        base_url="http://feeds.example.com",
        output_path=tmp_path / "out",
        notmuch_database=database,
        maildir_root=root,
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    shutil.rmtree(root / "Archive" / "2024")
    subprocess.run(
        ["notmuch", "new"],
        env={**os.environ, "NOTMUCH_CONFIG": str(root.parent / "nm-index.cfg")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert prune_module.run_prune(config) == ["archive/2024"]
    assert not (feeds_dir(tmp_path) / "archive").exists()
    assert (feeds_dir(tmp_path) / "inbox").is_dir()
    assert (feeds_dir(tmp_path) / "lists").is_dir()


@requires_notmuch
def test_notmuch_engine_runs_the_same_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    make_notmuch_db(root)
    config = Config(
        engine="notmuch",
        base_url="http://feeds.example.com",
        output_path=tmp_path / "out",
        notmuch_database=root,
    )
    pin_clock(monkeypatch, T0)

    assert sync_module.run_sync(config) == 3
    (feed,) = (feeds_dir(tmp_path) / "inbox").glob("*.xml")
    assert set(entry_ids(feed)) == {"id-a", "id-b"}


def test_manifest_limit_overrides_the_configured_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    for i in range(3):
        deliver(root, f"x{i}.eml", message_bytes(f"id-mx{i}"), T0 + timedelta(hours=1, minutes=i))

    (root / "INBOX" / "feed.toml").write_text("[feed]\nlimit = 2\n")
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1  # only INBOX changed
    # Newest two survive, newest first, despite the config limit of fifty.
    assert entry_ids(next(iter((feeds_dir(tmp_path) / "inbox").glob("*.xml")))) == [
        "id-mx2",
        "id-mx1",
    ]


def test_manifest_applies_without_new_mail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3
    inbox = feeds_dir(tmp_path) / "inbox"
    (first,) = inbox.glob("*.xml")
    assert "<category" not in first.read_text(encoding="utf-8")

    (root / "INBOX" / "feed.toml").write_text(
        '[feed]\ncategories = ["science"]\n'
        'links = ["https://lists.example.com/notmuch"]\n'
    )
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 1

    (second,) = inbox.glob("*.xml")
    assert second != first and not first.exists()  # re-rendered in place
    xml = second.read_text(encoding="utf-8")
    assert '<category term="science"/>' in xml
    assert '<link href="https://lists.example.com/notmuch" rel="alternate"/>' in xml

    with open(second, "rb") as handle:
        parsed = feedparser.parse(handle)
    assert not parsed.bozo
    # feedparser maps feed-level <category> elements onto feed["tags"]
    assert {c["term"] for c in parsed.feed.get("tags", [])} == {"science"}
    assert any(
        l.get("href") == "https://lists.example.com/notmuch" for l in parsed.feed.get("links", [])
    )


def test_entry_link_pattern_applies_without_new_mail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    raw = message_bytes("id-url").replace(
        b"plain body line one", b"read at https://example.com/newsletter/1 now"
    )
    make_maildir(root, folder="INBOX", name="url.eml", raw=raw)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3
    assert 'href="https://example.com/newsletter/1"' not in feed_text(tmp_path, "inbox")

    (root / "INBOX" / "feed.toml").write_text(
        "[feed]\nentry_link_pattern = 'https://example\\.com/\\S+'\n"
    )
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 1
    parsed = feedparser.parse(feed_text(tmp_path, "inbox"))
    by_id = {entry.id: entry for entry in parsed.entries}
    assert by_id["id-url"].link == "https://example.com/newsletter/1"

    (root / "INBOX" / "feed.toml").unlink()
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1
    parsed = feedparser.parse(feed_text(tmp_path, "inbox"))
    by_id = {entry.id: entry for entry in parsed.entries}
    assert by_id["id-url"].link != "https://example.com/newsletter/1"


def test_entry_header_link_is_extracted_persisted_and_manifest_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    manifest = root / "INBOX" / "feed.toml"
    manifest.write_text('[feed]\nentry_link_header = "X-Newsletter"\n')
    config = make_config(tmp_path, root)
    deliver(
        root,
        "hdr1.eml",
        header_message("hdr-1", [("X-Newsletter", "https://example.com/n1")]),
        T0 - timedelta(hours=1),
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3
    assert entry_links_by_id(feed_text(tmp_path, "inbox"))["hdr-1"] == [
        ("alternate", "https://example.com/n1", "X-Newsletter")
    ]

    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 0

    manifest.unlink()
    deliver(root, "hdr2.eml", header_message("hdr-2"), T0 + timedelta(hours=1))
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1
    links = entry_links_by_id(feed_text(tmp_path, "inbox"))
    assert links["hdr-1"] == [
        ("alternate", "https://example.com/n1", "X-Newsletter")
    ]
    assert links["hdr-2"] == []

    manifest.write_text('[feed]\nentry_link_header = "X-Other"\n')
    deliver(
        root,
        "hdr3.eml",
        header_message("hdr-3", [("X-Other", "https://example.com/other")]),
        T0 + timedelta(hours=3),
    )
    pin_clock(monkeypatch, T0 + timedelta(hours=4))
    assert sync_module.run_sync(config) == 1
    links = entry_links_by_id(feed_text(tmp_path, "inbox"))
    assert links["hdr-1"] == [
        ("alternate", "https://example.com/n1", "X-Newsletter")
    ]
    assert links["hdr-2"] == []
    assert links["hdr-3"] == [
        ("alternate", "https://example.com/other", "X-Other")
    ]


def test_entry_header_links_fall_back_to_body_patterns_per_relation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    (root / "INBOX" / "feed.toml").write_text(
        "[feed]\n"
        "[feed.entry_link_headers]\n"
        'alternate = "X-Newsletter"\n'
        'related = "X-Discussion"\n'
        "[feed.entry_link_patterns]\n"
        "alternate = 'https://body\\.example/alt'\n"
        "related = 'https://body\\.example/related'\n"
        "via = 'https://body\\.example/via'\n"
    )
    raw = header_message(
        "hdr-fallback",
        [
            ("X-Newsletter", "https://header.example/alt"),
            ("X-Discussion", "https://header.example/related"),
        ],
        body=(
            "https://body.example/alt "
            "https://body.example/related "
            "https://body.example/via"
        ),
    )
    deliver(root, "fallback.eml", raw, T0 - timedelta(hours=1))
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    assert entry_links_by_id(feed_text(tmp_path, "inbox"))["hdr-fallback"] == [
        ("alternate", "https://header.example/alt", "X-Newsletter"),
        ("related", "https://header.example/related", "X-Discussion"),
        ("via", "https://body.example/via", None),
    ]


def test_keywords_and_content_language_are_extracted_and_rehydrated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    raw = (
        b"Message-ID: <meta-1@example.com>\r\n"
        b"From: Alice Example <alice@example.com>\r\n"
        b"To: bob@example.org\r\n"
        b"Date: Mon, 13 Jan 2025 12:00:00 +0000\r\n"
        b"Subject: metadata mail\r\n"
        b'Keywords: alpha, "beta, gamma"\r\n'
        b"Content-Language: *, fr-CA, en\r\n"
        b"\r\n"
        b"plain body\r\n"
    )
    deliver(root, "meta1.eml", raw, T0 - timedelta(hours=1))
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    parsed = feedparser.parse(feed_text(tmp_path, "inbox"))
    entry = next(e for e in parsed.entries if e.id == "meta-1@example.com")
    assert [tag["term"] for tag in entry.get("tags", [])] == [
        "alpha",
        "beta, gamma",
    ]
    assert entry.content[0].language == "fr-CA"

    # A later sync re-renders from parsed state; metadata must survive.
    deliver(root, "meta2.eml", message_bytes("meta-2"), T0 + timedelta(hours=1))
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1

    parsed = feedparser.parse(feed_text(tmp_path, "inbox"))
    by_id = {e.id: e for e in parsed.entries}
    preserved = by_id["meta-1@example.com"]
    assert [tag["term"] for tag in preserved.get("tags", [])] == [
        "alpha",
        "beta, gamma",
    ]
    assert preserved.content[0].language == "fr-CA"
    assert by_id["meta-2"].get("tags", []) == []
    assert by_id["meta-2"].content[0].get("language") is None


def test_html_lang_is_preferred_over_content_language_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    config = make_config(
        tmp_path, root, content=(MIMEType.HTML, MIMEType.TEXT)
    )
    multipart = (
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/alternative; boundary=bb\r\n"
        b"Message-ID: <lang-html@example.com>\r\n"
        b"From: Alice Example <alice@example.com>\r\n"
        b"Date: Mon, 13 Jan 2025 12:00:00 +0000\r\n"
        b"Subject: html language\r\n"
        b"Content-Language: fr\r\n"
        b"\r\n"
        b"--bb\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"plain body\r\n"
        b"--bb\r\n"
        b"Content-Type: text/html\r\n"
        b"\r\n"
        b'<html lang="en-US"><body>rich body</body></html>\r\n'
        b"--bb--\r\n"
    )
    deliver(root, "lang-html.eml", multipart, T0 - timedelta(hours=1))
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    parsed = feedparser.parse(feed_text(tmp_path, "inbox"))
    entry = next(e for e in parsed.entries if e.id == "lang-html@example.com")
    assert entry.content[0].type == "text/html"
    assert entry.content[0].language == "en-US"


def test_manifest_removal_reverts_the_feed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    (root / "INBOX" / "feed.toml").write_text('[feed]\ncategory = "lists"\n')
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 1
    assert '<category term="lists"/>' in feed_text(tmp_path, "inbox")

    (root / "INBOX" / "feed.toml").unlink()
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1  # the revert is itself a rewrite
    assert "<category" not in feed_text(tmp_path, "inbox")


def test_icon_file_is_embedded_in_the_feed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    (root / "INBOX" / "icon.png").write_bytes(PNG_BYTES)
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 1
    assert (
        "<icon>data:image/png;base64,"
        + base64.b64encode(PNG_BYTES).decode()
        + "</icon>"
    ) in feed_text(tmp_path, "inbox")


def test_manifest_content_preference_applies_to_new_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import xml.etree.ElementTree as ET

    def body_type(xml: str, entry_id: str) -> str:
        ns = "{http://www.w3.org/2005/Atom}"
        for entry in ET.fromstring(xml).findall(f"{ns}entry"):
            if entry.findtext(f"{ns}id") == entry_id:
                return entry.find(f"{ns}content").get("type")
        raise AssertionError(f"no entry {entry_id!r}")

    multipart = (
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/alternative; boundary=bb\r\n"
        b"Message-ID: <pref-1@example.com>\r\n"
        b"From: Alice Example <alice@example.com>\r\n"
        b"Date: Mon, 13 Jan 2025 12:00:00 +0000\r\n"
        b"Subject: both parts\r\n"
        b"\r\n"
        b"--bb\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"the plain part\r\n"
        b"--bb\r\n"
        b"Content-Type: text/html\r\n"
        b"\r\n"
        b"<b>the html part</b>\r\n"
        b"--bb--\r\n"
    )

    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    deliver(root, "m1.eml", multipart, T0 + timedelta(hours=1))
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 1
    # The default preference is text-first, so the plain part wins.
    assert body_type(feed_text(tmp_path, "inbox"), "pref-1@example.com") == "text"

    (root / "INBOX" / "feed.toml").write_text('[feed]\ncontent = "text/html"\n')
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    # The preference is an extraction-time setting: with no new mail it has
    # no render effect, and already-extracted entries keep their recorded body.
    assert sync_module.run_sync(config) == 0
    assert body_type(feed_text(tmp_path, "inbox"), "pref-1@example.com") == "text"

    multipart2 = multipart.replace(b"pref-1", b"pref-2")
    deliver(root, "m2.eml", multipart2, T0 + timedelta(hours=3))
    pin_clock(monkeypatch, T0 + timedelta(hours=3))
    assert sync_module.run_sync(config) == 1
    xml = feed_text(tmp_path, "inbox")
    assert body_type(xml, "pref-2@example.com") == "html"  # new entry: html wins
    assert body_type(xml, "pref-1@example.com") == "text"  # old entry: unchanged


def test_global_content_preference_and_manifest_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import xml.etree.ElementTree as ET

    def body_type(xml: str, entry_id: str) -> str:
        ns = "{http://www.w3.org/2005/Atom}"
        for entry in ET.fromstring(xml).findall(f"{ns}entry"):
            if entry.findtext(f"{ns}id") == entry_id:
                return entry.find(f"{ns}content").get("type")
        raise AssertionError(f"no entry {entry_id!r}")

    multipart = (
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/alternative; boundary=bb\r\n"
        b"Message-ID: <global-pref-1@example.com>\r\n"
        b"From: Alice Example <alice@example.com>\r\n"
        b"Date: Mon, 13 Jan 2025 12:00:00 +0000\r\n"
        b"Subject: both parts\r\n"
        b"\r\n"
        b"--bb\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\n"
        b"the plain part\r\n"
        b"--bb\r\n"
        b"Content-Type: text/html\r\n"
        b"\r\n"
        b"<b>the html part</b>\r\n"
        b"--bb--\r\n"
    )

    root = make_mailbox(tmp_path)
    config = make_config(
        tmp_path, root, content=(MIMEType.HTML, MIMEType.TEXT)
    )
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3

    deliver(root, "m1.eml", multipart, T0 + timedelta(hours=1))
    pin_clock(monkeypatch, T0 + timedelta(hours=1))
    assert sync_module.run_sync(config) == 1
    assert body_type(
        feed_text(tmp_path, "inbox"), "global-pref-1@example.com"
    ) == "html"

    (root / "INBOX" / "feed.toml").write_text(
        '[feed]\ncontent = "text/plain"\n'
    )
    multipart2 = multipart.replace(b"global-pref-1", b"global-pref-2")
    deliver(root, "m2.eml", multipart2, T0 + timedelta(hours=2))
    pin_clock(monkeypatch, T0 + timedelta(hours=2))
    assert sync_module.run_sync(config) == 1
    xml = feed_text(tmp_path, "inbox")
    assert body_type(xml, "global-pref-1@example.com") == "html"
    assert body_type(xml, "global-pref-2@example.com") == "text"


def test_invalid_manifest_fails_the_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = make_mailbox(tmp_path)
    config = make_config(tmp_path, root)
    (root / "INBOX" / "feed.toml").write_text("[feed]\nlimit = 0\n")
    pin_clock(monkeypatch, T0)
    with pytest.raises(ManifestError, match="limit"):
        sync_module.run_sync(config)


@requires_notmuch
def test_notmuch_engine_honors_folder_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = make_mailbox(tmp_path)
    database = tmp_path / "xapian"
    make_notmuch_db(root, database)
    config = Config(
        engine="notmuch",
        base_url="http://feeds.example.com",
        output_path=tmp_path / "out",
        notmuch_database=database,
        maildir_root=root,
    )
    (root / "INBOX" / "feed.toml").write_text('[feed]\ncategory = "maildir"\n')
    pin_clock(monkeypatch, T0)
    assert sync_module.run_sync(config) == 3
    assert '<category term="maildir"/>' in feed_text(tmp_path, "inbox")

