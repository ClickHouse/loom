"""The documents an erasure skipped because a legal hold covered them: recorded by the
saga's `erasure_hold_waits.record` step, shown to the admins of their namespaces on
`erasure.request`, `erasure.status` and `erasure.list`, and finished by the release leg
once no active hold covers them (`run_released`), which runs the erasure's document steps
for exactly those documents. docs/architecture/legal-holds.md, "Erasures and legal holds".
"""

from __future__ import annotations

import asyncio
import contextvars
import importlib
import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple

from server.auth import authz, machines
from server.auth import context as auth_context
from server.auth.aliases import WHOLE_TIE_ROWS, TooManySpellings
from server.auth.jwt import AuthInfo
from server.core import ch, governance_journal, label_scope, pg
from server.core.ch_params import chunks
from server.core.errors import HoldsUnreadableError, OverloadedError, PreconditionFailedError
from server.core.logging_config import log_value
from server.core.naming import target_of
from server.core.vectors.index import state as index_state
from server.erasure.domain.held_scope import ERASABLE_PAGE, DocFilter, FilterOverflow, include
from server.erasure.domain.scopes import (
    ERASURE_ACTOR,
    HOLD_WAITS_MIGRATION,
    parse_namespace_list,
    speaker_fence_of,
)
from server.erasure.store import census, steps_held
from server.erasure.store import hold_waits as store
from server.erasure.store.mutations import (
    RELEASE_STEP_PREFIX,
    doc_filter_scope,
    recorded_scope,
    saga_scope,
    step_scope,
)
from server.knowledge.app import legal_holds
from server.knowledge.app.removal_audit import address_hmac
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.legal_holds import (
    HeldSet,
    HoldsUnreadable,
    hold_label,
    unreadable_message,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.observability import audit
from server.operations.base import Role
from server.workers import pass_context

log = logging.getLogger(__name__)

WAITS_PER_PASS: Final = 30_000  # not a setting: wait rows run_released reads per call
RELEASE_PAGE: Final = ERASABLE_PAGE  # not a setting: documents per runner call
# not a setting: a done row outlives its ledger row (a 90-day TTL), then goes.
DONE_KEPT_DAYS: Final = 90
_EXPIRED_PAGE: Final = 10_000  # not a setting: done rows one call deletes
WAITING, DONE = "waiting", "done"

# The namespaces whose released documents had vector copies in this block, or may have them
# after a step or a read that failed (`index_due`): one rebuild each.
_INDEX_DUE: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "loom_hold_waits_index_due", default=None
)


@contextmanager
def index_due() -> Iterator[set[str]]:
    """A block whose runners note the namespaces whose erased documents had vector copies,
    or may have them after a step or a read that failed (`note_index_due`): the set they
    noted, for the block's one rebuild of each. A runner of `run_released` runs in one, the
    leg's rebuild its own."""
    due: set[str] = set()
    token = _INDEX_DUE.set(due)
    try:
        yield due
    finally:
        _INDEX_DUE.reset(token)


def note_index_due(namespace: str) -> None:
    """Ask for the block's one document-index rebuild of `namespace`: a runner whose
    documents have vector copies, or may have them after a step or a read that failed.
    RuntimeError outside an `index_due` block."""
    due = _INDEX_DUE.get()
    if due is None:
        raise RuntimeError("note_index_due outside an index_due block")
    due.add(namespace)


def _now() -> datetime:
    return datetime.now(UTC)


async def record_waits(
    org: str,
    namespace: str,
    erasure_id: str,
    scope_type: str,
    held: Mapping[str, tuple[int, ...]],
    *,
    reference: str,
    user_id: str = "-",
    suppression_entry: str = "",
    turns: Mapping[str, int] | None = None,
    source_names: Mapping[str, str] | None = None,
    reopen_done: bool = False,
    decision_keys: Mapping[str, Collection[str]] | None = None,
) -> int:
    """One `waiting` row per address of `held` (address -> the holds covering it now),
    each version above the stored one. An address whose row of this erasure is `done`
    stays done unless `reopen_done`. A row keeps the decision keys it holds, and gains
    those `decision_keys` gives its address: the decisions a purge for its document must
    confirm, or for a row of the label reach step the versions and drafts its release
    takes (`label_reach.VERSION_KEY`, `label_reach.DRAFT_KEY`). A row takes the scope type
    of its latest write. The rows written."""
    if not held:
        return 0
    stored = await store.stored_rows(org, namespace, erasure_id, sorted(held))
    now_ns = time.time_ns()
    now = _now()
    rows: list[dict[str, Any]] = []
    for uri, hold_ids in held.items():
        old = stored.get(uri)
        if old is not None and old["state"] == DONE and not reopen_done:
            continue
        rows.append(
            {
                "org": org,
                "namespace": namespace,
                "erasure_id": uuid.UUID(str(erasure_id)),
                "source_uri": uri,
                "source_name": (source_names or {}).get(uri, ""),
                "agent": "-",
                "user_id": user_id or "-",
                "session_id": "-",
                "scope_type": scope_type,
                "reference": reference,
                "hold_ids": sorted(set(hold_ids)),
                "turns": int((turns or {}).get(uri, 0)),
                "suppression_entry": suppression_entry,
                "decision_keys": sorted(
                    {*_decision_keys(old), *(decision_keys or {}).get(uri, ())}
                ),
                "state": WAITING,
                "created_at": old["created_at"] if old is not None else now,
                "finished_at": None,
                "version": max(now_ns, int(old["version"]) + 1) if old is not None else now_ns,
            }
        )
    await store.write(rows)
    return len(rows)


def _decision_keys(row: Mapping[str, Any] | None) -> tuple[str, ...]:
    return tuple(row.get("decision_keys") or ()) if row is not None else ()


async def waiting_decision_keys(
    org: str, namespace: str, erasure_id: str, uri: str
) -> tuple[str, ...]:
    """The decision keys the erasure's waiting row for `uri` names: those a purge for its
    document may have left unconfirmed; none for a done row, whose release confirmed them."""
    row = (await store.stored_rows(org, namespace, erasure_id, [uri])).get(uri)
    return _decision_keys(row) if row is not None and row["state"] == WAITING else ()


async def note_decision_keys(row: dict[str, Any], keys: Collection[str]) -> None:
    """Write a new version of a waiting row that names `keys` too: the decisions a purge
    for its document must confirm before the row is done. Written before that purge,
    which deletes their heads first, so no read finds an unconfirmed one again. The row
    given takes the new keys and version in place, so the `done` version a runner's
    caller writes from it outranks this one. Nothing is written when the row names every
    key already."""
    known = _decision_keys(row)
    if set(keys) <= set(known):
        return
    row["decision_keys"] = sorted({*known, *keys})
    row["version"] = max(time.time_ns(), int(row["version"]) + 1)
    await store.write([{**row, "erasure_id": uuid.UUID(str(row["erasure_id"]))}])


# ---- The request gate ----

_NOT_READY = (
    "not every replica skips documents under legal hold in an erasure yet; retry once the "
    "rollout is done"
)


async def require_holds_rollout(org: str, scope_type: str, scope_value: str) -> None:
    """Refuse, with a retryable 503, an erasure that would skip a held document while a
    replica that does not skip them may run its steps (rolling-upgrade rule); with no held
    document in scope the erasure runs as it always has. HoldsUnreadableError when the
    holds cannot be read, and 409 `too_many_spellings` for a user id that more pairs of
    handle and address name than the spellings read takes: nothing is recorded."""
    if scope_type not in ("user_id", "namespace", "namespace_list"):
        return
    from server.erasure.app import saga_steps

    user = scope_type == "user_id"
    scope: str | list[str] = (
        parse_namespace_list(scope_value) if scope_type == "namespace_list" else scope_value
    )
    try:
        spellings = await saga_steps.folded_spellings(org, scope_value) if user else []
        held = await steps_held.scope_has_held_documents(
            org,
            "user_id" if user else "namespace",
            scope,
            user_id=scope_value if user else "",
            spellings=spellings,
        )
    except HoldsUnreadable as e:
        raise HoldsUnreadableError(unreadable_message("erase")) from e
    except TooManySpellings as e:
        raise PreconditionFailedError(
            f"more than {WHOLE_TIE_ROWS:,} pairs of handle and address name this user id, "
            "more than a user erasure reads: nothing is recorded; release the accounts that "
            "store the address without holding it (`loom claim-release`), then request the "
            "erasure again",
            reason="too_many_spellings",
        ) from e
    if held and not await machines.fleet_at(ch.get_client(), HOLD_WAITS_MIGRATION):
        raise OverloadedError(_NOT_READY, retry_after_s=30)


# ---- Who reads the hold fields of an erasure ----


async def admin_namespaces(org: str, namespaces: Sequence[str]) -> set[str] | None:
    """Of `namespaces`, those whose legal holds the caller may read: an org-wide admin
    reads the ones its org-wide view admits (not a restricted namespace it holds no grant
    and claim for, a repository an org admin's reach does not cover, nor a collection it
    may not read); anyone else the ones it administers. None when an org-wide admin's
    view cannot be classified."""
    names = sorted(set(namespaces))
    auth = auth_context.current_auth()
    if auth is None:
        return set(names)
    if authz.org_reach(auth, org):
        scope = await auth_context.every_namespace_scope(org)
        if not scope.accessible:
            return None
        return await store.visible_namespaces(names, scope.where, scope.params)
    verdicts = await asyncio.gather(*(authz.row_reach(org, ns, Role.ADMIN) for ns in names))
    return {ns for ns, ok in zip(names, verdicts, strict=True) if ok}


async def holds_partial(
    org: str,
    scope_type: str,
    scope_value: str,
    admitted: set[str],
    *,
    org_view: bool | None = None,
) -> bool:
    """Whether the erasure's scope reaches a namespace outside `admitted`, whose holds the
    caller may not read: from the scope and the caller's access only, never from where
    wait rows sit, so the answer reveals no hold. `org_view`: whether the caller's
    org-wide view leaves namespaces out, when already read."""
    auth = auth_context.current_auth()
    if auth is None:
        return False
    if scope_type in ("namespace", "namespace_list", "speaker"):
        return any(ns not in admitted for ns in _scope_namespaces(scope_type, scope_value))
    if scope_type != "user_id":
        return False
    if not authz.org_reach(auth, org):
        return True  # a user's erasure reaches every namespace of the org
    return org_view if org_view is not None else await legal_holds.org_view_partial(org)


def _scope_namespaces(scope_type: str, scope_value: str) -> list[str]:
    if scope_type == "namespace":
        return [scope_value]
    if scope_type == "namespace_list":
        return parse_namespace_list(scope_value)
    if scope_type == "speaker":
        try:  # the stored form, or the fence form a ledger page reads
            return list(speaker_fence_of(scope_value).namespaces)
        except ValueError:
            return []
    return []


@dataclass(frozen=True, slots=True)
class HoldFields:
    held_skipped: int | None = None
    waiting_on_holds: list[dict[str, Any]] | None = None
    holds_partial: bool | None = None
    # True where the two counts are withheld (`hold_counts_withheld`), None otherwise.
    hold_counts_withheld: bool | None = None


async def hold_counts_withheld(org: str) -> bool:
    """Whether a caller with a principal is answered no erasure's hold counts in `org`:
    where the org may hold a row not every reader of its namespace reads
    (`label_scope.may_hold_labelled_rows`, a yes when its label state cannot be read).
    An erasure's held documents can sit in a namespace its scope does not name (a user's
    erasure reaches every namespace, a namespace erasure's label reach takes rows of other
    namespaces labelled with an erased name, a person erasure reaches its mirrors and the
    namespaces its preview searched), and where they sit is what a hidden document would
    tell, so no namespace's label scope (`label_scope.keeps_every_row`) can vouch for them
    before they are read: the org's label state decides, before any wait row is read. A
    request with no caller (a worker, auth off) has no reader to hide a row from and is
    never asked."""
    return await label_scope.may_hold_labelled_rows(org)


async def _held_sets(org: str, namespaces: Sequence[str]) -> dict[str, HeldSet | None]:
    async def one(ns: str) -> HeldSet | None:
        try:
            return await legal_holds.held_set(org, ns)
        except HoldsUnreadable:
            return None  # attributed by the holds stored at record time

    sets = await asyncio.gather(*(one(ns) for ns in namespaces))
    return dict(zip(namespaces, sets, strict=True))


def _keeper(name: str, stored: Sequence[int], held: HeldSet | None) -> int | None:
    """The hold a group of waiting documents counted together is shown under: the lowest
    active hold of `name`, their recorded source (a head's first `source:` tag); the
    lowest they recorded when the namespace's holds are unread; None when no active hold
    keeps them any more, whose erasure the release leg finishes on its next pass. A
    document kept otherwise is read one by one (`_holds_keeping`)."""
    ids = stored if held is None else held.covers(name or None, "")
    return min(ids) if ids else None


def _read_apart(held: HeldSet, names: Collection[str]) -> bool:
    """Whether a waiting document of the namespace may be kept otherwise than through the
    source it recorded (`names`: the sources its rows recorded): a hold names a document
    or a repository, whose document set's rows record no source, or names a source while
    some row recorded one no hold names, whose head may carry the held one too."""
    if held.docs or held.repos:
        return True
    return held.has_sources() and any(n not in held.sources for n in names)


async def _holds_keeping(
    org: str, rows: Sequence[Mapping[str, Any]], sets: Mapping[str, HeldSet]
) -> dict[tuple[str, str], tuple[int, ...]]:
    """(namespace, address) -> the active holds keeping each of `rows`: by the source it
    recorded or its address, else through the `source:` tags of its head, read once per
    namespace. HoldsUnreadable when a head read fails."""
    out: dict[tuple[str, str], tuple[int, ...]] = {}
    by_head: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        ns, uri = str(r["namespace"]), str(r["source_uri"])
        if holds := sets[ns].covers(str(r["source_name"]) or None, uri):
            out[(ns, uri)] = holds
        else:
            by_head[ns].add(uri)
    for ns, uris in by_head.items():
        found = await legal_holds.held_documents(org, ns, sorted(uris), held=sets[ns])
        out.update({(ns, uri): holds for uri, holds in found.items()})
    return out


# (erasure_id, namespace, recorded source, recorded holds): a group of waiting rows.
_Group = tuple[str, str, str, tuple[int, ...]]


def _group(row: Mapping[str, Any]) -> _Group:
    hold_ids = tuple(int(x) for x in row["hold_ids"] or ())
    return str(row["erasure_id"]), str(row["namespace"]), str(row["source_name"]), hold_ids


async def hold_fields(org: str, erasures: Sequence[tuple[str, str, str]]) -> dict[str, HoldFields]:
    """The hold fields of each erasure (erasure_id, scope_type, scope_value) for the
    caller: the documents it skipped in namespaces whose holds the caller reads, those
    still waiting by the hold that keeps them, and whether the scope reaches namespaces
    the caller may not read. Empty fields for a caller who reads no namespace's holds.
    A derived shadow's documents are its target's own, kept by its target's holds, so they
    count under the target, for a caller who reads the target's holds. Counted in SQL per
    group of rows that attribute alike; only the rows an active hold keeps otherwise than
    through their recorded source are read one by one. Where a caller with a principal is
    answered no count (`hold_counts_withheld`), no wait row is read (`_withheld`). Under the
    Postgres authority a content shard's waits count beside the cell's, each under the
    lowest active hold its rows name (`_shard_keeper`); they record no turns."""
    auth = auth_context.current_auth()
    if auth is not None and await hold_counts_withheld(org):
        return await _withheld(org, erasures, auth)
    ids = [e for e, _, _ in erasures]
    counts = await store.hold_counts(org, ids)
    shard = await shard_waits(org, ids, derived=False)
    namespaces = {target_of(str(r["namespace"])) for r in counts} | {w.namespace for w in shard}
    for _, scope_type, scope_value in erasures:
        namespaces.update(_scope_namespaces(scope_type, scope_value))
    org_wide = auth is None or authz.org_reach(auth, org)
    admitted = await admin_namespaces(org, sorted(namespaces))
    if admitted is None or (not org_wide and not admitted):
        return {}
    counts = [r for r in counts if target_of(str(r["namespace"])) in admitted]
    shard = [w for w in shard if w.namespace in admitted]
    recorded: dict[str, set[str]] = defaultdict(set)  # namespace -> recorded sources waiting
    for r in counts:
        if r["state"] == WAITING:
            recorded[str(r["namespace"])].add(str(r["source_name"]))
    sets = await _held_sets(org, sorted({*recorded, *(w.namespace for w in shard if w.waiting)}))
    # A namespace whose holds are unread attributes by the holds its rows recorded.
    read = {ns: h for ns, h in sets.items() if h is not None}
    apart = sorted(ns for ns, h in read.items() if _read_apart(h, recorded[ns]))
    targeted = await store.waiting_rows_held_otherwise(org, ids, apart)
    keeping = await _holds_keeping(org, targeted, read)
    skipped: dict[str, int] = defaultdict(int)
    # (erasure_id, keeper, namespace) -> [documents, turns]
    waits: dict[tuple[str, int | None, str], list[int]] = defaultdict(lambda: [0, 0])
    untargeted: dict[_Group, list[int]] = defaultdict(lambda: [0, 0])
    for r in counts:
        skipped[str(r["erasure_id"])] += int(r["documents"])
        if r["state"] == WAITING:
            group = untargeted[_group(r)]
            group[0] += int(r["documents"])
            group[1] += int(r["turns"] or 0)
    for r in targeted:
        eid, ns, _, _ = key = _group(r)
        untargeted[key][0] -= 1
        untargeted[key][1] -= int(r["turns"] or 0)
        holds = keeping.get((ns, str(r["source_uri"])))
        w = waits[(eid, min(holds) if holds else None, target_of(ns))]
        w[0] += 1
        w[1] += int(r["turns"] or 0)
    for (eid, ns, name, stored), (d, t) in untargeted.items():
        if d > 0:
            w = waits[(eid, _keeper(name, stored, sets.get(ns)), target_of(ns))]
            w[0] += d
            w[1] += t
    _count_shard_waits(shard, sets, skipped, waits)
    by_erasure: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (eid, keeper, ns), (d, t) in sorted(
        waits.items(), key=lambda kv: (kv[0][2], kv[0][1] is None, kv[0][1] or 0)
    ):
        hold_id = hold_label(keeper) if keeper is not None else None
        by_erasure[eid].append({"hold_id": hold_id, "namespace": ns, "documents": d, "turns": t})
    partials = await _partials(org, erasures, admitted, org_wide=auth is not None and org_wide)
    out: dict[str, HoldFields] = {}
    for erasure_id, _, _ in erasures:
        n, partial = skipped.get(erasure_id, 0), partials[erasure_id]
        if not n and not partial:
            continue  # nothing skipped where the caller reads, and nothing hidden
        out[erasure_id] = HoldFields(
            held_skipped=n or None,
            waiting_on_holds=by_erasure.get(erasure_id) or None,
            holds_partial=partial,
        )
    return out


@dataclass(frozen=True)
class ShardWaits:
    """`documents` documents of the content namespace `namespace` the erasure `erasure_id`
    waited on on its shards and that main's waits do not count: still waiting, on rows
    naming the holds `holds`, or done; `skipped` of them held by no row of main's, which
    count in what the erasure skipped; and by shard key those of them main's row counts
    done while the shard's wait still waits (`settled`), which a count of main's released
    documents leaves to this one."""

    namespace: str
    erasure_id: str
    waiting: bool
    holds: tuple[int, ...]
    documents: int
    skipped: int
    settled: tuple[bytes, ...] = ()


@dataclass
class _ShardGroup:
    """One group of `shard_waits` as it is counted."""

    documents: int = 0
    skipped: int = 0
    settled: list[bytes] = field(default_factory=list)


async def shard_waits(org: str, erasure_ids: Sequence[str], *, derived: bool) -> list[ShardWaits]:
    """Under the Postgres authority, the documents the erasures waited on in the org's
    namespaces on content shards (`content_holds.erasure_waits`), derived ones apart, by
    namespace, erasure, state and holds; none under ClickHouse alone. A document main
    holds a row of for the same erasure is counted by that row, and adds nothing to what
    the erasure skipped; but while its shard wait still waits and main's row is done, as
    main's rows are written once the shards hold their waits or main's release ran, its
    copy on the shard is still held: it counts as waiting here, and is `settled`. One row
    a waited document on each side."""
    if not pg.enabled() or not erasure_ids:
        return []
    from server.knowledge.app import content_holds  # Postgres mode only

    found = await content_holds.erasure_waits(org, erasure_ids, derived=derived)
    if not found:
        return []
    rows = await store.wait_states(
        org,
        sorted({w.erasure_id for w in found}),
        sorted({w.namespace for w in found}),
        {w.doc_key for w in found},
    )
    on_main = {(eid, ns, doc_address(uri)): waiting for eid, ns, uri, waiting in rows}
    groups: dict[tuple[str, str, bool, tuple[int, ...]], _ShardGroup] = defaultdict(_ShardGroup)
    for w in found:
        main_waits = on_main.get((w.erasure_id, w.namespace, w.doc_key))
        if main_waits is None or (w.waiting and not main_waits):
            group = groups[(w.namespace, w.erasure_id, w.waiting, w.holds)]
            group.documents += 1
            if main_waits is None:
                group.skipped += 1
            else:
                group.settled.append(w.doc_key)
    return [
        ShardWaits(ns, eid, waiting, holds, g.documents, g.skipped, tuple(sorted(g.settled)))
        for (ns, eid, waiting, holds), g in sorted(groups.items())
    ]


def _count_shard_waits(
    shard: Sequence[ShardWaits],
    sets: Mapping[str, HeldSet | None],
    skipped: dict[str, int],
    waits: dict[tuple[str, int | None, str], list[int]],
) -> None:
    """The documents waited on on content shards (`shard`) added to `skipped`, and those
    still waiting to `waits` under the hold that keeps them (`_shard_keeper`), with no
    turns."""
    for c in shard:
        skipped[c.erasure_id] += c.skipped
        if c.waiting:
            keeper = _shard_keeper(c.holds, sets.get(c.namespace))
            waits[(c.erasure_id, keeper, c.namespace)][0] += c.documents


def _shard_keeper(holds: Sequence[int], held: HeldSet | None) -> int | None:
    """The hold documents waiting on a content shard are shown under: the lowest of the
    holds their rows name that is still active, the lowest they name when the namespace's
    holds are unread; None when none is active any more, whose erasure the release leg
    finishes on its next pass. A shard's wait names its hold, so none is read one by one."""
    if held is None:
        return min(holds) if holds else None
    active = held.numbers()
    return min((h for h in holds if h in active), default=None)


async def _partials(
    org: str, erasures: Sequence[tuple[str, str, str]], admitted: set[str], *, org_wide: bool
) -> dict[str, bool]:
    """Per erasure id, `holds_partial` for the caller, `org_wide` when it holds a principal
    with the org-wide view, whose view is read once, for its first user erasure."""
    org_view: bool | None = None
    out: dict[str, bool] = {}
    for erasure_id, scope_type, scope_value in erasures:
        if scope_type == "user_id" and org_view is None and org_wide:
            org_view = await legal_holds.org_view_partial(org)
        out[erasure_id] = await holds_partial(
            org, scope_type, scope_value, admitted, org_view=org_view
        )
    return out


async def _withheld(
    org: str, erasures: Sequence[tuple[str, str, str]], auth: AuthInfo
) -> dict[str, HoldFields]:
    """The hold fields of each erasure for `auth`, a caller answered no count
    (`hold_counts_withheld`): `holds_partial` and `hold_counts_withheld`, for an org-wide
    caller on every erasure and for any other on one whose scope names a namespace whose
    holds it reads. Decided by the scopes and the caller's access alone, never by where a
    wait row sits, so the answer is the same whatever the erasure kept."""
    org_wide = authz.org_reach(auth, org)
    named = {ns for _, t, v in erasures for ns in _scope_namespaces(t, v)}
    admitted = await admin_namespaces(org, sorted(named))
    if admitted is None:
        return {}
    shown = [
        e for e in erasures if org_wide or not admitted.isdisjoint(_scope_namespaces(e[1], e[2]))
    ]
    partials = await _partials(org, shown, admitted, org_wide=org_wide)
    return {
        erasure_id: HoldFields(holds_partial=partial, hold_counts_withheld=True)
        for erasure_id, partial in partials.items()
    }


async def waiting_on_holds(
    org: str, erasure_id: str, scope_type: str, scope_value: str
) -> list[dict[str, Any]]:
    """[{hold_id, namespace, documents, turns}] of the erasure, over the namespaces whose
    holds the caller reads."""
    fields = (await hold_fields(org, [(erasure_id, scope_type, scope_value)])).get(erasure_id)
    return list(fields.waiting_on_holds or []) if fields else []


async def erasures_waiting(org: str, erasure_ids: Sequence[str]) -> set[str]:
    """The ids among `erasure_ids` with a document still waiting on a hold, in any
    namespace and on any content shard, whoever asks: what decides whether an erasure has
    finished its work. Read with sequential consistency: the decision follows a write of
    the saga's completed row or of its last waits done, on any replica."""
    with ch.sequential_reads():
        rows = await store.hold_counts(org, erasure_ids)
    found = {str(r["erasure_id"]) for r in rows if r["state"] == WAITING}
    if pg.enabled() and (rest := [e for e in erasure_ids if e not in found]):
        # Under the Postgres authority a content shard holds the waits of its documents.
        from server.knowledge.app import content_holds  # Postgres mode only

        found |= await content_holds.erasures_waiting(org, rest)
    return found


async def held_skipped(org: str, erasure_id: str, scope_type: str, scope_value: str) -> int | None:
    """The erasure's rows, any state, in namespaces whose holds the caller reads."""
    fields = (await hold_fields(org, [(erasure_id, scope_type, scope_value)])).get(erasure_id)
    return fields.held_skipped if fields else None


async def waiting_versions() -> dict[tuple[str, str], int]:
    """The release leg's discovery: every (org, namespace) with a waiting row, or a done
    row past DONE_KEPT_DAYS, and its newest version."""
    return await store.waiting_versions(days=DONE_KEPT_DAYS)


# ---- The release runners ----


class ReleaseLeft(Exception):
    """A runner finished some documents but not `left`; their rows stay waiting."""

    def __init__(self, left: Sequence[str]) -> None:
        super().__init__(f"{len(left)} documents left")
        self.left = tuple(left)


@dataclass(frozen=True, slots=True)
class ReleaseRunner:
    # (org, namespace, docs, *, erasure_id, rows) -> None: the scope's remaining steps for
    # exactly `docs`; ReleaseLeft(left) for unfinished ones; any other error leaves every
    # row of the call waiting. A runner that writes a new version of a row of `rows`
    # (`note_decision_keys`) updates that row in place.
    run: Callable[..., Awaitable[None]]
    # (org, erasure_ids) after this scope type's rows were marked done; safe to call again.
    finished: Callable[[str, Sequence[str]], Awaitable[None]] | None = None


async def _run_docs(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    erasure_id: str,
    user_id: str,
) -> None:
    """The erasure's document steps for exactly `docs`, under their include filter, and the
    namespace's removal from a pre-copy, then their residue: ReleaseLeft naming each
    document a row of is left of. The index rebuild is asked for (`note_index_due`) when
    the documents have a vector copy before the steps, or after them: a fill statement of
    the index build that read their chunks before `chunks.supersede` deleted them can write
    their rows after the first read, and the steps' `chunk_ivf.recentre` waits out every
    such statement before it deletes anything (`saga_steps.wait_out_fill`), so the second
    read finds what they wrote, in the staging table or, past the build's swap, the index
    table. Steps or a second read that fail after a first read with no vector ask for the
    rebuild unread. The residue is read once every replica has finished each command the
    erasure sent (`saga_steps.every_replica_done`)."""
    from server.erasure.app import saga_steps

    keys = await steps_held.release_keys(org, namespace, docs, user_id=user_id)
    released = {uri for _, uri in keys.filter.docs}
    # A user's runner deletes the user's chunks only, so only their vectors need the rebuild.
    seen = await steps_held.released_have_vectors(org, namespace, docs, user_id=user_id)
    if seen:
        note_index_due(namespace)
    try:
        await _document_steps(org, namespace, keys.filter, erasure_id=erasure_id, user_id=user_id)
        if (
            released
            and not seen
            and await steps_held.released_have_vectors(
                org, namespace, sorted(released), user_id=user_id
            )
        ):
            note_index_due(namespace)
    except BaseException:
        # Steps that stopped part way, or a second read that failed, may leave chunks
        # deleted that a fill statement still writes the vectors of. A label-reached
        # erasure's rerun no longer finds these documents, so its block asks for the
        # rebuild unread; the release leg leaves the page's rows waiting, and its next run
        # of them reads both tables before its steps and after them.
        if released and not seen:
            note_index_due(namespace)
        raise
    # The count reads one replica: a run again after a wait that failed finds nothing left
    # on a replica that finished the first run's deletes, and sends nothing.
    with saga_scope(erasure_id):
        await saga_steps.every_replica_done()
    scope: str = user_id or namespace
    spellings = await saga_steps.folded_spellings(org, user_id) if user_id else []
    # Neither a graph table nor the staging table is counted: a vector of the documents in
    # any of them asked for the rebuild above, which drops them all, and the count after
    # it (`released_vectors_left`) reads them all.
    residue = await census.document_residue(
        org,
        "user_id" if user_id else "namespace",
        scope,
        keys,
        skip=(*steps_held.GRAPH_TABLES, "loom.chunk_vectors_staging"),
        spellings=spellings,
    )
    still = {u for u in docs if u not in released}  # held again since the row was read
    left = sorted({u for u, n in residue.items() if n} | still)
    if left:
        raise ReleaseLeft(left)


async def _document_steps(
    org: str, namespace: str, f: DocFilter, *, erasure_id: str, user_id: str
) -> None:
    """The erasure's document steps under the include filter `f` (a user's for `user_id`),
    and the namespace's removal from a pre-copy."""
    from server.erasure.app import saga_steps

    steps = saga_steps.USER_STEPS if user_id else saga_steps.NAMESPACE_STEPS
    scope: str = user_id or namespace
    with saga_scope(erasure_id), recorded_scope(_now()), doc_filter_scope(f):
        for name, fn in saga_steps.authority_steps(steps):
            if name in saga_steps.DOCUMENT_STEPS and name != "chunk_vectors.drop":
                with step_scope(f"{RELEASE_STEP_PREFIX}{name}"):
                    await fn(org, scope)
        # A `loom authority migrate` pre-copy may have copied the documents while they were
        # held: their namespace leaves it, to be copied again without them, whatever the
        # scope.
        with step_scope(f"{RELEASE_STEP_PREFIX}authority_copy.forget"):
            await saga_steps.forget_copy_by_ns(org, namespace)


async def run_page(org: str, namespace: str, page: Sequence[str], *, erasure_id: str) -> list[str]:
    """The namespace scope's document steps for exactly the documents `page` of
    `namespace`, as a released hold's run them (`_run_docs`), so their chunks, terms and
    originals go with them, inside the caller's `index_due` block: the documents left,
    held or left by a step. A page whose documents overflow one filter runs as two halves;
    one document that does raises FilterOverflow."""
    try:
        await _run_docs(org, namespace, page, erasure_id=erasure_id, user_id="")
    except FilterOverflow:
        if len(page) == 1:
            raise
        half = len(page) // 2
        first = await run_page(org, namespace, page[:half], erasure_id=erasure_id)
        return first + await run_page(org, namespace, page[half:], erasure_id=erasure_id)
    except ReleaseLeft as e:
        return list(e.left)
    return []


async def run_originals(org: str, namespace: str, shas: Sequence[str], *, erasure_id: str) -> None:
    """The namespace scope's document steps for exactly the originals `shas` of
    `namespace`, under an include filter that names no document: those originals, their
    objects and their upload records go, and no document row. A list that overflows one
    filter runs as two halves."""
    f = include(chunks, (), (), (), [(namespace, sha) for sha in shas])
    if f is None:
        if len(shas) == 1:
            raise FilterOverflow("one original overflows one filter")
        half = len(shas) // 2
        await run_originals(org, namespace, shas[:half], erasure_id=erasure_id)
        await run_originals(org, namespace, shas[half:], erasure_id=erasure_id)
        return
    await _document_steps(org, namespace, f, erasure_id=erasure_id, user_id="")


async def request_rebuild(org: str, namespace: str, *, failed: bool = False) -> None:
    """Ask for the rebuild of the namespace's document index, which drops the vector copies
    of the documents erased before it. After a failed run (`failed`) a refused request is
    logged, so the run's own error is the one raised."""
    try:
        await index_state.request_purge(DOCUMENT_INDEX, org, namespace, actor=ERASURE_ACTOR)
    except Exception as e:  # the failed run's own error is the one raised
        if not failed:
            raise
        log.warning(
            "hold waits: document index rebuild of %s not asked: %s",
            log_value(namespace),
            type(e).__name__,
        )


async def _run_namespace_docs(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    await _run_docs(org, namespace, docs, erasure_id=erasure_id, user_id="")


async def _run_user_docs(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    user_id = str(rows[0]["user_id"]) if rows else ""
    if not user_id or user_id == "-":
        raise ValueError("a user erasure's wait row names no user")
    await _run_docs(org, namespace, docs, erasure_id=erasure_id, user_id=user_id)


RELEASE_RUNNERS: dict[str, ReleaseRunner] = {
    "namespace": ReleaseRunner(run=_run_namespace_docs),
    "namespace_list": ReleaseRunner(run=_run_namespace_docs),
    "user_id": ReleaseRunner(run=_run_user_docs),
}
# Modules whose import adds a runner of their own scope type to RELEASE_RUNNERS.
RUNNER_MODULES: tuple[str, ...] = (
    "server.erasure.app.speaker_saga",
    "server.erasure.app.speaker_derived",
    "server.erasure.app.speaker_added",
    "server.erasure.app.label_reach",
)
_loaded = False


def load_runners() -> None:
    global _loaded
    if _loaded:
        return
    for name in RUNNER_MODULES:
        importlib.import_module(name)
    _loaded = True


async def _audit_finished(org: str, namespace: str, rows: Sequence[Mapping[str, Any]]) -> None:
    # One insert for the call: a 30,000-row call audited row by row spends minutes on it.
    await audit.emit_many(
        "erasure.hold_wait.finished",
        org=org,
        namespace=namespace,
        actor=SYNC_WORKER_ACTOR,
        subjects=[
            {
                "erasure_id": str(r["erasure_id"]),
                "address_hmac": address_hmac(org, namespace, str(r["source_uri"])),
                "scope_type": str(r["scope_type"]),
            }
            for r in rows
        ],
    )


def _done_row(row: Mapping[str, Any], at: datetime) -> dict[str, Any]:
    out = dict(row)
    out["erasure_id"] = uuid.UUID(str(row["erasure_id"]))
    out["state"] = DONE
    out["finished_at"] = at
    out["version"] = int(row["version"]) + 1  # a wait recorded since outranks it
    return out


class Released(NamedTuple):
    """What one `run_released` call did: the rows it made done, and whether free rows it
    read are left waiting for a later call (not run before `stop_at`, a runner or the
    rebuild failed, residue or vectors left)."""

    finished: int
    left: bool


async def run_released(org: str, namespace: str, *, stop_at: float | None = None) -> Released:
    """Finish the waiting documents of `namespace` no active hold covers, a page at a time
    until `stop_at` (monotonic): run their erasure's steps, rebuild the document index
    once when any had vectors, mark the finished ones done, and delete the done rows past
    DONE_KEPT_DAYS. HoldsUnreadable when the holds cannot be read. A stopped pass writes
    nothing more before PassStopped (another replica may hold the lease by now): the rows
    it finished stay waiting, and the next pass runs them again, which deletes nothing new,
    finds no residue and marks them done once."""
    load_runners()
    groups = await _free_groups(org, namespace)
    run = await _run_groups(org, namespace, groups, stop_at)
    if run.stopped is not None:
        raise run.stopped
    finished = run.finished
    if run.indexed:
        indexed = [r for rs in finished.values() for r in rs if _key(r) in run.indexed]
        vectors_left = await _rebuild(org, namespace, indexed)
        run.left = run.left or bool(vectors_left)
        finished = {
            st: [r for r in rs if _key(r) not in vectors_left] for st, rs in finished.items()
        }
    made = await _mark_done(org, namespace, finished)
    await _delete_expired(org, namespace)
    return Released(finished=made, left=run.left)


def _key(row: Mapping[str, Any]) -> tuple[str, str]:
    return str(row["erasure_id"]), str(row["source_uri"])


async def _free_groups(org: str, namespace: str) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """The waiting rows of `namespace` no active hold covers, by (scope type, erasure id)."""
    held = await legal_holds.held_set(org, namespace)
    try:
        rows = await store.free_waiting_rows(org, namespace, WAITS_PER_PASS)
    except Exception as e:  # an unread hold state means every document is held
        raise HoldsUnreadable(type(e).__name__) from e
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if not held.covers(str(r["source_name"]) or None, r["source_uri"]):
            groups[(str(r["scope_type"]), str(r["erasure_id"]))].append(r)
    return groups


@dataclass(slots=True)
class _Pass:
    """What a call's runners did: the rows they finished, by scope type; the keys of
    those whose runner asked for an index rebuild; whether rows were left for a later
    call; the stop that ended the pass early."""

    finished: dict[str, list[dict[str, Any]]]
    indexed: set[tuple[str, str]]
    left: bool = False
    stopped: pass_context.PassStopped | None = None


async def _run_groups(
    org: str,
    namespace: str,
    groups: Mapping[tuple[str, str], list[dict[str, Any]]],
    stop_at: float | None,
) -> _Pass:
    """Each group's runner over its rows a page at a time, until the pass ends."""
    run = _Pass(finished=defaultdict(list), indexed=set())
    unrun: set[str] = set()
    for (scope_type, erasure_id), group in groups.items():
        runner = RELEASE_RUNNERS.get(scope_type)
        if runner is None:
            if scope_type not in unrun:
                unrun.add(scope_type)
                log.info(
                    "hold waits: no release runner for %s erasures in %s; they wait",
                    log_value(scope_type),
                    log_value(namespace),
                )
            continue
        for i in range(0, len(group), RELEASE_PAGE):
            page = group[i : i + RELEASE_PAGE]
            if not await _run_page(
                org, namespace, runner, erasure_id, page, run, scope_type, stop_at
            ):
                return run
    return run


def _ends(run: _Pass, stop_at: float | None) -> bool:
    """Whether the pass ends before the next run of a page: stopped (`run.stopped`, no
    further write), or past `stop_at`, which leaves the rest waiting (`run.left`)."""
    try:
        pass_context.check_stop()
    except pass_context.PassStopped as e:
        run.stopped = e
        return True
    if stop_at is not None and time.monotonic() >= stop_at:
        run.left = True
        return True
    return False


async def _run_page(
    org: str,
    namespace: str,
    runner: ReleaseRunner,
    erasure_id: str,
    page: Sequence[dict[str, Any]],
    run: _Pass,
    scope_type: str,
    stop_at: float | None,
) -> bool:
    """Run `page` and add its finished rows to `run`; False when the pass ended first. A
    page whose documents overflow one filter runs as two halves, down to one document,
    each run checked against the stop as a page is."""
    if _ends(run, stop_at):
        return False
    try:
        attempt = await _attempt(org, namespace, runner, erasure_id, page, stop_at=stop_at)
    except FilterOverflow:
        if len(page) == 1:
            # No later call fits it either: it waits, logged, without holding the leg.
            log.warning(
                "hold waits: a document of erasure %s in %s overflows one filter",
                erasure_id,
                log_value(namespace),
            )
            return True
        half = len(page) // 2
        for part in (page[:half], page[half:]):
            if not await _run_page(
                org, namespace, runner, erasure_id, part, run, scope_type, stop_at
            ):
                return False
        return True
    if attempt is None:
        run.left = True
        return True
    left, indexed = attempt
    done = [r for r in page if str(r["source_uri"]) not in left]
    run.left = run.left or bool(left)
    run.finished[scope_type] += done
    if indexed:
        run.indexed |= {_key(r) for r in done}
    return True


async def _attempt(
    org: str,
    namespace: str,
    runner: ReleaseRunner,
    erasure_id: str,
    page: Sequence[Mapping[str, Any]],
    *,
    stop_at: float | None = None,
) -> tuple[set[str], bool] | None:
    """One run of `page`: the documents its runner left and whether it asked for an
    index rebuild; None when the runner failed, which leaves every row waiting.
    FilterOverflow passes through. Each wait for a mutation in the run ends at `stop_at`,
    the leg's share of the pass, or before the pass's own end (`saga_steps.pass_cut`), so
    a replica that never lists a command leaves the page waiting without holding the
    pass's other legs."""
    from server.erasure.app import saga_steps

    docs = [str(r["source_uri"]) for r in page]
    with index_due() as due:
        try:
            # The erasure's record covers what its release deletes, as it covers its saga's.
            with governance_journal.journalled_by("erasure.request"), saga_steps.pass_cut(stop_at):
                await runner.run(org, namespace, docs, erasure_id=erasure_id, rows=page)
            left: set[str] = set()
        except ReleaseLeft as e:
            left = set(e.left)
        except FilterOverflow:
            raise
        except Exception as e:  # noqa: BLE001 — one erasure's documents must not stop another's
            log.warning(
                "hold waits: erasure %s in %s not finished: %s",
                erasure_id,
                log_value(namespace),
                type(e).__name__,
            )
            return None
    return left, bool(due)


async def _mark_done(
    org: str, namespace: str, finished: Mapping[str, Sequence[Mapping[str, Any]]]
) -> int:
    """Write the finished rows done, audit them and call each scope type's finish hook."""
    at = _now()
    made = [r for rs in finished.values() for r in rs]
    await store.write([_done_row(r, at) for r in made])
    await _audit_finished(org, namespace, made)
    for scope_type, rs in finished.items():
        runner = RELEASE_RUNNERS.get(scope_type)
        if rs and runner is not None and runner.finished is not None:
            try:
                await runner.finished(org, sorted({str(r["erasure_id"]) for r in rs}))
            except Exception as e:  # noqa: BLE001 — the rows stay done; the hook runs again
                log.warning("hold waits: %s finish hook failed: %s", scope_type, type(e).__name__)
    return len(made)


async def _rebuild(
    org: str, namespace: str, rows: Sequence[Mapping[str, Any]]
) -> set[tuple[str, str]]:
    """The namespace's one index rebuild of the call, then the keys of `rows` (finished
    by a runner that asked for it) whose vectors are still stored, a user's runner's by
    the user's own: every one of them when the rebuild fails."""
    from server.erasure.app import saga_steps

    by_writer: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        by_writer[str(r["user_id"]) if r["scope_type"] == "user_id" else ""].append(r)
    left: set[tuple[str, str]] = set()
    try:
        # A step of the released erasures, as their runners' are (`_attempt`).
        with governance_journal.journalled_by("erasure.request"):
            await saga_steps.rebuild_document_index(org, [namespace])
        for user_id, rs in by_writer.items():
            uris = sorted({str(r["source_uri"]) for r in rs})
            counts = await store.released_vectors_left(org, namespace, uris, user_id=user_id)
            left |= {_key(r) for r in rs if counts.get(str(r["source_uri"]))}
    except Exception as e:  # noqa: BLE001 — the documents stay waiting and run again
        log.warning(
            "hold waits: index rebuild of %s failed: %s", log_value(namespace), type(e).__name__
        )
        return {_key(r) for r in rows}
    return left


async def _delete_expired(org: str, namespace: str) -> None:
    try:
        done = await store.expired_done_keys(
            org, namespace, days=DONE_KEPT_DAYS, limit=_EXPIRED_PAGE
        )
        await store.delete_done(org, namespace, done)
    except Exception as e:  # noqa: BLE001 — the next call deletes them
        log.warning(
            "hold waits: done rows of %s not deleted: %s", log_value(namespace), type(e).__name__
        )
