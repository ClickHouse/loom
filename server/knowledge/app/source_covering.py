"""Covering: a person's connected source stores no item that an active central source of
the same upstream tenant holds while that central copy admits the person, and an add of
a tenant already registered warns, but for a chat source, whose sources of one team each
read the channels they name (docs/architecture/document-sources.md, "Covered items and
duplicate registrations").

A source's tenant (`tenant_key`) is `<kind>:<tenant id>`: the tenant its upstream reports
to the credential (a page store's workspace, a tracker's organization, a chat workspace's
team, a meeting store's account), never the credential's subject, so two credentials of
one tenant name one tenant.
A source holding its own credential asks its upstream once and keeps the answer in its
options (`shared_tenant`). A connected source keeps its tenant in its own sync state: a
page store's is the workspace its owner's connection was granted in, read from the
connection; a tracker's, which reads projects alone, is its organization, asked of the
upstream with the token its project turn already holds (`prefetch`) once the org
registers a central source of its kind, so covering never refreshes a connection. A kind
that reports no tenant has none, and nothing covers or warns for it.

A connected source's turn binds a `Cover` (`cover_for`, `bound`). Before an item is
fetched, `sync_item` asks it whether a central copy covers the item: a central source of
the tenant, holding its own credential, holds a live copy at the item's address, and its
permission check admits the source's owner as the pass reads it, with no request auth
(the owner is not calling). Every reader of a copy reads its namespace, so the owner's
own grants must give them at least viewer there (`sharing.person_role`). A
collection-wide copy then admits the owner while a read of its namespace serves it: a
native source set to withhold serves nothing while its deletion clock is past its bound
or unknown (`copy_freshness.withheld`). A per-item copy admits an owner whom its list
names by a spelling the directory ties to them (`aliases.aliases_of`) while its source's
listing is within the permission bound. An observed copy admits an owner its presenter
set names while the owner's own presenter row on its source is presenting with a complete
listing within that bound. A group, a domain or a link share admits no owner
here, so such an item stays the owner's own. A read that fails covers nothing that pass:
the owner keeps their copy. A covered item is not fetched, the turn counts it, and its
stored copy is retired after the listing, a page at a time within the pass bound
(`Cover.left`); the check runs again every pass, so an item the central copy retires or
stops admitting the owner to is stored at the next one. A turn decides the addresses of
each listing page it holds before handling them (`prefetch`), in as few statements as a
parameter carries for every central copy together; an address it did not name is decided
alone.

An observed source's listing pass builds a cover too (`cover_for`) and hands it to
`observed_listing.run_pass`, binding none, so a sync step that reads `current` counts no
item twice: a collection-wide source of its tenant in its own collection covers its items
for every presenter, since each of them reads that collection, so the pass stores no copy
of an item that source holds and retires one stored before.
"""

from __future__ import annotations

import itertools
import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from server.auth import aliases, authz, sharing
from server.clients import linear, notion, recording
from server.clients._checked_access import Credential
from server.core import ch_params
from server.core.ch import decision_reads, sequential_reads
from server.core.diagnostics import private_work
from server.core.logging_config import log_value
from server.knowledge.api.models_sources import (
    ALREADY_REGISTERED,
    KnowledgeSourceRegistration,
    KnowledgeSourceWarning,
)
from server.knowledge.app import copy_freshness, mirror_readiness, source_access
from server.knowledge.domain import access_list, observed
from server.knowledge.domain.connected_accounts import source_matches
from server.knowledge.domain.document_access import fresh
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    TENANT_KEY,
    KnowledgeSource,
    copy_tag,
    is_observed,
    is_worker_source,
    mirror_synced,
    mirror_uri_suffix,
    stored_uri,
)
from server.knowledge.store import connected_accounts as account_store
from server.knowledge.store import presenters as presenter_store
from server.knowledge.store import source_access as access_store
from server.knowledge.store import sources as source_store
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger("loom.knowledge.source_covering")

# The kinds whose upstream reports a tenant: a chat source's in its config, a meeting
# store's account in the credential itself, the others asked of the upstream with the
# source's credential.
TENANT_KINDS = frozenset({"notion", "linear", "slack", "recording"})
# Addresses one covering decision asks about together.
PAGE = 500  # not a setting: a bound on one decision's reads
# The kinds whose sources of one tenant each read the channels they name
# (`slack_sources`): a second one is no duplicate, so its add warns of none, and the items
# two of them both hold are still counted (`overlap`).
_CHANNEL_KINDS = frozenset({"slack"})
# The sync-state key of the items a connected turn left to a central copy: replaced by
# each turn that handled every listed item, as `knowledge.source.inspect` shows it.
COVERED_KEY = "covered"
# The sync-state key of a connected source's tenant, once known.
TENANT_STATE = TENANT_KEY
_CURRENT: ContextVar[Cover | None] = ContextVar("source_cover", default=None)


async def tenant_id(kind: str, credential: Credential, config: dict[str, Any]) -> str:
    """The tenant the upstream reports to `credential`: a chat source's team from its
    `config`, a meeting store's account from the credential, a page store's workspace, a
    tracker's organization; '' for a kind that reports none. An upstream refusal, and a
    meeting store credential that does not read, raise."""
    if kind == "slack":
        return str(config.get("team_id") or "")
    if kind == "recording":
        return recording.tenant_key(credential) if isinstance(credential, str) else ""
    if kind == "notion":
        return await notion.workspace_id(credential)
    if kind == "linear":
        return await linear.organization_id(credential)
    return ""


def key_of(kind: str, tenant: str) -> str:
    """The tenant key of `tenant`, a tenant id of `kind`; '' for no tenant. A page store's
    workspace id is spelled without dashes and in lower case, as each of its answers may
    spell it either way."""
    if kind == "notion":
        tenant = tenant.replace("-", "").lower()
    return f"{kind}:{tenant}" if tenant else ""


async def shared_tenant(src: KnowledgeSource, *, deadline: float) -> str:
    """The tenant key of `src`, a source holding its own credential: the one its options
    keep, else its kind's answer for its credential, opened by `deadline` (monotonic); ''
    for any other source and a kind that reports none. Called inside a draw scope the
    caller opens. An upstream refusal raises."""
    if src.tenant_key or src.kind not in TENANT_KINDS or src.credential_mode != "shared":
        return src.tenant_key
    credential: Credential = ""
    if src.kind != "slack":
        from server.knowledge.app import sources as source_ops  # it imports this module

        credential = await source_ops.credential_for(src, deadline=deadline)
    return key_of(src.kind, await tenant_id(src.kind, credential, src.config))


async def connected_tenant(src: KnowledgeSource, detail: dict[str, Any]) -> str:
    """The tenant key of `src`, a connected source, as far as it is known before its turn
    asks the upstream: the one its sync-state `detail` keeps, else a page store's
    workspace its owner's connection was granted in; '' otherwise. A failed read raises."""
    kept = detail.get(TENANT_STATE)
    if isinstance(kept, str) and kept:
        return kept
    if src.kind != "notion":
        return ""
    account = await account_store.get(src.org, src.owner_subject, src.kind)
    if account is None or not source_matches(
        account,
        org=src.org,
        owner=src.owner_subject,
        kind=src.kind,
        connection_id=src.connection_id,
    ):
        return ""
    return key_of(src.kind, account.workspace_id)


def central(src: KnowledgeSource) -> bool:
    """Whether `src` is a central copy of its tenant: a source holding its own credential
    whose copies are read collection-wide in its namespace, or per item in the namespace's
    mirror where the sync writes them."""
    if src.credential_mode != "shared" or is_worker_source(src):
        return False
    return src.access == NAMESPACE_ACCESS or mirror_synced(src)


async def tenant_registrations(org: str, tenant: str) -> list[KnowledgeSource]:
    """The org's active central registrations of `tenant` (`central`), by namespace and
    name: one statement over the org's sources of the tenant's kind that hold their own
    credential."""
    if not tenant:
        return []
    found = await source_store.shared_sources_of(org, (tenant.partition(":")[0],))
    return [s for s in found if s.tenant_key == tenant and central(s)]


def duplicable(src: KnowledgeSource) -> bool:
    """Whether `src` is a registration another of its tenant duplicates: a central one
    (`central`) whose tenant is known, of a kind other than a chat's, whose sources of one
    team each read the channels they name (`_CHANNEL_KINDS`)."""
    return bool(src.tenant_key) and src.kind not in _CHANNEL_KINDS and central(src)


async def duplicates(org: str) -> dict[str, list[KnowledgeSource]]:
    """The org's tenants that more than one active registration holds (`duplicable`),
    each with its registrations by namespace and name: one statement over the org's
    sources of the kinds that report a tenant that hold their own credential."""
    kinds = sorted(TENANT_KINDS - _CHANNEL_KINDS)
    held: dict[str, list[KnowledgeSource]] = {}
    for src in await source_store.shared_sources_of(org, kinds):
        if duplicable(src):
            held.setdefault(src.tenant_key, []).append(src)
    return {tenant: regs for tenant, regs in held.items() if len(regs) > 1}


async def warning_for(org: str, tenant: str) -> KnowledgeSourceWarning | None:
    """The `already_registered` warning of an add of `tenant`, None when no active
    registration in a namespace the caller reads holds it or its kind reads channels
    (`_CHANNEL_KINDS`): each such registration by its namespace and name. A registration
    in a namespace the caller does not read is neither named nor counted, so the answer,
    warning or none, tells nothing of it."""
    if tenant.partition(":")[0] in _CHANNEL_KINDS:
        return None
    others = await tenant_registrations(org, tenant)
    if not others:
        return None
    readable = set(
        await authz.readable_among(
            org, [s.namespace for s in others], unverified="source_registrations_unverified"
        )
    )
    named = [s for s in others if s.namespace in readable]
    if not named:
        return None
    words = [f"{s.namespace}/{s.name}" for s in named]
    return KnowledgeSourceWarning(
        code=ALREADY_REGISTERED,
        message=f"this upstream is already registered as {', '.join(words)}; adding it stores "
        "it all the same, and duplicate_reason records why both are kept",
        registrations=[
            KnowledgeSourceRegistration(namespace=s.namespace, name=s.name) for s in named
        ],
    )


@dataclass(frozen=True, slots=True)
class _Central:
    """A central source whose copies the cover reads: where they live, whether its list
    decides each item (`per_item`), and whether that list names a presenter set
    (`observed`)."""

    src: KnowledgeSource
    home: str
    per_item: bool
    observed: bool = False


class Cover:
    """The covering decisions of one connected turn or one observed listing pass: each
    copy address of its source, bound by its `mirror_uri`, covered or not, how many items
    it skipped, and the stored copies of those items, which a connected turn retires
    after its listing (`left`). Its tenant's central copies are read once, at its first
    decision (`_load`); `tenant` is '' until known, and `registrations`, the tenant's
    central registrations (`tenant_registrations`) that read found, which the turn's
    overlap count reuses, None until it ran and when it failed."""

    def __init__(self, src: KnowledgeSource, tenant: str) -> None:
        self.src = src
        self.tenant = tenant
        self.registrations: list[KnowledgeSource] | None = None
        self._centrals: list[_Central] | None = None
        self._spellings: frozenset[str] = frozenset()
        # The spellings presenter sets name the owner by, once an observed central copy
        # may cover (`_presented`).
        self._presenter_spellings: tuple[str, ...] = ()
        self._held = copy_freshness.Withheld()
        self._suffix = mirror_uri_suffix(src.source_id)
        self._decided: dict[str, bool] = {}
        self.covered = 0
        self.left: list[str] = []

    async def prefetch(self, uris: Iterable[str], *, credential: Credential = "") -> None:
        """Decide the undecided copy addresses of `uris`, a page at a time; `credential`,
        the token the turn holds, asks the upstream for a tenant not yet known."""
        await self._load(credential)
        if not self._centrals:
            return
        todo = [u for u in dict.fromkeys(uris) if u not in self._decided]
        for page in itertools.batched(todo, PAGE):
            await self._decide(page)

    async def covers(self, uri: str) -> bool:
        """Whether a central copy covers the item at the copy address `uri`."""
        await self._load("")
        if not self._centrals:
            return False
        if uri not in self._decided:
            await self._decide((uri,))
        return self._decided[uri]

    def leave(self, stored: str) -> None:
        """Count an item the turn leaves to a central copy; `stored`, the address of the
        copy the source stored of it ('' for none), is retired after the listing."""
        self.covered += 1
        if stored:
            self.left.append(stored)

    async def _load(self, credential: Credential) -> None:
        """Read once which central copies may cover for the owner, as the pass reads the
        owner's standing now (`_standing`), each read a decision read. The upstream is
        asked for a tenant not yet known only when the org registers a central source of
        the kind at all; none cover for a tenant still unknown, and none when the tenant
        or the registrations do not read. Mirror readiness that the token's checkout finds
        not green raises `mirror_readiness.NotServing`, the turn's wait."""
        if self._centrals is not None:
            return
        self._centrals = []
        kind = self.src.kind
        # Decision reads: a wrong answer retires a person's only readable copy.
        with sequential_reads(), private_work(), decision_reads():
            try:
                found = [
                    s
                    for s in await source_store.shared_sources_of(self.src.org, (kind,))
                    if central(s)
                ]
                if found and not self.tenant and credential:
                    self.tenant = key_of(kind, await tenant_id(kind, credential, self.src.config))
                found = [s for s in found if self.tenant and s.tenant_key == self.tenant]
            except mirror_readiness.NotServing:
                raise  # a wait for mirror readiness, which the token's checkout read
            except Exception as e:  # noqa: BLE001 — an unread tenant covers nothing this pass
                log.warning(
                    "source %s: tenant unread, nothing covered: %s",
                    log_value(self.src.source_id),
                    type(e).__name__,
                )
                return
            self.registrations = found
            if found:
                await self._standing(found)

    async def _standing(self, found: list[KnowledgeSource]) -> None:
        """Keep the central copies of `found` that may cover for the owner: each in a
        namespace the owner's own grants read (`_owner_reads`), a per-item one while its
        list is current (`_current_lists`), with the owner's spellings its list is matched
        against, an observed one while the owner presents to it with a current listing
        (`_presented`), and what a read of the collection-wide ones' namespaces withholds
        now (`copy_freshness.withheld`, which never raises). For an observed source, only
        a collection-wide one in its own collection, which each of its presenters reads. A
        standing check that fails drops the copies it decides this pass."""
        org, owner = self.src.org, self.src.owner_subject
        if is_observed(self.src):
            readable = [r for r in found if r.namespace == self.src.namespace]
        else:
            # One role read per namespace: two central sources of one namespace share it.
            reads = {
                ns
                for ns in sorted({r.namespace for r in found})
                if await _owner_reads(self.src, ns)
            }
            readable = [r for r in found if r.namespace in reads]
        wide = [r for r in readable if r.access == NAMESPACE_ACCESS]
        self._centrals = [_Central(r, r.namespace, per_item=False) for r in wide]
        if wide:
            # A native source set to withhold, past its deletion bound or with its clock
            # unknown, is served to nobody: its copies cover nothing.
            namespaces = sorted({r.namespace for r in wide})
            self._held = await copy_freshness.withheld(org, namespaces, copy_namespaces=())
        if is_observed(self.src):
            return
        per_item = [r for r in readable if r.access == MIRRORED_ACCESS]
        watched = [r for r in readable if is_observed(r)]
        try:
            if per_item:
                spelled = frozenset(aliases.lowered(await aliases.aliases_of(org, owner)))
                self._centrals += await _current_lists(org, per_item)
                self._spellings = spelled
            if watched:
                spellings = await _presenter_spellings(self.src)
                self._centrals += await _presented(self.src, watched, spellings)
                self._presenter_spellings = spellings
        except Exception as e:  # noqa: BLE001 — unread spellings or listings cover nothing this pass
            log.warning(
                "source %s: per-item standing unread, none covered: %s",
                log_value(self.src.source_id),
                type(e).__name__,
            )
            self._centrals = [c for c in self._centrals if not c.per_item]

    async def _decide(self, uris: tuple[str, ...]) -> None:
        """Decide `uris` against every central copy `_load` kept, in as few statements as a
        parameter carries; a read that fails decides them uncovered. Two central sources of
        one namespace share its addresses, so each address asks every candidate."""
        addresses = {uri: uri.removesuffix(self._suffix) for uri in uris}
        wanted: dict[tuple[str, str], list[tuple[_Central, str]]] = {}
        for c in self._centrals or ():
            for address in addresses.values():
                wanted.setdefault((c.home, stored_uri(c.src, address)), []).append((c, address))
        rows: list[dict[str, Any]] = []
        heads: dict[tuple[str, str], access_store.ReadHead] = {}
        try:
            # Decision statements: a wrong read retires a person's only readable copy.
            with sequential_reads(), private_work(), decision_reads():
                for part in ch_params.chunks(sorted(wanted)):
                    got, got_heads = await source_access.evidence_rows(self.src.org, part)
                    rows += got
                    heads |= got_heads
                owner_sets = await self._named_sets(rows, wanted)
        except Exception as e:  # noqa: BLE001 — an unread central copy covers nothing this pass
            log.warning(
                "source %s: central copies unread, nothing covered: %s",
                log_value(self.src.source_id),
                type(e).__name__,
            )
            self._decided.update(dict.fromkeys(uris, False))
            return
        admitted: set[str] = set()
        for row in rows:
            pair = (str(row.get("namespace") or ""), str(row.get("source_uri") or ""))
            head = heads.get(pair)
            if row.get("superseded_at") is not None or (head and head.serving.deleted):
                continue
            admitted.update(a for c, a in wanted.get(pair, ()) if self._admits(c, row, owner_sets))
        self._decided.update({uri: address in admitted for uri, address in addresses.items()})

    async def _named_sets(
        self,
        rows: list[dict[str, Any]],
        wanted: dict[tuple[str, str], list[tuple[_Central, str]]],
    ) -> set[tuple[str, str]]:
        """The (home, set id) of the presenter sets the observed central copies among
        `rows` name that name the owner: one statement for the page, none when no observed
        central copy is among them."""
        sets: set[tuple[str, str]] = set()
        for row in rows:
            pair = (str(row.get("namespace") or ""), str(row.get("source_uri") or ""))
            if not any(c.observed for c, _ in wanted.get(pair, ())):
                continue
            access = access_list.from_json(str(row.get("access_json") or ""))
            if access.presenters:
                sets.add((pair[0], access.presenters))
        if not sets:
            return set()
        return await presenter_store.sets_naming(
            self.src.org,
            {home for home, _ in sets},
            {set_id for _, set_id in sets},
            self._presenter_spellings,
        )

    def _admits(self, c: _Central, row: dict[str, Any], owner_sets: set[tuple[str, str]]) -> bool:
        """Whether `row`, a live copy at `c`'s home, is `c`'s and admits the owner, whose
        own grants read `c`'s namespace (`_standing`): a collection-wide one while a read
        of its namespace serves it, a per-item one when its list names a spelling of the
        owner's, an observed one when its presenter set is among `owner_sets`, the (home,
        set id) of the page's sets that name the owner (`_named_sets`)."""
        tags = row.get("tags") or ()
        if copy_tag(c.src) not in tags:
            return False
        if not c.per_item:
            uri = str(row.get("source_uri") or "")
            return not self._held.hides_address(c.home, uri, tags=tags)
        access = access_list.from_json(str(row.get("access_json") or ""))
        if c.observed:
            return bool(access.presenters) and (c.home, access.presenters) in owner_sets
        named = access_list.named_only(access)
        return access_list.allows(named, subject=self.src.owner_subject, emails=self._spellings)


async def cover_for(src: KnowledgeSource, detail: dict[str, Any]) -> Cover | None:
    """The cover of a connected source's turn, from its sync-state `detail`
    (`connected_tenant`), or of an observed source's pass, from the tenant its options
    keep; None for any other source and a kind that reports no tenant. A tenant that does
    not read is unknown this turn."""
    if src.kind not in TENANT_KINDS:
        return None
    if is_observed(src):
        return Cover(src, src.tenant_key)
    if src.credential_mode != "connected":
        return None
    try:
        tenant = await connected_tenant(src, detail)
    except Exception as e:  # noqa: BLE001 — an unread tenant covers nothing this pass
        log.warning(
            "source %s: tenant unread, nothing covered: %s",
            log_value(src.source_id),
            type(e).__name__,
        )
        tenant = ""
    return Cover(src, tenant)


async def _owner_reads(src: KnowledgeSource, namespace: str) -> bool:
    """Whether the owner of `src`, a connected source, reads `namespace`, a central
    source's, by their own grants, at least as a viewer, as any reader of its copies must
    (`sharing.person_role`); False when the grants do not read."""
    try:
        role = await sharing.person_role(src.org, src.owner_subject, namespace)
    except Exception as e:  # noqa: BLE001 — a role that does not read covers nothing this pass
        log.warning(
            "source %s: owner's role unread, nothing in %s covered: %s",
            log_value(src.source_id),
            log_value(namespace),
            type(e).__name__,
        )
        return False
    return role is not None and role >= Role.VIEWER


async def _current_lists(org: str, per_item: list[KnowledgeSource]) -> list[_Central]:
    """The per-item sources of `per_item` whose lists are current: each in its namespace's
    one live mirror (`mirrors.single_live_mirrors`), whose last listing started within the
    permission bound. Called inside the cover's decision reads."""
    from server.knowledge.app import mirrors  # it imports this module through sources

    homes = await mirrors.single_live_mirrors(org, (r.namespace for r in per_item))
    pairs = {(homes[r.namespace], r.source_id): r for r in per_item if r.namespace in homes}
    rows = await access_store.listings(org, list(pairs))
    bound = int(settings.knowledge_source_acl_stale_seconds)
    at = source_access.now()
    current = {
        (str(r["namespace"]), str(r["source_id"]))
        for r in rows
        if fresh(r["started_at"], at, bound)
    }
    return [_Central(r, pair[0], per_item=True) for pair, r in pairs.items() if pair in current]


async def _presenter_spellings(src: KnowledgeSource) -> tuple[str, ...]:
    """The spellings presenter rows and sets name `src`'s owner by: their subject and
    their login handle as the directory gives it (`source_access.person_spellings`)."""
    handle = await aliases.canonical_subject(src.org, src.owner_subject)
    return tuple(
        sorted(
            {
                *source_access.person_spellings(src.owner_subject),
                *source_access.person_spellings(handle),
            }
        )
    )


async def _presented(
    src: KnowledgeSource, watched: list[KnowledgeSource], spellings: tuple[str, ...]
) -> list[_Central]:
    """The observed sources of `watched` that may cover for `src`'s owner: each in its
    namespace's one live mirror (`mirrors.single_live_mirrors`) to which the owner's own
    presenter row, matched by their `spellings`, is presenting with a complete listing
    that started within the permission bound (`observed.fresh`). Called inside the
    cover's decision reads."""
    from server.knowledge.app import mirrors  # it imports this module through sources

    homes = await mirrors.single_live_mirrors(src.org, (r.namespace for r in watched))
    rows = await presenter_store.own_rows(src.org, {r.source_id for r in watched}, spellings)
    bound_s = int(settings.knowledge_source_acl_stale_seconds)
    at = source_access.now()
    return [
        _Central(r, homes[r.namespace], per_item=True, observed=True)
        for r in watched
        if r.namespace in homes
        and (row := rows.get(r.source_id)) is not None
        and observed.fresh(row, bound_s, at)
    ]


@contextmanager
def bound(cover: Cover | None) -> Iterator[None]:
    """Bind `cover` for the turn that runs in the block."""
    token = _CURRENT.set(cover)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current() -> Cover | None:
    """The cover bound for the running turn, None outside a connected turn."""
    return _CURRENT.get()


async def prefetch(uris: Iterable[str], *, credential: Credential = "") -> None:
    """Decide the copy addresses `uris` of the running turn's listing a page at a time,
    asking the upstream with `credential`, the token the turn holds, for a tenant not yet
    known; nothing outside a connected turn."""
    if (cover := current()) is not None:
        await cover.prefetch(uris, credential=credential)
