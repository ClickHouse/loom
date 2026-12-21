"""A registered bot's flags: what narrows the bot below its grants.

The narrowing flags (`NARROWING`) are copied into the bot's tokens at mint as the
`bot_flags` claim, and only when one is set, so an unflagged bot's token carries no
new claim. The row-only attributes (`delegation`, `public_client`, `client_id_url`,
`redirect_uris`, `reads_as`, `audience_groups`) never enter a token: a build that does
not know a claim key refuses the token, so each is read from the bot's row
(`for_subject`).

This build enforces `grants_only` (`ENFORCED`): a grants-only bot's content read is
answered as a missing namespace, and every other call is refused 403 `grants_only`
(`refusal`). A token carrying any other flag, or a key or value this build cannot read,
is refused when it is authenticated with 503 `AUTH_UNAVAILABLE`, reason
`bot_flags_pending` (`check_enforced`), so a replica never serves a bot wider than its
flags allow. No input sets a flag yet, so `state` answers `pending`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from server.auth import authz
from server.observability.metrics import record_auth_refusal
from server.operations.base import Role

if TYPE_CHECKING:
    from server.auth.jwt import AuthorizationClaims
    from server.auth.machines import FlagColumns
    from server.operations.base import Operation

CLAIM: Final = "bot_flags"
# The flags a token carries, which narrow what the bot's grants admit.
NARROWING: Final = ("read_only", "grants_only", "acting_for", "require_audience")
# The narrowing flags this build enforces; a token with any other is refused.
ENFORCED: Final[frozenset[str]] = frozenset({"grants_only"})
# The columns of a bot's row that hold its flags and attributes (`machines.FlagColumns`,
# `to_row`), as both stores name them: booleans, words and lists.
BOOL_COLUMNS: Final = ("read_only", "grants_only", "require_audience", "public_client")
LIST_COLUMNS: Final = ("redirect_uris", "reads_as", "audience_groups")
COLUMNS: Final = (
    *BOOL_COLUMNS,
    "grants_only_max_role",
    "acting_for",
    "delegation",
    "client_id_url",
    *LIST_COLUMNS,
)
_BOOLEANS: Final = ("read_only", "grants_only", "require_audience")
# The words of `grants_only_max_role` and `acting_for`, on a row ('' is the default) and
# in a claim.
_MAX_ROLES: Final[Mapping[str, Role]] = {
    "": Role.VIEWER,
    "viewer": Role.VIEWER,
    "writer": Role.WRITER,
}
ActingFor = Literal["attribution", "strict"]
_ACTING_FOR: Final[Mapping[str, ActingFor]] = {
    "": "attribution",
    "attribution": "attribution",
    "strict": "strict",
}
# The words of a row's `delegation`.
Delegation = Literal["", "consented"]

BotFlagReason = Literal["grants_only", "grants_only_read"]
# The refusal of a grants-only bot on a route outside the op endpoint.
NOT_ON_ROUTE: Final = "this route is not open to a grants-only bot"


@dataclass(frozen=True)
class BotFlags:
    read_only: bool = False
    grants_only: bool = False
    grants_only_max_role: Role = Role.VIEWER
    acting_for: ActingFor = "attribution"
    require_audience: bool = False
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
        """The narrowing flags set, and every name this build cannot read."""
        named = {
            "read_only": self.read_only,
            "grants_only": self.grants_only,
            "acting_for": self.acting_for == "strict",
            "require_audience": self.require_audience,
        }
        return frozenset(n for n, on in named.items() if on) | frozenset(self.unknown)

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
        return bool(self.narrowing() or self.attributes())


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
        delegation="consented" if row.get("delegation") == "consented" else "",
        public_client=bool(row.get("public_client")),
        client_id_url=str(row.get("client_id_url") or ""),
        redirect_uris=tuple(str(u) for u in row.get("redirect_uris") or ()),
        reads_as=tuple(str(s) for s in row.get("reads_as") or ()),
        audience_groups=tuple(str(g) for g in row.get("audience_groups") or ()),
        unknown=tuple(name for name, word in unread.items() if word is None),
    )


def to_row(flags: BotFlags) -> FlagColumns:
    """The row columns of `flags`, `from_row`'s inverse: what a writer of the bot's row
    stores, each default in the word the column's default spells."""
    max_role = flags.grants_only_max_role
    return {
        "read_only": flags.read_only,
        "grants_only": flags.grants_only,
        "grants_only_max_role": "" if max_role is Role.VIEWER else max_role.name.lower(),
        "acting_for": "" if flags.acting_for == "attribution" else flags.acting_for,
        "require_audience": flags.require_audience,
        "delegation": flags.delegation,
        "public_client": flags.public_client,
        "client_id_url": flags.client_id_url,
        "redirect_uris": list(flags.redirect_uris),
        "reads_as": list(flags.reads_as),
        "audience_groups": list(flags.audience_groups),
    }


def to_claim(flags: BotFlags) -> dict[str, Any] | None:
    """The `bot_flags` claim of a bot's token: the narrowing flags set, and `true` under
    each name this build cannot read, so the token is refused rather than served wider.
    None when none is set: the token then carries no claim."""
    claim: dict[str, Any] = {name: True for name in _BOOLEANS if getattr(flags, name)}
    if flags.grants_only:
        claim["grants_only_max_role"] = flags.grants_only_max_role.name.lower()
    if flags.acting_for == "strict":
        claim["acting_for"] = "strict"
    claim.update(dict.fromkeys(flags.unknown, True))
    return claim or None


def from_claim(value: object) -> BotFlags:
    """The flags a token's claim carries, NO_FLAGS without one. A key or value outside
    the narrowing flags' domains goes to `unknown`, so the token is refused; a `false`
    reads as unset. TokenError for a claim that is no object."""
    if value is None:
        return NO_FLAGS
    if not isinstance(value, dict):
        from server.auth.jwt import TokenError

        raise TokenError(f"claim {CLAIM!r} must be an object")
    known: dict[str, Any] = {}
    unknown: list[str] = []
    for key, v in value.items():
        if key in _BOOLEANS and isinstance(v, bool):
            known[key] = v
        elif key == "grants_only_max_role" and v in ("viewer", "writer"):
            known[key] = _MAX_ROLES[v]
        elif key == "acting_for" and v in ("attribution", "strict"):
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
    """Whether every op `auth` calls and every route outside the op endpoint refuse it,
    without reading anything for it: a grants-only bot's (`refusal` words an op's,
    `route_refusal` a route's). `/v1/whoami` still describes its token, and `/v1/health`
    gives it the view of a caller without one."""
    return auth.bot_flags.grants_only


def route_refusal(*, transport: str, surface: str = "other") -> BotFlagRefusal:
    """A grants-only bot's refusal on a route outside the op endpoint, counted in
    `loom.auth.refusals` as `grants_only`."""
    refused = BotFlagRefusal(NOT_ON_ROUTE, reason="grants_only")
    record_auth_refusal(refused, transport=transport, surface=surface)
    return refused


def refusal(
    auth: AuthorizationClaims, op: Operation, org: str, namespace: str | None
) -> BotFlagRefusal | None:
    """A grants-only bot's answer to `op`: a content read is refused in the words the
    gate gives a namespace that does not exist, with no reason, join hint or next step
    that would tell the two apart; any other op 403 `grants_only`. None for every other
    token."""
    if not refuses(auth):
        return None
    if op.returns_content:
        message = authz.missing_namespace_message(auth, op.required_role, org, namespace)
        return BotFlagRefusal(message, reason="grants_only_read")
    return BotFlagRefusal(f"{op.name} is not open to a grants-only bot", reason="grants_only")


def said_reason(e: BaseException) -> str | None:
    """The reason a bot-flag refusal states on the wire: `grants_only`. A grants-only
    read states none, as a missing namespace's refusal states none of its own."""
    if isinstance(e, BotFlagRefusal) and e.reason == "grants_only":
        return e.reason
    return None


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
    return ", ".join(said)


def flags_out(flags: BotFlags, *, row: bool) -> dict[str, Any]:
    """The one wire shape of a bot's flags. `row`: read from the bot's row, which also
    holds `delegation`; a token's flags hold the narrowing ones alone."""
    out: dict[str, Any] = {
        "read_only": flags.read_only,
        "grants_only": flags.grants_only,
        "grants_only_max_role": flags.grants_only_max_role.name.lower(),
        "acting_for": flags.acting_for,
        "require_audience": flags.require_audience,
        "unknown": list(flags.unknown),
    }
    if row:
        out["delegation"] = flags.delegation
    return out


async def state() -> Literal["pending", "enforced"]:
    """Whether every replica enforces bot flags. No flag can be set before then, and this
    build enforces `grants_only` alone, so it answers `pending`."""
    return "pending"


async def for_subject(org: str, name: str) -> BotFlags:
    """The flags and row-only attributes of bot `name` in `org`, from its row, never a
    token. Kept as `authz._bot_ended` keeps its answer (`grant_cache_ttl_seconds`, dropped
    when this process saves the bot, `forget_ended("bot", name)`). NO_FLAGS when no active
    bot of `org` holds the name; BackendUnavailableError (503) when the row is unread."""
    row_org, flags = await authz.remembered(("bot_flags", name.lower()), _row_flags)
    return flags if row_org == org else NO_FLAGS


async def _row_flags(name: str) -> tuple[str, BotFlags]:
    m = await authz.bot_row(name)
    return ("", NO_FLAGS) if m is None else (m["org"], from_row(m))


class BotFlagRefusal(PermissionError):
    """A grants-only bot's refusal (`refusal`). `reason` is the label
    `loom.auth.refusals` counts it under, and `ledger_refusal` the ledger row's."""

    def __init__(self, message: str, *, reason: BotFlagReason) -> None:
        super().__init__(message)
        self.reason: BotFlagReason = reason
        self.ledger_refusal: BotFlagReason = reason
