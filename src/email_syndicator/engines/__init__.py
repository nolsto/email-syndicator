"""Mailbox backends behind one interface, chosen by ``Config.engine``."""

from ..config import Config
from .base import Engine, group_by_folder
from .maildir import MaildirEngine
from .notmuch import NotmuchEngine

__all__ = [
    "Engine",
    "MaildirEngine",
    "NotmuchEngine",
    "build_engine",
    "group_by_folder",
]


def build_engine(config: Config) -> Engine:
    """Select and build the engine named by the configuration.

    Config validation guarantees ``engine`` is one of the two known
    values, so no unmatched case can occur here.
    """
    if config.engine == "maildir":
        return MaildirEngine.from_config(config)
    return NotmuchEngine.from_config(config)
