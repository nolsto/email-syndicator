"""Notmuch engine: enumerates message files via the notmuch CLI.

The CLI is driven through a synthesized config holding the database path and
mail root, so no user state is read or mutated; the index is never rebuilt
here (``notmuch new`` stays the user's job). Search output paths are absolute
(pinned against notmuch 0.40), so they are relativized against the mail root
— which also fails loud if notmuch ever reports a file outside it.
"""

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from ..config import ConfigError
from ..ignorer import Ignorer
from ..util import normalize_folder
from .base import Engine, Located, group_by_folder, maildir_folders

if TYPE_CHECKING:
    from ..config import Config


class NotmuchEngine(Engine):
    """Enumerates messages from an existing notmuch index.

    notmuch reports one file per message (multiple files sharing a
    Message-ID collapse to one), folders derive from the database-relative
    path, and ignore patterns apply exactly as in the maildir engine.
    """

    def __init__(
        self,
        database: Path,
        mail_root: Path,
        ignorer: Ignorer,
        notmuch_bin: str = "notmuch",
    ) -> None:
        self._database = database
        self._mail_root = mail_root
        self._ignorer = ignorer
        self._notmuch = notmuch_bin

    @classmethod
    def from_config(cls, config: Config) -> NotmuchEngine:
        if config.notmuch_database is None:
            raise ConfigError("the notmuch engine requires notmuch_database")
        notmuch_bin = shutil.which("notmuch")
        if notmuch_bin is None:
            raise ConfigError("the notmuch executable was not found on PATH")
        return cls(
            config.notmuch_database,
            config.maildir_root or config.notmuch_database,
            Ignorer.from_patterns(config.ignore),
            notmuch_bin,
        )

    def messages_by_folder(self) -> dict[str, list[Path]]:
        return group_by_folder(self._messages())

    def folders(self) -> set[str]:
        # Folder existence is a filesystem fact; the notmuch index only knows
        # folders that still contain indexed messages.
        return maildir_folders(self._mail_root)

    def _messages(self) -> Iterator[Located]:
        with tempfile.NamedTemporaryFile("w", suffix=".cfg") as config_file:
            config_file.write(
                f"[database]\npath={self._database}\nmail_root={self._mail_root}\n"
            )
            config_file.flush()
            result = subprocess.run(
                [self._notmuch, "search", "--output=files", "*"],
                env={**os.environ, "NOTMUCH_CONFIG": config_file.name},
                capture_output=True,
                text=True,
                check=True,
            )
        for line in result.stdout.splitlines():
            if not line:
                continue
            path = Path(line)
            rel = path.relative_to(self._mail_root)
            # notmuch also indexes stray files outside new/ and cur/; only
            # maildir message locations are candidates (parity with the
            # maildir engine).
            if rel.parent.name not in ("new", "cur"):
                continue
            folder = normalize_folder(str(rel.parent))
            if folder is None:
                continue
            if not self._ignorer.message_ignored(folder, rel.name):
                yield Located(folder=folder, path=path)
