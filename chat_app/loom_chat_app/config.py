"""The app's config file, refused at load on any static error.

A refusal names its code and the dotted path of the key, never a value from the file:
a credential path pasted into the wrong key must not reach a log. Files the config names
must exist, and are read at use, so a rotated secret is picked up.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Final, Literal, cast, get_args
from urllib.parse import SplitResult, urlsplit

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
    PrivateAttr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from loom_chat_app import adapters, inventory
from loom_chat_app.adapters.base import PROMPTS_MAX, Prompt
from loom_chat_app.limits import MAX_HISTORY
from loom_chat_app.renderer import ir
from loom_chat_app.renderer.split import Limits, message_chars, size, table_fits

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
    "email_domains_empty",
    "canary_is_person",
    "unmapped_service_refused",
    "delegation_needs_key",
    "delegation_return_url_required",
    "delegation_state_key_required",
    "delegation_needs_sources_command",
    "audience_names_person",
    "audience_map_not_group",
    "audience_map_duplicate",
    "owner_contact_required",
    "personal_namespace",
    "marks_not_distinct",
    "history_messages_over_cap",
    "command_word_space",
    "command_word_duplicate",
    "home_markdown_unreadable",
    "home_markdown_too_long",
]

DEFAULT_PATH = Path("/etc/loom-chat-app/config.yaml")
# A bot's token lives an hour, or less under the bot's own maximum, and the SDK's login
# renews a token halfway through its life at the latest.
BOT_TOKEN_S: Final = 3600
# Seconds before readiness's least time left (`readiness.token_min_left_s`) that a bot's
# token is renewed. Loom refuses an answer whose token ends sooner than an answer may
# run, so the token is renewed before readiness would call it expiring.
RENEW_AHEAD_S: Final = 60
# In a direct conversation, an edit that adds a mention of the app within this many
# seconds of the message asks it (`ui.edit_window_s`).
EDIT_WINDOW_S: Final = 240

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
    def __init__(self, code: ConfigCode, path: str, detail: str, *, reason: str = "") -> None:
        said = f"{reason}: {detail}" if reason else detail
        super().__init__(f"config refused: {code} at {path or 'the top level'}: {said}")
        self.code = code
        self.path = path
        self.reason = reason  # which check refused, for a code several checks share


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# Loom reads this name as each asker's personal collection.
PERSONAL_ALIAS: Final = "@me"


def _sendable_namespace(value: str) -> str:
    # The SDK's own rule for a header value, as a namespace is sent: one the SDK refuses
    # to send is a static error here, not a failure of every turn.
    try:
        check_header_value("config", value, "namespace")
    except LoomError:
        raise PydanticCustomError(
            "invalid_value", "must be printable ASCII text with no space at either end"
        ) from None
    if value == PERSONAL_ALIAS:
        # Loom echoes the collection's own name as read, outside the answer set the app
        # checks, so no answer that read it would ever be posted.
        raise PydanticCustomError(
            "personal_namespace", "name a namespace; @me is each asker's personal collection"
        )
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
    # The private directory the app keeps its session protection state in, which every
    # answer request declares: the chart's own emptyDir for it under /run/chat-app.
    session_protection_dir: Path = Path("/run/chat-app/session-protection/v1")

    @field_validator("session_protection_dir")
    @classmethod
    def _absolute(cls, path: Path) -> Path:
        if not path.is_absolute():
            raise PydanticCustomError("invalid_value", "name an absolute directory")
        return path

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

    @property
    def answer_set(self) -> tuple[str, ...]:
        """The namespaces an answer reads: the home one, then `namespaces`, each once."""
        return tuple(dict.fromkeys((self.namespace, *self.namespaces)))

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


Domain = Annotated[str, StringConstraints(pattern=r"^\.?[a-z0-9.-]{1,253}$")]
BotId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


def in_domains(domain: str, domains: list[str]) -> bool:
    """Whether `domain` is one of `domains`: equal to an entry, or for an entry that
    starts with a dot, equal to the rest or a subdomain of it."""
    for entry in domains:
        if domain == entry or (
            entry.startswith(".") and (domain == entry[1:] or domain.endswith(entry))
        ):
            return True
    return False


class IdentityConfig(_Strict):
    # Answer a person only once Loom confirms they hold a grant of their own.
    required_grant: bool = True
    # A person with no verified email in `email_domains`: refused, or, under `service`,
    # asked for as the app itself, naming the person in X-Loom-Unmapped-Person.
    unmapped: Literal["refuse", "service"] = "refuse"
    # The email domains whose verified addresses are Loom subjects; ".example.org" also
    # takes its subdomains.
    email_domains: list[Domain] = Field(default_factory=list, max_length=100)
    # The platform bot ids whose posts are asked as the app itself.
    automations: list[BotId] = Field(default_factory=list, max_length=100)
    # The subject readiness asks `/v1/whoami` to act for, to see that Loom trusts the app
    # and how it acts for a person. It must hold no grant, so it is no person the app
    # answers; the reserved `.invalid` domain is no one's.
    canary_subject: str = Field(default="canary@chat-app.invalid", min_length=3, max_length=320)
    # The platform user id of the person the app sends its owner alerts to, in a direct
    # message; empty sends none.
    owner_contact: str = Field(default="", pattern=r"^[A-Za-z0-9._-]{0,64}$")

    @model_validator(mode="after")
    def _some_domain(self) -> IdentityConfig:
        if self.unmapped == "refuse" and not self.email_domains:
            raise PydanticCustomError(
                "email_domains_empty",
                "name the email domains of the people the app answers",
                {"config_key": "email_domains"},
            )
        _, at, domain = self.canary_subject.casefold().rpartition("@")
        if at and in_domains(domain, self.email_domains):
            raise PydanticCustomError(
                "canary_is_person",
                "the canary's domain is one the app answers people from",
                {"config_key": "canary_subject"},
            )
        return self


# An audience as Loom reads it and echoes it back, lower-cased: everyone, public or
# group:<id>. Never user:<person>: Loom reads that as what the asker and that person may
# both read, and every member of the conversation reads the answer.
_PRINCIPAL: Final = re.compile(r"everyone|public|group:[a-z0-9][a-z0-9._@-]{0,127}")
# The `audience.private` value that sends an answer to the asker alone.
ASKER: Final = "asker"


def _principal(value: str) -> str:
    wire = value.strip().lower()
    if wire.startswith("user:"):
        raise PydanticCustomError(
            "audience_names_person",
            "every member of a conversation reads its answer: name everyone, public or a group",
        )
    if not _PRINCIPAL.fullmatch(wire):
        raise PydanticCustomError("invalid_value", "name everyone, public or group:<id>")
    return wire


def _private_principal(value: str) -> str:
    return ASKER if value.strip().lower() == ASKER else _principal(value)


Principal = Annotated[str, AfterValidator(_principal)]


def is_group(principal: str) -> bool:
    return principal.startswith("group:")


class AudienceConfig(_Strict):
    # The audience of an answer in a public conversation.
    workspace: Principal = "everyone"
    # The audience of an answer in a private conversation `map` does not list, or whose
    # members are not all in its group; `asker` sends the answer to the asker alone.
    private: Annotated[str, AfterValidator(_private_principal)] = ASKER
    # Private conversations answered under a group once every member is in it, as
    # conversation id: group:<id>.
    map: dict[str, Principal] = Field(default_factory=dict, max_length=1000)
    # How long a conversation's members, and whether they are all in its group, are kept.
    membership_cache_s: int = Field(default=600, ge=60, le=600)
    # How often one replica counts the workspace's full members outside each group that
    # `workspace` or `private` names, and the platform's directory is read again.
    group_check_s: int = Field(default=3600, ge=600, le=86400)
    # A public conversation's audience while its group misses full members: everyone, or
    # the group kept.
    public_while_incomplete: Literal["everyone", "keep"] = "everyone"

    @model_validator(mode="after")
    def _map_groups(self) -> AudienceConfig:
        for conversation, principal in self.map.items():
            if not is_group(principal):
                raise PydanticCustomError(
                    "audience_map_not_group",
                    "map a conversation to a group:<id>",
                    {"config_key": f"map.{conversation}"},
                )
        return self

    def groups(self) -> tuple[str, ...]:
        """The groups `workspace` and `private` name, whose completeness is checked."""
        return tuple(dict.fromkeys(p for p in (self.workspace, self.private) if is_group(p)))


class PerPersonConfig(_Strict):
    # The questions one person may ask in `window_s`; past them a question is refused.
    questions: int = Field(default=6, ge=1, le=100)
    window_s: int = Field(default=60, ge=10, le=3600)


class ThreadsConfig(_Strict):
    # The newest thread messages a follow-up sends before its question, at most Loom's
    # history bound.
    history_messages: int = Field(default=MAX_HISTORY, ge=1)
    # The human messages a thread of a direct conversation takes; the next one gets the
    # cap note and is not asked.
    dm_message_cap: int = Field(default=50, ge=1, le=500)

    @field_validator("history_messages")
    @classmethod
    def _within_loom_s_bound(cls, count: int) -> int:
        if count > MAX_HISTORY:
            raise PydanticCustomError(
                "history_messages_over_cap",
                "at most {most}, the history Loom takes",
                {"most": MAX_HISTORY},
            )
        return count


class LimitsConfig(_Strict):
    # Answers one replica runs at once; the admission pass of as many turns runs beside.
    inflight_per_replica: int = Field(default=8, ge=1, le=256)
    # Seconds a turn waits for an answer slot before it is refused as busy.
    queue_wait_s: int = Field(default=30, ge=0, le=600)
    per_person: PerPersonConfig = PerPersonConfig()


_MARK = r"^[a-z0-9_+-]{1,100}$"


class MarksConfig(_Strict):
    # The platform marks, such as reaction names, on a question: while it is answered,
    # once it is answered or stopped, once it failed, and when it was refused under
    # `limits.per_person`.
    start: str = Field(default="eyes", pattern=_MARK)
    done: str = Field(default="white_check_mark", pattern=_MARK)
    failed: str = Field(default="x", pattern=_MARK)
    limited: str = Field(default="hourglass", pattern=_MARK)

    @model_validator(mode="after")
    def _distinct(self) -> MarksConfig:
        # An end mark replaces the start mark, and a replay's end mark the failed one
        # before it: with one name for both, removing the replaced mark leaves none.
        seen: set[str] = set()
        for key in ("start", "done", "failed"):
            if (name := getattr(self, key)) in seen:
                raise PydanticCustomError(
                    "marks_not_distinct",
                    "start, done and failed name three different marks",
                    {"config_key": key},
                )
            seen.add(name)
        return self


# The most characters of the Home's welcome text on any platform. At load it must also
# fit one message of the configured platform (`_welcome_fits`).
HOME_MARKDOWN_MAX: Final = 3000


class CommandWords(_Strict):
    # The word a direct message holds alone, after case is folded, to run the command
    # with no model call; "" turns the command off.
    help: str = Field(default="help", max_length=32)
    sources: str = Field(default="sources", max_length=32)
    status: str = Field(default="status", max_length=32)

    @model_validator(mode="after")
    def _one_word_each(self) -> CommandWords:
        seen: set[str] = set()
        for name, word in self.model_dump().items():
            if any(c.isspace() for c in word):
                raise PydanticCustomError(
                    "command_word_space", "a command word is one word", {"config_key": name}
                )
            if word and word.casefold() in seen:
                raise PydanticCustomError(
                    "command_word_duplicate",
                    "two commands take the same word",
                    {"config_key": name},
                )
            seen.add(word.casefold())
        return self


class UiConfig(_Strict):
    # A Markdown file, UTF-8 and at most 3,000 characters, read once at load: the welcome
    # text of the Home, of a new conversation and of the help command.
    home_markdown_file: Path | None = None
    # The prompts a new conversation in the platform's agent view offers, at most four.
    suggested_prompts: list[Prompt] = Field(default_factory=list, max_length=PROMPTS_MAX)
    # The words that run the help, sources and status commands in a direct message.
    commands: CommandWords = CommandWords()
    # Where a person gets help: a channel, a link or a team, such as #help. A note the
    # person cannot act on alone ends with "For help: <pointer>.", so it is one place on
    # one line, with no end mark of its own.
    help_pointer: str = Field(default="", max_length=200)
    marks: MarksConfig = MarksConfig()
    # A Stop button on the progress message, which only the asker may use.
    stop_button: bool = True
    # An answer posted this long after its question starts with the count of the
    # messages posted since.
    late_reply_after_s: int = Field(default=60, ge=10, le=3600)
    edit_window_s: int = Field(default=EDIT_WINDOW_S, ge=10, le=3600)
    # Where Loom's documentation reads, such as https://docs.example.com/loom: a help
    # source links to its page there; empty, a help source shows no link.
    docs_base_url: str = Field(default="", max_length=2048)
    # Loom's dashboard, such as https://loom.example.com: a document source with no link
    # of its own links to its page in the library, and the note of an answer cut to fit
    # links to its run; empty, neither shows a link.
    dashboard_url: str = Field(default="", max_length=2048)
    # A statement the answer ran shows as written, with its document sets as comments;
    # by default it shows as the sentence of what it counted.
    show_statements: bool = False
    # An answer that found nothing names who maintains its sources, read from Loom
    # acting for the asker.
    owner_line: bool = True
    # Each answer ends with how long it took and what it cost.
    cost_footer: bool = False
    _welcome: str = PrivateAttr(default="")  # the file's text; "" for none

    @model_validator(mode="after")
    def _read_welcome(self) -> UiConfig:
        path = self.home_markdown_file
        if path is None:
            return self
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as e:
            raise PydanticCustomError(
                "home_markdown_unreadable",
                "the file cannot be read as UTF-8 ({error})",
                {"config_key": "home_markdown_file", "error": type(e).__name__},
            ) from None
        if len(text) > HOME_MARKDOWN_MAX:
            raise PydanticCustomError(
                "home_markdown_too_long",
                "at most {most} characters",
                {"config_key": "home_markdown_file", "most": HOME_MARKDOWN_MAX},
            )
        self._welcome = text
        return self

    @property
    def welcome_text(self) -> str:
        """The Home's welcome text: the file's Markdown, else the inventory's default."""
        return self._welcome or inventory.text("welcome_default", {})

    @field_validator("help_pointer")
    @classmethod
    def _one_place(cls, pointer: str) -> str:
        if "".join(pointer.splitlines()) != pointer or pointer.endswith((".", "?", "!")):
            raise PydanticCustomError(
                "help_pointer_form", "name one place, on one line, with no end mark"
            )
        return pointer

    @field_validator("docs_base_url", "dashboard_url")
    @classmethod
    def _web_url(cls, url: str) -> str:
        parts = _url_parts(url)
        if url and (
            parts is None
            or parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.query
            or parts.fragment
            or any(c.isspace() for c in url)
        ):
            raise PydanticCustomError(
                "invalid_value",
                "name an http or https URL with no user name, query, fragment or white space",
            )
        return url.rstrip("/")


class ChartsConfig(_Strict):
    # An answer's charts post as images after it; off, each posts as its rows.
    enabled: bool = True


class FeedbackConfig(_Strict):
    # An answer offers thumbs up and down, which record the voter's label in Loom; its
    # Delete button stays either way.
    enabled: bool = True


class ReadinessConfig(_Strict):
    # Seconds between two readiness passes; a pass older than two of them is stale.
    check_interval_s: int = Field(default=60, ge=10, le=600)
    # Days before a token file's token ends that a warning is logged, once a day.
    token_warn_days: int = Field(default=14, ge=1, le=90)
    # The least time the app's token may have left: Loom refuses an answer whose token
    # ends before the answer could, so a shorter one answers no question. With a bot key,
    # at most what renewing halfway through the bot's hour keeps (`ChatAppConfig`).
    token_min_left_s: int = Field(default=900, ge=360, le=3900)
    # Written after each pass, for the probes to read.
    status_file: Path = Path("/run/chat-app/ready.json")


def _url_parts(url: str) -> SplitResult | None:
    """The parts of `url`, or None where `urlsplit` refuses it: its error quotes the URL,
    and a refusal never holds a value."""
    try:
        return urlsplit(url)
    except ValueError:
        return None


class TelemetryConfig(_Strict):
    # An OTLP/HTTP collector's base URL, such as http://collector:4318; empty exports
    # nothing. The metrics go to its /v1/metrics.
    otlp_endpoint: str = Field(default="", max_length=2048)
    # The Prometheus job of the exported series is loom/<service_name>.
    service_name: str = Field(default="loom-chat-app", pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    export_interval_s: int = Field(default=60, ge=10, le=300)

    @field_validator("otlp_endpoint")
    @classmethod
    def _http_url(cls, endpoint: str) -> str:
        parts = _url_parts(endpoint)
        if endpoint and (
            parts is None or parts.scheme not in ("http", "https") or not parts.netloc
        ):
            raise PydanticCustomError("invalid_value", "name an http or https URL, or nothing")
        return endpoint.rstrip("/")


class CallbackConfig(_Strict):
    # The port the consent callback listens on, apart from anything else.
    port: int = Field(default=8080, ge=1024, le=65535)
    # Its path, the path of `delegation.return_url`; the config refuses any other.
    path: str = Field(default="/delegation/callback", pattern=r"^/[A-Za-z0-9/_-]{1,100}$")


class DelegationConfig(_Strict):
    # Serve the consent callback and keep the grants people give the app's bot.
    enabled: bool = False
    # One of the bot's registered redirect URIs (loom bot create --redirect-uri), under
    # Loom's rule for one, sent exactly as written: Loom compares the two as text.
    return_url: str | None = Field(default=None, max_length=512)
    # The key that signs a consent link's state, read at use: 32 bytes or more.
    state_key_file: FilePath | None = None
    # How often a private line of one kind may go to one person, in days.
    prompt_interval_days: int = Field(default=7, ge=1, le=90)
    callback: CallbackConfig = CallbackConfig()

    @field_validator("return_url")
    @classmethod
    def _redirect_uri(cls, url: str | None) -> str | None:
        if url is None:
            return url
        parts = _url_parts(url)
        if (
            parts is None
            or parts.scheme != "https"
            or not parts.hostname
            or parts.fragment
            or parts.username is not None
            or any(c.isspace() for c in url)
        ):
            raise PydanticCustomError(
                "invalid_value", "name an https URL with no fragment, user name or white space"
            )
        return url


class ChatAppConfig(_Strict):
    loom: LoomConfig
    platform: PlatformConfig
    identity: IdentityConfig
    store: StoreConfig = StoreConfig()
    limits: LimitsConfig = LimitsConfig()
    threads: ThreadsConfig = ThreadsConfig()
    ui: UiConfig = UiConfig()
    charts: ChartsConfig = ChartsConfig()
    feedback: FeedbackConfig = FeedbackConfig()
    readiness: ReadinessConfig = ReadinessConfig()
    telemetry: TelemetryConfig = TelemetryConfig()
    delegation: DelegationConfig = DelegationConfig()
    audience: AudienceConfig = AudienceConfig()

    @model_validator(mode="after")
    def _owner_for_groups(self) -> ChatAppConfig:
        # A group's completeness and a public map entry are told to the owner alone.
        if (self.audience.groups() or self.audience.map) and not self.identity.owner_contact:
            raise PydanticCustomError(
                "owner_contact_required",
                "an audience names a group: name the owner the app alerts",
                {"config_key": "identity.owner_contact"},
            )
        return self

    @model_validator(mode="after")
    def _renewed_in_time(self) -> ChatAppConfig:
        # A bot's token is renewed at its halfway point at the latest: a least time left
        # past that would hold the app not ready for part of each token's life.
        most = BOT_TOKEN_S // 2 - RENEW_AHEAD_S
        if self.loom.key_file is not None and self.readiness.token_min_left_s > most:
            raise PydanticCustomError(
                "out_of_bounds",
                "at most {most} with a bot key, whose hour-long token is renewed halfway",
                {"config_key": "readiness.token_min_left_s", "most": most},
            )
        return self

    @model_validator(mode="after")
    def _delegation_complete(self) -> ChatAppConfig:
        delegation = self.delegation
        if not delegation.enabled:
            return self
        # A code is redeemed, and a grant exchanged, with a proof of the bot's key.
        if self.loom.key_file is None:
            raise PydanticCustomError(
                "delegation_needs_key",
                "consented delegation needs the bot's key: name client_id with key_file",
                {"config_key": "delegation.enabled"},
            )
        if delegation.return_url is None:
            raise PydanticCustomError(
                "delegation_return_url_required",
                "name the bot's redirect URI that reaches the callback",
                {"config_key": "delegation.return_url"},
            )
        if delegation.state_key_file is None:
            raise PydanticCustomError(
                "delegation_state_key_required",
                "name the file holding the key that signs a consent link's state",
                {"config_key": "delegation.state_key_file"},
            )
        # The sources command is the one way to a fresh consent link within the consent
        # line's interval, and the line and the expired callback page name it.
        if not self.ui.commands.sources:
            raise PydanticCustomError(
                "delegation_needs_sources_command",
                "consented delegation needs the sources command: name its word",
                {"config_key": "ui.commands.sources"},
            )
        # Loom sends the person back to the return URL, and the callback and the chart's
        # Ingress answer on the callback path alone.
        if urlsplit(delegation.return_url).path != delegation.callback.path:
            raise PydanticCustomError(
                "invalid_value",
                "name the path of delegation.return_url",
                {"config_key": "delegation.callback.path"},
            )
        return self


def _repeated(node: yaml.Node, path: tuple[str, ...]) -> tuple[str, ...] | None:
    """The path of the first key a mapping holds twice, else None."""
    if isinstance(node, yaml.MappingNode):
        seen: set[str] = set()
        for key, value in node.value:
            name = str(key.value)
            if name in seen:
                return (*path, name)
            seen.add(name)
            if (found := _repeated(value, (*path, name))) is not None:
                return found
    elif isinstance(node, yaml.SequenceNode):
        for i, item in enumerate(node.value):
            if (found := _repeated(item, (*path, str(i)))) is not None:
                return found
    return None


class _Loader(yaml.SafeLoader):
    """YAML's safe loader, refusing a key repeated in one mapping: plain PyYAML keeps the
    last one, so a conversation `audience.map` lists twice would take one group silently."""

    def construct_document(self, node: yaml.Node) -> Any:
        if (path := _repeated(node, ())) is not None:
            code: ConfigCode = (
                "audience_map_duplicate" if path[:2] == ("audience", "map") else "duplicate_key"
            )
            raise ConfigError(code, ".".join(path), "the key appears twice")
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
    from loom_chat_app.commands import help_vars  # it builds on this module

    reply = inventory.document("command_help", help_vars(cfg)).nodes
    _welcome_fits(reply, adapters.limits(cfg.platform.adapter))
    return cfg


def _welcome_fits(reply: Sequence[ir.Block], limits: Limits) -> None:
    """Refuse a welcome text one message cannot hold: the help command posts it as
    `reply`, with its line of commands after it, and nothing splits it. So each block
    keeps to the platform's characters a block and the blocks, with the blank line after
    each that packing counts (`message_chars`), to its characters a message, and a
    message shows one table, within the bounds an answer's table keeps when the platform
    shows tables."""
    tables = [b for b in reply if isinstance(b, ir.Table)]
    if len(reply) > limits.blocks_per_message or len(tables) > 1:
        most = limits.blocks_per_message - 1
        detail = f"at most {most} blocks and one table, which one message holds"
        raise ConfigError("home_markdown_too_long", "ui.home_markdown_file", detail)
    # A table the platform shows as a table is no block of text.
    texts = [b for b in reply if not (limits.tables_per_message and isinstance(b, ir.Table))]
    longest = max(map(size, texts), default=0)
    if longest > limits.chars_per_block or message_chars(reply) > limits.chars_per_message:
        detail = (
            f"at most {limits.chars_per_block} characters a block and "
            f"{limits.chars_per_message} in all with the line of commands, which one "
            "message holds"
        )
        raise ConfigError("home_markdown_too_long", "ui.home_markdown_file", detail)
    if limits.tables_per_message and tables and not table_fits(tables[0], limits):
        detail = (
            f"a table of at most {limits.table_rows} rows and {limits.table_cols} columns, "
            "which one message shows"
        )
        raise ConfigError("home_markdown_too_long", "ui.home_markdown_file", detail)


def unmapped_service_problem(
    cfg: ChatAppConfig, capabilities: Mapping[str, Any], who: Mapping[str, Any]
) -> tuple[str, str] | None:
    """Why Loom's answers say the app cannot serve `identity.unmapped: service` safely,
    as (reason, config key); None when it can, or under `refuse`.

    Under `service` the app answers a person Loom cannot name as the app itself. That is
    refused while Loom must record each read with its person (`audit_reads_required`
    other than `off`, or absent), and while a namespace answers read is open neither to
    everyone nor to the public, or is missing from `/v1/whoami`'s `ceiling_access`: its
    reads would reach a person no grant admits. A whoami without `ceiling_access`, which
    Loom sends only to a trusted caller, refuses as well. The key named is the one that
    holds a namespace not open, never the namespace."""
    if cfg.identity.unmapped != "service":
        return None
    if capabilities.get("audit_reads_required") != "off":
        return "audit_reads_required", "identity.unmapped"
    reported = who.get("ceiling_access")
    if not isinstance(reported, list):
        return "not_trusted_caller", "identity.unmapped"
    open_ = {
        entry.get("namespace")
        for entry in reported
        if isinstance(entry, Mapping) and entry.get("open") is True
    }
    if cfg.loom.namespace not in open_:
        return "restricted_namespace", "loom.namespace"
    if not open_.issuperset(cfg.loom.namespaces):
        return "restricted_namespace", "loom.namespaces"
    return None
