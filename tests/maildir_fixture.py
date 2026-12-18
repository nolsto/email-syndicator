"""Shared fixture builders for real-file tests (no mocks).

make_maildir builds a Maildir-shaped tree on disk:
    root/<folder>/new/<maildir-name>   <- message file
so the same corpus can exercise parsing, engine walks, and sync.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

# A representative single-part RFC 822 message; tests override raw where a
# different shape (multipart, missing headers) is under test.
STANDARD_MESSAGE: bytes = (
    b"Message-ID: <test-001@example.com>\r\n"
    b"From: Alice Example <alice@example.com>\r\n"
    b"To: bob@example.org\r\n"
    b"Date: Mon, 13 Jan 2025 12:00:00 +0000\r\n"
    b"Subject: hello world\r\n"
    b"\r\n"
    b"plain body line one\r\n"
)

_FIXED_MTIME = datetime(2025, 1, 13, 12, 0, tzinfo=UTC).timestamp()


def message_bytes(msg_id: str, subject: str = "hello world") -> bytes:
    """A minimal well-formed message with a unique Message-ID.

    notmuch collapses files that share a Message-ID, so engine corpora
    must give every message a distinct id.
    """
    return (
        f"Message-ID: <{msg_id}>\r\n"
        f"From: Alice Example <alice@example.com>\r\n"
        f"To: bob@example.org\r\n"
        f"Date: Mon, 13 Jan 2025 12:00:00 +0000\r\n"
        f"Subject: {subject}\r\n"
        "\r\n"
        "plain body line one\r\n"
    ).encode()


def make_maildir(
    root: Path,
    folder: str = "INBOX",
    name: str | None = None,
    raw: bytes | None = None,
    subdir: str = "new",
) -> tuple[Path, str]:
    """Write one .eml into root/<folder>/<subdir>/.

    Returns (file_path, maildir_filename). Folder parts may nest via '/';
    ``subdir`` selects the maildir leaf ("new" or "cur"); name and raw
    are optional so the default corpus entry stays cheap to make.
    """
    folder_dir = root / folder  # Path splits on "/" in the segment string
    leaf = folder_dir / subdir
    leaf.mkdir(parents=True, exist_ok=True)

    filename = name or "1736900000.0.M0:2,S"  # looks like a real maildir filename
    path = leaf / filename
    path.write_bytes(raw if raw is not None else STANDARD_MESSAGE)
    # Fixed mtime so Entry.updated is deterministic across runs/platforms.
    os.utime(path, (_FIXED_MTIME, _FIXED_MTIME))
    return path, filename


def make_corpus(root: Path) -> dict[str, list[Path]]:
    """A representative Maildir tree; returns folder -> message paths."""
    inbox = [
        make_maildir(root, folder="INBOX", name="a.new.eml", raw=message_bytes("id-a"))[
            0
        ],
        make_maildir(
            root,
            folder="INBOX",
            subdir="cur",
            name="b.cur.eml",
            raw=message_bytes("id-b"),
        )[0],
    ]
    lists = [
        make_maildir(
            root, folder="Lists/notmuch", name="c.eml", raw=message_bytes("id-c")
        )[0],
    ]
    archive = [
        make_maildir(
            root,
            folder="Archive/2024",
            subdir="cur",
            name="d.eml",
            raw=message_bytes("id-d"),
        )[0],
    ]
    # Decoys that must never surface as candidates: a tmp delivery, a stray
    # file outside new/cur, and a message in the root mailbox itself.
    make_maildir(
        root, folder="INBOX", subdir="tmp", name="t.eml", raw=message_bytes("id-t")
    )
    (root / "INBOX" / "stray.eml").write_bytes(message_bytes("id-s"))
    root_new = root / "new" / "rootlevel.eml"
    root_new.parent.mkdir(parents=True, exist_ok=True)
    root_new.write_bytes(message_bytes("id-r"))
    # group_by_folder sorts each folder's paths; expected output must match.
    return {
        "INBOX": sorted(inbox),
        "Lists/notmuch": sorted(lists),
        "Archive/2024": sorted(archive),
    }


def make_notmuch_db(root: Path, database: Path | None = None) -> None:
    """Index the corpus with a real notmuch database (the user's `new` step).

    Test setup only -- production sync never calls ``notmuch new``.
    """
    database = database or root
    database.mkdir(parents=True, exist_ok=True)
    cfg = root.parent / "nm-index.cfg"
    cfg.write_text(
        f"[database]\npath={database.resolve()}\nmail_root={root.resolve()}\n\n"
        "[user]\nname=Probe\nprimary_email=p@example.com\n"
    )
    subprocess.run(
        ["notmuch", "new"],
        env={**os.environ, "NOTMUCH_CONFIG": str(cfg)},
        check=True,
        capture_output=True,
        text=True,
    )
