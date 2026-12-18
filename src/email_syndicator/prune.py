"""Explicit maintenance pass for rendered feed state.

Sync never deletes feeds: a feed whose source folder was removed stays on disk
(and in the served OPML index) until this command runs. Prune compares the
feed state directories with the folders that currently exist in the mailbox
and removes rendered state for missing folders.
"""

from pathlib import Path

from .atom_render import feeds_root, parse_dated_name, slug_for, state_file_at
from .config import Config
from .engines import build_engine


def run_prune(config: Config, *, dry_run: bool = False) -> list[str]:
    """Remove feed state whose source folder no longer exists.

    Returns the affected feed slugs in sorted order. With dry_run=True,
    reports the same slugs without changing the output tree.
    """
    live_slugs = {slug_for(folder) for folder in build_engine(config).folders()}
    root = feeds_root(config)
    if not root.is_dir():
        return []
    candidates: list[tuple[Path, str]] = []
    for directory in root.rglob("*"):
        if not directory.is_dir():
            continue
        slug = directory.relative_to(root).as_posix()
        if slug in live_slugs or state_file_at(directory) is None:
            continue
        candidates.append((directory, slug))
    if not dry_run:
        # Deepest first so nested feed directories empty before their parents.
        for directory, _ in sorted(
            candidates, key=lambda item: item[1].count("/"), reverse=True
        ):
            _remove_feed_state(root, directory)
    return sorted(slug for _, slug in candidates)


def _remove_feed_state(root: Path, directory: Path) -> None:
    for path in directory.iterdir():
        if path.is_file() and parse_dated_name(path.name) is not None:
            path.unlink()
    current = directory
    while current != root:
        try:
            current.rmdir()
        except OSError:
            break  # unrelated files remain; leave them and their parent
        current = current.parent
