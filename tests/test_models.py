"""Tests for the fat model layer (models.py): normalize_folder, Author, Body, Entry."""

from __future__ import annotations

import email.policy
from datetime import UTC, datetime
from email.parser import BytesParser
from pathlib import Path

import pytest
from maildir_fixture import make_maildir

from email_syndicator.models import (
    Author,
    Body,
    Entry,
    Header,
    Link,
    MIMEType,
    Scope,
)
from email_syndicator.util import normalize_folder


def _parse(raw: bytes):
    return BytesParser(policy=email.policy.default).parsebytes(raw)


# ---------------------------------------------------------------------------
# normalize_folder
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("folder_rel", "expected"),
    [
        (None, None),  # no message directory at all
        ("INBOX/new", "INBOX"),
        ("Mail/a/cur", "Mail/a"),
        ("a/b/c/tmp", "a/b/c"),  # tmp holds transient writes; maildir c owns them
        ("new", None),  # directly under the root's new/ -> no owning folder
        ("", None),  # empty root path
        (".", None),  # bare mailbox root has no feed of its own in v1
        ("Mail/", "Mail"),  # trailing slash noise is ignored
    ],
)
def test_normalize_folder(folder_rel, expected):
    assert normalize_folder(folder_rel) == expected


# ---------------------------------------------------------------------------
# Entry.from_file — integration over real files on disk
# ---------------------------------------------------------------------------

_STANDARD_UPDATED = datetime(2025, 1, 13, 12, 0, tzinfo=UTC)


def test_entry_standard_fields(tmp_path: Path):
    path, _ = make_maildir(tmp_path)
    entry = Entry.from_file(path, "INBOX")
    assert entry.id == "test-001@example.com"  # msg-id used as-is without brackets
    assert entry.title == "hello world"
    assert entry.author is not None and (entry.author.name, entry.author.email) == (
        "Alice Example",
        "alice@example.com",
    )
    # no Received headers in the standard fixture -> falls back to Date
    assert entry.published == datetime(2025, 1, 13, 12, 0, tzinfo=UTC)
    assert entry.updated == _STANDARD_UPDATED
    assert (entry.body.mime_type, entry.body.text) == (
        MIMEType.TEXT,
        "plain body line one",
    )


def test_entry_subject_folding_and_encoded_words(tmp_path: Path):
    raw = b"Subject: one =?utf-8?q?Caf=C3=A9?= two\r\n\tthree\r\n\r\nx\r\n"
    path, _ = make_maildir(tmp_path, raw=raw)
    entry = Entry.from_file(path, "INBOX")
    # RFC2047 words decoded per declared charset; folding normalized to one line
    assert entry.title == "one Caf\u00e9 two three"


def test_entry_subject_legacy_single_byte_charset(tmp_path: Path):
    raw = b"Subject: =?iso-8859-1?q?=E9l=E8ve?= ok\r\n\r\nx\r\n"
    path, _ = make_maildir(tmp_path, raw=raw)
    entry = Entry.from_file(path, "INBOX")
    assert entry.title == "\u00e9l\u00e8ve ok"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # newest hop arrives first (relays prepend), so the first valid Received wins
        (
            b"Received: from a by b; Wed, 15 Jan 2025 10:00:00 +0000\r\n"  # noqa: ISC004
            b"Received: from c by d; Tue, 14 Jan 2025 09:30:00 +0000\r\n",
            datetime(2025, 1, 15, 10, 0, tzinfo=UTC),
        ),
        # malformed values are skipped, not fatal
        (
            b"Received: garbage value here\r\n"  # noqa: ISC004
            b"Received: from a by b; Wed, 15 Jan 2025 10:00:00 +0000\r\n",
            datetime(2025, 1, 15, 10, 0, tzinfo=UTC),
        ),
        # no Received at all -> Date header is the fallback
        (
            b"Date: Thu, 16 Jan 2025 08:00:00 +0100\r\n",
            datetime(2025, 1, 16, 7, 0, tzinfo=UTC),
        ),  # normalized to UTC
        (b"", None),  # nothing usable -> absent
    ],
)
def test_entry_published_source(tmp_path: Path, raw: bytes, expected):
    full = b"Subject: s\r\n" + raw + b"\r\nbody\r\n"
    path, _ = make_maildir(tmp_path, raw=full)
    entry = Entry.from_file(path, "INBOX")
    assert entry.published == expected


def test_entry_without_message_id_uses_hash_fallback(tmp_path: Path):
    raw = b"Subject: s\r\n\r\nbody\r\n"  # no Message-ID header at all
    path, name = make_maildir(tmp_path, raw=raw)
    entry = Entry.from_file(path, "INBOX")
    assert entry.id == Entry.make_id(None, "INBOX", name)
    assert entry.id.startswith("urn:email-syndicator:")


def test_entry_list_url_header_strips_brackets(tmp_path: Path):
    raw = (
        b"List-Url: <https://lists.example.com/archive>\r\n"
        b"Subject: s\r\n\r\nbody\r\n"
    )
    path, _ = make_maildir(tmp_path, raw=raw)
    assert Entry.from_file(path, "INBOX").metadata.links == (
        Link(Header("List-Url"), "https://lists.example.com/archive", Scope.FEED, "alternate"),
    )


def test_entry_list_url_tolerates_bare_url_and_empty_headers(tmp_path: Path):
    raw = (
        b"List-Url:\r\n"
        b"List-Url: https://lists.example.com/plain\r\n"
        b"Subject: s\r\n\r\nbody\r\n"
    )
    path, _ = make_maildir(tmp_path, raw=raw)
    assert Entry.from_file(path, "INBOX").metadata.links == (
        Link(Header("List-Url"), "https://lists.example.com/plain", Scope.FEED, "alternate"),
    )


def test_entry_list_url_absent_is_empty(tmp_path: Path):
    path, _ = make_maildir(tmp_path, raw=b"Subject: s\r\n\r\nbody\r\n")
    assert Entry.from_file(path, "INBOX").metadata.links == ()


def test_entry_tolerates_empty_and_bare_body_files(tmp_path: Path):
    path, _ = make_maildir(tmp_path, raw=b"")  # zero-byte file is parseable by stdlib
    entry = Entry.from_file(path, "INBOX")
    assert entry.body == Body(mime_type=MIMEType.TEXT, text="")
    assert entry.title == "" and entry.author is None

    path2, _ = make_maildir(tmp_path, folder="Plain", raw=b"Subject: s\r\n\r\n")
    # headers with no body: the entry is still well-formed, just empty
    assert Entry.from_file(path2, "Plain").body.text == ""


# ---------------------------------------------------------------------------
# Author
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Alice Example <alice@example.com>", ("Alice Example", "alice@example.com")),
        # no display name: the address doubles as the feed-facing label
        (
            "<plain-address@example.org>",
            ("plain-address@example.org", "plain-address@example.org"),
        ),
        ("", None),
        (None, None),
    ],
)
def test_author_from_message(value: str | None, expected):
    message = _parse(
        (
            f"MIME-Version: 1.0\r\nContent-Type: text/plain\r\nFrom: {value}\r\n"
            if value
            else "\r\nthe body\r\n"
        ).encode()
    )
    if expected is None:
        assert Author.from_message(message) is None
    else:
        author = Author.from_message(message)
        assert author is not None and (author.name, author.email) == expected


# ---------------------------------------------------------------------------
# Body
# ---------------------------------------------------------------------------

_MULTIPART_ALTERNATIVE: bytes = (
    b"MIME-Version: 1.0\r\n"
    b"Content-Type: multipart/alternative; boundary=bnd\r\n"
    b"\r\n--bnd\r\n"
    b"Content-Type: text/plain\r\n"
    b"\r\nplain body here\r\n"
    b"--bnd\r\n"
    b"Content-Type: text/html\r\n"
    b"\r\n<p>html body here</p>\r\n"
    b"--bnd--\r\n"
)


def test_body_from_message_prefers_plain_by_default():
    body = Body.from_message(_parse(_MULTIPART_ALTERNATIVE))
    assert (body.mime_type, body.text) == (MIMEType.TEXT, "plain body here")


def test_body_from_message_honors_preference_order():
    reversed_prefer: tuple[MIMEType, ...] = (MIMEType.HTML, MIMEType.TEXT)
    body = Body.from_message(_parse(_MULTIPART_ALTERNATIVE), prefer=reversed_prefer)
    assert (body.mime_type, body.text) == (MIMEType.HTML, "<p>html body here</p>")


def test_body_from_message_falls_back_to_whatever_text_exists():
    raw = b"Content-Type: text/html\r\n\r\n<p>only html</p>\r\n"
    body = Body.from_message(_parse(raw))
    assert (body.mime_type, body.text) == (MIMEType.HTML, "<p>only html</p>")


def test_body_from_message_ignores_attachments():
    raw = (
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=bnd\r\n"
        b"\r\n--bnd\r\n"
        b"Content-Type: application/octet-stream; name=x.bin\r\n"
        b"Content-Disposition: attachment; filename=x.bin\r\n"
        b"\r\nBINBYTES\r\n"
        b"--bnd\r\n"
        b"Content-Type: text/plain\r\n"
        b"\r\nthe real body\r\n"
        b"--bnd--\r\n"
    )
    body = Body.from_message(_parse(raw))
    assert (body.mime_type, body.text) == (MIMEType.TEXT, "the real body")


def test_body_from_message_with_no_text_part_is_empty_text():
    raw = (
        b"MIME-Version: 1.0\r\n"
        b"Content-Type: multipart/mixed; boundary=bnd\r\n"
        b"\r\n--bnd\r\n"
        b"Content-Type: application/octet-stream\r\n"
        b"\r\nBINBYTES\r\n"
        b"--bnd--\r\n"
    )
    assert Body.from_message(_parse(raw)) == Body(mime_type=MIMEType.TEXT, text="")


# ---------------------------------------------------------------------------
# Entry.make_id
# ---------------------------------------------------------------------------


def test_make_id_prefers_message_id_verbatim():
    # msg-ids are unique IRIs; only the angle brackets go
    assert (
        Entry.make_id("<msg.20250101.abc@example.net>", "INBOX", "x")
        == "msg.20250101.abc@example.net"
    )
    assert Entry.make_id("bare-id.example", "INBOX", "x") == "bare-id.example"


@pytest.mark.parametrize("raw_id", [None, "", "<>"])  # absent or degenerate ids
def test_make_id_falls_back_to_location_hash(raw_id):
    entry_a = Entry.make_id(raw_id, "Mail/a", "1736900000.0.M1")
    assert entry_a.startswith("urn:email-syndicator:")
    # deterministic for the same location...
    assert entry_a == Entry.make_id(None, "Mail/a", "1736900000.0.M1")
    # ...but distinct across folders or filenames (stable when the engine changes)
    assert entry_a != Entry.make_id(None, "Mail/b", "1736900000.0.M1")
    assert entry_a != Entry.make_id(None, "Mail/a", "different.2.M2")
