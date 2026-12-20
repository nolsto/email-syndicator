"""Plain value types shared by the engines, render, sync, and serve layers.

These are frozen dataclasses, not Django ORM models -- the project stores no
database. Fat models: every value type knows how to build itself from its raw
source representation (header strings, MIME trees, files on disk), so engines
reduce to thin path enumerators and nothing else parses messages twice or
differently.
"""

import email.policy
import hashlib
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage, MIMEPart
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from enum import StrEnum
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal, Self, cast

import feedparser

from .util import http_url

_URL_IN_ANGLES = re.compile(r"<([^<>]+)>")
_LANGUAGE_TAG = re.compile(r"[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*")
ENTRY_LINK_RELS = ("alternate", "related", "self", "enclosure", "via")
_SINGLE_ENTRY_LINK_RELS = frozenset({"alternate", "self"})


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


class Scope(StrEnum):
    ENTRY = "entry"
    FEED = "feed"


@dataclass(frozen=True)
class Header:
    name: str

    def urls_in(self, msg: EmailMessage) -> tuple[str, ...]:
        out: list[str] = []
        for raw in msg.get_all(self.name, []):
            text = str(raw)
            candidates = _URL_IN_ANGLES.findall(text)
            if not candidates:
                # Preserve existing bare-URL tolerance for List-Url.
                candidates = [text]
            for candidate in candidates:
                url = http_url(candidate)
                if url is not None and url not in out:
                    out.append(url)
        return tuple(out)


@dataclass(frozen=True)
class Category:
    term: str

    @classmethod
    def from_message(cls, msg: EmailMessage) -> tuple[Category, ...]:
        terms: list[str] = []
        for raw in msg.get_all("Keywords", []):
            for phrase in _split_header_phrases(str(raw)):
                if phrase not in terms:
                    terms.append(phrase)
        return tuple(cls(term) for term in terms)


@dataclass(frozen=True)
class Language:
    tag: str

    @classmethod
    def from_message(
        cls,
        msg: EmailMessage,
        body: Body | None = None,
    ) -> Language | None:
        if body is not None and body.mime_type is MIMEType.HTML:
            tag = _html_lang(body.text)
            if tag is not None:
                return cls(tag)
        for raw in msg.get_all("Content-Language", []):
            for candidate in str(raw).split(","):
                tag = _valid_language_tag(candidate)
                if tag is not None:
                    return cls(tag)
        return None


@dataclass(frozen=True)
class Link:
    source: Header
    href: str
    scope: Scope
    rel: str = "related"


@dataclass(frozen=True)
class LinkRule:
    source: Header
    scope: Scope
    rel: str = "related"


FEED_LINK_RULES = (
    LinkRule(Header("List-Url"), Scope.FEED, rel="alternate"),
    LinkRule(Header("List-Archive"), Scope.FEED),
    LinkRule(Header("List-Help"), Scope.FEED),
    LinkRule(Header("List-Post"), Scope.FEED),
    LinkRule(Header("List-Subscribe"), Scope.FEED),
    LinkRule(Header("List-Owner"), Scope.FEED),
)

FEED_LINK_RULES_BY_HEADER = {
    rule.source.name: rule for rule in FEED_LINK_RULES
}


@dataclass(frozen=True)
class Metadata:
    links: tuple[Link, ...] = ()
    categories: tuple[Category, ...] = ()
    language: Language | None = None

    @classmethod
    def from_message(
        cls,
        msg: EmailMessage,
        rules: tuple[LinkRule, ...] = FEED_LINK_RULES,
        *,
        body: Body | None = None,
    ) -> Metadata:
        links: list[Link] = []
        for rule in rules:
            links.extend(
                Link(rule.source, href, rule.scope, rule.rel)
                for href in rule.source.urls_in(msg)
            )
        return cls(
            links=tuple(links),
            categories=Category.from_message(msg),
            language=Language.from_message(msg, body),
        )

    @classmethod
    def newest_feed(
        cls,
        entries: Iterable[tuple[datetime, Metadata]],
        previous: Metadata,
    ) -> Metadata:
        """Newest entry with a value wins independently for each feed header."""
        resolved: dict[str, tuple[Link, ...]] = {}

        for _, metadata in sorted(entries, key=lambda item: item[0], reverse=True):
            grouped: dict[str, list[Link]] = {}
            for link in metadata.links:
                if link.scope is Scope.FEED:
                    grouped.setdefault(link.source.name, []).append(link)
            for name, links in grouped.items():
                resolved.setdefault(name, tuple(links))

        previous_grouped: dict[str, list[Link]] = {}
        for link in previous.links:
            if link.scope is Scope.FEED:
                previous_grouped.setdefault(link.source.name, []).append(link)
        for name, links in previous_grouped.items():
            resolved.setdefault(name, tuple(links))

        return cls(
            links=tuple(
                link
                for rule in FEED_LINK_RULES
                for link in resolved.get(rule.source.name, ())
            )
        )

    @classmethod
    def from_feed_links(cls, links) -> Metadata:
        out: list[Link] = []
        for link in links:
            rule = FEED_LINK_RULES_BY_HEADER.get(link.get("title") or "")
            href = link.get("href")
            if rule is not None and href:
                out.append(Link(rule.source, href, rule.scope, rule.rel))
        return cls(links=tuple(out))

    @classmethod
    def from_entry_parsed(
        cls,
        item,
        *,
        content_language: str | None = None,
    ) -> Metadata:
        links: list[Link] = []
        for link in item.get("links", []):
            title = link.get("title")
            href = link.get("href")
            if title and href:
                links.append(
                    Link(
                        Header(title),
                        href,
                        Scope.ENTRY,
                        link.get("rel") or "related",
                    )
                )
        categories = tuple(
            Category(tag["term"])
            for tag in item.get("tags", [])
            if tag.get("term")
        )
        language = (
            Language(content_language)
            if content_language is not None
            else None
        )
        return cls(
            links=tuple(links),
            categories=categories,
            language=language,
        )


@dataclass(frozen=True)
class EntryLinkPattern:
    """One regex pattern for extracting an entry link of a given relation."""

    rel: str
    pattern: re.Pattern[str]

    def url_in(self, candidates: list[str]) -> str | None:
        for candidate in candidates:
            for match in self.pattern.finditer(candidate):
                url = http_url(match.group(0))
                if url is not None:
                    return url
        return None


@dataclass(frozen=True)
class EntryLink:
    rel: str
    href: str
    title: str | None = None

    @classmethod
    def from_metadata(cls, metadata: Metadata) -> tuple[EntryLink, ...]:
        links: list[EntryLink] = []
        seen: set[tuple[str, str]] = set()
        single_seen: set[str] = set()
        for link in metadata.links:
            if link.scope is not Scope.ENTRY:
                continue
            if link.rel in _SINGLE_ENTRY_LINK_RELS and link.rel in single_seen:
                continue
            key = (link.rel, link.href)
            if key in seen:
                continue
            seen.add(key)
            links.append(
                cls(rel=link.rel, href=link.href, title=link.source.name)
            )
            if link.rel in _SINGLE_ENTRY_LINK_RELS:
                single_seen.add(link.rel)
        return tuple(links)

    @classmethod
    def from_body(
        cls,
        content_type: Literal["text", "html"],
        text: str,
        patterns: tuple[EntryLinkPattern, ...],
    ) -> tuple[EntryLink, ...]:
        """Extract entry links by matching body text or HTML href candidates."""
        if not patterns:
            return ()
        if content_type == "html":
            collector = _HrefCollector()
            collector.feed(text)
            collector.close()
            candidates = collector.hrefs
        else:
            candidates = [text]
        links: list[EntryLink] = []
        seen: set[tuple[str, str]] = set()
        single_seen: set[str] = set()
        for spec in patterns:
            if spec.rel in _SINGLE_ENTRY_LINK_RELS and spec.rel in single_seen:
                continue
            url = spec.url_in(candidates)
            if url is None:
                continue
            key = (spec.rel, url)
            if key in seen:
                continue
            seen.add(key)
            links.append(cls(rel=spec.rel, href=url))
            if spec.rel in _SINGLE_ENTRY_LINK_RELS:
                single_seen.add(spec.rel)
        return tuple(links)

    @classmethod
    def for_entry(
        cls,
        metadata: Metadata,
        content_type: Literal["text", "html"],
        text: str,
        patterns: tuple[EntryLinkPattern, ...],
    ) -> tuple[EntryLink, ...]:
        header_links = cls.from_metadata(metadata)
        body_links = cls.from_body(content_type, text, patterns)
        header_rels = {link.rel for link in header_links}
        combined = (
            *header_links,
            *(link for link in body_links if link.rel not in header_rels),
        )
        order = {rel: i for i, rel in enumerate(ENTRY_LINK_RELS)}
        return tuple(
            sorted(combined, key=lambda link: order.get(link.rel, len(order)))
        )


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
    # Feed-scoped metadata is recorded only at feed level, so rehydrated entries
    # recover entry-scoped metadata (links with a header-title marker) and sync
    # reads emitted feed-level elements back as the feed fallback.
    metadata: Metadata = field(default_factory=Metadata)

    @classmethod
    def from_file(
        cls,
        path: Path,
        folder: str,
        *,
        body_pref: tuple[MIMEType, ...] = tuple(MIMEType),
        link_rules: tuple[LinkRule, ...] = FEED_LINK_RULES,
    ) -> Entry:
        """Build an entry from a message file.

        ``folder`` is the normalized feed folder (see normalize_folder); it and
        the filename anchor the fallback id so both engines agree on identity.
        ``body_pref`` orders candidate body types.
        """
        parser = BytesParser(policy=email.policy.default)
        msg = parser.parsebytes(path.read_bytes())
        raw_id = msg.get("message-id")  # structured headers are str subclasses
        body = Body.from_message(msg, prefer=body_pref)

        return cls(
            id=cls.make_id(
                str(raw_id) if raw_id is not None else None, folder, path.name
            ),
            title=" ".join(msg.get("subject", "").split()),  # single normalized line
            author=Author.from_message(msg),
            published=_published_for(msg),
            updated=datetime.fromtimestamp(path.stat().st_mtime, tz=UTC),
            body=body,
            metadata=Metadata.from_message(msg, link_rules, body=body),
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
            metadata=Metadata.from_entry_parsed(
                item, content_language=content.get("language")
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
    and harvested feed metadata are read back so a quiet sync pass can
    re-render the same feed and the OPML index can be built without parsing
    feed documents anywhere else.
    """

    path: Path
    raw: bytes
    entries: tuple[Entry, ...]
    metadata: Metadata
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
            metadata=Metadata.from_feed_links(links),
            title=parsed.feed.get("title") or "",
            xml_url=_link_href(links, rel="self") or "",
        )


def _link_href(links, *, rel: str) -> str | None:
    for link in links:
        if link.get("rel") == rel:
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


def _split_header_phrases(value: str) -> tuple[str, ...]:
    """Split an RFC 5322 phrase list, respecting quoted commas and escapes."""
    raw_phrases: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False
    for ch in value:
        if escaped:
            buf.append(ch)
            escaped = False
        elif in_quotes and ch == "\\":
            escaped = True
        elif ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            raw_phrases.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    raw_phrases.append("".join(buf))
    return tuple(
        phrase
        for raw in raw_phrases
        if (phrase := " ".join(raw.split()))
    )


def _valid_language_tag(value: str) -> str | None:
    tag = value.strip()
    return tag if _LANGUAGE_TAG.fullmatch(tag) else None


def _html_lang(text: str) -> str | None:
    parser = _HtmlLangParser()
    parser.feed(text)
    parser.close()
    return parser.lang


class _HtmlLangParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.lang: str | None = None
        self._seen_html = False

    def handle_starttag(self, tag, attrs) -> None:
        self._on_tag(tag, attrs)

    def handle_startendtag(self, tag, attrs) -> None:
        self._on_tag(tag, attrs)

    def _on_tag(self, tag, attrs) -> None:
        if tag != "html" or self._seen_html:
            return
        self._seen_html = True
        values = dict(attrs)
        for attr in ("lang", "xml:lang"):
            candidate = values.get(attr)
            if candidate is not None:
                tag_value = _valid_language_tag(candidate)
                if tag_value is not None:
                    self.lang = tag_value
                    return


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


class _HrefCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for name, value in attrs:
            if name.lower() == "href" and value:
                self.hrefs.append(value)
