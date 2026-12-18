"""Configuration loading.

Values come from a TOML file, overridable per-key via EMAIL_SYNDICATOR_*
environment variables (env always wins). The TOML path is given by the
--config CLI flag or $EMAIL_SYNDICATOR_CONFIG; there is no implicit search
so behavior is predictable.
"""

import dataclasses
import os
import tomllib
import warnings
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Self, TypedDict, cast
from urllib.parse import urlsplit

from .models import MIMEType
from .util import abs_path

ENV_PREFIX = "EMAIL_SYNDICATOR_"


class TomlData(TypedDict, total=False):
    engine: str
    base_url: str
    output_path: str
    entry_limit: int
    maildir_root: str
    notmuch_database: str
    ignore: list[str]
    auth_user: str
    auth_password: str
    opml_embed_credentials: bool
    content: str | list[str]


class EnvData(TypedDict, total=False):
    engine: str
    base_url: str
    output_path: str
    entry_limit: str
    maildir_root: str
    notmuch_database: str
    ignore: str
    auth_user: str
    auth_password: str
    opml_embed_credentials: str
    content: str


class ConfigError(Exception):
    """Raised when configuration is missing or invalid."""


@dataclass(frozen=True)
class Config:
    engine: Literal["maildir", "notmuch"]
    base_url: str
    output_path: Path
    entry_limit: int = 50
    maildir_root: Path | None = None
    notmuch_database: Path | None = None
    ignore: tuple[str, ...] = field(default_factory=tuple)
    content: tuple[MIMEType, ...] = tuple(MIMEType)
    # Optional HTTP Basic credentials; set together to require auth on serve.
    auth_user: str | None = None
    auth_password: str | None = field(default=None, repr=False)
    # Opt-in for clients like FreshRSS dynamic OPML that cannot inherit Basic
    # credentials from the OPML request URL into the outline feed URLs.
    opml_embed_credentials: bool = False
    validate: dataclasses.InitVar[bool] = True

    @property
    def basic_auth(self) -> tuple[str, str] | None:
        if self.auth_user is None:
            return None
        assert self.auth_password is not None
        return self.auth_user, self.auth_password

    def __post_init__(self, validate: bool):
        if validate:
            for f in dataclasses.fields(self):
                validator = getattr(self, f"validate_{f.name}", None)
                if validator and callable(validator):
                    validator(getattr(self, f.name))
            if (self.auth_user is None) != (self.auth_password is None):
                raise ConfigError("auth_user and auth_password must be set together.")
            if self.opml_embed_credentials and self.basic_auth is None:
                raise ConfigError(
                    "opml_embed_credentials requires auth_user and auth_password."
                )

    def validate_engine(self, value: str):
        if value not in ("maildir", "notmuch"):
            raise ConfigError(
                f"engine must be 'maildir' or 'notmuch', not {value!r}."
            )

    def validate_base_url(self, value: str):
        scheme, netloc, *_ = urlsplit(value)
        if not scheme or not netloc:
            raise ConfigError(
                f"base_url must be an absolute URL with a host, not {value!r}."
            )

    def validate_entry_limit(self, value: int):
        if isinstance(value, bool) or value < 1:
            raise ConfigError("entry_limit must be a positive integer.")

    def validate_maildir_root(self, value: Path | None):
        if value is None:
            if self.engine == "maildir":
                raise ConfigError(
                    "maildir_root must be present when using the maildir engine."
                )
        else:
            _existing_dir(value, "maildir_root")

    def validate_notmuch_database(self, value: Path | None):
        if value is None:
            if self.engine == "notmuch":
                raise ConfigError(
                    "notmuch_database must be present when using the notmuch engine."
                )
        else:
            _existing_dir(value, "notmuch_database")

    def validate_ignore(self, value: tuple[str, ...]):
        if not all(isinstance(p, str) for p in value):
            raise ConfigError("All ignore items must be strings.")

    def validate_auth_user(self, value: str | None):
        if value is None:
            return
        if not isinstance(value, str) or not value:
            raise ConfigError("auth_user must be a non-empty string.")
        if ":" in value:
            raise ConfigError("auth_user must not contain ':'.")

    def validate_auth_password(self, value: str | None):
        if value is None:
            return
        if not isinstance(value, str) or not value:
            raise ConfigError("auth_password must be a non-empty string.")

    def validate_opml_embed_credentials(self, value: bool):
        if not isinstance(value, bool):
            raise ConfigError("opml_embed_credentials must be a boolean.")

    def validate_content(self, value: tuple[MIMEType, ...]):
        if not value or not all(isinstance(t, MIMEType) for t in value):
            raise ConfigError(
                "content must be 'text/plain' and/or 'text/html'."
            )

    def normalize(self) -> Self:
        return dataclasses.replace(
            self,
            # Keep any subpath (reverse-proxy deployments publish under one);
            # strip the trailing slash we do not want in composed URLs.
            base_url=self.base_url.rstrip("/"),
            output_path=abs_path(self.output_path),
            maildir_root=(None if self.maildir_root is None
                          else abs_path(self.maildir_root, strict=True)),
            notmuch_database=(None if self.notmuch_database is None
                              else abs_path(self.notmuch_database, strict=True)),
            ignore=tuple(filter(None, self.ignore)),
            validate=False,
        )

    @classmethod
    def load(cls, toml_path: str | Path | None = None) -> Config:
        toml_path = _resolve_toml_path(toml_path)
        toml = tomllib.loads(toml_path.read_text()) if toml_path else {}
        unknown = set(toml) - {f.name for f in dataclasses.fields(cls)}
        if unknown:
            # Tolerate newer configs on older binaries, but say what was dropped;
            # a typo'd key would otherwise silently lose its setting.
            warnings.warn(
                f"Ignoring unknown configuration keys: {', '.join(sorted(unknown))}",
                stacklevel=2,
            )

        toml_data: TomlData = {}
        env_data: EnvData = {}

        for f in dataclasses.fields(cls):
            if f.name in toml:
                toml_data[f.name] = toml[f.name]
            env_name = ENV_PREFIX + f.name.upper()
            if env_name not in os.environ:
                continue
            env_data[f.name] = os.environ[env_name]

        if "ignore" in env_data and (env_ignore := list(
            filter(None, (part.strip() for part in env_data.pop("ignore").split(",")))
        )):
            toml_ignore = toml_data.setdefault("ignore", [])
            if isinstance(toml_ignore, list):
                toml_data["ignore"] = [*toml_ignore, *env_ignore]

        toml_data.update(cast(TomlData, env_data))

        converted = {k: _data_conversion.get(k, lambda x: x)(v) for k, v in toml_data.items()}
        try:
            config = Config(**converted)
        except TypeError as e:
            if missing := [
                f.name
                for f in dataclasses.fields(cls)
                if f.default is dataclasses.MISSING
                and f.default_factory is dataclasses.MISSING
                and f.name not in converted
            ]:
                raise ConfigError(
                    f"missing required configuration keys: {', '.join(missing)}"
                ) from e
            raise

        return config.normalize()


def _resolve_toml_path(explicit: str | Path | None) -> Path | None:
    implicit_env = ENV_PREFIX + "CONFIG"
    implicit = os.environ.get(implicit_env)
    candidates = (p for p in (explicit, implicit) if p)
    try:
        path = Path(next(candidates)).expanduser()
    except StopIteration:
        raise ConfigError(
            f"no configuration file given. Pass --config PATH or set ${implicit_env}"
        )
    if not path.is_file():
        raise ConfigError(f"configuration file not found: {path}")
    return path


def _existing_dir(value: Path, field: str) -> None:
    # abs_path resolves files fine, so is_dir() is a separate check: the
    # error text promises "existing directory", not just an existing path.
    try:
        path = abs_path(value, strict=True)
    except OSError as e:
        raise ConfigError(f"{field}: {value} is not an existing directory.") from e
    if not path.is_dir():
        raise ConfigError(f"{field}: {value} is not an existing directory.")


def _convert_entry_limit(value: object) -> int:
    # bool is an int subclass: entry_limit = true is a typo, not 1.
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ConfigError(f"entry_limit must be an integer, not {value!r}.")
    try:
        return int(value)
    except ValueError as e:
        raise ConfigError(f"entry_limit must be an integer, not {value!r}.") from e


def _convert_ignore(value: object) -> tuple[str, ...]:
    if isinstance(value, str) or not (
        isinstance(value, Iterable) and all(isinstance(p, str) for p in value)
    ):
        raise ConfigError(f"ignore must be a list of strings, not {value!r}.")
    return tuple(value)


def _convert_opml_embed_credentials(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "false"):
            return normalized == "true"
    raise ConfigError(
        f"opml_embed_credentials must be a boolean, not {value!r}."
    )


def _convert_content(value: object) -> tuple[MIMEType, ...]:
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",") if part.strip()]
    try:
        return MIMEType.parse_preference(value)
    except (TypeError, ValueError) as e:
        raise ConfigError(str(e)) from None


_data_conversion = {
    "output_path": Path,
    "maildir_root": Path,
    "notmuch_database": Path,
    "entry_limit": _convert_entry_limit,
    "ignore": _convert_ignore,
    "opml_embed_credentials": _convert_opml_embed_credentials,
    "content": _convert_content,
}


load_config = Config.load
