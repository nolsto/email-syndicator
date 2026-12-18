"""Engine tests: real filesystem walks and real notmuch subprocesses (no mocks)."""

import shutil
from pathlib import Path

import pytest
from maildir_fixture import (
    make_corpus,
    make_maildir,
    make_notmuch_db,
    message_bytes,
)

from email_syndicator.config import Config, ConfigError
from email_syndicator.engines import (
    MaildirEngine,
    NotmuchEngine,
    build_engine,
)
from email_syndicator.ignorer import Ignorer

requires_notmuch = pytest.mark.skipif(
    shutil.which("notmuch") is None, reason="notmuch CLI not available"
)


def maildir_config(root: Path, ignore: tuple[str, ...] = ()) -> Config:
    return Config(
        engine="maildir",
        base_url="http://feeds.example.com",
        output_path=root.parent / "out",
        maildir_root=root,
        ignore=ignore,
    )


def test_maildir_walk_reports_only_new_and_cur_messages(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    corpus = make_corpus(root)

    result = MaildirEngine(root, Ignorer.from_patterns(())).messages_by_folder()

    assert result == corpus  # decoys absent, folders exactly as built


def test_maildir_folders_include_empty_folders(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    make_corpus(root)
    (root / "Empty" / "new").mkdir(parents=True)

    engine = MaildirEngine(root, Ignorer.from_patterns(()))

    assert engine.folders() == {"INBOX", "Lists/notmuch", "Archive/2024", "Empty"}


def test_maildir_ignore_patterns_drop_folders_and_messages(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    make_corpus(root)
    make_maildir(root, folder="INBOX", name="flagged:2,FS", raw=message_bytes("id-f"))

    result = MaildirEngine(
        root, Ignorer.from_patterns(("Archive", "*:*F*"))
    ).messages_by_folder()

    assert "Archive/2024" not in result
    assert {p.name for p in result["INBOX"]} == {"a.new.eml", "b.cur.eml"}


def test_maildir_negation_idiom_keeps_only_inbox(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    make_corpus(root)

    result = MaildirEngine(
        root, Ignorer.from_patterns(("*", "!INBOX/**"))
    ).messages_by_folder()

    assert set(result) == {"INBOX"}


def test_build_engine_selects_the_configured_backend(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    assert isinstance(build_engine(maildir_config(root)), MaildirEngine)


def test_maildir_engine_requires_root(tmp_path: Path):
    cfg = Config(
        engine="notmuch",  # a notmuch config lacks maildir_root by design
        base_url="http://feeds.example.com",
        output_path=tmp_path / "out",
        notmuch_database=tmp_path,
    )
    with pytest.raises(ConfigError, match="maildir_root"):
        MaildirEngine.from_config(cfg)


def test_notmuch_engine_requires_the_binary(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    cfg = Config(
        engine="notmuch",
        base_url="http://feeds.example.com",
        output_path=tmp_path / "out",
        notmuch_database=tmp_path,
    )
    with pytest.raises(ConfigError, match="PATH"):
        NotmuchEngine.from_config(cfg)


@requires_notmuch
def test_notmuch_engine_matches_maildir_engine(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    make_corpus(root)
    make_notmuch_db(root)

    maildir_result = MaildirEngine(root, Ignorer.from_patterns(())).messages_by_folder()
    notmuch_result = NotmuchEngine(
        root, root, Ignorer.from_patterns(())
    ).messages_by_folder()

    assert notmuch_result == maildir_result  # strays and root-mailbox files included
    assert set(notmuch_result) == {"INBOX", "Lists/notmuch", "Archive/2024"}


@requires_notmuch
def test_notmuch_engine_supports_separate_database_and_mail_root(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    database = tmp_path / "xapian"
    make_corpus(root)
    make_notmuch_db(root, database)
    (root / "Empty" / "cur").mkdir(parents=True)

    maildir_result = MaildirEngine(root, Ignorer.from_patterns(())).messages_by_folder()
    engine = NotmuchEngine(database, root, Ignorer.from_patterns(()))
    notmuch_result = engine.messages_by_folder()

    assert notmuch_result == maildir_result
    assert set(engine.folders()) == {"INBOX", "Lists/notmuch", "Archive/2024", "Empty"}


@requires_notmuch
def test_notmuch_folders_follow_the_mailbox_tree_even_when_empty(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    make_corpus(root)
    make_notmuch_db(root)
    (root / "Empty" / "cur").mkdir(parents=True)

    engine = NotmuchEngine(root, root, Ignorer.from_patterns(()))

    assert engine.folders() == {"INBOX", "Lists/notmuch", "Archive/2024", "Empty"}


@requires_notmuch
def test_notmuch_engine_applies_ignore_patterns_like_maildir(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    make_corpus(root)
    make_notmuch_db(root)

    maildir_result = MaildirEngine(
        root, Ignorer.from_patterns(("*", "!INBOX/**"))
    ).messages_by_folder()
    notmuch_result = NotmuchEngine(
        root, root, Ignorer.from_patterns(("*", "!INBOX/**"))
    ).messages_by_folder()

    assert notmuch_result == maildir_result
    assert set(notmuch_result) == {"INBOX"}


@requires_notmuch
def test_build_engine_selects_notmuch(tmp_path: Path):
    root = tmp_path / "Mail"
    root.mkdir()
    make_corpus(root)
    make_notmuch_db(root)
    cfg = Config(
        engine="notmuch",
        base_url="http://feeds.example.com",
        output_path=tmp_path / "out",
        notmuch_database=root,
    )
    engine = build_engine(cfg)
    assert isinstance(engine, NotmuchEngine)
    assert set(engine.messages_by_folder()) == {
        "INBOX",
        "Lists/notmuch",
        "Archive/2024",
    }
