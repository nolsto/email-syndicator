"""Plain value types shared by the engines, render, sync, and serve layers.

These are frozen dataclasses, not Django ORM models -- the project stores no
database. Fat models: every value type knows how to build itself from its raw
source representation (header strings, MIME trees, files on disk), so engines
reduce to thin path enumerators and nothing else parses messages twice or
differently.
"""

import email.policy
import hashlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage, MIMEPart
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, Self, cast

import feedparser

#: Title marker on the feed-level <link> harvested from the List-Url header;
#: the renderer writes it and FeedState reads it back from the dated state file.
LIST_URL_TITLE = "List-Url"


class MIMEType(StrEnum):
    TEXT = "text/plain"
    HTML = "text/html"

    @classmethod
    def from_content_type(cls, ct) -> Self:
        if ct == "html":
            return cls.HTML
        elif ct == "text":
            return cls.TEXT
        return cls(ct)

    @classmethod
    def parse_preference(cls, value: object) -> tuple[Self, ...]:
        """Parse a content preference string or list into unique MIME types."""
        if isinstance(value, str):
            values: list[object] = [value]
        elif isinstance(value, list) and value:
            values = value
        else:
            raise ValueError("content must be a type or a non-empty list of types")
        out: list[Self] = []
        for item in values:
            if not isinstance(item, str):
                raise TypeError("content entries must be strings")
            try:
                ctype = cls(item)
            except ValueError:
                raise ValueError(
                    "content types must be 'text/plain' or 'text/html' "
                    f"(got {item!r})"
                ) from None
            if ctype not in out:
                out.append(ctype)
        return tuple(out)


@dataclass(frozen=True)
class Author:
    name: str  # display name; falls back to the address when absent
    email: str

    @classmethod
    def from_message(cls, msg: EmailMessage) -> Author | None:
        value = msg.get("from", "")
        if not value.strip():
            return None
        display, addr = parseaddr(value)
        if not display and not addr:
            return None
        # Feed readers want something human-ish to show when no display name.
        return cls(name=display or addr, email=addr)

    def __str__(self) -> str:
        if self.name == self.email:
            return self.name
        return f"{self.name} <{self.email}>"


@dataclass(frozen=True)
class Body:
    mime_type: MIMEType
    text: str

    @property
    def content_type(self) -> Literal["text", "html"]:
        if self.mime_type == MIMEType.HTML:
            return "html"
        else:
            return "text"

    @classmethod
    def from_message(
        cls,
        msg: EmailMessage,
        prefer: tuple[MIMEType, ...] = tuple(MIMEType),
    ) -> Body:
        """Pick the best body of a (possibly multipart) message.

        ``prefer`` orders candidate body types; non-text parts are ignored and
        whitespace is trimmed off the trailing end for stable output.
        """
        candidates: list[tuple[MIMEType, str]] = []

        def walk(part: MIMEPart) -> None:
            if part.is_multipart():
                for child in part.get_payload():
                    walk(cast(MIMEPart, child))
                return
            if part.get_content_type() in MIMEType:
                ctype = MIMEType(part.get_content_type())
            else:
                return
            try:
                content = part.get_content()
            except KeyError:
                return
            candidates.append((ctype, "" if content is None else str(content)))

        walk(msg)
        for wanted in prefer:
            for ctype, text in candidates:
                if ctype == wanted and text.strip():
                    return cls(wanted, text.rstrip())
        if candidates:
            ctype, text = candidates[0]
            return cls(ctype, text.rstrip())
        return cls(MIMEType.TEXT, "")


@dataclass(frozen=True)
class Entry:
    """One message mapped to its Atom 1.0 entry fields."""

    id: str  # stable IRI: Message-ID when valid, else a deterministic hash
    title: str
    author: Author | None
    published: datetime | None  # RFC5322 semantics; may be absent entirely
    updated: datetime  # always present (file mtime, UTC-aware)
    body: Body
    # Feed-level link hint from the List-Url header; not recorded per entry in
    # the rendered XML, so rehydrated entries carry None (sync reads the
    # emitted feed-level link back as the fallback).
    list_url: str | None = None

    @classmethod
    def from_file(
        cls, path: Path, folder: str, *, body_pref: tuple[MIMEType, ...] = tuple(MIMEType)
    ) -> Entry:
        """Build an entry from a message file.

        ``folder`` is the normalized feed folder (see normalize_folder); it and
        the filename anchor the fallback id so both engines agree on identity.
        ``body_pref`` orders candidate body types.
        """
        parser = BytesParser(policy=email.policy.default)
        msg = parser.parsebytes(path.read_bytes())
        raw_id = msg.get("message-id")  # structured headers are str subclasses

        return cls(
            id=cls.make_id(
                str(raw_id) if raw_id is not None else None, folder, path.name
            ),
            title=" ".join(msg.get("subject", "").split()),  # single normalized line
            author=Author.from_message(msg),
            published=_published_for(msg),
            updated=datetime.fromtimestamp(path.stat().st_mtime, tz=UTC),
            body=Body.from_message(msg, prefer=body_pref),
            list_url=_list_url_for(msg),
        )

    @classmethod
    def from_parsed(cls, item) -> Entry:
        """Rebuild an entry from feedparser's parse of a rendered feed."""
        content = item["content"][0]  # every entry we have rendered carries <content>
        return cls(
            id=item["id"],
            title=item.get("title") or "",
            author=_author_from_parsed(item),
            published=_as_utc(item.get("published_parsed")),
            updated=_as_utc(item.get("updated_parsed")),
            body=Body(
                mime_type=MIMEType.from_content_type(content.type),
                text=content.value,
            ),
        )

    @staticmethod
    def make_id(message_id: str | None, folder: str, filename: str) -> str:
        """Stable IRI for an entry.

        A Message-ID is a globally unique IRI and is used as-is (angle brackets
        stripped). The stdlib parser already truncates malformed values, so the
        only value we must reject is empty; then fall back to a deterministic
        hash of the message's location inside the mailbox, which stays stable
        when the engine changes.
        """
        if message_id:
            cleaned = message_id.strip().lstrip("<").rstrip(">").strip()
            if cleaned:
                return cleaned
        key = f"{folder}/{filename}" if folder else filename
        return "urn:email-syndicator:" + hashlib.sha256(key.encode()).hexdigest()


class UnreadableFeedState(ValueError):
    """A rendered feed file on disk is not well-formed XML."""


@dataclass(frozen=True)
class FeedMeta:
    """Feed-level metadata needed by the OPML index.

    Deliberately avoids feedparser and entry bodies: the OPML request only
    needs the title and self link, while a full FeedState parse would process
    every rendered HTML body on disk. iterparse still walks the whole document
    so malformed state fails loudly, and clears elements as it goes to keep
    memory flat.
    """

    title: str
    xml_url: str

    @classmethod
    def from_file(cls, path: Path) -> FeedMeta:
        title = ""
        xml_url = ""
        depth = 0
        try:
            for event, elem in ET.iterparse(path, events=("start", "end")):
                if event == "start":
                    depth += 1
                    continue
                depth -= 1
                # Direct children of the Atom <feed> end at depth 1.
                if depth == 1 and isinstance(elem.tag, str):
                    tag = elem.tag.rsplit("}", 1)[-1]
                    if tag == "title":
                        title = elem.text or ""
                    elif tag == "link" and elem.get("rel") == "self":
                        xml_url = elem.get("href") or ""
                elem.clear()
        except ET.ParseError as e:
            raise UnreadableFeedState(
                f"unreadable feed state at {path}: {e}"
            ) from None
        return cls(title=title, xml_url=xml_url)


@dataclass(frozen=True)
class FeedState:
    """A feed's latest rendered XML file, rehydrated for sync and serve.

    The dated filename is sync's mtime cutoff; the entries, title, self link,
    and harvested List-Url link are read back so a quiet sync pass can
    re-render the same feed and the OPML index can be built without parsing
    feed documents anywhere else.
    """

    path: Path
    raw: bytes
    entries: tuple[Entry, ...]
    list_url: str | None
    title: str
    xml_url: str

    @classmethod
    def from_file(cls, path: Path) -> FeedState:
        raw = path.read_bytes()
        parsed = feedparser.parse(raw)
        # A corrupt or hand-edited state file must not silently drop entries a
        # previous pass already served.
        if parsed.bozo:
            raise UnreadableFeedState(
                f"unreadable feed state at {path}: {parsed.get('bozo_exception')}"
            )
        links = parsed.feed.get("links", [])
        return cls(
            path=path,
            raw=raw,
            entries=tuple(Entry.from_parsed(item) for item in parsed.entries),
            list_url=_link_href(links, title=LIST_URL_TITLE),
            title=parsed.feed.get("title") or "",
            xml_url=_link_href(links, rel="self") or "",
        )


def _link_href(links, *, rel: str | None = None, title: str | None = None) -> str | None:
    for link in links:
        if rel is not None and link.get("rel") != rel:
            continue
        if title is not None and link.get("title") != title:
            continue
        return link.get("href") or None
    return None


def _author_from_parsed(item) -> Author | None:
    authors = item.get("authors") or []
    if not authors:
        return None
    name, addr = authors[0].get("name"), authors[0].get("email")
    if not name and not addr:
        return None
    return Author(name=name or "", email=addr or "")


def _as_utc(parsed_time) -> datetime | None:
    """feedparser's ``*_parsed`` structs are UTC."""
    if not parsed_time:
        return None
    return datetime(*parsed_time[:6], tzinfo=UTC)


def _list_url_for(msg: EmailMessage) -> str | None:
    # List-Url values follow the RFC 2369 <url> convention; bare URLs are
    # tolerated, and an empty header falls through to the next one.
    for raw in msg.get_all("list-url", []):
        value = str(raw).strip()
        if value.startswith("<") and value.endswith(">"):
            value = value[1:-1].strip()
        if value:
            return value
    return None


def _published_for(msg: EmailMessage) -> datetime | None:
    # Relays prepend their Received header, so the first one in file order is
    # the newest hop (closest to arrival). Skip malformed values.
    for raw in msg.get_all("received", []):
        parsed = _parse_date(str(raw))
        if parsed is not None:
            return parsed
    return _parse_date(str(msg.get("date") or ""))


def _parse_date(value: str) -> datetime | None:
    # Date headers parse whole; Received headers carry "from X by Y; <date>"
    # prefixes, so each ';'-separated clause is tried until one parses.
    for candidate in (value, *value.split(";")):
        try:
            dt = parsedate_to_datetime(candidate.strip())
        except (TypeError, ValueError):
            continue
        # parsedate_to_datetime returns naive datetimes for "-0000"; treat as UTC.
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    return None
