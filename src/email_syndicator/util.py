import html
from pathlib import Path
from urllib.parse import urlsplit


def abs_path(value: str | Path, *, strict: bool = False) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve(strict)


def normalize_folder(folder: str | None) -> str | None:
    """Map a message directory to its feed folder (relative, '/'-separated).

    Trailing maildir components are dropped ("Mail/a/cur" -> "Mail/a"). A file
    sitting directly in the Maildir root's own new/ or cur/ yields None, as do
    root-only paths like "." (no owning folder; not synced in v1).
    """
    if folder is None:
        return None
    parts = [p for p in folder.split("/") if p and p != "."]
    maildir_subdirs = {"new", "cur", "tmp"}
    while len(parts) > 1 and parts[-1] in maildir_subdirs:
        parts.pop()
    if not parts or (len(parts) == 1 and parts[0] in maildir_subdirs):
        return None
    return "/".join(parts)


def http_url(value: str) -> str | None:
    url = html.unescape(value).strip()
    if not url or any(ch.isspace() for ch in url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    return url

