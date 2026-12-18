"""Config loader behavior: TOML parsing, env overrides, validation errors."""

from pathlib import Path

import pytest

from email_syndicator.config import ConfigError, load_config
from email_syndicator.models import MIMEType


def write_cfg(tmp_path: Path, body: str) -> Path:
    cfg = tmp_path / "cfg.toml"
    cfg.write_text(body)
    return cfg


VALID_MAILDIR = """\
engine = "maildir"
base_url = "http://feeds.example.com/"
maildir_root = "{root}"
output_path = "{out}"
"""

VALID_NOTMUCH = """\
engine = "notmuch"
base_url = "http://feeds.example.com/"
notmuch_database = "{root}"
output_path = "{out}"
"""


@pytest.fixture()
def dirs(tmp_path: Path):
    root = tmp_path / "Mail"
    out = tmp_path / "out"
    (root / "INBOX" / "new").mkdir(parents=True)
    out.mkdir()
    return {"root": str(root), "out": str(out)}


def test_full_maildir_config(tmp_path: Path, dirs):
    cfg = load_config(write_cfg(tmp_path, VALID_MAILDIR.format(**dirs)))
    assert cfg.engine == "maildir"
    assert cfg.base_url == "http://feeds.example.com"  # trailing slash stripped
    assert cfg.maildir_root == Path(dirs["root"]).resolve()
    assert cfg.output_path == Path(dirs["out"]).resolve()
    assert cfg.notmuch_database is None  # not required for the maildir engine
    assert cfg.entry_limit == 50
    assert cfg.ignore == ()
    assert cfg.content == (MIMEType.TEXT, MIMEType.HTML)
    assert cfg.opml_embed_credentials is False


def test_notmuch_config_needs_no_maildir_root(tmp_path: Path, dirs):
    # When maildir_root is omitted it defaults to the notmuch database path in
    # the engine, preserving setups where the index lives in the Maildir root.
    cfg = load_config(write_cfg(tmp_path, VALID_NOTMUCH.format(**dirs)))
    assert cfg.engine == "notmuch"
    assert cfg.maildir_root is None
    assert cfg.notmuch_database == Path(dirs["root"]).resolve()


def test_notmuch_config_accepts_separate_maildir_root_and_database(
    tmp_path: Path, dirs
):
    database = tmp_path / "xapian"
    database.mkdir()
    body = VALID_NOTMUCH.format(**dirs).replace(
        f'notmuch_database = "{dirs["root"]}"',
        f'notmuch_database = "{database}"',
    ) + f'\nmaildir_root = "{dirs["root"]}"\n'
    cfg = load_config(write_cfg(tmp_path, body))
    assert cfg.maildir_root == Path(dirs["root"]).resolve()
    assert cfg.notmuch_database == database.resolve()


def test_env_value_overrides_win(tmp_path: Path, dirs, monkeypatch):
    path = write_cfg(
        tmp_path, VALID_NOTMUCH.format(**dirs) + 'entry_limit = 7\nignore = ["a"]\n'
    )
    monkeypatch.setenv("EMAIL_SYNDICATOR_BASE_URL", "https://h.example/")
    monkeypatch.setenv("EMAIL_SYNDICATOR_ENTRY_LIMIT", "12")
    monkeypatch.setenv("EMAIL_SYNDICATOR_IGNORE", "b, c ")
    cfg = load_config(path)
    assert cfg.base_url == "https://h.example"
    assert cfg.entry_limit == 12
    # env patterns append to the TOML list, whitespace stripped
    assert cfg.ignore == ("a", "b", "c")


def test_env_engine_switch_to_notmuch_needs_database(
    tmp_path: Path, dirs, monkeypatch
):
    monkeypatch.setenv("EMAIL_SYNDICATOR_ENGINE", "notmuch")
    with pytest.raises(ConfigError, match="notmuch_database"):
        load_config(write_cfg(tmp_path, VALID_MAILDIR.format(**dirs)))
    monkeypatch.setenv("EMAIL_SYNDICATOR_NOTMUCH_DATABASE", dirs["root"])
    cfg = load_config(write_cfg(tmp_path, VALID_MAILDIR.format(**dirs)))
    assert cfg.engine == "notmuch"
    assert cfg.notmuch_database == Path(dirs["root"]).resolve()
    assert cfg.maildir_root == Path(dirs["root"]).resolve()  # kept; harmless


def test_env_engine_switch_to_maildir_needs_root(tmp_path: Path, dirs, monkeypatch):
    monkeypatch.setenv("EMAIL_SYNDICATOR_ENGINE", "maildir")
    with pytest.raises(ConfigError, match="maildir_root"):
        load_config(write_cfg(tmp_path, VALID_NOTMUCH.format(**dirs)))


def test_env_provides_toml_path(tmp_path: Path, dirs, monkeypatch):
    path = write_cfg(tmp_path, VALID_MAILDIR.format(**dirs))
    monkeypatch.setenv("EMAIL_SYNDICATOR_CONFIG", str(path))
    cfg = load_config(None)  # flag omitted -> env name used
    assert cfg.maildir_root == Path(dirs["root"]).resolve()


def test_explicit_flag_beats_env_name(tmp_path: Path, dirs, monkeypatch):
    good = write_cfg(tmp_path, VALID_MAILDIR.format(**dirs))
    other = tmp_path / "other.toml"
    assert not other.is_file()
    monkeypatch.setenv("EMAIL_SYNDICATOR_CONFIG", str(other))
    cfg = load_config(good)
    assert cfg.engine == "maildir"


def test_home_expansion(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    (home / "Mail").mkdir(parents=True)
    out = tmp_path / "h-out"
    out.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cfg = load_config(
        write_cfg(tmp_path, VALID_MAILDIR.format(root="~/Mail", out=str(out)))
    )
    assert cfg.maildir_root == (home / "Mail").resolve()


def test_missing_file_is_an_error(tmp_path: Path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.toml")


def test_no_source_at_all(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("EMAIL_SYNDICATOR_CONFIG", raising=False)
    with pytest.raises(ConfigError, match="--config"):
        load_config(None)


def test_invalid_engine_rejected(tmp_path: Path, dirs):
    body = VALID_MAILDIR.format(**dirs).replace('engine = "maildir"', 'engine = "imap"')
    with pytest.raises(ConfigError, match="engine"):
        load_config(write_cfg(tmp_path, body))


@pytest.mark.parametrize(
    "bad",
    ["localhost", "//feeds.example.com", "http://"],
)
def test_base_url_must_be_absolute(tmp_path: Path, dirs, bad):
    body = VALID_MAILDIR.format(**dirs).replace("http://feeds.example.com/", bad)
    with pytest.raises(ConfigError, match="base_url"):
        load_config(write_cfg(tmp_path, body))


def test_base_url_may_carry_a_subpath(tmp_path: Path, dirs):
    # Deployments behind a reverse proxy publish the app under /base; feed URLs
    # are composed from base_url, so the subpath must survive normalization.
    body = VALID_MAILDIR.format(**dirs).replace(
        "http://feeds.example.com/", "http://feeds.example.com/base/"
    )
    cfg = load_config(write_cfg(tmp_path, body))
    assert cfg.base_url == "http://feeds.example.com/base"


def test_entry_limit_validation(tmp_path: Path, dirs):
    base = VALID_MAILDIR.format(**dirs)
    with pytest.raises(ConfigError, match="entry_limit"):
        load_config(write_cfg(tmp_path, base + "\nentry_limit = 0\n"))
    with pytest.raises(ConfigError, match="entry_limit"):
        load_config(write_cfg(tmp_path, base + '\nentry_limit = "twelve"\n'))
    # bool is an int subclass; `entry_limit = true` is a typo, not 1.
    with pytest.raises(ConfigError, match="entry_limit"):
        load_config(write_cfg(tmp_path, base + "\nentry_limit = true\n"))
    with pytest.raises(ConfigError, match="entry_limit"):
        load_config(write_cfg(tmp_path, base + "\nentry_limit = false\n"))


def test_entry_limit_env_must_be_an_integer(tmp_path: Path, dirs, monkeypatch):
    monkeypatch.setenv("EMAIL_SYNDICATOR_ENTRY_LIMIT", "abc")
    with pytest.raises(ConfigError, match="entry_limit"):
        load_config(write_cfg(tmp_path, VALID_MAILDIR.format(**dirs)))


def test_ignore_must_be_a_list_of_strings(tmp_path: Path, dirs):
    base = VALID_MAILDIR.format(**dirs)
    with pytest.raises(ConfigError, match="ignore"):
        load_config(write_cfg(tmp_path, base + '\nignore = "nope"\n'))
    with pytest.raises(ConfigError, match="ignore"):
        load_config(write_cfg(tmp_path, base + "\nignore = [1, 2]\n"))


def test_output_path_need_not_exist_yet(tmp_path: Path, dirs):
    out = tmp_path / "does-not-exist-yet"
    cfg = load_config(
        write_cfg(tmp_path, VALID_MAILDIR.format(root=dirs["root"], out=str(out)))
    )
    assert cfg.output_path == out.resolve()  # preserved; created at sync time


def test_missing_input_directories_are_config_errors(tmp_path: Path, dirs):
    gone = tmp_path / "gone"
    with pytest.raises(ConfigError, match="maildir_root"):
        load_config(
            write_cfg(tmp_path, VALID_MAILDIR.format(root=str(gone), out=dirs["out"]))
        )
    with pytest.raises(ConfigError, match="notmuch_database"):
        load_config(
            write_cfg(tmp_path, VALID_NOTMUCH.format(root=str(gone), out=dirs["out"]))
        )


def test_input_paths_must_be_directories_not_files(tmp_path: Path, dirs):
    file = tmp_path / "not-a-dir"
    file.write_text("x")
    with pytest.raises(ConfigError, match="maildir_root"):
        load_config(
            write_cfg(tmp_path, VALID_MAILDIR.format(root=str(file), out=dirs["out"]))
        )
    with pytest.raises(ConfigError, match="notmuch_database"):
        load_config(
            write_cfg(tmp_path, VALID_NOTMUCH.format(root=str(file), out=dirs["out"]))
        )


def test_missing_required_keys(tmp_path: Path, dirs):
    formatted = VALID_MAILDIR.format(**dirs)
    without_output = formatted.replace(f'output_path = "{dirs["out"]}"\n', "")
    with pytest.raises(ConfigError, match="output_path"):
        load_config(write_cfg(tmp_path, without_output))
    without_engine = formatted.replace('engine = "maildir"\n', "")
    with pytest.raises(ConfigError, match="engine"):
        load_config(write_cfg(tmp_path, without_engine))


def test_unknown_keys_warn_but_load(tmp_path: Path, dirs):
    with pytest.warns(UserWarning, match="no_such_key"):
        cfg = load_config(
            write_cfg(tmp_path, VALID_MAILDIR.format(**dirs) + '\nno_such_key = "x"\n')
        )
    assert cfg.engine == "maildir"


def test_auth_defaults_disabled(tmp_path: Path, dirs):
    cfg = load_config(write_cfg(tmp_path, VALID_MAILDIR.format(**dirs)))
    assert cfg.auth_user is None
    assert cfg.auth_password is None
    assert cfg.basic_auth is None


def test_auth_loads_from_toml(tmp_path: Path, dirs):
    cfg = load_config(
        write_cfg(
            tmp_path,
            VALID_MAILDIR.format(**dirs)
            + '\nauth_user = "reader"\nauth_password = "sec:ret"\n',
        )
    )
    assert cfg.basic_auth == ("reader", "sec:ret")
    assert "sec:ret" not in repr(cfg)


def test_auth_loads_from_env_and_overrides_toml(
    tmp_path: Path, dirs, monkeypatch
):
    body = (
        VALID_MAILDIR.format(**dirs)
        + '\nauth_user = "old"\nauth_password = "oldpass"\n'
    )
    monkeypatch.setenv("EMAIL_SYNDICATOR_AUTH_USER", "reader")
    monkeypatch.setenv("EMAIL_SYNDICATOR_AUTH_PASSWORD", "envpass")
    cfg = load_config(write_cfg(tmp_path, body))
    assert cfg.basic_auth == ("reader", "envpass")


def test_auth_loads_from_env_alone(tmp_path: Path, dirs, monkeypatch):
    monkeypatch.setenv("EMAIL_SYNDICATOR_AUTH_USER", "reader")
    monkeypatch.setenv("EMAIL_SYNDICATOR_AUTH_PASSWORD", "envpass")
    cfg = load_config(write_cfg(tmp_path, VALID_MAILDIR.format(**dirs)))
    assert cfg.basic_auth == ("reader", "envpass")


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ('auth_user = "reader"\n', "set together"),
        ('auth_password = "secret"\n', "set together"),
        ('auth_user = ""\nauth_password = "secret"\n', "auth_user"),
        ('auth_user = "reader"\nauth_password = ""\n', "auth_password"),
        ('auth_user = 5\nauth_password = "secret"\n', "auth_user"),
        ('auth_user = "reader"\nauth_password = 5\n', "auth_password"),
        ('auth_user = "a:b"\nauth_password = "secret"\n', "auth_user"),
    ],
)
def test_auth_config_validation(tmp_path: Path, dirs, extra, match):
    body = VALID_MAILDIR.format(**dirs) + "\n" + extra
    with pytest.raises(ConfigError, match=match):
        load_config(write_cfg(tmp_path, body))


def test_opml_embed_credentials_loads_and_env_overrides(
    tmp_path: Path, dirs, monkeypatch
):
    body = VALID_MAILDIR.format(**dirs) + (
        'auth_user = "reader"\nauth_password = "secret"\n'
        "opml_embed_credentials = true\n"
    )
    cfg = load_config(write_cfg(tmp_path, body))
    assert cfg.opml_embed_credentials is True

    monkeypatch.setenv("EMAIL_SYNDICATOR_OPML_EMBED_CREDENTIALS", "false")
    cfg = load_config(write_cfg(tmp_path, body))
    assert cfg.opml_embed_credentials is False


def test_opml_embed_credentials_requires_auth(tmp_path: Path, dirs):
    body = VALID_MAILDIR.format(**dirs) + "opml_embed_credentials = true\n"
    with pytest.raises(ConfigError, match="opml_embed_credentials requires"):
        load_config(write_cfg(tmp_path, body))


def test_content_loads_from_toml_and_env_overrides(
    tmp_path: Path, dirs, monkeypatch
):
    base = VALID_MAILDIR.format(**dirs)
    cfg = load_config(
        write_cfg(tmp_path, base + '\ncontent = "text/html"\n')
    )
    assert cfg.content == (MIMEType.HTML,)

    cfg = load_config(
        write_cfg(
            tmp_path,
            base + '\ncontent = ["text/plain", "text/html", "text/html"]\n',
        )
    )
    assert cfg.content == (MIMEType.TEXT, MIMEType.HTML)

    body = base + '\ncontent = ["text/plain", "text/html"]\n'
    monkeypatch.setenv("EMAIL_SYNDICATOR_CONTENT", " text/html , text/plain ")
    cfg = load_config(write_cfg(tmp_path, body))
    assert cfg.content == (MIMEType.HTML, MIMEType.TEXT)


def test_content_config_validation(tmp_path: Path, dirs, monkeypatch):
    base = VALID_MAILDIR.format(**dirs)
    for extra in (
        "content = []\n",
        "content = 5\n",
        'content = "text/x-markdown"\n',
        'content = ["text/plain", 42]\n',
    ):
        with pytest.raises(ConfigError, match="content"):
            load_config(write_cfg(tmp_path, base + extra))

    monkeypatch.setenv("EMAIL_SYNDICATOR_CONTENT", "text/x-markdown")
    with pytest.raises(ConfigError, match="content"):
        load_config(write_cfg(tmp_path, base))


def test_opml_embed_credentials_must_be_boolean(tmp_path: Path, dirs, monkeypatch):
    body = VALID_MAILDIR.format(**dirs) + "opml_embed_credentials = \"yes\"\n"
    with pytest.raises(ConfigError, match="opml_embed_credentials"):
        load_config(write_cfg(tmp_path, body))

    monkeypatch.setenv("EMAIL_SYNDICATOR_OPML_EMBED_CREDENTIALS", "maybe")
    with pytest.raises(ConfigError, match="opml_embed_credentials"):
        load_config(write_cfg(tmp_path, VALID_MAILDIR.format(**dirs)))
