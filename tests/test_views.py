"""Serve-layer tests against a real server process.

The module fixture boots the actual console script (``email-syndicator serve``)
as a subprocess on an ephemeral port, so each test exercises the full chain:
CLI -> config load -> request routing -> cache/invalidation -> response bytes.
Assertions use plain urllib/http.client over HTTP -- no in-process app access.
"""

import base64
import http.client
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import feedparser
import pytest
from maildir_fixture import make_corpus, message_bytes

BASE_URL = "http://feeds.example.org/mail"
AUTH_USER = "reader"
AUTH_PASSWORD = "sec:ret"  # colons are legal in the password portion
requires_curl = pytest.mark.skipif(
    shutil.which("curl") is None, reason="curl CLI not available"
)


@dataclass
class ServeEnv:
    cfg_path: Path
    output: Path  # config.output_path (feed tree lives under <output>/feeds)
    base_http: str  # http://127.0.0.1:<port>

    def console(self, *args: str) -> subprocess.CompletedProcess[str]:
        script = Path(sys.executable).parent / "email-syndicator"
        return subprocess.run(
            [str(script), "-c", str(self.cfg_path), *args],
            capture_output=True,
            text=True,
            check=True,
        )


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@contextmanager
def _serve_env(
    tmp_path_factory: pytest.TempPathFactory,
    name: str,
    *,
    extra_config: str = "",
) -> Iterator[ServeEnv]:
    root_dir = tmp_path_factory.mktemp(name)
    maildir, output = root_dir / "mail", root_dir / "out"
    maildir.mkdir()
    make_corpus(maildir)

    cfg_path = root_dir / "config.toml"
    cfg_path.write_text(
        f'engine = "maildir"\n'
        f'base_url = "{BASE_URL}"\n'
        f'output_path = "{output}"\n'
        f'maildir_root = "{maildir}"\n'
        f"{extra_config}"
    )

    env = ServeEnv(cfg_path=cfg_path, output=output, base_http="")
    port = _free_port()
    script = Path(sys.executable).parent / "email-syndicator"
    env.console("sync")  # CLI wiring + initial render before serving begins
    server = subprocess.Popen(
        [str(script), "-c", str(cfg_path), "serve", "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    env.base_http = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(env.base_http + "/", timeout=5)
                break
            except urllib.error.HTTPError:
                break  # any HTTP answer means the app is up
            except TimeoutError, urllib.error.URLError:
                if time.monotonic() > deadline or server.poll() is not None:
                    log = (
                        server.stdout.read().decode(errors="replace")
                        if server.stdout
                        else ""
                    )
                    raise RuntimeError(f"server did not become ready:\n{log}")
                time.sleep(0.2)
        yield env
    finally:
        if server.poll() is None:
            server.terminate()
        server.wait(timeout=5)


@pytest.fixture(scope="module")
def serve(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ServeEnv]:
    with _serve_env(tmp_path_factory, "serve") as env:
        yield env


@pytest.fixture(scope="module")
def serve_auth(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ServeEnv]:
    extra = f'auth_user = "{AUTH_USER}"\nauth_password = "{AUTH_PASSWORD}"\n'
    with _serve_env(tmp_path_factory, "serve-auth", extra_config=extra) as env:
        yield env


@pytest.fixture(scope="module")
def serve_embed(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ServeEnv]:
    extra = (
        f'auth_user = "{AUTH_USER}"\nauth_password = "{AUTH_PASSWORD}"\n'
        "opml_embed_credentials = true\n"
    )
    with _serve_env(tmp_path_factory, "serve-embed", extra_config=extra) as env:
        yield env


def get(
    serve: ServeEnv, path: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    """GET a normalized path; (status, headers, body) for 2xx and error codes."""
    request = urllib.request.Request(serve.base_http + path, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def raw_get(serve: ServeEnv, raw_path: str) -> tuple[int, bytes]:
    """GET an un-normalized path string (urllib would rewrite these)."""
    status, _, body = http_request(serve, "GET", raw_path)
    return status, body


def http_request(
    serve: ServeEnv,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    host, _, port = serve.base_http.rpartition("://")[2].partition(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, dict(resp.headers), resp.read()
    finally:
        conn.close()


def basic_auth(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


def curl_get(
    url: str, output_path: Path, *, follow: bool = False
) -> tuple[int, bytes]:
    cmd = [
        "curl",
        "--silent",
        "--show-error",
        "--output",
        str(output_path),
        "--write-out",
        "%{http_code}",
    ]
    if follow:
        cmd.append("--location")
    cmd.append(url)
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return int(result.stdout), output_path.read_bytes()


def parse_opml(body: bytes):
    root = ET.fromstring(body)
    assert root.tag == "opml" and root.attrib["version"] == "2.0"
    return [el.attrib for el in root.find("body")]


def test_opml_index_at_root(serve: ServeEnv) -> None:
    status, headers, body = get(serve, "/")
    assert status == 200
    assert headers["Content-Type"] == "text/x-opml; charset=utf-8"
    outlines = parse_opml(body)
    urls = {o["xmlUrl"] for o in outlines}
    assert urls == {
        BASE_URL + "/inbox.xml",
        BASE_URL + "/lists/notmuch.xml",
        BASE_URL + "/archive/2024.xml",
    }
    texts = {o["text"]: o for o in outlines}
    assert all(o["type"] == "atom" for o in outlines)
    # Reader-facing label is the folder basename, not the full path.
    assert set(texts) == {"INBOX", "notmuch", "2024"}


def test_feeds_dot_opml_alias_is_identical(serve: ServeEnv) -> None:
    _, _, root_body = get(serve, "/")
    status, headers, alias_body = get(serve, "/feeds.opml")
    assert status == 200
    assert headers["Content-Type"] == "text/x-opml; charset=utf-8"
    assert alias_body == root_body


def test_feed_serves_atom_with_full_field_roundtrip(serve: ServeEnv) -> None:
    status, headers, body = get(serve, "/inbox.xml")
    assert status == 200
    assert headers["Content-Type"] == "application/atom+xml; charset=utf-8"

    parsed = feedparser.parse(body)
    assert not parsed.bozo
    # INBOX holds the corpus' two real messages; Message-IDs arrive with the
    # angle brackets stripped by make_entry_id, and cur/ sorts before new/.
    assert [e.id for e in parsed.entries] == ["id-b", "id-a"]
    assert {e.title for e in parsed.entries} == {"hello world"}
    # The self link carries the feed's absolute URL; note the document also
    # emits a rel=alternate pointing at the configured base URL.
    self_link = next(l for l in parsed.feed.links if l["rel"] == "self")
    assert self_link["href"] == BASE_URL + "/inbox.xml"
    alternate = next(l for l in parsed.feed.links if l["rel"] == "alternate")
    assert alternate["href"] == BASE_URL


def test_feed_without_extension_is_identical(serve: ServeEnv) -> None:
    _, _, with_ext = get(serve, "/inbox.xml")
    status, _, bare = get(serve, "/inbox")
    assert status == 200 and bare == with_ext

    _, _, nested = get(serve, "/lists/notmuch.xml")
    status, _, nested_bare = get(serve, "/lists/notmuch")
    assert status == 200 and nested_bare == nested


def test_unknown_feeds_404(serve: ServeEnv) -> None:
    for path in ("/nope", "/inbox/extra", "/lists"):
        status, headers, body = get(serve, path)
        assert status == 404, path
        assert "text/html" in headers.get("Content-Type", "")
        assert body and b"feeds.example.org" not in body


def test_path_traversal_is_rejected(serve: ServeEnv) -> None:
    # Plant dated-looking files where the pre-fix ordering would resolve them:
    # "..xml" -> ".." -> output_path, and ".xml" -> "" -> the feeds root.
    # Without the post-strip check these would be served as real feeds.
    for directory in (serve.output, serve.output / "feeds"):
        (directory / "20250101T000000Z.xml").write_text(
            '<feed xmlns="http://www.w3.org/2005/Atom"/>'
        )
    for raw in ("/../secret", "/lists/../../etc/passwd", "/..xml", "/.xml"):
        status, body = raw_get(serve, raw)
        # Slugs we wrote can never contain dot segments; the view 404s them.
        assert status == 404, (raw, body[:80])


def test_new_folder_appears_after_out_of_process_sync(serve: ServeEnv) -> None:
    _, _, inbox_before = get(serve, "/inbox.xml")

    # A brand-new folder appears only after a real sync run elsewhere.
    leaf = serve.cfg_path.parent / "mail" / "ServeTest" / "new"
    leaf.mkdir(parents=True)
    (leaf / "1.eml").write_bytes(message_bytes("serve-1", "from the serve test"))
    result = serve.console("sync")
    assert "updated 1 feed(s)" in result.stdout

    status, _, body = get(serve, "/servetest.xml")
    assert status == 200 and b"<title>from the serve test</title>" in body
    # OPML (re-read from disk state each request) lists it with its full URL.
    urls = {o["xmlUrl"] for o in parse_opml(get(serve, "/")[2])}
    assert BASE_URL + "/servetest.xml" in urls
    # Append-only: the untouched INBOX feed is byte-identical to before.
    _, _, inbox_after = get(serve, "/inbox.xml")
    assert inbox_after == inbox_before


def test_sync_quiet_suppresses_output_but_still_writes(serve: ServeEnv) -> None:
    leaf = serve.cfg_path.parent / "mail" / "QuietTest" / "new"
    leaf.mkdir(parents=True)
    (leaf / "1.eml").write_bytes(message_bytes("quiet-1", "quiet feed"))

    result = serve.console("sync", "--quiet")
    assert result.stdout == ""
    assert result.stderr == ""

    status, _, body = get(serve, "/quiettest.xml")
    assert status == 200 and b"<title>quiet feed</title>" in body


def test_prune_removes_feed_and_opml_outline_after_folder_deleted(
    serve: ServeEnv,
) -> None:
    leaf = serve.cfg_path.parent / "mail" / "PruneTest" / "new"
    leaf.mkdir(parents=True)
    (leaf / "1.eml").write_bytes(message_bytes("prune-1", "prune feed"))
    assert "updated " in serve.console("sync").stdout
    assert get(serve, "/prunetest.xml")[0] == 200

    shutil.rmtree(serve.cfg_path.parent / "mail" / "PruneTest")
    serve.console("sync")
    assert get(serve, "/prunetest.xml")[0] == 200

    dry = serve.console("prune", "--dry-run")
    assert "would remove 1 feed(s): prunetest" in dry.stdout
    assert dry.stderr == ""
    assert get(serve, "/prunetest.xml")[0] == 200

    result = serve.console("prune")
    assert "removed 1 feed(s): prunetest" in result.stdout
    assert result.stderr == ""
    assert get(serve, "/prunetest.xml")[0] == 404
    urls = {o["xmlUrl"] for o in parse_opml(get(serve, "/")[2])}
    assert BASE_URL + "/prunetest.xml" not in urls
    assert serve.console("prune").stdout == "no feeds to remove\n"


def test_sync_quiet_does_not_hide_config_errors(serve: ServeEnv) -> None:
    script = Path(sys.executable).parent / "email-syndicator"
    result = subprocess.run(
        [
            str(script),
            "-c",
            str(serve.cfg_path.parent / "missing.toml"),
            "sync",
            "--quiet",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr != ""


def test_corrupt_state_500s_opml_but_feeds_stay_opaque(serve: ServeEnv) -> None:
    state_dir = serve.output / "feeds" / "lists" / "notmuch"
    files = list(state_dir.glob("*.xml"))
    assert len(files) == 1, "expect exactly one dated state file per feed dir"
    (file := files[0]).write_bytes(b"<broken")

    status, _, body = get(serve, "/")
    # Sync would fail loud; the serve layer degrades to an explicit 500 that
    # names the broken state so one unreadable file cannot hide the rest.
    assert status == 500
    assert b"lists/notmuch" in body and b"unreadable feed state" in body

    # Feed bytes are opaque to this route: a corrupt state still streams as-is.
    status, _, feed_body = get(serve, "/lists/notmuch.xml")
    assert status == 200 and feed_body == b"<broken"

    # Any parseable Atom document re-heals the OPML index on next request;
    # the outline is taken from the (restored) self link + title.
    restored = (
        f'<feed xmlns="http://www.w3.org/2005/Atom"><title>notmuch</title>'
        f'<link rel="self" href="{BASE_URL}/lists/notmuch.xml"/></feed>'
    ).encode()
    file.write_bytes(restored)
    status, _, body = get(serve, "/")
    assert status == 200 and BASE_URL.encode() + b"/lists/notmuch.xml" in body


def test_feed_conditional_get_tracks_state_file(serve: ServeEnv) -> None:
    leaf = serve.cfg_path.parent / "mail" / "CondTest" / "new"
    leaf.mkdir(parents=True)
    (leaf / "1.eml").write_bytes(message_bytes("cond-1", "first"))
    assert "updated " in serve.console("sync").stdout

    status, headers, _ = get(serve, "/condtest.xml")
    assert status == 200
    etag, last_modified = headers["ETag"], headers["Last-Modified"]

    status, response_headers, body = get(
        serve, "/condtest.xml", {"If-None-Match": etag}
    )
    assert status == 304 and body == b""
    assert response_headers["ETag"] == etag

    status, _, body = get(
        serve, "/condtest.xml", {"If-Modified-Since": last_modified}
    )
    assert status == 304 and body == b""

    # A later sync writes a new dated file (new ETag), so the old validator
    # must stop matching and the updated document must stream in full.
    time.sleep(1.05)
    (leaf / "2.eml").write_bytes(message_bytes("cond-2", "second"))
    assert "updated " in serve.console("sync").stdout

    status, headers, body = get(serve, "/condtest.xml", {"If-None-Match": etag})
    assert status == 200
    assert headers["ETag"] != etag
    assert b"<title>second</title>" in body


def test_opml_conditional_get_tracks_feed_state(serve: ServeEnv) -> None:
    status, headers, _ = get(serve, "/feeds.opml")
    assert status == 200
    etag, last_modified = headers["ETag"], headers["Last-Modified"]

    status, response_headers, body = get(
        serve, "/feeds.opml", {"If-None-Match": etag}
    )
    assert status == 304 and body == b""
    assert response_headers["ETag"] == etag

    status, _, body = get(
        serve, "/feeds.opml", {"If-Modified-Since": last_modified}
    )
    assert status == 304 and body == b""

    leaf = serve.cfg_path.parent / "mail" / "OpmlChange" / "new"
    leaf.mkdir(parents=True)
    (leaf / "1.eml").write_bytes(message_bytes("opml-1", "new feed"))
    assert "updated " in serve.console("sync").stdout

    status, headers, body = get(serve, "/feeds.opml", {"If-None-Match": etag})
    assert status == 200
    assert headers["ETag"] != etag
    assert b"opmlchange.xml" in body


def test_only_safe_methods_are_allowed(serve: ServeEnv) -> None:
    host, _, port = serve.base_http.rpartition("://")[2].partition(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    try:
        conn.request("HEAD", "/inbox.xml")
        resp = conn.getresponse()
        assert resp.status == 200
        assert resp.getheader("Content-Type") == "application/atom+xml; charset=utf-8"
        assert resp.read() == b""

        conn.request("OPTIONS", "/inbox.xml")
        resp = conn.getresponse()
        assert resp.status == 405
        assert resp.getheader("Allow") == "GET, HEAD"
        resp.read()
    finally:
        conn.close()


def test_basic_auth_protects_all_routes(serve_auth: ServeEnv) -> None:
    challenge = 'Basic realm="email-syndicator", charset="UTF-8"'
    for path in ("/", "/feeds.opml", "/inbox.xml", "/inbox", "/lists/notmuch.xml"):
        status, headers, body = get(serve_auth, path)
        assert status == 401, path
        assert headers["Content-Type"] == "text/plain; charset=utf-8"
        assert headers["WWW-Authenticate"] == challenge
        assert b"<feed" not in body and b"<opml" not in body


def test_basic_auth_rejects_bad_credentials(serve_auth: ServeEnv) -> None:
    bad_headers = [
        "Bearer token",
        "Basic",
        "Basic !!!not-base64!!!",
        "Basic " + base64.b64encode(b"no-colon").decode("ascii"),
        "Basic " + base64.b64encode(b"reader:wrong").decode("ascii"),
        "Basic " + base64.b64encode(b"wrong:secret").decode("ascii"),
        "Basic " + base64.b64encode(b"reader:\xff").decode("ascii"),
    ]
    for header in bad_headers:
        status, headers, body = get(
            serve_auth, "/feeds.opml", {"Authorization": header}
        )
        assert status == 401, header
        assert "WWW-Authenticate" in headers
        assert body


def test_basic_auth_grants_access(serve_auth: ServeEnv) -> None:
    auth = basic_auth(AUTH_USER, AUTH_PASSWORD)
    status, headers, body = get(serve_auth, "/feeds.opml", headers=auth)
    assert status == 200
    assert headers["Content-Type"] == "text/x-opml; charset=utf-8"
    assert b"inbox.xml" in body
    assert not any("@" in o["xmlUrl"] for o in parse_opml(body))

    status, headers, body = get(serve_auth, "/inbox.xml", headers=auth)
    assert status == 200
    assert headers["Content-Type"] == "application/atom+xml; charset=utf-8"
    assert b"<feed" in body

    status, headers, body = get(serve_auth, "/", headers=auth)
    assert status == 200
    assert headers["Content-Type"] == "text/x-opml; charset=utf-8"

    # Basic auth scheme is case-insensitive per RFC 7617.
    token = auth["Authorization"].split(" ", 1)[1]
    status, _, _ = get(
        serve_auth, "/feeds.opml", headers={"Authorization": f"basic {token}"}
    )
    assert status == 200


@pytest.mark.parametrize("path", ["/inbox.xml", "/feeds.opml"])
def test_basic_auth_precedes_conditional_get(serve_auth: ServeEnv, path: str) -> None:
    auth = basic_auth(AUTH_USER, AUTH_PASSWORD)
    status, headers, _ = get(serve_auth, path, headers=auth)
    assert status == 200
    etag = headers["ETag"]

    status, response_headers, body = get(
        serve_auth, path, headers={"If-None-Match": etag}
    )
    assert status == 401
    assert response_headers.get("ETag") is None
    assert body

    status, _, body = get(
        serve_auth, path, headers={**auth, "If-None-Match": etag}
    )
    assert status == 304 and body == b""


def test_basic_auth_head_and_methods(serve_auth: ServeEnv) -> None:
    auth = basic_auth(AUTH_USER, AUTH_PASSWORD)
    status, _, body = http_request(serve_auth, "HEAD", "/inbox.xml")
    assert status == 401 and body == b""

    status, headers, body = http_request(serve_auth, "HEAD", "/inbox.xml", auth)
    assert status == 200
    assert headers["Content-Type"] == "application/atom+xml; charset=utf-8"
    assert body == b""

    status, _, _ = http_request(serve_auth, "POST", "/inbox.xml")
    assert status == 401

    status, headers, body = http_request(serve_auth, "POST", "/inbox.xml", auth)
    assert status == 405
    assert headers["Allow"] == "GET, HEAD"


@requires_curl
def test_opml_embed_credentials_inserts_encoded_credentials(
    serve_embed: ServeEnv, tmp_path: Path
) -> None:
    status, _, body = get(
        serve_embed, "/feeds.opml", headers=basic_auth(AUTH_USER, AUTH_PASSWORD)
    )
    assert status == 200
    userinfo = f"{AUTH_USER}:{quote(AUTH_PASSWORD, safe='')}@"
    prefix = BASE_URL.replace("http://", f"http://{userinfo}")
    urls = {o["xmlUrl"] for o in parse_opml(body)}
    assert urls == {
        prefix + "/inbox.xml",
        prefix + "/lists/notmuch.xml",
        prefix + "/archive/2024.xml",
    }

    # The embedded credentials must work as actual HTTP Basic credentials.
    inbox_url = next(url for url in urls if url.endswith("/inbox.xml"))
    local_base = serve_embed.base_http.replace("http://", f"http://{userinfo}")
    local_url = inbox_url.replace(prefix, local_base)
    status, feed_body = curl_get(local_url, tmp_path / "inbox.xml")
    assert status == 200
    assert b"<feed" in feed_body


@requires_curl
def test_url_embedded_basic_credentials_work_with_curl(
    serve_auth: ServeEnv, tmp_path: Path
) -> None:
    host = serve_auth.base_http.removeprefix("http://")
    userinfo = f"{AUTH_USER}:{AUTH_PASSWORD}"

    status, body = curl_get(
        f"http://{userinfo}@{host}/feeds.opml", tmp_path / "opml.xml"
    )
    assert status == 200
    assert b"inbox.xml" in body and b"opml" in body.lower()

    status, body = curl_get(
        f"http://{userinfo}@{host}/inbox.xml", tmp_path / "inbox.xml"
    )
    assert status == 200
    assert b"<feed" in body

    status, body = curl_get(
        f"http://{userinfo}@{host}/", tmp_path / "root.xml", follow=True
    )
    assert status == 200
    assert body == (tmp_path / "opml.xml").read_bytes()

    status, body = curl_get(
        f"http://wrong:secret@{host}/feeds.opml", tmp_path / "wrong.xml"
    )
    assert status == 401
    assert b"inbox.xml" not in body

    encoded_password = AUTH_PASSWORD.replace(":", "%3A")
    status, body = curl_get(
        f"http://{AUTH_USER}:{encoded_password}@{host}/feeds.opml",
        tmp_path / "encoded.xml",
    )
    assert status == 200
    assert body == (tmp_path / "opml.xml").read_bytes()
