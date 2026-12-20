"""Per-folder feed manifest (feed.toml): loading, validation, image files."""

from base64 import b64encode
from pathlib import Path

import pytest

from email_syndicator.config import ConfigError
from email_syndicator.manifest import FeedLink, FeedManifest, ManifestError
from email_syndicator.models import Header, LinkRule, MIMEType, Scope

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake"


def write_manifest(folder: Path, body: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "feed.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_no_directory_gives_defaults(tmp_path: Path) -> None:
    assert FeedManifest.load(None) == FeedManifest()
    assert FeedManifest.load(tmp_path / "nope") == FeedManifest()


def test_directory_without_manifest_gives_defaults(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    folder.mkdir()
    (folder / "new").mkdir()
    assert FeedManifest.load(folder) == FeedManifest()


def test_empty_feed_table_gives_defaults(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, "[feed]\n")
    assert FeedManifest.load(folder) == FeedManifest()


def test_limit(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, "[feed]\nlimit = 50\n")
    assert FeedManifest.load(folder).limit == 50


@pytest.mark.parametrize("bad", ["0", "-3", "50", True, 1.5])
def test_bad_limit_fails(tmp_path: Path, bad: object) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, f"[feed]\nlimit = {bad!r}\n")
    with pytest.raises(ManifestError, match="limit"):
        FeedManifest.load(folder)


def test_link_singular(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, '[feed]\nlink = "https://example.com/"\n')
    assert FeedManifest.load(folder).links == (
        FeedLink(href="https://example.com/"),
    )


def test_links_mixed_strings_and_tables(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(
        folder,
        """\
[feed]
links = [
    "https://example.com/first",
    { href = "https://example.com/second", rel = "self", title = "the list" },
    { href = "https://example.com/third" },
]
""",
    )
    assert FeedManifest.load(folder).links == (
        FeedLink(href="https://example.com/first"),
        FeedLink(href="https://example.com/second", rel="self", title="the list"),
        FeedLink(href="https://example.com/third"),
    )


@pytest.mark.parametrize(
    "body",
    [
        '[feed]\nlink = 5\n',  # not a URL
        '[feed]\nlinks = [{ rel = "self" }]\n',  # table without href
        '[feed]\nlinks = [{ href = 7 }]\n',  # href not a string
        "[feed]\nlinks = [\"\"]\n",  # empty URL
    ],
)
def test_bad_links_fail(tmp_path: Path, body: str) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, body)
    with pytest.raises(ManifestError, match="link"):
        FeedManifest.load(folder)


def test_singular_and_plural_together_fail(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(
        folder,
        '[feed]\nlink = "https://a.example/"\nlinks = ["https://b.example/"]\n',
    )
    with pytest.raises(ManifestError, match="not both"):
        FeedManifest.load(folder)


def test_categories_singular_and_plural(tmp_path: Path) -> None:
    folder = tmp_path / "A"
    write_manifest(folder, '[feed]\ncategory = "science"\n')
    assert FeedManifest.load(folder).categories == ("science",)

    folder = tmp_path / "B"
    write_manifest(folder, '[feed]\ncategories = ["science", "technology"]\n')
    assert FeedManifest.load(folder).categories == ("science", "technology")


def test_category_plus_categories_fails(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, '[feed]\ncategory = "a"\ncategories = ["b"]\n')
    with pytest.raises(ManifestError, match="not both"):
        FeedManifest.load(folder)


def test_bad_category_fails(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, '[feed]\ncategories = ["ok", ""]\n')
    with pytest.raises(ManifestError, match="categories"):
        FeedManifest.load(folder)


def test_icon_key_becomes_data_uri(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    b64 = b64encode(PNG_BYTES).decode()
    write_manifest(folder, f'[feed]\nicon = "{b64}"\n')
    assert FeedManifest.load(folder).icon == f"data:image/png;base64,{b64}"


def test_bad_icon_fails(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, '[feed]\nicon = "not base64!!"\n')
    with pytest.raises(ManifestError, match="base64"):
        FeedManifest.load(folder)


def test_icon_file_picked_up(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    folder.mkdir()
    (folder / "icon.png").write_bytes(PNG_BYTES)
    manifest = FeedManifest.load(folder)
    assert manifest.icon == "data:image/png;base64," + b64encode(PNG_BYTES).decode()
    assert manifest.logo is None


def test_manifest_icon_wins_over_file(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    folder.mkdir()
    (folder / "icon.png").write_bytes(PNG_BYTES)
    other = b"\x89PNG\r\n\x1a\nother"
    write_manifest(folder, f'[feed]\nicon = "{b64encode(other).decode()}"\n')
    assert FeedManifest.load(folder).icon == (
        "data:image/png;base64," + b64encode(other).decode()
    )


def test_logo_file_and_key(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    folder.mkdir()
    (folder / "logo.png").write_bytes(PNG_BYTES)
    assert FeedManifest.load(folder).logo == (
        "data:image/png;base64," + b64encode(PNG_BYTES).decode()
    )
    write_manifest(folder, f'[feed]\nlogo = "{b64encode(b"x").decode()}"\n')
    assert FeedManifest.load(folder).logo == "data:image/png;base64," + b64encode(b"x").decode()


def test_content_unset_inherits_global(tmp_path: Path) -> None:
    assert FeedManifest().body_pref is None
    folder = tmp_path / "Work"
    write_manifest(folder, "[feed]\n")
    assert FeedManifest.load(folder).body_pref is None


def test_content_singular_and_plural(tmp_path: Path) -> None:
    folder = tmp_path / "A"
    write_manifest(folder, '[feed]\ncontent = "text/html"\n')
    assert FeedManifest.load(folder).body_pref == (MIMEType.HTML,)

    folder = tmp_path / "B"
    write_manifest(folder, '[feed]\ncontent = ["text/plain", "text/html"]\n')
    assert FeedManifest.load(folder).body_pref == (MIMEType.TEXT, MIMEType.HTML)


def test_content_dedupes(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, '[feed]\ncontent = ["text/html", "text/html"]\n')
    assert FeedManifest.load(folder).body_pref == (MIMEType.HTML,)


@pytest.mark.parametrize(
    "body",
    [
        '[feed]\ncontent = "text/x-markdown"\n',
        '[feed]\ncontent = []\n',
        '[feed]\ncontent = 5\n',
        '[feed]\ncontent = ["text/plain", 42]\n',
    ],
)
def test_bad_content_fails(tmp_path: Path, body: str) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, body)
    with pytest.raises(ManifestError, match="content"):
        FeedManifest.load(folder)


def test_entry_link_pattern_compiles(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, "[feed]\nentry_link_pattern = 'https://example\\.com/[^\"]+'\n")
    manifest = FeedManifest.load(folder)
    assert [(p.rel, p.pattern.pattern) for p in manifest.entry_link_patterns] == [
        ("alternate", 'https://example\\.com/[^"]+')
    ]
    assert manifest.entry_link_patterns[0].pattern.search("https://example.com/post")


def test_entry_link_patterns_map_compiled_in_relation_order(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(
        folder,
        "[feed]\n[feed.entry_link_patterns]\n"
        "via = 'p-via'\n"
        "alternate = ['p-alt-1', 'p-alt-2']\n"
        "related = 'p-related'\n",
    )
    manifest = FeedManifest.load(folder)
    assert [(p.rel, p.pattern.pattern) for p in manifest.entry_link_patterns] == [
        ("alternate", "p-alt-1"),
        ("alternate", "p-alt-2"),
        ("related", "p-related"),
        ("via", "p-via"),
    ]


def test_entry_link_single_shorthand_and_other_relations_combine(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(
        folder,
        "[feed]\nentry_link_pattern = 'p-alt'\n"
        "[feed.entry_link_patterns]\nrelated = 'p-related'\n",
    )
    manifest = FeedManifest.load(folder)
    assert [(p.rel, p.pattern.pattern) for p in manifest.entry_link_patterns] == [
        ("alternate", "p-alt"),
        ("related", "p-related"),
    ]


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("[feed]\nentry_link_pattern = ''\n", "entry_link_pattern"),
        ("[feed]\nentry_link_pattern = 5\n", "entry_link_pattern"),
        ("[feed]\nentry_link_pattern = '('\n", "entry_link_pattern"),
        ("[feed]\nentry_link_patterns = 'nope'\n", "entry_link_patterns"),
        ("[feed]\n[feed.entry_link_patterns]\n", "entry_link_patterns"),
        ("[feed]\n[feed.entry_link_patterns]\nalternate = []\n", "entry_link_patterns.alternate"),
        ("[feed]\n[feed.entry_link_patterns]\nalternate = 5\n", "entry_link_patterns.alternate"),
        ("[feed]\n[feed.entry_link_patterns]\nalternate = ''\n", "entry_link_patterns.alternate"),
        ("[feed]\n[feed.entry_link_patterns]\nalternate = ['ok', '(']\n", r"alternate\[1\]"),
        ("[feed]\n[feed.entry_link_patterns]\nbogus = 'p'\n", "bogus"),
        (
            (
                "[feed]\nentry_link_pattern = 'p'\n"
                "[feed.entry_link_patterns]\nalternate = 'q'\n"
            ),
            "not both",
        ),
    ],
)
def test_bad_entry_link_patterns_fail(
    tmp_path: Path, body: str, match: str
) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, body)
    with pytest.raises(ManifestError, match=match):
        FeedManifest.load(folder)


def test_entry_link_header_shorthand(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, '[feed]\nentry_link_header = " X-Newsletter "\n')
    assert FeedManifest.load(folder).entry_link_rules == (
        LinkRule(Header("X-Newsletter"), Scope.ENTRY, "alternate"),
    )


def test_entry_link_headers_compiled_in_relation_order(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(
        folder,
        '[feed]\n[feed.entry_link_headers]\n'
        'via = "X-Via"\nalternate = "X-Newsletter"\nrelated = "X-Discussion"\n',
    )
    manifest = FeedManifest.load(folder)
    assert manifest.entry_link_rules == (
        LinkRule(Header("X-Newsletter"), Scope.ENTRY, "alternate"),
        LinkRule(Header("X-Discussion"), Scope.ENTRY, "related"),
        LinkRule(Header("X-Via"), Scope.ENTRY, "via"),
    )


def test_entry_link_header_shorthand_and_other_relations_combine(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(
        folder,
        '[feed]\nentry_link_header = "X-Newsletter"\n'
        '[feed.entry_link_headers]\nrelated = "X-Discussion"\n',
    )
    manifest = FeedManifest.load(folder)
    assert manifest.entry_link_rules == (
        LinkRule(Header("X-Newsletter"), Scope.ENTRY, "alternate"),
        LinkRule(Header("X-Discussion"), Scope.ENTRY, "related"),
    )


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ("[feed]\nentry_link_header = ''\n", "entry_link_header"),
        ("[feed]\nentry_link_header = 5\n", "entry_link_header"),
        ("[feed]\nentry_link_headers = 'nope'\n", "entry_link_headers"),
        ("[feed]\n[feed.entry_link_headers]\n", "entry_link_headers"),
        ("[feed]\n[feed.entry_link_headers]\nalternate = ''\n", "entry_link_headers.alternate"),
        ("[feed]\n[feed.entry_link_headers]\nalternate = 5\n", "entry_link_headers.alternate"),
        ("[feed]\n[feed.entry_link_headers]\nbogus = 'X-Bogus'\n", "bogus"),
        (
            (
                '[feed]\nentry_link_header = "X-One"\n'
                '[feed.entry_link_headers]\nalternate = "X-Two"\n'
            ),
            "not both",
        ),
    ],
)
def test_bad_entry_link_headers_fail(tmp_path: Path, body: str, match: str) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, body)
    with pytest.raises(ManifestError, match=match):
        FeedManifest.load(folder)


def test_unknown_keys_warn(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, "[feed]\nlimit = 5\nbogus = 1\n")
    with pytest.warns(UserWarning, match="bogus"):
        assert FeedManifest.load(folder).limit == 5


def test_invalid_toml_fails_and_names_the_file(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, "[feed\nlimit = 5\n")
    with pytest.raises(ManifestError, match="feed.toml"):
        FeedManifest.load(folder)


def test_missing_feed_table_fails(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, "[other]\nx = 1\n")
    with pytest.raises(ManifestError, match="\\[feed\\]"):
        FeedManifest.load(folder)


def test_manifest_error_is_a_config_error(tmp_path: Path) -> None:
    folder = tmp_path / "Work"
    write_manifest(folder, "[feed\n")
    with pytest.raises(ConfigError):
        FeedManifest.load(folder)
