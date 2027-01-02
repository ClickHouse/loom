"""Deep-evidence pass for memory.ask: open the raw turns behind the facts.

`memory.ask` synthesizes from fact excerpts (loom.memory, ≤2,000 chars each).
A fact is a compression of the turns it came from, and some questions need
the turns: the exact wording, the number the extractor rounded, the second
clause it dropped. The deep path selects relevant facts, follows their evidence
links to the supporting raw text and answers again.
Loom stores the two tiers as `loom.memory` and `loom.memory_evidence`, linked by
`loom.memory_belief_sources`; this module is the read that follows the link.

Shape:

1. `select_candidates` — one structured LLM call over the numbered, compact
   candidate list returns the indices worth opening (at most
   `max_memories`). An empty or unparseable reply falls back to the top
   ranked candidates, so the pass always has something to open. Each candidate's
   excerpt is fenced as a memory's text is, whatever class its row names.
2. `fetch_raw_evidence` — the evidence rows linked to those memory rows, not to every
   row of their keys, read under the name each row is stored in (a labelled row's
   derived shadow, and for its links and turns its target too): scoped rows first
   (`extracted_from`, `lexical_support`), window rows only if nothing scoped exists,
   bounded per memory and in total by the characters of the block the synthesizer
   reads, each turn counted with its date, keys, role and markers, so a whole-window
   memory cannot expand into its whole conversation, nor a memory of many short turns
   fill the block. Before those bounds the rows that can open are capped, a row of each
   memory in turn, so a memory of many links leaves the others a share. While the ask
   holds unattested `external` rows out of its pool, a turn probation holds is not
   opened.
3. `render_raw_evidence` — the block the synthesizer reads, each turn dated,
   tagged with a role of a closed set and labelled with each key the prompt shows its
   memory under so citations keep working, its text fenced as a memory's text is
   whatever class its row stores.

A key is text its writer chose, and both prompts print it outside every fence, by the
fence's label rule (`prompt_fence.fence_label`).

Ordinary CH or LLM failures remain best effort. Lost access propagates so the
caller discards the generated answer. Nothing here writes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from server.code.domain.spread import spread_in_order
from server.core import label_scope, request_work
from server.core.ch import decision_reads, sequential_reads
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.knowledge.app.source_corpus import LostCorpus
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search.named_memories import (
    MemoryTerm,
    fill_terms,
    latest_links_sql,
    link_names,
    link_turns,
    memories_sql,
    memory_name,
    memory_terms,
    names_memory,
    terms_names,
)
from server.memory.domain.link_rows import TIE_TO_TOMBSTONE
from server.memory.domain.probation import turn_is_probationary
from server.memory.domain.prompt_fence import (
    FENCE_NOTE,
    NO_NONCE,
    fence,
    new_nonce,
    one_line,
    printed_key,
    turn_role,
)
from server.memory.domain.search_types import RowKey, hit_row_key
from server.memory.domain.sensitivity import without_high
from server.observability import degradations
from server.settings.budgets import llm_max_tokens

log = logging.getLogger(__name__)

# support_type values written by the extract path; the first
# two are scoped to the supporting message(s), "window" is every message in
# the extraction call, and rows written with a (0,0) span carry
# "extracted_from" with a zero-length span.
_SCOPED_SUPPORT = ("extracted_from", "lexical_support")

_SELECT_SYSTEM = (
    "You choose which stored memories are worth opening at full detail to "
    "answer a question. Each candidate is a numbered one-line summary of a "
    "memory. Return the numbers whose underlying source turns are most likely "
    "to contain the specific detail the question needs: the same entities, "
    "numbers, dates, decisions or events. Prefer fewer, precise picks. Return "
    'strict JSON: {"picks": [<int>, ...]} and nothing else. An empty list '
    "means none of the candidates is plausibly related. "
    f"{FENCE_NOTE}"
)

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


@dataclass
class EvidenceTurn:
    memory_keys: tuple[str, ...]
    role: str
    observed_at: str
    content: str
    support_type: str = ""


@dataclass
class DeepEvidence:
    """What the pass produced, for the synthesizer and the wire."""

    selected_rows: list[RowKey] = field(default_factory=list)
    turns: list[EvidenceTurn] = field(default_factory=list)
    block: str = ""
    reason: str = ""  # why the pass ran: verifier token or "requested"
    selector_fallback: bool = False  # the LLM picked nothing usable
    chars: int = 0

    @property
    def selected_keys(self) -> list[str]:
        """The keys of the selected rows, once each."""
        return list(dict.fromkeys(row.memory_key for row in self.selected_rows))


def candidate_lines(memories: list[Any], *, excerpt_chars: int = 200) -> str:
    """The numbered compact list the selector reads (≈ 75 tokens a line), each key
    printed by the fence's label rule (`prompt_fence.printed_key`). An excerpt is a
    memory's text, which its writer chose whatever class its row names, so every
    excerpt is cut and then fenced on its line as a memory's text is in the window
    (`prompt_fence.fence`), the nonce drawn from the list's own excerpts so the same
    candidates render the same list."""

    excerpts = [
        " ".join(str(getattr(m, "content_excerpt", "") or "").split())[:excerpt_chars]
        for m in memories
    ]
    nonce = new_nonce(*excerpts)
    lines: list[str] = []
    for i, (m, excerpt) in enumerate(zip(memories, excerpts, strict=True)):
        date = str(getattr(m, "temporal_anchor", "") or getattr(m, "valid_at", "") or "")[:10]
        key = printed_key(str(getattr(m, "memory_key", "") or ""))
        fenced = one_line(fence(key, excerpt, nonce))
        lines.append(f"[{i}] {date} {key}: {fenced}")
    return "\n".join(lines)


def parse_picks(text: str, n_candidates: int, *, max_picks: int) -> list[int]:
    """Indices from the selector's reply, in-range, de-duplicated, capped."""

    if not text:
        return []
    m = _JSON_RE.search(text)
    if not m:
        return []
    try:
        payload = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    raw = payload.get("picks") if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for item in raw:
        try:
            idx = int(item)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < n_candidates and idx not in out:
            out.append(idx)
        if len(out) >= max_picks:
            break
    return out


async def select_candidates(
    llm: Any,
    question: str,
    memories: list[Any],
    *,
    max_memories: int,
    stage: str = "ask_deep_select",
) -> tuple[list[Any], bool]:
    """One LLM call picks the memories to open; falls back to the top ranked. Every
    candidate's excerpt is fenced (`candidate_lines`), so its instructions end with the
    sentence that says what the fence markers mean (`prompt_fence.FENCE_NOTE`); the
    list holds one code, so they do not say where a block ends.

    Returns ``(picked_memories, fallback_used)``.
    """

    if not memories:
        return [], False
    top = memories[: max(1, min(max_memories, len(memories)))]
    if llm is None:
        return top, True
    try:
        from server.observability.genai import llm_stage

        with llm_stage(stage):
            res = await llm.complete(
                _SELECT_SYSTEM,
                f"Question: {question}\n\nCandidates:\n{candidate_lines(memories)}",
                max_tokens=llm_max_tokens("ask_deep_select"),
            )
        picks = parse_picks(
            str(getattr(res, "text", "") or ""), len(memories), max_picks=max_memories
        )
    except LostCorpus:
        raise
    except Exception as e:  # noqa: BLE001 — the pass is best-effort
        degradations.partial("memory.ask", "deep_selection_dropped", e)
        log.warning("deep-evidence selector failed (fail-open to top ranked): %s", e)
        picks = []
    if not picks:
        return top, True
    return [memories[i] for i in picks], False


_LINK_COLUMNS = (
    "namespace, memory_key, memory_id AS link_memory, support_type, char_start, char_end,"
    " evidence_id, tombstoned_at IS NOT NULL AS tombstoned"
)
# The links of the terms' keys under each name they can be stored in.
_LINKS_OF_TERMS = """org = {org:String}
              AND namespace IN {linked:Array(String)}
              AND memory_key IN (
                SELECT arrayJoin(arrayMap(m -> m.1, arrayConcat(own_memories, cited_memories)))
              )"""


# The link rows behind a set of memory rows. `memory_belief_sources` is a
# ReplacingMergeTree(created_at) keyed (org, namespace, memory_key, evidence_id), with no
# memory id in its key. A key repeats across users, agents and sessions, and a capture links
# every row of a key it wrote or adopted to the same turns, so a later row of another memory
# of the key replaces a memory's link to a turn. The inner query is the merge
# (`named_memories.latest_links_sql`), on the granules the terms' keys select. The memory and
# tombstone tests sit outside it, so a link whose latest row names another memory, or is a
# tombstone, opens nothing, before a merge as after it, when that row's second is later.
# The link table has no identity or label columns, so the read keeps the links of the memory
# rows of the terms (`memory_terms`) stored under the hits' name (`ns`) whose newest version
# the request's label condition admits, since a record can cite a memory its reader may not
# read, and inside a narrowed read's predicates (`in_scope`), under each name those links are
# stored in (`linked`, `named_memories.link_names`). The terms are read once, into
# `memories`: the key and id of each memory a hit names by its own key (`own_key`), of each
# memory a record cites, which need not share the record's key, and of each memory whose
# newest version is an `external` row no attestation covers (`memory_held`): a record's
# class is its own, not that of the memory it cites or of the writer's row it stands for.
def _links_sql(
    by_key: Sequence[MemoryTerm], by_id: Sequence[MemoryTerm], in_scope: str, *, held_out: bool
) -> str:
    named = f"{in_scope} AND namespace = {{ns:String}}"
    # Whether a link's memory is held reads the class and attestation of every version the
    # terms read, so only an ask whose pool holds rows out reads it.
    held = "held" if held_out else "false"
    term_reads = " UNION ALL ".join(
        f"""
                SELECT (memory_key, mid) AS memory, {own} AS own, {held} AS held
                FROM ({memories_sql(kind_terms, named, held=held_out)}
                )"""
        for own, kind_terms in (("true", by_key), ("false", by_id))
        if kind_terms
    )
    return f"""
        WITH (
            SELECT (groupUniqArrayIf(memory, own), groupUniqArrayIf(memory, NOT own),
                    groupUniqArrayIf(memory, held))
            FROM ({term_reads}
            )
        ) AS memories,
        memories.1 AS own_memories, memories.2 AS cited_memories, memories.3 AS held_memories
        SELECT namespace, memory_key, toString(link_memory) AS memory_id,
               has(own_memories, (memory_key, link_memory)) AS own_key,
               has(held_memories, (memory_key, link_memory)) AS memory_held,
               support_type, char_start, char_end, toString(evidence_id) AS evidence_id
        FROM ({latest_links_sql(_LINK_COLUMNS, _LINKS_OF_TERMS)}
        )
        WHERE NOT tombstoned
          AND (own_key OR has(cited_memories, (memory_key, link_memory)))
"""


# The evidence rows the links name, under each name `named_memories.link_turns` gives a
# link (`pairs`): the same versioned shape (latest version per `(namespace, evidence_id)`,
# no FINAL), keyed as UUIDs. `evidence_id` is last in the table's primary key, so the key
# alone selects the namespaces and the row filter decides which granules' `content` is
# read — 256-row granules make that a read of the rows asked for, not their 8,192
# neighbours. The class is that of the version picked: probation reads it after the read,
# never as a predicate here, where an older version of another class would stand in for a
# held one.
def _evidence_sql(in_scope: str) -> str:
    return f"""
        SELECT namespace, toString(evidence_id) AS evidence_id, role,
               toString(observed_at) AS observed_at, content, source_class
        FROM (
            SELECT namespace, evidence_id, role, observed_at, content, source_class,
                   tombstoned_at
            FROM loom.memory_evidence
            WHERE org = {{org:String}}
              AND namespace IN {{linked:Array(String)}}
              AND (namespace, evidence_id) IN {{pairs:Array(Tuple(String, UUID))}}{in_scope}
            ORDER BY namespace, evidence_id, {TIE_TO_TOMBSTONE} DESC
            LIMIT 1 BY namespace, evidence_id
        )
        WHERE tombstoned_at IS NULL AND content != ''
"""


# The joined rows of all the opened memories that reach the high-content check, which
# reads each whole, and the character bounds, taken a row of each memory in turn
# (`spread_in_order`). One extraction call links a memory to every turn of its window when
# it finds no turn that supports it, and a memory that later calls restate gains their
# links, so one memory can hold more links than this.
_RAW_EVIDENCE_ROW_CAP: Final = 400


def join_links_to_evidence(
    links: list[dict[str, Any]], evidence: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The rows a one-statement FINAL JOIN FINAL would return, built from the two
    keyed reads: one row per live link whose evidence row is live and non-empty, stored
    under the first of the link's names that holds it (`named_memories.link_turns`).
    `fetch_raw_evidence` orders the rows of every name together (`_joined_order`)."""

    by_turn = {_stored(e): e for e in evidence}
    out: list[dict[str, Any]] = []
    for link in links:
        ev = next((by_turn[turn] for turn in _turns_of(link) if turn in by_turn), None)
        if ev is None:
            continue
        char_start = int(link.get("char_start") or 0)
        char_end = int(link.get("char_end") or 0)
        out.append(
            {
                "memory_key": str(link.get("memory_key") or ""),
                "memory_id": str(link.get("memory_id") or ""),
                "own_key": bool(link.get("own_key")),
                "memory_held": bool(link.get("memory_held")),
                "support_type": str(link.get("support_type") or ""),
                "scoped_span": char_end > char_start + 1,
                "role": str(ev.get("role") or ""),
                "observed_at": str(ev.get("observed_at") or ""),
                "content": str(ev.get("content") or ""),
                "source_class": str(ev.get("source_class") or ""),
            }
        )
    return out


def _stored(row: Mapping[str, Any]) -> tuple[str, str]:
    """The name a link or an evidence row is stored under, and its evidence id."""
    return str(row.get("namespace") or ""), str(row.get("evidence_id") or "")


def _turns_of(link: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Where the turn `link` names can be stored (`named_memories.link_turns`)."""
    return link_turns(*_stored(link))


def _is_scoped(row: Mapping[str, Any]) -> bool:
    """Whether the joined `row` links its memory to a turn by a scoped support type with
    a real span."""
    return str(row.get("support_type") or "") in _SCOPED_SUPPORT and bool(row.get("scoped_span"))


def _joined_order(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """Where a joined row sorts: by memory (its key, then its id), scoped support types
    first, a real span before a (0,0) one, then oldest first."""
    return (
        row["memory_key"],
        row["memory_id"],
        row["support_type"] not in _SCOPED_SUPPORT,
        not row["scoped_span"],
        row["observed_at"],
    )


def _shown_keys(link: Mapping[str, Any], cited: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    """The keys the prompt shows a link's memory under: its own when a hit names the
    memory by it, then the key of each record that cites it. The model is shown the
    record that cites a memory, not always the memory."""
    own = [str(link.get("memory_key") or "")] if link.get("own_key") else []
    return tuple(dict.fromkeys([*own, *cited.get(str(link.get("memory_id") or ""), ())]))


def _unheld_rows(
    rows: list[dict[str, Any]], hits: Sequence[Any], cited: Mapping[str, Sequence[str]]
) -> list[dict[str, Any]]:
    """The joined `rows` less those whose turn probation holds
    (`probation.turn_is_probationary`): one whose evidence row stores `external`, and one
    whose row stores no class Loom knows when the memory it is linked to is an `external`
    row no attestation covers (`memory_held`) or a hit the turn is shown under names
    `external`. A key repeats across writers, so such a turn of any row of a key a hit
    names `external` is left out."""
    external = {
        str(getattr(h, "memory_key", "") or "")
        for h in hits
        if str(getattr(h, "source_class", "") or "") == "external"
    }
    return [
        row
        for row in rows
        if not turn_is_probationary(
            row["source_class"],
            behind_external=row["memory_held"]
            or any(key in external for key in _shown_keys(row, cited)),
        )
    ]


# What `render_raw_evidence` puts between two turns of the block.
_TURN_BREAK: Final = "\n\n"


def _turn(t: EvidenceTurn, nonce: str) -> str:
    """One turn as the block holds it: its date, each key it is shown under and its
    role, then its words between a memory's markers (`prompt_fence.fence`), labelled
    with the first of those keys."""
    return (
        f"[{t.observed_at[:10] or 'undated'}]"
        f" [{'] ['.join(printed_key(k) for k in t.memory_keys)}]"
        f" ({turn_role(t.role)})"
        f" {fence(t.memory_keys[0] if t.memory_keys else '', t.content, nonce)}"
    )


def _bounded_turns(
    rows: Sequence[Mapping[str, Any]],
    cited: Mapping[str, Sequence[str]],
    *,
    max_chars_per_memory: int,
    max_chars_total: int,
) -> list[EvidenceTurn]:
    """The turns of `rows` the caps admit, in the rows' order. A memory opens one turn's
    words once. Both caps count a turn as the block `render_raw_evidence` builds holds it
    (`_turn`): its date, keys, role and markers with its words. `max_chars_per_memory`
    bounds the turns of one memory: a turn's words are cut to the room its memory has
    left, and a turn whose head and markers leave none is not opened and takes none of
    the total, so the next memory's turns still open. `max_chars_total` bounds the block,
    where the break before a turn counts too: a turn's words are cut to the room that is
    left and the first turn whose head and markers leave none ends the block."""
    out: list[EvidenceTurn] = []
    # By memory, not by key: two of the memories can share one.
    used_per_memory: dict[str, int] = {}
    seen: set[tuple[str, str]] = set()
    total = 0
    for r in rows:
        memory_id = r["memory_id"]
        content = str(r.get("content") or "").strip()
        if not content:
            continue
        sig = (memory_id, content[:120])
        if sig in seen:
            continue
        turn = EvidenceTurn(
            memory_keys=_shown_keys(r, cited),
            role=str(r.get("role") or ""),
            observed_at=str(r.get("observed_at") or "")[:19],
            content="",
            support_type=str(r.get("support_type") or ""),
        )
        # The head and markers are measured around no words and the words count whole:
        # the fence rewrites only text shaped like a marker in them, to a shorter one.
        head = len(_turn(turn, NO_NONCE))
        used = used_per_memory.get(memory_id, 0) + head
        if used >= max_chars_per_memory:
            continue  # its memory has no room for a word of it; another memory's turn may fit
        total += head + (len(_TURN_BREAK) if out else 0)
        if total >= max_chars_total:
            break
        piece = content[: min(max_chars_per_memory - used, max_chars_total - total)]
        used_per_memory[memory_id] = used + len(piece)
        total += len(piece)
        seen.add(sig)
        out.append(replace(turn, content=piece))
    return out


def _by_stored_name(
    hits: Sequence[Any], namespace: str, readable: Collection[str]
) -> dict[str, list[Any]]:
    """`hits` by the name the memory each one names is stored under (`memory_name`): the
    request's namespace, or for a labelled row its derived shadow. A name the request's
    label condition reads no row of (`readable`) keeps none."""
    by_name: dict[str, list[Any]] = {}
    for h in hits:
        by_name.setdefault(memory_name(h, namespace)[0], []).append(h)
    return {name: by_name[name] for name in sorted(by_name) if name in readable}


async def _joined_under(
    client: Any,
    search_input: MemorySearchInput,
    name: str,
    hits: Sequence[Any],
    labels: label_scope.LabelScope,
    read_scope: ReadFilters,
    *,
    held_out: bool,
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """The links of the memories `hits` name, stored under `name`, joined to their turns
    (`join_links_to_evidence`), with the keys of the records that cite each memory
    (`memory_terms`). The links are read under the names `named_memories.link_names`
    gives, and each link's turn under the names `named_memories.link_turns` gives it. The
    links read is sequential with the decision settings (`apart_turns.retire_links`;
    docs/architecture/labels.md)."""
    base: dict[str, Any] = {"org": search_input.org, "linked": link_names(name)}
    in_scope = scope_and(read_scope, base)
    params = {**base, "ns": name}
    by_key, by_id, cited = memory_terms(hits, search_input, params)
    links_sql = fill_terms(_links_sql(by_key, by_id, in_scope, held_out=held_out), labels, params)
    with sequential_reads(), decision_reads():
        links = await client.query_all(links_sql, params=params)
    pairs = sorted({turn for r in links if r.get("evidence_id") for turn in _turns_of(r)})
    evidence = (
        await client.query_all(_evidence_sql(in_scope), params={**base, "pairs": pairs})
        if pairs
        else []
    )
    # Every link joined once: the scoped-first rule reads them all, and the hold and the
    # row cap follow it.
    return join_links_to_evidence(links, evidence), cited


async def fetch_raw_evidence(
    *,
    search_input: MemorySearchInput,
    hits: Sequence[Any],
    max_chars_per_memory: int,
    max_chars_total: int,
    held_out: bool,
    ch: Any | None = None,
) -> list[EvidenceTurn]:
    """The source turns of the memory rows that `hits` name, scoped rows first, bounded.
    `search_input` is the search that served them. A hit of another namespace opens none.
    Nor does a computed row, an entity summary or an injected chunk: its key names no memory.
    When `held_out` (the ask's pool holds probationary rows out), a turn probation holds is
    not opened either (`_unheld_rows`): its row leaves before the caps below read it, and
    still counts for the scoped-first rule, so a memory whose scoped turn is held opens no
    window turn in its place.

    A hit's memory is read under the name it is stored in, a name the request's labels
    read, and its links under that name and, for a shadow, the target; a link of a shadow
    joins its turn under the shadow or else the target (`named_memories.fill_terms`,
    `terms_names`, `link_names`, `link_turns`). The reads prune by the names and keys alone
    and judge the rows after, so before the first the request's store figures are held
    back by the scope they read under (`request_work.withhold_store_parts_under`); hits
    under no name the labels read send no statement and hold nothing back.

    Two keyed reads a name, no FINAL: the links of those rows (a key-prefix read on
    `memory_belief_sources`, latest version per `(namespace, memory_key, evidence_id)` by
    `LIMIT 1 BY`, the memory and tombstone filters outside, at sequential consistency with
    the decision settings), then the evidence rows the links name (a read of
    `memory_evidence` by `(namespace, evidence_id)`, latest version per pair, tombstone
    outside; the 256-row granules keep the read to the rows asked for). The join is done
    here, and rows are ranked per memory with scoped support types first and a real span
    before a (0,0) one, then oldest first — the order a one-statement FINAL JOIN FINAL
    gives, so the caps below see the same rows. The row cap bounds the rows that can open,
    those of every name together, a row of each memory in turn (`spread_in_order`), so a
    memory of many links leaves the others a share. The character caps, per memory and in
    total, which both count a turn as the block the turns render to holds it, are applied
    in Python (`_bounded_turns`) so the statements stay simple and the caps are exact.
    """

    org, namespace = search_input.org, search_input.namespace
    hits = [
        h
        for h in hits
        if (getattr(h, "namespace", "") or namespace) == namespace and names_memory(h)
    ]
    if not hits:
        return []
    from server.core.ch import get_client

    client = ch or get_client()
    read_scope = request_scope()
    joined: list[dict[str, Any]] = []
    cited: dict[str, list[str]] = {}
    try:
        labels = await label_scope.scope(org, [namespace])
        named = _by_stored_name(hits, namespace, terms_names(labels))
        if named:
            await request_work.withhold_store_parts_under(org, labels)
        for name, stored_hits in named.items():
            rows, citing = await _joined_under(
                client, search_input, name, stored_hits, labels, read_scope, held_out=held_out
            )
            joined += rows
            for memory_id, keys in citing.items():
                cited.setdefault(memory_id, []).extend(keys)
    except Exception as e:  # noqa: BLE001 — fail-open, keep the excerpt answer
        degradations.partial("memory.ask", "raw_evidence_dropped", e)
        log.warning("deep-evidence fetch failed (fail-open): %s", e)
        return []
    # The rows of every name in one order, so the row cap below is one bound per request.
    joined.sort(key=_joined_order)
    # A memory that has any scoped row never opens its window rows: the window is the
    # fallback and only worth reading when it is all there is. A scoped row the hold
    # leaves out is one too. The window rows leave here, so they take none of the row cap.
    has_scoped = {r["memory_id"] for r in joined if _is_scoped(r)}
    rows = [r for r in joined if _is_scoped(r) or r["memory_id"] not in has_scoped]
    # The row cap: a cut in key order would leave the memories sorted last no row.
    rows = spread_in_order(
        _unheld_rows(rows, hits, cited) if held_out else rows,
        _RAW_EVIDENCE_ROW_CAP,
        lambda row: row["memory_id"],
    )
    # A turn that reads as high never reaches the synthesis prompt. The check reads
    # each turn whole, so it runs in a thread, off the event loop.
    rows = await asyncio.to_thread(
        without_high, rows, lambda r: str(r.get("content") or "").strip()
    )
    out = _bounded_turns(
        rows,
        cited,
        max_chars_per_memory=max_chars_per_memory,
        max_chars_total=max_chars_total,
    )
    # Keep the block chronological across memories so "what changed" reads
    # in order; ties keep the per-memory grouping.
    out.sort(key=lambda t: (t.observed_at, t.memory_keys))
    return out


SUMMARY_KEY_PREFIX = "summary:"


def render_raw_evidence(turns: list[EvidenceTurn]) -> str:
    """The block the synthesizer reads. Empty string when there is nothing. A turn is
    words a conversation's speaker chose, whatever class its row stores, so every turn
    is fenced as a memory's text is in the window (`prompt_fence.fence`), labelled with
    the first key it is shown under, the nonce drawn from the block's own turns so the
    same turns render the same block. The role and the keys stand outside the fence:
    the role is named from a closed set (`prompt_fence.turn_role`) and each key prints
    by the fence's label rule (`prompt_fence.printed_key`), an empty key empty, as the
    window prints it, so a citation of it names the same row (`result._keys_cited`)."""

    if not turns:
        return ""
    nonce = new_nonce(*(t.content for t in turns))
    return _TURN_BREAK.join(_turn(t, nonce) for t in turns)


async def deep_evidence_pass(
    *,
    llm: Any,
    question: str,
    candidates: list[Any],
    search_input: MemorySearchInput,
    reason: str,
    max_memories: int,
    max_chars_per_memory: int,
    max_chars_total: int,
    held_out: bool,
    ch: Any | None = None,
) -> DeepEvidence:
    """Select, fetch, render; ordinary failures remain best effort, access loss propagates.
    `held_out` says whether the ask's pool holds probationary rows out: the turns then
    leave such rows out too."""

    picked, fallback = await select_candidates(llm, question, candidates, max_memories=max_memories)
    picked = [m for m in picked if m.memory_key]
    turns = await fetch_raw_evidence(
        search_input=search_input,
        # A digest proves its source facts, not every raw turn from their session.
        hits=[m for m in picked if not m.memory_key.startswith(SUMMARY_KEY_PREFIX)],
        max_chars_per_memory=max_chars_per_memory,
        max_chars_total=max_chars_total,
        held_out=held_out,
        ch=ch,
    )
    block = render_raw_evidence(turns)
    return DeepEvidence(
        selected_rows=list(dict.fromkeys(hit_row_key(m, search_input.namespace) for m in picked)),
        turns=turns,
        block=block,
        reason=reason,
        selector_fallback=fallback,
        chars=len(block),
    )


__all__ = [
    "SUMMARY_KEY_PREFIX",
    "DeepEvidence",
    "EvidenceTurn",
    "candidate_lines",
    "deep_evidence_pass",
    "fetch_raw_evidence",
    "parse_picks",
    "render_raw_evidence",
    "select_candidates",
]
