"""Atom 1.0 rendering and dated-file output for one mail folder.

Rendering goes through Django's feed generator (the same machinery
django.contrib.syndication serves feeds with), extended in the standard
feed_type way: entries normally carry no alternate link -- a message has no
web representation, and RFC 4287 only demands one when an entry has no
content -- unless a folder manifest's entry_link_pattern(s) extracts one from
the body, and the message body is written as <content type="text"|"html">.
"""

import hashlib
import html
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from django.utils import feedgenerator
from django.utils.text import slugify

from .config import Config
from .manifest import EntryLinkPattern, FeedManifest
from .models import LIST_URL_TITLE, Entry, MIMEType

# Dated filename format: the sole sync state for a feed (parseable back
# into the mtime cutoff for the next sync).
_TIMESTAMP = "%Y%m%dT%H%M%SZ"
_SINGLE_ENTRY_LINK_RELS = frozenset({"alternate", "self"})


@dataclass(frozen=True)
class EntryLink:
    rel: str
    href: str


class MailFeed(feedgenerator.Atom1Feed):
    """Atom 1.0 generator implementing the Maildir -> Atom mapping."""

    def __init__(
        self,
        *args,
        extra_links=(),
        icon=None,
        logo=None,
        list_url=None,
        manifest_alternate=False,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._extra_links = tuple(extra_links)
        self._icon = icon
        self._logo = logo
        self._list_url = list_url
        self._manifest_alternate = manifest_alternate

    def add_root_elements(self, handler):
        handler.addQuickElement("title", self.feed["title"])
        if not self._manifest_alternate:
            handler.addQuickElement(
                "link", "", {"rel": "alternate", "href": self.feed["link"]}
            )
        if self.feed["feed_url"] is not None:
            handler.addQuickElement(
                "link", "", {"rel": "self", "href": self.feed["feed_url"]}
            )
        handler.addQuickElement("id", self.feed["id"])
        handler.addQuickElement(
            "updated", feedgenerator.rfc3339_date(self.latest_post_date())
        )
        if self.feed["author_name"] is not None:
            handler.startElement("author", {})
            handler.addQuickElement("name", self.feed["author_name"])
            if self.feed["author_email"] is not None:
                handler.addQuickElement("email", self.feed["author_email"])
            if self.feed["author_link"] is not None:
                handler.addQuickElement("uri", self.feed["author_link"])
            handler.endElement("author")
        if self.feed["subtitle"] is not None:
            handler.addQuickElement("subtitle", self.feed["subtitle"])
        for cat in self.feed["categories"]:
            handler.addQuickElement("category", "", {"term": cat})
        if self.feed["feed_copyright"] is not None:
            handler.addQuickElement("rights", self.feed["feed_copyright"])
        # Atom's feed content model is an xsd:all, so appending the harvested
        # link and manifest links / icon / logo after Django's defaults stays
        # schema-valid.
        if self._list_url is not None:
            # The title marks this link as the harvested one: later sync passes
            # read it back from the state file, while manifest links may use
            # any rel/title without being mistaken for it. A manifest alternate
            # takes over the alternate relation, so demote this link to related
            # while keeping it identifiable for state persistence.
            handler.addQuickElement(
                "link",
                "",
                {
                    "rel": "related" if self._manifest_alternate else "alternate",
                    "href": self._list_url,
                    "title": LIST_URL_TITLE,
                },
            )
        for link in self._extra_links:
            attrs = {"rel": link.rel, "href": link.href}
            if link.title is not None:
                attrs["title"] = link.title
            handler.addQuickElement("link", "", attrs)
        if self._icon is not None:
            handler.addQuickElement("icon", self._icon)
        if self._logo is not None:
            handler.addQuickElement("logo", self._logo)

    def latest_post_date(self):
        # Feed <updated> is the sync time ("attributes modified or entry
        # added"), not the newest entry date: importing old mail must not
        # fake a fresher feed than it is.
        return self.feed["updated"]

    def add_item_elements(self, handler, item):
        handler.addQuickElement("title", item["title"])
        if item["pubdate"] is not None:
            handler.addQuickElement(
                "published", feedgenerator.rfc3339_date(item["pubdate"])
            )
        if item["updateddate"] is not None:
            handler.addQuickElement(
                "updated", feedgenerator.rfc3339_date(item["updateddate"])
            )
        if item["author_name"] is not None:
            handler.startElement("author", {})
            handler.addQuickElement("name", item["author_name"])
            if item["author_email"] is not None:
                handler.addQuickElement("email", item["author_email"])
            handler.endElement("author")
        handler.addQuickElement("id", item["unique_id"])
        for link in item["entry_links"]:
            handler.addQuickElement("link", "", {"rel": link.rel, "href": link.href})
        handler.addQuickElement(
            "content", item["description"], {"type": item["content_type"]}
        )


def slug_for(folder: str) -> str:
    """URL- and filesystem-safe form of a folder path, one segment each."""
    return "/".join(_slug_segment(part) for part in folder.split("/"))


def _slug_segment(name: str) -> str:
    # allow_unicode keeps non-ASCII folder names readable (URLs percent-encode
    # them); anything slugify erases entirely falls back to a stable hash.
    return (
        slugify(name, allow_unicode=True)
        or hashlib.sha256(name.encode()).hexdigest()[:16]
    )


def feed_id(folder: str) -> str:
    """Stable feed IRI from the folder path relative to the Maildir root."""
    return "urn:email-syndicator:" + hashlib.sha256(folder.encode()).hexdigest()[:16]


def feed_url(config: Config, folder: str) -> str:
    """The feed's self URL as served by the application."""
    return f"{config.base_url}/{slug_for(folder)}.xml"


def feeds_root(config: Config) -> Path:
    """The output tree holding one subdirectory per feed (by slug)."""
    return config.output_path / "feeds"


def feed_dir(config: Config, folder: str) -> Path:
    """output_path/feeds/<slug>: holds exactly one dated file per feed."""
    return feeds_root(config) / slug_for(folder)


def parse_dated_name(name: str) -> datetime | None:
    """The sync time encoded in a rendered filename (e.g. 20250113T120000Z.xml)."""
    stem = name.removesuffix(".xml")
    try:
        return datetime.strptime(stem, _TIMESTAMP).replace(tzinfo=UTC)
    except ValueError:
        return None


def state_file_at(directory: Path) -> Path | None:
    """The newest dated file in a feed's output directory, if any.

    Directory-level on purpose: sync addresses it by folder name (slugified),
    serve addresses it by the slug path straight from the URL -- slugs are not
    reversible into names, so neither side re-derives the other.
    """
    if not directory.is_dir():
        return None
    best: tuple[datetime, Path] | None = None
    for path in directory.iterdir():
        stamp = parse_dated_name(path.name)  # non-dated files are not ours
        if stamp is None:
            continue
        if best is None or stamp > best[0]:
            best = (stamp, path)
    return best[1] if best else None


def read_latest(config: Config, folder: str) -> Path | None:
    """The newest dated file for a feed under output_path/feeds/<slug>, if any."""
    return state_file_at(feed_dir(config, folder))


def render_feed(
    config: Config,
    folder: str,
    entries: list[Entry],
    *,
    limit: int | None = None,
    updated: datetime | None = None,
    manifest: FeedManifest | None = None,
    list_url: str | None = None,
) -> str:
    """Render one folder's feed: newest entries first, oldest truncated.

    Feed-level overrides come from the folder's manifest: entry limit,
    extra <link> elements, <category> elements, and <icon>/<logo>.
    ``list_url`` is the harvested List-Url link (sync supplies it, falling
    back to the link recorded in the previous state file).
    """
    manifest = manifest or FeedManifest()
    limit = manifest.limit if limit is None else limit
    limit = config.entry_limit if limit is None else limit
    feed = MailFeed(
        title=folder.rsplit("/", 1)[-1],  # Maildir path basename
        link=config.base_url,  # the OPML document is the site root
        description=None,
        feed_url=feed_url(config, folder),
        feed_guid=feed_id(folder),
        updated=updated or datetime.now(UTC),
        categories=manifest.categories,
        extra_links=manifest.links,
        icon=manifest.icon,
        logo=manifest.logo,
        list_url=list_url,
        manifest_alternate=any(link.rel == "alternate" for link in manifest.links),
    )
    for entry in sorted(entries, key=lambda e: e.updated, reverse=True)[:limit]:
        feed.add_item(
            title=entry.title,
            link=None,
            entry_links=_entry_links(entry, manifest.entry_link_patterns),
            description=entry.body.text,
            content_type=entry.body.content_type,
            author_name=entry.author.name if entry.author else None,
            author_email=entry.author.email if entry.author else None,
            pubdate=entry.published,
            updateddate=entry.updated,
            unique_id=entry.id,
        )
    return feed.writeString("utf-8")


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


def _entry_links(
    entry: Entry, patterns: tuple[EntryLinkPattern, ...]
) -> tuple[EntryLink, ...]:
    if not patterns:
        return ()
    if entry.body.mime_type == MIMEType.HTML:
        collector = _HrefCollector()
        collector.feed(entry.body.text)
        collector.close()
        candidates = collector.hrefs
    else:
        candidates = [entry.body.text]
    links: list[EntryLink] = []
    seen: set[tuple[str, str]] = set()
    single_seen: set[str] = set()
    for spec in patterns:
        if spec.rel in _SINGLE_ENTRY_LINK_RELS and spec.rel in single_seen:
            continue
        url = _pattern_url(candidates, spec.pattern)
        if url is None:
            continue
        key = (spec.rel, url)
        if key in seen:
            continue
        seen.add(key)
        links.append(EntryLink(rel=spec.rel, href=url))
        if spec.rel in _SINGLE_ENTRY_LINK_RELS:
            single_seen.add(spec.rel)
    return tuple(links)


def _pattern_url(candidates: list[str], pattern: re.Pattern[str]) -> str | None:
    for candidate in candidates:
        for match in pattern.finditer(candidate):
            url = _http_url(match.group(0))
            if url is not None:
                return url
    return None


def _http_url(value: str) -> str | None:
    url = html.unescape(value).strip()
    if not url or any(ch.isspace() for ch in url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    return url


def write_feed(
    config: Config, folder: str, xml: str, *, now: datetime | None = None
) -> Path:
    """Atomically replace the feed's dated output file under output_path.

    Only the newest dated file survives: its name is the feed's entire
    sync state (the mtime cutoff for the next sync).
    """
    now = now or datetime.now(UTC)
    slug_dir = feed_dir(config, folder)
    slug_dir.mkdir(parents=True, exist_ok=True)
    dest = slug_dir / f"{now.strftime(_TIMESTAMP)}.xml"
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(xml, encoding="utf-8")
    os.replace(tmp, dest)
    for old in slug_dir.iterdir():
        if old != dest and old.suffix == ".xml":
            old.unlink()
    return dest
