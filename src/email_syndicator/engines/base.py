"""The engine contract shared by every mailbox backend.

Engines are pure path enumerators: they map a mailbox to candidate message
files grouped by feed folder. Parsing (Entry.from_file) and freshness
decisions (sync) live elsewhere, so a backend only ever implements the
enumeration.
"""

import os
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import groupby
from operator import attrgetter
from pathlib import Path
from typing import Protocol

from ..util import normalize_folder


class EngineError(Exception):
    pass


@dataclass(frozen=True)
class Located:
    """A candidate message file, positioned in its feed folder."""

    folder: str  # normalized folder path, '/'-separated, mailbox-relative
    path: Path  # absolute path to the message file


class Engine(Protocol):
    """Enumerates a mailbox's candidate message files per feed folder."""

    def messages_by_folder(self) -> dict[str, list[Path]]:
        """Map each feed folder to its candidate message files.

        Folders are '/'-separated and relative to the mailbox root (see
        normalize_folder); paths are absolute and sorted, so every engine
        produces the same mapping for the same mailbox. Only folders with
        at least one candidate appear.
        """
        ...

    def folders(self) -> set[str]:
        """All existing feed folders, including folders with no messages."""
        ...


def maildir_folders(root: Path) -> set[str]:
    """Feed folders on disk, including folders with no candidate messages.

    A folder is any directory with a new/ or cur/ child, matching where the
    engines look for messages. Maildir leaves themselves are not descended
    into, so a folder named *new* or *cur* cannot masquerade as a parent.
    """
    folders: set[str] = set()
    for dirpath, dirnames, _ in os.walk(root):
        path = Path(dirpath)
        if "new" in dirnames or "cur" in dirnames:
            folder = normalize_folder(path.relative_to(root).as_posix())
            if folder is not None:
                folders.add(folder)
        dirnames[:] = [
            d for d in dirnames if d not in ("new", "cur", "tmp")
        ]
    return folders


def group_by_folder(messages: Iterable[Located]) -> dict[str, list[Path]]:
    """Collapse located messages into the folder -> [paths] mapping.

    Sorting the paths keeps the mapping engine-independent: the maildir
    walk and notmuch's newest-first search order must not leak through.
    """
    return {
        k: [m.path for m in v] for k, v in groupby(
            sorted(messages, key=attrgetter("folder", "path")),
            key=attrgetter("folder")
        )
    }
