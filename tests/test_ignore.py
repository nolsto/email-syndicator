"""Pinned semantics for the gitignore-style ignore matcher.

These encode observed pathspec (gitwildmatch) behavior as tested against
pathspec 1.1.1 — patterns are evaluated relative to the Maildir root, exactly
like a .gitignore file placed there:

- a pattern containing ``/`` is anchored at the root ("Subdir/**" does not
  match "a/Subdir/f")
- a bare-name pattern matches that name at any depth and prunes everything
  underneath it (directory semantics)
- negation with ``!`` works last-match-wins
"""

import pytest

from email_syndicator.ignorer import Ignorer


def test_empty_patterns_ignore_nothing():
    ign = Ignorer.from_patterns([])
    assert not ign.folder_ignored("anything/at/all")
    assert not ign.message_ignored("a/b", "1759.M2pQ3:2,S")


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        ("Subdir", True),
        ("Subdir/a/b", True),
        ("Subdirectory/x", False),
        ("subdir/f", False),  # case-sensitive
        ("a/Subdir", False),  # contains '/' -> anchored at root
    ],
)
def test_folder_pattern_anchored(rel_path, expected):
    ign = Ignorer.from_patterns(["Subdir/**"])
    assert ign.folder_ignored(rel_path) is expected


@pytest.mark.parametrize(
    ("folder", "filename"),
    [
        ("Subdir", "1759.M2pQ3:2,S"),
        ("Subdir/a/b", "whatever.txt"),
    ],
)
def test_folder_pattern_prunes_messages_under_it(folder, filename):
    ign = Ignorer.from_patterns(["Subdir/**"])
    assert ign.message_ignored(folder, filename)


@pytest.mark.parametrize(
    ("folder", "filename"),
    [
        ("Root", "1759.M2pQ3:2,S"),
        ("Other/a", "x.eml"),
    ],
)
def test_folder_pattern_does_not_prune_siblings(folder, filename):
    ign = Ignorer.from_patterns(["Subdir/**"])
    assert not ign.message_ignored(folder, filename)


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        ("archive", True),
        ("deep/archive", True),  # bare name matches at any depth
        ("archives", False),     # ...but only the exact name
    ],
)
def test_bare_name_matches_any_depth(rel_path, expected):
    ign = Ignorer.from_patterns(["archive"])
    assert ign.folder_ignored(rel_path) is expected


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        ("archive", True),
        ("deep/archive", True),   # explicit any-depth prefix
        ("archives", False),
    ],
)
def test_starstar_prefix_matches_any_depth(rel_path, expected):
    ign = Ignorer.from_patterns(["**/archive"])
    assert ign.folder_ignored(rel_path) is expected


def test_bare_name_prunes_messages_under_folder():
    ign = Ignorer.from_patterns(["archive"])
    assert ign.message_ignored("deep/archive", "1759.M2pQ3:2,S")


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        # only the negated subtree is kept (the "only create feeds from X" idiom)
        ("Keep/x/y", False),
        ("Other", True),
        ("Other/a", True),
        ("Rootfile-folder", True),  # matches '*' at any level? -> anchored bare '*', yes
    ],
)
def test_negation_last_match_wins(rel_path, expected):
    ign = Ignorer.from_patterns(["*", "!Keep/**"])
    assert ign.folder_ignored(rel_path) is expected


def test_negation_keeps_messages_inside_kept_folder():
    # The "only create feeds from X" idiom must hold at message level too:
    # ancestors are matched as directories so a negation can rescue them.
    ign = Ignorer.from_patterns(["*", "!Keep/**"])
    assert not ign.message_ignored("Keep/x", "1759.M2pQ3:2,S")
    assert not ign.message_ignored("Keep", "1759.M2pQ3:2,S")
    assert ign.message_ignored("Other", "1759.M2pQ3:2,S")
    assert ign.message_ignored("Other/a", "x.eml")


@pytest.mark.parametrize(
    ("folder", "filename", "expected"),
    [
        # CPython mailbox convention: ':<info><flags>' with flags sorted, e.g. FS
        ("Sports", "1759.M2pQ3:2,FS", True),   # flagged+seen -> ignored
        ("a/b/c", "99x:2,S", False),           # seen only -> kept
        ("e", "plain.1.MnoColon", False),      # no flags at all (new/ file)
        ("f", "M3qFz9.P2R:2,S", False),        # 'F' in the uniq part must NOT match
    ],
)
def test_imap_flag_pattern(folder, filename, expected):
    ign = Ignorer.from_patterns(["*:*F*"])
    assert ign.message_ignored(folder, filename) is expected
