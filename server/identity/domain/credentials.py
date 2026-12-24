"""The credential inventory's rules, with no I/O: who a credential is listed to, what of it
each reader sees, its rotation age, and the cursor of a page.

A credential is listed to the admins of the scope that owns it and to the admins of each
namespace one of its uses names. Deployment-owned values go to platform admins, through
`/v1/admin/credentials.list`; org-owned ones to the org's admins; a namespace-owned one to
the admins whose view holds its namespace. A bot key goes to org admins alone, and a
delegation to each admin whose view holds one of its namespaces. Each reader sees only the
uses, the verified scope and the verifications inside its view, with no count of the rest,
and a view that cannot be told holds no namespace (docs/features/credentials.md).
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

from server.core.admission import parse_json
from server.core.datetimes import as_aware_utc
from server.core.sealed_columns import CredentialKind, OwnerScope, SealedColumn
from server.core.secrets_at_rest import sealed_at

UseKind = Literal[
    "source",
    "repository",
    "registration",
    "query_history_registration",
    "tracker_namespace",
    "bot_role",
    "bot",
    "sign_in",
    "analysis",
    "model_provider",
    "token_signing",
    "audit_journal",
]
HolderKind = Literal[
    "source", "repository", "registration", "query_history_registration", "tracker_source"
]
HeldBy = Literal["loom", "operator_secret_store", "bot"]
USES_SHOWN = 50  # the uses a row lists; `uses_total` counts every one inside the view
SCOPE_SHOWN = 50  # the verified scope's entries a row lists


@dataclass(frozen=True, slots=True)
class Use:
    """One holder that uses a credential: a source, repository, registration or tracker
    namespace, a bot's role, or what a deployment value serves. `namespace` is '' for a
    use of the org or the deployment."""

    kind: UseKind
    namespace: str
    name: str
    role: str = ""
    verified_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Reach:
    """One entry of what a credential reaches, in `namespace` ('' for the org's)."""

    namespace: str
    text: str


@dataclass(frozen=True, slots=True)
class Holder:
    kind: HolderKind
    namespace: str
    name: str


@dataclass(frozen=True, slots=True)
class WorkerRef:
    """A credential the operator's secret store keeps: a source's sync-worker profile, or
    a read-service connection."""

    worker_subject: str = ""
    profile_digest: str = ""
    worker_id: str = ""
    connection_id: str = ""
    generation: int = 0


@dataclass(frozen=True, slots=True)
class Feed:
    """What a contract-mode tracker source's row says of its feed's last run."""

    reference: str
    provider: str = ""
    last_run_at: datetime | None = None
    ok: bool | None = None
    error: str = ""
    last_run: str = ""


@dataclass(frozen=True, slots=True)
class Row:
    """One credential as stored, before any view: `source` names the row source it came
    from and `key` the columns that name it there, which order a page."""

    source: str
    key: tuple[str, ...]
    kind: CredentialKind
    org: str
    owner_scope: OwnerScope
    namespace: str = ""
    holder: Holder | None = None
    owner: str = ""
    held_by: HeldBy = "loom"
    reference: WorkerRef | None = None
    feed: Feed | None = None
    scope: tuple[Reach, ...] = ()
    uses: tuple[Use, ...] = ()
    age_start: datetime | None = None
    uses_total: int = 0


@dataclass(frozen=True, slots=True)
class View:
    """What a reader sees of one org. `admits` answers for a namespace already decided;
    None when the view cannot be told, which holds no namespace."""

    org_wide: bool  # an org admin of the org; a platform admin for the deployment's rows
    platform: bool
    admits: Callable[[str], bool] | None


def in_view(namespace: str, view: View) -> bool:
    """Whether a use, a scope entry or a holder in `namespace` is inside the view: a
    namespace the view holds, or the org's own ('') for an org-wide reader."""
    if view.admits is None:
        return False
    return view.org_wide if not namespace else view.admits(namespace)


def listed(row: Row, view: View) -> bool:
    """Whether the reader is shown `row` at all. A row it is not shown reaches it with no
    count and no name."""
    if row.owner_scope == "deployment":
        return view.platform
    if row.kind == "bot_key":
        return view.org_wide
    # A consent reaches a reader through its namespaces alone, as `delegation.list` lists
    # it: one on none of the namespaces an org admin's view holds is not that admin's.
    if row.owner_scope == "org" and view.org_wide and row.kind != "delegation":
        return True
    admits = view.admits
    if admits is None:
        return False
    if row.owner_scope == "namespace" and admits(row.namespace):
        return True
    return any(u.namespace and admits(u.namespace) for u in row.uses)


def bot_roles_in_view(roles: Sequence[tuple[str, str]], view: View) -> list[tuple[str, str]]:
    """A bot's (namespace, role) pairs a reader sees: every one for a platform admin, as
    the bot registry lists them; for an org admin, those whose namespace its view holds."""
    if view.platform:
        return list(roles)
    if view.admits is None:
        return []
    return [(ns, role) for ns, role in roles if view.admits(ns)]


def cut_uses(row: Row, view: View) -> Row:
    """`row` as the reader sees it: only the uses and verified scope inside its view, at
    most `USES_SHOWN` and `SCOPE_SHOWN`, `uses_total` counting the uses inside it alone. A
    bot key's roles are cut by `bot_roles_in_view`."""
    if row.kind == "bot_key":
        kept = bot_roles_in_view([(u.namespace, u.role) for u in row.uses], view)
        uses = tuple(Use("bot_role", ns, row.owner, role) for ns, role in kept)
    else:
        uses = tuple(u for u in row.uses if in_view(u.namespace, view))
    scope = tuple(r for r in row.scope if in_view(r.namespace, view))
    return replace(row, uses=uses[:USES_SHOWN], scope=scope[:SCOPE_SHOWN], uses_total=len(uses))


def verified_at(row: Row) -> datetime | None:
    """The newest verification among the uses `row` holds: once cut, those of the view."""
    return max((u.verified_at for u in row.uses if u.verified_at is not None), default=None)


def namespaces_of(row: Row) -> set[str]:
    """Every namespace `row`'s listing and cut ask the view about."""
    names = {u.namespace for u in row.uses} | {r.namespace for r in row.scope}
    if row.owner_scope == "namespace":
        names.add(row.namespace)
    names.discard("")
    return names


def credential_id(source: str, key: Sequence[str]) -> str:
    """The row's stable id, from where it is kept and its key; never from the value."""
    return hashlib.sha256("\0".join((source, *key)).encode("utf-8")).hexdigest()[:24]


def stored_time(value: object) -> datetime | None:
    """A stored time in aware UTC; None for none, and for the zero time a column holds
    before its first write."""
    at = as_aware_utc(value) if isinstance(value, datetime) else None
    return at if at is not None and at.timestamp() > 0 else None


def age_start(entry: SealedColumn, row: Mapping[str, Any]) -> datetime | None:
    """When a registry row's rotation age starts, for the list and the hourly count alike:
    the time in the column the entry names (a connected account's connection, which a
    provider refresh does not move), else its value's token head, which a reseal keeps."""
    if entry.age_from:
        return stored_time(row.get("age_from"))
    return sealed_at(str(row["head"]))


def age_days(start: datetime | None, now: datetime) -> int | None:
    """Whole days since the rotation that started the value's age; None with no age."""
    return None if start is None else max(0, (now - start).days)


def overdue(age: int | None, max_age_days: int) -> bool:
    """Whether the value is past `credential_max_age_days`; never with that at 0 or with
    no age."""
    return max_age_days > 0 and age is not None and age > max_age_days


@dataclass(frozen=True, slots=True)
class Cursor:
    """Where the next page starts: after the row named `key` of the row source named
    `source`, in the list of `scope` and `org`. It names only a row the caller was shown,
    and its row source by name, never by a position a new registry entry would shift."""

    source: str
    key: tuple[str, ...]
    scope: str
    org: str


def encode_cursor(c: Cursor) -> str:
    body = json.dumps({"r": c.source, "k": list(c.key), "s": c.scope, "o": c.org})
    return base64.urlsafe_b64encode(body.encode("utf-8")).decode("ascii").rstrip("=")


def cursor_json(text: str) -> bytes:
    """The JSON a cursor's base64 holds, for its parsed size to be reserved before
    `decode_cursor` parses it; ValueError for text that is not base64."""
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError as e:  # binascii.Error, or a character past ASCII
        raise ValueError("not a cursor") from e


def decode_cursor(body: bytes) -> Cursor:
    """The cursor `encode_cursor` wrote, from the JSON `cursor_json` read; ValueError for
    any other, JSON nested too deeply to parse included."""
    try:
        raw = parse_json(body)
    except ValueError as e:  # not JSON, not UTF-8, or nested too deeply
        raise ValueError("not a cursor") from e
    if not isinstance(raw, dict):
        raise ValueError("not a cursor")
    source, key, scope, org = raw.get("r"), raw.get("k"), raw.get("s"), raw.get("o")
    if (
        not isinstance(source, str)
        or not source
        or not isinstance(key, list)
        or not all(isinstance(k, str) for k in key)
        or not isinstance(scope, str)
        or not isinstance(org, str)
    ):
        raise ValueError("not a cursor")
    return Cursor(source, tuple(key), scope, org)
