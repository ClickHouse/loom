"""memory.stack: the layered, token-budgeted recall bundle (profile, pinned,
most used and newest, procedures, knowledge) one call assembles."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Collection
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

import server.memory.store as memory_repo
from server.auth.fail_closed import private_answer
from server.core import label_scope, request_work, scan_slots, usage_counters
from server.core.ch import get_client
from server.core.ifc import copied_class
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import scope_and
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.app.source_search_proofs import SearchProofs
from server.memory.api.models_kinds import kind_state
from server.memory.api.models_lifecycle import MemoryStackInput, MemoryStackOutput, _StackEntry
from server.memory.api.models_upstream import UpstreamFlag
from server.memory.app.code_link_reads import (
    guidance_code_states,
    ident_of,
    stale_memories,
    withheld_depth,
    withholding_namespaces,
)
from server.memory.app.decision_trust import (
    GUIDANCE_WIRE,
    ROW_PEOPLE_WIRE,
    TrustFields,
    apply_trust,
    facts_of,
    trust_by_row,
)
from server.memory.app.event_ref_reads import guidance_event_flags
from server.memory.app.for_file import current_file_rows
from server.memory.app.read_receipts import document_item, note_document, note_selected
from server.memory.app.search import dispute_mark
from server.memory.app.serve_line import current_serve_line, line_scope_label
from server.memory.app.stack_knowledge import StackKnowledge
from server.memory.app.upstream import row_flags
from server.memory.app.use_guidance import guidance_source_states, procedure_status_for_row
from server.memory.domain import (
    fact_scope,
    memory_stage,
    memory_types,
    record_kinds,
    served_label,
    usage_score,
)
from server.memory.domain.event_refs import EventFlag
from server.memory.domain.excerpt import readable_json
from server.memory.domain.provenance import fenced_class
from server.memory.domain.request_repo import current_request_repos
from server.memory.domain.transcript_rows import TRANSCRIPT_ROW_SQL
from server.memory.domain.use_guidance import (
    UseGuidance,
    document_guidance,
    guidance_for_row,
)
from server.memory.store.sql import FILE_LISTING_VISIBLE, INDEX_SET_CAP
from server.observability import degradations

log = logging.getLogger(__name__)


def recent_recall_admits_medium(seed_query: str) -> bool:
    """memory.stack's recent_recall section carries `medium` (contact-detail or IBAN) rows
    only when the query that seeded the stack asks for a contact detail or a bank account.
    An empty seed query (a startup/bootstrap pack) never does."""
    from server.memory.domain.sensitivity import contact_intent

    return bool(seed_query) and contact_intent(seed_query)


def _value_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return json.dumps(v, default=str)


def _served_value(v: Any) -> str:
    """A stored value as a stack entry prints it (`_value_str`), its non-ASCII characters as
    themselves (`readable_json`), without the hedge an idea was stored with while nobody had
    decided it (`memory_stage.decided_value`)."""
    return served_label.served_json(readable_json(_value_str(v)), memory_stage.decided_value)


def _est_tokens(s: str) -> int:
    return max(1, len(s) // 4)


async def recall_guidance_for_rows(
    org: str, rows: list[dict[str, Any]], *, procedure_statuses: list[str] | None = None
) -> list[UseGuidance]:
    """Project guidance from the authorized revisions whose bodies supply recall. Reads
    no event, no upstream note and no trust field: for procedures, which are never out of
    date by one and are no decisions."""
    read = await _recall_guidance(
        org, rows, procedure_statuses, _none(rows), _none(rows), _none(rows)
    )
    return read.guidance


class RecallGuidance(NamedTuple):
    """Each listed row's use guidance, event flag, upstream change and trust fields (None
    for a row that is no decision), aligned with the rows."""

    guidance: list[UseGuidance]
    flags: list[EventFlag | None]
    upstream: list[UpstreamFlag | None]
    trust: list[TrustFields | None]


async def recall_guidance_with_events(
    org: str, rows: list[dict[str, Any]], *, namespace: str = ""
) -> RecallGuidance:
    """`recall_guidance_for_rows`, the event flag of each row that is out of date
    (`guidance_event_flags`), the newest change of each row a memory it rests on changed
    (`upstream.row_flags`), and each decision's trust fields, read beside them by the
    stored row (`trust_by_row`), which its guidance is decided with and its listed line
    serves with its people fields. `namespace` is the one a listing addresses: a
    definition saved for the whole of it reads its dispute too."""
    return await _recall_guidance(
        org,
        rows,
        None,
        guidance_event_flags(org, rows),
        row_flags(org, rows, op="memory.stack"),
        trust_by_row(org, rows, want=GUIDANCE_WIRE | ROW_PEOPLE_WIRE),
        namespace,
    )


async def _none(rows: list[dict[str, Any]]) -> list[Any]:
    """The event flags, upstream notes or trust fields of a read that asks for none."""
    return [None] * len(rows)


async def _recall_guidance(
    org: str,
    rows: list[dict[str, Any]],
    procedure_statuses: list[str] | None,
    event_read: Awaitable[list[EventFlag | None]],
    upstream_read: Awaitable[list[tuple[str, UpstreamFlag | None]] | list[None]],
    trust_read: Awaitable[list[TrustFields | None]],
    namespace: str = "",
) -> RecallGuidance:
    """`namespace`: the one the listing addresses, whose definitions saved for the whole
    of it read their dispute beside the other reads (`dispute_mark.row_marks`); with
    none, a definition reads `unknown`."""
    code_states, source_states, flags, upstream, trusted, marks = await asyncio.gather(
        guidance_code_states(org, rows),
        guidance_source_states(org, rows),
        event_read,
        upstream_read,
        trust_read,
        dispute_mark.row_marks(org, namespace, rows),
    )
    statuses = (
        procedure_statuses
        if procedure_statuses is not None
        else [procedure_status_for_row(row) for row in rows]
    )
    notes = [u or ("not_applicable", None) for u in upstream]
    guidance = [
        dispute_mark.marked(
            guidance_for_row(
                row,
                code_state=code,
                source_state=source,
                procedure_status=status,
                event_state="closed" if flag else "not_applicable",
                upstream_state=note[0],
                pursuit=record_kinds.state_value(
                    str(row.get("memory_type") or ""), row.get("tags") or ()
                ),
                discussion=facts_of(t),
            ),
            mark,
        )
        for row, code, source, status, flag, note, t, mark in zip(
            rows, code_states, source_states, statuses, flags, notes, trusted, marks, strict=True
        )
    ]
    return RecallGuidance(guidance, flags, [note[1] for note in notes], trusted)


@dataclass
class _StackFill:
    """The bundle as it fills: entries, tokens used against the budget, whether a
    section was cut, and how many selected rows the head filter dropped or stale code
    withheld."""

    budget: int
    entries: list[_StackEntry] = field(default_factory=list)
    used: int = 0
    truncated: bool = False
    stale_dropped: int = 0
    section_counts: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(
            ("profile", "pinned", "recent_recall", "procedure", "knowledge"), 0
        )
    )
    # Each pinned and recent row's entry with its row, for a decision's trust fields; the
    # procedures read after them add none.
    rows: list[tuple[_StackEntry, dict[str, Any]]] = field(default_factory=list)

    def fits(self, cost: int) -> bool:
        """Whether `cost` more tokens fit; a miss marks the bundle truncated."""
        if self.used + cost > self.budget:
            self.truncated = True
            return False
        return True

    def add(self, entry: _StackEntry, row: dict[str, Any] | None = None) -> None:
        self.entries.append(entry)
        self.used += entry.tokens
        self.section_counts[entry.section] += 1
        if row is not None:
            self.rows.append((entry, row))


async def _stack_profile(input: MemoryStackInput, fill: _StackFill) -> None:
    """Section 1: profile via profile.render. Delegate so the fragment matches
    the SPA (handles agent fan-out, char_limit ordering, formatting)."""
    try:
        from server.memory.api.models_profile import ProfileRenderInput
        from server.memory.app.profile import handle_profile_render

        prof_input = ProfileRenderInput(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
            format="markdown",
            scope="namespace",
        )
        prof_out = await handle_profile_render(prof_input)
        rendered = prof_out.rendered.strip()
        if rendered:
            cost = _est_tokens(rendered)
            if fill.fits(cost):
                fill.add(
                    _StackEntry(
                        section="profile",
                        memory_key="profile.render",
                        memory_type="profile",
                        value=rendered,
                        tokens=cost,
                    )
                )
                fill.section_counts["profile"] = prof_out.section_count
    except Exception as e:  # noqa: BLE001 — a failed profile section must not fail the stack
        degradations.partial("memory.stack", "profile_dropped", e)
        log.warning("memory.stack: profile.render fan-out failed: %s", e)


async def _raise_to_usage_totals(
    ch: Any, input: MemoryStackInput, rows: list[dict[str, Any]]
) -> None:
    """Raise the counters of the rows a section serves to their own usage totals."""
    totals = await memory_repo.usage_totals_of_rows(
        input.org, [(str(r["namespace"]), str(r["memory_id"])) for r in rows], ch=ch
    )
    for r in rows:
        r.update(usage_counters.raised(r, totals.get((str(r["namespace"]), str(r["memory_id"])))))


async def _stack_pinned(ch: Any, input: MemoryStackInput, fill: _StackFill) -> None:
    """Section 2: pinned memories. The scan reads by the namespace names and applies the
    label condition after the merge, so it holds the request's store figures back by the
    scope and the org (`request_work.scope_and_withhold`), whether or not the
    profile render before it held them."""
    params: dict[str, Any] = {
        "org": input.org,
        "agent": input.agent,
        "uid": input.user_id or "-",
        "sid": input.session_id or "-",
        "lim": int(input.pinned_limit),
        "repo_tags": list(current_request_repos()),
        **fact_scope.in_line_params(await current_serve_line(input.org, input.namespace)),
    }
    scope = scope_and(request_scope(), params)
    label = await request_work.scope_and_withhold(input.org, [input.namespace])
    label_where = label_scope.namespaces_sql(label, params, table="loom.memory")
    names = label_scope.key_sql(label, params, table="loom.memory")
    # Each row carries every column its trust fields fold (`pinned` among them), so the
    # trust read reads no head beside it, which would leave out a requested version.
    pinned_rows = await ch.query_all(
        f"""
        SELECT memory_key, memory_type, value, recall_count, last_recalled_at, actor,
               status, pinned, source_class, requires_review, verified_by, verified_sha256,
               verified_at, confirmed_at, content_sha256, source_resource_id, source_trace,
               conflict_with, memory_id, namespace, tags, files, user_id, agent, session_id,
               version, redacted_at, label_set_id, reach_removed
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {label_where}
          AND agent = {{agent:String}}
          AND user_id = {{uid:String}}
          AND session_id = {{sid:String}}
          AND pinned = 1
          -- FINAL collapses only this identity's keys holding a pinned version, found
          -- without FINAL (whose exact mode widens the pinned index to every key range a
          -- kept granule overlaps), so by the namespace names alone; every head served
          -- below is one of them.
          AND (agent, user_id, session_id, memory_key) IN (
              SELECT agent, user_id, session_id, memory_key
              FROM loom.memory
              WHERE org = {{org:String}} AND {names}
                AND agent = {{agent:String}} AND user_id = {{uid:String}}
                AND session_id = {{sid:String}} AND pinned = 1
          )
          AND ({FILE_LISTING_VISIBLE})
          AND status IN ('active', 'conflicted')
          -- a pin keeps a row in the stack, but a refuted or set-aside one is no current
          -- context: it stays findable by search
          AND NOT {record_kinds.NOT_CURRENT_SQL}
          AND {fact_scope.in_line_sql()}
          AND {fact_scope.SAME_REPOSITORY_SQL}
          {scope}
        ORDER BY version DESC
        LIMIT {{lim:UInt32}}
        {INDEX_SET_CAP}
        """,
        params=params,
    )
    # Neither the WHERE nor the ORDER BY reads the counters: raise only the rows served.
    await _raise_to_usage_totals(ch, input, pinned_rows)
    pinned_rows, dropped = await current_file_rows(input.org, pinned_rows, requested=True)
    fill.stale_dropped += dropped
    note_selected(input.namespace, pinned_rows)  # past the head filter: the rows served
    guidance, flags, upstream, trust = await recall_guidance_with_events(input.org, pinned_rows)
    listed = zip(pinned_rows, guidance, flags, upstream, trust, strict=True)
    for r, use_guidance, flag, changed, t in listed:
        # A pin decides an undecided row: its idea prints the option alone.
        val = _served_value(r.get("value"))
        cost = _est_tokens(val)
        if not fill.fits(cost):
            break
        memory_type = str(r.get("memory_type") or "")
        entry = _StackEntry(
            section="pinned",
            memory_key=r["memory_key"],
            memory_type=memory_type,
            value=val,
            tokens=cost,
            pinned=True,
            recall_count=int(r.get("recall_count") or 0),
            last_recalled_at=r.get("last_recalled_at"),
            actor=str(r.get("actor") or ""),
            use_guidance=use_guidance,
            event=flag,
            kind_state=kind_state(memory_type, r.get("tags") or ()),
            source_class=copied_class(fenced_class(str(r.get("source_class") or ""))),
        )
        entry._scope_label = line_scope_label(r.get("tags") or ())
        entry._memory_id = str(r["memory_id"])
        entry._upstream_change = changed
        apply_trust(entry, t)
        fill.add(entry, r)


async def _stack_recent(ch: Any, input: MemoryStackInput, fill: _StackFill) -> str:
    """Section 3, `recent_recall` on the wire: the most used memories, then the newest
    (excludes pinned, already returned, and undecided, refuted or set-aside rows, which are
    standing context in no mode, and another repository's). Returns the first excerpt it
    serves, the knowledge section's fallback query. It holds the request's store figures
    back as the pinned section does."""
    pinned_keys = {e.memory_key for e in fill.entries if e.section == "pinned"}
    # The section is query-independent: it puts the same rows into every pack. A `medium`
    # row (a contact detail) is collateral here, not context: unfiltered, a plain
    # question's stack carries a neighbour's contact detail. Admit `medium` only when this
    # pack's own query asks how to reach someone; `high` never rides the stack.
    medium_ok = recent_recall_admits_medium(str(getattr(input, "seed_query", "") or ""))
    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "agent": input.agent,
        "uid": input.user_id or "-",
        "sid": input.session_id or "-",
        "lim": int(input.recent_limit),
        "medium_ok": 1 if medium_ok else 0,
        "unsearched": memory_types.excluded_from_unfiltered_search(),
        "repo_tags": list(current_request_repos()),
        **fact_scope.in_line_params(await current_serve_line(input.org, input.namespace)),
    }
    withholding: Collection[str] = ()
    if input._exclude_stale is not None:
        # A pinned row is held, so the section before this one withholds none.
        withholding = await withholding_namespaces(
            input.org, [input.namespace], exclude_stale=input._exclude_stale, op="context.pack"
        )
        params["lim"] = withheld_depth(params["lim"], withholding)
    scope = scope_and(request_scope(), params)
    label = await request_work.scope_and_withhold(input.org, [input.namespace])
    label_where = label_scope.namespaces_sql(label, params, table="loom.memory")
    # The pick orders by the score as last folded, from this writer's rows of the fold's
    # table, each row's own memory's under the name it is stored in; the rows served are
    # raised to their usage totals.
    usage = usage_counters.folded_join("agent = {agent:String} AND user_id = {uid:String}")
    where = f"""
        WHERE org = {{org:String}}
          AND {label_where}
          AND agent = {{agent:String}}
          AND user_id = {{uid:String}}
          AND session_id = {{sid:String}}
          AND ({FILE_LISTING_VISIBLE})
          AND status IN ('active', 'conflicted')
          AND (sensitivity != 'medium' OR {{medium_ok:UInt8}} = 1)
          AND pinned = 0
          AND NOT {memory_stage.UNDECIDED_SQL}
          AND NOT {record_kinds.NOT_CURRENT_SQL}
          AND {fact_scope.in_line_sql()}
          AND {fact_scope.SAME_REPOSITORY_SQL}
          -- what an unfiltered search never returns, and a raw tool transcript, which the
          -- newest rows of a recorded session are, is no standing context either
          AND memory_type NOT IN {{unsearched:Array(String)}}
          AND NOT {TRANSCRIPT_ROW_SQL}
          {scope}"""
    # Without lazy column reads, FINAL reads every named column of the session's rows before
    # it filters: a scalar picks the rows on the narrow columns, building the usage join
    # once and sorting the keys itself (groupArray keeps no order), and the read takes those
    # rows, filtered again since it resolves each key's version apart from the pick. has()
    # finds them through the primary key; `IN picked` would read the whole session.
    # Each row carries every column its trust fields fold (`pinned` among them), so the
    # trust read reads no head beside it, which would leave out a requested version.
    recent_rows = await ch.query_all(
        f"""
        WITH (
            SELECT arrayMap(
                r -> (r.3, r.4),
                arrayReverseSort(groupArray((score, updated_at, namespace, memory_key)))
            )
            FROM (
                SELECT {usage_score.helped_sql()} AS score, updated_at, namespace, memory_key
                FROM loom.memory FINAL
                {usage}
                {where}
                ORDER BY score DESC, updated_at DESC
                LIMIT {{lim:UInt32}}
            )
        ) AS picked
        SELECT memory_key, memory_type, value, recall_count, evidence_count,
               last_recalled_at, actor,
               status, pinned, source_class, requires_review, verified_by, verified_sha256,
               verified_at, confirmed_at, content_sha256, source_resource_id, source_trace,
               conflict_with, memory_id, namespace, tags, files, user_id, agent, session_id,
               version, redacted_at, label_set_id, reach_removed
        FROM loom.memory FINAL
        {where}
          AND has(picked, (namespace, memory_key))
        ORDER BY indexOf(picked, (namespace, memory_key))
        """,
        params=params,
    )
    if withholding:
        stale = await stale_memories(
            input.org, map(ident_of, recent_rows), withholding, op="context.pack"
        )
        fill.stale_dropped += len(stale)
        fresh = [r for r in recent_rows if ident_of(r) not in stale]
        recent_rows = fresh[: int(input.recent_limit)]
    await _raise_to_usage_totals(ch, input, recent_rows)
    most_recent_excerpt = ""
    recent_rows, dropped = await current_file_rows(input.org, recent_rows, requested=True)
    fill.stale_dropped += dropped
    note_selected(input.namespace, recent_rows)  # past the head filter: the rows served
    guidance, flags, upstream, trust = await recall_guidance_with_events(input.org, recent_rows)
    listed = zip(recent_rows, guidance, flags, upstream, trust, strict=True)
    for r, use_guidance, flag, changed, t in listed:
        if r["memory_key"] in pinned_keys:
            continue
        val = _served_value(r.get("value"))
        cost = _est_tokens(val)
        if not fill.fits(cost):
            break
        if not most_recent_excerpt:
            most_recent_excerpt = val[:200]
        memory_type = str(r.get("memory_type") or "")
        entry = _StackEntry(
            section="recent_recall",
            memory_key=r["memory_key"],
            memory_type=memory_type,
            value=val,
            tokens=cost,
            recall_count=int(r.get("recall_count") or 0),
            last_recalled_at=r.get("last_recalled_at"),
            actor=str(r.get("actor") or ""),
            use_guidance=use_guidance,
            event=flag,
            kind_state=kind_state(memory_type, r.get("tags") or ()),
            source_class=copied_class(fenced_class(str(r.get("source_class") or ""))),
        )
        entry._scope_label = line_scope_label(r.get("tags") or ())
        entry._memory_id = str(r["memory_id"])
        entry._upstream_change = changed
        apply_trust(entry, t)
        fill.add(entry, r)
    return most_recent_excerpt


async def _mark_definitions(input: MemoryStackInput, fill: _StackFill) -> None:
    """Decide again, with its dispute, the guidance of each definition among the pinned
    and recent rows the stack serves that is saved for the whole of its namespace. One
    comparison for both sections: the stack locates the namespace's definitions once
    and carries the bodies one comparison may. A stack whose recent section withholds
    `medium` rows lists no other claim labelled `medium`. Under a pack's deadline the
    comparison takes at most half of what the section has left (`dispute_mark.row_marks`):
    a late one reads `unknown` and leaves the reads after it the other half."""
    marks = await dispute_mark.row_marks(input.org, input.namespace, [row for _, row in fill.rows])
    if not recent_recall_admits_medium(str(getattr(input, "seed_query", "") or "")):
        marks = [dispute_mark.without_medium_claims(mark) for mark in marks]
    for (entry, _row), mark in zip(fill.rows, marks, strict=True):
        if entry.use_guidance is not None:
            entry.use_guidance = dispute_mark.marked(entry.use_guidance, mark)


async def _stack_procedures(input: MemoryStackInput, fill: _StackFill) -> None:
    """Section 4 (optional): matched procedures via procedure.match. Only when
    seed_query is set — the recall-excerpt fallback is too vague for
    procedural matching to be worth the embed + cosine — and `procedure_limit` is
    above 0."""
    if not (input.seed_query and input.procedure_limit > 0):
        return
    try:
        from server.memory.api.models_procedure import ProcedureMatchInput
        from server.memory.app.procedure import handle_procedure_match, own_procedures

        match_input = ProcedureMatchInput(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id or "-",
            session_id=input.session_id or "-",
            situation=input.seed_query,
            top_k=int(input.procedure_limit),
        )
        match_input._serve_line = await current_serve_line(input.org, input.namespace)
        match_input._repo_tags = current_request_repos()
        match_input._exclude_stale = bool(input._exclude_stale)
        pm_out = await handle_procedure_match(match_input)
        fill.stale_dropped += pm_out._stale_dropped
        for m in own_procedures(list(pm_out.matches), input.org):
            steps_text = "\n".join(m.steps) if m.steps else ""
            val = (f"{m.situation}\n{steps_text}").strip()
            if not val:
                continue
            cost = _est_tokens(val)
            if not fill.fits(cost):
                break
            guidance = getattr(m, "use_guidance", None)
            fill.add(
                _StackEntry(
                    section="procedure",
                    memory_key=m.memory_key,
                    memory_type="procedure",
                    value=val,
                    tokens=cost,
                    actor=m.actor,
                    # a procedure can be matched in another of the caller's namespaces
                    namespace=m.namespace if m.namespace != input.namespace else "",
                    use_guidance=guidance,
                    source_class=copied_class(
                        fenced_class(guidance.source_class if guidance else "")
                    ),
                )
            )
    except Exception as e:  # noqa: BLE001 — a failed procedure section must not fail the stack
        degradations.partial("memory.stack", "procedures_dropped", e)
        log.warning("memory.stack: procedure.match fan-out failed (non-fatal): %s", e)


async def _stack_knowledge(
    input: MemoryStackInput, seed: str, plan: ReadPlan
) -> StackKnowledge | None:
    """Section 5 (optional): the knowledge passages closest to `seed`, with the source
    state of each that may be a worker's copy. None when the request asks for none, has
    no seed, or the section failed."""
    if not (input.include_knowledge and input.knowledge_top_k > 0 and seed):
        return None
    from server.memory.app import stack_knowledge

    try:
        # Under a pack's plan the passages count what the request's per-item scope leaves
        # out, as a search does, so the pack's answer carries the entry, with no number
        # when they fail (`ReadPlan.counting`).
        with plan.counting():
            return await stack_knowledge.collect(
                input.org, input.namespace, input.agent, seed, int(input.knowledge_top_k), plan
            )
    except Exception as e:  # noqa: BLE001 — a failed knowledge section must not fail the stack
        degradations.partial("memory.stack", "knowledge_dropped", e)
        log.warning("memory.stack: knowledge fan-out failed (non-fatal): %s", e)
        return None


def _render(
    fill: _StackFill, hits: list[Any], source_states: dict[tuple[str, str], str] | None = None
) -> MemoryStackOutput:
    """`source_states` says whether the source of a hit that is a worker's copy is
    syncing, by the `(namespace, source_uri)` that stores the hit's document."""
    fill = replace(fill, entries=list(fill.entries), section_counts=dict(fill.section_counts))
    states = source_states or {}
    for hit in hits:
        value = str(getattr(hit, "content", "") or "")
        if not value:
            continue
        cost = _est_tokens(value)
        if not fill.fits(cost):
            break
        address = str(getattr(hit, "source_uri", "") or "")
        stored = getattr(hit, "stored_at", None) or (str(getattr(hit, "namespace", "")), address)
        source_class = str(getattr(hit, "source_class", "") or "")
        entry = _StackEntry(
            section="knowledge",
            memory_key=address,
            memory_type="knowledge",
            value=value,
            tokens=cost,
            use_guidance=document_guidance(source_class, states.get(stored, "")),
            # The hit names the class its text is read by (`search._provenance`).
            source_class=copied_class(source_class),
        )
        # The stack's hits come from its own search, which notes nothing: the entry is
        # where a hit is known to be shown, so its receipt and its revision start here.
        entry._document = item = document_item(hit, "")
        if item is not None:
            note_document(
                item.namespace,
                item.key,
                revision=item.version or 0,
                doc_version=int(getattr(hit, "doc_version", 0) or 0),
                stored_at=stored,
            )
        fill.add(entry)
    return MemoryStackOutput(
        entries=fill.entries,
        tokens_used=fill.used,
        tokens_budget=fill.budget,
        truncated=fill.truncated,
        section_counts=fill.section_counts,
        stale_dropped=fill.stale_dropped,
    )


@dataclass
class CheckedStack:
    _prefix: _StackFill
    _knowledge: StackKnowledge | None
    marked: bool
    # the build's notes, which a caller that drops the stack takes back
    held: degradations.Held = field(default_factory=lambda: degradations.hold([]))
    _knowledge_used: bool = field(default=False, init=False)

    @property
    def lost(self) -> bool:
        return self._knowledge is not None and self._knowledge.lost

    @property
    def output(self) -> MemoryStackOutput:
        knowledge = self._knowledge
        output = _render(
            self._prefix,
            knowledge.hits if knowledge is not None else [],
            knowledge.source_states if knowledge is not None else None,
        )
        self._knowledge_used = output != _render(self._prefix, [])
        return output

    def publication_proofs(self) -> tuple[SearchProofs, ...]:
        if not self._knowledge_used or self._knowledge is None or self._knowledge.lost:
            return ()
        return (self._knowledge.proofs,) if self._knowledge.proofs is not None else ()

    def fresh(self) -> bool:
        return self._knowledge is None or self._knowledge.fresh()

    async def ordinary(self) -> MemoryStackOutput:
        if self._knowledge is not None:
            self._knowledge.ordinary()
        return self.output

    async def current(self) -> MemoryStackOutput:
        with private_answer(self.marked):
            if self._knowledge is not None:
                await self._knowledge.current()
            return self.output

    def discard(self) -> None:
        """Take the build's notes back: the caller serves nothing of this stack."""
        self.held.swap([])


async def run_checked_stack(input: MemoryStackInput, plan: ReadPlan) -> CheckedStack:
    if input.org != plan.org:
        raise ValueError("document read scope changed")
    input = input.model_copy(deep=True)
    with private_answer(plan.marked):
        # a build that raises serves nothing, and takes its notes with it
        with degradations.scoped() as noted:
            ch = get_client()
            fill = _StackFill(budget=input.token_budget)
            await _stack_profile(input, fill)
            await _stack_pinned(ch, input, fill)
            most_recent_excerpt = await _stack_recent(ch, input, fill)
            # With the listing's own reads, outside the claim on the org's scan slots.
            await _mark_definitions(input, fill)
            seed = (input.seed_query or "").strip() or most_recent_excerpt
            # The procedures fill the stack and the knowledge is rendered after them; the
            # two read nothing of each other, so they are collected together. Both search:
            # under the Postgres authority their reads share one claim on the org's scan
            # slots, in a pack the pack's.
            with scan_slots.counting(input.org):
                _, knowledge = await asyncio.gather(
                    _stack_procedures(input, fill),
                    _stack_knowledge(input, seed, plan),
                )
        # held as it stands, with its groups and `unkeepable` mark
        return CheckedStack(fill, knowledge, plan.marked, degradations.hold(noted))


async def handle_memory_stack(input: MemoryStackInput) -> MemoryStackOutput:
    """Compose a token-budgeted profile, pinned, recent, procedure and knowledge bundle."""
    from server.knowledge.app import source_access

    input = input.model_copy(deep=True)
    plan = (
        await source_access.prepare(input.org, [input.namespace])
        if input.include_knowledge and input.knowledge_top_k > 0
        else ReadPlan(input.org)
    )
    from server.knowledge.app import source_publication

    checked = await run_checked_stack(input, plan)
    output = await checked.current()
    for proof in checked.publication_proofs():
        source_publication.retain(proof)
    return output
