"""credentials.list: every credential the caller answers for, cut to its view, with each
one's age and uses and never its value.

The rows come from one row source after another, in a fixed order: each listed entry of
the sealed-column registry, the sources synced through a sync-worker profile, the
read-service connections, the bot keys, the delegations, and the tracker sources (each
merged with its registered password). A page walks them from its cursor and keeps only
what the caller is shown (`server.identity.domain.credentials.listed`), so a row the
view leaves out never shortens a page, is never counted and never names a cursor. A
sealed value is read only to tell which root opens it, and never leaves this module.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, Final

from server.auth import authz, machines, org_view
from server.auth.context import caller_org, current_auth
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.sealed_columns import (
    FEED_REFERENCE,
    NO_FEED_RUN,
    USES_NOTE,
    CredentialKind,
    SealedColumn,
)
from server.core.secrets_at_rest import sealed_at, sealed_root
from server.identity.api.models_credentials import (
    CredentialEntry,
    CredentialHolder,
    CredentialsListInput,
    CredentialsListOutput,
    CredentialUse,
    FeedReference,
    WorkerReference,
)
from server.identity.app.org_admin import one_org
from server.identity.domain import credentials as rules
from server.identity.domain.credentials import Feed, Holder, Reach, Row, Use, View, WorkerRef
from server.identity.store import credentials as store
from server.knowledge.app import source_credentials
from server.operations.base import Role
from server.settings import settings
from server.tracker.app import sources as tracker_sources

log = logging.getLogger(__name__)

# The row sources past the registry's entries, by their index in a cursor.
PROFILES: Final = len(store.ENTRIES)
CONNECTIONS: Final = PROFILES + 1
BOTS: Final = PROFILES + 2
DELEGATIONS: Final = PROFILES + 3
TRACKERS: Final = PROFILES + 4
_ROW_SOURCES: Final = TRACKERS + 1
_KIND_OF: Final[dict[int, CredentialKind]] = {
    PROFILES: "source",
    CONNECTIONS: "read_service_connection",
    BOTS: "bot_key",
    DELEGATIONS: "delegation",
    TRACKERS: "tracker_source",
}
# What names a row source in a credential id, which never comes from a value.
_ID_SOURCE: Final[dict[int, str]] = {
    PROFILES: "sync_worker_profile",
    CONNECTIONS: "read_service_connection",
    BOTS: "bot_key",
    DELEGATIONS: "delegation",
    TRACKERS: "tracker_source",
}
# The holder a use names, for a `holders` filter.
_HOLDER_OF_USE: Final[dict[str, str]] = {
    "source": "source",
    "repository": "repository",
    "registration": "registration",
    "query_history_registration": "query_history_registration",
    "tracker_namespace": "tracker_source",
}
_HOLDER_OF_KIND: Final[dict[str, str]] = {
    "source": "source",
    "push_source": "source",
    "repository": "repository",
    "live_registration": "registration",
    "query_history_registration": "query_history_registration",
    "tracker_source": "tracker_source",
}
_USE_OF_HOLDER: Final[dict[str, Any]] = {
    "source": "source",
    "repository": "repository",
    "registration": "registration",
    "query_history_registration": "query_history_registration",
}
_DEPLOYMENT_REFUSED: Final = "listing every org's credentials needs a platform admin"
_OTHER_ORG: Final = "listing another org's credentials needs a platform admin"
_OTHER_LIST: Final = "the cursor belongs to another list"


def _time(value: object) -> datetime | None:
    """A stored time in aware UTC; None for none, and for the zero time a column holds
    before its first write."""
    at = as_aware_utc(value) if isinstance(value, datetime) else None
    return at if at is not None and at.timestamp() > 0 else None


class _Views:
    """The caller's view of each org a page reaches, each decided once: org-wide for an
    org admin of the org and a platform admin, else the namespaces it administers, each
    asked once of the gate."""

    def __init__(self, auth: Any, platform: bool) -> None:
        self._auth = auth
        self._platform = platform
        self._org_wide: dict[str, Callable[[str], bool] | None] = {}
        self._admin: dict[tuple[str, str], bool] = {}

    async def of(self, org: str, namespaces: Iterable[str]) -> View:
        if self._auth is None:
            return View(org_wide=True, platform=True, admits=lambda _ns: True)
        if not org:
            # A deployment value: its uses name no namespace.
            return View(org_wide=self._platform, platform=self._platform, admits=lambda _: False)
        if authz.org_wide_admin(self._auth, org):
            if org not in self._org_wide:
                seen = await org_view.org_wide_view(self._auth, org)
                self._org_wide[org] = None if seen is None else partial(_admits_org_wide, view=seen)
            return View(org_wide=True, platform=self._platform, admits=self._org_wide[org])
        for ns in namespaces:
            if (org, ns) not in self._admin:
                self._admin[(org, ns)] = await authz.row_in_scope(org, ns, Role.ADMIN)
        return View(
            org_wide=False,
            platform=self._platform,
            admits=lambda ns: self._admin.get((org, ns), False),
        )


def _admits_org_wide(ns: str, *, view: org_view.OrgWideView) -> bool:
    return org_view.admits_org_wide(ns, view)


@dataclass
class _Facts:
    """What several row sources share, each read once a call and only when asked for."""

    org: str | None
    _refs: source_credentials.SourceReferences | None = None

    async def refs(self) -> source_credentials.SourceReferences:
        if self._refs is None:
            self._refs = await source_credentials.references(self.org)
        return self._refs


def _holder(entry: SealedColumn, namespace: str, name: str) -> Holder | None:
    kind = _HOLDER_OF_KIND.get(entry.kind or "")
    if kind is None or not name:
        return None
    return Holder(kind, "" if kind == "tracker_source" else namespace, name)  # type: ignore[arg-type]


def _scope(namespace: str, value: object) -> tuple[Reach, ...]:
    if isinstance(value, str):
        return (Reach(namespace, value),) if value else ()
    if isinstance(value, list | tuple):
        return tuple(Reach(namespace, str(v)) for v in value if str(v))
    return ()


async def _registry_uses(
    entry: SealedColumn, raw: dict[str, Any], facts: _Facts
) -> tuple[Use, ...]:
    org, ns, name = str(raw["org"]), str(raw["namespace"]), str(raw["name"])
    kind = entry.kind
    if kind in ("source", "push_source"):
        found = (await facts.refs()).uses_by_source.get((org, ns, name))
        return (Use("source", ns, name, verified_at=found.verified_at if found else None),)
    if kind == "live_registration":
        return (Use("registration", ns, name, verified_at=_time(raw.get("verified_from"))),)
    if kind in ("repository", "query_history_registration"):
        return (Use(_USE_OF_HOLDER[_HOLDER_OF_KIND[kind]], ns, name),)
    if kind == "connected_account":
        refs = await facts.refs()
        return tuple(
            Use("source", u.namespace, u.name, verified_at=u.verified_at)
            for u in refs.uses_by_connection.get((org, str(raw.get("uses_from") or "")), ())
        )
    if entry.serves and bool(raw.get("serving", True)):
        named = raw["key"][-1] if entry.serves == "sign_in" else entry.serves
        return (Use(entry.serves, "", str(named)),)
    return ()


async def _registry_row(index: int, entry: SealedColumn, raw: dict[str, Any], facts: _Facts) -> Row:
    ns, name = str(raw["namespace"]), str(raw["name"])
    sealed = str(raw.pop("sealed", "") or "")
    start = _time(raw.get("age_from")) if entry.age_from else sealed_at(str(raw["head"]))
    assert entry.kind is not None  # only listed entries are read
    return Row(
        source=index,
        key=tuple(raw["key"]),
        kind=entry.kind,
        org=str(raw["org"]),
        owner_scope=entry.owner_scope,
        namespace=ns if entry.owner_scope == "namespace" else "",
        holder=_holder(entry, ns, name),
        owner=str(raw["owner"]),
        scope=_scope(ns if entry.owner_scope == "namespace" else "", raw.get("scope")),
        uses=await _registry_uses(entry, raw, facts),
        age_start=start,
        root=sealed_root(entry.purpose, sealed) if sealed else None,
    )


def _after(rows: Sequence[Row], after: Sequence[str] | None) -> list[Row]:
    return [r for r in rows if after is None or r.key > tuple(after)]


async def _profile_rows(facts: _Facts) -> list[Row]:
    refs = await facts.refs()
    out = []
    for (org, ns, name), profile in refs.profiles.items():
        use = refs.uses_by_source.get((org, ns, name))
        out.append(
            Row(
                source=PROFILES,
                key=(org, ns, name),
                kind="source",
                org=org,
                owner_scope="namespace",
                namespace=ns,
                holder=Holder("source", ns, name),
                held_by="operator_secret_store",
                reference=WorkerRef(profile.worker_subject, profile.profile_digest),
                scope=_scope(ns, use.kind if use else ""),
                uses=(Use("source", ns, name, verified_at=use.verified_at if use else None),),
            )
        )
    return sorted(out, key=lambda r: r.key)


async def _connection_rows(facts: _Facts) -> list[Row]:
    refs = await facts.refs()
    return [
        Row(
            source=CONNECTIONS,
            key=(c.org, c.connection_id),
            kind="read_service_connection",
            org=c.org,
            owner_scope="org",
            owner=c.owner,
            held_by="operator_secret_store",
            reference=WorkerRef(
                worker_id=c.worker_id, connection_id=c.connection_id, generation=c.generation
            ),
            uses=tuple(
                Use("source", u.namespace, u.name, verified_at=u.verified_at) for u in c.uses
            ),
        )
        for c in refs.connections
    ]


async def _bot_rows(org: str | None) -> list[Row]:
    rows = [
        Row(
            source=BOTS,
            key=(str(r["org"]), str(r["name"])),
            kind="bot_key",
            org=str(r["org"]),
            owner_scope="org",
            owner=str(r["name"]),
            held_by="bot",
            uses=tuple(
                Use("bot_role", str(ns), str(r["name"]), role=str(role))
                for ns, role in r["ns_roles"]
            ),
        )
        for r in await machines.listed()
        if r["active"] and (org is None or r["org"] == org)
    ]
    return sorted(rows, key=lambda r: r.key)


async def _delegation_rows(org: str | None) -> list[Row]:
    out = []
    for r in await store.live_consents(org):
        bot = str(r["bot_id"])
        namespaces = [str(ns) for ns in r["namespaces"]] or [""]
        out.append(
            Row(
                source=DELEGATIONS,
                key=(str(r["org"]), bot, str(r["person_id"]), str(r["consent_id"])),
                kind="delegation",
                org=str(r["org"]),
                owner_scope="org",
                owner=str(r["person_id"] or r["group_name"]),
                uses=tuple(Use("bot", ns, bot) for ns in namespaces),
                age_start=_time(r["granted_at"]),
            )
        )
    return out


def _feed(fact: tracker_sources.CredentialFacts) -> Feed | None:
    if fact.mode != "views":
        return None
    if not fact.feed_read:
        return Feed(FEED_REFERENCE)
    if fact.feed is None:
        return Feed(FEED_REFERENCE, last_run=NO_FEED_RUN)
    ran = fact.feed.get("last_run_at") or ""
    try:
        at = as_aware_utc(datetime.fromisoformat(ran)) if ran else None
    except ValueError:
        at = None
    return Feed(
        FEED_REFERENCE,
        provider=str(fact.feed.get("provider") or ""),
        last_run_at=at,
        ok=fact.feed.get("ok") is True,
        error=str(fact.feed.get("error") or ""),
    )


async def _tracker_rows(org: str | None) -> list[Row]:
    """Each tracker source, merged on (org, name) with its registered password's row."""
    entry = next(s for s in store.sources() if s.entry.kind == "tracker_source")
    registered: dict[tuple[str, str], dict[str, Any]] = {}
    after: tuple[str, ...] | None = None
    while True:
        page = await store.entry_page(entry, org=org, after=after, limit=_REGISTRY_PAGE)
        registered |= {(str(r["org"]), str(r["name"])): r for r in page}
        if len(page) < _REGISTRY_PAGE:
            break
        after = page[-1]["key"]
    facts = {(f.org, f.name): f for f in await tracker_sources.credential_facts(org)}
    out = []
    for key in sorted(set(registered) | set(facts)):
        raw, fact = registered.get(key), facts.get(key)
        sealed = str((raw or {}).pop("sealed", "") or "")
        own = raw is not None or (fact is not None and fact.origin != "config")
        out.append(
            Row(
                source=TRACKERS,
                key=key,
                kind="tracker_source",
                org=key[0],
                owner_scope="org",
                holder=Holder("tracker_source", "", key[1]),
                owner=str((raw or {}).get("owner") or ""),
                held_by="loom" if own else "operator_secret_store",
                feed=_feed(fact) if fact is not None else None,
                scope=_scope("", (raw or {}).get("scope")),
                uses=tuple(
                    Use("tracker_namespace", ns, key[1]) for ns in (fact.namespaces if fact else ())
                ),
                age_start=sealed_at(str(raw["head"])) if raw is not None else None,
                root=sealed_root(entry.entry.purpose, sealed) if sealed else None,
            )
        )
    return out


# Rows of one registry entry read a statement at a time when a page needs every one.
_REGISTRY_PAGE: Final = 500  # not a setting: a bound on one statement of a request


async def _rows_from(
    index: int,
    after: Sequence[str] | None,
    *,
    chunk: int,
    org: str | None,
    facts: _Facts,
    registry: dict[int, store.Source],
) -> AsyncIterator[list[Row]]:
    """The rows of row source `index` past the key `after`, in key order, a chunk at a
    time."""
    if index < PROFILES:
        source = registry[index]
        while True:
            page = await store.entry_page(source, org=org, after=after, limit=chunk)
            yield [await _registry_row(index, source.entry, raw, facts) for raw in page]
            if len(page) < chunk:
                return
            after = page[-1]["key"]
    read: dict[int, Callable[[], Awaitable[list[Row]]]] = {
        PROFILES: partial(_profile_rows, facts),
        CONNECTIONS: partial(_connection_rows, facts),
        BOTS: partial(_bot_rows, org),
        DELEGATIONS: partial(_delegation_rows, org),
        TRACKERS: partial(_tracker_rows, org),
    }
    rows = _after(await read[index](), after)
    for start in range(0, len(rows), chunk):
        yield rows[start : start + chunk]


def _named_holders(row: Row, view: View) -> set[tuple[str, str, str]]:
    """The holders a row as the reader sees it names: the one it was created with, where
    the view holds it, and those its uses name."""
    named = {
        (_HOLDER_OF_USE[u.kind], "" if u.kind == "tracker_namespace" else u.namespace, u.name)
        for u in row.uses
        if u.kind in _HOLDER_OF_USE
    }
    if row.holder is not None and rules.in_view(row.holder.namespace, view):
        named.add((row.holder.kind, row.holder.namespace, row.holder.name))
    return named


def _entry(row: Row, view: View, max_age: int, now: datetime) -> CredentialEntry:
    age = rules.age_days(row.age_start, now)
    # A namespace-owned row reaches a reader through its owning namespace, or else
    # through a use alone, which then names neither that namespace nor its holder.
    owned = row.owner_scope != "namespace" or rules.in_view(row.namespace, view)
    ref = row.reference
    return CredentialEntry(
        credential_id=rules.credential_id(_id_source(row.source), row.key),
        kind=row.kind,
        org=row.org,
        owner_scope=row.owner_scope,
        namespace=row.namespace if owned else "",
        holder=(
            CredentialHolder(
                kind=row.holder.kind, namespace=row.holder.namespace, name=row.holder.name
            )
            if row.holder is not None and owned
            else None
        ),
        owner=row.owner,
        held_by=row.held_by,
        reference=None
        if ref is None
        else WorkerReference(
            worker_subject=ref.worker_subject,
            profile_digest=ref.profile_digest,
            worker_id=ref.worker_id,
            connection_id=ref.connection_id,
            generation=ref.generation,
        ),
        feed=None
        if row.feed is None
        else FeedReference(
            reference=row.feed.reference,
            provider=row.feed.provider,
            last_run_at=row.feed.last_run_at,
            ok=row.feed.ok,
            error=row.feed.error,
            last_run=row.feed.last_run,
        ),
        scope=[r.text for r in row.scope],
        verified_at=rules.verified_at(row),
        sealed_at=row.age_start,
        age_days=age,
        overdue=rules.overdue(age, max_age),
        root=row.root,  # type: ignore[arg-type]
        uses=[
            CredentialUse(kind=u.kind, namespace=u.namespace, name=u.name, role=u.role)
            for u in row.uses
        ],
        uses_total=row.uses_total,
    )


def _id_source(index: int) -> str:
    if index < PROFILES:
        entry = store.ENTRIES[index]
        return f"{entry.table}.{entry.column}"
    return _ID_SOURCE[index]


def _cursor(input: CredentialsListInput, org: str) -> rules.Cursor | None:
    if input.cursor is None:
        return None
    try:
        cursor = rules.decode_cursor(input.cursor)
    except ValueError:
        raise ValidationError("cursor is not a credentials.list cursor") from None
    if cursor.scope != input.scope or cursor.org != org or cursor.index >= _ROW_SOURCES:
        raise ValidationError(_OTHER_LIST)
    return cursor


def _wanted(index: int, input: CredentialsListInput, registry: dict[int, store.Source]) -> bool:
    """Whether row source `index` is read for this call: present under the store
    authority in force, of a kind asked for, and holding no deployment value unless the
    whole deployment's list is."""
    kind: CredentialKind | None
    if index < PROFILES:
        source = registry.get(index)
        if source is None or source.entry.kind == "tracker_source":
            return False
        kind = source.entry.kind
        if source.entry.owner_scope == "deployment" and input.scope != "deployment":
            return False
    else:
        kind = _KIND_OF[index]
    return not input.kinds or kind in input.kinds


async def handle_credentials_list(input: CredentialsListInput) -> CredentialsListOutput:
    started = time.monotonic()
    auth = current_auth()
    org = input.org or caller_org(auth) or ""
    one_org(org)
    platform = auth is None or authz.is_platform_admin(auth)
    if input.scope == "deployment" and not platform:
        raise AuthInsufficientError(_DEPLOYMENT_REFUSED)
    if auth is not None and not platform and org != auth.org:
        raise AuthInsufficientError(_OTHER_ORG)
    cursor = _cursor(input, org)
    max_age = int(settings.credential_max_age_days)
    now = utc_now()
    read_org = None if input.scope == "deployment" else org
    views = _Views(auth, platform)
    facts = _Facts(read_org)
    registry = {s.index: s for s in store.sources()}
    holders = {(h.kind, h.namespace, h.name) for h in input.holders}
    kept: list[tuple[int, tuple[str, ...], CredentialEntry]] = []
    first = cursor.index if cursor is not None else 0
    for index in range(first, _ROW_SOURCES):
        if len(kept) > input.limit:
            break
        if not _wanted(index, input, registry):
            continue
        after = cursor.key if cursor is not None and index == cursor.index else None
        async for chunk in _rows_from(
            index, after, chunk=input.limit + 1, org=read_org, facts=facts, registry=registry
        ):
            for row in chunk:
                view = await views.of(row.org, rules.namespaces_of(row))
                if not rules.listed(row, view):
                    continue
                seen = rules.cut_uses(row, view)
                if holders and not holders & _named_holders(seen, view):
                    continue
                entry = _entry(seen, view, max_age, now)
                if input.overdue_only and not entry.overdue:
                    continue
                kept.append((index, row.key, entry))
                if len(kept) > input.limit:
                    break
            if len(kept) > input.limit:
                break
    page = kept[: input.limit]
    next_cursor = None
    if len(kept) > input.limit:
        index, key, _ = page[-1]
        next_cursor = rules.encode_cursor(rules.Cursor(index, key, input.scope, org))
    log.info(
        "credentials.list org=%s scope=%s rows=%d duration_ms=%d",
        org,
        input.scope,
        len(page),
        int((time.monotonic() - started) * 1000),
    )
    return CredentialsListOutput(
        credentials=[e for _, _, e in page],
        next_cursor=next_cursor,
        max_age_days=max_age,
        uses_note=USES_NOTE,
        as_of=now,
    )
