"""Sync layer: walk the mailbox via an Engine, merge each folder's fresh
messages into its previously rendered feed (dedup by entry id), and
atomically replace the feed's dated XML file under output_path/feeds/<slug>/.

The latest filename per feed IS the sync state -- it encodes the mtime
cutoff for the next pass; nothing else is persisted. A feed is rewritten
only when new entries were added to it or when the folder's manifest
(feed.toml) changes the feed's rendering; a quiet pass touches nothing.

run_watch repeats passes as long as the mailbox keeps changing (Maildir
engine only). Sync never deletes feeds; pruning missing folders is explicit
maintenance in prune.py.
"""

import logging
import threading
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .atom_render import parse_dated_name, read_latest, render_feed, write_feed
from .config import Config, ConfigError
from .engines import build_engine
from .manifest import FeedManifest
from .models import Entry, FeedState

logger = logging.getLogger(__name__)


def run_sync(config: Config) -> int:
    """Run one sync pass; return how many feeds were rewritten."""
    return _sync_all(config, updated=_utcnow())


def run_watch(config: Config) -> int:
    """Initial sync pass, then re-sync as the mailbox changes.

    Blocks until interrupted (Ctrl-C); returns feeds rewritten in total.
    Maildir engine only: the notmuch engine enumerates from its index, and
    this tool never runs ``notmuch new`` on the production path, so
    filesystem events would be invisible to it.
    """
    if config.engine != "maildir" or config.maildir_root is None:
        raise ConfigError(
            "watch mode is only supported with the maildir engine; "
            "the notmuch engine enumerates from its index and "
            "email-syndicator never runs 'notmuch new'"
        )
    dirty = threading.Event()
    observer = Observer()
    observer.schedule(
        _MaildirEvents(dirty), str(config.maildir_root), recursive=True
    )
    observer.start()
    total = 0
    try:
        while True:
            count = _sync_all(config, updated=_utcnow())
            logger.info("updated %d feed(s)", count)
            total += count
            _wait_next_burst(dirty)
    except KeyboardInterrupt:
        pass
    finally:
        observer.stop()
        observer.join()
    return total


#: Quiet window (seconds) with no filesystem events that ends a delivery
#: burst and triggers the next sync pass.
_SYNC_QUIET = 0.5


def _wait_next_burst(dirty: threading.Event) -> None:
    """Block until a burst of events has settled for one quiet window."""
    dirty.wait()  # until the first event after this pass
    dirty.clear()
    while dirty.wait(timeout=_SYNC_QUIET):  # until a full quiet window
        dirty.clear()


class _MaildirEvents(FileSystemEventHandler):
    """Any event under the watched tree marks the mailbox dirty.

    No per-path filtering: a brand-new folder arrives as directory events
    before its first message file does, and a spurious no-op pass is
    cheaper than a missed folder -- sync is idempotent and mtime-cutoff
    gated, so it rewrites nothing when there is nothing new.
    """

    def __init__(self, dirty: threading.Event) -> None:
        self._dirty = dirty

    def _bump(self) -> None:
        self._dirty.set()

    def on_created(self, event: FileSystemEvent) -> None:
        self._bump()

    def on_deleted(self, event: FileSystemEvent) -> None:
        self._bump()

    def on_modified(self, event: FileSystemEvent) -> None:
        self._bump()

    def on_moved(self, event: FileSystemEvent) -> None:
        self._bump()


def _sync_all(config: Config, *, updated: datetime) -> int:
    written = 0
    for folder, paths in build_engine(config).messages_by_folder().items():
        written += _sync_feed(config, folder, paths, updated=updated)
    return written


def _sync_feed(
    config: Config, folder: str, paths: list[Path], *, updated: datetime
) -> int:
    """Merge one feed's fresh messages into its rendered state; 1 if rewritten."""
    manifest = FeedManifest.load(
        config.maildir_root / folder if config.maildir_root else None
    )
    state_path = read_latest(config, folder)
    state = FeedState.from_file(state_path) if state_path else None
    cutoff = parse_dated_name(state_path.name) if state_path else None
    # Files at or below the previous pass's cutoff were already considered;
    # strict > keeps sub-second mtimes inside that same second extractable,
    # and dedup by entry id makes any re-extraction harmless either way.
    fresh = [
        p for p in paths if cutoff is None or p.stat().st_mtime > cutoff.timestamp()
    ]

    kept = list(state.entries) if state else []
    previous_list_url = state.list_url if state else None
    merged, seen = kept, {entry.id for entry in kept}
    body_pref = (
        manifest.body_pref if manifest.body_pref is not None else config.content
    )
    for path in fresh:  # engine order (sorted by path) becomes feed order on ties
        entry = Entry.from_file(path, folder, body_pref=body_pref)
        if entry.id not in seen:  # append-only: a recorded id keeps its first entry
            merged.append(entry)
            seen.add(entry.id)

    if state is None and not merged:
        return 0  # a folder with no messages and no prior state gets no feed file

    # Rehydrated entries carry no List-Url; the link recorded in the previous
    # state file keeps the feed-level link stable on quiet passes.
    list_url = _newest_list_url(merged) or previous_list_url
    rendered = render_feed(
        config, folder, merged, updated=updated, manifest=manifest, list_url=list_url
    )
    # Render-and-compare is the whole rewrite decision: a manifest edit
    # (categories, lower limit, ...) or a manifest deletion must show up with
    # no new mail, while a genuinely unchanged feed is never touched. The
    # sync-time <updated> stamp differs on every render, so it is ignored.
    if state is not None and _same_feed(rendered, state.raw):
        return 0

    write_feed(config, folder, rendered, now=updated)
    return 1


def _same_feed(rendered: str, existing: bytes) -> bool:
    """Feed XML equal apart from the feed-level <updated> sync-time stamp."""

    def _norm(xml: bytes) -> str:
        # bytes input: the rendered document carries an encoding declaration
        root = ET.fromstring(xml)
        for el in root:  # direct children only: entry-level <updated> is nested
            if el.tag.rpartition("}")[2] == "updated":
                el.text = ""
        return ET.tostring(root, encoding="unicode")

    return _norm(rendered.encode("utf-8")) == _norm(existing)


def _newest_list_url(entries: list[Entry]) -> str | None:
    """The newest entry's List-Url; the feed is treated as one list."""
    for entry in sorted(entries, key=lambda e: e.updated, reverse=True):
        if entry.list_url:
            return entry.list_url
    return None


def _utcnow() -> datetime:
    return datetime.now(UTC)
