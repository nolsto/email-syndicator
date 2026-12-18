"""HTTP views over the rendered feed state on disk.

The server never parses .eml files or talks to notmuch; it reads the dated
rendered XML produced by ``sync`` and caches feed bytes in memory, invalidating
when a file's mtime changes (so out-of-process sync runs are picked up
automatically). ``configure`` binds the views to one output tree per process
and optional HTTP Basic credentials; when configured, every route requires
Basic auth and answers 401 with a ``WWW-Authenticate`` challenge otherwise.

Routes:

    /              redirect to the OPML document
    /feeds.opml    OPML 2.0 container of feeds
    /{feed}        the feed XML document ({feed} is a slugified folder path)
    /{feed}.xml    same as above
"""

import base64
import binascii
import hashlib
import hmac
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from django.http import Http404, HttpResponse, HttpResponseServerError
from django.shortcuts import redirect
from django.urls import path
from django.views.decorators.http import condition, require_safe

from .atom_render import state_file_at
from .models import FeedState, UnreadableFeedState
from .opml import Outline, render_opml

ATOM_MIME = "application/atom+xml; charset=utf-8"
OPML_MIME = "text/x-opml; charset=utf-8"
BASIC_REALM = "email-syndicator"
_BASIC_CHALLENGE = f'Basic realm="{BASIC_REALM}", charset="UTF-8"'


class _FeedCache:
    """In-memory feed cache with stat-based invalidation.

    Serves bytes from memory while the state file's (name, mtime_ns) is
    unchanged; any sync that writes a new dated file changes one of them, so
    out-of-process syncs are picked up on the next request without watching.
    """

    def __init__(self, root: Path):
        # Public within this module: the OPML indexer walks the same tree.
        self.root = root
        # slug path -> (file name, mtime_ns, bytes)
        self._entries: dict[str, tuple[str, int, bytes]] = {}

    def get(self, rel_slug: str) -> bytes | None:
        state = state_file_at(self.root / rel_slug)
        if state is None:
            return None
        try:
            stamp = (state.name, state.stat().st_mtime_ns)
            data = state.read_bytes()
        except OSError:  # file vanished mid-read: a brief 404, not corruption
            return None
        cached = self._entries.get(rel_slug)
        if cached is not None and cached[:2] == stamp:
            return cached[2]
        self._entries[rel_slug] = (*stamp, data)
        return data


_cache: _FeedCache | None = None
_auth: tuple[bytes, bytes] | None = None
_opml_userinfo: str | None = None


def configure(
    root: Path,
    *,
    auth: tuple[str, str] | None = None,
    embed_credentials: bool = False,
) -> None:
    """Bind the module-level views to one rendered-feeds tree per process."""
    global _cache, _auth, _opml_userinfo
    _cache = _FeedCache(root)
    _auth = (
        None
        if auth is None
        else (auth[0].encode("utf-8"), auth[1].encode("utf-8"))
    )
    _opml_userinfo = (
        f"{quote(auth[0], safe='')}:{quote(auth[1], safe='')}"
        if embed_credentials and auth is not None
        else None
    )


def _bound_cache() -> _FeedCache:
    assert _cache is not None, "views.configure() must run before any request"
    return _cache


def _basic_credentials(header: str | None) -> tuple[str, str] | None:
    if not header:
        return None
    parts = header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    encoded = parts[1].strip()
    if not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    user, sep, password = decoded.partition(":")
    if not sep:
        return None
    return user, password


def _authorized(header: str | None, expected: tuple[bytes, bytes]) -> bool:
    credentials = _basic_credentials(header)
    if credentials is None:
        return False
    user, password = credentials
    user_ok = hmac.compare_digest(user.encode("utf-8"), expected[0])
    password_ok = hmac.compare_digest(password.encode("utf-8"), expected[1])
    return user_ok and password_ok


def _unauthorized() -> HttpResponse:
    response = HttpResponse(
        "Authentication required", status=401, content_type="text/plain; charset=utf-8"
    )
    response["WWW-Authenticate"] = _BASIC_CHALLENGE
    return response


def _require_basic_auth(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if _auth is not None and not _authorized(
            request.headers.get("Authorization"), _auth
        ):
            return _unauthorized()
        return view(request, *args, **kwargs)

    return wrapped


def _feed_slug(slug: str) -> str | None:
    """Normalize a URL slug (strip .xml) or None when it is not a valid slug."""
    # A slugified segment can never end ".xml" (slugify strips dots), so a
    # trailing extension is always the URL convention, not part of the name.
    slug = slug.removesuffix(".xml")
    # "." and ".." segments are rejected at the boundary after the suffix
    # strip (so "..xml" cannot turn into ".."); slugs we wrote can never
    # contain them.
    if any(part in ("", ".", "..") for part in slug.split("/")):
        return None
    return slug


def _feed_state(slug: str) -> Path | None:
    rel = _feed_slug(slug)
    if rel is None:
        return None
    return state_file_at(_bound_cache().root / rel)


def _state_files(cache: _FeedCache) -> list[tuple[str, Path]]:
    """(slug path, dated state file) for every feed that has state on disk."""
    root = cache.root
    if not root.is_dir():
        return []
    states = []
    for directory in sorted(p for p in root.rglob("*") if p.is_dir()):
        state = state_file_at(directory)
        if state is not None:
            states.append((directory.relative_to(root).as_posix(), state))
    return states


def _feed_etag(request, slug: str) -> str | None:
    state = _feed_state(slug)
    if state is None:
        return None
    try:
        return f"{state.name}-{state.stat().st_mtime_ns}"
    except OSError:
        return None


def _feed_last_modified(request, slug: str) -> datetime | None:
    state = _feed_state(slug)
    if state is None:
        return None
    try:
        return datetime.fromtimestamp(state.stat().st_mtime, tz=UTC)
    except OSError:
        return None


def _opml_stamps() -> list[tuple[str, str, int]]:
    stamps = []
    for rel, state in _state_files(_bound_cache()):
        try:
            stamps.append((rel, state.name, state.stat().st_mtime_ns))
        except OSError:
            continue
    return stamps


def _opml_etag(request) -> str:
    stamp_text = "\n".join(
        f"{rel}\0{name}\0{mtime}" for rel, name, mtime in _opml_stamps()
    )
    # The OPML body also depends on whether credentials are embedded, and that
    # can change across restarts with unchanged feed state files.
    return hashlib.sha256(
        f"{_opml_userinfo or ''}\n{stamp_text}".encode()
    ).hexdigest()


def _opml_last_modified(request) -> datetime | None:
    stamps = _opml_stamps()
    if not stamps:
        return None
    newest_ns = max(mtime for _, _, mtime in stamps)
    return datetime.fromtimestamp(newest_ns // 1_000_000_000, tz=UTC)


def _credentialed_url(url: str, userinfo: str | None) -> str:
    if userinfo is None:
        return url
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return url
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(
        (parts.scheme, f"{userinfo}@{host}", parts.path, parts.query, parts.fragment)
    )


def _opml_outlines(cache: _FeedCache) -> list[Outline]:
    """Outlines for every feed that has state on disk, by slug path order.

    Raises UnreadableFeedState if any rendered file is not well-formed -- the
    OPML index reflects what sync wrote, and a broken file means the user
    should know rather than see a silently shortened list.
    """
    outlines = []
    for _, state_path in _state_files(cache):
        try:
            state = FeedState.from_file(state_path)
        except OSError:
            continue  # vanished mid-read (sync replacing it): not a feed yet
        outlines.append(
            Outline(
                text=state.title,
                xml_url=_credentialed_url(state.xml_url, _opml_userinfo),
            )
        )
    return outlines


def _opml_response(cache: _FeedCache) -> HttpResponse:
    try:
        body = render_opml(_opml_outlines(cache)).encode("utf-8")
    except UnreadableFeedState as e:
        return HttpResponseServerError(str(e))
    return HttpResponse(body, content_type=OPML_MIME)


@_require_basic_auth
@require_safe
def index(request):
    return redirect("feeds")


@_require_basic_auth
@require_safe
@condition(etag_func=_opml_etag, last_modified_func=_opml_last_modified)
def feeds(request):
    return _opml_response(_bound_cache())


@_require_basic_auth
@require_safe
@condition(etag_func=_feed_etag, last_modified_func=_feed_last_modified)
def feed(request, slug: str):
    rel = _feed_slug(slug)
    if rel is None:
        raise Http404("feed not found")
    data = _bound_cache().get(rel)
    if data is None:
        raise Http404("feed not found")
    return HttpResponse(data, content_type=ATOM_MIME)


urlpatterns = [
    path("", index, name="index"),
    path("feeds.opml", feeds, name="feeds"),
    path("<path:slug>", feed, name="feed"),
]
