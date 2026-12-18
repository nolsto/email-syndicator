"""email-syndicator aggregates Maildir emails into Atom 1.0 feeds collected in an
OPML 2.0 document, served over HTTP by a nanodjango application that reads
state from disk (rendered feeds).

CLI surface:

    email-syndicator [-c CONFIG] serve [--host H] [--port P]
    email-syndicator [-c CONFIG] sync  [--watch] [--quiet]
    email-syndicator [-c CONFIG] prune [--dry-run]
"""

import argparse
import logging
import sys
from collections.abc import Sequence

from email_syndicator.config import ConfigError, load_config
from email_syndicator.prune import run_prune
from email_syndicator.sync import run_sync, run_watch

__all__ = ["main"]

logger = logging.getLogger(__name__)


def _configure_logging(level: int = logging.INFO) -> None:
    """Send this package's log lines to stdout, message only.

    A package-level logger and handler keep Django's logging configuration
    (which ``serve`` triggers via django.setup()) from duplicating or
    reformatting our lines; StreamHandler flushes every record, so a long-lived
    watch daemon never leaves per-pass lines in a buffered stdout.
    """
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.propagate = False
    logger.setLevel(level)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="email-syndicator", description=__doc__.splitlines()[0]
    )
    parser.add_argument(
        "-c", "--config", help="path to TOML config (or set EMAIL_SYNDICATOR_CONFIG)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="run the HTTP server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8467)

    p_sync = sub.add_parser("sync", help="render feeds from the mailbox")
    p_sync.add_argument(
        "--watch", action="store_true", help="re-sync on filesystem changes"
    )
    p_sync.add_argument(
        "--quiet", action="store_true", help="suppress informational output"
    )

    p_prune = sub.add_parser(
        "prune", help="remove feeds whose source folders no longer exist"
    )
    p_prune.add_argument(
        "--dry-run", action="store_true", help="report feeds without removing them"
    )

    args = parser.parse_args(argv)
    _configure_logging(
        logging.WARNING if args.command == "sync" and args.quiet else logging.INFO
    )
    try:
        config = load_config(args.config)
        if args.command == "serve":
            from email_syndicator.serve import run_serve

            run_serve(config, host=args.host, port=args.port)
        elif args.command == "prune":
            removed = run_prune(config, dry_run=args.dry_run)
            if not removed:
                logger.info("no feeds to remove")
            elif args.dry_run:
                logger.info(
                    "would remove %d feed(s): %s", len(removed), ", ".join(removed)
                )
            else:
                logger.info(
                    "removed %d feed(s): %s", len(removed), ", ".join(removed)
                )
        elif args.watch:
            run_watch(config)
        else:
            count = run_sync(config)
            logger.info("updated %d feed(s)", count)
    except ConfigError as e:
        parser.error(str(e))


if __name__ == "__main__":
    main()
