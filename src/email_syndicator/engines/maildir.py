"""Maildir engine: walks the tree on disk directly."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from ..config import ConfigError
from ..ignorer import Ignorer
from ..util import normalize_folder
from .base import Engine, Located, group_by_folder, maildir_folders

if TYPE_CHECKING:
    from ..config import Config


class MaildirEngine(Engine):
    """Enumerates messages from a Maildir++ tree on disk.

    Messages only ever live in a folder's ``new/`` or ``cur/`` directory;
    anything else (stray files, ``tmp/`` deliveries) is not a candidate.
    Ignore patterns are applied per message rather than to prune the walk:
    ``folder_ignored`` alone would wrongly drop a kept folder under a
    negation pattern like ``["*", "!Keep/**"]``.
    """

    def __init__(self, maildir_root: Path, ignorer: Ignorer) -> None:
        self._root = maildir_root
        self._ignorer = ignorer

    @classmethod
    def from_config(cls, config: Config) -> MaildirEngine:
        if config.maildir_root is None:
            raise ConfigError("the maildir engine requires maildir_root")
        return cls(config.maildir_root, Ignorer.from_patterns(config.ignore))

    def messages_by_folder(self) -> dict[str, list[Path]]:
        return group_by_folder(self._messages())

    def folders(self) -> set[str]:
        return maildir_folders(self._root)

    def _messages(self) -> Iterator[Located]:
        # Sorted traversal keeps the mapping deterministic for tests and feeds.
        for dirpath, dirnames, filenames in os.walk(self._root):
            dirnames[:] = sorted(d for d in dirnames if d != "tmp")
            if Path(dirpath).name in ("new", "cur"):
                yield from self._located(Path(dirpath), sorted(filenames))

    def _located(self, dir_path: Path, filenames: list[str]) -> Iterator[Located]:
        folder = normalize_folder(str(dir_path.relative_to(self._root).parent))
        if folder is None:
            return  # messages in the root mailbox have no feed folder in v1
        for filename in filenames:
            if not self._ignorer.message_ignored(folder, filename):
                yield Located(folder=folder, path=dir_path / filename)
