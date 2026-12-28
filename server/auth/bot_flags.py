"""A registered bot's flags: what narrows the bot below its grants.

The narrowing flags (`BotFlags.narrowing`) are copied into the bot's tokens at mint as
the `bot_flags` claim, and only when one is set, so an unflagged bot's token carries no
new claim. The row-only attributes (`delegation`, `public_client`, `client_id_url`,
`redirect_uris`, `reads_as`, `audience_groups`) never enter a token: a build that does
not know a key or value of the `bot_flags` claim refuses the token, so each is read from
the bot's row (`for_subject`).

Three flags of the run record travel in the token too (`RUN_FLAGS`), and narrow nothing:
`companion_writer`, the bot that writes what a read-only bot reads, which makes the
read-only bot's reads recorded, `declares_derivation`, which says the bot declares what
each write derives from, and `isolates_contexts`, which says the bot's host keeps the
people and audiences it reads for apart, so a write is attributed to the per-item reads of
its own context alone.

This build enforces `read_only`, `grants_only`, `acting_for` and `require_audience`
(`ENFORCED`). A read-only bot's token is read with every role at viewer, whichever build
minted it (`server.auth.jwt.verify_token`). A grants-only bot grants and revokes for
persons up to its maximum role (`check_grant_change`), its content read is answered as a
missing namespace but for the person erasure's preview and export, which are refused 403
`grants_only` by name (`PERSON_ERASURE_OPS`), every other op is refused 403
`grants_only` (`refuses_op`, `refusal`), and so is every route outside the op endpoint but
`/v1/whoami` and `/v1/health` (`refuses`, `route_refusal`). A strict bot acting for a
person reads only what that person may read, within its own roles
(`server.auth.gateway.effective_auth`). A bot that
requires an audience is refused a call that answers content and names none, 400
`audience_required` (`server.auth.reach.resolve`), and 403 `audience_unsupported` on a
route outside the op endpoint that serves content and cannot take one
(`server.auth.bearer.verify_bearer_header`). One that is grants-only too is refused as
grants-only first whatever it names, its audience unread by the op gate
(`server.transport.gates.audience`). A token carrying any other flag, or a key or value
this build cannot read, is refused when it is authenticated with 503 `AUTH_UNAVAILABLE`,
reason `bot_flags_pending` (`check_enforced`), so a replica never serves a bot wider
than its flags allow. No flag is set before every replica enforces it (`state`, and
`REQUIRE_AUDIENCE_MIGRATION` for `require_audience`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

from server.auth import authz
from server.core import instances, principals
from server.core.errors import AuthInsufficientError
from server.observability.metrics import record_auth_refusal
from server.operations.base import Role, grant_rank

if TYPE_CHECKING:
    from server.auth.jwt import AuthorizationClaims
    from server.auth.machines import FlagColumns
    from server.operations.base import Operation

CLAIM: Final = "bot_flags"
# schemas/migrations/323_bot_flags_gate.sql: once every live replica runs it, every
# replica enforces read-only, grants-only and strict acting-for bots, and a bot may be
# registered with those flags.
BOT_FLAGS_MIGRATION: Final = 323
# schemas/migrations/349_require_audience_gate.sql: once every live replica runs it, every
# replica refuses a call that answers content, by a bot that requires an audience, that
# names none, and a bot may be registered with the flag; an earlier one refuses the bot's
# tokens with 503.
REQUIRE_AUDIENCE_MIGRATION: Final = 349
# The flags a token carries for the run record, which narrow nothing.
RUN_FLAGS: Final = ("companion_writer", "declares_derivation", "isolates_contexts")
# The narrowing flags this build enforces; a token with any other is refused. Kept apart
# from the flags a token carries (`BotFlags.narrowing`) so a flag can be read (and its
# tokens refused) a release before it is enforced.
ENFORCED: Final[frozenset[str]] = frozenset(
    {"read_only", "grants_only", "acting_for", "require_audience"}
)
# The `BotFlags` fields `bots.create` and `loom bot create` set in this build. A replace
# that would drop another names it as a flag a later release sets (`dropped`).
SETTABLE: Final[frozenset[str]] = frozenset(
    {
        "read_only",
        "grants_only",
        "grants_only_max_role",
        "acting_for",
        "require_audience",
        "delegation",
        "redirect_uris",
        "reads_as",
        "audience_groups",
        "companion_writer",
        "declares_derivation",
        "isolates_contexts",
        "public_client",
        "client_id_url",
    }
)
# What a grants-only bot calls: it reads and manages grants, and reads no content.
GRANT_OPS: Final = frozenset({"grants.list", "grants.resolve", "grants.create", "grants.revoke"})
# The person erasure's preview, request and export are decisions a grants-only bot never
# takes. Refused by name, before any namespace is checked, so the answer says nothing of
# the namespace a call names.
PERSON_ERASURE_OPS: Final = frozenset(
    {"erasure.speaker_preview", "erasure.request", "erasure.export"}
)
# The columns of a bot's row that hold its flags and attributes (`machines.FlagColumns`,
# `to_row`), as both stores name them: booleans, words and lists.
BOOL_COLUMNS: Final = (
    "read_only",
    "grants_only",
    "require_audience",
    "public_client",
    "declares_derivation",
    "isolates_contexts",
)
LIST_COLUMNS: Final = ("redirect_uris", "reads_as", "audience_groups")
COLUMNS: Final = (
    *BOOL_COLUMNS,
    "grants_only_max_role",
    "acting_for",
    "delegation",
    "client_id_url",
    "companion_writer",
    *LIST_COLUMNS,
)
# The claim's boolean narrowing flags; `BOOL_COLUMNS` are the row's, `public_client` too.
_NARROWING_BOOLEANS: Final = ("read_only", "grants_only", "require_audience")
# The claim's boolean flags: the narrowing ones and the run record's.
_CLAIM_BOOLEANS: Final = (*_NARROWING_BOOLEANS, "declares_derivation", "isolates_contexts")
# The words of `grants_only_max_role` and `acting_for`, on a row ('' is the default) and
# in a claim.
_MAX_ROLES: Final[Mapping[str, Role]] = {
    "": Role.VIEWER,
    "viewer": Role.VIEWER,
    "writer": Role.WRITER,
}
MaxRole = Literal["viewer", "writer"]
ActingFor = Literal["attribution", "strict"]
_ACTING_FOR: Final[Mapping[str, ActingFor]] = {
    "": "attribution",
    "attribution": "attribution",
    "strict": "strict",
}
# The words of a row's `delegation`.
Delegation = Literal["", "consented"]

BotFlagReason = Literal["grants_only", "grants_only_read"]
# Whether every live replica enforces bot flags (`state`).
FlagsState = Literal["pending", "enforced"]
# The refusal of a grants-only bot on a route outside the op endpoint.
NOT_ON_ROUTE: Final = "this route is not open to a grants-only bot"
# Why a replace would drop a flag this build's `bots.create` cannot pass.
_LATER: Final = "(this release cannot set it; set it from a later one)"


@dataclass(frozen=True)
class BotFlags:
    read_only: bool = False
    grants_only: bool = False
    grants_only_max_role: Role = Role.VIEWER
    acting_for: ActingFor = "attribution"
    require_audience: bool = False
    # The bot that writes what this bot reads ('' for none), whether the bot declares
    # what each write derives from, and whether its host keeps the contexts it reads for
    # apart.
    companion_writer: str = ""
    declares_derivation: bool = False
    isolates_contexts: bool = False
    # Row-only attributes, never in a token.
    delegation: Delegation = ""
    public_client: bool = False
    client_id_url: str = ""
    redirect_uris: tuple[str, ...] = ()
    reads_as: tuple[str, ...] = ()
    audience_groups: tuple[str, ...] = ()
    # The narrowing names whose key or value this build cannot read: each refuses.
    unknown: tuple[str, ...] = ()

    def narrowing(self) -> frozenset[str]:
        """The narrowing flags set (the flags a token carries, which narrow what the bot's
        grants admit), and every name this build cannot read."""
        named = {n for n in _NARROWING_BOOLEANS if getattr(self, n)}
        if self.acting_for == "strict":
            named.add("acting_for")
        return frozenset(named) | frozenset(self.unknown)

    def run_flags(self) -> frozenset[str]:
        """The run record's flags set (`RUN_FLAGS`)."""
        return frozenset(n for n in RUN_FLAGS if getattr(self, n))

    def in_token(self) -> frozenset[str]:
        """Every flag the bot's token carries (`to_claim`)."""
        return self.narrowing() | self.run_flags()

    def attributes(self) -> frozenset[str]:
        """The row-only attributes set."""
        named = {
            "delegation": self.delegation,
            "public_client": self.public_client,
            "client_id_url": self.client_id_url,
            "redirect_uris": self.redirect_uris,
            "reads_as": self.reads_as,
            "audience_groups": self.audience_groups,
        }
        return frozenset(n for n, value in named.items() if value)

    def any_set(self) -> bool:
        return bool(self.in_token() or self.attributes())


NO_FLAGS: Final = BotFlags()


def from_row(row: Mapping[str, Any]) -> BotFlags:
    """The flags of a bot's row: a `Machine`, or a store row with or without the
    columns, each missing one at its "no flag" default. A narrowing word outside its
    column's domain goes to `unknown`; a `delegation` outside it reads as none."""
    max_role = _MAX_ROLES.get(str(row.get("grants_only_max_role") or ""))
    acting_for = _ACTING_FOR.get(str(row.get("acting_for") or ""))
    unread = {"grants_only_max_role": max_role, "acting_for": acting_for}
    return BotFlags(
        read_only=bool(row.get("read_only")),
        grants_only=bool(row.get("grants_only")),
        grants_only_max_role=max_role or Role.VIEWER,
        acting_for=acting_for or "attribution",
        require_audience=bool(row.get("require_audience")),
        companion_writer=str(row.get("companion_writer") or ""),
        declares_derivation=bool(row.get("declares_derivation")),
        isolates_contexts=bool(row.get("isolates_contexts")),
        delegation="consented" if row.get("delegation") == "consented" else "",
        public_client=bool(row.get("public_client")),
        client_id_url=str(row.get("client_id_url") or ""),
        redirect_uris=tuple(str(u) for u in row.get("redirect_uris") or ()),
        reads_as=tuple(str(s) for s in row.get("reads_as") or ()),
        audience_groups=tuple(str(g) for g in row.get("audience_groups") or ()),
        unknown=tuple(name for name, word in unread.items() if word is None),
    )


def max_role_of(word: MaxRole) -> Role:
    """The role a grants-only bot's maximum names, as `bots.create` takes it."""
    return _MAX_ROLES[word]


def to_row(flags: BotFlags) -> FlagColumns:
    """The row columns of the flags this build reads, each default in the word the
    column's default spells. `unknown` is never stored: a `from_row` result passed back
    through it would drop a word this build cannot read."""
    max_role = flags.grants_only_max_role
    return {
        "read_only": flags.read_only,
        "grants_only": flags.grants_only,
        "grants_only_max_role": "" if max_role is Role.VIEWER else max_role.name.lower(),
        "acting_for": "" if flags.acting_for == "attribution" else flags.acting_for,
        "require_audience": flags.require_audience,
        "companion_writer": flags.companion_writer,
        "declares_derivation": flags.declares_derivation,
        "isolates_contexts": flags.isolates_contexts,
        "delegation": flags.delegation,
        "public_client": flags.public_client,
        "client_id_url": flags.client_id_url,
        "redirect_uris": list(flags.redirect_uris),
        "reads_as": list(flags.reads_as),
        "audience_groups": list(flags.audience_groups),
    }


def to_claim(flags: BotFlags) -> dict[str, Any] | None:
    """The `bot_flags` claim of a bot's token: the narrowing and run flags set, and `true`
    under each name this build cannot read, so the token is refused rather than served
    wider. None when none is set: the token then carries no claim."""
    claim: dict[str, Any] = {name: True for name in _CLAIM_BOOLEANS if getattr(flags, name)}
    if flags.grants_only:
        claim["grants_only_max_role"] = flags.grants_only_max_role.name.lower()
    if flags.acting_for == "strict":
        claim["acting_for"] = "strict"
    if flags.companion_writer:
        claim["companion_writer"] = flags.companion_writer
    claim.update(dict.fromkeys(flags.unknown, True))
    return claim or None


def from_claim(value: object) -> BotFlags:
    """The flags a token's claim carries, NO_FLAGS without one. A key or value outside
    the narrowing and run flags' domains goes to `unknown`, so the token is refused; a
    `false` reads as unset. TokenError for a claim that is no object."""
    if value is None:
        return NO_FLAGS
    if not isinstance(value, dict):
        from server.auth.jwt import TokenError

        raise TokenError(f"claim {CLAIM!r} must be an object")
    known: dict[str, Any] = {}
    unknown: list[str] = []
    for key, v in value.items():
        if key in _CLAIM_BOOLEANS and isinstance(v, bool):
            known[key] = v
        elif key == "grants_only_max_role" and v in ("viewer", "writer"):
            known[key] = _MAX_ROLES[v]
        elif key == "acting_for" and v in ("attribution", "strict"):
            known[key] = v
        elif key == "companion_writer" and isinstance(v, str):
            known[key] = v
        else:
            unknown.append(str(key))
    return BotFlags(**known, unknown=tuple(sorted(unknown)))


def unenforced(flags: BotFlags) -> frozenset[str]:
    """The flags a token carries that this build does not enforce, and every name it
    cannot read, one spelled like an enforced flag too."""
    return (flags.narrowing() - ENFORCED) | frozenset(flags.unknown)


def check_enforced(auth: AuthorizationClaims) -> None:
    """Refuse a token whose flags this build cannot enforce (503 `bot_flags_pending`),
    on every surface, before anything is read for it."""
    if auth.bot_flags is NO_FLAGS:  # every token without the claim
        return
    if names := unenforced(auth.bot_flags):
        from server.auth.jwt import BotFlagsPending

        raise BotFlagsPending(names)


def refuses(auth: AuthorizationClaims) -> bool:
    """Whether every op `auth` calls but the grant ops (`GRANT_OPS`) and every route
    outside the op endpoint refuse it, without reading anything for it: a grants-only
    bot's (`refusal` words an op's, `route_refusal` a route's). `/v1/whoami` still
    describes its token, and `/v1/health` gives it the view of a caller without one."""
    return auth.bot_flags.grants_only


def refuses_op(auth: AuthorizationClaims, op: Operation) -> bool:
    """Whether the op gate refuses `auth` calling `op` whatever the call names
    (`refusal` words it): a grants-only bot's call of any op but the grant ops
    (`GRANT_OPS`). `grants.list` and `grants.resolve` read a namespace's grants under the
    op's own role there; `grants.create` and `grants.revoke` also check the subject and the
    role themselves (`check_grant_change`)."""
    return refuses(auth) and op.name not in GRANT_OPS


def route_refusal(*, transport: str, surface: str = "other") -> BotFlagRefusal:
    """A grants-only bot's refusal on a route outside the op endpoint, counted in
    `loom.auth.refusals` as `grants_only`."""
    refused = BotFlagRefusal(NOT_ON_ROUTE, reason="grants_only")
    record_auth_refusal(refused, transport=transport, surface=surface)
    return refused


def refusal(
    auth: AuthorizationClaims, op: Operation, org: str, namespace: str | None
) -> BotFlagRefusal | None:
    """The op gate's answer to `op` when it refuses `auth` (`refuses_op`): the person
    erasure's ops 403 `grants_only` by name; a content read is refused in the words the
    gate gives a namespace that does not exist, with no reason, join hint or next step
    that would tell the two apart; any other op 403 `grants_only`. None for every call
    it serves."""
    if not refuses_op(auth, op):
        return None
    if op.returns_content and op.name not in PERSON_ERASURE_OPS:
        message = authz.missing_namespace_message(auth, op.required_role, org, namespace)
        return BotFlagRefusal(message, reason="grants_only_read")
    return BotFlagRefusal(f"{op.name} is not open to a grants-only bot", reason="grants_only")


def said_reason(e: BaseException) -> str | None:
    """The reason a bot-flag refusal states on the wire: `grants_only`. A grants-only
    read states none, as a missing namespace's refusal states none of its own."""
    if isinstance(e, BotFlagRefusal) and e.reason == "grants_only":
        return e.reason
    return None


def is_person_subject(subject: str) -> bool:
    """Whether a grant to `subject` is one person's: an account under any spelling it
    holds (a handle, an email) or an end user (`user:<id>`). Never a group, an agent, a
    bot, `everyone`, `public` or `*`."""
    s = subject.strip().lower()
    return s.startswith(principals.USER) or (
        principals.has_aliases(s) and not principals.is_reserved_subject(s)
    )


class GrantRow(Protocol):
    """A live grant row as the grant write reads it (`GrantState`)."""

    @property
    def role(self) -> str: ...


def check_grant_change(
    auth: AuthorizationClaims | None, *, subject: str, role: str | None
) -> Callable[[GrantRow], None] | None:
    """What a grants-only caller may change: a person's grant (`is_person_subject`), at
    most its maximum role. Raises GrantsOnlyRefused (403 `grants_only`) at once for
    another subject or a `role` above the maximum (None for a revoke). Returns the check
    the grant write runs on each live row it reads under the grant's claim, which refuses
    a row above the maximum, so a grants-only bot never replaces, lowers or revokes a
    grant wider than it may give. None for every other caller."""
    if auth is None or not auth.bot_flags.grants_only:
        return None
    most = auth.bot_flags.grants_only_max_role.name.lower()
    if not is_person_subject(subject):
        raise GrantsOnlyRefused("a grants-only bot grants and revokes for persons only")

    def within(held: str) -> None:
        if grant_rank(held) > grant_rank(most):
            raise GrantsOnlyRefused(
                f"a grants-only bot grants at most {most} (the grant is {held})"
            )

    if role is not None:
        within(role)
    return lambda row: within(row.role)


async def grants_only_bot(org: str, subject: str) -> bool:
    """Whether `subject` is a grants-only bot of `org` or one of its agents (`sa:<bot>`,
    `sa:<bot>:<agent>`), read from the bot's row (`for_subject`).
    BackendUnavailableError when the row cannot be read, which the caller refuses on."""
    bot = principals.bot_of(subject.strip().lower())
    return bool(bot) and (await for_subject(org, bot)).grants_only


def dropped(old: BotFlags, new: BotFlags) -> tuple[str, ...]:
    """Each flag or row-only attribute `old` sets that `new` leaves at its default,
    spelled as `loom bot create` takes it, one `--redirect-uri`, `--reads-as` or
    `--audience-groups` per value; a word this build cannot read, by its column. A field
    this build does not set (outside `SETTABLE`) is marked as one a later release sets. A
    value `new` changes is no drop: the replace names it."""
    said: list[tuple[str, str]] = []
    if old.read_only and not new.read_only:
        said.append(("read_only", "--read-only"))
    if old.grants_only and not new.grants_only:
        said.append(("grants_only", f"--grants-only {old.grants_only_max_role.name.lower()}"))
    if old.acting_for == "strict" and new.acting_for != "strict":
        said.append(("acting_for", "--acting-for strict"))
    if old.require_audience and not new.require_audience:
        said.append(("require_audience", "--require-audience"))
    if old.companion_writer and not new.companion_writer:
        said.append(("companion_writer", f"--companion-writer {old.companion_writer}"))
    if old.declares_derivation and not new.declares_derivation:
        said.append(("declares_derivation", "--declares-derivation"))
    if old.isolates_contexts and not new.isolates_contexts:
        said.append(("isolates_contexts", "--isolates-contexts"))
    if old.delegation and not new.delegation:
        said.append(("delegation", f"--delegation {old.delegation}"))
    if not new.redirect_uris:
        said += [("redirect_uris", f"--redirect-uri {uri}") for uri in old.redirect_uris]
    if (old.public_client or old.client_id_url) and not (new.public_client or new.client_id_url):
        url = f" --client-id-url {old.client_id_url}" if old.client_id_url else ""
        said.append(("public_client", f"--public-client{url}"))
    if not new.reads_as:
        said += [("reads_as", f"--reads-as {label}") for label in old.reads_as]
    if not new.audience_groups:
        said += [("audience_groups", f"--audience-groups {g}") for g in old.audience_groups]
    # A word this build cannot read was set by a later release, which alone sets it again.
    said += [("unknown", name) for name in old.unknown if name not in new.unknown]
    return tuple(s if field in SETTABLE else f"{s} {_LATER}" for field, s in said)


def label(flags: BotFlags) -> str:
    """The one wording of a bot's flags, shown wherever a bot is listed; '' for none."""
    said = []
    if flags.read_only:
        said.append("read-only")
    if flags.grants_only:
        said.append(f"grants only (max {flags.grants_only_max_role.name.lower()})")
    if flags.acting_for == "strict":
        said.append("strict acting-for")
    if flags.require_audience:
        said.append("requires an audience")
    if flags.delegation == "consented":
        said.append("reads as consenting people")
    if flags.public_client:
        said.append("public client: reads as the people who approve it")
    if flags.companion_writer:
        said.append(f"writes through {flags.companion_writer}")
    if flags.declares_derivation:
        said.append("declares derivation")
    if flags.isolates_contexts:
        said.append("keeps contexts apart")
    return ", ".join(said)


def flags_out(flags: BotFlags, *, row: bool) -> dict[str, Any]:
    """The one wire shape of a bot's flags. `row`: read from the bot's row, which also
    holds `delegation`; a token's flags hold the narrowing and run flags (`in_token`)."""
    out: dict[str, Any] = {
        "read_only": flags.read_only,
        "grants_only": flags.grants_only,
        "grants_only_max_role": flags.grants_only_max_role.name.lower(),
        "acting_for": flags.acting_for,
        "require_audience": flags.require_audience,
        "companion_writer": flags.companion_writer,
        "declares_derivation": flags.declares_derivation,
        "isolates_contexts": flags.isolates_contexts,
        "unknown": list(flags.unknown),
    }
    if row:
        out["delegation"] = flags.delegation
    return out


async def state() -> FlagsState:
    """`enforced` once every live replica runs `BOT_FLAGS_MIGRATION` or later, so each
    enforces read-only, grants-only and strict acting-for bots; `pending` before, and when
    the fleet cannot be read. Kept `instances.FLEET_CACHE_S` in this process, a failed read
    for no later call. A bot that requires an audience waits for
    `REQUIRE_AUDIENCE_MIGRATION` too (`account_admin.create_bot`)."""
    return "enforced" if await instances.fleet_at_cached(BOT_FLAGS_MIGRATION) else "pending"


async def for_subject(org: str, name: str) -> BotFlags:
    """The flags and row-only attributes of bot `name` in `org`, from its row, never a
    token. Kept as `authz._bot_ended` keeps its answer (`grant_cache_ttl_seconds`, dropped
    when this process saves the bot, `forget_ended("bot", name)`). NO_FLAGS when no active
    bot of `org` holds the name; BackendUnavailableError (503) when the row is unread."""
    row_org, flags = await authz.remembered(("bot_flags", name.lower()), _row_flags)
    return flags if row_org == org else NO_FLAGS


async def is_public_client(org: str, name: str) -> bool:
    """Whether bot `name` of `org` is a public client, a client on a person's device that
    holds no key, from its row (`for_subject`), never a token: a token minted from a
    delegation token keeps its bot but takes the kind its minter names.
    BackendUnavailableError (503) when the row is unread."""
    return (await for_subject(org, name)).public_client


async def _row_flags(name: str) -> tuple[str, BotFlags]:
    m = await authz.bot_row(name)
    return ("", NO_FLAGS) if m is None else (m["org"], from_row(m))


class GrantsOnlyRefused(AuthInsufficientError):
    """A grants-only bot's grant change beyond what it may give (`check_grant_change`):
    403 `AUTH_INSUFFICIENT`, reason `grants_only`, which its ledger row records too."""

    ledger_refusal: Final = "grants_only"

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="grants_only")


class BotFlagRefusal(PermissionError):
    """A grants-only bot's refusal (`refusal`). `reason` is the label
    `loom.auth.refusals` counts it under, and `ledger_refusal` the ledger row's."""

    def __init__(self, message: str, *, reason: BotFlagReason) -> None:
        super().__init__(message)
        self.reason: BotFlagReason = reason
        self.ledger_refusal: BotFlagReason = reason
