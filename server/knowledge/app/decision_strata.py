"""knowledge.suites.decision_sample: a namespace's deployment decision stratum
(docs/features/memory/decision-strata.md).

A namespace admin, the measurement owner, draws one task at a time by a stated rule,
recorded with the task: per origin, a precision sample of mined decisions and a labelling
sample of documents, each origin by its own first rows in the seeded hash order, so a
small origin is never crowded out by a large one. The documents are drawn from the
documents alone, never from what the miner made of them, so the sample is fixed before
any miner output is shown. A sampled document of the namespace itself takes up to
`LINKED_MAX` documents linked to it into its set; a document read through its own list
(a mirror's) is drawn alone. A rolling source's items are never drawn: they expire within
its window, and so would their labels (`drawn_from`); nor is a document holding a
detected hidden passage, which a report never scores (`ds.hides_passages`).

Both samples are drawn from what the caller's own read serves: a document the caller's
label condition leaves out, or a copy a read withholds (`copy_freshness`), is not drawn,
nor is a decision first said in one or whose record the caller's read does not return.
The decisions mined from the namespace's per-item items, held in its live mirror, are
drawn with its own, each only while the current list of the item it governs from admits
the caller (`decision_mirror.Admission`); a draw whose lists cannot be read is refused
(503 `mirror_unread`) rather than drawn without them. Where a decision is stored decides
how it is drawn, read and reviewed, never the document it was first said in: one moved
from the mirror into the namespace keeps its id and key and edges naming the mirror's
documents, and is the namespace's, drawn once while both hold it. A reply names an item
by reference and only when the reader's own read admits it: an item of the namespace
when the reader's label condition admits its document, a per-item item when the reader's
access list admits its copy now, the exact-address check a get of a mirrored copy runs,
whose proof the reply's publication checks again, and a decision also while the reader's
read serves its sampled row by id where it is stored: the miner's live row at the key
holds the sampled id, the reader's label admits that row, it is not past its expiry, and
a decision held in the namespace's live mirror is admitted to the reader as it is at a
draw. A page of items reads on past the rest until it holds its `limit`, and its cursor,
sealed, stands at the last item it lists, so nothing in a reply tells of an item the
reader's read does not admit. A per-item item reads as the namespace with
`access: per_item`, never as its mirror.

A report scores the task against the decision quality gate, per origin and per source:
precision from the people's reviews of the precision sample, recall from the labelled
documents' settled gold, each figure with its interval. The latest report is stored with
the task and read back by `get`, and a report writes nothing else: whether mining stays on
is the admin's call. The stored figures count only what every admin's read serves: no
per-item item, one drawn from a mirror's document, no per-item decision, which the
namespace's mirror holds, and no item, sampled decision or mined decision whose row
carries a label (`audit_label.label_of`), a mined decision judged by one record of its
key whoever reports (`MinedOn.carries_label`). So `get`, the gauge and the alert read
the same figures for every admin whoever reported, and none counts what any admin's
list or label condition could refuse. A report's own answer adds, for its caller alone,
the per-item items whose copy the caller's list admits now, the per-item decisions the
caller is admitted to, and the items and decisions that carry a label the caller's label
condition admits, and names how many in `caller_counted`. A copy whose access could not
be confirmed now leaves out of it each per-item item drawn from it, each sampled decision
governed from it and each per-item item a per-item decision governed from it quotes, and
the answer names in `caller_unchecked` how many of those items a figure might count.

A sampled decision's review is read where the decision is stored now: in the namespace
for every caller, under the caller's label, and in the namespace's live mirror only for a
caller the current list of the item it governs from admits (and, for a per-item item, the
list of the copy it was first said in), as private work (`caller_reviews`). So
`precision_reviewed`, like the figures, counts a review of a decision the mirror stores,
one drawn from a per-item item or one a narrowing moved there from the namespace, only
for such a caller, and a caller its lists refuse reads what it would with no review. A
decision whose review in the mirror is left unread because a copy could not be confirmed
now, and on which no review read stands, is counted in `precision_unread`.

Every write waits until every live process runs `DECISION_STRATA_MIGRATION`: an older
process's erasure and privacy purge have no step for the table.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from server.auth import fail_closed, machines, namespace_labels
from server.auth.context import caller_in, current_auth
from server.core import audit_label, ch_params, label_scope, leases, request_work
from server.core.background import bounded_gather
from server.core.ch import decision_reads, get_client
from server.core.cursors import open_bound, seal_bound
from server.core.datetimes import (
    as_aware_utc,
    naive_utc_now_ms,
    naive_utc_now_seconds,
    to_naive_utc,
)
from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS, STRATUM_ORIGINS
from server.core.diagnostics import private_work
from server.core.errors import (
    BackendUnavailableError,
    CursorInvalidError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_decision_strata import (
    DecisionSampleInput,
    DecisionSampleOutput,
    OriginFigures,
    OriginProgress,
    SampledItemOut,
    SampleRuleIn,
    SourceFigures,
)
from server.knowledge.app import copy_freshness, item_links_read, source_windows
from server.knowledge.app.document_reads import copy_name, known_documents
from server.knowledge.domain import addresses, rolling
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain import sources as source_rules
from server.knowledge.domain.decision_strata import (
    DECISION_STRATA_MIGRATION,
    LINKED_MAX,
    ORIGIN_KEYS,
    SEED_MAX,
    TASK_DAYS,
    WINDOW_DAYS_DEFAULT,
    WINDOW_DAYS_MAX,
    SampleRule,
    progress_counts,
    rule_from_json,
    rule_text,
    rule_to_json,
    sampled_id,
)
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.mining import mines
from server.knowledge.domain.source_controls import mining_json_of
from server.knowledge.domain.sources import KnowledgeSource, is_assigned
from server.knowledge.store import decision_strata as store
from server.knowledge.store import documents
from server.knowledge.store.discussion_turns import turn_maps_many
from server.knowledge.store.mirrors import mirrors_of
from server.knowledge.store.source_controls import read_controls
from server.knowledge.store.sources import list_sources
from server.memory.app import decision_mirror, decision_sample
from server.memory.app.filled_pages import filled
from server.memory.app.provenance import writer_actor
from server.memory.domain.lineage import origin_of
from server.memory.domain.provenance import source_class_for

if TYPE_CHECKING:
    from server.knowledge.app.source_access import ReadPlan

# not a setting: the links read per sampled document, of which the first LINKED_MAX live
# documents of mining sources not drawn already join its set
LINKS_READ: Final = 32
# not a setting: how long one draw's reads and insert may take under its namespace's
# claim, whose TTL is sized for it (`leases.claim_ttl_s`); each statement is bound to
# `leases.statement_bound` of that TTL
DRAW_WORK_S: Final = 48.0
# not a setting: the documents one name read holds in memory while a report cuts names
NAME_TEXTS_HELD: Final = 32
NAME_READS_AT_ONCE: Final = 4  # not a setting: the name reads a report runs at once
SAMPLE_OP: Final = "knowledge.suites.decision_sample"
# The purpose a page cursor of a task's items, or of a claim, is sealed for
# (`cursors.seal_bound`); its scope names the op.
_CURSOR_PURPOSE: Final = "decision-strata-cursor"
_RESTART: Final = (
    "cursor: not a next_cursor this op answered you for this task; start again without a cursor"
)


async def require_fleet() -> None:
    """503 `rollout_incomplete` until every live replica runs `DECISION_STRATA_MIGRATION`:
    an older replica's erasure and privacy purge have no step for loom.decision_strata."""
    await machines.require_fleet(get_client(), DECISION_STRATA_MIGRATION)


async def handle_decision_sample(input: DecisionSampleInput) -> DecisionSampleOutput:
    """The action `input` names. A close is gated on the fleet before any statement. The
    task's `cursor` is opened once the task is read and before any write (`items_after`),
    so a close or a report it refuses writes nothing."""
    if input.action == "draw":
        return await draw(input)
    if input.action == "close":
        await require_fleet()
    row = await _named_task(input)
    if row is None:
        return DecisionSampleOutput(
            state="none", public_default_origins=list(RELEASED_DEFAULT_ORIGINS)
        )
    after = items_after(input, str(row["task_id"]))
    if input.action == "close":
        row = await close(input, row)
    elif input.action == "report":
        return await report(input, row, after=after)
    return await get(input, row, after=after)


def sample_audit_subject(input: DecisionSampleInput, response: dict[str, Any]) -> dict[str, Any]:
    """What the audit row records: the action, the task and its state, never an item."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "action": input.action,
        "task_id": str(response.get("task_id") or ""),
        "state": str(response.get("state") or ""),
    }


async def _named_task(input: DecisionSampleInput) -> dict[str, Any] | None:
    """The task `task_id` names, '' the latest; None when the namespace has none. A named
    task of another namespace, or of none, is missing (404)."""
    if not input.task_id:
        return await store.latest_task(input.org, input.namespace)
    row = await store.task(input.org, input.namespace, input.task_id)
    if row is None:
        raise NotFoundError("no decision sample task with this id in the namespace")
    return row


# --- draw -----------------------------------------------------------------------------------


async def draw(input: DecisionSampleInput) -> DecisionSampleOutput:
    """Draw a new task by `input.rule` and answer it as `get` does. 409 `task_open` while
    a task is open, 503 `draw_busy` while another draw of the namespace holds its claim,
    and 503 `mirror_unread` while the lists that decide which per-item decisions the
    caller reads cannot be read (`_require_decided`). The answer's reads of the drawn
    items run before the insert, so a check of those lists that fails there answers
    `mirror_unread` too and stores nothing, where a resend would answer `task_open` once
    the task was stored."""
    await require_fleet()
    org, namespace = input.org, input.namespace
    claim = "decision-strata:" + json.dumps([org, namespace])
    # A lease has no fencing: `settle_writes` keeps the claim until an insert whose reply
    # was lost can no longer land, so a later draw cannot miss a task row an earlier
    # draw's insert may still land.
    ttl_s = leases.claim_ttl_s(DRAW_WORK_S)
    async with leases.holding(claim, ttl_s=ttl_s, settle_writes=True) as held:
        if not held:
            raise OverloadedError(
                "another draw of this namespace is running; retry shortly",
                retry_after_s=5,
                reason="draw_busy",
            )
        latest = await store.latest_task(org, namespace)
        if latest is not None and latest["state"] == "open":
            raise PreconditionFailedError(
                "a decision sample task is open in this namespace; close it before drawing another",
                reason="task_open",
                task_id=latest["task_id"],
            )
        sources = await list_sources(org, namespace)
        rule = resolve_rule(input.rule or SampleRuleIn(), [s.name for s in sources])
        # An assigned source's switch is in its controls row.
        controls = await read_controls(org, namespace, [s.name for s in sources if is_assigned(s)])
        windows = await source_windows.windows(sources)
        mining = [
            s.name
            for s in sources
            if drawn_from(
                s,
                windows[s.source_id],
                mining_json_of(controls.get(s.name), kind=s.kind, source_id=s.source_id),
            )
            and (not rule.sources or s.name in rule.sources)
        ]
        mirrors = await mirrors_of(org, [namespace], live_only=True)
        rows = await _drawn_rows(org, namespace, rule, mining, mirrors)
        try:
            read = await _read_of(org, namespace, [r for r in rows if r["row_kind"] == "item"])
        except decision_mirror.ListsUnread as e:
            raise _mirror_unread() from e
        await store.insert_rows(rows)
    return await get(input, rows[0], read=read)


def drawn_from(src: KnowledgeSource, window: rolling.Rolling | None, mining_json: str) -> bool:
    """A source whose items a stratum draws, as `rule_text` states it: one under no window
    (`window`, its own as `source_windows.window` reads it), and either the miner mines it
    (`mining.mines`, with `mining_json`, its stored mining options) or it is mirrored, so
    the per-item documents a mirror holds are measured too. A rolling copy's expiry would
    take its labels with it."""
    return window is None and (
        mines(src, mining_json) or src.access == source_rules.MIRRORED_ACCESS
    )


def resolve_rule(asked: SampleRuleIn, names: Sequence[str]) -> SampleRule:
    """`asked` with every default filled in: all five origins, the 90 days before now, a
    fresh seed. 422 `window` for an empty window or one wider than `WINDOW_DAYS_MAX`
    days, `unknown_source` naming a source the namespace does not hold."""
    until = asked.until.astimezone(UTC) if asked.until else datetime.now(UTC)
    since = asked.since.astimezone(UTC) if asked.since else until - timedelta(WINDOW_DAYS_DEFAULT)
    if not since < until <= since + timedelta(WINDOW_DAYS_MAX):
        raise ValidationError(
            f"since must be before until, at most {WINDOW_DAYS_MAX} days before it",
            reason="window",
        )
    unknown = next((s for s in asked.sources if s not in names), None)
    if unknown is not None:
        raise ValidationError(
            "the namespace holds no source of this name", reason="unknown_source", source=unknown
        )
    return SampleRule(
        origins=tuple(o for o in STRATUM_ORIGINS if not asked.origins or o in asked.origins),
        precision_per_origin=asked.precision_per_origin,
        documents_per_origin=asked.documents_per_origin,
        linked=asked.linked,
        since=since,
        until=until,
        sources=tuple(dict.fromkeys(asked.sources)),
        seed=secrets.randbelow(SEED_MAX + 1) if asked.seed is None else asked.seed,
    )


def written_by(*, default: str) -> dict[str, Any]:
    """Who writes a row, from the request alone: its actor, its source class (`default`
    unless the request declares a downgrade), and the user the token reads as."""
    auth = current_auth()
    return {
        "actor": writer_actor(),
        "source_class": source_class_for(default=default),
        "agent": "-",
        "user_id": (auth.read_user_id if auth is not None else "") or "-",
        "session_id": "-",
    }


class _Draw:
    """The rows of one draw: its task row first, then one row per item. `exclude` is the
    term that leaves out the copies a read of the drawn namespaces withholds
    (`copy_freshness.Withheld.sql`), which every document read of the draw takes."""

    def __init__(
        self, org: str, namespace: str, rule: SampleRule, exclude: Callable[[dict[str, Any]], str]
    ) -> None:
        self.org, self.namespace, self.rule, self.exclude = org, namespace, rule, exclude
        self.task_id = secrets.token_hex(16)
        self.common = {
            **store.BLANK,
            "org": org,
            "namespace": namespace,
            "task_id": self.task_id,
            **written_by(default="observed"),
            "expires_at": naive_utc_now_seconds() + timedelta(days=TASK_DAYS),
        }
        self.rows: list[dict[str, Any]] = [
            {**self.common, "row_kind": "task", "body": rule_to_json(rule), "state": "open"}
        ]
        self.drawn: set[tuple[str, str]] = set()  # (item_namespace, source_uri) of documents

    def item(
        self, kind: str, key_namespace: str, key: str, set_id: str = "", **columns: Any
    ) -> str:
        """Add an item row keyed by `key` (a decision's key or a document's address) in
        `key_namespace`; its set is `set_id`, else its own. Answers its id."""
        item_id = sampled_id(self.task_id, kind, key_namespace, key)
        self.rows.append(
            {
                **self.common,
                "row_kind": "item",
                "item_id": item_id,
                "item_kind": kind,
                "set_id": set_id or item_id,
                **columns,
            }
        )
        return item_id


async def _drawn_rows(
    org: str,
    namespace: str,
    rule: SampleRule,
    mining: Sequence[str],
    mirrors: Mapping[str, str],
) -> list[dict[str, Any]]:
    namespaces = [namespace, *mirrors]
    held = await copy_freshness.withheld(org, namespaces)
    out = _Draw(org, namespace, rule, held.sql)
    await _precision(out, mining, mirrors)
    sampled = await _labelling(out, namespaces, mining, mirrors)
    if rule.linked and sampled:
        await _linked(out, sampled, mining)
    return out.rows


async def _precision(out: _Draw, mining: Sequence[str], mirrors: Mapping[str, str]) -> None:
    """Each origin's first mined decisions of the namespace in the hash order whose first
    item, of the namespace or a mirror of it, the caller's read serves, by that item, with
    the people fields its mined version states. The decisions its live mirror stores,
    mined from its per-item items, are candidates beside its own while the caller may be
    admitted to one (`_draw_admission`). A decision stored in the mirror that the current
    list of the item it governs from does not admit the caller to (`Admission.admit`,
    checked as private work), one whose sampled row the caller's read does not serve
    (`_served`), or one whose active record it does not return, is left out, and its
    origin reads short: a draw samples only what a listing would show its caller, and
    records what a record states only for a record its caller reads. The namespace that
    stores a decision decides, not its first item's: one moved from the mirror into the
    namespace is the namespace's, though its first item is a mirror's, and one held in
    both while it moves is drawn once, as the namespace's. Its reply reads the sampled row
    by id where it is stored (`admitted`). A draw of no precision share, or with no source
    to draw from, reads nothing here, so its lists are never asked."""
    rule = out.rule
    if not rule.origins or not mining or rule.precision_per_origin <= 0:
        return
    admission = await _draw_admission(out.org, out.namespace)
    mirror = admission.mirror if admission is not None else ""
    found = await decision_sample.mined_candidates(
        out.org,
        out.namespace,
        list(mirrors),
        item_mirror=mirror,
        origins=rule.origins,
        per_origin=rule.precision_per_origin,
        seed=rule.seed,
        since=to_naive_utc(rule.since),
        until=to_naive_utc(rule.until),
        sources=mining,
        exclude=out.exclude,
    )
    if admission is not None:
        # Private work: what a caller's draw counts is the same whether or not its lists
        # refuse a candidate the mirror stores.
        with private_work():
            admitted = await admission.admit(
                [r["memory_key"] for r in found if r["namespace"] == mirror]
            )
        await _require_decided(admission)
        found = [r for r in found if r["namespace"] != mirror or r["memory_key"] in admitted]
    found = await _served(out, found, mirror)
    stated = await decision_sample.people_stated(
        out.org, [(r["namespace"], r["memory_key"]) for r in found]
    )
    for r in found:
        people = stated.get((r["namespace"], r["memory_key"]))
        if people is None:
            continue
        out.item(
            "precision",
            r["namespace"],
            r["memory_key"],
            origin=r["origin"],
            item_namespace=r["doc_namespace"],
            source_uri=r["source_uri"],
            revision=int(r["doc_revision"]),
            source_name=r["source_name"],
            per_item=int(r["doc_namespace"] in mirrors),
            memory_id=r["memory_id"],
            memory_key=r["memory_key"],
            body=json.dumps(people),
        )


async def _served(out: _Draw, found: Sequence[dict[str, Any]], mirror: str) -> list[dict[str, Any]]:
    """The candidates of `found` whose sampled row the caller's read serves where it is
    stored, the check a listing makes of a drawn item (`admitted`,
    `decision_sample.served_decisions`). The active record of a key does not answer it:
    another writer may hold the key with a record the caller reads, while the extractor's
    row carries a removal the caller does not hold or is past its expiry. The rows
    `mirror` stores, each admitted already, are read as private work, as that check was."""

    def refs(*, mirrored: bool) -> set[tuple[str, str]]:
        return {
            (r["memory_key"], r["memory_id"])
            for r in found
            if (r["namespace"] == mirror) is mirrored
        }

    own = await decision_sample.served_decisions(out.org, out.namespace, refs(mirrored=False))
    with private_work():
        held = await decision_sample.served_decisions(out.org, mirror, refs(mirrored=True))
    return [
        r
        for r in found
        if (r["memory_key"], r["memory_id"]) in (held if r["namespace"] == mirror else own)
    ]


async def _draw_admission(org: str, namespace: str) -> decision_mirror.Admission | None:
    """Who a draw admits to the decisions the namespace's live mirror stores
    (`decision_mirror.item_admission`): None, and the mirror is not read, for a request
    that may be served no mirrored copy or whose per-item scope admits none, as for a
    namespace with no live mirror or several. Refused while the lists that decide it
    cannot be read (`_require_decided`)."""
    admission = await decision_mirror.item_admission(org, namespace)
    if admission is None:
        return None
    await _require_decided(admission)
    return admission if await admission.opens() else None


async def _require_decided(admission: decision_mirror.Admission) -> None:
    """503 `mirror_unread` while `admission` cannot decide who its lists admit
    (`Admission.undecided`): drawn without its decisions, their share would go to the
    namespace's own and the same seed would draw other items from the same data."""
    if await admission.undecided():
        raise _mirror_unread()


def _mirror_unread() -> BackendUnavailableError:
    """The 503 `mirror_unread` of a draw that could not read the lists that decide which
    per-item decisions its caller reads: nothing was drawn."""
    return BackendUnavailableError(
        "the access lists that decide which per-item decisions the caller reads could "
        "not be read; nothing was drawn, so resend the draw",
        retry_after_s=5,
        reason="mirror_unread",
        retryable=True,
    )


def _origin(row: Mapping[str, Any]) -> str:
    """A candidate document's origin, read from its origin keys alone, as decision mining
    reads it once every live server serves the `email` and `issue` origins."""
    return origin_of({k: row[k] for k in ORIGIN_KEYS if row[k]}, widened=True)


def _in_hash_order(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (int(r["h"]), r["namespace"], r["source_uri"]))


def _address(row: Mapping[str, Any]) -> ds.Address:
    """A candidate document's address."""
    return str(row["namespace"]), str(row["source_uri"])


async def _labelling(
    out: _Draw, namespaces: list[str], mining: Sequence[str], mirrors: Mapping[str, str]
) -> list[tuple[str, str]]:
    """Each origin's first documents in the hash order, with the revision live now; one
    no longer live is left out, and the origin reads short. Answers the sampled documents
    of the namespace itself, as (item id, address), in the hash order."""
    rule = out.rule
    if rule.documents_per_origin <= 0:
        return []
    found = await store.document_candidates(
        out.org,
        namespaces,
        mining,
        seed=rule.seed,
        per=rule.documents_per_origin,
        since=to_naive_utc(rule.since),
        until=to_naive_utc(rule.until),
        exclude=out.exclude,
    )
    taken: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in _in_hash_order(found):
        origin = _origin(r)
        if origin in rule.origins and len(taken[origin]) < rule.documents_per_origin:
            taken[origin].append(r)
    kept = _in_hash_order(r for rows in taken.values() for r in rows)
    heads = await live_heads(out.org, map(_address, kept))
    sampled: list[tuple[str, str]] = []
    for r in kept:
        head = heads.get(_address(r))
        if head is None:
            continue
        item_id = out.item(
            "labelling",
            r["namespace"],
            r["source_uri"],
            origin=_origin(r),
            item_namespace=r["namespace"],
            source_uri=r["source_uri"],
            revision=head.revision,
            source_name=r["source_name"],
            per_item=int(r["namespace"] in mirrors),
        )
        out.drawn.add((r["namespace"], r["source_uri"]))
        if r["namespace"] == out.namespace:
            sampled.append((item_id, r["source_uri"]))
    return sampled


async def _per_namespace[T](
    at: Iterable[ds.Address], read: Callable[[str, list[str]], Awaitable[Mapping[str, T]]]
) -> dict[ds.Address, T]:
    """What `read(namespace, source_uris)` answers by address for the addresses of `at`:
    per namespace, one read for each slice of its addresses that fits one form field
    (`ch_params.chunks`), every read made together."""
    by_namespace: dict[str, set[str]] = defaultdict(set)
    for ns, uri in at:
        by_namespace[ns].add(uri)
    parts = [
        (ns, part) for ns, uris in by_namespace.items() for part in ch_params.chunks(sorted(uris))
    ]
    found = await asyncio.gather(*(read(ns, part) for ns, part in parts))
    return {
        (ns, uri): value
        for (ns, _), by_uri in zip(parts, found, strict=True)
        for uri, value in by_uri.items()
    }


async def live_heads(
    org: str, at: Iterable[ds.Address]
) -> dict[ds.Address, documents.RevisionHead]:
    """The live head of each `(namespace, source_uri)` of `at` that a read serves, a
    withheld copy read as no document (`copy_freshness.kept_at`), read per namespace
    (`_per_namespace`) under either authority."""
    pairs = set(at)
    if not pairs:
        return {}
    served = await copy_freshness.kept_at(org, pairs)
    return await _per_namespace(served, lambda ns, uris: documents.revision_heads(org, ns, uris))


async def item_heads(
    org: str, items: Iterable[Mapping[str, Any]]
) -> dict[ds.Address, documents.RevisionHead]:
    """The live head of each sampled item's address."""
    return await live_heads(org, map(ds.item_address, items))


async def item_texts(org: str, items: Iterable[Mapping[str, Any]]) -> dict[ds.Address, ds.ItemText]:
    """The text of each sampled item's document at its pinned revision as its spans count
    it (`ds.ItemText`): no passage a read leaves out is read into a name, and a copy the
    reads withhold is not read at all (`copy_freshness.kept_at`). `ds.NO_TEXT` for a
    document gone, a copy withheld, or a live document at another revision. One read of
    the withhold state, then the documents per namespace (`_per_namespace`)."""
    pinned = {ds.item_address(r): int(r["revision"]) for r in items}

    async def read(ns: str, uris: list[str]) -> dict[str, ds.ItemText]:
        # served: hidden_text.served, by `ds.item_text`
        return {
            d.source_uri: ds.item_text(d.content, d.hidden_json, d.hidden_visible)
            for d in await documents.get_many_by_uris(org, ns, uris)
            if d.revision == pinned[(ns, d.source_uri)]
        }

    at = sorted(pinned)
    if not at:
        return {}
    kept = await copy_freshness.kept_at(org, at)
    return dict.fromkeys(at, ds.NO_TEXT) | await _per_namespace(kept, read)


# What a report reads of a labelling item's head beside the heads: its revision, its
# hidden-passage list and the label columns the label condition tests it by.
_LABELLING_HEAD_COLUMNS: Final = ("revision", "hidden_json", *label_scope.DEPENDENT_COLUMNS)


async def heads_and_hidden(
    org: str, items: Sequence[Mapping[str, Any]]
) -> tuple[dict[ds.Address, documents.RevisionHead], set[ds.Address], set[ds.Address]]:
    """The live head of each of `items` (`item_heads`), the addresses of its labelling
    items a report leaves out for a hidden passage, and those of its labelling items whose
    head is not known to carry no label, which the stored report leaves out: one withhold
    read for all three (`copy_freshness.kept_at`), then per namespace (`_per_namespace`)
    the heads and the labelling items' revision, hidden-passage and label columns, no
    text, read together. An item is hidden when its head is at its pinned revision, and
    the columns read at that revision list a detected passage (`ds.hides_passages`), or
    were read at another revision or not at all: a revision that lands between the two
    reads is not known to hold none. One whose head is gone or moved is left to the drift
    rules. An item with a head carries no label only when the columns, read at its head's
    revision, carry none (`audit_label.label_of`): stored in the namespace with no label
    set and no removal, which every admin's label condition admits."""
    at = {ds.item_address(r) for r in items}
    if not at:
        return {}, set(), set()
    pinned = {
        ds.item_address(r): int(r["revision"]) for r in items if r["item_kind"] == "labelling"
    }
    served = await copy_freshness.kept_at(org, sorted(at))

    async def columns(ns: str, uris: list[str]) -> dict[str, dict[str, Any]]:
        found = await documents.head_columns(org, ns, uris, _LABELLING_HEAD_COLUMNS, deleted=False)
        return {u: {**h, "namespace": ns} for u, h in found.items()}

    heads, read = await asyncio.gather(
        _per_namespace(served, lambda ns, uris: documents.revision_heads(org, ns, uris)),
        _per_namespace((a for a in served if a in pinned), columns),
    )
    hidden: set[ds.Address] = set()
    carrying: set[ds.Address] = set()
    for address, revision in pinned.items():
        head = heads.get(address)
        if head is None:
            continue
        pinned_head = head.revision == revision
        found = read.get(address)
        if found is None or int(found["revision"]) != head.revision:
            carrying.add(address)
            if pinned_head:
                hidden.add(address)
            continue
        if audit_label.label_of(found) is not None:
            carrying.add(address)
        if pinned_head and ds.hides_passages(str(found.get("hidden_json") or "")):
            hidden.add(address)
    return heads, hidden, carrying


def _key(org: str, uri: str) -> int:
    """The address key of `uri`; 0, which no key is, for an address no link can name."""
    try:
        return addresses.key(org, uri)
    except ValueError:
        return 0


async def _linked(out: _Draw, sampled: list[tuple[str, str]], mining: Sequence[str]) -> None:
    """Into each sampled document's set, in the hash order, up to `LINKED_MAX` live
    documents of the namespace's mining sources that one of its links names and no set
    holds yet. A document's links are read at every key a link names it by, as every link
    read keys it (`item_links_read.with_keys`: its address, its stored forms and the
    addresses its aliases name), under the rows the one authority rule keeps with `all`
    (`item_links_read.every_row_terms`); they and the documents they name are read under
    the caller's label condition (`store.linked_addresses`, `store.documents_at`)."""
    refs = await item_links_read.with_keys(
        out.org,
        [
            item_links_read.SeedRef(
                namespace=out.namespace,
                source_uri=uri,
                address=uri,
                shown_namespace=out.namespace,
                keys=(),
            )
            for _, uri in sampled
        ],
    )
    keys: dict[int, list[str]] = defaultdict(list)  # address key -> sampled item ids
    for (item_id, _), ref in zip(sampled, refs, strict=True):
        for k in ref.keys:
            keys[k].append(item_id)
    if not keys:
        return
    links = await store.linked_addresses(
        out.org,
        out.namespace,
        list(keys),
        seed=out.rule.seed,
        per=LINKS_READ,
        terms=item_links_read.every_row_terms(),
    )
    if not links:
        return
    # sampled item id -> linked address keys, each once, in the order the links were read
    named: dict[str, dict[int, None]] = defaultdict(dict)
    for r in links:
        for item_id in keys[int(r["end_key"])]:
            named[item_id][int(r["other_key"])] = None
    found = await _named_documents(out, links, mining)
    for set_id, _uri in sampled:
        joined = 0
        for k in named.get(set_id, ()):
            if joined == LINKED_MAX:
                break
            if k not in found:
                continue
            r, head = found[k]
            if (out.namespace, r["source_uri"]) in out.drawn:
                continue
            out.item(
                "labelling",
                out.namespace,
                r["source_uri"],
                set_id,
                origin=_origin(r),
                item_namespace=out.namespace,
                source_uri=r["source_uri"],
                revision=head.revision,
                source_name=r["source_name"],
                per_item=0,
            )
            out.drawn.add((out.namespace, r["source_uri"]))
            joined += 1


async def _named_documents(
    out: _Draw, links: Sequence[Mapping[str, Any]], mining: Sequence[str]
) -> dict[int, tuple[dict[str, Any], documents.RevisionHead]]:
    """The live document of the namespace's mining sources at each address key `links`
    name. A link holds the canonical address, so a document is matched by its address
    key, whatever spelling it is stored at; of two spellings stored apart, the first."""
    wanted = {int(r["other_key"]) for r in links}
    found = await store.documents_at(
        out.org,
        out.namespace,
        mining,
        sorted({r["other_address"] for r in links}),
        exclude=out.exclude,
    )
    keyed = sorted(
        ((k, r) for r in found if (k := _key(out.org, r["source_uri"])) in wanted),
        key=lambda kr: kr[1]["source_uri"],
    )
    heads = await live_heads(out.org, (_address(r) for _, r in keyed))
    named: dict[int, tuple[dict[str, Any], documents.RevisionHead]] = {}
    for k, r in keyed:
        if (head := heads.get(_address(r))) is not None:
            named.setdefault(k, (r, head))
    return named


# --- get and close --------------------------------------------------------------------------


async def close(input: DecisionSampleInput, row: dict[str, Any]) -> dict[str, Any]:
    """Close the task `row` reads, which `input` names, once its caller passed the fleet
    gate: a newer task row with `state = 'closed'` that copies every column of the one it
    replaces. A closed task is answered unchanged and nothing is written."""
    if row["state"] == "closed":
        return row
    closed = {**row, "org": input.org, "namespace": input.namespace, "state": "closed"}
    await store.insert_rows([closed])
    return closed


def _drawn_at(row: Mapping[str, Any]) -> datetime:
    """When the task was drawn: its rows expire `TASK_DAYS` after it (UTC)."""
    expires: datetime = row["expires_at"]
    return as_aware_utc(expires) - timedelta(days=TASK_DAYS)


def wire_rule(rule: SampleRule) -> SampleRuleIn:
    """`rule` as a reply names it, every field `SampleRuleIn` names filled in."""
    return SampleRuleIn.model_validate(asdict(rule))


@dataclass(frozen=True, slots=True)
class _Read:
    """What `get` answers from: the task's item, claim, label and adjudication rows, the
    item addresses that hold a live document, the sampled decisions' reviews as the
    caller reads them (`caller_reviews`) and the task's latest report row (`body` and
    `ts`; None before the first), or the figures a report answers its caller with. A
    draw or a report has read or written them all, so the `get` it answers with reads
    none again."""

    rows: Sequence[Mapping[str, Any]]
    live: Collection[ds.Address]
    reviews: Reviews
    report: Mapping[str, Any] | None


async def _read(org: str, namespace: str, task_id: str) -> _Read:
    """The task's rows and its stored latest report, read together, then what `_read_of`
    reads of them."""
    rows, report = await asyncio.gather(
        store.progress(org, namespace, task_id), store.stored_report(org, namespace, task_id)
    )
    return await _read_of(org, namespace, rows, report)


async def _read_of(
    org: str,
    namespace: str,
    rows: Sequence[Mapping[str, Any]],
    report: Mapping[str, Any] | None = None,
) -> _Read:
    """What `get` answers from for a task's rows `rows` and its latest report `report`:
    the live heads of its items of the namespace, which `left` counts (`_progress`), and
    the reviews of its sampled decisions as the caller reads them (`caller_reviews`), read
    together. No head of a per-item item is read. Raises BackendUnavailableError when the
    lists that decide those reviews could not be read."""
    items = [r for r in rows if r["row_kind"] == "item"]
    live, reviews = await asyncio.gather(
        item_heads(org, (r for r in items if not r["per_item"])),
        caller_reviews(org, namespace, [r for r in items if r["item_kind"] == "precision"]),
    )
    return _Read(rows, live.keys(), reviews, report)


async def get(
    input: DecisionSampleInput, row: dict[str, Any], *, after: str = "", read: _Read | None = None
) -> DecisionSampleOutput:
    """The task `row` reads, its progress per origin, its stored latest report, which
    counts no per-item item or decision and none that carries a label, and, with
    `include_items`, a page of the items the caller's own read admits (`_items_page`) past
    item id `after`, the position its `cursor` carries (`items_after`), with the next
    page's cursor sealed for the caller and the task; from `read` when one is given, else
    from one `_read`."""
    rule = rule_from_json(row["body"])
    task_id = str(row["task_id"])
    if read is None:
        read = await _read(input.org, input.namespace, task_id)
    out = DecisionSampleOutput(
        task_id=task_id,
        state=row["state"],
        rule=wire_rule(rule),
        rule_text=rule_text(rule),
        drawn_at=_drawn_at(row),
        origins=_progress(rule, input.namespace, read),
        public_default_origins=list(RELEASED_DEFAULT_ORIGINS),
    )
    if read.report is not None:
        _with_report(out, read.report)
    if not input.include_items:
        return out
    page, last = await _items_page(input.org, input.namespace, task_id, after, input.limit)
    out.items = [item_out(input.namespace, r) for r in page]
    out.next_cursor = "" if last is None else sealed_cursor(_items_scope(input, task_id), last)
    return out


def _items_scope(input: DecisionSampleInput, task_id: str) -> list[str]:
    """What a cursor of the task's item pages is bound to (`cursor_scope`)."""
    return cursor_scope(SAMPLE_OP, input.org, input.namespace, task_id)


def items_after(input: DecisionSampleInput, task_id: str) -> str:
    """The item id the page of the task `task_id` that `input` asks for reads on after:
    the position its `cursor` carries, sealed for the caller and the task, '' without
    one; refused as `opened_cursor` refuses it. It reads nothing, so a caller opens it
    before any write."""
    if not input.cursor:
        return ""
    return str(opened_cursor(_items_scope(input, task_id), input.cursor))


async def _items_page(
    org: str, namespace: str, task_id: str, after: str, limit: int
) -> tuple[list[dict[str, Any]], str | None]:
    """The first `limit` items of the task past item id `after` that the caller's own read
    admits (`admitted`), in item id order, and the id of the last of them when another it
    admits follows, else None. The page reads on past the items it leaves out
    (`filled_pages.filled`), so neither its length nor where the next page starts tells of
    them. Those reads grow with the items it leaves out, so the answer holds its store
    figures back."""

    async def read(at: str | None, size: int) -> list[dict[str, Any]]:
        return await store.items_page(org, namespace, task_id, after=at or "", limit=size)

    async def served(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        shown = await admitted(org, namespace, rows)
        return [r for r in rows if r["item_id"] in shown]

    request_work.withhold_store_parts()
    return await filled(read, served, _item_id, after or None, limit, op=SAMPLE_OP)


def _item_id(row: Mapping[str, Any]) -> str:
    return str(row["item_id"])


def cursor_scope(op: str, org: str, namespace: str, *bound: str) -> list[str]:
    """What a cursor of `op` is bound to: the op, the caller as it is in `org`
    (`context.caller_in`), the org, the namespace and `bound`, the task and whatever else
    decides its rows, so it reads on no other list."""
    return [op, caller_in(org), org, namespace, *bound]


def sealed_cursor(scope: Sequence[str], position: Any) -> str:
    """The cursor that reads on after `position`, sealed under `scope`: its caller reads
    nothing of it."""
    return seal_bound(_CURSOR_PURPOSE, scope, position)


def opened_cursor(scope: Sequence[str], cursor: str) -> Any:
    """The position `sealed_cursor` sealed under `scope`. A cursor answered for another
    list, task or caller, edited, or not sealed by this build is refused, 422
    `CURSOR_INVALID`: the client starts again without one."""
    try:
        position, _ = open_bound(_CURSOR_PURPOSE, scope, cursor)
    except ValidationError:
        raise CursorInvalidError(_RESTART, field="cursor") from None
    return position


def _with_report(out: DecisionSampleOutput, stored: Mapping[str, Any]) -> None:
    """Fill `out` with the stored report `stored` as it was computed."""
    body = json.loads(stored["body"])
    out.figures = {o: OriginFigures.model_validate(f) for o, f in body["figures"].items()}
    out.by_source = {s: SourceFigures.model_validate(f) for s, f in body["by_source"].items()}
    out.below_gate = list(body["below"])
    out.reported_at = as_aware_utc(stored["ts"])


def _progress(rule: SampleRule, namespace: str, read: _Read) -> dict[str, OriginProgress]:
    """Per origin of the rule: what was drawn, what the draw found short of the rule, how
    far labelling and review got, and the items of the namespace whose address holds no
    live document the caller's read serves now. A per-item item is never counted as left:
    whether a mirrored copy was removed is shown to no one, as a mirrored source's removed
    count is not, since only the readers its list admits may know of it. A review counts
    as the caller reads it (`caller_reviews`): one of a decision the mirror stores only
    for a caller the current list of the item it governs from admits. One left unread
    because a copy could not be confirmed now is counted in `precision_unread`
    (`Reviews.unread`)."""
    out: dict[str, OriginProgress] = {origin: OriginProgress() for origin in rule.origins}
    for r in read.rows:
        if r["row_kind"] != "item":
            continue
        p = out.setdefault(r["origin"], OriginProgress())
        if r["item_kind"] == "precision":
            p.precision_drawn += 1
            p.precision_reviewed += read.reviews.of(r).outcome != "pending"
            p.precision_unread += read.reviews.unread(r)
        elif r["set_id"] == r["item_id"]:
            p.documents_drawn += 1
        else:
            p.linked_drawn += 1
        p.left += not r["per_item"] and ds.item_address(r) not in read.live
    marks = (r for r in read.rows if r["row_kind"] != "item")
    for origin, (claimed, twice, adjudicated) in progress_counts(marks).items():
        p = out.setdefault(origin, OriginProgress())
        p.claimed, p.labelled_twice, p.adjudicated = claimed, twice, adjudicated
    for origin, p in out.items():
        if origin in rule.origins:
            p.short = max(0, rule.precision_per_origin - p.precision_drawn) + max(
                0, rule.documents_per_origin - p.documents_drawn
            )
    return out


def _served_at(row: Mapping[str, Any]) -> str:
    """The item address a read serves a per-item item's copy at: its stored address before
    the last `#`, which names the copy's source."""
    return str(row["source_uri"]).rpartition("#")[0]


def item_out(namespace: str, row: Mapping[str, Any]) -> SampledItemOut:
    return SampledItemOut(
        item_id=row["item_id"],
        item_kind=row["item_kind"],
        origin=row["origin"],
        namespace=namespace,
        access="per_item" if row["per_item"] else "namespace",
        source_uri=_served_at(row) if row["per_item"] else row["source_uri"],
        revision=int(row["revision"]),
        set_id=row["set_id"],
        memory_id=row["memory_id"],
        memory_key=row["memory_key"],
    )


async def admitted(org: str, namespace: str, items: Sequence[Mapping[str, Any]]) -> set[str]:
    """The ids of `items` the caller's own read admits. An item of the namespace: when the
    reader's label condition admits its document, live or deleted, as every knowledge
    read of the namespace does (`documents.admitted_at`), and no read withholds its copy
    (`copy_freshness.kept_at`). A per-item item: when the reader's access list admits
    its copy now, the exact-address check a get of a mirrored copy runs
    (`known_documents`), whose proof is retained, so the reply is sent only once it holds
    again. A decision, also only while the reader's read serves its sampled row, as
    `memory.get_by_id` serves it: the extractor's live row at the key holds the sampled
    id, the reader's label scope admits that row, and it is not past its expiry
    (`decision_sample.served_decisions`). Its lineage, the key, the id and the document it
    names, is served only with the row, whose label is the decision's, not its first
    document's alone, so not once it is purged, whichever writer's record holds the key,
    nor once the extractor holds the key under a new id. The id is read where the decision
    may be stored, never only where its first item is: in the namespace, for every one, as
    for one moved there from the mirror with its id and key; and in the namespace's live
    mirror, for every one too, whatever its key, as for one a narrowing moved or copied
    there, only while the current list of the item the decision governs from admits the
    reader (`decision_sample.served_item_decisions`), as private work."""

    def sampled(r: Mapping[str, Any]) -> tuple[str, str]:
        return str(r["memory_key"]), str(r["memory_id"])

    precision = [r for r in items if r["item_kind"] == "precision"]
    of_namespace, of_items = await asyncio.gather(
        decision_sample.served_decisions(org, namespace, {sampled(r) for r in precision}),
        decision_sample.served_item_decisions(
            org,
            namespace,
            {(str(r["item_namespace"]), *sampled(r)) for r in precision},
        ),
    )
    read = of_namespace | of_items
    # Item ids by their document's (namespace, address), and by their copy as
    # `known_documents` names it: (the item address, its `copy_name`).
    own: dict[tuple[str, str], list[str]] = defaultdict(list)
    copies: dict[tuple[str, str], list[str]] = defaultdict(list)
    for r in items:
        item_id = str(r["item_id"])
        if r["item_kind"] == "precision" and sampled(r) not in read:
            continue
        if r["per_item"]:
            copy = copy_name(str(r["item_namespace"]), str(r["source_uri"]))
            copies[(_served_at(r), copy)].append(item_id)
        else:
            own[(str(r["item_namespace"]), str(r["source_uri"]))].append(item_id)
    with decision_reads():
        shown = await documents.admitted_at(org, await copy_freshness.kept_at(org, own))
        out = {i for key in shown for i in own[key]}
        if copies:
            known = await known_documents(org, namespace, list(copies), publish=True)
            out.update(i for key in known for i in copies[key])
    return out


# --- report ---------------------------------------------------------------------------------


async def report(
    input: DecisionSampleInput, row: dict[str, Any], *, after: str = ""
) -> DecisionSampleOutput:
    """Score the task `row` reads, open or closed, store the result as its latest report,
    and answer as `get` does, its items past item id `after`, with the figures it
    computed. Every figure is a count over items, so no reply names a per-item item's
    address, and nothing but the report row is written.

    The stored figures count only what every admin's read serves: no per-item item, one
    drawn from a mirror's document, no per-item decision, and no item, sampled decision or
    mined decision whose row carries a label (`audit_label.label_of`), a mined decision
    judged by one record of its key whoever reports. So `get`, the gauge and the alert
    read them alike for every admin, whatever each one's access lists and label condition
    admit, and they are the same whoever reports. The answer adds, for its caller alone,
    the per-item items whose copy the caller's list admits now and the per-item decisions
    the caller is admitted to (`_caller_items`), a decision of the namespace's own items
    that its mirror stores now among them, and the items and decisions that carry a label
    the caller's label condition admits, and says how many in `caller_counted`. Those
    checks count and serve nothing, and one whose read failed, the label condition's
    included (`_require_label_state`), raises before anything is stored. A per-item copy
    past its source's recheck age with no live answer from the source is left out of the
    answer with each per-item item drawn from it, each sampled decision governed from it
    and each item a per-item decision governed from it quotes; the answer says how many
    in `caller_unchecked`, of those a figure might count: a precision item drawn from
    such a copy, or one only its decision's governing copy left out on which no review
    read stands, its review in the mirror being read only for a caller the lists admit;
    and a labelling item whose gold holds a decision recall counts, as it settles or as
    it might once the names its unread text holds are read (`_scored`)."""
    await require_fleet()
    org, namespace, task_id = input.org, input.namespace, str(row["task_id"])
    rule = rule_from_json(row["body"])
    await _require_label_state(org, namespace)
    rows = await store.task_sets(org, namespace, task_id)
    items = [r for r in rows if r["row_kind"] == "item"]
    precision = [r for r in items if r["item_kind"] == "precision"]
    adding = await _caller_items(org, namespace, items)
    (heads, (stored, caller)), reviews = await asyncio.gather(
        _live_and_scored(org, namespace, rows, items, adding),
        read_reviews(
            org, namespace, precision, adding.mirror, adding.reads_in_mirror, adding.withheld
        ),
    )

    # A review stands on the decision, not on the document it was first said in, so a
    # decision whose document is gone counts while its review stands.
    def reviewed(chosen: Iterable[Mapping[str, Any]], *, stored: bool) -> list[ds.Reviewed]:
        return [_reviewed(r, reviews.of(r, stored=stored)) for r in chosen]

    def adds(r: Mapping[str, Any]) -> bool:
        """Whether precision item `r` counts in the answer alone: a per-item one, while the
        caller's list admits its copy, or one whose decision carries a label, which the
        review read served the caller under its label condition."""
        if r["per_item"]:
            return ds.item_address(r) in adding.admitted
        return reviews.carries_label(r)

    of_namespace = [r for r in precision if not r["per_item"] and not adds(r)]
    own = reviewed(of_namespace, stored=True)
    # The caller's view of the same items: one whose decision the mirror stores, one a
    # narrowing moved there, counts its review only here, for a caller admitted to it there.
    answered_own = reviewed(of_namespace, stored=False)
    added = reviewed((r for r in precision if adds(r)), stored=False)
    reported = {
        "org": org,
        "namespace": namespace,
        "task_id": task_id,
        "row_kind": "report",
        "item_id": "",
        "labeller": "",
        "body": _report_body(own, stored, rule.origins),
        "state": "",
        **written_by(default="observed"),
        "expires_at": row["expires_at"],
        # Stamped here, not by the column default, so the answer gives the row's own time.
        "ts": naive_utc_now_ms(),
    }
    await store.insert_rows([reported])
    counted = (
        sum(a.outcome != s.outcome for a, s in zip(answered_own, own, strict=True))
        + sum(r.outcome != "pending" for r in added)
        + caller.added
    )
    # Left out by its own copy: no figure counts it now, whatever its review; left out only
    # by its decision's governing copy: counted while its review went unread.
    unchecked = sum(adding.own_withheld(r) or reviews.unread(r) for r in precision)
    answered = (
        {**reported, "body": _report_body([*answered_own, *added], caller, rule.origins)}
        if counted
        else reported
    )
    out = await get(input, row, after=after, read=_Read(rows, heads.keys(), reviews, answered))
    out.caller_counted = counted
    out.caller_unchecked = unchecked + caller.unchecked
    return out


async def _require_label_state(org: str, namespace: str) -> None:
    """Refuse a report (503 `label_state_unavailable`) whose caller's label condition over
    the namespace rests on state it could not read: the org's removals (`summary_unread`
    after a failed read) or a grant it needed (`fail_closed`). Under it the answer would
    leave out items and decisions that carry a label the caller reads, and read their gold
    as missed: a count it did not take. A report reads the namespace's own rows alone,
    never its derived shadow's: documents and memory heads by the namespace's name, and
    decision records with the shadows left out of the condition
    (`records.active_decision_records` with `own_rows`). The condition judges those rows by
    their removals, so the shadows' label sets and their items' lists decide nothing it
    reads. The per-item check reads its mirror's records under the mirror's condition, as
    private work whose failure refuses the report; a record is stored in its namespace,
    never in a shadow (`memory.app.records.RECORD_LABEL_TEXT`), so a shadow set it could
    not read leaves out no record a build writes. An org past `label_removals_max`, whose
    every read leaves out each row carrying a removal, is answered under that condition."""
    scope, unverified = await fail_closed.noting_unverified(label_scope.scope(org, [namespace]))
    removals = scope.summary_unread and namespace_labels.removals_unread(org)
    if unverified or fail_closed.answered_unverified() or removals:
        raise namespace_labels.LabelStateUnavailable(
            "The label state of the namespace could not be read; no report was stored."
        )


def _report_body(reviewed: Sequence[ds.Reviewed], scored: _Scored, origins: Sequence[str]) -> str:
    """A report's body: the precision figures of `reviewed` and the labelling half
    `scored`, per origin of `origins` and per source, and the origins below the gate."""
    by_origin = ds.report_figures(reviewed, scored.labelled, scored.lineage, origins)
    by_source = ds.source_figures(reviewed, scored.recalled)
    return ds.report_to_json(by_origin, by_source, ds.below_gate(by_origin))


@dataclass(frozen=True, slots=True)
class _Adding:
    """What a report's answer adds for its caller alone, and which sampled decisions the
    mirror stores that the caller's reviews are read for (`_caller_items`): the mirror
    whose per-item decisions a read of the namespace folds in, the caller's counting plan
    its checks share (`decision_mirror.counting_plan`), the addresses of the per-item
    items whose copy the caller's access list admits now, and the keys of the sampled
    decisions the mirror stores whose governing item's list admits the caller now; and
    the addresses of the per-item items, and the keys of the sampled decisions, whose
    copy's access could not be confirmed now (`decision_mirror.CountedCopies.unconfirmed`,
    `decision_mirror.CountedRecords.unconfirmed`)."""

    mirror: str = ""
    plan: ReadPlan | None = None
    admitted: frozenset[ds.Address] = frozenset()
    decisions: frozenset[str] = frozenset()
    unconfirmed: frozenset[ds.Address] = frozenset()
    unconfirmed_decisions: frozenset[str] = frozenset()

    def reads_in_mirror(self, row: Mapping[str, Any]) -> bool:
        """Whether the precision item `row`'s decision is read in the mirror for the
        caller: the mirror stores it and the list of the item it governs from admits the
        caller (`decisions`), and, for a per-item item, the copy it was first said in is
        admitted too (`admitted`), as its listing requires both."""
        return str(row["memory_key"]) in self.decisions and (
            not row["per_item"] or ds.item_address(row) in self.admitted
        )

    def withheld(self, row: Mapping[str, Any]) -> bool:
        """Whether the precision item `row` is left out because a copy could not be
        confirmed now: the per-item copy it was first said in (`own_withheld`), or the copy
        of the item its decision governs from where the mirror stores that decision
        (`unconfirmed_decisions`). Its review in the mirror is not read."""
        return self.own_withheld(row) or str(row["memory_key"]) in self.unconfirmed_decisions

    def own_withheld(self, row: Mapping[str, Any]) -> bool:
        """Whether the per-item copy the precision item `row` was first said in could not be
        confirmed now (`unconfirmed`), so no figure of the answer counts it, whatever review
        stands on it."""
        return bool(row["per_item"]) and ds.item_address(row) in self.unconfirmed


async def _caller_items(org: str, namespace: str, items: Sequence[Mapping[str, Any]]) -> _Adding:
    """The mirror whose per-item decisions a read of the namespace folds in
    (`decision_mirror.item_mirror`), the caller's counting plan, prepared once for every
    check of the read, the addresses of the task's per-item items drawn from that mirror
    whose copy the caller's access list admits now, checked as a read that counts them
    (`decision_mirror.counted_copies`), which a report's answer adds for its caller alone,
    and the keys of the sampled decisions of `items` that the mirror stores and the caller
    is admitted to (`decision_mirror.counted_records`): those of the namespace's own items,
    whatever their key, as one a narrowing moved or copied there, and those of the per-item
    items whose copy is admitted. Nothing for a task with no precision item and no per-item
    item. With several live mirrors, or before every live server reads per-item decisions,
    no mirror is named and nothing is added: no per-item decision would be read, so each
    decision a per-item item's gold states would read as missed. A per-item item drawn from
    another mirror is not added either, for the same reason. A copy past its source's
    recheck age with no live answer from the source is neither admitted nor refused, and
    its address, or the key of a decision governed from it, is named unconfirmed. Raises
    BackendUnavailableError when a check could not read the lists: a count it did not take
    is never read as a refusal."""
    precision = [r for r in items if r["item_kind"] == "precision" and r["memory_key"]]
    if not precision and not any(r["per_item"] for r in items):
        return _Adding()
    mirror = await decision_mirror.item_mirror(org, namespace)
    if not mirror:
        return _Adding()
    asked = sorted(
        {ds.item_address(r) for r in items if r["per_item"] and r["item_namespace"] == mirror}
    )
    if not asked and all(r["per_item"] for r in precision):
        return _Adding(mirror=mirror)
    plan = await decision_mirror.counting_plan(org, namespace)
    copies = (
        await decision_mirror.counted_copies(plan, namespace, asked)
        if asked
        else decision_mirror.CountedCopies()
    )
    keys = sorted(
        {
            str(r["memory_key"])
            for r in precision
            if not r["per_item"] or ds.item_address(r) in copies.admitted
        }
    )
    held = (
        await decision_mirror.counted_records(plan, org, namespace, mirror, keys)
        if keys
        else decision_mirror.CountedRecords()
    )
    return _Adding(
        mirror=mirror,
        plan=plan,
        admitted=copies.admitted,
        decisions=frozenset(r.memory_key for r in held.admitted),
        unconfirmed=copies.unconfirmed,
        unconfirmed_decisions=held.unconfirmed,
    )


@dataclass(frozen=True, slots=True)
class Reviews:
    """The standing reviews of a task's sampled decisions as one caller reads them
    (`read_reviews`), by `(namespace, memory_id)`: each decision's review in the task's
    namespace, and, for a decision of `mirror`, the namespace's live mirror, that the
    caller is admitted to there, its review in the mirror. A ref not read is absent."""

    namespace: str
    mirror: str = ""
    read: Mapping[tuple[str, str], decision_sample.Review] = field(default_factory=dict)
    # The memory ids of the decisions whose review in the mirror was not read because a
    # copy could not be confirmed now (`_Adding.withheld`).
    withheld: frozenset[str] = frozenset()

    def of(self, row: Mapping[str, Any], *, stored: bool = False) -> decision_sample.Review:
        """The standing review of the precision item `row`'s decision: one namespace
        stores it and the others answer `pending` or were not read, so the one that is
        not `pending` stands. `stored`: its review in the namespace alone, which the
        stored figures count, since they count no decision the mirror stores."""
        memory_id = str(row["memory_id"])
        refs = [(self.namespace, memory_id)]
        if self.mirror and not stored:
            refs.append((self.mirror, memory_id))
        found = (self.read[ref] for ref in refs if ref in self.read)
        return next((r for r in found if r.outcome != "pending"), decision_sample.PENDING)

    def carries_label(self, row: Mapping[str, Any]) -> bool:
        """Whether the decision the precision item `row` sampled carries a label where the
        namespace stores it, reviewed or not (`Review.carries_label`): the stored figures
        leave it out."""
        review = self.read.get((self.namespace, str(row["memory_id"])))
        return review is not None and review.carries_label

    def unread(self, row: Mapping[str, Any]) -> bool:
        """Whether the precision item `row`'s review in the mirror was not read because a
        copy could not be confirmed now (`withheld`), and no review read stands on it: it
        reads as not reviewed, though a review there may stand."""
        return str(row["memory_id"]) in self.withheld and self.of(row).outcome == "pending"


async def read_reviews(
    org: str,
    namespace: str,
    rows: Iterable[Mapping[str, Any]],
    mirror: str,
    in_mirror: Callable[[Mapping[str, Any]], bool],
    withheld: Callable[[Mapping[str, Any]], bool] | None = None,
) -> Reviews:
    """The standing reviews of the decisions the precision items `rows` sampled, at each
    one's memory id where it may be stored, which decides, never the namespace of the
    document it was first said in: a widening moves a decision from the mirror into the
    namespace with its id, key and review records (`decision_moves`), and a narrowing moves
    one into the mirror with its id and review records, or a part of one under a new id, at
    a key its part's list origin derives. Its review in the namespace, for every one, is
    read as any read of the namespace's rows is. Its review in `mirror`, the namespace's
    live mirror, is read only for one `in_mirror` passes, one the caller is admitted to
    there, as private work noted for no audit row (`decision_sample.item_reviews`): what a
    caller reads of a decision the mirror stores that its list refuses, its statements and
    `Server-Timing` included, is what it reads with no such decision. Those `withheld`
    passes, left out because a copy could not be confirmed now, are named in
    `Reviews.withheld`."""
    chosen = list(rows)
    own = [(namespace, str(r["memory_id"])) for r in chosen]
    held = [(mirror, str(r["memory_id"])) for r in chosen if mirror and in_mirror(r)]
    found, there = await asyncio.gather(
        decision_sample.reviews(org, own), decision_sample.item_reviews(org, held)
    )
    left = frozenset(str(r["memory_id"]) for r in chosen if withheld is not None and withheld(r))
    return Reviews(namespace, mirror, found | there, left)


async def caller_reviews(
    org: str, namespace: str, precision: Sequence[Mapping[str, Any]]
) -> Reviews:
    """The reviews of the precision items `precision` as the caller reads them, under the
    admission a report's answer counts by (`_caller_items`): a decision the namespace's
    live mirror stores, a per-item one or one of the namespace's own items a narrowing
    moved or copied there, whatever its key, has its review read only while the list of
    the item it governs from admits the caller now, and, for a per-item item, the copy it
    was first said in too. Those a copy left out because it could not be confirmed now are
    named (`Reviews.withheld`). Raises BackendUnavailableError when those lists could not
    be read."""
    adding = await _caller_items(org, namespace, precision)
    return await read_reviews(
        org, namespace, precision, adding.mirror, adding.reads_in_mirror, adding.withheld
    )


async def listed_reviews(
    org: str, namespace: str, precision: Sequence[Mapping[str, Any]]
) -> Reviews:
    """The reviews of the precision items `precision`, each listed to the caller now
    (`admitted`), as labelling reads them: a decision is listed from the namespace's live
    mirror, whatever its key, only while the list of the item it governs from admits the
    caller, so its review is read in that mirror too, as private work. No mirror is read
    for no precision item."""
    mirror = ""
    if precision:
        mirror = await decision_mirror.item_mirror(org, namespace)

    def in_mirror(r: Mapping[str, Any]) -> bool:
        return r["item_namespace"] in (namespace, mirror)

    return await read_reviews(org, namespace, precision, mirror, in_mirror)


def _reviewed(row: Mapping[str, Any], review: decision_sample.Review) -> ds.Reviewed:
    """A precision item with its review; its body says which people fields the mined
    version stated at the draw."""
    stated = json.loads(row["body"])
    return ds.Reviewed(
        origin=str(row["origin"]),
        source=str(row["source_name"]),
        outcome=review.outcome,
        stated=frozenset(k for k, v in stated.items() if v),
        corrected=review.corrected,
    )


@dataclass(frozen=True, slots=True)
class _ScoredSets:
    """The task's labelling sets as a report reads them, every item kept: `scored`, the
    items the figures count, and `read`, those whose text and turn map a report reads at
    the pinned revision."""

    sets: dict[str, ds.SetRows]
    scored: frozenset[str]
    read: frozenset[str]


def _scored_sets(
    rows: Iterable[dict[str, Any]],
    heads: Mapping[ds.Address, documents.RevisionHead],
    hidden: Collection[ds.Address],
) -> _ScoredSets:
    """The task's labelling sets, and which of their items a report scores. It scores no
    item whose address holds no live document, none that drifted (marked so, or moved from
    under its pinned revision under a holder's label, `SetRows.moved`, which the next
    labelling action marks), and none whose pinned revision holds a hidden passage
    (`hidden`). An item that moved with no such label is scored, unsettled, until
    labelling pins it again. A report reads the text of the scored items and of the hidden
    ones, live at their pinned revision, and of no other."""
    sets = ds.set_rows(r for r in rows if r["item_kind"] == "labelling")
    scored: set[str] = set()
    read: set[str] = set()
    for s in sets.values():
        for item_id, r in s.items.items():
            head = heads.get(ds.item_address(r))
            if (
                head is None
                or r["state"] == "drifted"
                or s.moved(item_id, head.revision) == "drifted"
            ):
                continue
            read.add(item_id)
            if ds.item_address(r) not in hidden:
                scored.add(item_id)
    return _ScoredSets(sets, frozenset(scored), frozenset(read))


class _Names:
    """Who a gold span names in its item at the pinned revision: a whole turn's speaker,
    from the item's turn map (`maps`), or a span's characters, cut from its text as the
    span counts it (`ds.ItemText`), read only for the spans asked. Texts are read
    `NAME_TEXTS_HELD` a read, `NAME_READS_AT_ONCE` reads at a time, and dropped once their
    names are cut, so a report holds names, not documents. Only the items of `rows` are
    read; a span of another, or one never asked, names no one."""

    def __init__(
        self, org: str, rows: Mapping[str, Mapping[str, Any]], maps: Mapping[str, TurnMap]
    ) -> None:
        self.org, self.rows, self.maps = org, rows, maps
        self.named: dict[tuple[str, ds.Span], str] = {}

    async def read(self, asked: Iterable[tuple[str, ds.Span]]) -> None:
        """Cut the name each span of characters among `asked` names, once, reading the
        texts its items need `NAME_TEXTS_HELD` a read, `NAME_READS_AT_ONCE` reads at a
        time."""
        wanted: dict[str, set[ds.Span]] = defaultdict(set)
        for i, span in asked:
            if not span.whole_turn and i in self.rows and (i, span) not in self.named:
                wanted[i].add(span)

        async def cut(part: list[str]) -> None:
            found = await item_texts(self.org, (self.rows[i] for i in part))
            for i in part:
                text = found.get(ds.item_address(self.rows[i]), ds.NO_TEXT)
                for span in wanted[i]:
                    self.named[(i, span)] = ds.person_named(span, text.of(span), self.turns(i))

        held = sorted(wanted)
        await bounded_gather(
            NAME_READS_AT_ONCE,
            (cut(held[at : at + NAME_TEXTS_HELD]) for at in range(0, len(held), NAME_TEXTS_HELD)),
        )

    def turns(self, item_id: str) -> Sequence[Turn] | None:
        return ds.turns_of(self.maps.get(item_id))

    def __call__(self, item_id: str, span: ds.Span) -> str:
        if span.whole_turn:
            return ds.person_named(span, "", self.turns(item_id))
        return self.named.get((item_id, span), "")

    def within(self, items: Collection[str]) -> Callable[[str, ds.Span], str]:
        """Who a span names to a read of `items` alone: no one in any other item, as a span
        of an item never read names no one."""
        return lambda item_id, span: self(item_id, span) if item_id in items else ""


@dataclass(frozen=True, slots=True)
class _Settled:
    """The task's settled gold as one half of a report reads it (`_settled`)."""

    # The items the half scores that have settled gold.
    scored: frozenset[str]
    # Each settled item's gold decisions, a label's refs prefixed with the item's id, which
    # keeps them apart across the task.
    gold: dict[str, list[ds.GoldDecision]]
    # Every settled gold decision, which joins decisions within its set.
    joining: list[ds.GoldDecision]
    # The gold that counts in no figure: its `same_as` names an item with no settled gold.
    unknown: frozenset[str]
    # The sets whose every item has settled gold, which the lineage figures count.
    complete: frozenset[str]
    # Who a span names, to the half's own reads alone.
    person: Callable[[str, ds.Span], str]

    def recall_counted(self, items: Iterable[str]) -> list[ds.GoldDecision]:
        """The settled gold of `items` a recall figure counts: all but `unknown`."""
        return [g for i in items for g in self.gold.get(i, ()) if g.ref not in self.unknown]


def _settled(
    sets: Mapping[str, ds.SetRows], read: _ScoredSets, person: Callable[[str, ds.Span], str]
) -> _Settled:
    """The settled gold of every set of `sets` as a half that reads the items of `read`
    settles it, `person` naming a span. A half names a span of the items it reads alone
    (`_Names.within`), so an item it does not read settles only where its labels agree
    without a name, or by its adjudication."""
    every: dict[str, tuple[ds.GoldDecision, ...]] = {}
    for s in sets.values():
        settled = ds.settled_set(s.claims, s.labels, s.adjudications, person=person)
        # An item whose row a re-pin race or partial removal took is in no set, though its
        # labels remain.
        every |= {i: golds for i, golds in settled.items() if i in s.items}
    gold = {i: [replace(g, ref=f"{i}/{g.ref}") for g in golds] for i, golds in every.items()}
    joining = [g for golds in gold.values() for g in golds]
    return _Settled(
        scored=frozenset(i for i in read.scored if i in every),
        gold=gold,
        joining=joining,
        unknown=frozenset(g.ref for g in joining if any(p.item not in every for p in g.same_as)),
        complete=frozenset(
            set_id for set_id, s in sets.items() if s.items and s.items.keys() <= every.keys()
        ),
        person=person,
    )


@dataclass(frozen=True, slots=True)
class _Scored:
    """The labelling sample's half of a report."""

    # Every figure over the items with settled gold; the report takes their recall.
    labelled: dict[str, dict[str, ds.Figure]]
    # Every figure over the sets whose every item has settled gold; the report takes their
    # lineage figures.
    lineage: dict[str, dict[str, ds.Figure]]
    # Each settled gold decision's source, and whether a mined decision pairs with it.
    recalled: list[tuple[str, bool]]
    # The items and decisions the stored half leaves out that enter a figure: an item with a
    # settled gold decision recall counts, and a decision paired with one. None in the
    # stored half.
    added: int = 0
    # The items it leaves out unconfirmed that a figure might count (`_scored`); 0 stored.
    unchecked: int = 0


async def _live_and_scored(
    org: str,
    namespace: str,
    rows: Sequence[dict[str, Any]],
    items: Sequence[Mapping[str, Any]],
    adding: _Adding,
) -> tuple[dict[ds.Address, documents.RevisionHead], tuple[_Scored, _Scored]]:
    """The live head of each of `items` of the namespace the caller's read serves and of
    each per-item item whose copy the caller's list admits (`adding`), and the labelling
    half scored over them (`heads_and_hidden`): stored, and for the caller (`_scored`). No
    head of a per-item item the list refuses is read: it counts in neither half."""
    heads, hidden, carrying = await heads_and_hidden(
        org, [r for r in items if not r["per_item"] or ds.item_address(r) in adding.admitted]
    )
    return heads, await _scored(org, namespace, rows, heads, hidden, carrying, adding)


async def _scored(
    org: str,
    namespace: str,
    rows: Sequence[dict[str, Any]],
    caller_heads: Mapping[ds.Address, documents.RevisionHead],
    hidden: Collection[ds.Address],
    carrying: Collection[ds.Address],
    adding: _Adding,
) -> tuple[_Scored, _Scored]:
    """Score the mined decisions that quote the labelled documents against their settled
    gold. A quote's offsets count in its revision's whole text, so each is made relative
    to the turn holding its start before it is matched, and a decision is matched within
    each set it quotes apart. Turn maps are read for the items that may settle alone.

    An item the figures do not score (`_scored_sets`) is settled too, and its gold counts
    in no figure but joins its group (`ds.figures`), so two scored items its gold joins
    stay joined: its names are read only while it is live at its pinned revision, so one
    gone or drifted settles only where its labels agree without a name, or by its
    adjudication. A set counts in the lineage figures once every item of it is settled.
    Until then, a gold decision whose `same_as` names an item with no settled gold counts
    in no figure (`unknown`): whether it states the decision another item's gold states
    is not known, so a mined decision that quotes both would pair with one of them and
    read the other as missed.

    It answers two halves, each settled over the items it reads (`_settled`). The first,
    which a report stores, reads no per-item item and no item whose head carries a label
    (`carrying`): each is as an item with no live document, so its gold neither counts as
    found nor reads as missed, and none of its names settles a set. No per-item decision,
    and no decision whose key's judged record carries a label (`MinedOn.carries_label`),
    pairs with any gold there. Every admin's read serves what carries no label, so the
    first half is the same whoever reports. The second, which the report answers its
    caller with, reads every item the caller's read serves a head of, and so adds the
    per-item items whose copies the caller's list admits (`adding`) and the items that
    carry a label the caller's label condition admits, the per-item decisions of its
    mirror that quote them and that the caller is admitted to
    (`decision_sample.per_item_on_items`), but none the caller's read of the namespace
    keeps under its key and memory id (`decision_sample.not_held`). It also adds the
    decisions whose judged record carries a label and is the one the caller reads
    (`decision_sample.mined_on_items`); it is the first when it adds none. A per-item
    item is a set of its own and the scope of its own gold, so adding it changes no other
    item's pairs; an item that carries a label may share a set, so its names settle that
    set in the second half alone. A per-item item the caller's list refuses, or an item
    whose label the caller's condition leaves out, has no head here, so neither its turn
    map nor its text is read. A per-item item that a per-item decision quotes whose
    governing item's copy could not be confirmed now is left out of the second half, its
    gold read neither as found nor as missed, unless the caller's read of the namespace
    keeps that decision too. Such an item is counted in the second half's `unchecked`
    when its settled gold holds a decision recall counts. So is a per-item item whose own
    copy could not be confirmed now and that is not marked drifted, whose names are not
    read: when its gold holds such a decision as it settles, or as it would settle were
    every name its labels compare the same person's (`ds.anyone`)."""
    per_item_at = {ds.item_address(r) for r in rows if r["per_item"]}
    stored_heads = {
        a: h for a, h in caller_heads.items() if a not in carrying and a not in per_item_at
    }
    stored_sets = _scored_sets(rows, stored_heads, hidden)
    caller_sets = _scored_sets(rows, caller_heads, hidden)
    sets = caller_sets.sets
    by_item = {i: r for s in sets.values() for i, r in s.items.items()}
    settling = caller_sets.read & set().union(
        *(ds.settling_items(s.claims, s.labels, s.adjudications) for s in sets.values())
    )
    keys = {i: (*ds.item_address(by_item[i]), int(by_item[i]["revision"])) for i in settling}
    # A name in a turn is cut at its turn map's offsets, so the maps are read first.
    maps = await turn_maps_many(org, list(keys.values()))
    names = _Names(
        org,
        {i: by_item[i] for i in caller_sets.read},
        {i: maps[k] for i, k in keys.items() if k in maps},
    )
    await names.read(set().union(*(ds.settling_people(s.claims, s.labels) for s in sets.values())))
    stored_settled = _settled(sets, stored_sets, names.within(stored_sets.read))
    caller_settled = _settled(sets, caller_sets, names.within(caller_sets.read))
    labelled = {
        i: ds.label_item(
            i,
            origin=str(by_item[i]["origin"]),
            set_id=str(by_item[i]["set_id"]),
            scope=i if by_item[i]["per_item"] else str(by_item[i]["item_namespace"]),
            turns=names.turns(i),
            text_chars=0,  # `match` and `figures` never read `turn_chars`
        )
        for i in stored_settled.scored | caller_settled.scored
    }
    stored_items = {i: labelled[i] for i in stored_settled.scored}
    caller_items = {
        i: labelled[i]
        for i in caller_settled.scored
        if not by_item[i]["per_item"] or ds.item_address(by_item[i]) in adding.admitted
    }
    added_items = {
        i for i in caller_items if by_item[i]["per_item"] or ds.item_address(by_item[i]) in carrying
    }

    def pinned(chosen: Iterable[str]) -> list[tuple[str, str, int]]:
        return [(*ds.item_address(by_item[i]), int(by_item[i]["revision"])) for i in chosen]

    async def half(
        settled: _Settled,
        items: Mapping[str, ds.Item],
        found: Sequence[ds.MinedDecision],
        added_ids: Collection[str] = frozenset(),
    ) -> _Scored:
        """The figures over `items` and the decisions of `found` as `settled` settles their
        gold, and how many of the items and decisions (by id, `added_ids`) the stored half
        leaves out enter them: an item with a gold decision recall counts, and a decision
        paired with one. A per-item item enters no lineage figure: alone in its set, it
        forms no pair."""
        counted = settled.recall_counted(items)
        mined = _per_set(found, items)
        m = ds.match(items, settled.joining, mined, unchecked=settled.unknown)
        await names.read(ds.recall_people(counted, mined, m))
        missed = set(m.missed)
        recalled = {g.ref for g in counted}
        # `_per_set` names a decision's part in a set `{id}#{set id}`.
        paired = {d.rpartition("#")[0] for d, ref in m.pairs if ref in recalled}
        whole = {i: item for i, item in items.items() if item.set_id in settled.complete}
        whole_gold = [
            g for g in settled.joining if str(by_item[g.item]["set_id"]) in settled.complete
        ]
        whole_mined = [d for d in mined if d.quotes[0][0] in whole]  # each quotes one set
        return _Scored(
            labelled=ds.figures(
                items, settled.joining, mined, m, person=settled.person, unchecked=settled.unknown
            ),
            lineage=ds.figures(
                whole,
                whole_gold,
                whole_mined,
                ds.match(whole, whole_gold, whole_mined, unchecked=settled.unknown),
                person=ds.nobody,
                unchecked=settled.unknown,
            ),
            recalled=[(str(by_item[g.item]["source_name"]), g.ref not in missed) for g in counted],
            added=len({g.item for g in counted if g.item in added_items})
            + len(paired & set(added_ids)),
        )

    found = await decision_sample.mined_on_items(
        org, namespace, pinned(stored_items.keys() | caller_items.keys())
    )
    stored_found = [d for d in found if not d.carries_label]
    stored_half = await half(
        stored_settled, stored_items, _placed(stored_found, by_item, stored_items, names)
    )
    # A per-item item whose copy could not be confirmed now has no head here: its document was
    # stored when the check read it, as the check refuses a removed copy before it can
    # withhold one, but neither whether it is at its pinned revision nor any name it holds is
    # read. Alone in its set, it settles as it would were every name its labels compare one
    # person's (`ds.anyone`), which takes every pair a read of the names could, and counts
    # unless that gold holds no decision recall counts.
    own_withheld = {
        i
        for i, r in by_item.items()
        if r["per_item"] and ds.item_address(r) in adding.unconfirmed and r["state"] != "drifted"
    }
    alike = _settled(
        {str(by_item[i]["set_id"]): sets[str(by_item[i]["set_id"])] for i in own_withheld},
        caller_sets,
        ds.anyone,
    )
    own_unchecked = {i for i in own_withheld if alike.recall_counted([i])}
    labelled_found = [d for d in found if d.carries_label]
    if stored_heads.keys() == caller_heads.keys() and not labelled_found:
        return stored_half, replace(stored_half, unchecked=len(own_unchecked))
    per_item = [i for i in caller_items if by_item[i]["per_item"]]
    mirrored = (
        await decision_sample.per_item_on_items(
            org, namespace, adding.mirror, pinned(per_item), adding.plan
        )
        if per_item
        else decision_sample.PerItemOn()
    )
    # A per-item decision left out unconfirmed might pair with the gold of an item it quotes,
    # so such an item's gold is read neither as found nor as missed; one the caller's read
    # of the namespace keeps too is the namespace's, and pairs there.
    unconfirmed_on = {
        (ns, uri)
        for d in decision_sample.not_held(found, mirrored.unconfirmed)
        for ns, uri, _, _ in d.quotes
    }
    quoted_unconfirmed = {i for i in per_item if ds.item_address(by_item[i]) in unconfirmed_on}
    kept = {i: item for i, item in caller_items.items() if i not in quoted_unconfirmed}
    added_found = [
        *_placed(labelled_found, by_item, kept, names),
        *_placed(decision_sample.not_held(found, mirrored.found), by_item, kept, names),
    ]
    caller_half = await half(
        caller_settled,
        kept,
        [*_placed(stored_found, by_item, kept, names), *added_found],
        {d.id for d in added_found},
    )
    quoted_counted = {i for i in quoted_unconfirmed if caller_settled.recall_counted([i])}
    return stored_half, replace(caller_half, unchecked=len(own_unchecked | quoted_counted))


def _placed(
    found: Sequence[decision_sample.MinedOn],
    rows: Mapping[str, Mapping[str, Any]],
    items: Mapping[str, ds.Item],
    names: _Names,
) -> list[ds.MinedDecision]:
    """The decisions of `found` with their quotes on `items` (of `rows`), each placed in
    its item's turns; a quote on another item, or one no turn holds, is left out, and so
    is a decision with none left."""
    at = {ds.item_address(rows[i]): i for i in items}
    out: list[ds.MinedDecision] = []
    for d in found:
        quotes = tuple(
            (i, span)
            for ns, uri, start, end in d.quotes
            if (i := at.get((ns, uri))) is not None
            and (span := ds.revision_span(names.maps.get(i), start, end)) is not None
        )
        if quotes:
            origin = items[quotes[0][0]].origin
            out.append(
                ds.MinedDecision(
                    f"{d.namespace}/{d.memory_key}",
                    origin,
                    quotes,
                    maker=d.maker,
                    owner=d.owner,
                    due=d.due,
                )
            )
    return out


def _per_set(
    mined: Sequence[ds.MinedDecision], items: Mapping[str, ds.Item]
) -> list[ds.MinedDecision]:
    """Each mined decision's quotes on the items of one set as a decision of its own, of
    the origin of the first item it quotes there: gold pairs items within a set only, so
    each set's part of a decision pairs with that set's gold, and a pair of items across
    sets is never judged."""
    out: list[ds.MinedDecision] = []
    for d in mined:
        by_set: dict[str, list[tuple[str, ds.Span]]] = defaultdict(list)
        for i, span in d.quotes:
            by_set[items[i].set_id].append((i, span))
        out += [
            replace(d, id=f"{d.id}#{s}", origin=items[q[0][0]].origin, quotes=tuple(q))
            for s, q in by_set.items()
        ]
    return out
