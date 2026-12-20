"""Per-folder feed manifests: an optional feed.toml in a Maildir folder.

A manifest amends one feed's rendering (entry limit, extra links,
categories, icon/logo, body-type preference). Files named icon.png /
logo.png in the same directory are picked up automatically; an explicit
manifest key wins over the file. Both engines address feeds by
Maildir-relative folder, so the manifest works for either; with notmuch, a
manifest requires maildir_root to be configured.

Invalid manifests fail the sync loudly (ManifestError is a ConfigError,
which the CLI reports as a one-line error and exit 2): a silently
ignored manifest would make feed.toml edits no-op without saying so.

All keys take effect at render time, so they apply to the whole feed
immediately -- except ``content`` and ``entry_link_headers``, which take
effect when a message is extracted: entries already recorded in the dated
state file keep what they were extracted with until the state is rebuilt
(delete the feed's dated file to force that).
"""

import base64
import binascii
import re
import tomllib
import warnings
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Self

from .config import ConfigError
from .models import (
    ENTRY_LINK_RELS,
    EntryLinkPattern,
    Header,
    LinkRule,
    MIMEType,
    Scope,
)

#: Feed-level manifest file, a sibling of the folder's new/cur leaves.
MANIFEST_NAME = "feed.toml"

_ICON_FILES = {"icon": "icon.png", "logo": "logo.png"}

_KEYS = (
    "limit",
    "link",
    "links",
    "category",
    "categories",
    "icon",
    "logo",
    "content",
    "entry_link_pattern",
    "entry_link_patterns",
    "entry_link_header",
    "entry_link_headers",
)


class ManifestError(ConfigError):
    """An invalid per-folder feed manifest."""


@dataclass(frozen=True)
class FeedLink:
    """One feed-level <link> element from the manifest."""

    href: str
    rel: str = "alternate"
    title: str | None = None


@dataclass(frozen=True)
class FeedManifest:
    """Feed-level overrides from one folder's feed.toml (+ icon files).

    All fields default to "no override"; an all-default manifest renders
    the feed exactly as before manifests existed.
    """

    limit: int | None = None
    links: tuple[FeedLink, ...] = ()
    categories: tuple[str, ...] = ()
    icon: str | None = None  # data: URI
    logo: str | None = None  # data: URI
    body_pref: tuple[MIMEType, ...] | None = None
    entry_link_patterns: tuple[EntryLinkPattern, ...] = ()
    entry_link_rules: tuple[LinkRule, ...] = ()

    @classmethod
    def load(cls, folder_dir: Path | None) -> Self:
        """Build the manifest for one feed directory (None -> defaults)."""
        if folder_dir is None or not folder_dir.is_dir():
            return cls()
        path = folder_dir / MANIFEST_NAME
        table: dict = {}
        if path.is_file():
            try:
                data = tomllib.loads(path.read_text(encoding="utf-8"))
            except tomllib.TOMLDecodeError as e:
                raise ManifestError(f"{path}: invalid TOML: {e}") from e
            if not isinstance(data.get("feed"), dict):
                raise ManifestError(f"{path}: missing [feed] table")
            table = data["feed"]
            unknown = set(table) - set(_KEYS)
            if unknown:
                warnings.warn(
                    f"Ignoring unknown feed manifest keys in {path}: "
                    f"{', '.join(sorted(unknown))}"
                )
        manifest = cls._from_table(table, path)
        return cls._with_image_files(manifest, folder_dir)

    @classmethod
    def _from_table(cls, table: dict, path: Path) -> Self:
        def one_of(singular: str, plural: str):
            # Singular is shorthand for the plural; both at once is ambiguous.
            if singular in table and plural in table:
                raise ManifestError(
                    f"{path}: use either '{singular}' or '{plural}', not both"
                )
            return table.get(singular, table.get(plural))

        return cls(
            limit=_validate_limit(table.get("limit"), path),
            links=_validate_links(one_of("link", "links"), path),
            categories=_validate_categories(one_of("category", "categories"), path),
            icon=_validate_data_uri(table.get("icon"), "icon", path),
            logo=_validate_data_uri(table.get("logo"), "logo", path),
            body_pref=_validate_content(table.get("content"), path),
            entry_link_patterns=_validate_entry_link_patterns(table, path),
            entry_link_rules=_validate_entry_link_headers(table, path),
        )

    @classmethod
    def _with_image_files(cls, manifest: Self, folder_dir: Path) -> Self:
        """icon.png / logo.png fill in any image the manifest left unset."""
        icon = manifest.icon or _image_data_uri(folder_dir / _ICON_FILES["icon"])
        logo = manifest.logo or _image_data_uri(folder_dir / _ICON_FILES["logo"])
        if icon == manifest.icon and logo == manifest.logo:
            return manifest
        return replace(manifest, icon=icon, logo=logo)


def _fail(path: Path, problem: str) -> None:
    raise ManifestError(f"{path}: {problem}")


def _validate_limit(value: object, path: Path) -> int | None:
    if value is None:
        return None
    # bool is an int subclass in Python; limit = true is a typo, not 1.
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        _fail(path, "'limit' must be a positive integer")
    return value


def _validate_links(value: object, path: Path) -> tuple[FeedLink, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        _fail(path, "'links' must be a URL or a list of URLs and tables")
    out: list[FeedLink] = []
    for i, item in enumerate(value):
        if isinstance(item, str):
            if not item.strip():
                _fail(path, f"links[{i}] is an empty URL")
            out.append(FeedLink(href=item.strip()))
        elif isinstance(item, dict):
            href = item.get("href")
            if not isinstance(href, str) or not href.strip():
                _fail(path, f"links[{i}] needs an 'href' URL")
            rel = item.get("rel", "alternate")
            if not isinstance(rel, str) or not rel.strip():
                _fail(path, f"links[{i}] 'rel' must be a non-empty string")
            title = item.get("title")
            if title is not None and not isinstance(title, str):
                _fail(path, f"links[{i}] 'title' must be a string")
            out.append(FeedLink(href=href.strip(), rel=rel.strip(), title=title))
        else:
            _fail(path, f"links[{i}] must be a URL or a {{href, rel, title}} table")
    return tuple(out)


def _validate_categories(value: object, path: Path) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        _fail(path, "'categories' must be a string or a list of strings")
    out: list[str] = []
    for i, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            _fail(path, f"categories[{i}] must be a non-empty string")
        out.append(item.strip())
    return tuple(out)


def _validate_data_uri(value: object, key: str, path: Path) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(path, f"'{key}' must be a base64-encoded string")
    try:
        base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        _fail(path, f"'{key}' is not valid base64")
    return f"data:image/png;base64,{value}"


def _validate_content(
    value: object, path: Path
) -> tuple[MIMEType, ...] | None:
    """Body-type preference override; None inherits the global config."""
    if value is None:
        return None
    try:
        return MIMEType.parse_preference(value)
    except (TypeError, ValueError) as e:
        _fail(path, str(e))


def _validate_entry_link_patterns(
    table: dict, path: Path
) -> tuple[EntryLinkPattern, ...]:
    single = table.get("entry_link_pattern")
    mapped = table.get("entry_link_patterns")
    if mapped is not None and not isinstance(mapped, dict):
        _fail(path, "'entry_link_patterns' must map link relations to regex patterns")
    if isinstance(mapped, dict) and single is not None and "alternate" in mapped:
        _fail(
            path,
            "use either 'entry_link_pattern' or 'entry_link_patterns.alternate', not both",
        )
    out: list[EntryLinkPattern] = []
    if single is not None:
        out.append(
            EntryLinkPattern(
                rel="alternate",
                pattern=_compile_entry_link_pattern(single, "entry_link_pattern", path),
            )
        )
    if isinstance(mapped, dict):
        if not mapped:
            _fail(path, "'entry_link_patterns' must contain at least one relation")
        unknown = set(mapped) - set(ENTRY_LINK_RELS)
        if unknown:
            _fail(
                path,
                "unknown entry link relation(s) in 'entry_link_patterns': "
                f"{', '.join(sorted(unknown))}",
            )
        for rel in ENTRY_LINK_RELS:
            if rel not in mapped:
                continue
            value = mapped[rel]
            if isinstance(value, str):
                values = [value]
            elif isinstance(value, list) and value:
                values = value
            else:
                _fail(
                    path,
                    f"entry_link_patterns.{rel} must be a regex string "
                    "or a non-empty list of regex strings",
                )
            for i, item in enumerate(values):
                key = (
                    f"entry_link_patterns.{rel}"
                    if isinstance(value, str)
                    else f"entry_link_patterns.{rel}[{i}]"
                )
                out.append(
                    EntryLinkPattern(
                        rel=rel,
                        pattern=_compile_entry_link_pattern(item, key, path),
                    )
                )
    return tuple(out)


def _compile_entry_link_pattern(
    value: object, key: str, path: Path
) -> re.Pattern[str]:
    if not isinstance(value, str) or not value.strip():
        _fail(path, f"'{key}' must be a non-empty regex string")
    try:
        return re.compile(value)
    except re.error as e:
        _fail(path, f"'{key}' is not a valid regex: {e}")


def _validate_entry_link_headers(
    table: dict, path: Path
) -> tuple[LinkRule, ...]:
    single = table.get("entry_link_header")
    mapped = table.get("entry_link_headers")
    if mapped is not None and not isinstance(mapped, dict):
        _fail(path, "'entry_link_headers' must map link relations to header names")
    if isinstance(mapped, dict) and single is not None and "alternate" in mapped:
        _fail(
            path,
            "use either 'entry_link_header' or 'entry_link_headers.alternate', not both",
        )
    out: list[LinkRule] = []
    if single is not None:
        header = _validate_header_name(single, "entry_link_header", path)
        out.append(LinkRule(Header(header), Scope.ENTRY, rel="alternate"))
    if isinstance(mapped, dict):
        if not mapped:
            _fail(path, "'entry_link_headers' must contain at least one relation")
        unknown = set(mapped) - set(ENTRY_LINK_RELS)
        if unknown:
            _fail(
                path,
                "unknown entry link relation(s) in 'entry_link_headers': "
                f"{', '.join(sorted(unknown))}",
            )
        for rel in ENTRY_LINK_RELS:
            if rel not in mapped:
                continue
            header = _validate_header_name(
                mapped[rel], f"entry_link_headers.{rel}", path
            )
            out.append(LinkRule(Header(header), Scope.ENTRY, rel=rel))
    return tuple(out)


def _validate_header_name(value: object, key: str, path: Path) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(path, f"'{key}' must be a non-empty header name")
    return value.strip()


def _image_data_uri(path: Path) -> str | None:
    """A folder's icon.png / logo.png as a self-contained data: URI."""
    if not path.is_file():
        return None
    return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()
