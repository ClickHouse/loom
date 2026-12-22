"""The app's config file, refused at load on any static error.

A refusal names its code and the dotted path of the key, never a value from the file:
a credential path pasted into the wrong key must not reach a log. Files the config names
must exist, and are read at use, so a rotated secret is picked up.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any, Literal, cast, get_args

import yaml
from loom.errors import LoomError
from loom.transport import check_header_value, checked_base_url
from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    FilePath,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from loom_chat_app import adapters

ConfigCode = Literal[
    "unreadable",
    "not_a_mapping",
    "duplicate_key",
    "unknown_key",
    "missing_key",
    "out_of_bounds",
    "invalid_value",
    "unknown_adapter",
    "help_pointer_form",
]

DEFAULT_PATH = Path("/etc/loom-chat-app/config.yaml")

# pydantic's error types, by the code a refusal names; any other type is invalid_value.
_CODES: dict[str, ConfigCode] = {
    "extra_forbidden": "unknown_key",
    "missing": "missing_key",
    "greater_than_equal": "out_of_bounds",
    "less_than_equal": "out_of_bounds",
    "too_short": "out_of_bounds",
    "too_long": "out_of_bounds",
    "string_too_short": "out_of_bounds",
    "string_too_long": "out_of_bounds",
}


class ConfigError(Exception):
    def __init__(self, code: ConfigCode, path: str, detail: str) -> None:
        super().__init__(f"config refused: {code} at {path or 'the top level'}: {detail}")
        self.code = code
        self.path = path


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _sendable_namespace(value: str) -> str:
    # The SDK's own rule for a header value, as a namespace is sent: one the SDK refuses
    # to send is a static error here, not a failure of every turn.
    try:
        check_header_value("config", value, "namespace")
    except LoomError:
        raise PydanticCustomError(
            "invalid_value", "must be printable ASCII text with no space at either end"
        ) from None
    return value


_Namespace = Annotated[str, AfterValidator(_sendable_namespace)]


class LoomConfig(_Strict):
    url: AnyHttpUrl
    org: str = Field(min_length=1, max_length=128)
    namespace: _Namespace = Field(min_length=1, max_length=256)  # the home namespace
    namespaces: list[_Namespace] = Field(default_factory=list, max_length=100)
    consumer: str = Field(default="loom-chat-app", pattern=r"^[a-z0-9._-]{1,64}$")
    # The app's own credential: a bot's client_id with its key_file, or a bearer in
    # token_file that another process keeps renewed.
    client_id: str = ""
    key_file: FilePath | None = None
    token_file: FilePath | None = None

    @field_validator("url")
    @classmethod
    def _sendable(cls, url: AnyHttpUrl) -> AnyHttpUrl:
        # The SDK's own rule, on the address the client hands it: one the SDK sends
        # nothing to is a static error here, not a failure of every turn.
        try:
            checked_base_url(str(url))
        except LoomError:
            raise PydanticCustomError(
                "invalid_value",
                "must be an address without user:password@; an @ in its path is written %40",
            ) from None
        return url

    @model_validator(mode="after")
    def _one_credential(self) -> LoomConfig:
        keyed = bool(self.client_id) or self.key_file is not None
        if self.token_file is None and not keyed:
            raise PydanticCustomError(
                "missing_key",
                "name client_id with key_file, or token_file",
                {"config_key": "client_id"},
            )
        if self.token_file is not None and keyed:
            raise PydanticCustomError(
                "invalid_value",
                "name client_id with key_file, or token_file, not both",
                {"config_key": "token_file"},
            )
        if self.token_file is None and not (self.client_id and self.key_file):
            missing = "key_file" if self.client_id else "client_id"
            raise PydanticCustomError(
                "invalid_value", "client_id and key_file go together", {"config_key": missing}
            )
        return self


class PlatformConfig(_Strict):
    adapter: str = Field(min_length=1, max_length=64)
    # The adapter's credential files by name; a package adapter names the ones it needs
    # (its REQUIRED_CREDENTIALS).
    credential_files: dict[str, FilePath] = Field(default_factory=dict)


class StoreConfig(_Strict):
    dsn_file: FilePath | None = None  # absent: the embedded store, exactly one replica
    embedded_file: Path = Path("/var/lib/chat-app/turns.db")
    retention_days: int = Field(default=7, ge=1, le=90)
    lease_ttl_s: int = Field(default=30, ge=3, le=300)
    max_attempts: int = Field(default=5, ge=1, le=20)
    shutdown_grace_s: int = Field(default=60, ge=1, le=600)


class LimitsConfig(_Strict):
    # Turns one replica runs at once, in each of the two passes.
    inflight_per_replica: int = Field(default=8, ge=1, le=256)


class UiConfig(_Strict):
    # Where a person gets help: a channel, a link or a team, such as #help. A note the
    # person cannot act on alone ends with "For help: <pointer>.", so it is one place on
    # one line, with no end mark of its own.
    help_pointer: str = Field(default="", max_length=200)

    @field_validator("help_pointer")
    @classmethod
    def _one_place(cls, pointer: str) -> str:
        if "".join(pointer.splitlines()) != pointer or pointer.endswith((".", "?", "!")):
            raise PydanticCustomError(
                "help_pointer_form", "name one place, on one line, with no end mark"
            )
        return pointer


class ChatAppConfig(_Strict):
    loom: LoomConfig
    platform: PlatformConfig
    store: StoreConfig = StoreConfig()
    limits: LimitsConfig = LimitsConfig()
    ui: UiConfig = UiConfig()


def _repeated(node: yaml.Node, path: tuple[str, ...]) -> str | None:
    """The dotted path of the first key a mapping holds twice, else None."""
    if isinstance(node, yaml.MappingNode):
        seen: set[str] = set()
        for key, value in node.value:
            name = str(key.value)
            if name in seen:
                return ".".join((*path, name))
            seen.add(name)
            if (found := _repeated(value, (*path, name))) is not None:
                return found
    elif isinstance(node, yaml.SequenceNode):
        for i, item in enumerate(node.value):
            if (found := _repeated(item, (*path, str(i)))) is not None:
                return found
    return None


class _Loader(yaml.SafeLoader):
    """YAML's safe loader, refusing a key repeated in one mapping."""

    def construct_document(self, node: yaml.Node) -> Any:
        if (path := _repeated(node, ())) is not None:
            raise ConfigError("duplicate_key", path, "the key appears twice")
        return super().construct_document(node)


def path_from(given: str | None) -> Path:
    """`--config`, else LOOM_CHAT_APP_CONFIG, else the default path."""
    return Path(given or os.environ.get("LOOM_CHAT_APP_CONFIG") or DEFAULT_PATH)


def _refusal(error: ValidationError) -> ConfigError:
    first = error.errors(include_input=False)[0]
    kind = first["type"]
    # The credential check names its own code as the error type.
    own = cast(ConfigCode, kind) if kind in get_args(ConfigCode) else "invalid_value"
    code = _CODES.get(kind, own)
    loc = [str(part) for part in first["loc"]]
    if key := (first.get("ctx") or {}).get("config_key"):
        loc.append(str(key))
    return ConfigError(code, ".".join(loc), first["msg"])


def load(path: Path) -> ChatAppConfig:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError("unreadable", "", f"the file cannot be read ({type(e).__name__})") from e
    try:
        data = yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as e:
        # The parser's message quotes the line; only its position is kept.
        mark = getattr(e, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise ConfigError("unreadable", "", f"not valid YAML{where}") from None
    if not isinstance(data, dict):
        raise ConfigError("not_a_mapping", "", "the file must hold a mapping of keys")
    try:
        cfg = ChatAppConfig.model_validate(data)
    except ValidationError as e:
        raise _refusal(e) from None
    if cfg.platform.adapter not in adapters.names():
        raise ConfigError("unknown_adapter", "platform.adapter", "no adapter has this name")
    for name in adapters.required_credentials(cfg.platform.adapter):
        if name not in cfg.platform.credential_files:
            key = f"platform.credential_files.{name}"
            raise ConfigError("missing_key", key, "the adapter needs this credential file")
    return cfg
