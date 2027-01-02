"""Legal holds: the reads every deleting path asks, the five `knowledge.legal_hold.*` ops,
and the admin-only hold fields of document and source reads.

A read of the holds is at sequential consistency (`sequential_reads()`): a hold placed a
moment ago on another replica counts. One that fails, or a row this build cannot parse,
means every document of the namespace is held (`HoldsUnreadable`). Every write of a
namespace's holds runs under its lease and builds the whole row from the row it read.
docs/architecture/legal-holds.md has the design."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from server.auth import authz, machines, reach, sharing
from server.auth import context as auth_context
from server.auth.fail_closed import keeping_unverified, note_answered_unverified
from server.auth.grant_claims import account_change
from server.code.domain.index.repo_documents import rid_of
from server.code.domain.index.repos import RegistryUnread
from server.core import ch, label_scope, leases, pg, request_work
from server.core.background import bounded_gather
from server.core.ch import decision_reads, sequential_reads
from server.core.cursors import decode_bound_key, encode_bound_key, not_issued
from server.core.datetimes import naive_utc_now_ms
from server.core.error_summary import error_summary
from server.core.errors import (
    AuthInsufficientError,
    BadConfigError,
    ErasureRunningError,
    GrantBusyError,
    HoldsUnreadableError,
    LegalHoldError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.field_classes import MASKED
from server.core.label_scope import LabelScope
from server.core.listed_names import quoted_name
from server.core.naming import is_mirror_name, shadow_of, target_of
from server.erasure.domain.scopes import HOLD_WAITS_MIGRATION
from server.knowledge.api.models_legal_holds import (
    HeldDocument,
    HoldConflicts,
    HoldTargetInput,
    HoldTargetOut,
    KnowledgeLegalHoldGetInput,
    KnowledgeLegalHoldGetOutput,
    KnowledgeLegalHoldListInput,
    KnowledgeLegalHoldListOutput,
    KnowledgeLegalHoldPlaceInput,
    KnowledgeLegalHoldPlaceOutput,
    KnowledgeLegalHoldReleaseInput,
    KnowledgeLegalHoldReleaseOutput,
    KnowledgeLegalHoldUpdateInput,
    KnowledgeLegalHoldUpdateOutput,
    Placement,
    StillHeld,
    TargetCoverage,
    WaitingErasure,
    WouldRun,
    WouldRunErasure,
)
from server.knowledge.api.models_legal_holds import Hold as HoldOut
from server.knowledge.app import code_readers, field_masking
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.legal_holds import (
    HOLD_TARGETS_MIGRATION,
    LEASE_TTL_S,
    LEGAL_HOLDS_MIGRATION,
    MAX_ACTIVE_HOLDS,
    MAX_TARGETS,
    PRESERVED,
    TARGET_KINDS,
    HeldSet,
    Hold,
    HoldsUnreadable,
    Target,
    held_set_in,
    held_set_of,
    hold_from_row,
    hold_label,
    lease_name,
    normalized_targets,
    parse_hold_label,
    placer_name,
    repository_record_name,
    source_names_of,
    target_key,
    unreadable_message,
    would_run_sha256,
)
from server.knowledge.domain.sources import (
    KnowledgeSource,
    mirror_synced,
    served,
    source_tag,
    source_tags,
)
from server.knowledge.store import documents as documents_store
from server.knowledge.store import legal_holds as store
from server.knowledge.store import pg_legal_holds
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.memory.app import decision_lineage
from server.memory.app.provenance import writer_actor
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

PLACE_NOT_READY = (
    "Legal holds can be placed once every Loom server runs this release, which keeps held "
    "documents out of every deletion and erasure. Try again in a few minutes."
)
# The loom.documents rows one list page's coverage reads: twice the largest namespace the
# design budgets for.
LIST_COVERAGE_ROWS = 500_000  # not a setting: bounds one list page's coverage read
# Not a setting: the addresses a release preview's decision and still_held counts read;
# its deletion counts are exact.
MAX_PREVIEW_ADDRESSES = decision_lineage.REMOVAL_EFFECTS_MAX
_TITLE_CUT = 120  # not a setting: a refusal's title length
_LABEL_READS_AT_ONCE = 8  # not a setting: an answer's namespaces whose titles are judged at once
_TARGET_LIMIT = (
    "A legal hold takes up to 500 targets, and for an admin whose labels may hide a "
    "document, each address a link is held at counts as one. Add a source instead of its "
    "documents, or place a second hold for the same matter."
)
_HOLD_LIMIT = (
    "This namespace has 200 active legal holds, the most it takes. Release one, or add "
    "targets to an existing hold."
)
_LEASE_BUSY = "another change to this namespace's legal holds is running; retry"
_DIRECTORY_BUSY = "the namespace's settings are being changed; retry"
_STALE = (
    "What this change lets run changed since the preview. Review the new counts and confirm again."
)
_CONFIRM = (
    "{what} lets deletions or erasures run. Preview with dry_run, then send confirm equal "
    "to the hold id and the dry run's preview_sha256."
)
# Whether this request's update changes the hold's matter: the transport builds the audit
# subject from the answer, which carries the new matter alone.
_reason_changed: ContextVar[bool] = ContextVar("loom_hold_reason_changed", default=False)


@dataclass(frozen=True, slots=True)
class _Recorded:
    """The counts a hold op's audit row records, over every document they cover, whoever
    sent the op: the row is the record of what a placement covered (`documents`) and of
    what a change let run (the deferred records, `documents`, and the erasures whose
    waiting documents it lets finish, `erasures`). Each reader is served the counts
    `served_counts.audit_counts_shown` allows."""

    documents: int
    erasures: int = 0


# What this request's audit row records (`_Recorded`). Unset, the row records each count
# as null.
_recorded: ContextVar[_Recorded | None] = ContextVar("loom_hold_recorded", default=None)


async def place_ready() -> bool:
    """Whether every replica of the fleet keeps held documents out of every deletion and
    erasure: each runs the migration of the erasure's hold waits."""
    return await machines.fleet_at(ch.get_client(), HOLD_WAITS_MIGRATION)


async def placement() -> Placement:
    """Whether a hold can be placed now: once every deleting path of the fleet, background
    and erasure ones included, honours holds. Never `not_in_release`, which only a server
    of an older release answers."""
    return "open" if await place_ready() else "rolling_out"


def _refuse_placement(state: Placement) -> None:
    if state == "rolling_out":
        raise OverloadedError(PLACE_NOT_READY, retry_after_s=30, reason="holds_not_ready")


# ============================================================
# Reads every deleting path asks
# ============================================================


async def _active_holds(org: str, namespace: str) -> list[Hold]:
    """The namespace's active holds, read fresh. HoldsUnreadable on a failed read, more
    active holds than this build takes, or a row it cannot parse."""
    try:
        with sequential_reads():
            rows = await store.active_rows(org, namespace)
    except Exception as e:  # an unread hold state means every document is held
        raise HoldsUnreadable(type(e).__name__) from e
    return _holds_of(rows)


# not a setting: an org.delete answer's bound on the holds it names
ORG_HOLDS_LISTED = 1000


async def active_in_org(org: str) -> list[tuple[str, str]]:
    """The org's active holds, as (namespace, hold id), by namespace and number, at most
    ORG_HOLDS_LISTED: what org.delete names, since an org's deletion takes them with it."""
    with sequential_reads():
        rows = await store.active_in_org(org, ORG_HOLDS_LISTED)
    return [(str(r["namespace"]), hold_label(int(r["hold_no"]))) for r in rows]


def _holds_of(rows: Sequence[Mapping[str, Any]]) -> list[Hold]:
    """One namespace's active hold rows, parsed. HoldsUnreadable on more active holds
    than this build takes, or a row it cannot parse."""
    if len(rows) > MAX_ACTIVE_HOLDS:
        raise HoldsUnreadable("more active holds than this build takes")
    return [hold_from_row(r) for r in rows]


async def held_set(org: str, namespace: str) -> HeldSet:
    """What the namespace's active holds cover, or in a mirror or a derived shadow what
    its namespace's holds cover there. HoldsUnreadable as `_active_holds`."""
    return held_set_in(namespace, await _active_holds(org, namespace))


def _admits(scope: LabelScope | None) -> Callable[[Mapping[str, Any]], bool] | None:
    """The label condition of one stored head under `scope`; None without a scope."""
    return None if scope is None else functools.partial(label_scope.admits, scope=scope)


async def _stored_heads(
    org: str, namespace: str, uris: Sequence[str], *, scope: LabelScope | None = None
) -> tuple[store.Presence, set[str]]:
    """The head names and titles of `uris` as ClickHouse stores them, and the addresses of
    `uris` that hold a tombstone a labelled write left whose moved row `scope` does not
    read (`documents.moved_away`, sent for every address of `uris` whatever it holds). A
    head `scope` does not admit, and such a tombstone, reads as none: neither has an entry
    in the first. HoldsUnreadable on a failed read of either."""
    admits = _admits(scope)
    try:
        with sequential_reads():
            stored, moved = await asyncio.gather(
                store.source_tags_of(org, namespace, list(uris), admits=admits),
                documents_store.moved_away(org, namespace, uris, scope),
            )
    except Exception as e:  # an unread head means the document is held
        raise HoldsUnreadable(type(e).__name__) from e
    return {uri: head for uri, head in stored.items() if uri not in moved}, moved


async def _presence(
    org: str, namespace: str, uris: Sequence[str], *, scope: LabelScope | None = None
) -> store.Presence:
    """The head names and titles of `uris`: those of the head ClickHouse stores and, under
    the Postgres authority, the source names of the head committed in Postgres at the
    address too, which ClickHouse may not store yet (`store.committed_names_of`, a keyed
    read, one statement per slice of `uris`), a head `scope` does not admit read as none,
    and none at an address it reads as holding nothing (`_stored_heads`). HoldsUnreadable
    on a failed read of either."""
    stored, moved = await _stored_heads(org, namespace, uris, scope=scope)
    try:
        committed = await store.committed_names_of(org, namespace, uris, admits=_admits(scope))
    except Exception as e:  # an unread head means the document is held
        raise HoldsUnreadable(type(e).__name__) from e
    return _with_names(stored, {u: names for u, names in committed.items() if u not in moved})


def _covered(
    held: HeldSet, uris: Sequence[str], presence: store.Presence
) -> dict[str, tuple[int, ...]]:
    out: dict[str, tuple[int, ...]] = {}
    for uri in uris:
        names = presence.get(uri, (frozenset(), ""))[0]
        if nos := held.covers(names, uri):
            out[uri] = nos
    return out


async def held_documents(
    org: str, namespace: str, uris: Sequence[str], *, held: HeldSet | None = None
) -> dict[str, tuple[int, ...]]:
    """The held ones of `uris`, with the numbers of the holds covering each: one held set
    (unless `held` is given), and when it names a source one read of the heads ClickHouse
    stores and, under the Postgres authority, one of the heads committed in Postgres
    (`_presence`, each a statement per slice of `uris`): a source target covers a document
    when either head carries its tag. HoldsUnreadable."""
    held = held if held is not None else await held_set(org, namespace)
    if held.empty() or not uris:
        return {}
    presence = await _presence(org, namespace, uris) if held.has_sources() else {}
    return _covered(held, uris, presence)


async def held_now(
    org: str, namespace: str, uris: Sequence[str]
) -> tuple[HeldSet, dict[str, tuple[int, ...]]]:
    """The namespace's held set and the held ones of `uris` it covers now
    (`held_documents`): what an erasure passes to its removals, and what it leaves for
    the holds' release. HoldsUnreadable."""
    held = await held_set(org, namespace)
    return held, await held_documents(org, namespace, uris, held=held)


async def erasure_owed(org: str, namespaces: Sequence[str], uris: Sequence[str]) -> set[str]:
    """The ones of `uris` an erasure waits on in any of `namespaces`: a hold covered the
    document when the erasure ran, and the release leg runs the erasure's steps for it
    once no hold keeps it, so a hold released since still owes it. One read of the
    waiting rows by address (`loom.erasure_hold_waits`, a ClickHouse table under either
    authority), whatever the number of namespaces. HoldsUnreadable on a failed read."""
    try:
        return set(await store.waiting_erasure_of(org, list(namespaces), list(uris)))
    except Exception as e:  # an unread wait means the erasure is owed
        raise HoldsUnreadable(type(e).__name__) from e


async def assert_not_held(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    verb: str,
    caller_is_admin: bool | None = None,
    named: int | None = None,
    prior_names: Mapping[str, frozenset[str]] | None = None,
    holds_of: str = "",
    scope: LabelScope | None = None,
) -> None:
    """Refuse a call that would delete, move (`verb` 'delete' or 'move') or strip the
    source tags of (`retag`) a held document of `uris`, or move a document over a held
    deleted one at its address in `namespace` without its source tags (`move_over`):
    LegalHoldError naming every held one, worded for a namespace admin (who reads the
    holds) or anyone else (who reads none) and for the `named` documents the call names
    (`uris` by default). A request narrowed to an audience is worded as anyone else's,
    whoever the caller and the audience are, as the hold ops answer no such request
    (`NARROW_REFUSED_PREFIXES`). HoldsUnreadableError, worded by `verb`, when the holds
    cannot be read. None for `caller_is_admin` asks the caller's role only when something
    is held.
    `prior_names` adds, per address, the source names of the row the caller read to its
    ClickHouse head's: under the Postgres authority a committed row may not be published
    there yet. `scope`, the request's label scope: a head it does not admit reads as
    none, and so does a tombstone a labelled write left when it moved the document into the
    derived shadow, which the request does not read the moved row of
    (`documents.moved_away`), so no refusal depends on, or names, a document the caller is
    not served. A mirror's refusal names no hold: nobody administers a mirror. `holds_of`: the
    namespace whose holds apply and whose admin reads them, when it is not the one the
    documents are stored in (a derived shadow's target); the refusal names it."""
    message = unreadable_message(verb)  # a verb no caller words fails before any read
    uris = list(dict.fromkeys(uris))
    if not uris:
        return
    holder = holds_of or namespace
    try:
        holds = await _active_holds(org, holder)
        held = held_set_in(holder, holds)
        if held.empty():
            return
        presence = (
            _with_names(await _presence(org, namespace, uris, scope=scope), prior_names or {})
            if held.has_sources()
            else {}
        )
    except HoldsUnreadable as e:
        raise HoldsUnreadableError(message) from e
    hits = _covered(held, uris, presence)
    if not hits:
        return
    admin = (
        not is_mirror_name(holder)
        and not reach.narrowed()
        and (
            caller_is_admin
            if caller_is_admin is not None
            else bool(await authz.row_reach(org, holder, Role.ADMIN))
        )
    )
    named = len(uris) if named is None else named
    if admin and named == 1 and not presence:
        presence = await _titles(org, namespace, uris, scope=scope)
    raise _refusal(verb, holder, named, uris, hits, holds, presence, admin=admin)


async def assert_tags_kept(
    org: str,
    namespace: str,
    writes: Mapping[str, tuple[DocumentRow | None, Sequence[str]]],
    *,
    verb: str = "retag",
    named: int | None = None,
    caller_is_admin: bool | None = None,
    holds_of: str = "",
) -> None:
    """Refuse a write (address -> its prior row, live or deleted, and the tags it writes)
    that drops a `source:*` tag of a held document: a hold on a source covers the
    documents carrying its tag, so dropping the tag would let the document go
    (`assert_not_held` with `verb`: `retag`, or `move_over` for a move's copies over
    deleted documents). Adding a tag is never refused, and a write that keeps every
    source tag of its prior row reads nothing. `named`, the documents the call names, is
    those of `writes` by default; `holds_of` as `assert_not_held` takes it."""
    dropping = {
        uri: source_names_of(prior.tags)
        for uri, (prior, tags) in writes.items()
        if prior is not None and source_tags(prior.tags) - source_tags(list(tags))
    }
    await assert_not_held(
        org,
        namespace,
        list(dropping),
        verb=verb,
        caller_is_admin=caller_is_admin,
        named=len(writes) if named is None else named,
        prior_names=dropping,
        holds_of=holds_of,
    )


def _with_names(presence: store.Presence, names: Mapping[str, frozenset[str]]) -> store.Presence:
    """`presence` with each address's `names` added to its head's."""
    out = dict(presence)
    for uri, more in names.items():
        head, title = out.get(uri, (frozenset(), ""))
        out[uri] = (head | more, title)
    return out


async def _titles(
    org: str, namespace: str, uris: Sequence[str], *, scope: LabelScope | None = None
) -> store.Presence:
    """The heads of `uris` as ClickHouse stores them, for a refusal's wording, a head
    `scope` does not admit read as none: the head committed in Postgres adds no title, so
    it is not read. {} on a failed read, which words the refusal by address."""
    try:
        return (await _stored_heads(org, namespace, uris, scope=scope))[0]
    except HoldsUnreadable:
        return {}


def _title(presence: store.Presence, uri: str) -> str:
    return _cut(presence.get(uri, (frozenset(), ""))[1] or uri)


def _cut(title: str) -> str:
    return title if len(title) <= _TITLE_CUT else title[: _TITLE_CUT - 1] + "…"


def _refusal(
    verb: str,
    namespace: str,
    named: int,
    uris: Sequence[str],
    hits: Mapping[str, tuple[int, ...]],
    holds: Sequence[Hold],
    presence: store.Presence,
    *,
    admin: bool,
) -> LegalHoldError:
    held = [u for u in uris if u in hits]
    labels = [hold_label(n) for n in sorted({n for u in held for n in hits[u]})]
    # The namespace of the held documents and their holds: a hold id names a hold only
    # with it, and a move over a held deleted document is refused for its destination.
    detail: dict[str, Any] = {
        "namespace": namespace,
        "source_uri": held[0],
        "held": held,
        "held_count": len(held),
    }
    if admin:
        detail["hold_ids"] = labels
    first = next(h for h in holds if h.hold_no == hits[held[0]][0])
    said = _Said(namespace, named, len(held), labels, first, _title(presence, held[0]))
    words = _over_message(said, admin) if verb == "move_over" else _message(verb, said, admin)
    return LegalHoldError(words, **detail)


@dataclass(frozen=True, slots=True)
class _Said:
    """What a refusal names: the namespace of the held documents, how many documents the
    call names and how many of them are held, the labels of the holds covering them, and
    the first held one's first hold and title."""

    namespace: str
    named: int
    held: int
    labels: list[str]
    hold: Hold
    title: str

    def on_hold(self) -> str:
        h = self.hold
        return (
            f"is on legal hold {h.label} ({h.reason}), placed by {placer_name(h.placed_by)} "
            f"on {h.placed_at:%Y-%m-%d}"
        )


def _message(verb: str, said: _Said, admin: bool) -> str:
    """The refusal of a delete, a move or a retag of held documents."""
    done = {"delete": "deleted", "move": "moved", "retag": "written"}[verb]
    n, m = said.held, said.named
    if m > 1 and admin:
        keep = " Keep their source tags in the write." if verb == "retag" else ""
        are = "is" if n == 1 else "are"
        return (
            f"{n} of these {m} documents {are} on legal hold ({', '.join(said.labels)}), so "
            f"nothing was {done}.{keep}"
        )
    if m > 1:
        if verb == "retag":
            return (
                f"A namespace admin has preserved {n} of these {m} documents, so their "
                "source:* tags can't be changed now. Keep them in the write."
            )
        return f"A namespace admin has preserved {n} of these {m} documents, so nothing was {done}."
    if not admin:
        return PRESERVED["retag" if verb == "retag" else "delete"]
    if verb == "retag":
        return (
            f"'{said.title}' {said.on_hold()}, so its source tags can't be removed while the "
            "hold covers it. Keep them in the write."
        )
    return f"'{said.title}' {said.on_hold()}, so it can't be {done} while the hold covers it."


def _over_message(said: _Said, admin: bool) -> str:
    """The refusal of a move whose copies would drop the source tags of held deleted
    documents at their addresses in `said.namespace`, where the move writes. One document
    is worded alone, as its check under the claims words it: `refused_in_move` adds what
    the call moved."""
    n, m, ns = said.held, said.named, said.namespace
    if m > 1:
        what = "a deleted document" if n == 1 else "deleted documents"
        where = "its address" if n == 1 else "their addresses"
        by = f"on legal hold ({', '.join(said.labels)})" if admin else "a namespace admin preserved"
        return (
            f"{n} of these {m} documents would drop the source tags of {what} {by} at "
            f"{where} in {ns}, so nothing was moved."
        )
    if not admin:
        return (
            f"A namespace admin has preserved a deleted document at this address in {ns}, so "
            "a document moved over it must keep its source tags now."
        )
    return (
        f"The deleted document '{said.title}' at this address in {ns} {said.on_hold()}, so a "
        "document moved over it must keep its source tags while the hold covers it."
    )


def refused_in_move(
    e: LegalHoldError | HoldsUnreadableError, doc: DocumentRow, *, named: int, moved: list[str]
) -> LegalHoldError | HoldsUnreadableError:
    """A move's refusal of one of its `named` documents (`doc`) alone: met under its claims,
    by a hold placed, or the holds unread, since the call's check, or by waiting erasures
    that could not be read. The call's other documents moved on and stay moved. Worded so,
    with the call's documents that moved in `moved`."""
    if isinstance(e, HoldsUnreadableError):
        words = (
            unreadable_message("move")
            if named == 1
            else f"Loom couldn't check legal holds, so {_not_moved(doc, named, moved)} "
            "Try again in a minute."
        )
        return HoldsUnreadableError(words, source_uri=doc.source_uri, moved=moved)
    words = e.message if named == 1 else f"{_not_moved(doc, named, moved)} {e.message}"
    return LegalHoldError(words, **{**e.extra, "moved": moved})


def _not_moved(doc: DocumentRow, named: int, moved: list[str]) -> str:
    return (
        f"'{_cut(doc.title or doc.source_uri)}' was not moved; the call moved {len(moved)} "
        f"of its {named} documents."
    )


async def active_hold_count(org: str, namespace: str) -> int:
    """The namespace's active holds. HoldsUnreadable on a failed read."""
    try:
        with sequential_reads():
            return await store.active_count(org, namespace)
    except Exception as e:  # an unread hold state means a hold may be active
        raise HoldsUnreadable(type(e).__name__) from e


async def held_params_of(org: str, namespaces: Sequence[str]) -> dict[str, Any]:
    """The parameters a statement over the held documents of `namespaces` binds, each
    mirror among them paired with its namespace (`store.held_params_of`): read once for a
    walk of many pages. HoldsUnreadable when the mirror registry cannot be read."""
    try:
        return await store.held_params_of(org, namespaces)
    except Exception as e:  # an unread registry means every mirror copy is held
        raise HoldsUnreadable(type(e).__name__) from e


async def holds_version(org: str, namespaces: Sequence[str]) -> int:
    """The newest version of any legal hold of `namespaces`, 0 with none, in one read: it
    moves when a hold of any of them is placed, changed or released."""
    with sequential_reads():
        found = await store.holds_versions([(org, namespace) for namespace in namespaces])
    return max(found.values(), default=0)


async def namespaces_with_active_holds(
    org: str, namespaces: Sequence[str] | None = None
) -> set[str]:
    """The namespaces of `org` (of `namespaces`) with an active hold. HoldsUnreadable."""
    try:
        with sequential_reads():
            return await store.active_namespaces(org, namespaces)
    except Exception as e:  # an unread hold state means every namespace is held
        raise HoldsUnreadable(type(e).__name__) from e


# ============================================================
# Coverage: a fixed number of statements per answer
# ============================================================


def holdable(src: KnowledgeSource) -> bool:
    """Whether a hold may name `src`: a source whose copies live in its namespace, or one
    the sync writes into the namespace's mirror, whose copies there the hold keeps."""
    return served(src) or mirror_synced(src)


@dataclass(frozen=True, slots=True)
class _Sources:
    """The live sources a hold may name in a namespace, and those of them mirrored."""

    live: set[str]
    mirrored: set[str]

    @classmethod
    def of(cls, srcs: Iterable[KnowledgeSource]) -> _Sources:
        held = [s for s in srcs if holdable(s)]
        return cls({s.name for s in held}, {s.name for s in held if mirror_synced(s)})


@dataclass(frozen=True, slots=True)
class Coverage:
    per_target: dict[str, int]  # Target.key() -> addresses covered
    documents: int  # distinct addresses
    source_state: dict[str, str]  # source name -> live | retired
    document_titles: dict[str, str]  # document target -> its head's title; absent: no row
    # The source targets whose copies in the namespace's mirror the hold keeps, uncounted.
    mirrored: frozenset[str] = frozenset()


def _target_count(
    t: Target,
    combos: Mapping[frozenset[str], int],
    presence: Mapping[str, tuple[frozenset[str], str]],
    repos: Mapping[str, int],
) -> int:
    """The addresses one target covers: a source's heads by tag, a repository's document
    set, or a document's row."""
    if t.kind == "source":
        return sum(n for combo, n in combos.items() if t.value in combo)
    if t.kind == "repository":
        return repos.get(t.value, 0)
    return int(t.value in presence)


def _coverage_of(
    hold: Hold,
    combos: Mapping[frozenset[str], int],
    presence: Mapping[str, tuple[frozenset[str], str]],
    repos: Mapping[str, int],
    sources: _Sources,
) -> Coverage:
    """A hold's coverage from the head-tag combinations, the document presence and the
    repository document counts of its namespace: grouping heads by the combination of
    held tags they carry keeps `documents` distinct although per-target counts overlap.
    A repository document carries no source tag, so its set is counted apart, and an
    address target inside it once. A mirrored source's copies live in the mirror, which
    no namespace reader's count reaches: it is counted for its namespace's own copies."""
    names = {t.value for t in hold.targets if t.kind == "source"}
    docs = [t.value for t in hold.targets if t.kind == "document"]
    rids = {t.value for t in hold.targets if t.kind == "repository"}
    per_target = {t.key(): _target_count(t, combos, presence, repos) for t in hold.targets}
    by_source = sum(n for combo, n in combos.items() if combo & names)
    by_address = sum(
        1 for u in docs if u in presence and not presence[u][0] & names and rid_of(u) not in rids
    )
    return Coverage(
        per_target=per_target,
        documents=by_source + by_address + sum(repos.get(r, 0) for r in rids),
        source_state={n: "live" if n in sources.live else "retired" for n in names},
        document_titles={u: presence[u][1] for u in docs if u in presence},
        mirrored=frozenset(names & sources.mirrored),
    )


@dataclass(frozen=True, slots=True)
class _Counted:
    """The request's label scope of some namespaces, and those of them whose hold counts
    it is answered (`label_scope.keeps_every_row`): a hold's counts are the record of
    what it keeps and of what its release lets run, every document of its namespace
    counted, so they go whole to a caller whose labels hide no row there and to no other
    caller in part. `waits` is the scope a shadow's waiting rows are judged under
    (`store.waiting_erasure_counts`): None for a request with no caller (a worker, auth
    off), which has no reader to hide a row from, so every row counts, as
    `label_scope.keeps_every_row` reasons; its plain scope reads no shadow set and would
    leave every shadow row out."""

    scope: LabelScope
    whole: frozenset[str]
    waits: LabelScope | None
    # Whether the org may hold a labelled row (`label_scope.may_hold_labelled_rows`): one
    # that may not keeps no row in a derived shadow, so `waits` leaves no row out there.
    labelled: bool = True

    def admits(self, namespaces: Iterable[str]) -> Callable[[Mapping[str, Any]], bool] | None:
        """The label condition of a head of `namespaces` that names a document, None
        where the caller reads every row of each: a title or an address the answer names
        is that of a head it is served."""
        return None if self.whole.issuperset(namespaces) else _admits(self.scope)

    def judged(self, namespace: str) -> LabelScope | None:
        """The scope a document of `namespace` a hold names is judged under by its rows
        under the namespace and its derived shadow (`documents.label_hidden` with
        `deleted_heads`), or None where no such judgement is read: in an org that may hold
        no labelled row (`labelled`), and for a caller who reads every row of both
        (`whole`), a request with no caller among them, whose plain scope reads no shadow
        set and which has no reader to hide a row from (`label_scope.keeps_every_row`)."""
        plain = not self.labelled or namespace in self.whole
        return None if plain else self.scope

    def narrowed(self, namespace: str) -> bool:
        """Whether a document value of `namespace` is taken as every address it may name a
        document by, no document read (`_forms`): for a caller whose scope leaves rows of
        the namespace out, and for one judged (`judged`) under a scope that cannot tell
        which rows of the shadow they read (`_judges_shadow`), which would hide a moved
        document they read. A hold errs toward holding more: it is kept past the request,
        where a read under such a scope serves fewer rows."""
        if self.scope.leaves_out(namespace):
            return True
        return self.judged(namespace) is not None and not _judges_shadow(self.scope, namespace)


def _judges_shadow(scope: LabelScope, namespace: str) -> bool:
    """Whether `scope` tells which rows of `namespace`'s derived shadow its caller reads:
    it lacks no set the request reads (`label_scope.sets_unvouched`: the sets or a grant
    went unread, or a set that carries items went unchecked or past a bound), and a capped
    shadow's sets are judged by what the request holds (`admit`), not by the ids the
    loader read alone, as a scope under the Postgres memory authority keeps them."""
    capped = shadow_of(namespace) in scope.capped
    return label_scope.sets_unvouched(scope) is None and not (capped and scope.admit is None)


async def _counted(org: str, namespaces: Iterable[str], *, labelled: bool = True) -> _Counted:
    """`_Counted` of `namespaces` under the request's label scope, decided by the label
    state alone, before any count is read."""
    names = sorted(set(namespaces))
    scope = await label_scope.scope(org, names)
    whole = frozenset(n for n in names if label_scope.keeps_every_row(scope, n))
    waits = None if auth_context.current_auth() is None else scope
    return _Counted(scope, whole, waits, labelled)


async def _held_back(org: str) -> bool:
    """Before a hold op's first statement: where the org may hold a labelled row
    (`label_scope.may_hold_labelled_rows`), hold the request's store figures back
    (`request_work.withhold_store_parts`), since its reads take every row of the namespace
    whatever the caller reads. Clears what an earlier op of the request recorded
    (`_recorded`). Returns whether the org may hold a labelled row."""
    _recorded.set(None)
    labelled = await label_scope.may_hold_labelled_rows(org)
    if labelled:
        request_work.withhold_store_parts()
    return labelled


async def _counting(org: str, namespaces: Iterable[str]) -> _Counted:
    """`_held_back`, then `_counted` of `namespaces`: the start of a hold op that names
    its namespace."""
    labelled = await _held_back(org)
    return await _counted(org, namespaces, labelled=labelled)


async def coverage(
    org: str, namespace: str, holds: Sequence[Hold], counted: _Counted, *, written: bool = False
) -> dict[int, Coverage]:
    """What holds of one namespace, stored or not, cover: one combination read over their
    source targets and one count over their repository targets where `counted` answers
    the namespace's counts, one presence read over their document targets, which names
    their titles from the heads the caller is served (`_hidden_targets`, `written` as it
    takes it), and one source list."""
    names = sorted({t.value for h in holds for t in h.targets if t.kind == "source"})
    docs = list(dict.fromkeys(t.value for h in holds for t in h.targets if t.kind == "document"))
    rids = sorted({t.value for h in holds for t in h.targets if t.kind == "repository"})
    whole = namespace in counted.whole
    combos = await store.source_combos(org, namespace, names) if whole else {}
    presence = await store.source_tags_of(org, namespace, docs, admits=counted.admits([namespace]))
    hidden = await _hidden_targets(org, holds, counted, written=written)
    presence = {u: p for u, p in presence.items() if (namespace, u) not in hidden}
    repos = await store.repository_counts(org, namespace, rids) if whole else {}
    sources = _Sources.of(await sources_store.list_sources(org, namespace))
    return {h.hold_no: _coverage_of(h, combos, presence, repos, sources) for h in holds}


async def page_coverage(
    org: str, holds: Sequence[Hold], counted: _Counted
) -> dict[tuple[str, int], Coverage]:
    """What stored holds of any namespaces cover, their targets read inside: one
    combination read and one repository count (when a hold names a repository) over the
    holds of the namespaces `counted` answers the counts of, one presence read, which
    names titles from the heads the caller is served (`_hidden_targets`), and one source
    list for the whole page."""
    if not holds:
        return {}
    pairs = [(h.namespace, h.hold_no) for h in holds]
    whole = [h for h in holds if h.namespace in counted.whole]
    countable = [(h.namespace, h.hold_no) for h in whole]
    combos = await store.page_source_combos(org, countable) if countable else {}
    presence = await store.page_document_presence(
        org, pairs, admits=counted.admits(h.namespace for h in holds)
    )
    hidden = await _hidden_targets(org, holds, counted)
    presence = {k: p for k, p in presence.items() if k not in hidden}
    repos = (
        await store.page_repository_counts(org, countable)
        if any(t.kind == "repository" for h in whole for t in h.targets)
        else {}
    )
    namespaces = sorted({h.namespace for h in holds})
    by_ns: dict[str, list[KnowledgeSource]] = {ns: [] for ns in namespaces}
    for src in await sources_store.active_sources_in(org, namespaces):
        by_ns.setdefault(src.namespace, []).append(src)
    out: dict[tuple[str, int], Coverage] = {}
    for h in holds:
        mine = {u: p for (ns, u), p in presence.items() if ns == h.namespace}
        counts = {rid: n for (ns, rid), n in repos.items() if ns == h.namespace}
        out[(h.namespace, h.hold_no)] = _coverage_of(
            h, combos.get(h.namespace, {}), mine, counts, _Sources.of(by_ns[h.namespace])
        )
    return out


async def _hidden_targets(
    org: str, holds: Sequence[Hold], counted: _Counted, *, written: bool = False
) -> set[tuple[str, str]]:
    """The document targets of `holds`, by namespace and address, that answer as an
    address holding nothing to the caller: beside a head the presence read leaves out,
    the tombstone a labelled write left under the namespace when it moved the document
    into the derived shadow under a set the caller does not read, which that read would
    title (`documents.label_hidden` with `deleted_heads`). Read for each namespace
    `counted` judges (`_Counted.judged`), under its scope, whatever the addresses hold,
    up to `_LABEL_READS_AT_ONCE` namespaces at once; none in an org that may hold no
    labelled row, where no shadow row outranks a tombstone and the presence read leaves
    out each head the scope leaves out. `written` for the answer of a hold this call
    stored, which a refusal would say failed: a label read that fails takes every
    document target it was to judge as hidden, so each answers a `null` title whatever
    is stored, and `degraded` names `hold_titles_unread`, under which such a `null`
    means the title was not read. Otherwise the failure refuses the answer."""
    docs: dict[str, list[str]] = {}
    for h in holds:
        named = [t.value for t in h.targets if t.kind == "document"]
        if named and counted.judged(h.namespace) is not None:
            docs.setdefault(h.namespace, []).extend(named)

    async def one(namespace: str, uris: list[str]) -> set[tuple[str, str]]:
        found = await documents_store.label_hidden(
            org, namespace, uris, scope=counted.scope, deleted_heads=True
        )
        return {(namespace, u) for u in found}

    try:
        with sequential_reads():  # where the last write is, as the heads are read
            found = await bounded_gather(
                _LABEL_READS_AT_ONCE, [one(ns, uris) for ns, uris in sorted(docs.items())]
            )
    except Exception as e:  # a stored hold's answer withholds titles, never refuses
        if not written:
            raise
        degradations.partial("knowledge", "hold_titles_unread", error_summary(e))
        return {(namespace, u) for namespace, uris in docs.items() for u in uris}
    return set().union(*found)


async def _titles_hidden(
    org: str, namespaces: Collection[str], *, written: bool = False
) -> frozenset[str]:
    """The namespaces of `namespaces` whose documents an answer names by address alone,
    each title reading MASKED: those where a field class is hidden from the request. A
    title can spell a classed value, and a hold's answer reads no item's values to mask
    it by. `written` for the answer of a hold this call stored, which a refusal would
    say failed: classes that cannot be read hide every title, and `degraded` says so."""
    try:
        masking = await field_masking.masking_for(org, namespaces)
    except field_masking.FieldClassesUnavailable as e:
        if not written:
            raise
        degradations.partial("knowledge", "field_classes_unread", error_summary(e.__cause__ or e))
        return frozenset(namespaces)
    return frozenset(ns for ns in namespaces if masking.names(ns))


def _target_out(t: Target, cov: Coverage, hidden: bool) -> HoldTargetOut:
    """One target on the wire; `hidden` when its namespace's document titles are withheld
    (`_titles_hidden`): '' (untitled) and None (no row at the address, or a title not read
    under `hold_titles_unread`, `_hidden_targets`) stay as they are."""
    if t.kind == "source":
        return HoldTargetOut(
            kind="source",
            value=t.value,
            source_state="live" if cov.source_state.get(t.value) == "live" else "retired",
            title="",
        )
    if t.kind == "repository":
        return HoldTargetOut(kind="repository", value=t.value, title="")
    title = cov.document_titles.get(t.value)
    return HoldTargetOut(
        kind="document", value=t.value, title=MASKED if hidden and title else title
    )


def _hold_out(
    hold: Hold,
    cov: Coverage,
    deferred: Mapping[tuple[str, int], dict[str, int]] | None = None,
    waiting: Mapping[tuple[str, int], list[WaitingErasure]] | None = None,
    *,
    titles_hidden: AbstractSet[str],
    counted: _Counted,
) -> HoldOut:
    """`hold` on the wire; `titles_hidden` the namespaces whose document titles the
    answer withholds (`_titles_hidden`), asked of every caller. Where `counted` does not
    answer the namespace's counts, each count is null and `counts_withheld` says so."""
    mirrored = {f"source:{n}" for n in cov.mirrored}
    hidden = hold.namespace in titles_hidden
    whole = hold.namespace in counted.whole
    key = (hold.namespace, hold.hold_no)
    return HoldOut(
        hold_id=hold.label if hold.hold_no else "",
        namespace=hold.namespace,
        state="released" if hold.state == "released" else "active",
        reason=hold.reason,
        targets=[_target_out(t, cov, hidden) for t in hold.targets],
        placed_by=hold.placed_by,
        placed_at=hold.placed_at if hold.hold_no else None,
        updated_by=hold.updated_by,
        updated_at=hold.updated_at if hold.hold_no else None,
        released_by=hold.released_by,
        released_at=hold.released_at,
        coverage=[
            TargetCoverage(target=k, documents=v if whole else None, mirrored=k in mirrored)
            for k, v in cov.per_target.items()
        ],
        documents=cov.documents if whole else None,
        deferred_deletions=None if deferred is None or not whole else deferred.get(key),
        waiting_erasures=None if waiting is None or not whole else waiting.get(key),
        counts_withheld=not whole,
    )


async def deferred_by_hold(
    org: str, holds: Sequence[Hold]
) -> dict[tuple[str, int], dict[str, int]] | None:
    """Per (namespace, hold number), the documents whose deletion waits on each hold, by
    cause: the records of its source targets and of its repository targets (each
    recorded under `repo:<id>`), and those of its document targets that none of its
    source targets names. Two statements for a page of holds. A record held only through
    another source tag of its document is enforced but counted on no hold, and a mirror's
    records on none. A released hold answers {}; None, noted in `degraded`, when the
    count is unread."""
    active = [h for h in holds if h.state == "active" and h.hold_no]
    out: dict[tuple[str, int], dict[str, int]] = {
        (h.namespace, h.hold_no): {} for h in holds if h.hold_no
    }
    if not active:
        return out
    namespaces = sorted({h.namespace for h in active})
    try:
        counts = await store.deferred_counts(org, namespaces)
        on_docs = (
            await store.deferred_on_document_targets(org, namespaces)
            if any(t.kind == "document" for h in active for t in h.targets)
            else []
        )
    except Exception as e:  # noqa: BLE001 — a read never fails on holds
        log.warning("deferred deletions unread: %s", type(e).__name__)
        degradations.partial("knowledge", "hold_counts_unread", e)
        return None
    for h in active:
        names = {t.value for t in h.targets if t.kind == "source"}
        recorded = names | {
            repository_record_name(t.value) for t in h.targets if t.kind == "repository"
        }
        docs = {t.value for t in h.targets if t.kind == "document"}
        by_cause: Counter[str] = Counter()
        for (ns, name, cause), n in counts.items():
            if ns == h.namespace and name in recorded:
                by_cause[cause] += n
        for ns, uri, name, cause in on_docs:
            if ns == h.namespace and uri in docs and name not in recorded:
                by_cause[cause] += 1
        out[(h.namespace, h.hold_no)] = dict(sorted(by_cause.items()))
    return out


async def waiting_by_hold(
    org: str, holds: Sequence[Hold], scope: LabelScope | None
) -> dict[tuple[str, int], list[WaitingErasure]] | None:
    """Per (namespace, hold number), the erasures waiting on documents each hold keeps:
    the rows naming one of its source targets, at one of its document targets or in the
    document set of one of its repository targets, each counted once; a document of a
    derived shadow only where `scope` admits its head (`_Counted.waits`: None counts every
    row, for a request with no caller). One statement for a page of holds. A released
    hold answers []; None, noted in `degraded`, when the count is unread."""
    active = [h for h in holds if h.state == "active" and h.hold_no]
    out: dict[tuple[str, int], list[WaitingErasure]] = {
        (h.namespace, h.hold_no): [] for h in holds if h.hold_no
    }
    if not active:
        return out
    try:
        rows = await store.waiting_erasure_counts(
            org, sorted({h.namespace for h in active}), scope=scope
        )
    except Exception as e:  # noqa: BLE001 — a read never fails on holds
        log.warning("waiting erasures unread: %s", type(e).__name__)
        degradations.partial("knowledge", "hold_counts_unread", e)
        return None
    for h in active:
        names = {t.value for t in h.targets if t.kind == "source"}
        docs = {t.value for t in h.targets if t.kind == "document"}
        rids = {t.value for t in h.targets if t.kind == "repository"}
        per: dict[str, list[Any]] = {}
        for ns, eid, ref, name, uri, rid, n, turns in rows:
            if ns != h.namespace:
                continue
            if name in names or (uri and uri in docs) or (rid and rid in rids):
                entry = per.setdefault(eid, [ref, 0, 0])
                entry[0] = entry[0] or ref
                entry[1] += n
                entry[2] += turns
        out[(h.namespace, h.hold_no)] = [
            WaitingErasure(erasure_id=eid, reference=ref, documents=n, turns=t)
            for eid, (ref, n, t) in sorted(per.items())
        ]
    return out


async def assert_namespace_not_held(org: str, namespace: str, *, removal: str) -> None:
    """Refuse the removal of a namespace (`removal` names the op) while a legal hold is
    active on it: LegalHoldError naming the holds (every caller administers the
    namespace). HoldsUnreadableError when they cannot be read. One read; the caller holds
    the namespace's `account_change` lock, which a placement writes under."""
    try:
        holds = await _active_holds(org, namespace)
    except HoldsUnreadable as e:
        raise HoldsUnreadableError(unreadable_message("remove")) from e
    if not holds:
        return
    labels = [h.label for h in sorted(holds, key=lambda h: h.hold_no)]
    what = "deleted" if removal in ("delete", "namespace.delete") else "removed"
    raise LegalHoldError(
        f"This namespace has active legal holds ({', '.join(labels)}), so it can't be {what} "
        "while they are active.",
        hold_ids=labels,
        namespace=namespace,
        removal=removal,
    )


# ============================================================
# Table TTLs (a TTL cannot honour a hold) and the shared lock
# ============================================================


def table_ttl_reason(namespace_retention_days: int) -> tuple[str, str]:
    """`(ttl, message)` when a table TTL can delete the namespace's documents or their
    chunks, `("", "")` when none can: `ttl` is `deployment` or `namespace`."""
    from server.storage.retention_overrides import namespace_retention_applies

    if settings.retention_documents_days or settings.retention_chunks_days:
        return (
            "deployment",
            "this deployment deletes documents or their chunks by age "
            "(LOOM_RETENTION_DOCUMENTS_DAYS or LOOM_RETENTION_CHUNKS_DAYS), which cannot "
            "honour a legal hold; the operator unsets them first",
        )
    if namespace_retention_days and (
        namespace_retention_applies("loom.documents") or namespace_retention_applies("loom.chunks")
    ):
        return (
            "namespace",
            f"the namespace's retention_days ({namespace_retention_days}) deletes its "
            "documents by age, which cannot honour a legal hold; set it to 0 first, or use "
            "a source's retention",
        )
    return "", ""


async def _refuse_table_ttl(org: str, namespace: str) -> None:
    days = await store.namespace_retention_days(org, namespace)
    ttl, message = table_ttl_reason(days)
    if ttl:
        extra = {"retention_days": days} if ttl == "namespace" else {}
        raise BadConfigError(message, reason="table_ttl", ttl=ttl, **extra)


async def _refuse_key_step(org: str, namespace: str) -> None:
    """Under the Postgres authority, refuse a placement, or an update that adds targets,
    while an erasure of a content namespace the hold would keep is between its hold read
    and its key deletion (`content_directory.begin_key_step`): it reads the holds under this
    directory row."""
    if pg.enabled() and await pg_legal_holds.in_key_step(org, namespace):
        raise ErasureRunningError(
            "an erasure of this namespace is running: place the hold or add its targets once "
            "it finishes (erasure.status)"
        )


@asynccontextmanager
async def _holds_lease(org: str, namespace: str) -> AsyncIterator[None]:
    """The lease of every write of the namespace's holds."""
    try:
        async with leases.cluster_lease(lease_name(org, namespace), ttl_s=LEASE_TTL_S):
            yield
    except leases.LeaseBusy as e:
        raise OverloadedError(_LEASE_BUSY, retry_after_s=2) from e


@asynccontextmanager
async def _directory_row(org: str, namespace: str) -> AsyncIterator[None]:
    """The namespace's directory row, which `namespace.register` holds while it changes
    the namespace's retention: lock order is always the holds lease, then this."""
    try:
        async with account_change(org, namespace):
            yield
    except GrantBusyError:
        raise OverloadedError(_DIRECTORY_BUSY, retry_after_s=2) from None


# ============================================================
# Handlers
# ============================================================


def _version(hold: Hold | None) -> int:
    return max(time.time_ns(), (hold.version if hold is not None else 0) + 1)


def hold_row(hold: Hold) -> dict[str, Any]:
    """Every column of `hold`'s row: the namespace's record, not a user's."""
    return {
        "org": hold.org,
        "namespace": hold.namespace,
        "hold_no": hold.hold_no,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "state": hold.state,
        "reason": hold.reason,
        "targets": [(t.kind, t.value, t.source_id) for t in hold.targets],
        "placed_by": hold.placed_by,
        "placed_at": hold.placed_at,
        "updated_by": hold.updated_by,
        "updated_at": hold.updated_at,
        "released_by": hold.released_by,
        "released_at": hold.released_at,
        "erased_at": hold.erased_at,
        "version": hold.version,
    }


def _targets(raw: Sequence[HoldTargetInput]) -> tuple[Target, ...]:
    return normalized_targets([(t.kind, t.value) for t in raw])


async def _addresses(
    org: str, namespace: str, values: Sequence[str], scope: LabelScope | None
) -> dict[str, str | None]:
    """The address of the stored document each of `values` names (a Slack or Drive link,
    another form of its address), or None (`sources.document_addresses_in`), for a
    caller who is not narrowed (`_Counted.narrowed`). With `scope` (`_Counted.judged`), a
    form whose document a labelled write moved into the derived shadow under a set the
    scope does not read holds nothing, so a link moves on to its next form; None reads
    every row."""
    # in-body: sources imports this module
    from server.knowledge.app import sources

    if not values:
        return {}
    return await sources.document_addresses_in(org, namespace, values, scope=scope)


async def _forms(org: str, namespace: str, values: Sequence[str]) -> dict[str, list[str]]:
    """Every address each of `values` may name a document by, the value as typed first
    (`sources.document_address_forms`): read from the text and the namespace's Slack team
    ids, never from a document, so what is stored at a form, and whether the caller is
    served it, changes nothing."""
    # in-body: sources imports this module
    from server.knowledge.app import sources

    return await sources.document_address_forms(org, namespace, values)


def _every_form(
    targets: Sequence[Target], forms: Mapping[str, Sequence[str]]
) -> tuple[Target, ...]:
    """`targets` with each document value taken as each of its `forms`, in their order
    (as given when it has none), each target once."""
    out: dict[str, Target] = {}
    for t in targets:
        values = (forms.get(t.value) or [t.value]) if t.kind == "document" else [t.value]
        for one in (replace(t, value=v) for v in values):
            out.setdefault(one.key(), one)
    return tuple(out.values())


def _readdressed(targets: Sequence[Target], found: Mapping[str, str | None]) -> tuple[Target, ...]:
    """`targets` with each document value `found` resolves taken as that address, each
    target once: a link and its address make one target, stored and answered as the
    address."""
    out: dict[str, Target] = {}
    for t in targets:
        if t.kind == "document" and (address := found.get(t.value)):
            t = replace(t, value=address)
        out.setdefault(t.key(), t)
    return tuple(out.values())


async def _of_hold(
    org: str, namespace: str, hold: Hold, targets: Sequence[Target], counted: _Counted
) -> tuple[Target, ...]:
    """Targets to remove from `hold` (or asked what removing them lets go). A document
    value the hold names is that target alone. For a caller who is not narrowed
    (`_Counted.narrowed`), each other document value is taken as the address of the
    stored document it names that the caller is served (`_addresses`, under
    `_Counted.judged`). For a narrowed caller, each other document value is taken as every
    form of it the hold names (`_forms`), as placing it held every form, less any form a
    document target the removal keeps also gives, so a channel-day two links share stays
    held; no document is read. A value that names none stays as given, and is refused as
    no target of the hold."""
    named = {t.value for t in hold.targets if t.kind == "document"}
    asked = [t.value for t in targets if t.kind == "document" and t.value not in named]
    if not counted.narrowed(namespace):
        judged = counted.judged(namespace)
        return _readdressed(targets, await _addresses(org, namespace, asked, judged))
    if not asked:
        return tuple(targets)
    forms = await _forms(org, namespace, [*asked, *sorted(named)])
    held = {v: [a for a in forms[v] if a in named] for v in asked}
    gone = {t.value for t in targets if t.kind == "document"} | {
        a for f in held.values() for a in f
    }
    shared = {a for v in named - gone for a in forms[v]}
    return _every_form(targets, {v: [a for a in f if a not in shared] for v, f in held.items()})


async def _validated(
    org: str,
    namespace: str,
    targets: Sequence[Target],
    counted: _Counted,
    *,
    write: bool,
    taken: bool = False,
) -> tuple[Target, ...]:
    """`targets` with each source's id, once every source is one a hold may name and, for
    a caller whose counts of the namespace are answered (`_Counted.whole`), every
    repository has a document in the namespace (`unknown_repository`, the refusal a
    mistyped id gets). Any other caller may not be served a repository's documents, so
    each repository they name is held with no read of them, as `coverage` counts none of
    them for such a caller, and the answer does not depend on what is stored. A `write`
    naming a mirrored source or a repository waits until every server of the fleet keeps
    what such a hold covers.

    For a caller who is not narrowed (`_Counted.narrowed`), every document names a stored
    one of the namespace the caller is served: an address with a row, or a link or
    another form of a stored document's address, taken as that address; an address with
    no row is refused (`unknown_document`, the refusal a mistyped address gets). Where
    the caller is judged (`_Counted.judged`), an address whose row they are not served,
    the tombstone a labelled write left when it moved the document into the derived
    shadow under a set they do not read among them, is taken as one with no row: every
    form of every document is read with its labels, whatever it holds
    (`sources.judged_document_addresses`). For a narrowed caller each document value is
    taken as every address it may name a document by (`_forms`: the value as typed, then
    its other forms, among them any address it resolves to), and no document is read: a
    copy at any form is held whether or not the caller is served it, and the answer does
    not depend on what is stored. `taken` when the documents are the targets an earlier
    pass took (an update under its lease): a narrowed caller's documents are kept as
    given, since a form of a link can have forms of its own."""
    sources = {s.name: s for s in await sources_store.list_sources(org, namespace)}
    rids = [t.value for t in targets if t.kind == "repository"]
    whole = namespace in counted.whole
    repos = await store.repository_counts(org, namespace, rids) if whole else {}
    out: list[Target] = []
    gated = False
    for t in targets:
        if t.kind == "repository":
            if whole and t.value not in repos:
                raise BadConfigError(
                    f"no documents of repository repo:{t.value} in {quoted_name(namespace)}",
                    reason="unknown_repository",
                )
            gated = True
        if t.kind != "source":
            out.append(t)
            continue
        src = sources.get(t.value)
        if src is None:
            raise BadConfigError(
                f"no source {quoted_name(t.value)} in {quoted_name(namespace)}",
                reason="unknown_source",
            )
        if not holdable(src):
            raise BadConfigError(
                "legal holds apply to a source whose copies live in the namespace or in its mirror",
                reason="source_not_held",
            )
        gated = gated or mirror_synced(src)
        out.append(replace(t, source_id=src.source_id))
    if write and gated:
        await _require_targets_fleet()
    docs = [t.value for t in out if t.kind == "document"]
    if not docs:
        return tuple(out)
    if counted.narrowed(namespace):
        return tuple(out) if taken else _every_form(out, await _forms(org, namespace, docs))
    present = await store.source_tags_of(org, namespace, docs)
    if (judged := counted.judged(namespace)) is None:
        held = set(present)
        found = await _addresses(org, namespace, [u for u in docs if u not in held], None)
    else:
        # in-body: sources imports this module
        from server.knowledge.app import sources as sources_app

        found, hidden = await sources_app.judged_document_addresses(
            org, namespace, docs, scope=judged
        )
        held = present.keys() - hidden
    taken_as = {u: None if u in held else found.get(u) for u in docs}
    if missing := [u for u in docs if u not in held and taken_as[u] is None]:
        raise BadConfigError(
            f"no document {quoted_name(missing[0])} in {quoted_name(namespace)}",
            reason="unknown_document",
            missing=missing[:20],
        )
    return _readdressed(out, taken_as)


async def _require_targets_fleet() -> None:
    """Refuse a hold on a mirrored source or a repository until every server projects a
    namespace's holds onto its mirror and reads `repository` targets: an older one would
    retire a held mirrored copy, or read the hold as unreadable."""
    await machines.require_fleet(ch.get_client(), HOLD_TARGETS_MIGRATION)


def _unreadable(e: Exception) -> HoldsUnreadableError:
    log.warning("legal holds unread: %s", type(e).__name__)
    return HoldsUnreadableError(unreadable_message("holds"))


async def _active_or_503(org: str, namespace: str) -> list[Hold]:
    try:
        return await _active_holds(org, namespace)
    except HoldsUnreadable as e:
        raise _unreadable(e) from e


async def _stored_hold(org: str, namespace: str, hold_no: int) -> Hold:
    """The hold, any state; NotFoundError when the namespace has none of that number,
    HoldsUnreadableError when its row cannot be read."""
    try:
        with sequential_reads():
            got = await store.row(org, namespace, hold_no)
        hold = None if got is None else hold_from_row(got)
    except Exception as e:  # an unread hold is refused, never read as none
        raise _unreadable(e) from e
    if hold is None:
        raise NotFoundError(f"no legal hold {hold_label(hold_no)} in {quoted_name(namespace)}")
    return hold


def _draft(
    org: str, namespace: str, hold_no: int, reason: str, targets: tuple[Target, ...]
) -> Hold:
    now, actor = naive_utc_now_ms(), writer_actor()
    return Hold(
        org=org,
        namespace=namespace,
        hold_no=hold_no,
        state="active",
        reason=reason,
        targets=targets,
        placed_by=actor,
        placed_at=now,
        updated_by=actor,
        updated_at=now,
        released_by="",
        released_at=None,
        erased_at=None,
        version=_version(None),
    )


async def handle_knowledge_legal_hold_place(
    input: KnowledgeLegalHoldPlaceInput,
) -> KnowledgeLegalHoldPlaceOutput:
    """Place a hold over sources, repositories and documents; a dry run answers what it
    would cover and takes no lease, checks no gate and writes nothing."""
    org, ns = input.org, input.namespace
    counted = await _counting(org, [ns])
    if not input.dry_run:
        _refuse_placement(await placement())
    targets = _targets(input.targets)
    if len(targets) > MAX_TARGETS:
        raise BadConfigError(_TARGET_LIMIT, reason="target_limit")
    await _refuse_table_ttl(org, ns)
    targets = await _validated(org, ns, targets, counted, write=not input.dry_run)
    if len(targets) > MAX_TARGETS:  # a narrowed caller's link holds each of its forms
        raise BadConfigError(_TARGET_LIMIT, reason="target_limit")
    unread = await unread_repository_warnings(org, ns, targets, counted)
    if input.dry_run:
        if len(await _active_or_503(org, ns)) >= MAX_ACTIVE_HOLDS:
            raise BadConfigError(_HOLD_LIMIT, reason="hold_limit")
        draft = _draft(org, ns, 0, input.reason, targets)
        await _record_coverage(draft, counted)
        out = await _answered(draft, counted, written=False)
        _record_answered(out)
        return KnowledgeLegalHoldPlaceOutput(
            hold=out, placed=False, warnings=[*await rolling_warnings(draft), *unread]
        )
    async with _holds_lease(org, ns):
        if len(await _active_or_503(org, ns)) >= MAX_ACTIVE_HOLDS:
            raise BadConfigError(_HOLD_LIMIT, reason="hold_limit")
        hold = _draft(org, ns, await store.last_number(org, ns) + 1, input.reason, targets)
        await _record_coverage(hold, counted)  # a count that fails writes no hold
        async with _directory_row(org, ns):
            await _refuse_table_ttl(org, ns)  # a namespace retention set since the first check
            await _refuse_key_step(org, ns)
            await store.write(hold_row(hold))
    out = await _answered(hold, counted, written=True)
    _record_answered(out)
    return KnowledgeLegalHoldPlaceOutput(
        hold=out, placed=True, warnings=[*await rolling_warnings(hold), *unread]
    )


async def _answered(hold: Hold, counted: _Counted, *, written: bool) -> HoldOut:
    """`hold` as this call built it (a draft, or the version it just wrote) on the wire
    with what it covers: its targets are passed to the reads, since a replica may not
    have the version yet. `written` when the call stored it, so field classes that
    cannot be read withhold its titles and never refuse the answer (`_titles_hidden`).
    No count is read where `counted` withholds the namespace's."""
    hidden = await _titles_hidden(hold.org, [hold.namespace], written=written)
    covered = await coverage(hold.org, hold.namespace, [hold], counted, written=written)
    cov = covered[hold.hold_no]
    counts = [hold] if hold.namespace in counted.whole else []
    out = _hold_out(
        hold,
        cov,
        await deferred_by_hold(hold.org, counts),
        await waiting_by_hold(hold.org, counts, counted.waits),
        titles_hidden=hidden,
        counted=counted,
    )
    await _fill_conflicts(hold.org, [(hold, out)])
    return out


async def _answered_stored(hold: Hold, counted: _Counted) -> HoldOut:
    """`hold` as read from the table on the wire with what it covers, read as a list
    page reads it: its targets read inside the statements. No count is read where
    `counted` withholds the namespace's."""
    hidden = await _titles_hidden(hold.org, [hold.namespace])
    cov = (await page_coverage(hold.org, [hold], counted))[(hold.namespace, hold.hold_no)]
    counts = [hold] if hold.namespace in counted.whole else []
    out = _hold_out(
        hold,
        cov,
        await deferred_by_hold(hold.org, counts),
        await waiting_by_hold(hold.org, counts, counted.waits),
        titles_hidden=hidden,
        counted=counted,
    )
    await _fill_conflicts(hold.org, [(hold, out)])
    return out


async def _record_coverage(hold: Hold, counted: _Counted) -> None:
    """Set what a placement's audit row records it covers (`_Recorded`) where the answer
    withholds the caller's counts: every document of its scope, counted as private work
    (`ch.uncounted_in_request`), so the request's figures do not move with a document the
    caller is not served. A placement counts it under its lease before it writes the
    hold, so a count that fails refuses the placement with nothing written. A caller
    answered the count records the answer's (`_record_answered`)."""
    if hold.namespace in counted.whole:
        return
    whole = replace(counted, whole=counted.whole | {hold.namespace})
    with ch.uncounted_in_request():
        covered = await coverage(hold.org, hold.namespace, [hold], whole)
    _recorded.set(_Recorded(covered[hold.hold_no].documents))


def _record_answered(out: HoldOut) -> None:
    """Set what a placement's audit row records it covers to the count of its answer `out`
    where the answer counted it, which is then every document of its scope."""
    if out.documents is not None:
        _recorded.set(_Recorded(out.documents))


async def _fill_conflicts(org: str, pairs: Sequence[tuple[Hold, HoldOut]]) -> None:
    """Set each answer's `conflicts`: what the hold keeps that its sources' retention
    would delete now, counted for every hold of the answer at once (a released hold keeps
    nothing). An answer whose counts are withheld keeps them null, and none of its holds
    is counted. A failed count leaves them null and the answer goes out: on a place or an
    update the hold is written by then."""
    # in-body: source_governance imports this module (held_set)
    from server.knowledge.app import source_governance

    active: list[tuple[Hold, HoldOut]] = []
    for hold, out in pairs:
        if out.counts_withheld:
            continue
        if hold.state != "active":
            out.conflicts = HoldConflicts()
        else:
            active.append((hold, out))
    if not active:
        return
    targets = {_conflict_key(h): [(t.kind, t.value) for t in h.targets] for h, _ in active}
    try:
        found = await source_governance.hold_conflicts(org, targets)
    except Exception as e:  # noqa: BLE001 — a hold's answer must not fail on its warning
        log.warning("legal holds: conflicts not counted: %s", e)
        degradations.partial("knowledge", "hold_conflicts_unread", e)
        return
    for hold, out in active:
        out.conflicts = found.get(_conflict_key(hold))


async def rolling_warnings(hold: Hold) -> list[str]:
    """One sentence per active source the hold names whose copies are rolling, as the
    revocation purge decides it (`revocation_purge.rolling_ids`: under a window, or by its
    card): its copies stay past their window, and a revocation's purge waits for the
    release. The named sources' modes are read together; a failed
    read of the sources or their modes answers none and is noted in `degraded`, since the
    hold is written by then."""
    # in-body: revocation_purge imports this module (held_set)
    from server.knowledge.app import revocation_purge

    named = {t.value for t in hold.targets if t.kind == "source"}
    if not named:
        return []
    try:
        found = sorted(
            (
                s
                for s in await sources_store.list_sources(hold.org, hold.namespace)
                if s.name in named
            ),
            key=lambda s: s.name,
        )
        rolling = await revocation_purge.rolling_ids(found)
    except Exception as e:  # noqa: BLE001 — a hold's answer must not fail on its warning
        log.warning("legal holds: rolling sources unread: %s", type(e).__name__)
        degradations.partial("knowledge", "hold_warnings_unread", e)
        return []
    which = f"Hold {hold.label}" if hold.hold_no else "This hold"
    return [
        f"{which} covers rolling source {quoted_name(src.name)}. Its copies stay past the "
        "terms bound, and a credential revocation's purge waits until the hold is released."
        for src in found
        if src.source_id in rolling
    ]


# The sentence for a repository target a caller whose counts are withheld names unchecked.
_UNREAD_REPOSITORY = (
    "repo:{rid} is not a repository you read in the code index; the hold keeps whatever "
    "its addresses hold in this namespace, nothing if the id is mistyped."
)


async def unread_repository_warnings(
    org: str, namespace: str, targets: Sequence[Target], counted: _Counted
) -> list[str]:
    """One sentence per repository of `targets` that a caller whose counts of the
    namespace are withheld names (`_validated` reads none of its documents for them) and
    that is not a repository they read in the code index (`code_readers.readable_repo`,
    which answers an unknown and an unreadable repository alike): what tells such a caller
    a mistyped id, from the registry and their own reach alone: one reach check of each
    repository's code namespace, `authz.REACH_CHECKS_AT_ONCE` at once. A registry that
    cannot be read answers none and is noted in `degraded`; the target is kept either way."""
    rids = sorted({t.value for t in targets if t.kind == "repository"})
    if not rids or namespace in counted.whole:
        return []
    try:
        found = await bounded_gather(
            authz.REACH_CHECKS_AT_ONCE,
            (code_readers.readable_repo(org, f"repo:{rid}") for rid in rids),
        )
    except RegistryUnread as e:
        degradations.partial("knowledge", "hold_warnings_unread", e)
        return []
    return [
        _UNREAD_REPOSITORY.format(rid=r) for r, repo in zip(rids, found, strict=True) if not repo
    ]


def _conflict_key(hold: Hold) -> tuple[str, str]:
    """(namespace, label); '' for a place dry run's hold, which has no number yet."""
    return hold.namespace, hold.label if hold.hold_no else ""


def _not_a_target(target: Target, hold: Hold) -> BadConfigError:
    """The refusal of a target `hold` does not name: its kind, then its value as a quoted
    name (a repository's value is its id)."""
    return BadConfigError(
        f"{target.kind} {quoted_name(target.value)} is not a target of {hold.label}",
        reason="unknown_target",
    )


@dataclass(frozen=True, slots=True)
class _Change:
    """A hold as an update leaves it, the targets it lets go, and those it adds as
    validated (a document link taken as its address, or as each of its forms)."""

    targets: tuple[Target, ...]
    reason: str
    removed: tuple[Target, ...]
    added: tuple[Target, ...]


async def _change(
    org: str,
    hold: Hold,
    add: tuple[Target, ...],
    remove: tuple[Target, ...],
    reason: str | None,
    counted: _Counted,
    *,
    write: bool,
    taken: bool = False,
) -> _Change:
    if hold.state != "active":
        raise BadConfigError(f"{hold.label} was released; place a new hold", reason="hold_released")
    keys = {t.key() for t in hold.targets}
    if unknown := [t for t in remove if t.key() not in keys]:
        raise _not_a_target(unknown[0], hold)
    gone = {t.key() for t in remove}
    kept = [t for t in hold.targets if t.key() not in gone]
    named = {k.key() for k in kept}
    fresh = [t for t in add if t.key() not in named]
    if not kept and not fresh:
        raise BadConfigError(
            f"removing every target leaves {hold.label} empty. Release the hold instead",
            reason="empty_hold",
        )
    if len(kept) + len(fresh) > MAX_TARGETS:
        raise BadConfigError(_TARGET_LIMIT, reason="target_limit")
    # A narrowed caller's document value holds each of its forms, so one the hold names
    # is taken again for the forms the hold lacks.
    narrowed = counted.narrowed(hold.namespace)
    asked = [t for t in add if t.key() not in named or (narrowed and t.kind == "document")]
    added = [t for t in add if t not in asked]
    if asked:
        added += await _validated(org, hold.namespace, asked, counted, write=write, taken=taken)
        # A link to a document the hold already names is that target again.
        fresh = [t for t in added if t.key() not in named]
        if len(kept) + len(fresh) > MAX_TARGETS:  # a narrowed caller's link holds its forms
            raise BadConfigError(_TARGET_LIMIT, reason="target_limit")
    removed = tuple(t for t in hold.targets if t.key() in gone)
    reason = hold.reason if reason is None else reason.strip()
    return _Change(tuple(kept + fresh), reason, removed, tuple(added))


_WITHHELD_RUN = WouldRun(
    deferred_deletions=None,
    decisions_deleted=None,
    decisions_retired=None,
    decisions_kept=None,
    erasures=None,
    still_held=None,
    documents_let_go=None,
    let_go_kept=None,
    counts_withheld=True,
)


async def would_run(
    org: str, namespace: str, hold: Hold, removed: Sequence[Target], counted: _Counted
) -> tuple[WouldRun, str]:
    """What removing `removed` from `hold` lets run, and the hash a confirm sends ('' when
    nothing runs). The documents it stops preserving, and per other active hold how many
    of those it still preserves, are answered whether or not anything waits.

    What runs is the deferred records the removed targets cover and nothing left covers,
    in the (source, cause) groups the release leg has an evaluator for: counted exactly,
    with each group's XOR of record hashes, whatever their number. The decision counts
    and `still_held` read the first MAX_PREVIEW_ADDRESSES addresses (`truncated` past
    them). The groups, their sources' rows and the erasures are read by decision
    statements. About ten statements however many records wait.

    Where `counted` withholds the namespace's counts, nothing is read: every count is
    null, the change needs confirm whatever waits, and the hash binds the hold and the
    targets alone (`would_run_sha256` with `withheld`), so neither the need for a
    confirm nor the hash moves with a document the caller is not served."""
    keys = [target_key(t) for t in removed]
    if not keys:
        return WouldRun(), ""
    if namespace not in counted.whole:
        digest = would_run_sha256(
            hold.label,
            keys,
            groups=(),
            counts={},
            erasures=(),
            still_held=(),
            truncated=False,
            withheld=True,
        )
        return _WITHHELD_RUN.model_copy(), digest
    let, kept = await store.let_go(org, namespace, hold.hold_no, keys)
    groups = await _runnable(
        org, namespace, await store.would_run_counts(org, namespace, hold.hold_no, keys)
    )
    counts: Counter[str] = Counter()
    for _, cause, _, n, _ in groups:
        counts[cause] += n
    addresses = await store.would_run_addresses(
        org,
        namespace,
        hold.hold_no,
        keys,
        sorted({(name, cause) for name, cause, _, _, _ in groups}),
        limit=MAX_PREVIEW_ADDRESSES + 1,
    )
    truncated = len(addresses) > MAX_PREVIEW_ADDRESSES
    addresses = addresses[:MAX_PREVIEW_ADDRESSES]
    effects = (
        await decision_lineage.removal_effects(org, namespace, [u for u, _ in addresses])
        if addresses
        else {}
    )
    erasures = await store.would_run_erasures(
        org, namespace, hold.hold_no, keys, scope=counted.waits
    )
    still = await store.still_held_addresses(
        org, namespace, hold.hold_no, keys, limit=MAX_PREVIEW_ADDRESSES + 1
    )
    waits = await store.still_held_wait_addresses(
        org, namespace, hold.hold_no, keys, limit=MAX_PREVIEW_ADDRESSES + 1
    )
    still = sorted({*still, *waits})
    truncated = truncated or len(still) > MAX_PREVIEW_ADDRESSES
    still_held = await _still_held(org, namespace, hold, set(keys), still[:MAX_PREVIEW_ADDRESSES])
    deferred = dict(sorted(counts.items()))
    wr = WouldRun(
        deferred_deletions=deferred,
        decisions_deleted=sum(effects[u][0] for u, privacy in addresses if privacy),
        decisions_retired=sum(effects[u][0] for u, privacy in addresses if not privacy),
        decisions_kept=sum(effects[u][1] for u, _ in addresses),
        erasures=[
            WouldRunErasure(erasure_id=eid, reference=ref, documents=n)
            for eid, ref, n, _ in erasures
        ],
        still_held=still_held,
        truncated=truncated,
        documents_let_go=let,
        let_go_kept=[
            StillHeld(hold_id=hold_label(n), documents=c) for n, c in sorted(kept.items())
        ],
    )
    if wr.empty():
        return wr, ""
    return wr, would_run_sha256(
        hold.label,
        keys,
        groups=groups,
        counts=deferred,
        erasures=[(eid, n, x) for eid, _, n, x in erasures],
        still_held=[(s.hold_id, s.documents) for s in still_held],
        truncated=truncated,
    )


async def _record_run(
    org: str,
    namespace: str,
    hold: Hold,
    removed: Sequence[Target],
    counted: _Counted,
    wr: WouldRun,
) -> None:
    """Set what the audit row of a change that removes `removed` from `hold` records it
    lets run (`_Recorded`), `wr` being what `would_run` answered: the deferred records it
    lets run and the erasures whose waiting documents it lets finish, over every document
    they cover (for the erasures, the derived shadow's too), whoever the caller. Each is
    the answer's count where the answer counted it so. Otherwise it is counted as private
    work (`ch.uncounted_in_request`), so the request's figures do not move with a document
    the caller is not served: both counts for a caller whose counts the answer withholds,
    and the erasures for a caller in an org that may hold a labelled row, whose answer
    counts a shadow's waiting document only where they are served its head
    (`_served_waits`)."""
    keys = [target_key(t) for t in removed]
    if not keys:
        _recorded.set(_Recorded(0, 0))
        return
    whole = namespace in counted.whole
    documents = sum((wr.deferred_deletions or {}).values()) if whole else None
    every_wait = counted.waits is None or not counted.labelled
    erasures = len(wr.erasures or []) if whole and every_wait else None
    if documents is None or erasures is None:
        with ch.uncounted_in_request():
            if documents is None:
                groups = await _runnable(
                    org, namespace, await store.would_run_counts(org, namespace, hold.hold_no, keys)
                )
                documents = sum(n for _, _, _, n, _ in groups)
            if erasures is None:
                erasures = len(
                    await store.would_run_erasures(org, namespace, hold.hold_no, keys, scope=None)
                )
    _recorded.set(_Recorded(documents, erasures))


async def _runnable(
    org: str, namespace: str, groups: Sequence[tuple[str, str, str, int, int]]
) -> list[tuple[str, str, str, int, int]]:
    """The groups whose cause the release leg can judge for their source: one with no
    evaluator on this build stays deferred, so the change does not let it run. One
    source read per name, sent as a decision statement: the groups left say whether the
    change needs its confirm."""
    # Imported here: the leg deletes through the write path, which imports the document
    # reads, which import this module.
    from server.knowledge.app import hold_release

    sources: dict[str, Any] = {}
    out = []
    for g in groups:
        name, cause = g[0], g[1]
        if name not in sources:
            with decision_reads():
                sources[name] = (
                    await sources_store.latest_source(org, namespace, name) if name else None
                )
        if hold_release.evaluator_for(sources[name], cause) is not None:
            out.append(g)
    return out


async def _still_held(
    org: str, namespace: str, hold: Hold, gone: set[str], uris: Sequence[str]
) -> list[StillHeld]:
    """Per hold, the documents of `uris` it keeps once the targets `gone` leave `hold`:
    another active hold, or a target left on this one."""
    if not uris:
        return []
    holds = [h for h in await _active_or_503(org, namespace) if h.hold_no != hold.hold_no]
    left = tuple(t for t in hold.targets if target_key(t) not in gone)
    if left:
        holds.append(replace(hold, targets=left))
    try:
        covering = await held_documents(org, namespace, uris, held=held_set_of(holds))
    except HoldsUnreadable as e:
        raise _unreadable(e) from e
    per_hold = Counter(n for nos in covering.values() for n in nos)
    return [StillHeld(hold_id=hold_label(n), documents=c) for n, c in sorted(per_hold.items())]


def _stale(wr: WouldRun) -> PreconditionFailedError:
    return PreconditionFailedError(_STALE, reason="preview_stale", would_run=wr.model_dump())


def _require_confirm(
    hold: Hold, wr: WouldRun, digest: str, *, confirm: str, sent: str, what: str
) -> None:
    """A change that lets something run needs the hold id and the hash of the dry run the
    caller read; an empty one needs neither and ignores both."""
    if wr.empty():
        return
    if confirm.strip().upper() != hold.label or not sent:
        raise ValidationError(
            _CONFIRM.format(what=what), code="CONFIRM_REQUIRED", would_run=wr.model_dump()
        )
    if sent.lower() != digest:
        raise _stale(wr)


async def _fleet_enforces_holds() -> None:
    if not await machines.fleet_at(ch.get_client(), LEGAL_HOLDS_MIGRATION):
        raise OverloadedError(
            "not every replica enforces legal holds yet; retry once the rollout is done",
            retry_after_s=30,
        )


async def handle_knowledge_legal_hold_update(
    input: KnowledgeLegalHoldUpdateInput,
) -> KnowledgeLegalHoldUpdateOutput:
    """Add or remove targets, or change the matter. A removal that lets something run is
    confirmed with the hold id and its dry run's hash, checked again under the lease."""
    org, ns, no = input.org, input.namespace, parse_hold_label(input.hold_id)
    if not (input.add_targets or input.remove_targets or input.reason is not None):
        raise ValidationError("send add_targets, remove_targets or reason")
    counted = await _counting(org, [ns])
    if input.add_targets and not input.dry_run:
        _refuse_placement(await placement())
    add, to_remove = _targets(input.add_targets), _targets(input.remove_targets)
    hold = await _stored_hold(org, ns, no)
    remove = await _of_hold(org, ns, hold, to_remove, counted)
    change = await _change(org, hold, add, remove, input.reason, counted, write=not input.dry_run)
    # Added links are taken once, before the lease: under it the targets taken are sent.
    add = change.added
    unread = await unread_repository_warnings(org, ns, add, counted)
    _reason_changed.set(change.reason != hold.reason)
    wr, digest = await would_run(org, ns, hold, change.removed, counted)
    if input.dry_run:
        await _record_run(org, ns, hold, change.removed, counted, wr)
        draft = replace(hold, targets=change.targets, reason=change.reason)
        return KnowledgeLegalHoldUpdateOutput(
            hold=await _answered(draft, counted, written=False),
            would_run=wr.model_copy(update={"preview_sha256": digest}),
            changed=False,
            warnings=[*await rolling_warnings(draft), *unread],
        )
    confirm = {
        "confirm": input.confirm,
        "sent": input.preview_sha256,
        "what": "Removing these targets",
    }
    _require_confirm(hold, wr, digest, **confirm)
    if not add:
        await _fleet_enforces_holds()
    first = hold.version
    async with _holds_lease(org, ns):
        hold = await _stored_hold(org, ns, no)
        if hold.version != first:
            # What a removal names depends on the hold's other targets: a value written
            # since the first pass is that target alone, and a link added keeps the forms
            # it shares with a narrowed caller's removal.
            remove = await _of_hold(org, ns, hold, to_remove, counted)
        change = await _change(
            org, hold, add, remove, input.reason, counted, write=True, taken=True
        )
        _reason_changed.set(change.reason != hold.reason)
        wr, digest = await would_run(org, ns, hold, change.removed, counted)
        _require_confirm(hold, wr, digest, **confirm)  # this check binds
        await _record_run(org, ns, hold, change.removed, counted, wr)
        changed = (change.targets, change.reason) != (hold.targets, hold.reason)
        if changed:
            hold = replace(
                hold,
                targets=change.targets,
                reason=change.reason,
                updated_by=writer_actor(),
                updated_at=naive_utc_now_ms(),
                version=_version(hold),
            )
            if add and pg.enabled():
                # Added targets keep content documents as a placement's do: written under
                # its claim, refused while a content erasure reads the holds.
                async with _directory_row(org, ns):
                    await _refuse_key_step(org, ns)
                    await store.write(hold_row(hold))
            else:
                await store.write(hold_row(hold))
    if not changed:
        # A hold write whose record write failed fails the call, and the next pass of the
        # release leg records the stored row. The repeat of an update that changes nothing
        # records it at once; the repeat of a removal is refused, the removal being stored.
        await record([hold_row(hold)])
    return KnowledgeLegalHoldUpdateOutput(
        hold=await _answered(hold, counted, written=True),
        would_run=wr,
        changed=changed,
        warnings=[*await rolling_warnings(hold), *unread],
    )


def _released(hold: Hold) -> Hold:
    """The released version of `hold`; one its namespace's erasure outlived is written
    scrubbed: its number and times only."""
    now, actor = naive_utc_now_ms(), writer_actor()
    done = replace(
        hold,
        state="released",
        released_by=actor,
        released_at=now,
        updated_by=actor,
        updated_at=now,
        version=_version(hold),
    )
    if hold.erased_at is None:
        return done
    return replace(done, reason="", targets=(), placed_by="", updated_by="", released_by="")


async def handle_knowledge_legal_hold_release(
    input: KnowledgeLegalHoldReleaseInput,
) -> KnowledgeLegalHoldReleaseOutput:
    """Release a hold: as an update removing every target, with nothing to keep. A hold
    already released answers `released: false` and writes no hold row; unless a dry run,
    it records the stored row, so the repeat of a release whose record write failed is
    recorded at once and not by the release leg's next pass."""
    org, ns, no = input.org, input.namespace, parse_hold_label(input.hold_id)
    counted = await _counting(org, [ns])
    hold = await _stored_hold(org, ns, no)
    if hold.state != "active":
        return await _not_released(hold, counted, dry_run=input.dry_run)
    wr, digest = await would_run(org, ns, hold, hold.targets, counted)
    if input.dry_run:
        await _record_run(org, ns, hold, hold.targets, counted, wr)
        return KnowledgeLegalHoldReleaseOutput(
            released=False,
            would_run=wr.model_copy(update={"preview_sha256": digest}),
            hold=await _answered_stored(hold, counted),
        )
    confirm = {
        "confirm": input.confirm,
        "sent": input.preview_sha256,
        "what": "Releasing this hold",
    }
    _require_confirm(hold, wr, digest, **confirm)
    await _fleet_enforces_holds()
    async with _holds_lease(org, ns):
        hold = await _stored_hold(org, ns, no)
        if hold.state != "active":
            return await _not_released(hold, counted, dry_run=False)
        wr, digest = await would_run(org, ns, hold, hold.targets, counted)
        _require_confirm(hold, wr, digest, **confirm)  # this check binds
        await _record_run(org, ns, hold, hold.targets, counted, wr)
        done = _released(hold)
        await store.write(hold_row(done))
    return KnowledgeLegalHoldReleaseOutput(
        released=True, would_run=wr, hold=await _answered(done, counted, written=True)
    )


async def _not_released(
    hold: Hold, counted: _Counted, *, dry_run: bool
) -> KnowledgeLegalHoldReleaseOutput:
    """The answer for a hold already released. No hold change is stored, so it answers as
    a read does (`_answered_stored`): its titles by the field classes, and 503
    `field_classes_unavailable` where they cannot be read."""
    if not dry_run:
        await record([hold_row(hold)])
    _recorded.set(_Recorded(0, 0))  # nothing runs
    return KnowledgeLegalHoldReleaseOutput(
        released=False, would_run=WouldRun(), hold=await _answered_stored(hold, counted)
    )


async def record(hold_rows: Sequence[Mapping[str, Any]]) -> None:
    """Under the Postgres authority, record hold rows already stored in ClickHouse: one
    upsert that changes nothing where the record is current, so it needs no lease."""
    await store.record(hold_rows)


async def mark_erased(org: str, namespaces: Sequence[str], *, placed_before: datetime) -> int:
    """Mark each active hold placed in or before the second `placed_before` (the second an
    erasure of its namespace was recorded in) erased: it keeps enforcing, and its release
    writes it scrubbed. A resumed step finds them marked and writes nothing."""
    marked = 0
    for ns in namespaces:
        async with _holds_lease(org, ns):
            for got in await store.marked_candidates(org, ns, placed_before):
                hold = hold_from_row(got)
                await store.write(
                    hold_row(replace(hold, erased_at=naive_utc_now_ms(), version=_version(hold)))
                )
                marked += 1
    return marked


# ============================================================
# list and get
# ============================================================


def _list_scope(org: str, scope_key: str, include_released: bool) -> tuple[str, ...]:
    return ("knowledge.legal_hold.list", org, scope_key, "1" if include_released else "0")


def _names_key(names: Iterable[str]) -> str:
    return hashlib.blake2b("\x1f".join(sorted(set(names))).encode(), digest_size=16).hexdigest()


def _after(cursor: str | None, scope: tuple[str, ...]) -> tuple[str, int] | None:
    if cursor is None:
        return None
    namespace, sep, no = decode_bound_key(cursor, scope).partition("\x00")
    if not sep or not no.isdigit() or int(no) > 4294967295:
        raise not_issued()
    return namespace, int(no)


@dataclass(frozen=True, slots=True)
class _ListScope:
    namespaces: list[str] | None  # None: every namespace the org-wide view reads
    visible: tuple[str, Mapping[str, Any]] | None
    key: str
    partial: bool


async def _org_wide_scope(org: str) -> _ListScope:
    """Every namespace of `org` the caller's org-wide view may read: less the restricted
    namespaces it holds no grant for, the repositories an org admin's reach does not cover
    and the collections it may not read."""
    auth = auth_context.current_auth()
    if auth is not None and not authz.org_reach(auth, org):
        raise AuthInsufficientError(
            "Listing legal holds across namespaces needs an org admin of org "
            f"{quoted_name(org)} signed in itself"
        )
    scope = await auth_context.every_namespace_scope(org)
    if not scope.accessible:
        raise AuthInsufficientError(
            "Loom couldn't check which namespaces it may read, so it can't list legal "
            "holds across the organization. Try again, or list one namespace.",
            reason="classification_unavailable",
        )
    partial = await _view_partial(org, scope.params)
    key = (
        "*"
        + hashlib.blake2b(
            json.dumps(scope.params, sort_keys=True).encode(), digest_size=16
        ).hexdigest()
    )
    return _ListScope(None, (scope.where, scope.params), key, partial)


async def org_view_partial(org: str) -> bool:
    """Whether the caller's org-wide view leaves namespaces out: a restricted namespace it
    holds no grant and claim for, a repository an org admin's reach does not cover, or a
    collection it may not read. True when the view cannot be classified."""
    scope = await auth_context.every_namespace_scope(org)
    return True if not scope.accessible else await _view_partial(org, scope.params)


async def _view_partial(org: str, params: Mapping[str, Any]) -> bool:
    readable = params.get("col_readable")
    return bool(params.get("ns_hidden")) or (
        readable is not None and not set(readable).issuperset((await sharing.tree(org)).parent)
    )


async def _named_scope(org: str, names: list[str]) -> _ListScope:
    verdicts = await asyncio.gather(*(authz.row_reach(org, ns, Role.ADMIN) for ns in names))
    if not all(verdicts):
        if any(v is None for v in verdicts):
            note_answered_unverified()
        raise AuthInsufficientError(
            "Listing legal holds needs namespace admin on every namespace named"
        )
    return _ListScope(names, None, _names_key(names), False)


def _page_kept(holds: list[Hold], sizes: Mapping[str, int]) -> list[Hold]:
    """The holds of the page's first namespaces whose document rows sum to at most
    LIST_COVERAGE_ROWS; the first namespace is always kept."""
    kept: list[str] = []
    total = 0
    for ns in dict.fromkeys(h.namespace for h in holds):
        if kept and total + sizes.get(ns, 0) > LIST_COVERAGE_ROWS:
            break
        kept.append(ns)
        total += sizes.get(ns, 0)
    return [h for h in holds if h.namespace in set(kept)]


async def handle_knowledge_legal_hold_list(
    input: KnowledgeLegalHoldListInput,
) -> KnowledgeLegalHoldListOutput:
    """The holds of the named namespaces (the transport checked admin on `namespace`), or
    with ["*"] of every namespace the org-wide view may read, filtered before the LIMIT."""
    org = input.org
    labelled = await _held_back(org)
    if "*" in input.namespaces:
        if input.namespaces != ["*"]:
            raise ValidationError('namespaces: ["*"] alone, or up to 50 names')
        scope = await _org_wide_scope(org)
    else:
        names = list(dict.fromkeys(input.namespaces or [input.namespace]))
        scope = await _named_scope(org, names)
    cursor_scope = _list_scope(org, scope.key, input.include_released)
    after = _after(input.cursor, cursor_scope)
    try:
        with sequential_reads():
            rows = await store.rows_page(
                org,
                scope.namespaces,
                include_released=input.include_released,
                after=after,
                limit=input.limit,
                visible=scope.visible,
            )
        holds = [hold_from_row(r) for r in rows[: input.limit]]
    except Exception as e:  # an unread hold is refused, never listed as none
        raise _unreadable(e) from e
    names = list(dict.fromkeys(h.namespace for h in holds))
    counted = await _counted(org, names, labelled=labelled)
    # Only a namespace whose counts the page answers reads them, and bounds the page.
    bounded = [ns for ns in names if ns in counted.whole]
    sizes = await store.document_rows(org, bounded) if bounded else {}
    kept = _page_kept(holds, sizes)
    more = len(rows) > input.limit or len(kept) < len(holds)
    covered = await page_coverage(org, kept, counted)
    counts = [h for h in kept if h.namespace in counted.whole]
    deferred = await deferred_by_hold(org, counts)
    waiting = await waiting_by_hold(org, counts, counted.waits)
    last = kept[-1] if kept else None
    # Each hold by its own namespace.
    hidden = await _titles_hidden(org, sorted({h.namespace for h in kept}))
    answers = [
        _hold_out(
            h,
            covered[(h.namespace, h.hold_no)],
            deferred,
            waiting,
            titles_hidden=hidden,
            counted=counted,
        )
        for h in kept
    ]
    await _fill_conflicts(org, list(zip(kept, answers, strict=True)))
    return KnowledgeLegalHoldListOutput(
        holds=answers,
        next_cursor=(
            encode_bound_key(cursor_scope, f"{last.namespace}\x00{last.hold_no}")
            if more and last is not None
            else None
        ),
        partial=scope.partial,
        placement=await placement(),
    )


def _target_of(keys: AbstractSet[str], tags: Sequence[str], uri: str) -> str:
    """The target that covers a document, of the hold whose target keys are `keys` (a
    source target's key is the tag it names): the document's first source tag the hold
    names, else its address, else the repository whose document set holds it."""
    for tag in tags:
        if tag.startswith("source:") and tag in keys:
            return tag
    rid = rid_of(uri)
    if f"document:{uri}" not in keys and f"repository:{rid}" in keys:
        return f"repository:{rid}"
    return f"document:{uri}"


async def _if_removed(
    hold: Hold, raw: Sequence[HoldTargetInput], counted: _Counted
) -> list[str] | None:
    """The `target_key`s of get's `if_removed`, validated and resolved as update's
    `remove_targets` under the request's `counted`; None when none is sent."""
    if not raw:
        return None
    if hold.state != "active":
        raise BadConfigError(f"{hold.label} was released; place a new hold", reason="hold_released")
    keys = {t.key() for t in hold.targets}
    asked = await _of_hold(hold.org, hold.namespace, hold, _targets(raw), counted)
    if unknown := [t for t in asked if t.key() not in keys]:
        raise _not_a_target(unknown[0], hold)
    return sorted({target_key(t) for t in asked})


def _get_scope(
    org: str, namespace: str, hold_no: int, waiting: bool, gone: list[str] | None
) -> tuple[str, ...]:
    """What a get cursor is bound to: the hold and the filters, so a cursor never
    continues under others (422)."""
    scope: tuple[str, ...] = ("knowledge.legal_hold.get", org, namespace, str(hold_no))
    if waiting:
        scope += ("w",)
    if gone is not None:
        scope += (hashlib.blake2b("\x1f".join(gone).encode(), digest_size=16).hexdigest(),)
    return scope


async def handle_knowledge_legal_hold_get(
    input: KnowledgeLegalHoldGetInput,
) -> KnowledgeLegalHoldGetOutput:
    """One hold, any state, with what it covers; with `documents`, a page of them, each
    with the other active holds that keep it."""
    org, ns, no = input.org, input.namespace, parse_hold_label(input.hold_id)
    counted = await _counting(org, [ns])
    hold = await _stored_hold(org, ns, no)
    gone = await _if_removed(hold, input.if_removed, counted)
    out = KnowledgeLegalHoldGetOutput(hold=await _answered_stored(hold, counted))
    if not (input.documents or input.waiting_only or gone is not None):
        return out
    hidden = bool(await _titles_hidden(org, [ns]))
    scope = _get_scope(org, ns, no, input.waiting_only, gone)
    after = decode_bound_key(input.cursor, scope) if input.cursor else ""
    # The page lists the documents the caller is served, whoever the counts go to.
    rows = await store.documents_page(
        org,
        ns,
        no,
        after=after,
        limit=input.limit + 1,
        waiting_only=input.waiting_only,
        gone=gone,
        scope=counted.scope,
        deleted_heads=counted.judged(ns) is not None,
    )
    page = rows[: input.limit]
    uris = [str(r["source_uri"]) for r in page]
    causes = await store.deferred_causes(org, ns, [address_sha256(u) for u in uris])
    erasures = await store.waiting_erasure_of(org, [ns], uris)
    others = [h for h in await _active_or_503(org, ns) if h.hold_no != no]
    try:
        also = await held_documents(org, ns, uris, held=held_set_of(others))
    except HoldsUnreadable as e:
        raise _unreadable(e) from e
    keys = {t.key() for t in hold.targets}  # once for the page
    out.documents = [
        HeldDocument(
            source_uri=uri,
            title=MASKED if hidden and r["title"] else str(r["title"] or ""),
            item_time=r["item_time"],
            target=_target_of(keys, r["tags"], uri),
            deferred_cause=causes.get(uri),
            also_held_by=[hold_label(n) for n in also.get(uri, ())],
            waiting_erasure=erasures.get(uri),
        )
        for r, uri in zip(page, uris, strict=True)
    ]
    if len(rows) > input.limit and page:
        out.next_cursor = encode_bound_key(scope, uris[-1])
    return out


# ============================================================
# Audit subjects: counts and ids, never the matter or an address
# ============================================================


def _kinds(targets: Sequence[Any]) -> dict[str, int]:
    kinds = [t["kind"] if isinstance(t, Mapping) else t.kind for t in targets]
    return {k: kinds.count(k) for k in TARGET_KINDS}


def _would_run_counts() -> dict[str, int | None]:
    """What the change let run, counted whole (`_Recorded`); None where the op recorded
    no count."""
    done = _recorded.get()
    if done is None:
        return {"documents": None, "erasures": None}
    return {"documents": done.documents, "erasures": done.erasures}


def place_audit_subject(input: KnowledgeLegalHoldPlaceInput, response: Any) -> dict[str, Any]:
    done = _recorded.get()
    return {
        "hold_id": response["hold"]["hold_id"],
        "targets": _kinds(input.targets),
        "documents": None if done is None else done.documents,
        "dry_run": input.dry_run,
    }


def update_audit_subject(input: KnowledgeLegalHoldUpdateInput, response: Any) -> dict[str, Any]:
    return {
        "hold_id": response["hold"]["hold_id"],
        "added": _kinds(input.add_targets),
        "removed": _kinds(input.remove_targets),
        "reason_changed": _reason_changed.get(),
        "would_run": _would_run_counts(),
        "dry_run": input.dry_run,
    }


def release_audit_subject(input: KnowledgeLegalHoldReleaseInput, response: Any) -> dict[str, Any]:
    return {
        "hold_id": response["hold"]["hold_id"] or input.hold_id,
        "released": response["released"],
        "would_run": _would_run_counts(),
        "dry_run": input.dry_run,
    }


# ============================================================
# Admin-only hold fields of document and source reads
# ============================================================


async def admin_held_sets(org: str, namespaces: Iterable[str]) -> dict[str, HeldSet]:
    """The held set of each namespace of `namespaces` whose target the caller administers,
    keyed by the name asked, from one read of their targets' active holds: a target's
    holds cover its documents under its derived shadow too, as a delete judges them. None
    for a request narrowed to an audience, whoever the caller and the audience are, as the
    hold ops answer no such request (`NARROW_REFUSED_PREFIXES`). A namespace whose holds
    could not be read (all of them when the read fails) is left out, logged and noted in
    `degraded`: a read never fails on holds."""
    if reach.narrowed():
        return {}
    asked = list(dict.fromkeys(namespaces))
    names = list(dict.fromkeys(target_of(ns) for ns in asked))
    with keeping_unverified():
        admin = await asyncio.gather(*(authz.row_reach(org, ns, Role.ADMIN) for ns in names))
    mine = [n for n, ok in zip(names, admin, strict=True) if ok]
    if not mine:
        return {}
    try:
        with sequential_reads():
            rows = await store.active_rows_in(org, mine)
    except Exception as e:  # noqa: BLE001 — a read never fails on holds
        _hold_fields_unread(", ".join(mine), type(e).__name__)
        return {}
    by_ns: dict[str, list[dict[str, Any]]] = {ns: [] for ns in mine}
    for r in rows:
        by_ns[str(r["namespace"])].append(r)
    out: dict[str, HeldSet] = {}
    for ns, ns_rows in by_ns.items():
        try:
            out[ns] = held_set_of(_holds_of(ns_rows))
        except HoldsUnreadable as e:
            _hold_fields_unread(ns, e)
    return {ns: out[target_of(ns)] for ns in asked if target_of(ns) in out}


def _hold_fields_unread(namespaces: str, why: object) -> None:
    log.warning("legal holds of %s unread; the read answers no hold fields: %s", namespaces, why)
    degradations.partial("knowledge", "hold_fields_unread")


def document_hold_fields(
    held: HeldSet | None, uri: str, tags: Sequence[str]
) -> tuple[bool | None, list[str] | None]:
    """`(on_hold, hold_ids)` of a document for an admin of its namespace (`held`), None
    for anyone else."""
    if held is None:
        return None, None
    nos = held.covers(source_names_of(tags), uri)
    return bool(nos), [hold_label(n) for n in nos]


async def fill_document_rows(
    org: str, rows: Sequence[Any], *, namespace: str | None = None
) -> None:
    """Set `on_hold` and `hold_ids` on each row (its `namespace`, or `namespace`, its
    `source_uri` and `tags`) of a namespace whose target the caller administers, on a
    request not narrowed to an audience (`admin_held_sets`): at most one admin check and
    one held set per target of the page."""
    if not rows:
        return
    held = await admin_held_sets(org, [namespace or r.namespace for r in rows])
    for r in rows:
        r.on_hold, r.hold_ids = document_hold_fields(
            held.get(namespace or r.namespace), r.source_uri, r.tags or ()
        )


async def documents_on_hold(
    org: str, namespace: str, held: HeldSet, scope: LabelScope
) -> dict[str, int] | None:
    """Per source tag, the namespace's held documents carrying the tag that `scope`, the
    request's label scope of the namespace, keeps, a deleted one judged by its rows under
    the derived shadow too where the caller may not read every row of both
    (`label_scope.keeps_every_row`, which a request with no caller does): {} unread when it
    holds nothing; None on a failed read, noted in `degraded`, which leaves the counts out
    rather than answering 0."""
    if held.empty():
        return {}
    judged = not label_scope.keeps_every_row(scope, namespace)
    try:
        return await store.on_hold_by_source(org, namespace, scope=scope, deleted_heads=judged)
    except Exception as e:  # noqa: BLE001 — a read never fails on holds
        log.warning("documents on hold unread: %s", type(e).__name__)
        degradations.partial("knowledge", "hold_counts_unread", e)
        return None


async def fill_sources(org: str, namespace: str, entries: Sequence[Any]) -> HeldSet | None:
    """Set `on_hold`, `hold_ids`, `documents_on_hold`, `deferred_deletions` and
    `hold_counts_withheld` on each source entry (its `name`) of `namespace` for an admin
    of it whose request is not narrowed to an audience (`admin_held_sets`), and answer its
    held set; None, with the fields left None, for anyone else, for a narrowed request or
    when the holds cannot be read. `documents_on_hold` counts the held documents the
    caller is served. `deferred_deletions` counts the namespace's deferred records, which
    name documents whatever a reader may see: an admin whose labels may hide a row of the
    namespace is answered none (`label_scope.keeps_every_row`), and
    `hold_counts_withheld`. The store figures are held back before the counts are read
    (`request_work.withhold_store_parts_in`)."""
    held = (await admin_held_sets(org, [namespace])).get(namespace)
    if held is None:
        return None
    await request_work.withhold_store_parts_in(org)
    scope = await label_scope.scope(org, [namespace])
    whole = label_scope.keeps_every_row(scope, namespace)
    counts = await documents_on_hold(org, namespace, held, scope)
    waiting = await deferred_by_source(org, namespace) if whole else None
    for e in entries:
        for name, value in source_hold_fields(held, e.name, counts).items():
            setattr(e, name, value)
        e.deferred_deletions = None if waiting is None else waiting.get(e.name, {})
        e.hold_counts_withheld = None if whole else True
    return held


async def held_count_of_source(org: str, namespace: str, name: str) -> int:
    """The source's live documents an active hold preserves, which a removal that
    retires its documents leaves in place: one statement. HoldsUnreadableError when it
    cannot be read, before anything is written."""
    try:
        return await store.held_count_of_source(org, namespace, name)
    except Exception as e:  # an unread hold state refuses the removal
        log.warning("legal holds unread: %s", type(e).__name__)
        raise HoldsUnreadableError(unreadable_message("remove")) from e


async def deferred_by_source(org: str, namespace: str) -> dict[str, dict[str, int]] | None:
    """Per source name, the namespace's documents whose deletion waits on a legal hold,
    by cause; None, noted in `degraded`, on a failed read. For an admin of it only."""
    try:
        counts = await store.deferred_counts(org, [namespace])
    except Exception as e:  # noqa: BLE001 — a read never fails on holds
        log.warning("deferred deletions unread: %s", type(e).__name__)
        degradations.partial("knowledge", "hold_counts_unread", e)
        return None
    out: dict[str, dict[str, int]] = {}
    for (_, name, cause), n in sorted(counts.items()):
        out.setdefault(name, {})[cause] = n
    return out


def source_hold_fields(
    held: HeldSet | None, name: str, counts: Mapping[str, int] | None
) -> dict[str, Any]:
    """`on_hold`, `hold_ids`, `documents_on_hold` of a source for an admin of its
    namespace; every one None for anyone else, and the count None when unread."""
    if held is None:
        return {"on_hold": None, "hold_ids": None, "documents_on_hold": None}
    nos = held.sources.get(name, ())
    return {
        "on_hold": bool(nos),
        "hold_ids": [hold_label(n) for n in nos],
        "documents_on_hold": None if counts is None else counts.get(source_tag(name), 0),
    }
