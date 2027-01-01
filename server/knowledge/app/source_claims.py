"""The claim on a knowledge source: one writer of a source's document rows at a time,
across every Loom process.

Every route that writes `loom.documents` rows of a source (text writes, metadata edits,
deletes, ingests, restores, moves, dataset approvals, source rewrites) holds
`knowledge-source:{org}:{namespace}:{source_uri}` (a derived shadow's source under its
target's name) from its re-read of the source's head to the end of its inserts, and
decides from that re-read alone. So no write of the source
lands between another's read and its insert, whoever wrote it, and a revision number is
taken once under either storage authority. Embedding and uploads run before the claim.
A claim is not re-entrant: a task that asks again for one it holds, or one the task that
started it holds, is a programming error (`ClaimNested`)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any

from server.core import audit_label, label_scope, leases, naming, request_work
from server.core.errors import OverloadedError
from server.erasure.domain.scopes import ERASED, PERSON_COLUMNS
from server.knowledge.app import copy_freshness
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.memory.app import labels as write_labels
from server.memory.domain.labels import Pair
from server.observability.otel import traced

# The claim's key TTL: the block it covers gets 24 s of it, each statement 9 s.
SOURCE_CLAIM_S = 60.0  # not a setting: bounds one publish's few statements
# How long a request waits for another writer's claim before it answers `source_busy`.
SOURCE_WAIT_S = 10.0  # not a setting: the wire contract states the wait
BUSY_RETRY_AFTER_S = 2  # not a setting: the `retry_after_s` the wire contract states
# The first pause between attempts on a busy claim, growing by half up to the cap; each
# pause is jittered, so writers that started together do not poll in step.
_POLL_S = 0.02  # not a setting: paces the polls inside SOURCE_WAIT_S
_POLL_MAX_S = 0.25  # not a setting: paces the polls inside SOURCE_WAIT_S
# Keys per lease-table insert when one write claims many sources.
_WAVE_MAX = 100  # not a setting: a bound on one statement's size


def claim_name(org: str, namespace: str, source_uri: str) -> str:
    """The key every build takes for the source, the same for a namespace and its derived
    shadow: a source has one current document across both names."""
    return f"knowledge-source:{org}:{naming.target_of(namespace)}:{source_uri}"


class ClaimNested(RuntimeError):
    """A task asked for a source claim it (or the task that started it) already holds:
    waiting would wait for itself. Fix the caller: release the claim before calling a
    route that takes it."""


@dataclass(eq=False)
class _Hold:
    names: frozenset[str]
    active: bool = True


# The claims the current task holds; a child task starts with a copy.
_held: ContextVar[tuple[_Hold, ...]] = ContextVar("knowledge_source_claims", default=())


@asynccontextmanager
async def _holding(names: frozenset[str], wait_s: float) -> AsyncIterator[bool]:
    if nested := names & _active_names():
        raise ClaimNested(f"source claim taken twice: {min(nested)}")
    claim = leases.holding_all(
        sorted(names),
        ttl_s=SOURCE_CLAIM_S,
        wait_s=wait_s,
        settle_writes=True,
        poll_s=_POLL_S,
        poll_max_s=_POLL_MAX_S,
        jitter=True,
        wave_max=_WAVE_MAX,
    )
    with traced("knowledge.source_claim", sources=len(names)):
        async with claim as held:
            if not held:
                yield False
                return
            hold = _Hold(names)
            token = _held.set((*_held.get(), hold))
            try:
                yield True
            finally:
                hold.active = False  # a child task that outlives the block sees it released
                _held.reset(token)


def claim_source(
    org: str, namespace: str, source_uri: str, *, wait_s: float = SOURCE_WAIT_S
) -> AbstractAsyncContextManager[bool]:
    """The source's claim: `async with` it yields whether it is held, waiting up to
    `wait_s` for another holder. LeaseUnavailable when the store cannot answer (nothing
    is written then), ClaimExpired when the block outlasts its share of the claim,
    ClaimNested on a nested take."""
    return _holding(frozenset({claim_name(org, namespace, source_uri)}), wait_s)


def claim_sources(
    org: str, namespace: str, source_uris: Sequence[str], *, wait_s: float = SOURCE_WAIT_S
) -> AbstractAsyncContextManager[bool]:
    """The claims of every source of `source_uris` (sorted, each once) as one hold, or
    none: yields whether all are held, taken in waves of 100 keys. Empty: True."""
    return _holding(frozenset(claim_name(org, namespace, u) for u in source_uris), wait_s)


def claim_keys(
    org: str, keys: Sequence[tuple[str, str]], *, wait_s: float = SOURCE_WAIT_S
) -> AbstractAsyncContextManager[bool]:
    """`claim_sources` for documents of any namespaces of the org: `keys` are
    (namespace, source_uri), taken sorted as one hold."""
    return _holding(frozenset(claim_name(org, ns, u) for ns, u in keys), wait_s)


def busy(what: str) -> OverloadedError:
    """The 503 of a source another writer holds past the wait."""
    return OverloadedError(
        f"another write of {what} holds it; nothing was written. Retry in {BUSY_RETRY_AFTER_S} s.",
        retry_after_s=BUSY_RETRY_AFTER_S,
        reason="source_busy",
    )


@asynccontextmanager
async def holding_source(
    org: str, namespace: str, source_uri: str, *, wait_s: float = SOURCE_WAIT_S
) -> AsyncIterator[None]:
    """`claim_source`, raising 503 OVERLOADED (`reason: "source_busy"`, `retry_after_s`
    2) when another holder keeps it past `wait_s`; nothing is written then."""
    async with claim_source(org, namespace, source_uri, wait_s=wait_s) as held:
        if not held:
            raise busy(source_uri)
        yield


@asynccontextmanager
async def holding_sources(
    org: str, namespace: str, source_uris: Sequence[str], *, wait_s: float = SOURCE_WAIT_S
) -> AsyncIterator[None]:
    """`claim_sources`, raising as `holding_source` does."""
    async with claim_sources(org, namespace, source_uris, wait_s=wait_s) as held:
        if not held:
            raise busy(f"{len(set(source_uris))} documents")
        yield


@asynccontextmanager
async def claim_or_held(
    org: str, namespace: str, source_uri: str, *, wait_s: float = 0
) -> AsyncIterator[bool]:
    """For a side effect of a write on a document: True without a lease when a claim this
    task holds (or the task that started it) covers the document, else `claim_source`.
    A route never calls it, so a route that nests a take still raises ClaimNested."""
    if claim_name(org, namespace, source_uri) in _active_names():
        yield True
        return
    async with claim_source(org, namespace, source_uri, wait_s=wait_s) as held:
        yield held


def held_keys(org: str, keys: Collection[tuple[str, str]]) -> frozenset[tuple[str, str]]:
    """The (namespace, source_uri) of `keys` whose claim a hold of this task (or the
    task that started it) covers. No I/O."""
    names = _active_names()
    return frozenset(k for k in keys if claim_name(org, *k) in names)


def _active_names() -> set[str]:
    return {name for hold in _held.get() if hold.active for name in hold.names}


@dataclass(frozen=True)
class Heads:
    # Each source's newest row, a deleted one included; None for a source with no row.
    rows: dict[str, DocumentRow | None]
    # The sources whose newest row is at another version than the one the write read
    # before its claim. An erasure's rewrite of a name in place moves none.
    moved: frozenset[str]


def _names_person(row: DocumentRow | None) -> bool:
    """Whether a column of `row` names a person (`PERSON_COLUMNS`): a user erasure writes
    ERASED over such a name in place, so the row's version does not say it is as read."""
    return row is not None and any(getattr(row, c) not in ("", ERASED) for c in PERSON_COLUMNS)


async def heads_under_claim(
    org: str,
    namespace: str,
    read: Mapping[str, DocumentRow | None],
    *,
    unserved: Collection[str] = (),
) -> Heads:
    """Each source's head, read under its claim as an own write (`own_write` of
    `documents.get_many_by_uris`), for a write that read `read` before the claim
    (source_uri -> the row it read, None for none): one narrow read of every source's
    version, without its text, and the whole row read again only for the sources whose
    version differs and for those whose row as read names a person (`_names_person`),
    so the write stores the names the source holds now. Any other source answers the row
    the caller read. A source read whole is moved when its version is not the one read.
    `unserved`: the sources whose row as read the caller's label scope does not admit,
    each read whole as private work apart from the request (`labels.unserved_apart`), so
    the request's counted statements, memos, notes and the lines that carry its request id
    show nothing of a row its caller cannot read: a write at an address that held nothing
    when it read sends no such read unless a write landed there since. It is decided from
    the row read before the claim, so two races shift one counted statement: the caller's
    own write that replaced a hidden head since is read as private work, and a hidden write
    landed since an empty read is read as counted work."""
    # not served: a write's prior row; the write serves no text
    uris = list(read)
    versions = await documents_repo.document_heads(
        org, namespace, uris, deleted=True, own_write=True
    )
    whole = [
        u
        for u in uris
        if (versions[u].version if u in versions else 0) != documents_repo.version_of(read[u])
        or _names_person(read[u])
    ]
    hidden = [u for u in whole if u in unserved]
    fresh = await documents_repo.get_many_by_uris(
        org,
        namespace,
        [u for u in whole if u not in hidden],
        include_superseded=True,
        own_write=True,
    )
    if hidden:
        with write_labels.unserved_apart():
            fresh += await documents_repo.get_many_by_uris(
                org, namespace, hidden, include_superseded=True, own_write=True
            )
    again = {d.source_uri: d for d in fresh}
    rows = {u: again.get(u) if u in whole else read[u] for u in uris}
    version_of = documents_repo.version_of
    return Heads(
        rows=rows,
        moved=frozenset(u for u in whole if version_of(rows[u]) != version_of(read[u])),
    )


async def document_pair(org: str, namespace: str, source_uri: str) -> Pair[DocumentRow]:
    """The live document at `source_uri` under `namespace`'s target and under the target's
    derived shadow, each read as an own write is, side by side, whatever the request's
    label scope admits, split by that scope (`server.memory.domain.labels.pair_of`): the
    one the request is served and the rest. A delete reads it under the address's claim,
    the same for both names (`claim_name`). A write reads it before its claim, since the
    label it computes from the served document decides where the write is stored and the
    write is embedded before the claim: it reads the head it lands over, and the other
    name's document it removes, again under the claim. A person's kept version of the
    document is on the pair's kept side (`labels.document_pair`). The target's read counts
    in the request and takes a document there that carries a removal its caller does not
    hold, so in an org that may hold one the request holds its store figures back
    (`request_work.withhold_store_parts_in`); the shadow's runs uncounted
    (`documents._newest`)."""
    # not served: a write's prior rows; the caller serves no text
    await request_work.withhold_store_parts_in(org)
    found = await asyncio.gather(
        *(
            documents_repo.get_one(org, name, source_uri, own_write=True)
            for name in naming.key_names(namespace)
        )
    )
    # The call's audit rows name the document it is served only to its label's readers.
    return await write_labels.document_pair(org, namespace, [r for r in found if r is not None])


async def served_document(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    include_superseded: bool = False,
    own_write: bool = True,
) -> DocumentRow | None:
    """The document at `source_uri` the request is served under `namespace`'s target and
    the target's derived shadow: of the head under each name, read side by side, the row
    the address is judged by that the request's label scope of the target admits
    (`judged_head`), as `document_pair` serves a live one. The shadow is read when the
    scope may read a row there (`label_scope.reads_shadows`, a capped shadow included), as
    a search or a listing reads it, since no other live shadow row could be served. The
    shadow's read runs uncounted in the request (`documents._newest`), so a row there the
    scope hides adds nothing to the request's counted work; the target's, which takes its
    row whatever label columns it carries, holds the request's store figures back by the
    scope and the org (`documents.judged_scope`). `include_superseded` keeps a deleted
    head, as `documents.get_one` does, served only when neither name holds a live document
    and it is the newest deleted one: a delete's tombstone outranks the live document under
    the other name by version, and a live or newer row under the other name outranks a
    tombstone whatever label it carries. So a tombstone a labelled write left under the
    target when it moved the document into the shadow answers, to a reader who does not
    read that row's set, as an address that holds nothing. With it the shadow is read
    whatever the scope reads there, unless the org holds no labelled row or the target is
    a reserved name (`documents.judges_deleted_heads`), where no shadow row can outrank a
    tombstone: the names read follow the scope, the name and the org's label state, never
    what the address holds. Each head is read as an own write is unless `own_write` is
    False, for a read that holds its own consistency (`documents.get_one`)."""
    # served: hidden_text.served — knowledge.get serves the text of the row returned, which
    # the scope admits, through it (`document_reads._get_output`)
    target = naming.target_of(namespace)
    scope = await documents_repo.judged_scope(org, namespace)
    names = await _head_names(org, target, scope, deleted=include_superseded)
    found = await asyncio.gather(
        *(
            documents_repo.get_one(
                org, name, source_uri, include_superseded=include_superseded, own_write=own_write
            )
            for name in names
        )
    )
    served = judged_head(found, scope)
    if served is not None:
        # The call's audit rows name the document it is served only to its label's readers.
        audit_label.note(served)
    return served


def judged_head[R: (DocumentRow, dict[str, Any])](
    found: Iterable[R | None], scope: label_scope.LabelScope
) -> R | None:
    """Of `found`, an address's newest row under each name it is held under (a document's
    row, or a head's columns as `documents.head_reach` reads them), the row the address is
    answered by, judged as `documents.label_split` judges an address
    (`label_scope.judged_rows`): the live rows, else the newest deleted one. Of those, the
    newest `scope`, the request's label scope of the target, admits; None when it admits
    none, which answers as an address that holds nothing. So a tombstone that a live or
    newer row under the other name outranks is served to no reader, whatever label that
    row carries. A person's kept version (`label_scope.holds_kept` over the row's entries)
    that `scope` does not admit decides nothing: the address is judged as if no one kept a
    version."""
    heads: list[dict[str, Any]] = []
    for row in found:
        if row is None:
            continue
        get = row.get if isinstance(row, dict) else partial(getattr, row)
        if label_scope.admits(row, scope) or not label_scope.holds_kept(
            get("input_namespaces", None) or ()
        ):
            version = int(get("version", 0))
            heads.append(
                {"superseded_at": get("superseded_at", None), "version": version, "row": row}
            )
    judged = label_scope.judged_rows(heads, deleted_column="superseded_at")
    admitted = [j for j in judged if label_scope.admits(j["row"], scope)]
    best = max(admitted, key=lambda j: int(j["version"]), default=None)
    return None if best is None else best["row"]


async def _head_names(
    org: str, target: str, scope: label_scope.LabelScope, *, deleted: bool
) -> list[str]:
    """The names a read of `target`'s heads sends: the target and each derived shadow the
    scope may read a row of (`label_scope.reads_shadows`, a capped shadow included), as a
    search or a listing reads it, since no other live shadow row could be served. With
    `deleted`, the target's shadow whatever the scope reads there, since a row there the
    scope hides can outrank a tombstone under the target, unless the org holds no labelled
    row or the target is a reserved name (`documents.judges_deleted_heads`). Decided by
    the scope, the name and the org's label state, never by a row."""
    if deleted and await documents_repo.judges_deleted_heads(org, target):
        return naming.key_names(target)
    return [target, *label_scope.reads_shadows(scope, [target])]


async def served_documents(
    org: str, namespace: str, source_uris: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """The live document at each of `source_uris` the request is served, by address, with
    its version, revision and label columns alone (`documents_repo.head_reach`, as an own
    write): one read of each name for every address, the names read at once. The heads
    are split as a write's pair is (`write_labels.served_by`), not by `label_scope.admits`
    as `served_document` chooses: a kept version is served to its person alone, none under
    the per-item mode `none`, and a capped shadow's sets the loader did not read are read
    by id, which a failure refuses. The shadow's read and that read by id run uncounted
    in the request (`documents._newest`, `write_labels.with_capped_kept`); the target's
    holds the request's store figures back by the scope and the org
    (`documents.judged_scope`). A read that judges heads by
    `label_scope.admits` uses `served_heads`. An address with no served document is
    absent. Each one served is noted for the request's audit rows that name its address
    (`audit_label.note`)."""
    target = naming.target_of(namespace)
    scope = await documents_repo.judged_scope(org, namespace)
    uris = list(dict.fromkeys(source_uris))
    held: dict[str, list[dict[str, Any]]] = {}
    for found in await asyncio.gather(
        *(
            documents_repo.head_reach(org, name, uris)
            for name in (target, *label_scope.reads_shadows(scope, [target]))
        )
    ):
        for uri, row in found.items():
            held.setdefault(uri, []).append(row)
    out: dict[str, dict[str, Any]] = {}
    # Every address at once: a capped shadow's unknown sets take one read.
    for uri, served in (await write_labels.served_by(org, held, scope)).items():
        if served is not None:
            out[uri] = served
            audit_label.note({**served, "org": org, "source_uri": uri})
    return out


async def served_heads(
    org: str,
    namespace: str,
    source_uris: Sequence[str],
    *,
    deleted: bool = True,
    own_write: bool = True,
    sized: bool = False,
) -> dict[str, dict[str, Any]]:
    """The head at each of `source_uris` the request is served, a deleted one included
    unless `deleted` is False, by address, as `served_document` chooses one: of the newest
    row under `namespace`'s target and under the derived shadow, the row the address is
    judged by that the request's label scope admits (`judged_head`), read under the names
    `served_document` reads (`_head_names`), so with `deleted` a tombstone a live or newer
    row under the other name outranks is served to no reader. Each with its version,
    deletion, revision and label columns alone, and with `sized` the UTF-8 bytes of its
    text (`documents_repo.head_reach`, as an own write unless `own_write` is False): one
    read of each name for every address, the names read at once. The rows are judged in
    process and no label set is read, and the shadows' reads run uncounted in the request
    (`documents._newest`), so the work the request counts is the same whatever a shadow
    holds at an address; the target's holds the request's store figures back by the scope
    and the org (`documents.judged_scope`). An address with no head the scope admits is
    absent, as one that holds nothing. Each one served is noted for the request's audit
    rows that name its address (`audit_label.note`)."""
    target = naming.target_of(namespace)
    scope = await documents_repo.judged_scope(org, namespace)
    uris = list(dict.fromkeys(source_uris))
    found = await asyncio.gather(
        *(
            documents_repo.head_reach(
                org, name, uris, deleted=deleted, own_write=own_write, sized=sized
            )
            for name in await _head_names(org, target, scope, deleted=deleted)
        )
    )
    out: dict[str, dict[str, Any]] = {}
    for uri in uris:
        served = judged_head((rows.get(uri) for rows in found), scope)
        if served is not None:
            out[uri] = served
            audit_label.note({**served, "org": org, "source_uri": uri})
    return out


async def served_document_heads(
    org: str, namespace: str, source_uris: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """The live head at each of `source_uris` that `knowledge.get` serves, by address, read
    without its text, as `served_heads` serves it, with the UTF-8 bytes of its text
    (`CONTENT_BYTES`), for each address the read of `namespace` does not withhold
    (`copy_freshness.served`), judged as `knowledge.get` judges it, under the request's
    label scope of the target. The caller notes each head on the run's record beside the
    reply's own rows (`citations.served_revision_heads`, `proposal_sources._documents`)."""
    scope = await documents_repo.judged_scope(org, namespace)
    uris = await copy_freshness.served(
        org, namespace, list(dict.fromkeys(source_uris)), scope=scope
    )
    return await served_heads(org, namespace, uris, deleted=False, sized=True)
