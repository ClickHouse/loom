"""Memory dedup + lineage handlers.

Read-side analytics + admin surfaces on top of the core memory plane.
Only `memory.dedup_resolve` mutates `loom.memory` (targeted tombstones via
repo helpers); kept separate from `memory/app/handlers.py` so that stays CRUD.

Wire ops:
  - memory.lineage       — promoted-memory provenance walk
  - memory.related       — entity-overlap recall
  - memory.dedup_list    — operator triage of status='duplicate' rows
  - memory.dedup_resolve — resolve a duplicate pair
  - memory.dedup_collapse — every pair of a namespace at once, no LLM,
                            nothing tombstoned
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from itertools import batched
from typing import Any, Literal

from server.core import label_scope, pg, request_work
from server.core.ch import op_named
from server.core.ch_params import fitting
from server.core.diagnostics import private_work
from server.core.hashing import sha256_value
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_graph import (
    MAX_DEDUP_CONFIRM_KEY,
    MemoryDedupCollapseInput,
    MemoryDedupCollapseOutput,
    MemoryDedupListInput,
    MemoryDedupListOutput,
    MemoryDedupResolveInput,
    MemoryDedupResolveOutput,
    MemoryLineageInput,
    MemoryLineageOutput,
    MemoryRelatedInput,
    MemoryRelatedOutput,
    _DedupCluster,
    _DedupCollapsePair,
    _DedupDuplicate,
    _LineageAuditEvent,
    _LineageCandidate,
    _LineageSupporter,
    _MemoryRelatedHit,
)
from server.memory.app import identity as identity_app
from server.memory.app import webhooks
from server.memory.app.decision_trust import apply_head_trust
from server.memory.app.learning_access import candidate_visible
from server.memory.app.read_receipts import note_selected, note_served_rows
from server.memory.domain import assistant_rules
from server.memory.domain.definitions import DEFINITION_DRAFT_KINDS
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.memory_types import is_definition
from server.memory.domain.promotion_source import parse_promotion_source
from server.memory.domain.provenance import copied_of
from server.memory.store import pg_memory, protection_gate
from server.memory.store.dedup import DuplicateRef
from server.memory.store.reads import WILDCARD_KEY_ORDER
from server.memory.store.rows import MemoryRow, identity_key
from server.observability import degradations


async def _lineage_from_memory_tags(input: MemoryLineageInput) -> MemoryLineageOutput:
    """Resolve provenance for a memory that lives in loom.memory only
    (no loom.shared row). Seeder candidates and curated-doc imports write
    a `candidate-id:<uuid>` or `source-kind:<kind>` tag we read back.
    """
    from server.core.ch import get_client

    ch = get_client()
    params: dict[str, Any] = {"org": input.org, "k": input.memory_key}
    in_label = await label_scope.where(
        params, org=input.org, targets=[input.namespace], table="loom.memory", requested=False
    )
    # As a key read with an open axis picks it; the name and identity make it total (target
    # and shadow can share an identity).
    row = await ch.query_one(
        f"""
        SELECT tags, created_at, user_id, agent, actor, source_trace, source_resource_id,
               source_class
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {in_label}
          AND memory_key = {{k:String}}
          AND tombstoned_at IS NULL
          AND (expires_at IS NULL OR expires_at > now())
        ORDER BY {WILDCARD_KEY_ORDER}, namespace, agent, user_id, session_id
        LIMIT 1
        """,
        params=params,
    )
    if row is None:
        return MemoryLineageOutput(found=False, memory_key=input.memory_key)

    tags = list(row.get("tags") or [])
    cand_id = ""
    source_kind = ""
    for t in tags:
        if t.startswith("candidate-id:"):
            cand_id = t[len("candidate-id:") :]
        elif t.startswith("source-kind:"):
            source_kind = t[len("source-kind:") :]

    candidate = None
    # Seeder and supporters rows: the approver is the row's user_id.
    promoted_by = str(row.get("user_id") or "")
    if cand_id:
        from server.memory.store import learnings as learnings_repo

        cand_row = await learnings_repo.find_candidate(
            input.org,
            input.namespace,
            cand_id,
        )
        if cand_row is not None:
            supporter_count = (
                int(cand_row.get("supporter_count") or 0)
                if cand_row.get("source_kind") in DEFINITION_DRAFT_KINDS
                else len(cand_row.get("supporters") or [])
            )
            if cand_row.get("source_kind") == assistant_rules.SOURCE_KIND:
                # Its support lives in loom.learnings_supporters: distinct users.
                stats = await learnings_repo.supporter_stats(input.org, input.namespace, [cand_id])
                supporter_count = int(stats[0]["users"]) if stats else 0
                # A bot's rule is written at user_id '-'; its approver is the row's actor.
                promoted_by = str(row.get("actor") or "") or promoted_by
            candidate = _LineageCandidate(
                candidate_id=cand_id,
                source_kind=cand_row.get("source_kind", "") or source_kind,
                supporter_count=supporter_count,
                rationale=cand_row.get("rationale", "") or "",
                decided_at=cand_row.get("decided_at") or row["created_at"],
                decided_by=cand_row.get("decided_by", "") or "",
                match_confidence="exact",
                seeded_from_thread_id=(cand_row.get("seeded_from_thread_id") or ""),
                seeded_from_msg_id=(cand_row.get("seeded_from_msg_id") or ""),
            )

    # The lineage is served either way; this picks whether it names the candidate.
    if candidate is not None and not await candidate_visible(
        input.org, input.namespace, candidate.source_kind, hides_answer=False
    ):
        candidate = None
    return MemoryLineageOutput(
        found=True,
        memory_key=input.memory_key,
        # No loom.shared promotion_event for memory-only rows.
        promotion_event="",
        promoted_by=promoted_by,
        promoted_at=row.get("created_at"),
        rationale=f"Imported via {source_kind}" if source_kind else "",
        source_trace=trace_body(row.get("source_trace")),
        source_resource_id=str(row.get("source_resource_id") or ""),
        source_class=copied_of(str(row.get("source_class") or "")),
        mechanism=(
            "review" if cand_id else ("import" if source_kind == "curated_doc" else "unknown")
        ),
        supporters=[],
        candidate=candidate,
        audit_chain=[],
    )


async def handle_memory_lineage(input: MemoryLineageInput) -> MemoryLineageOutput:
    """Assemble the provenance chain for a shared memory.

    Fans out the target shared row, its audit chain (the events of its
    promotion_event in the row's own organization and namespace), and a
    best-effort candidate match into one "how did this get here?" response.
    """
    from server.insights.app.audit import audit_rows_for_request
    from server.memory.store import learnings as learnings_repo
    from server.memory.store import shared as shared_repo
    from server.observability.otel import traced

    with traced(
        "memory.lineage.read",
        memory_key=input.memory_key,
        scope=input.scope,
    ):
        target = await shared_repo.fetch_shared(
            input.org,
            input.namespace,
            input.memory_key,
        )
        if target is None or target.get("tombstoned_at") is not None:
            # Memories promoted via memory.set live in loom.memory only;
            # resolve their lineage from the candidate-id tag instead.
            return await _lineage_from_memory_tags(input)

        promotion_event = str(target.get("promotion_event") or "")
        promoted_by = target.get("promoted_by") or ""
        promoted_at: Any = target.get("promoted_at")
        rationale = target.get("rationale") or ""

        # auto-promote worker writes 'auto'; learnings.review writes the
        # approver email.
        mechanism: Literal["auto", "review", "unknown"]
        if promoted_by == "auto":
            mechanism = "auto"
        elif promoted_by:
            mechanism = "review"
        else:
            mechanism = "unknown"

        # A promotion files its audit rows under the organization and namespace of the
        # shared row it writes, which are the pair the row was read under.
        audit_rows = (
            await audit_rows_for_request(input.org, input.namespace, promotion_event, limit=100)
            if promotion_event
            else []
        )

        # Candidate match: exact via promoted_from_candidate_id, else a
        # time-window fallback (match_confidence='inferred'). Auto-promote
        # rows skip both — the worker bypasses learnings_queue.
        candidate = None
        if mechanism == "review":
            cand_id_raw = target.get("promoted_from_candidate_id")
            cand_id = str(cand_id_raw) if cand_id_raw else ""
            if cand_id:
                cand_row = await learnings_repo.find_candidate(
                    input.org,
                    input.namespace,
                    cand_id,
                )
                if cand_row is not None:
                    candidate = _LineageCandidate(
                        candidate_id=cand_id,
                        source_kind=cand_row.get("source_kind", "") or "",
                        supporter_count=(
                            int(cand_row.get("supporter_count") or 0)
                            if cand_row.get("source_kind") in DEFINITION_DRAFT_KINDS
                            else len(cand_row.get("supporters") or [])
                        ),
                        rationale=cand_row.get("rationale", "") or "",
                        decided_at=cand_row.get("decided_at") or promoted_at,
                        decided_by=cand_row.get("decided_by", "") or "",
                        match_confidence="exact",
                        seeded_from_thread_id=(cand_row.get("seeded_from_thread_id") or ""),
                        seeded_from_msg_id=(cand_row.get("seeded_from_msg_id") or ""),
                    )
            elif promoted_at is not None and not is_definition(target):
                # A definition without an explicit candidate cannot use a key/time
                # match: it could name another draft of the same key.
                cand_row = await learnings_repo.find_candidate_for_promotion(
                    input.org,
                    input.namespace,
                    input.memory_key,
                    promoted_at,
                    input.candidate_match_window_s,
                )
                if cand_row is not None:
                    candidate = _LineageCandidate(
                        candidate_id=str(cand_row["candidate_id"]),
                        source_kind=cand_row.get("source_kind", "") or "",
                        supporter_count=int(cand_row.get("supporter_count") or 0),
                        rationale=cand_row.get("rationale", "") or "",
                        decided_at=cand_row["decided_at"],
                        decided_by=cand_row.get("decided_by", "") or "",
                        match_confidence="inferred",
                        seeded_from_thread_id=(cand_row.get("seeded_from_thread_id") or ""),
                        seeded_from_msg_id=(cand_row.get("seeded_from_msg_id") or ""),
                    )

    supporters: list[_LineageSupporter] = []
    for s in target.get("promoted_from") or []:
        parsed = parse_promotion_source(str(s))
        if parsed is not None:
            supporters.append(_LineageSupporter(**parsed))

    audit_chain = [
        _LineageAuditEvent(
            ts=r.ts,
            event_type=r.event_type,
            actor=r.actor,
            request_id=r.request_id,
        )
        for r in audit_rows
    ]

    # The lineage is served either way; this picks whether it names the candidate.
    if candidate is not None and not await candidate_visible(
        input.org, input.namespace, candidate.source_kind, hides_answer=False
    ):
        candidate = None
    return MemoryLineageOutput(
        found=True,
        memory_key=input.memory_key,
        promotion_event=promotion_event,
        promoted_by=promoted_by,
        promoted_at=promoted_at,
        rationale=rationale,
        mechanism=mechanism,
        supporters=supporters,
        candidate=candidate,
        audit_chain=audit_chain,
    )


async def duplicate_rings(
    org: str, label: label_scope.LabelScope, *, limit: int | None = None, ch: Any = None
) -> list[str]:
    """The memory_ids of the live duplicates `label` admits whose chain of canonicals comes
    back to them (a names b, b names a), ring after ring. Updates that exchange texts at
    once leave one, each judged against the text the other is replacing, and so does a
    rollback of one key of a move and its way back. No row of a ring is served and none is
    gone, so a test of each row's canonical alone does not find it. `limit` stops before the
    ring that would pass it, the first one excepted: once a part of a ring is served, the
    rest is no ring and stays hidden behind another fact."""
    import server.memory.store as memory_repo

    canonical_of = await memory_repo.chained_duplicates(org, label, ch=ch)
    rings: list[str] = []
    walked: set[str] = set()
    for start in canonical_of:
        path: list[str] = []
        at = start
        while at in canonical_of and at not in walked:
            walked.add(at)
            path.append(at)
            at = canonical_of[at]
        if at in path:
            ring = path[path.index(at) :]  # what comes before it leads into the ring
            if limit is not None and rings and len(rings) + len(ring) > limit:
                break
            rings += ring
    return rings


async def _live_counts(org: str, namespace: str, ids: set[str]) -> Counter[str]:
    """Count all readable keys holding each ID, including those outside this page.

    A restore under another writer can preserve both the ID and the memory key.
    The lookup by ID returns only one of those rows.
    """
    import server.memory.store as memory_repo
    from server.core.ch import decision_reads, sequential_reads

    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    counts: Counter[str] = Counter()
    with sequential_reads(), decision_reads():
        for batch in batched(sorted(ids), memory_repo.LIVE_HEADS_IDS_MAX):
            heads = await memory_repo.live_heads(org, batch, [namespace], strong=True, label=label)
            for head in heads:
                # Zero names a readable tombstone. An absent ID must stay unnamed.
                counts[head.memory_id] += int(head.tombstoned_at is None)
    return counts


def _pair_revision(original: DuplicateRef | MemoryRow, copy: DuplicateRef | MemoryRow) -> str:
    # A restore can preserve an ID and version under another identity.
    return sha256_value(
        [
            (
                row.memory_id,
                row.version,
                row.identity if isinstance(row, DuplicateRef) else identity_key(row),
            )
            for row in (original, copy)
        ]
    )


async def handle_memory_dedup_list(input: MemoryDedupListInput) -> MemoryDedupListOutput:
    """List status='duplicate' clusters under a namespace.

    Read the canonical keys and writers together for the page. A canonical the
    caller's label scope leaves out is not named, not even by its id, as a conflict's
    hidden peer is not; its duplicates, which the caller reads, are listed. The listing
    holds the request's store figures back by its scope
    (`dedup.find_duplicate_clusters`); under Postgres the wait before it reads the
    deliveries owed under each name the scope reads, a shadow's rows of each label set
    among them, so it holds them back first (`request_work.withhold_store_parts_under`).
    """
    import server.memory.store as memory_repo
    from server.core.ch import decision_reads, sequential_reads
    from server.memory.app.search import pg_validation

    scope = await label_scope.scope(input.org, [input.namespace])
    current = True
    if pg.enabled():
        await request_work.withhold_store_parts_under(input.org, scope)
        names = label_scope.read_names(scope)
        # Of a name whose rows the scope may leave out, the revisions it admits alone. The
        # shadow is listed so that another writer's duplicate there holds the list too: a
        # shadow a read does not list waits for the caller's own revisions alone.
        if await pg_validation.admit_review_rows(input.org, names, check_markers=True, scope=scope):
            # A later rewrite can arrive during the wait. Keep the rows readable,
            # but withhold bulk cleanup until the newer write is confirmed.
            current = not await pg_validation.unsettled(
                input.org, names, pg_memory.MEMORY_ROW, parked="history", scope=scope
            )
    # The preview can feed a delete. A lagging replica can return an older version as a hit.
    with sequential_reads(), decision_reads():
        rows = await memory_repo.find_duplicate_clusters(
            input.org,
            input.namespace,
            limit=input.limit,
        )
        originals = {r.canonical_id for r in rows if r.canonical_id}
        counts = await _live_counts(
            input.org, input.namespace, originals | {d.memory_id for row in rows for d in row.dups}
        )
        named = originals.intersection(counts)
        refs = await memory_repo.canonical_refs(input.org, input.namespace, sorted(named))
    # Replacing the original would orphan any copies the label filter hid.
    whole = not scope.narrows
    clusters: list[_DedupCluster] = []
    for row in rows:
        canonical_id = row.canonical_id if row.canonical_id in named else ""
        canon = refs.get(canonical_id)
        members = Counter(d.memory_id for d in row.dups)
        if canonical_id:
            members[canonical_id] += 1
        ambiguous = sorted(mid for mid in members if members[mid] > 1 or counts[mid] > 1)
        complete = not ambiguous and all(counts[mid] == 1 for mid in members)
        duplicates = [
            _DedupDuplicate(
                memory_id=d.memory_id,
                memory_key=d.memory_key,
                agent=d.agent,
                created_at=d.created_at,
                pair_revision=(_pair_revision(canon, d) if complete and canon else ""),
            )
            for d in row.dups
        ]
        revision = ""
        if (
            current
            and whole
            and complete
            and canon
            and 1 <= len(canon.memory_key) <= MAX_DEDUP_CONFIRM_KEY
            and not canon.held
            and not row.held
            and row.dup_count == len(duplicates)
        ):
            # The list has no fixed order and a rewrite preserves the memory's id.
            revision = sha256_value(sorted(d.pair_revision for d in duplicates))
        clusters.append(
            _DedupCluster(
                canonical_id=canonical_id,
                canonical_key=canon.memory_key if canon else "",
                canonical_agent=canon.agent if canon else "",
                canonical_created_at=canon.created_at if canon else None,
                ambiguous_ids=ambiguous,
                bulk_revision=revision,
                dup_count=row.dup_count,
                duplicates=duplicates,
            )
        )

    return MemoryDedupListOutput(clusters=clusters)


def _pair_not_found() -> Exception:
    from fastapi import HTTPException

    return HTTPException(
        status_code=404,
        detail={
            "code": "DEDUP_PAIR_NOT_FOUND",
            "message": (
                "No live row in this namespace is `duplicate_id` marked as a "
                "duplicate of `canonical_id`. Take both ids from memory.dedup_list."
            ),
        },
    )


async def _checked_pair(
    input: MemoryDedupResolveInput, label: label_scope.LabelScope
) -> tuple[MemoryRow, MemoryRow]:
    """Verify two distinct, unambiguous heads under the scope of this review."""
    from fastapi import HTTPException

    import server.memory.store as memory_repo

    ids: dict[str, str] = {}  # each id given -> its dashed form
    for given in (input.duplicate_id, input.canonical_id):
        # The dashed form: ClickHouse refuses the braced and urn: forms Python reads.
        with suppress(ValueError):  # not a UUID: no such row
            ids[given] = str(uuid.UUID(given))
    wanted = sorted(set(ids.values()))
    served, repeated = await memory_repo.served_heads_by_ids(
        input.org, input.namespace, wanted, label, strong=True
    )
    dup_row = served.get(ids.get(input.duplicate_id, ""))
    canon_row = served.get(ids.get(input.canonical_id, ""))
    if dup_row is None or canon_row is None:
        raise _pair_not_found()
    if dup_row.memory_id == canon_row.memory_id or repeated:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DEDUP_AMBIGUOUS_ID",
                "message": (
                    "These IDs do not identify one original and one copy. "
                    "Check the writer, user and session in Memories before deciding."
                ),
            },
        )
    if dup_row.status != "duplicate" or dup_row.duplicate_of != canon_row.memory_id:
        raise _pair_not_found()
    if input.if_match_pair and input.if_match_pair != _pair_revision(canon_row, dup_row):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DEDUP_PAIR_CHANGED",
                "message": "The original or copy changed. Reload and compare again.",
            },
        )
    if input.confirm_canonical_key != canon_row.memory_key:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "CONFIRM_CANONICAL_KEY_MISMATCH",
                "message": (
                    "`confirm_canonical_key` must equal the canonical row's key. "
                    "Mid-weight defense against destructive UI-dropdown "
                    "accidents."
                ),
            },
        )
    return canon_row, dup_row


async def handle_memory_dedup_resolve(input: MemoryDedupResolveInput) -> MemoryDedupResolveOutput:
    """Resolve one duplicate pair, addressed by the two memory ids.

    Three decisions dispatch to:
      keep_canonical → tombstone the duplicate row
      keep_duplicate → clear the duplicate's tag, then tombstone the canonical
      keep_both      → clear duplicate's tag only (both stay live)

    A key alone does not name a row: several identities can hold the same
    key, so the pair is the duplicate id plus the canonical id it points at.
    `confirm_canonical_key` must equal the canonical row's key.

    The rows are those `memory.dedup_list` lists: of the namespace or its derived shadow,
    which holds a labelled row, under the request's label condition less the versions an
    open publication request lets in. Each is read and written under the name it is
    stored in, and its head is judged by that condition again at each write: a row the
    caller may not read answers as a missing one, and adds no statement to the call.
    """
    import server.memory.store as memory_repo
    from server.memory.domain import lock as _lock

    label = label_scope.without_requested(await label_scope.scope(input.org, [input.namespace]))

    def _hidden(head: MemoryRow) -> bool:
        return not label_scope.admits(head, label, table="loom.memory")

    canon_row, dup_row = await _checked_pair(input, label)

    canonical_tombstoned = False
    duplicate_tombstoned = False

    async def _tombstone(
        row: MemoryRow, *, still: Callable[[MemoryRow], bool] | None = None
    ) -> bool:
        """Tombstone `row`'s head, read current where it is stored, unless the caller may
        no longer read it or `still(head)` no longer holds. A locked side of the pair,
        locked since the pair was read included, is refused."""

        def _leave(head: MemoryRow) -> bool:
            if _hidden(head) or identity_key(head) != identity_key(row):
                return True
            if input.if_match_pair and head.version != row.version:
                return True
            if still is not None and not still(head):
                return True
            _lock.assert_unlocked(head, "delete", op="memory.dedup_resolve")
            return False

        tombstoned = await memory_repo.tombstone_by_id(
            input.org, row.memory_id, namespace=row.namespace, skip=_leave
        )
        await webhooks.announce([("memory.tombstoned", change) for change in tombstoned])
        return bool(tombstoned)

    def _this_pair(head: MemoryRow) -> bool:
        return head.status == "duplicate" and head.duplicate_of == canon_row.memory_id

    def _same_text(head: MemoryRow) -> bool:
        return head.content_sha256 == canon_row.content_sha256

    async def _clear_flag() -> None:
        def _changed(head: MemoryRow) -> bool:
            return (
                _hidden(head)
                or identity_key(head) != identity_key(dup_row)
                or head.version != dup_row.version
            )

        if not await memory_repo.clear_duplicate_tag(
            input.org,
            dup_row.memory_id,
            namespace=dup_row.namespace,
            duplicate_of=canon_row.memory_id,
            skip=_changed,
        ):
            raise _pair_not_found()  # resolved, deleted or flagged anew since it was read

    if input.decision == "keep_canonical":
        if not await _tombstone(dup_row, still=_this_pair):
            raise _pair_not_found()  # resolved, deleted or flagged anew since it was read
        duplicate_tombstoned = True
    elif input.decision == "keep_duplicate":
        # The canonical's lock and protection, then the duplicate's flag: a failure before the
        # canonical's delete (a lock taken on it since this check, 423) leaves both live
        # and the pair out of the queue, never a duplicate pointing at a deleted canonical.
        _lock.assert_unlocked(canon_row, "delete", op="memory.dedup_resolve")
        await protection_gate.refuse_early([canon_row], "delete")
        await _clear_flag()
        # False for a canonical deleted or rewritten since, and for one that kept changing:
        # with the flag cleared, the request sent again would find no pair.
        with suppress(pg_memory.AdmissionContendedError):
            canonical_tombstoned = await _tombstone(canon_row, still=_same_text)
    elif input.decision == "keep_both":
        await _clear_flag()

    return MemoryDedupResolveOutput(
        canonical_key=canon_row.memory_key,
        duplicate_key=dup_row.memory_key,
        decision=input.decision,
        canonical_tombstoned=canonical_tombstoned,
        duplicate_tombstoned=duplicate_tombstoned,
        ignored_args=[
            name for name in ("canonical_key", "duplicate_key") if name in input.model_fields_set
        ],
    )


async def handle_memory_related(input: MemoryRelatedInput) -> MemoryRelatedOutput:
    """Return memories that share entities with the source memory.

    Indirect-connection recall via `arrayIntersect` over the `entities`
    column on `loom.memory`, rather than a real graph store.

    Requires the entity_extractor worker enabled
    (`LOOM_ENTITY_EXTRACT_ENABLED=true`). When the source row has
    `entities = []` (extractor off or hasn't processed it yet) we
    return `results=[]` with `reason="source_has_no_entities"` so
    the caller can distinguish "no matches" from "extractor disabled".
    """
    import server.memory.store as memory_repo
    from server.observability.otel import traced

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    scope = request_scope()
    resolved: list[identity_app.EntityIdentity] = []

    async def groups(source: list[str]) -> list[list[str]]:
        # each source entity's cluster, counted once; a hidden one shares nothing
        ident = await identity_app.resolve(input.org, input.namespace, source, op="memory.related")
        resolved.append(ident)
        by_display: dict[str, dict[str, None]] = {}
        for name in source:
            by_display.setdefault(ident.display(name), {}).update(
                dict.fromkeys(ident.matching(name))
            )
        names = list(dict.fromkeys(n for g in by_display.values() for n in g))
        kept = set(fitting(names))
        identity_app.note_capped("memory.related", ident, source)
        if len(kept) < len(names):
            degradations.partial("memory.related", "identity_capped")
        return [held for g in by_display.values() if (held := [n for n in g if n in kept])]

    with traced("ch.query.memory.related", memory_key=input.memory_key):
        source_entities, rows, source = await memory_repo.find_related_by_entities(
            identity,
            input.memory_key,
            top_k=input.top_k,
            min_overlap=input.min_overlap,
            groups=groups,
            scope=scope,
        )

    if not source_entities:
        # Distinguish "row missing" from "row exists but no entities"; an expired source
        # is missing, as the source read has it.
        src = await memory_repo.get_by_key(
            identity, input.memory_key, fresh=True, scope=scope, include_expired=False
        )
        if src is None:
            return MemoryRelatedOutput(results=[], source_entities=[], reason="source_not_found")
        # The reason says the row exists: the run's record takes it with its label.
        note_served_rows([src])
        return MemoryRelatedOutput(results=[], source_entities=[], reason="source_has_no_entities")

    # The answer serves the source's entities and each match's excerpt: each row goes to
    # the run's record under the namespace it is stored in, a derived shadow's with its
    # label set. A related row's receipt takes the version read here, with no hash: the
    # statement selects none.
    note_served_rows([source])
    note_selected(input.namespace, rows)
    source_class = copied_of(str(source.get("source_class") or ""))
    hits: list[_MemoryRelatedHit] = []
    for r in rows:
        hit = _MemoryRelatedHit(
            memory_key=r["memory_key"],
            memory_type=r["memory_type"],
            content_excerpt=r["content_excerpt"],
            overlap_count=int(r["overlap_count"]),
            shared_entities=list(r["shared_entities"]),
            source_class=copied_of(str(r.get("source_class") or "")),
        )
        hit._row_namespace = str(r["namespace"])
        hits.append(hit)
    # A decision's head is read under the request's label condition (`guidance_heads`): a
    # version written since under a set the request lacks lends it no trust field.
    await apply_head_trust(input.org, list(zip(hits, rows, strict=True)))
    matched = {n for h in hits for n in h.shared_entities}
    block = resolved[0].block(scope=scope, matched=matched) if resolved else []
    return MemoryRelatedOutput(
        results=hits,
        source_entities=source_entities,
        source_class=source_class,
        reason="",
        identity=block or None,
    )


def _label_columns(row: object) -> dict[str, Any]:
    """`row`'s label set and removals, the columns a search document copies from its row."""
    return label_scope.carried(row, label_scope.DEPENDENT_COLUMNS)


async def handle_memory_dedup_collapse(
    input: MemoryDedupCollapseInput,
) -> MemoryDedupCollapseOutput:
    """Collapse every duplicate pair of a namespace onto its canonical without an LLM,
    keeping every key and tombstoning nothing.

    A `status='duplicate'` row already defers to `duplicate_of` in `loom.memory`: the read
    path hides it there and serves the canonical. What this pass repairs is the search leg's
    MIRROR: older `memory_embeddings` rows can carry
    `active` for a row that is a duplicate in `loom.memory`, so the dense leg
    admits them into the pool and the truth read has to drop them after the
    vector sort. Re-emitting those mirror rows with `status='duplicate'` (a
    versioned insert, the `supersede_duplicates` pattern) lets the leg's own
    predicate skip them before the sort. `dry_run` (the default) reports the
    pairs, the orphans (canonical not active: gone, conflicted or itself a duplicate)
    and the stale mirror rows without writing. WRITER-callable: it changes no value,
    key or lifecycle state.
    """
    import server.memory.store as memory_repo

    version = memory_repo.next_version()  # before the scan: the restamp is a retire
    pairs = await memory_repo.find_duplicate_pairs(
        input.org, input.namespace, key_prefix=input.prefix or "", limit=input.limit
    )
    canon_rows = await memory_repo.canonical_rows_by_ids(
        input.org,
        [input.namespace],
        [p.duplicate_of for p in pairs],
        # The pairs are the whole namespace's; the canonicals must be too.
        scope=WHOLE_NAMESPACE,
    )
    canonical_key = {r.canonical_id: r.memory_key for r in canon_rows}
    live = [p for p in pairs if p.duplicate_of in canonical_key]
    # A row's mirror rows are stored under its own name, and a kept version in the derived
    # shadow shares the identity of the target's row: each pair's are read under its name.
    # A document copies the label columns of the version it was built from, and labels
    # decide who reads it: one of another version (another model's, of an earlier text) can
    # carry a set the request does not read, so only those that carry the label columns of
    # the row read are restamped. A relabel in place whose vector re-emit failed
    # (`labels.relabel_in_place`) leaves the row's documents under the old label, and they
    # are left too; `loom reconcile-status --apply` on the row's name mirrors its status
    # onto them. The reads take every live document at the keys, those of a hidden version
    # included, so they run as private work: what they read counts in no `Server-Timing`.
    stale: list[dict[str, Any]] = []
    for ns in sorted({p.namespace for p in live}):
        here = [p for p in live if p.namespace == ns]
        read = {(p.agent, p.user_id, p.session_id, p.memory_key): _label_columns(p) for p in here}
        with private_work(logs_after=True), op_named():
            mirror = await memory_repo.embedding_mirror_for_keys(
                input.org, ns, [p.memory_key for p in here]
            )
        for r in mirror:
            ident = (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"]))
            if read.get(ident) == _label_columns(r) and str(r.get("status") or "") != "duplicate":
                stale.append(r)
    restamped = 0
    if not input.dry_run and stale:
        restamped = await memory_repo.restamp_embedding_rows(
            stale, status="duplicate", version=version
        )
    sample = [
        _DedupCollapsePair(
            duplicate_key=p.memory_key,
            canonical_key=canonical_key[p.duplicate_of],
        )
        for p in live[: input.sample]
    ]
    return MemoryDedupCollapseOutput(
        namespace=input.namespace,
        prefix=input.prefix or "",
        dry_run=bool(input.dry_run),
        pairs=len(pairs),
        canonical_live=len(live),
        orphans=len(pairs) - len(live),
        mirror_stale=len(stale),
        restamped=restamped,
        truncated=len(pairs) >= int(input.limit),
        sample=sample,
    )
