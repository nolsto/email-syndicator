"""Gitignore-style ignore matcher over the Maildir tree.

Patterns use pathspec's "gitignore" dialect (.gitignore-compatible)
and are evaluated relative to the Maildir root, as if a .gitignore file
sat at the root (see tests/test_ignore.py for the pinned semantics).
"""

from collections.abc import Iterable, Iterator

import pathspec


class Ignorer:
    """Decides which folders and message files fall outside feeds."""

    def __init__(self, spec: pathspec.PathSpec):
        self._spec = spec

    @classmethod
    def from_patterns(cls, patterns: Iterable[str]) -> Ignorer:
        return cls(pathspec.PathSpec.from_lines("gitignore", list(patterns)))

    def folder_ignored(self, rel_path: str) -> bool:
        """True if the directory (relative to root) or anything in it is ignored."""
        # A probe one level down also covers patterns that target the
        # directory's *contents* rather than its name ("Subdir/**").
        return self._spec.match_file(rel_path) or self._spec.match_file(rel_path + "/")

    def message_ignored(self, folder_rel: str, filename: str) -> bool:
        """True if a message file inside ``folder_rel`` is ignored.

        A message inherits ignore status from any enclosing directory (the
        prune semantics of directory-matching patterns), or when its own
        path matches a pattern directly.
        """
        full = f"{folder_rel}/{filename}" if folder_rel else filename
        for prefix in self._dir_prefixes(folder_rel):
            # Ancestors are directories, so they must be matched as such
            # ("Keep/"): a bare match ("Keep") cannot be rescued by a
            # negation and would wrongly prune a kept folder's messages.
            if self._spec.match_file(prefix + "/"):
                return True
        return self._spec.match_file(full)

    @staticmethod
    def _dir_prefixes(folder_rel: str) -> Iterator[str]:
        parts = folder_rel.split("/")
        for i in range(1, len(parts)):
            yield "/".join(parts[:i])
