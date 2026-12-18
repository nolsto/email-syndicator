"""End-to-end test for the notmuch ``post-new`` hook workflow.

The hook is the production trigger for notmuch-backed sync: ``notmuch new``
indexes delivered mail, then executes ``<database.path>/hooks/post-new`` for a
split database/mail root layout.
The test installs the shipped example hook and uses a real notmuch database and
the real console script; sync itself is never invoked directly.
"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import feedparser
import pytest
from maildir_fixture import make_maildir, message_bytes

EXAMPLE_HOOK = Path(__file__).resolve().parent.parent / "examples" / "post-new"
requires_notmuch = pytest.mark.skipif(
    shutil.which("notmuch") is None, reason="notmuch CLI not available"
)


def _install_hook(database: Path) -> None:
    hooks = database / "hooks"
    hooks.mkdir(parents=True)
    hook = hooks / "post-new"
    shutil.copyfile(EXAMPLE_HOOK, hook)
    hook.chmod(0o755)


def _notmuch_new(
    config_path: Path, es_config: Path, *, check: bool = True
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "NOTMUCH_CONFIG": str(config_path),
        "EMAIL_SYNDICATOR_CONFIG": str(es_config),
        "PATH": f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}",
    }
    return subprocess.run(
        ["notmuch", "new"],
        env=env,
        capture_output=True,
        text=True,
        check=check,
    )


@requires_notmuch
def test_notmuch_post_new_hook_runs_sync(tmp_path: Path) -> None:
    maildir = tmp_path / "Mail"
    maildir.mkdir()
    make_maildir(
        maildir,
        folder="INBOX",
        name="first.eml",
        raw=message_bytes("hook-1", "first"),
    )
    database = tmp_path / "xapian"
    output = tmp_path / "out"

    es_config = tmp_path / "config.toml"
    es_config.write_text(
        f'engine = "notmuch"\n'
        f'base_url = "http://feeds.example.org/mail"\n'
        f'output_path = "{output}"\n'
        f'notmuch_database = "{database}"\n'
        f'maildir_root = "{maildir}"\n'
    )

    _install_hook(database)

    nm_config = tmp_path / "notmuch.cfg"
    nm_config.write_text(
        f"[database]\npath={database.resolve()}\nmail_root={maildir.resolve()}\n\n"
        "[user]\nname=Hook Test\nprimary_email=hook@example.com\n"
    )

    assert not output.exists()
    first_result = _notmuch_new(nm_config, es_config)
    assert "updated 1 feed(s)" not in first_result.stdout

    feed_dir = output / "feeds" / "inbox"
    (first_feed,) = sorted(feed_dir.glob("*.xml"))
    first_parsed = feedparser.parse(first_feed.read_bytes())
    assert not first_parsed.bozo
    assert [e.id for e in first_parsed.entries] == ["hook-1"]

    # The next sync's mtime cutoff is the first dated filename (1-second
    # resolution), so cross a second boundary and stamp the new message now.
    time.sleep(1.05)
    second_path, _ = make_maildir(
        maildir,
        folder="INBOX",
        name="second.eml",
        raw=message_bytes("hook-2", "second"),
    )
    now = time.time()
    os.utime(second_path, (now, now))

    second_result = _notmuch_new(nm_config, es_config)
    assert "updated 1 feed(s)" not in second_result.stdout

    (second_feed,) = sorted(feed_dir.glob("*.xml"))
    assert second_feed.name != first_feed.name
    assert not first_feed.exists()  # only the newest state remains
    parsed = feedparser.parse(second_feed.read_bytes())
    assert not parsed.bozo
    assert [e.id for e in parsed.entries] == ["hook-2", "hook-1"]
    assert {e.title for e in parsed.entries} == {"first", "second"}


@requires_notmuch
def test_notmuch_post_new_failure_fails_notmuch_new(tmp_path: Path) -> None:
    maildir = tmp_path / "Mail"
    maildir.mkdir()
    make_maildir(
        maildir,
        folder="INBOX",
        name="first.eml",
        raw=message_bytes("hook-bad-1", "first"),
    )
    (maildir / "INBOX" / "feed.toml").write_text("[feed]\nlimit = 0\n")
    database = tmp_path / "xapian"
    output = tmp_path / "out"

    es_config = tmp_path / "config.toml"
    es_config.write_text(
        f'engine = "notmuch"\n'
        f'base_url = "http://feeds.example.org/mail"\n'
        f'output_path = "{output}"\n'
        f'notmuch_database = "{database}"\n'
        f'maildir_root = "{maildir}"\n'
    )

    _install_hook(database)

    nm_config = tmp_path / "notmuch.cfg"
    nm_config.write_text(
        f"[database]\npath={database.resolve()}\nmail_root={maildir.resolve()}\n\n"
        "[user]\nname=Hook Test\nprimary_email=hook@example.com\n"
    )

    result = _notmuch_new(nm_config, es_config, check=False)

    assert result.returncode != 0
    assert "post-new hook failed with status 2" in result.stderr
    assert "limit" in result.stderr
    assert not output.exists()
