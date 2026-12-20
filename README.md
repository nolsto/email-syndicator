# Email Syndicator

Turn Maildir folders into Atom 1.0 feeds collected in one OPML 2.0 index.

`email-syndicator` reads a Maildir tree directly or queries an existing
notmuch database, writes one dated feed file per Maildir folder to disk, and
serves the feeds and OPML index with a small Django/nanodjango application.
There is no database and no long-running process required for syncing.

## Quick start

Requirements:

- Python 3.14 or newer
- [`uv`](https://docs.astral.sh/uv/)
- [`notmuch`](https://notmuchmail.org/) CLI only when using the notmuch engine

Create a configuration file, for example `email-syndicator.toml`:

```toml
engine = "maildir"
base_url = "http://127.0.0.1:8467"
output_path = "/var/lib/email-syndicator"
maildir_root = "/home/me/Mail"
```

Render the feeds, then start the server:

```sh
uv sync
uv run email-syndicator -c email-syndicator.toml sync
uv run email-syndicator -c email-syndicator.toml serve
```

Point an RSS/Atom reader at `http://127.0.0.1:8467/` or
`http://127.0.0.1:8467/feeds.opml`.

## Configuration

Configuration is read from a TOML file passed with `-c`/`--config`. If no
path is given, `EMAIL_SYNDICATOR_CONFIG` is used; there is no implicit config
file search.

Required keys:

| Key | Description |
| --- | --- |
| `engine` | `"maildir"` or `"notmuch"` |
| `base_url` | Absolute URL used for feed links and OPML entries; may include a subpath |
| `output_path` | Directory where rendered feed state is written |

Engine-specific keys:

| Key | Description |
| --- | --- |
| `maildir_root` | Maildir root; required for `engine = "maildir"`, optional for `engine = "notmuch"` (defaults to `notmuch_database`) |
| `notmuch_database` | notmuch database directory (`database.path`); required for `engine = "notmuch"` |

Optional keys:

| Key | Default | Description |
| --- | --- | --- |
| `entry_limit` | `50` | Maximum entries kept per feed |
| `ignore` | none | Gitignore-style patterns for Maildir folders or messages to exclude |
| `content` | `["text/plain", "text/html"]` | Default body preference order; a Maildir folder's `feed.toml` overrides it |
| `auth_user` | none | HTTP Basic username |
| `auth_password` | none | HTTP Basic password; must be set together with `auth_user` |
| `opml_embed_credentials` | `false` | Embed Basic auth credentials in OPML outline `xmlUrl`s; requires `auth_user` and `auth_password` |

Path values may be relative to the current directory; they are resolved to
absolute paths when configuration is loaded. `base_url` has any trailing
slash removed.

### Environment variables

Every configuration field can be overridden with an environment variable
using the `EMAIL_SYNDICATOR_` prefix. For example:

```sh
export EMAIL_SYNDICATOR_OUTPUT_PATH=/srv/email-syndicator
export EMAIL_SYNDICATOR_ENTRY_LIMIT=100
export EMAIL_SYNDICATOR_CONTENT=text/html,text/plain
```

`EMAIL_SYNDICATOR_IGNORE` is a comma-separated list and adds to any `ignore`
entries already in the TOML file. Environment variables take precedence over
TOML values.

### notmuch example

```toml
engine = "notmuch"
base_url = "http://127.0.0.1:8467"
output_path = "/var/lib/email-syndicator"
maildir_root = "/home/me/Mail"
notmuch_database = "/home/me/.cache/notmuch"
```

`notmuch_database` is notmuch's `database.path`; `maildir_root` is its
`mail_root`. The two may be the same directory (the traditional layout) or
separate (a split layout). When `maildir_root` is omitted for the notmuch
engine, it defaults to `notmuch_database`.

With the notmuch engine, set `maildir_root` if the mail tree differs from the
notmuch database path, and to enable Maildir folder manifests.

The notmuch engine queries the existing index; it never runs `notmuch new`.
Run `notmuch new` yourself after delivering mail. To synchronize automatically,
install the example `post-new` hook in notmuch's hook directory
(`notmuch config get database.hook_dir`):

```sh
HOOK_DIR=$(notmuch config get database.hook_dir)
cp examples/post-new "$HOOK_DIR/post-new"
chmod +x "$HOOK_DIR/post-new"
```

For a split database/mail-root layout, notmuch's default hook directory is
`<database.path>/hooks`; for the traditional layout it is
`<database.path>/.notmuch/hooks`.

Edit the hook's fallback config path or set `EMAIL_SYNDICATOR_CONFIG` to an
absolute path. The hook runs `email-syndicator -c "$CONFIG" sync --quiet`.

## Commands

```text
email-syndicator [-c CONFIG] serve [--host HOST] [--port PORT]
email-syndicator [-c CONFIG] sync  [--watch] [--quiet]
email-syndicator [-c CONFIG] prune [--dry-run]
```

### `sync`

Reads the mailbox, merges messages newer than the previous sync cutoff, and
writes feeds only when their content changed.

```sh
uv run email-syndicator -c config.toml sync
```

- `--watch` keeps running and re-syncs after filesystem changes. Watch mode
  supports Maildir only; with notmuch, use the `post-new` hook.
- `--quiet` suppresses informational output. Warnings, errors, and
  configuration failures still appear.

### `prune`

Removes rendered feed state whose source Maildir folder no longer exists.

```sh
uv run email-syndicator -c config.toml prune
uv run email-syndicator -c config.toml prune --dry-run
```

Deleting messages does not remove entries from their feed; entries stay until
evicted by `entry_limit` or a manifest's `limit`. Deleting a Maildir folder
leaves its last feed on disk until `prune` is run. `sync` never removes feeds.
Empty Maildir folders that still exist on disk keep their feeds.

### `serve`

```sh
uv run email-syndicator -c config.toml serve --host 127.0.0.1 --port 8467
```

Routes:

| Path | Content |
| --- | --- |
| `/` or `/feeds.opml` | OPML 2.0 index of all current feeds |
| `/<slug>` or `/<slug>.xml` | Atom 1.0 feed for a Maildir folder |

Nested Maildir folders use slash-separated slugs, for example
`/lists/notmuch.xml`.
Only `GET` and `HEAD` are allowed. Feeds and the OPML index support
conditional requests (`ETag` and `Last-Modified`).

### HTTP authentication

Set both `auth_user` and `auth_password` to require HTTP Basic authentication
on every route. Usernames cannot contain `:`. Passwords may contain `:`, but
characters reserved in URLs should be percent-encoded when embedded in a URL,
for example in a feed reader:

```text
http://reader:secret@127.0.0.1:8467/feeds.opml
```

Basic authentication is sent in clear text over plain HTTP. Run the service
behind a TLS-terminating reverse proxy when exposing it beyond localhost.

Some dynamic OPML consumers, such as FreshRSS, fetch the OPML with credentials
from its URL but do not propagate those credentials to the feeds listed in the
outlines. Set `opml_embed_credentials = true` to include the configured Basic
credentials in each OPML outline's `xmlUrl`.

## Maildir folder manifests

An optional `feed.toml` in a Maildir folder customizes that folder's feed.
The file sits beside its `new/` and `cur/` directories and must have a
`[feed]` table:

```toml
[feed]
limit = 20
categories = ["mailing-lists", "notmuch"]
content = ["text/html", "text/plain"]
entry_link_pattern = "https://example\\.com/newsletter/[^\\s\"]+"
links = [
  "https://example.com/docs",
  { href = "https://example.com/archive", rel = "related", title = "Archive" },
]
```

Supported keys:

| Key | Description |
| --- | --- |
| `limit` | Positive entry limit for this feed |
| `categories` or `category` | One string or a list of feed categories |
| `links` or `link` | URLs or `{ href, rel, title }` tables for feed links; an `alternate` link replaces the default `base_url` alternate |
| `content` | Body preference order override: `"text/plain"` and/or `"text/html"` |
| `entry_link_pattern` | Shorthand regex for an `alternate` entry link |
| `entry_link_patterns` | Table mapping link relations (`alternate`, `related`, `self`, `enclosure`, `via`) to a regex or list of regexes |
| `entry_link_header` | Shorthand message header name for an `alternate` entry link |
| `entry_link_headers` | Table mapping link relations (`alternate`, `related`, `self`, `enclosure`, `via`) to message header names |
| `icon` / `logo` | Base64-encoded PNG data |

Every feed has one primary `<link rel="alternate">`, which defaults to
`base_url`.

- A manifest link with `rel = "alternate"` (the default for bare URL strings
  under `link`/`links`) replaces that default. Non-alternate manifest links
  leave it in place.
- A `List-Url` link harvested from a message header normally uses
  `rel="alternate"`. When a manifest supplies an `alternate`, the `List-Url`
  link is emitted as `rel="related"` instead. This keeps a single alternate
  link while preserving `List-Url` in feed state.
- Other harvested `List-*` headers (`List-Archive`, `List-Help`, `List-Post`,
  `List-Subscribe`, `List-Owner`) use `rel="related"`.

If a Maildir folder contains `icon.png` or `logo.png`, it is embedded
automatically as a base64 `data:image/png;base64,...` URI in the feed's
`<icon>` or `<logo>` element, unless the manifest provides an explicit value.

A manifest's `content` key overrides the global `content` setting for that
Maildir folder. The `content` preference applies when messages are extracted,
so changing it (globally or per Maildir folder) affects newly extracted
entries; entries already in the feed keep their recorded body.

Manifest changes re-render the feed on the next sync.

Invalid manifests fail `sync` with a configuration error rather than being
ignored.

Entry link pattern keys extract per-entry `<link rel="..." href="...">`
elements (useful for feed readers that fetch full text or traverse links). For
HTML bodies each regex is applied to each anchor's `href` value; for plain-text
bodies it is applied to the body text. Regexes should match the URL itself, not
an `href="..."` wrapper. A whole match is used only when it is an absolute
`http`/`https` URL.

`entry_link_pattern` is shorthand for a single `alternate` pattern and must
not be combined with `entry_link_patterns.alternate`. The structured form
accepts a regex string or a non-empty list of regex strings per relation:

```toml
[feed.entry_link_patterns]
alternate = ["https://example\\.com/newsletter/[^\\s\"]+"]
related = "https://example\\.com/discussion/[^\\s\"]+"
self = "https://example\\.com/entry/[^\\s\"]+"
enclosure = "https://cdn\\.example\\.com/.*\\.mp3"
via = "https://lists\\.example\\.com/archive/[^\\s\"]+"
```

Relations are emitted in the order `alternate`, `related`, `self`,
`enclosure`, `via`, with pattern order preserved. `alternate` and `self` use
the first matching pattern and emit at most one link; `related`, `enclosure`,
and `via` emit one link per matching pattern, suppressing duplicate hrefs for
the same relation. If no URL matches, that link is simply omitted. Because
patterns run at render time, editing them rewrites the feed without rebuilding
state.

Entry link headers harvest per-entry links from message headers:

```toml
[feed.entry_link_headers]
alternate = "X-Newsletter"
related = "X-Discussion"
```

`entry_link_header` is shorthand for `entry_link_headers.alternate` and must
not be combined with `entry_link_headers.alternate`. Header names are matched
case-insensitively. A header may supply multiple `http`/`https` URLs
(angle-bracketed or bare); missing, empty, and non-HTTP values are ignored.
Header-sourced links are emitted with `title` set to the header name; links
from body patterns have no `title`. The same single-vs-repeatable relation
rules apply as for patterns.

For each relation, header links take precedence; body patterns are used only
when the header supplies no link for that relation. Header harvesting runs
when messages are extracted, like `content`: changing header rules affects
newly extracted entries, while entries already recorded in feed state keep
their harvested links until the state is rebuilt.

## Feed behavior

- Feeds are Atom 1.0; the OPML index is OPML 2.0.
- Entries are ordered newest first.
- History is append-only: a message deleted from the mailbox stays in its feed
  until the feed limit evicts it.
- Duplicate entry IDs are ignored.
- Message bodies are emitted as `<content type="text">` or
  `<content type="html">`.
- Entry categories are extracted from `Keywords` headers as comma-separated
  phrases (quoted commas and escapes are respected, duplicates removed) and
  emitted as entry-level `<category term="..."/>` elements.
- Entry language is emitted as `<content xml:lang="...">`. When the selected
  body is HTML, a valid `<html lang>` (or `xml:lang`) attribute wins; otherwise
  the first valid tag in `Content-Language` headers is used.
- List headers (`List-Url` plus RFC 2369 `List-Archive`, `List-Help`,
  `List-Post`, `List-Subscribe`, `List-Owner`) are harvested into feed-level
  `<link>` elements titled with the header name. Multiple `http`/`https` URLs
  in a header are preserved; other schemes and `List-Post: NO` are ignored.
  Each header independently takes its value from the newest message that
  supplies it, falling back to the previous feed state if newer messages omit
  it. Recipient-specific `List-Unsubscribe` headers are never harvested.
- Categories and language are captured when messages are extracted; changing
  `content` preference or header-derived values affects newly extracted
  entries until feed state is rebuilt.
- Rendered state lives at
  `output_path/feeds/<slug>/<YYYYMMDDTHHMMSSZ>.xml`.

## Development

```sh
uv sync
uv run pytest
ruff check src tests
```

## AI assistance disclosure

Portions of this project were developed with the assistance of large language
models, including Qwen3.8 27B and DeepSeek v4.1 Flash.
