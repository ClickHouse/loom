"""credentials.list: every credential the caller answers for, cut to its view, with each
one's age and uses and never its value.

The rows come from one row source after another, in a fixed order: each listed entry of
the sealed-column registry, the sources synced through a sync-worker profile, the
read-service connections, the bot keys, the delegations, and the tracker sources (each
merged with its registered password). A page walks them from its cursor and keeps only
what the caller is shown (`server.identity.domain.credentials.listed`), so a row the
view leaves out never shortens a page, is never counted and never names a cursor. A
`holders` call reads the named holders' rows alone, by their namespace and name, and skips
every row source whose rows name no holder. A sealed value is read only to tell which root
opens it, once its row is shown, and never leaves this module.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Any, Final

from server.auth import authz, consent, fail_closed, machines, org_view
from server.auth.context import caller_org, current_auth
from server.core import admission, pg
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.sealed_columns import (
    FEED_REFERENCE,
    NO_FEED_RUN,
    USES_NOTE,
    CredentialKind,
    SealedColumn,
)
from server.core.secrets_at_rest import Root, RootKeys, root_keys, sealed_root, sealing_state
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
from server.identity.domain.credentials import (
    Feed,
    Holder,
    HolderKind,
    Reach,
    Row,
    Use,
    UseKind,
    View,
    WorkerRef,
)
from server.identity.store import credentials as store
from server.knowledge.app import source_credentials
from server.operations.base import Role
from server.settings import settings
from server.tracker.app import sources as tracker_sources

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _RowSource:
    """One source of rows, in the order a page walks them. `name` names it in a credential
    id and a cursor, never a position, which a new registry entry would shift between the
    two builds of a rolling upgrade; `key_len` is the length of its rows' keys."""

    name: str
    kind: CredentialKind
    key_len: int
    registry: store.Source | None = None  # a registry entry's, read a page at a time


# The row sources past the registry's entries, each read whole.
PROFILES: Final = _RowSource("sync_worker_profile", "source", 3)
CONNECTIONS: Final = _RowSource("read_service_connection", "read_service_connection", 3)
BOTS: Final = _RowSource("bot_key", "bot_key", 2)
DELEGATIONS: Final = _RowSource("delegation", "delegation", 4)
TRACKERS: Final = _RowSource("tracker_source", "tracker_source", 2)
# The holder a use names, for a `holders` filter.
_HOLDER_OF_USE: Final[dict[UseKind, HolderKind]] = {
    "source": "source",
    "repository": "repository",
    "registration": "registration",
    "query_history_registration": "query_history_registration",
    "tracker_namespace": "tracker_source",
}
_HOLDER_OF_KIND: Final[dict[CredentialKind, HolderKind]] = {
    "source": "source",
    "push_source": "source",
    "repository": "repository",
    "live_registration": "registration",
    "query_history_registration": "query_history_registration",
    "tracker_source": "tracker_source",
}
# The kinds whose rows name sources by their uses alone, and need every source's uses.
_USED_BY_SOURCES: Final[frozenset[CredentialKind]] = frozenset(
    {"connected_account", "read_service_connection"}
)
# The holder kind a row of each kind can name, as its own holder or by a use: a row of any
# other kind names no holder, so a `holders` call never reads it.
_NAMES_HOLDER: Final[dict[CredentialKind, HolderKind]] = {
    **_HOLDER_OF_KIND,
    "connected_account": "source",
    "read_service_connection": "source",
}
# Rows of one registry entry, or consents, one statement reads: at least this many for a
# page, and this many at a time where a page needs every one.
_REGISTRY_PAGE: Final = 500  # not a setting: a bound on one statement of a request
_DEPLOYMENT_REFUSED: Final = (
    "the deployment's credentials are listed by /v1/admin/credentials.list, for a platform admin"
)
_OTHER_ORG: Final = "listing another org's credentials needs an org admin of that org"
_OTHER_LIST: Final = "the cursor belongs to another list"
_NOT_A_CURSOR: Final = "cursor is not a credentials.list cursor"


def _of_entry(source: store.Source) -> _RowSource:
    entry = source.entry
    assert entry.kind is not None  # only listed entries are read
    return _RowSource(f"{entry.table}.{entry.column}", entry.kind, len(entry.key), source)


def _row_sources() -> list[_RowSource]:
    """Every row source under the store authority in force, in walk order: the registry's
    entries but the tracker sources' passwords, which merge into their tracker rows, then
    the rows read whole."""
    registry = [_of_entry(s) for s in store.sources() if s.entry.kind != "tracker_source"]
    return [*registry, PROFILES, CONNECTIONS, BOTS, DELEGATIONS, TRACKERS]


class _Views:
    """The caller's view of each org a page reaches, each decided once: org-wide for an org
    admin of the org, else the namespaces it administers, each asked once of the gate."""

    def __init__(self, auth: Any, platform: bool) -> None:
        self._auth = auth
        self._platform = platform
        self._seen: dict[str, org_view.OrgWideView | None] = {}
        self._wide: dict[str, View] = {}
        self._admin: dict[tuple[str, str], bool] = {}

    def org_wide(self, org: str) -> bool:
        """Whether the caller reads `org` by its org-wide view: as an org admin of it."""
        return self._auth is not None and authz.org_reach(self._auth, org)

    async def seen(self, org: str) -> org_view.OrgWideView | None:
        """The caller's org-wide view of `org`; None when it cannot be told, or a read it
        needs failed and cut it. Either marks the answer the server's: a view of None where
        the read that made it None failed (`context.restricted_hidden`,
        `context.repositories_hidden`), a cut one here."""
        if org not in self._seen:
            view, cut = await org_view.org_wide_view_read(self._auth, org)
            if cut:
                fail_closed.note_answered_unverified()
            self._seen[org] = None if cut else view
        return self._seen[org]

    async def of(self, org: str, namespaces: Iterable[str]) -> View:
        if self._auth is None:
            return View(org_wide=True, platform=True, admits=lambda _ns: True)
        if not org:
            # A deployment value: its uses name no namespace.
            return View(org_wide=self._platform, platform=self._platform, admits=lambda _: False)
        if self.org_wide(org):
            if org not in self._wide:
                seen = await self.seen(org)
                self._wide[org] = View(
                    org_wide=True,
                    platform=self._platform,
                    admits=None if seen is None else lambda ns: org_view.admits_org_wide(ns, seen),
                )
            return self._wide[org]
        for ns in namespaces:
            if (org, ns) not in self._admin:
                self._admin[(org, ns)] = await authz.row_in_scope(org, ns, Role.ADMIN)
        return View(
            org_wide=False,
            platform=self._platform,
            admits=lambda ns: self._admin.get((org, ns), False),
        )


@dataclass(frozen=True, slots=True)
class _Sealed:
    """A row's stored value, read only to tell which root opens it once the row is shown;
    it reaches no row, answer or log."""

    purpose: str
    value: str = field(repr=False)


class _Roots:
    """Which root opens each value a page shows, each purpose's keys derived once a call."""

    def __init__(self) -> None:
        self._keys: dict[str, RootKeys] = {}

    def of(self, sealed: _Sealed | None) -> Root | None:
        """The root `sealed` opens under; None for no value, and for one no held root opens
        while the key manager has not unwrapped the sealing root, which may hold it: an
        outage must not read as a credential to enter again."""
        if sealed is None:
            return None
        keys = self._keys.get(sealed.purpose)
        if keys is None:
            keys = self._keys[sealed.purpose] = root_keys(sealed.purpose)
        root = sealed_root(sealed.purpose, sealed.value, keys)
        return None if root == "none" and sealing_state() == "unavailable" else root


# A row as read, with the value its root is told from; the value is None for a row Loom
# holds no value of.
_Read = tuple[Row, _Sealed | None]


@dataclass
class _Facts:
    """What several row sources share, each read once a call and only when asked for.
    `sources` names the (namespace, name) sources a `holders` call reads, when none of
    its rows needs every source's uses; None reads every active source."""

    org: str | None
    sources: frozenset[tuple[str, str]] | None = None
    _refs: source_credentials.SourceReferences | None = None

    async def refs(self) -> source_credentials.SourceReferences:
        if self._refs is None:
            self._refs = await source_credentials.references(self.org, named=self.sources)
        return self._refs


def _holder(entry: SealedColumn, namespace: str, name: str) -> Holder | None:
    kind = _HOLDER_OF_KIND.get(entry.kind) if entry.kind else None
    if kind is None or not name:
        return None
    return Holder(kind, "" if kind == "tracker_source" else namespace, name)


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
        verified = rules.stored_time(raw.get("verified_from"))
        return (Use("registration", ns, name, verified_at=verified),)
    if kind == "repository" or kind == "query_history_registration":
        return (Use(kind, ns, name),)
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


def _sealed(entry: SealedColumn, raw: dict[str, Any]) -> _Sealed | None:
    value = str(raw.pop("sealed", "") or "")
    return _Sealed(entry.purpose, value) if value else None


async def _registry_row(
    source: str, entry: SealedColumn, raw: dict[str, Any], facts: _Facts
) -> _Read:
    ns, name = str(raw["namespace"]), str(raw["name"])
    sealed = _sealed(entry, raw)
    assert entry.kind is not None  # only listed entries are read
    row = Row(
        source=source,
        key=tuple(raw["key"]),
        kind=entry.kind,
        org=str(raw["org"]),
        owner_scope=entry.owner_scope,
        namespace=ns if entry.owner_scope == "namespace" else "",
        holder=_holder(entry, ns, name),
        owner=str(raw["owner"]),
        scope=_scope(ns if entry.owner_scope == "namespace" else "", raw.get("scope")),
        uses=await _registry_uses(entry, raw, facts),
        age_start=rules.age_start(entry, raw),
    )
    return row, sealed


async def _profile_rows(facts: _Facts) -> list[Row]:
    refs = await facts.refs()
    out = []
    for (org, ns, name), profile in refs.profiles.items():
        use = refs.uses_by_source.get((org, ns, name))
        out.append(
            Row(
                source=PROFILES.name,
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
    """Each read-service connection, owned by the collection its account was made in, or
    for one an operator wrote, by the collection of the sources that name it: an org admin
    is listed only one its view holds."""
    refs = await facts.refs()
    return [
        Row(
            source=CONNECTIONS.name,
            key=(c.org, c.namespace, c.connection_id),
            kind="read_service_connection",
            org=c.org,
            owner_scope="namespace",
            namespace=c.namespace,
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
            source=BOTS.name,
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


def _delegation_row(c: consent.Consent) -> Row:
    return Row(
        source=DELEGATIONS.name,
        key=(c.org, c.bot, c.person, c.consent_id),
        kind="delegation",
        org=c.org,
        owner_scope="org",
        owner=c.person,
        uses=tuple(Use("bot", ns, c.bot) for ns in c.namespaces),
        age_start=c.granted_at,
    )


async def _delegation_rows(org: str | None, views: _Views) -> list[Row]:
    """Each live consent of `org` (every org's with None), read as `delegation.list` reads
    it: for an org-wide reader, those on a namespace its view holds, and none while that
    view cannot be told; for a namespace admin, every one, which `rules.listed` cuts."""
    out = []
    for one in [org] if org is not None else await consent.live_orgs():
        view = None  # every consent of the org
        if views.org_wide(one):
            view = await views.seen(one)
            if view is None:
                continue
        after = ("", "", "")
        while True:
            found, more = await consent.listing(
                one, persons=None, view=view, after=after, limit=_REGISTRY_PAGE
            )
            out += [_delegation_row(c) for c in found]
            if not more:
                break
            last = found[-1]
            after = (last.bot, last.person, last.consent_id)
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


async def _tracker_rows(org: str | None, named: Sequence[tuple[str, str]]) -> list[_Read]:
    """Each tracker source, merged on (org, name) with its registered password's row; with
    `named` ('', name) holders, those alone."""
    entry = next(s for s in store.sources() if s.entry.kind == "tracker_source")
    registered: dict[tuple[str, str], dict[str, Any]] = {}
    after: tuple[str, ...] | None = None
    while True:
        page = await store.entry_page(
            entry, org=org, after=after, limit=_REGISTRY_PAGE, named=named
        )
        registered |= {(str(r["org"]), str(r["name"])): r for r in page}
        if len(page) < _REGISTRY_PAGE:
            break
        after = page[-1]["key"]
    names = {name for _, name in named} if named else None
    facts = {(f.org, f.name): f for f in await tracker_sources.credential_facts(org, names)}
    out = []
    for key in sorted(set(registered) | set(facts)):
        raw, fact = registered.get(key), facts.get(key)
        own = raw is not None or (fact is not None and fact.origin != "config")
        row = Row(
            source=TRACKERS.name,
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
            age_start=rules.age_start(entry.entry, raw) if raw is not None else None,
        )
        out.append((row, _sealed(entry.entry, raw) if raw is not None else None))
    return out


def _named_of(
    source: _RowSource, holders: Iterable[tuple[HolderKind, str, str]]
) -> list[tuple[str, str]]:
    """The (namespace, name) of each holder a call names of the kind `source`'s rows are
    created with; none for a row source whose rows have no holder."""
    kind = _HOLDER_OF_KIND.get(source.kind)
    return [] if kind is None else [(ns, name) for held, ns, name in holders if held == kind]


async def _rows_from(
    source: _RowSource,
    after: Sequence[str] | None,
    *,
    chunk: int,
    org: str | None,
    holders: frozenset[tuple[HolderKind, str, str]],
    facts: _Facts,
    views: _Views,
) -> AsyncIterator[list[_Read]]:
    """The rows of `source` past the key `after`, in key order, a chunk at a time; for a
    `holders` call, a registry entry's and the tracker sources' of the named holders alone,
    read by name."""
    named = _named_of(source, holders)
    if source.registry is not None:
        entry = source.registry
        while True:
            page = await store.entry_page(entry, org=org, after=after, limit=chunk, named=named)
            yield [await _registry_row(source.name, entry.entry, raw, facts) for raw in page]
            if len(page) < chunk:
                return
            after = page[-1]["key"]
    bound = () if after is None else tuple(after)
    if source.name == TRACKERS.name:
        rows = [r for r in await _tracker_rows(org, named) if r[0].key > bound]
    else:
        read: dict[str, Callable[[], Awaitable[list[Row]]]] = {
            PROFILES.name: partial(_profile_rows, facts),
            CONNECTIONS.name: partial(_connection_rows, facts),
            BOTS.name: partial(_bot_rows, org),
            DELEGATIONS.name: partial(_delegation_rows, org, views),
        }
        rows = [(r, None) for r in await read[source.name]() if r.key > bound]
    for start in range(0, len(rows), chunk):
        yield rows[start : start + chunk]


def _named_holders(row: Row, view: View | None = None) -> set[tuple[HolderKind, str, str]]:
    """The holders a row names: those its uses name, and the one it was created with where
    the view holds it. With no view, every one the row may name before its cut, which only
    removes: a row that names none of a call's holders then is passed over unasked."""
    named = {
        (_HOLDER_OF_USE[u.kind], "" if u.kind == "tracker_namespace" else u.namespace, u.name)
        for u in row.uses
        if u.kind in _HOLDER_OF_USE
    }
    if row.holder is not None and (view is None or rules.in_view(row.holder.namespace, view)):
        named.add((row.holder.kind, row.holder.namespace, row.holder.name))
    return named


def _entry(row: Row, view: View, max_age: int, now: datetime, root: Root | None) -> CredentialEntry:
    age = rules.age_days(row.age_start, now)
    # A namespace-owned row reaches a reader through its owning namespace, or else
    # through a use alone, which then names neither that namespace nor its holder.
    owned = row.owner_scope != "namespace" or rules.in_view(row.namespace, view)
    ref = row.reference
    return CredentialEntry(
        credential_id=rules.credential_id(row.source, row.key),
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
        root=root,
        uses=[
            CredentialUse(kind=u.kind, namespace=u.namespace, name=u.name, role=u.role)
            for u in row.uses
        ],
        uses_total=row.uses_total,
    )


def _cursor(
    input: CredentialsListInput, org: str, sources: Sequence[_RowSource]
) -> tuple[int, rules.Cursor] | None:
    """The cursor sent, with the position of its row source in `sources`; 422 for text no
    cursor is, for a cursor of another list or of a row source this build does not read,
    and for a key of another length than its row source's or one Postgres cannot hold.
    Its JSON's parsed size is reserved before it is parsed."""
    if input.cursor is None:
        return None
    try:
        body = rules.cursor_json(input.cursor)
        admission.reserve_inner_json(body)
        cursor = rules.decode_cursor(body)
    except ValueError:
        raise ValidationError(_NOT_A_CURSOR) from None
    at = next((i for i, s in enumerate(sources) if s.name == cursor.source), None)
    if cursor.scope != input.scope or cursor.org != org or at is None:
        raise ValidationError(_OTHER_LIST)
    source = sources[at]
    if len(cursor.key) != source.key_len:
        raise ValidationError(_NOT_A_CURSOR)
    # Postgres refuses an argument holding a NUL or a lone surrogate, which no stored key
    # holds: 422, not the statement's refusal.
    if source.registry is not None and source.registry.on_pg and pg.unstorable(cursor.key):
        raise ValidationError(_NOT_A_CURSOR)
    return at, cursor


def _refuse_unstorable(org: str, holders: Sequence[CredentialHolder]) -> None:
    """With a source read on Postgres, 422 naming `org` or the first holder field it reads
    that Postgres cannot store: never its 500, nor a name dropped, which widens the read."""
    on_pg = [s for s in store.sources() if s.on_pg]
    if not on_pg:
        return
    held = {_HOLDER_OF_KIND[s.entry.kind] for s in on_pg if s.entry.kind in _HOLDER_OF_KIND}
    names = {
        f"holders[{i}].{field}": getattr(holder, field)
        for i, holder in enumerate(holders)
        if holder.kind in held
        for field in ("namespace", "name")
    }
    pg.refuse_unstorable({"org": org, **names})


def _wanted(
    source: _RowSource,
    input: CredentialsListInput,
    holders: frozenset[tuple[HolderKind, str, str]],
    org_wide: bool,
) -> bool:
    """Whether `source` is read for this call: of a kind asked for, holding deployment
    values exactly when the deployment's list is asked for (a platform admin's, which reads
    no org's own rows), no bot key for a caller with no org-wide view (which is never shown
    one), and for a `holders` call, a row source whose rows can name one of its holders."""
    entry = source.registry.entry if source.registry is not None else None
    deployment = entry is not None and entry.owner_scope == "deployment"
    if deployment != (input.scope == "deployment"):
        return False
    if input.kinds and source.kind not in input.kinds:
        return False
    if source.kind == "bot_key" and not org_wide:
        return False
    held = _NAMES_HOLDER.get(source.kind)
    return not holders or any(kind == held for kind, _, _ in holders)


async def handle_credentials_list(
    input: CredentialsListInput, *, platform: bool = False
) -> CredentialsListOutput:
    """The op's answer; with `platform`, the deployment's own rows alone, for the caller
    `/v1/admin/credentials.list` admitted (`require_admin`), which alone sends the
    deployment scope."""
    started = time.monotonic()
    auth = current_auth()
    org = input.org or caller_org(auth) or ""
    one_org(org)
    if input.scope == "deployment" and not platform:
        raise AuthInsufficientError(_DEPLOYMENT_REFUSED)
    if auth is not None and not platform and org != auth.org:
        raise AuthInsufficientError(_OTHER_ORG)
    _refuse_unstorable(org, input.holders)
    sources = _row_sources()
    first, cursor = _cursor(input, org, sources) or (0, None)
    max_age = int(settings.credential_max_age_days)
    now = utc_now()
    read_org = None if input.scope == "deployment" else org
    views = _Views(auth, platform)
    holders = frozenset((h.kind, h.namespace, h.name) for h in input.holders)
    org_wide = auth is None or views.org_wide(org)
    read = [s for s in sources[first:] if _wanted(s, input, holders, org_wide)]
    # A `holders` call reads the uses of the sources it names alone, unless a row it reads
    # lists every source that uses it.
    named = None
    if holders and not any(s.kind in _USED_BY_SOURCES for s in read):
        named = frozenset((ns, name) for kind, ns, name in holders if kind == "source")
    facts = _Facts(read_org, named)
    roots = _Roots()
    # Each row kept as its reader sees it, with that view and its value: the look-ahead row
    # past the page is never built, and its root never told.
    kept: list[tuple[Row, View, _Sealed | None]] = []
    for source in read:
        if len(kept) > input.limit:
            break
        after = cursor.key if cursor is not None and source.name == cursor.source else None
        # At least a registry page a statement, so a call that keeps few of the rows it
        # reads issues few statements.
        async for chunk in _rows_from(
            source,
            after,
            chunk=max(input.limit + 1, _REGISTRY_PAGE),
            org=read_org,
            holders=holders,
            facts=facts,
            views=views,
        ):
            for row, sealed in chunk:
                # A row naming none of the holders asked for even uncut is passed over
                # before its view is asked, so a section's call asks no namespace it need not.
                if holders and not holders & _named_holders(row):
                    continue
                view = await views.of(row.org, rules.namespaces_of(row))
                if not rules.listed(row, view):
                    continue
                seen = rules.cut_uses(row, view)
                if holders and not holders & _named_holders(seen, view):
                    continue
                if input.overdue_only and not rules.overdue(
                    rules.age_days(seen.age_start, now), max_age
                ):
                    continue
                kept.append((seen, view, sealed))
                if len(kept) > input.limit:
                    break
            if len(kept) > input.limit:
                break
    page = kept[: input.limit]
    next_cursor = None
    if len(kept) > input.limit:
        last = page[-1][0]
        next_cursor = rules.encode_cursor(rules.Cursor(last.source, last.key, input.scope, org))
    log.info(
        "credentials.list org=%s scope=%s rows=%d duration_ms=%d",
        org,
        input.scope,
        len(page),
        int((time.monotonic() - started) * 1000),
    )
    return CredentialsListOutput(
        credentials=[
            _entry(row, view, max_age, now, roots.of(sealed)) for row, view, sealed in page
        ],
        next_cursor=next_cursor,
        max_age_days=max_age,
        uses_note=USES_NOTE,
        as_of=now,
    )
