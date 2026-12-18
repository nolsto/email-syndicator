"""Watch-mode tests against a real ``sync --watch`` process.

Each test boots the actual console script as a subprocess on a throwaway
Maildir, mutates the mailbox, and asserts on the dated feed files on disk --
the same out-of-band observation point the serve tests use.
"""

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import feedparser
import pytest
from maildir_fixture import make_maildir, message_bytes

BASE_URL = "http://watch.example.org/mail"


@dataclass
class WatchEnv:
    cfg_path: Path
    maildir: Path
    output: Path
    proc: subprocess.Popen

    def feed_files(self) -> list[Path]:
        return sorted((self.output / "feeds" / "inbox").glob("*.xml"))


def _console() -> Path:
    return Path(sys.executable).parent / "email-syndicator"


def _start_watch(tmp_path: Path, *extra_args: str) -> WatchEnv:
    maildir = tmp_path / "mail"
    maildir.mkdir()
    make_maildir(maildir, name="first.eml", raw=message_bytes("watch-1"))
    output = tmp_path / "out"
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'engine = "maildir"\n'
        f'base_url = "{BASE_URL}"\n'
        f'output_path = "{output}"\n'
        f'maildir_root = "{maildir}"\n'
    )
    proc = subprocess.Popen(
        [str(_console()), "-c", str(cfg_path), "sync", "--watch", *extra_args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        # Line-buffered output so the per-pass "updated N feed(s)" lines are
        # readable after exit instead of stuck in a block buffer.
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    return WatchEnv(cfg_path, maildir, output, proc)


def _stop_watch(env: WatchEnv) -> None:
    if env.proc.poll() is None:  # a test may already have stopped it
        env.proc.send_signal(signal.SIGINT)
        env.proc.wait(timeout=15)


@pytest.fixture
def watch(tmp_path: Path) -> Iterator[WatchEnv]:
    env = _start_watch(tmp_path)
    try:
        yield env
    finally:
        _stop_watch(env)


def _wait_for[T](check: Callable[[], T | None], deadline_s: float = 20.0) -> T:
    """Poll ``check`` every 0.2 s until it returns a value."""
    deadline = time.monotonic() + deadline_s
    while True:
        value = check()
        if value is not None:
            return value
        if time.monotonic() > deadline:
            raise TimeoutError("condition not met before deadline")
        time.sleep(0.2)


def _deliver_and_settle(env: WatchEnv) -> tuple[str, Path]:
    """Wait for the initial pass, deliver a second message, wait for its pass.

    Returns (initial feed XML text, rewritten dated file). The initial file
    is read at observation time because a later pass unlinks it (only the
    newest dated file survives per feed). The delivered message is written
    with a current mtime (no utime pin) so it clears the initial pass's
    mtime cutoff.
    """
    def initial() -> tuple[str, str] | None:
        files = env.feed_files()
        if len(files) == 1:
            return files[0].name, files[0].read_text()
        return None

    first_name, first_text = _wait_for(initial)
    # Dated names truncate to seconds: cross a boundary so the rewrite gets
    # a distinct name.
    time.sleep(1.05)
    (env.maildir / "INBOX" / "new" / "second.eml").write_bytes(
        message_bytes("watch-2")
    )

    def rewritten() -> Path | None:
        files = env.feed_files()
        if len(files) == 1 and files[0].name != first_name:
            return files[0]
        return None

    return first_text, _wait_for(rewritten)


def test_watch_resyncs_when_a_message_arrives(watch: WatchEnv) -> None:
    first_text, second = _deliver_and_settle(watch)
    assert "watch-1" in first_text

    parsed = feedparser.parse(second.read_text())
    assert not parsed.bozo
    # Append-only: the original entry survives and the arrival is added.
    # Rendered newest-first (the arrival's mtime postdates the fixture's
    # pinned 2025 mtime); ids are the Message-ID interiors per fixture.
    assert [e.id for e in parsed.entries] == ["watch-2", "watch-1"]


def test_watch_reports_each_pass_and_exits_cleanly_on_sigint(
    watch: WatchEnv,
) -> None:
    _deliver_and_settle(watch)

    watch.proc.send_signal(signal.SIGINT)
    watch.proc.wait(timeout=15)
    assert watch.proc.returncode == 0
    out = watch.proc.stdout.read().decode()
    # One pass per settled burst: the initial pass plus the delivery.
    assert out.count("updated 1 feed(s)") >= 2


def test_watch_quiet_suppresses_pass_output(tmp_path: Path) -> None:
    env = _start_watch(tmp_path, "--quiet")
    try:
        files = _wait_for(lambda: env.feed_files() or None)
        assert "watch-1" in files[0].read_text()
    finally:
        _stop_watch(env)
    assert env.proc.returncode == 0
    assert env.proc.stdout.read().decode() == ""


def test_watch_rejects_the_notmuch_engine(tmp_path: Path) -> None:
    db = tmp_path / "db"
    db.mkdir()
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'engine = "notmuch"\n'
        f'base_url = "{BASE_URL}"\n'
        f'output_path = "{tmp_path / "out"}"\n'
        f'notmuch_database = "{db}"\n'
    )
    result = subprocess.run(
        [str(_console()), "-c", str(cfg_path), "sync", "--watch"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "watch mode is only supported with the maildir engine" in result.stderr
