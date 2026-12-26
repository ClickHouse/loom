"""`knowledge.source.locate`: where Loom stands on up to twenty links or stored addresses,
read from stored state alone, with no upstream call (docs/architecture/document-sources.md,
Check a link).

Each entry resolves with no I/O to the documents its link forms, the link patterns of
its sources' approved specs or its address name (`source_locate.resolve`), and the store
adds the documents whose stored source link is the link: the home namespace's, read
under the request's label condition over its own rows, at most `MATCHES_MAX + 1` a link,
and the mirror's copies, streamed in order and checked `CHECK_BATCH` at a time, as
mirror search checks them, until each link has `MATCHES_MAX + 1` the caller may read: a
copy the caller may not read changes neither which copies show nor `more`. A copy is
admitted as a fetch by address admits it (`ReadPlan.check`), with no `discoverable`
filter as search adds: the entry names the document exactly, as an address does. The
caller is served what a read of the home namespace's own rows serves it (`_served`): a
head the label condition hides answers as one Loom holds nothing at, and a live document
the withhold bound leaves out is found by no stored link, so it answers `withheld` only
at an address its entry gives; a retired one answers `retired` whatever the bound. The
stored-link read's bound counts rows the answer then leaves out, a withheld document's
or an earlier version of a hidden one (`uris_by_link`), so such a row can set `more`
though none is named. Each distinct address answers once (`_state`): kept out whole by a
person erasure's entry with no live head, else on its source's exclusion list, else its
head's state, else its source's last listing's unread row, else `not_seen`. A live
document no reader is served answers `withheld`: a copy of a source assigned to a worker
subject whose worker has not verified it within the bound, or a document of a native
source withheld while its deletion clock is past its bound (the test search and fetch
apply, `copy_freshness`), and, to a platform admin, a mirror copy past its permission
bound.

A match read per item (a mirrored source's, or a copy in the mirror) answers a namespace
admin its access check does not admit with its source and listing-state code alone, the
same whether or not Loom stores the item (`catalog_card.visible_item`), and a mirror copy
named only by its stored link adds nothing for that admin. The check asks no source: a
copy past its source's recheck age, which only a live recheck serves, is not admitted
(`ReadPlan.past_age`). A platform admin sees every state and address; with sign-in off
the caller is no platform admin. Keep-out entries and exclusion lists are read for every
address, a mirror copy's included, at the address a write tests against them
(`_tested_at`), the entries from the home namespace, where an erasure writes them. Every
read decides a match or its state, so each is a decision read, with the query condition
cache off: the mirror's copy stream included, since a row the cache skipped would drop a
copy from the answer. A failed read, or an access plan that failed or could not be
prepared, answers 503 with nothing partial: an unread keep-out list or plan would turn
`excluded` into `not_seen`, or drop an admitted admin's mirror matches. Any other
exception is a fault of this build and answers 500.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple

import aiohttp
from clickhouse_connect.driver.exceptions import ClickHouseError
from pydantic import TypeAdapter
from pydantic import ValidationError as EntryRefused

from server.auth import authz
from server.auth.context import current_auth
from server.core import ch_params, request_work
from server.core.ch import current_query_tag, decision_reads, query_tag, sequential_reads
from server.core.datetimes import iso_seconds, utc_now
from server.core.diagnostics import private_work
from server.core.errors import BackendUnavailableError
from server.erasure.app import speaker_entries
from server.erasure.app.speaker_entries import Holder
from server.knowledge.api.models_source_locate import (
    KnowledgeSourceLocateEntry,
    KnowledgeSourceLocateHolder,
    KnowledgeSourceLocateInput,
    KnowledgeSourceLocateMatch,
    KnowledgeSourceLocateOutput,
    KnowledgeSourceLocateUnrecognised,
    LocateEntry,
)
from server.knowledge.app import conformance, copy_freshness, mirrors, source_access
from server.knowledge.app.copy_freshness import StampsUnread
from server.knowledge.app.document_state import HeadFacts, head_facts
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import access_list, catalog_card, source_exclusions
from server.knowledge.domain import source_locate as domain
from server.knowledge.domain.assigned_source import (
    AssignedSourceRefused,
    copy_source_id,
    is_copy_address,
)
from server.knowledge.domain.document_access import source_id as tagged_source_id
from server.knowledge.domain.source_exclusions import ExclusionsUnreadable
from server.knowledge.domain.source_locate import (
    CHECK_BATCH,
    MATCHES_MAX,
    LocateState,
    Resolution,
    SourceForms,
)
from server.knowledge.domain.source_passes import listing_in_mirror
from server.knowledge.domain.source_unread import SUMMARY_KEY, Summary
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    SOURCE_TAG_PREFIX,
    KnowledgeSource,
    is_assigned,
    is_worker_source,
    json_object,
    mirror_synced,
    mirror_uri_suffix,
    normalize_name,
    source_not_found,
    source_tag,
    source_tags,
)
from server.knowledge.store import document_removals as removals_store
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import source_access as access_store
from server.knowledge.store import source_documents as documents_store
from server.knowledge.store import source_exclusions as exclusions_store
from server.knowledge.store import source_unread as unread_store
from server.knowledge.store import sources as source_store

log = logging.getLogger(__name__)

_UNREAD = "a read that decides the answer failed; nothing partial is answered: resend the call"
# A failed read of a store the answer rests on, answered 503: ClickHouse's refusal or
# timeout, a connection that broke, an exclusion list this build cannot read, and copy
# stamps that were not read.
_READ_FAILED: Final = (
    ClickHouseError,
    OSError,
    aiohttp.ClientError,
    ExclusionsUnreadable,
    StampsUnread,
)

Pair = tuple[str, str]  # (namespace, source_uri)

_ENTRY: Final = TypeAdapter(LocateEntry)


@dataclass(frozen=True, slots=True)
class _View:
    """What the call reads of the namespace: its active sources (one, with `source`), their
    forms, its live mirror ('' for none), whether the caller sees every state (`viewer`),
    the caller's access plan over the mirror (None when no check is needed), and each
    source's last recorded listing."""

    org: str
    namespace: str
    by_id: Mapping[str, KnowledgeSource]
    forms: tuple[SourceForms, ...]
    mirror: str
    viewer: catalog_card.Viewer
    plan: source_access.ReadPlan | None
    listings: tuple[tuple[str, str], ...]
    narrowed: KnowledgeSource | None = None  # the one source the call asks about
    others: frozenset[str] = frozenset()  # with `narrowed`, the namespace's other source ids

    def name(self, source_id: str) -> str:
        src = self.by_id.get(source_id)
        return src.name if src is not None else ""

    def per_item(self, source_id: str) -> bool:
        """Whether the source's copies are read per item, in the namespace's mirror: any
        access but every reader of the namespace, as `sources.home` places them, a value
        this build does not know included. A worker source whose owner's copy the sync
        keeps always carries mirrored access (`decode_worker_source`)."""
        src = self.by_id.get(source_id)
        return src is not None and src.access != NAMESPACE_ACCESS

    def only(self, kind: str) -> str:
        """The name of the one source of `kind`; '' for none or several."""
        named = [s.name for s in self.by_id.values() if s.kind == kind]
        return named[0] if len(named) == 1 else ""

    def listing_state(self, source_id: str) -> str:
        """How current the caller's view of the source's listing is: fresh, stale or
        unknown, as a namespace admin is shown a mirrored item's."""
        key = (self.mirror, source_id)
        if self.plan is None or not self.mirror:
            return "unknown"
        if self.plan.listing_current(*key):
            return "fresh"
        return "stale" if key in self.plan.stale_sources else "unknown"


@dataclass(slots=True)
class _Match:
    """One document an entry names: its lookup forms, most specific first, where its
    copies live, and, for a match read per item, whether the caller is admitted."""

    forms: tuple[str, ...]
    namespace: str
    source_id: str = ""
    kind: str = ""
    per_item: bool = False
    link: str = ""  # a stored-link match's link, which its head must still store
    admitted: bool = False


@dataclass(slots=True)
class _Found:
    """What the call read for its shown matches."""

    heads: dict[Pair, HeadFacts] = field(default_factory=dict)
    holders: dict[Pair, tuple[Holder, ...]] = field(default_factory=dict)
    causes: dict[Pair, str] = field(default_factory=dict)
    excluded: dict[str, set[str]] = field(default_factory=dict)  # address: source names
    unread: dict[str, dict[str, Any]] = field(default_factory=dict)  # by address
    withheld: dict[Pair, str] = field(default_factory=dict)  # a live copy no reader is served: why
    # What reads of the home namespace leave out now, judged once for the call (`_served`).
    held: copy_freshness.Withheld | None = None
    # By address, whether a read of the home namespace serves its live document, each
    # judged once for the call (`_judge`).
    served: dict[str, bool] = field(default_factory=dict)


async def handle_knowledge_source_locate(
    input: KnowledgeSourceLocateInput,
) -> KnowledgeSourceLocateOutput:
    # The reads keep the tag the transport bound, so each joins the call's ledger row.
    entries = await _located(input.org, input.namespace, input.source, input.entries)
    return KnowledgeSourceLocateOutput(entries=entries)


async def _located(
    org: str, namespace: str, source: str, entries: Sequence[str]
) -> list[KnowledgeSourceLocateEntry]:
    """The answer for `entries`, every read sequential and a decision read. A failed read
    answers 503 with nothing partial (`_READ_FAILED`)."""
    try:
        with sequential_reads(), decision_reads():
            view = await _view(org, namespace, source)
            return await _answer(view, entries)
    except _READ_FAILED as e:
        log.warning("knowledge.source.locate: a read failed", exc_info=True)
        raise BackendUnavailableError(_UNREAD) from e


@dataclass(frozen=True, slots=True)
class Resolved:
    """One entry as `knowledge.source.locate` answers it to the calling admin: the
    `(source, address)` of each match answered with an address, the unrecognised words
    when it names nothing, and the source of each match answered with its listing-state
    code alone."""

    addresses: tuple[tuple[str, str], ...]
    unrecognised: str
    listing_only: tuple[str, ...]


async def resolve_entry(org: str, namespace: str, entry: str) -> Resolved:
    """`entry` resolved as the op answers it to the caller: every address, held or not. An
    entry the op's input refuses (`LocateEntry`) names no document: it answers the
    unrecognised words, with nothing read."""
    try:
        entry = _ENTRY.validate_python(entry)
    except EntryRefused:
        return Resolved(addresses=(), unrecognised=domain.UNRECOGNISED_WORDS, listing_only=())
    [answer] = await _located(org, namespace, "", [entry])
    return Resolved(
        addresses=tuple((m.source, m.address) for m in answer.matches if m.address),
        unrecognised=answer.unrecognised.message if answer.unrecognised else "",
        listing_only=tuple(m.source for m in answer.matches if not m.state),
    )


async def _view(org: str, namespace: str, source: str) -> _View:
    listed = await source_store.list_sources(org, namespace)
    narrowed = _named(namespace, source, listed) if source else None
    srcs = [narrowed] if narrowed else listed
    # With sign-in off no caller is a platform admin: the plan is empty, and a match read
    # per item answers its listing state alone.
    viewer = catalog_card.Viewer(
        namespace_admin=True, platform_admin=authz.is_platform_admin(current_auth())
    )
    mirror = await mirrors.live_mirror(org, namespace)
    if mirror and not request_work.mark_mirrored():
        # Outside a request no mirror is read: nothing would count what it serves.
        raise BackendUnavailableError("the namespace's mirror cannot be read here")
    details = await _details(org, namespace, mirror, srcs)
    plan = None
    if mirror and not viewer.platform_admin:
        plan = await source_access.prepare(org, [namespace], keeps_stale=True)
    return _View(
        org=org,
        namespace=namespace,
        by_id={s.source_id: s for s in srcs},
        forms=tuple(_forms(s, details.get(s.source_id, {})) for s in srcs),
        mirror=mirror,
        viewer=viewer,
        plan=plan,
        listings=tuple(
            (sid, summary.listing_id)
            for sid, detail in details.items()
            if (summary := Summary.of(detail.get(SUMMARY_KEY))) is not None
        ),
        narrowed=narrowed,
        others=frozenset(
            s.source_id for s in listed if narrowed and s.source_id != narrowed.source_id
        ),
    )


def _named(namespace: str, name: str, listed: Iterable[KnowledgeSource]) -> KnowledgeSource:
    """The listed source named `name`, matched as the source ops match a name; else 404."""
    key = normalize_name(name)
    if (src := next((s for s in listed if s.name == key), None)) is None:
        raise source_not_found(namespace, name)
    return src


async def _details(
    org: str, namespace: str, mirror: str, srcs: Sequence[KnowledgeSource]
) -> dict[str, dict[str, Any]]:
    """Each source's sync-state detail, by source id: its namespace row, or the mirror's
    row for a source whose state lives there."""
    states = await source_store.read_states(org, namespace, {s.name: s.source_id for s in srcs})
    out = {s.source_id: json_object(states.get(s.name, {}).get("detail", "")) for s in srcs}
    in_mirror = {s.source_id: s.source_id for s in srcs if listing_in_mirror(s)}
    if mirror and in_mirror:
        with private_work():
            kept = await source_store.read_states(org, mirror, in_mirror)
        out.update((sid, json_object(row.get("detail", ""))) for sid, row in kept.items())
    return out


def _forms(src: KnowledgeSource, detail: Mapping[str, Any]) -> SourceForms:
    """What `resolve` reads of the source, from its row and its sync-state `detail`: a chat
    source's workspaces, and the link pattern of the spec it runs once proven."""
    copy = detail.get("slack_config")
    teams = (src.config.get("team_id"), copy.get("team_id") if isinstance(copy, dict) else None)
    return SourceForms(
        source_id=src.source_id,
        name=src.name,
        kind=src.kind,
        team_ids=tuple(dict.fromkeys(t for t in teams if isinstance(t, str) and t)),
        suffixed=_suffixed(src),
        pattern=conformance.link_pattern_for(src, detail) or "",
        spec=is_assigned(src),
    )


def _suffixed(src: KnowledgeSource) -> bool:
    """Whether `src` stores each copy at `mirror_uri(address, source_id)`: a worker source
    with mirrored access (`sources.stored_uri`), whose owner's copy the sync keeps
    (`mcp_identity.resource_uri`) or whose assigned copies live in the mirror, and a native
    source the sync writes into the mirror or that reads through a connected credential."""
    if is_worker_source(src):
        return src.access == MIRRORED_ACCESS
    return mirror_synced(src) or src.credential_mode == "connected"


async def _answer(view: _View, entries: Sequence[str]) -> list[KnowledgeSourceLocateEntry]:
    narrowed = view.narrowed is not None
    resolved = [
        domain.resolve(e, view.forms, narrowed=narrowed, others=view.others) for e in entries
    ]
    links = sorted({r.link for r in resolved if r.link})
    pools = await _mirror_links(view, resolved, links)
    return await _decided(view, entries, resolved, links, pools)


async def _decided(
    view: _View,
    entries: Sequence[str],
    resolved: Sequence[Resolution],
    links: Sequence[str],
    pools: Mapping[str, Sequence[str]],
) -> list[KnowledgeSourceLocateEntry]:
    """The answer from the mirror's admitted copies (`pools`) and the reads that decide
    every other match and state."""
    # A call about one source reads only its documents, so no other source's rows take
    # the read's bound.
    tag = source_tag(view.narrowed.name) if view.narrowed else ""
    home = await documents_store.uris_by_link(
        view.org, view.namespace, links, per_link=MATCHES_MAX + 1, tag=tag
    )
    found = _Found()
    candidates = [
        _candidates(view, r, [u for u, link in home if link == r.link], pools.get(r.link, []))
        for r in resolved
    ]
    found.heads = await _heads(view, [m for ms in candidates for m in ms])
    await _served(view, candidates, found)
    foreign_only: list[bool] = []  # by entry: every match it had is another source's
    for r, matches in zip(resolved, candidates, strict=True):
        standing = [m for m in matches if _stands(m, found.heads)]
        matches[:] = [m for m in standing if _owned(view, m, found.heads)]
        foreign_only.append(r.other_source or (bool(standing) and not matches))
    await _admit(view, [m for ms in candidates for m in ms], found.heads)
    # A read that gave its full bound may have left matches out, whatever it confirmed.
    full = {
        link
        for link in links
        if sum(1 for _, k in home if k == link) > MATCHES_MAX
        or len(pools.get(link, ())) > MATCHES_MAX
    }
    shown = [ms[:MATCHES_MAX] for ms in candidates]
    await _read_shown(view, [m for ms in shown for m in ms if _full(view, m)], found)
    return [
        _entry(view, e, r, ms, more=len(ms) > MATCHES_MAX or r.link in full, other=o, found=found)
        for e, r, ms, o in zip(entries, resolved, candidates, foreign_only, strict=True)
    ]


async def _mirror_links(
    view: _View, resolved: Sequence[Resolution], links: Sequence[str]
) -> dict[str, list[str]]:
    """By link, the mirror copies whose stored link it is that the caller may read, at
    most `MATCHES_MAX + 1` a link in address order. The stream is read in order and each
    `CHECK_BATCH` rows checked; a row whose link's pool is full, or that a link form of the
    entry already names, is skipped unchecked, and the stream closes once every pool is
    full. A platform admin's pool takes every row. A check that fails, or a row the stream
    cut or garbled, answers 503 at once. The stream reads each `(link, address)` once
    (`link_copies`)."""
    plan = view.plan
    if not (view.mirror and links) or (plan is not None and not plan.sources):
        return {}  # no copy in the mirror, or none the caller may read
    named = {r.link: {a for p in r.placed for a in p.addresses} for r in resolved if r.link}
    only = mirror_uri_suffix(view.narrowed.source_id) if view.narrowed else ""
    pools: dict[str, list[str]] = {link: [] for link in links}
    batch: list[dict[str, Any]] = []

    async def take(rows: list[dict[str, Any]]) -> None:
        admitted = await _admitted(plan, rows) if plan is not None else None
        for row in rows:
            pool = pools[str(row["source_link"])]
            pair = (str(row["namespace"]), str(row["source_uri"]))
            if len(pool) <= MATCHES_MAX and (admitted is None or pair in admitted):
                pool.append(pair[1])

    # The stream tags its own statement: the call's tag is back for every read after it.
    with private_work(), query_tag(current_query_tag()):
        try:
            async with documents_store.link_copies(view.org, view.mirror, links) as stream:
                async for row in stream:
                    link, uri = str(row["source_link"]), str(row["source_uri"])
                    if (
                        len(pools.get(link, ())) > MATCHES_MAX
                        or uri in named.get(link, ())
                        or not uri.endswith(only)
                    ):
                        continue
                    batch.append(row)
                    if len(batch) == CHECK_BATCH:
                        await take(batch)
                        batch = []
                        if all(len(p) > MATCHES_MAX for p in pools.values()):
                            break
                if batch:
                    await take(batch)
        except ValueError as e:  # a row the stream cut or garbled: the copies are not read
            raise BackendUnavailableError(_UNREAD) from e
    return pools


async def _admitted(plan: source_access.ReadPlan, rows: Sequence[Mapping[str, Any]]) -> set[Pair]:
    """The `(namespace, source_uri)` of `rows` the caller's access admits now, checked a
    bound list at a time. The check asks no source (`live=False`): a copy past its source's
    recheck age, which only a live recheck serves, is not admitted. A check that failed
    empties every later one, so an empty answer is "not read" then: 503 at once."""
    pairs = sorted({(str(r["namespace"]), str(r["source_uri"])) for r in rows})
    out: set[Pair] = set()
    for part in ch_params.chunks(pairs):
        candidates = [{"namespace": ns, "source_uri": uri} for ns, uri in part]
        # The check tags its own reads: the call's tag is back for every read after it.
        with query_tag(current_query_tag()):
            checked = await plan.check(candidates, live=False)
        if plan.failed:
            raise BackendUnavailableError(_UNREAD)
        out.update(
            (str(item.candidate["namespace"]), str(item.candidate["source_uri"]))
            for item in checked
            if not plan.past_age(item)
        )
    return out


def _candidates(
    view: _View, r: Resolution, home: Sequence[str], mirror: Sequence[str]
) -> list[_Match]:
    """An entry's matches in answer order, each distinct address once: each document its
    forms or its address name, then each other document whose stored link is the link,
    the home namespace's then the mirror's, each in address order."""
    out = [_placed(view, p.source_id, p.kind, p.addresses) for p in r.placed]
    named = {(m.namespace, a) for m in out for a in m.forms}
    for namespace, uris in ((view.namespace, home), (view.mirror, mirror)):
        for uri in uris:
            if (namespace, uri) not in named:
                named.add((namespace, uri))
                per_item = namespace == view.mirror
                # A mirror copy reaches here only once the caller's access admitted it.
                out.append(
                    _Match((uri,), namespace, per_item=per_item, link=r.link, admitted=per_item)
                )
    return out


def _placed(view: _View, source_id: str, kind: str, forms: tuple[str, ...]) -> _Match:
    """A document a link form or an address names: read per item when its source's copies
    are, in the mirror, and else in the home namespace."""
    per_item = view.per_item(source_id)
    kind = kind or (view.by_id[source_id].kind if source_id in view.by_id else "")
    namespace = view.mirror if per_item else view.namespace
    return _Match(forms, namespace, source_id, kind, per_item=per_item)


async def _heads(view: _View, matches: Iterable[_Match]) -> dict[Pair, HeadFacts]:
    """The head of every lookup form of `matches`, deleted ones included, by namespace."""
    wanted: dict[str, set[str]] = {}
    for m in matches:
        if m.namespace:
            wanted.setdefault(m.namespace, set()).update(m.forms)
    out: dict[Pair, HeadFacts] = {}
    for namespace, uris in sorted(wanted.items()):
        with private_work() if namespace == view.mirror else nullcontext():
            found = await head_facts(view.org, namespace, uris)
        out.update(((namespace, uri), head) for uri, head in found.items())
    return out


async def _served(view: _View, candidates: Sequence[list[_Match]], found: _Found) -> None:
    """Keeps the answer to what a read of the home namespace's own rows serves the caller,
    and keeps in `found.held` what those reads leave out now, judged once for the call:
    None when the namespace holds no live head among the matches. The head of each
    document whose newest row the label condition hides (`documents.label_hidden`) is
    dropped, so its address answers as one Loom holds nothing at, and a stored-link match
    without a head does not stand. A standing stored-link match whose live document the
    withhold bound leaves out (`copy_freshness.withheld_for`, then `_judge`) is dropped:
    such a document answers `withheld` only at an address its entry gives, and a retired
    one keeps its `retired` state whatever the bound. A withhold state that was not read
    raises StampsUnread for a live match it would judge, which answers 503."""
    home, heads = view.namespace, found.heads
    named = sorted({f for ms in candidates for m in ms if m.namespace == home for f in m.forms})
    for uri in await documents_repo.label_hidden(view.org, home, named):
        heads.pop((home, uri), None)
    live = [uri for uri in named if _live(heads.get((home, uri)))]
    if not live:
        return
    linked = sorted(
        {
            m.forms[0]
            for ms in candidates
            for m in ms
            if m.link and m.namespace == home and _stands(m, heads) and m.forms[0] in live
        }
    )
    # The reads tag their own statements: the call's tag is back for every read after.
    with query_tag(current_query_tag()):
        found.held = await copy_freshness.withheld_for(view.org, [(home, uri) for uri in live])
        await _judge(view, found, linked)
    withheld = {uri for uri in linked if not found.served[uri]}
    for ms in candidates:
        ms[:] = [m for m in ms if not (m.link and m.namespace == home and m.forms[0] in withheld)]


async def _judge(view: _View, found: _Found, uris: Sequence[str]) -> None:
    """Whether a read of the home namespace serves the live document at each of `uris`
    (`copy_freshness.kept` with `strict`, under `found.held`), kept in `found.served`. An
    address judged earlier in the call keeps its answer, so a native withhold reads each
    document's tags once."""
    held, rest = found.held, [uri for uri in uris if uri not in found.served]
    if held is None or not rest:
        return
    served = set(await copy_freshness.kept(held, view.org, view.namespace, rest, strict=True))
    found.served.update((uri, uri in served) for uri in rest)


def _stands(m: _Match, heads: Mapping[Pair, HeadFacts]) -> bool:
    """A stored-link match stands while its newest row, deleted or not, still stores the
    link; any other match stands."""
    if not m.link:
        return True
    head = heads.get((m.namespace, m.forms[0]))
    return head is not None and head.metadata.get("source_link") == m.link


def _owned(view: _View, m: _Match, heads: Mapping[Pair, HeadFacts]) -> bool:
    """Whether a call about one source keeps the match: a stored-link match of the home
    namespace while its head is that source's (the mirror stream kept only its copies),
    and any other match while no head at its forms names another source. A call about
    the whole namespace keeps every match."""
    own = view.narrowed
    if own is None:
        return True
    if m.link:
        head = heads.get((m.namespace, m.forms[0]))
        return m.namespace != view.namespace or (
            head is not None and _tagged(view, head, m.forms[0]) == own.name
        )
    return not any(
        _foreign(own, head, f) for f in m.forms if (head := heads.get((m.namespace, f))) is not None
    )


def _foreign(own: KnowledgeSource, head: HeadFacts, address: str) -> bool:
    """Whether the head's tags name a source other than `own`, by name or by id."""
    tags = list(head.tags)
    tagged = tagged_source_id(address, tags)
    return bool(source_tags(tags) - {source_tag(own.name)}) or (
        bool(tagged) and tagged != own.source_id
    )


async def _admit(view: _View, matches: Sequence[_Match], heads: Mapping[Pair, HeadFacts]) -> None:
    """Whether the caller's access admits each per-item match a link form or an address
    names: one of its forms stored live in the mirror that the check admits. A document
    Loom never stored admits nobody but a platform admin."""
    plan = view.plan
    if plan is None:
        return
    if plan.failed or plan.unread:
        raise BackendUnavailableError(_UNREAD)  # an empty check would read as not admitted
    pending = [(m, _stored_live(m, heads)) for m in matches if m.per_item and not m.link]
    rows = [{"namespace": p[0], "source_uri": p[1]} for _, p in pending if p is not None]
    admitted: set[Pair] = set()
    for at in range(0, len(rows), CHECK_BATCH):
        admitted |= await _admitted(plan, rows[at : at + CHECK_BATCH])
    for m, pair in pending:
        m.admitted = pair is not None and pair in admitted


def _stored_live(m: _Match, heads: Mapping[Pair, HeadFacts]) -> Pair | None:
    """The first of the match's forms stored live where its copies live; None for none."""
    return next(((m.namespace, f) for f in m.forms if _live(heads.get((m.namespace, f)))), None)


def _live(head: HeadFacts | None) -> bool:
    return head is not None and not head.deleted


def _full(view: _View, m: _Match) -> bool:
    """Whether the caller is shown the match in full (`catalog_card.visible_item`)."""
    return catalog_card.visible_item(False, m.per_item, m.admitted, view.viewer) == "full"


async def _read_shown(view: _View, matches: Sequence[_Match], found: _Found) -> None:
    """The keep-out entries, removal causes, exclusion lists, unread rows and withheld
    copies of the matches the caller is shown in full: no other address is read."""
    if not matches:
        return
    found.holders = await _holders(view, matches)
    by_ns: dict[str, set[str]] = {}
    for m in matches:
        if m.namespace:  # a source read per item with no mirror holds no copy
            by_ns.setdefault(m.namespace, set()).update(m.forms)
    for namespace, uris in sorted(by_ns.items()):
        with private_work() if namespace == view.mirror else nullcontext():
            found.causes.update(await _causes(view.org, namespace, uris, found.heads))
    found.excluded = await _excluded(view)
    found.unread = await _unread(view, {a for uris in by_ns.values() for a in uris})
    if view.namespace in by_ns:
        found.withheld.update(await _withheld(view, by_ns[view.namespace], found))
    if view.viewer.platform_admin and view.mirror in by_ns:
        stale = await _stale(view, by_ns[view.mirror], found.heads)
        found.withheld.update(dict.fromkeys(stale, "acl_stale"))


async def _holders(view: _View, matches: Sequence[_Match]) -> dict[Pair, tuple[Holder, ...]]:
    """The active keep-out entries holding each lookup form of `matches`, oldest first,
    by the match's `(namespace, address)`. Every form, a mirror copy's included, is read
    from the home namespace's entries at the address a write tests against them
    (`_tested_at`): an erasure writes one in each namespace it covers and none in a mirror.
    Past `erasure_keep_out_max_entries`, or an entry that does not decode: 503."""
    wanted: dict[str, set[Pair]] = {}  # tested address: the match forms it answers for
    for m in matches:
        for address in m.forms:
            wanted.setdefault(_tested_at(address), set()).add((m.namespace, address))
    try:
        held = await speaker_entries.holding(view.org, view.namespace, sorted(wanted))
    except ValueError as e:  # a partial list could answer a held document as free
        raise BackendUnavailableError(_UNREAD) from e
    return {pair: h for a, h in held.items() for pair in wanted[a]}


def _tested_at(address: str) -> str:
    """The address a write tests the copy at `address` at, against the keep-out entries
    and the source's exclusion list: a worker copy's address in the namespace, without the
    suffix a mirrored source stores it under (`source_worker_turns._kept_out`,
    `excluded_addresses`); any other copy's own address, as a sync tests it."""
    sid = copy_source_id(address)
    return address.removesuffix(mirror_uri_suffix(sid)) if sid else address


async def _causes(
    org: str, namespace: str, uris: Iterable[str], heads: Mapping[Pair, HeadFacts]
) -> dict[Pair, str]:
    """The cause of each retired document's newest removal record."""
    retired = {address_sha256(u): u for u in uris if (h := heads.get((namespace, u))) and h.deleted}
    if not retired:
        return {}
    records = await removals_store.latest(org, namespace, sorted(retired))
    return {(namespace, retired[h]): r.cause for h, r in records.items() if h in retired}


async def _excluded(view: _View) -> dict[str, set[str]]:
    """By address, the names of the sources whose exclusion list holds it. A list that
    does not decode raises: read as empty it would answer an excluded document
    otherwise."""
    stored = await exclusions_store.read(
        view.org, view.namespace, [s.name for s in view.by_id.values()]
    )
    out: dict[str, set[str]] = {}
    for src in view.by_id.values():
        if (row := stored.get(src.name)) is not None:
            for e in source_exclusions.of_source(src.source_id, row.source_id, row.detail):
                out.setdefault(e.source_uri, set()).add(src.name)
    return out


async def _unread(view: _View, addresses: set[str]) -> dict[str, dict[str, Any]]:
    """By address, the first row of the sources' last listings at it that the caller may
    be shown: a platform admin every row, any other admin the shared rows of the home
    namespace alone, as the unread list shows them."""
    every = view.viewer.platform_admin
    namespaces = [view.namespace, *([view.mirror] if every and view.mirror else [])]
    out: dict[str, dict[str, Any]] = {}
    with private_work() if len(namespaces) > 1 else nullcontext():
        for part in ch_params.chunks(sorted(addresses)):
            rows = await unread_store.find(
                view.org, namespaces, view.listings, part, shared_only=not every
            )
            out.update((str(row["address"]), row) for row in rows)
    return out


async def _withheld(view: _View, uris: Iterable[str], found: _Found) -> dict[Pair, str]:
    """The live documents of the home namespace no reader is served, by the test search
    and fetch apply (the call's `copy_freshness.withheld_for`, `_served`, then `_judge`),
    each with its reason: a copy of a source no worker verified within the bound,
    `stale_copy` past the copy age bound and else `unverified_copy`; a document of a
    native source withheld while its deletion clock is past its bound, the clock's name. A
    withhold state that was not read (the copy stamps, the withhold cards, their sources'
    clocks or the documents' tags) raises StampsUnread, as a strict reader refuses: read
    as nothing, every such document would answer `indexed`."""
    home, held = view.namespace, found.held
    live = [uri for uri in sorted(uris) if _live(found.heads.get((home, uri)))]
    if not live:
        return {}
    if held is None:  # no withhold state was read for these heads: refuse, never `indexed`
        raise StampsUnread("the namespace's withhold state was not read")
    # The reads tag their own statements: the call's tag is back for every read after.
    with query_tag(current_query_tag()):
        await _judge(view, found, live)
    return {(home, uri): _withheld_reason(held, home, uri) for uri in live if not found.served[uri]}


def _withheld_reason(held: copy_freshness.Withheld, namespace: str, uri: str) -> str:
    """Why `held` leaves the live document at `uri` out."""
    if not is_copy_address(uri):
        return domain.DELETION_CLOCK
    return "stale_copy" if (namespace, copy_source_id(uri)) in held.stale else "unverified_copy"


async def _stale(view: _View, uris: Iterable[str], heads: Mapping[Pair, HeadFacts]) -> set[Pair]:
    """The live mirror copies among `uris` no reader is served for a stale permission
    list, judged by the rules the access plan judges a copy by (`source_access.copy_current`,
    `listing_counts`, `copy_bound`): one of a source assigned to a worker subject while its
    own list's `checked_at` is past that source's bound, and any other while its source's
    last listing that counts, which read its list, started longer ago than the permission
    bound, or never."""
    mirror = view.mirror
    live = {
        uri: tagged_source_id(uri, list(head.tags))
        for uri in uris
        if (head := heads.get((mirror, uri))) is not None and not head.deleted
    }
    if not live:
        return set()
    bounds = {sid: b for sid, src in view.by_id.items() if (b := _worker_bound(src)) is not None}
    listed = sorted({(mirror, sid) for sid in live.values() if sid and sid not in bounds})
    with private_work():
        rows = await access_store.listings(view.org, listed)
        lists = await _access_lists(view.org, [(mirror, u) for u, s in live.items() if s in bounds])
    starts = {
        str(r["source_id"]): r["started_at"]
        for r in rows
        if source_access.listing_counts(r, _generation(view, str(r["source_id"])))
    }
    now = utc_now()
    return {
        (mirror, uri)
        for uri, sid in live.items()
        if not source_access.copy_current(
            lists.get(uri, access_list.UNREAD),
            listing_started=starts.get(sid),
            bound_s=bounds.get(sid),
            at=now,
        )
    }


def _worker_bound(src: KnowledgeSource) -> int | None:
    """The seconds a copy's own list is trusted after its `checked_at`, for a source
    assigned to a worker subject (0 for one whose registration does not decode, so no
    copy is current); None for any other source, judged by its listing."""
    if not is_assigned(src):
        return None
    try:
        return source_access.copy_bound(src)
    except AssignedSourceRefused:
        return 0


def _generation(view: _View, source_id: str) -> str | None:
    """The crawl generation a listing of the source must be of; None for a source that
    is no crawl."""
    src = view.by_id.get(source_id)
    return src.crawl_generation if src is not None and src.credential_mode == "crawl" else None


async def _access_lists(org: str, pairs: Sequence[Pair]) -> dict[str, access_list.AccessList]:
    """By address, each stored copy's permission list, read where the access check reads
    it (`source_access.evidence_rows`), a bound list at a time."""
    out: dict[str, access_list.AccessList] = {}
    for part in ch_params.chunks(pairs):
        rows, _ = await source_access.evidence_rows(org, part)
        out.update(
            (str(r["source_uri"]), access_list.from_json(r.get("access_json") or "")) for r in rows
        )
    return out


def _entry(
    view: _View,
    entry: str,
    r: Resolution,
    matches: Sequence[_Match],
    *,
    more: bool,
    other: bool,
    found: _Found,
) -> KnowledgeSourceLocateEntry:
    """The entry's answer: its matches, else what to give instead, which says so when a
    call about one source dropped every match as another source's, or was given an
    address in another source's form (`other`), and that nothing of the source names it
    when such a call found nothing. `more` holds either way: a read that reached its
    bound may have left documents out."""
    shown = [_match(view, m, found) for m in matches[:MATCHES_MAX]]
    if shown:
        return KnowledgeSourceLocateEntry(entry=entry, matches=shown, more=more)
    if other:
        words = domain.OTHER_SOURCE_WORDS
    elif view.narrowed is not None:
        words = domain.NOT_IN_SOURCE_WORDS  # another source's documents were not read
    else:
        words = domain.UNRECOGNISED_WORDS
    return KnowledgeSourceLocateEntry(
        entry=entry,
        more=more,
        unrecognised=KnowledgeSourceLocateUnrecognised(
            message=words,
            kinds_not_reading=list(r.kinds_not_reading),
            sources_without_pattern=list(domain.sources_without_pattern(view.forms)),
        ),
    )


def _match(view: _View, m: _Match, found: _Found) -> KnowledgeSourceLocateMatch:
    if not _full(view, m):
        # The same bytes whether or not Loom stores the item: no state, address or entry.
        return KnowledgeSourceLocateMatch(
            source=view.name(m.source_id) or view.only(m.kind),
            kind=m.kind,
            listing_state=view.listing_state(m.source_id),
        )
    address = next((a for a in m.forms if _placed_at(m, a, found)), m.forms[0])
    head = found.heads.get((m.namespace, address))
    row = found.unread.get(address)
    listed = found.excluded.get(_tested_at(address), set())
    source = (
        view.name(m.source_id)
        or (_tagged(view, head, address) if head else "")
        or (view.name(str(row["source_id"])) if row else "")
        or (next(iter(listed)) if len(listed) == 1 else "")
        or view.only(m.kind)
    )
    kind = m.kind or next((s.kind for s in view.by_id.values() if s.name == source), "")
    holders = found.holders.get((m.namespace, address), ())
    decided = _state((m.namespace, address), source, head, row, holders, found)
    return KnowledgeSourceLocateMatch(
        source=source,
        kind=kind,
        state=decided.state,
        address=address,
        reason=decided.reason,
        rule_id=decided.rule_id,
        holders=[_holder(h) for h in holders],
        seen_at=decided.seen_at,
    )


def _placed_at(m: _Match, address: str, found: _Found) -> bool:
    """Whether `address` is where Loom holds anything of the match: a head, an unread row,
    a keep-out entry or an exclusion list's entry."""
    pair = (m.namespace, address)
    return (
        pair in found.heads
        or address in found.unread
        or pair in found.holders
        or _tested_at(address) in found.excluded
    )


class _State(NamedTuple):
    """The state a match answers of its address, and why."""

    state: LocateState
    reason: str = ""
    rule_id: str = ""
    seen_at: str = ""


def _state(
    pair: Pair,
    source: str,
    head: HeadFacts | None,
    row: Mapping[str, Any] | None,
    holders: Sequence[Holder],
    found: _Found,
) -> _State:
    """The state of the address of `pair`, whose source is `source`, the first that holds:
    kept out whole with no live head, on its source's exclusion list, its head's
    (`withheld` for a live document no reader is served), its last listing's unread row,
    else not seen."""
    if any(h.whole for h in holders) and not _live(head):
        return _State("excluded", "person")
    names = found.excluded.get(_tested_at(pair[1]))
    if names and (not source or source in names):
        return _State("excluded", "excluded", rule_id=domain.EXCLUDE_LIST_RULE)
    if head is not None and head.deleted:
        return _State("retired", found.causes.get(pair, ""))
    if head is not None:
        withheld = found.withheld.get(pair, "")
        return _State("withheld", withheld) if withheld else _State("indexed")
    if row is not None:
        reason = str(row["reason"])
        return _State(
            domain.unread_state(reason),
            reason,
            rule_id=str(row["rule_id"]),
            seen_at=iso_seconds(row["seen_at"]),
        )
    return _State("not_seen", domain.NOT_LISTED)


def _tagged(view: _View, head: HeadFacts, address: str) -> str:
    """The source a head's tags name: `source:<name>` of an active source, else the name of
    the source its `source-id:` tag and address name."""
    for tag in head.tags:
        name = tag.removeprefix(SOURCE_TAG_PREFIX)
        if tag.startswith(SOURCE_TAG_PREFIX) and any(s.name == name for s in view.by_id.values()):
            return name
    return view.name(tagged_source_id(address, list(head.tags)))


def _holder(h: Holder) -> KnowledgeSourceLocateHolder:
    return KnowledgeSourceLocateHolder(
        entry_id=h.entry_id, created_at=iso_seconds(h.created_at), whole=h.whole
    )
