"""WSGI bootstrap and ``serve`` command for the rendered feeds.

Serving delegates to Django's management machinery (the same runserver path
nanodjango's ``app.manage(["runserver", ...])`` uses), with two small hooks:
a server class that skips the startup DNS lookup, and a no-op migration check
because this project has no database. ``sync`` remains a plain CLI command and
never imports this module.
"""

import logging
import socketserver

from django.core.management import call_command
from django.core.management.commands.runserver import Command as RunserverCommand
from django.core.servers.basehttp import WSGIServer
from nanodjango import Django

from . import views
from .atom_render import feeds_root
from .config import Config

logger = logging.getLogger(__name__)


def build_app(config: Config):
    """The nanodjango application serving config's output tree."""
    views.configure(
        feeds_root(config),
        auth=config.basic_auth,
        embed_credentials=config.opml_embed_credentials,
    )
    # APP_NAME pins the module label (launch context varies; default detection
    # is unreliable). DEBUG=False keeps error responses plain instead of
    # exposing debug URL patterns; STATIC_ROOT=None and empty STATICFILES_DIRS
    # keep staticfiles from warning about directories we never serve. CSRF is
    # irrelevant for this read-only, cookie-less API, and would otherwise turn
    # unsafe methods into 403s before auth and @require_safe can answer 401/405.
    app = Django(
        APP_NAME="email_syndicator",
        STATIC_ROOT=None,
        STATICFILES_DIRS=[],
        DEBUG=False,
        MIDDLEWARE=lambda middleware: [
            m
            for m in middleware
            if m != "django.middleware.csrf.CsrfViewMiddleware"
        ],
    )
    app.path("", include="email_syndicator.views")
    return app


class _Server(WSGIServer):
    # runserver wraps this class with ThreadingMixIn (one worker thread per
    # connection) when serving. What it does not avoid is http.server's
    # server_bind calling socket.getfqdn() (a reverse+forward DNS lookup),
    # which stalls startup for tens of seconds when the resolver falls back to
    # mDNS; set the same attributes from the bound address instead.
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        host, port = self.socket.getsockname()
        self.server_name = host
        self.server_port = port
        self.setup_environ()


class ServeCommand(RunserverCommand):
    """runserver wired to the app's WSGI wrapper and DNS-stall-free server."""

    server_cls = _Server

    def __init__(self, wsgi_handler, **kwargs):
        super().__init__(**kwargs)
        self._wsgi_handler = wsgi_handler

    def get_handler(self, *args, **options):
        return self._wsgi_handler

    def check_migrations(self):
        pass  # no database: feed state is the dated XML files on disk


def run_serve(config: Config, host: str = "127.0.0.1", port: int = 8467) -> None:
    """Serve config's rendered feeds over HTTP (blocking)."""
    app = build_app(config)

    def wsgi(environ, start_response):
        # Dev mode on purpose: nanodjango's is_prod path launches a
        # collectstatic subprocess mid first-request, and we ship no static assets.
        return app.wsgi(environ, start_response, is_prod=False)

    addrport = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    logger.info("Serving %s; OPML document at http://%s/", feeds_root(config), addrport)
    try:
        call_command(ServeCommand(wsgi), addrport, use_reloader=False)
    finally:
        logger.info("stopped")
