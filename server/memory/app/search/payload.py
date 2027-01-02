"""What each served hit carries: bodies (unit, source, excerpt, none), resolved
relative dates, and the opt-in tags and reliance counters."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, NamedTuple

from server.core import label_scope, pg, request_work
from server.core.ch import CHClient, decision_reads, get_client, sequential_reads
from server.core.escaped_text import escaped_len
from server.core.hashing import hash_text
from server.core.naming import SENTINEL, target_of
from server.core.read_envelope import current_budget
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import scope_and
from server.memory.api.models_search import (
    SEARCH_BODY_BUDGET_MAX,
    MemorySearchInput,
    _MemorySearchHit,
)
from server.memory.app.read_receipts import note_memory, note_row
from server.memory.app.search.knobs import _ground_relative_excerpts_enabled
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
)
from server.memory.app.search.request import apply_explain_default
from server.memory.app.search.tiers import _reader_user_id
from server.memory.app.search_tag_filter import RowTags, stamp_row_tags, tags_of_hit
from server.memory.app.search_tag_filter import read_row_tags as _read_row_tags
from server.memory.domain import recall
from server.memory.domain.cut_mark import LARGER_BUDGET_NEXT
from server.memory.domain.excerpt import EXCERPT_LIMIT, build_excerpt, excerpt_value, query_snippet
from server.memory.domain.link_rows import TIE_TO_TOMBSTONE
from server.memory.domain.memory_kinds import served_by_its_head, served_whole
from server.memory.domain.probation import is_probationary, turn_is_probationary
from server.memory.domain.provenance import strictest_of
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.search_sql import agent_filter, run_bound, user_session_bounds
from server.memory.domain.search_types import hit_row, is_shared_row
from server.memory.domain.sensitivity import reads_high, value_reads_high
from server.memory.domain.trust import live_sha256, row_content_sha256
from server.memory.store import pg_memory
from server.memory.store.rows import identity_key
from server.memory.store.usage import LABEL_KEPT, USAGE_WINDOW, usage_window_params
from server.observability import degradations

log = logging.getLogger(__package__)
SNIPPET_SCAN_CHARS = SEARCH_BODY_BUDGET_MAX * 4


def _resolve_relative_words(hits: list[Any]) -> None:
    """Rewrite each fact hit's excerpt so a relative day phrase reads as the
    resolved EVENT date the extractor anchored (temporal_anchor). Facts only:
    a chunk is verbatim conversation and keeps the speaker's words, and a
    session summary's only date is the session's (valid_at), against which
    "yesterday" would resolve a day late. In place; never raises."""
    from server.memory.domain.extraction_temporal import resolve_relative_phrase

    for h in hits:
        try:
            if str(getattr(h, "source", "") or "fact") != "fact":
                continue
            anchor = str(getattr(h, "temporal_anchor", "") or "")
            if not anchor:
                continue
            text = str(getattr(h, "content_excerpt", "") or "")
            # No session date here: valid_at is the anchor for anchored
            # facts. The write-time note carries the session-relative words.
            new = resolve_relative_phrase(text, anchor)
            if new != text:
                if len(text) >= EXCERPT_LIMIT and isinstance(h, _MemorySearchHit):
                    h._clipped_before_dates = True
                h.content_excerpt = new
        except Exception as exc:  # noqa: BLE001 — a rendering nicety never breaks a search
            degradations.partial("memory.search", "relative_dates_unresolved", exc)
            continue


def _usage_scope(input: Any) -> dict[str, Any]:
    """The agent, the user, the session, the session set and the run the read is bounded
    to (None, and [] for the set, where it is not), as `_usage_rows` and
    `pg_memory.usage_rows` take them. The agent is the one a private search names, as the
    fact leg bounds it (`agent_filter`). Each is read off the input itself: an input that
    holds no such field fails here instead of counting every agent's, user's, session's
    or run's rows."""
    agent = agent_filter(input.agent) if input.scope == "private" else ""
    return {
        "agent": agent or None,
        "user_id": None if input.user_id is None else str(input.user_id),
        "session_id": None if input.session_id is None else str(input.session_id),
        "session_ids": [str(s) for s in input.session_ids],
        "run_id": None if input.run_id is None else str(input.run_id),
    }


# `include_usage`: the served fact keys' newest live row per key (the row recall credit
# lands on), its pin and write-time counters, and every live row id of the key so the
# ledger sums cover the session copies too — the copies the read may see: a read bounded
# to an agent, a user, a session, a session set or a run sums only the rows inside those
# bounds (`bounds`: the named agent's own rows, since loom.memory holds no shared row,
# and the fact leg's terms from `user_session_bounds` and `run_bound`), and `copies`
# holds the (agent, user_id, memory id) of each, whose folded rows the key takes: the
# fold stays one count per (agent, user, key), over every session and run. Under
# Postgres the same rows come from the heads (`pg_memory.usage_rows`). `names` is the
# namespace condition the request reads the namespaces under (`label_scope.where`), with
# no version an open publication request lets in: no search serves one.
def _usage_rows_sql(bounds: Sequence[str], names: str) -> str:
    scope = "".join(f" AND {bound}" for bound in bounds)
    return f"""
    SELECT namespace, memory_key,
           groupArray(toString(memory_id)) AS mids,
           groupArray((agent, user_id, toString(memory_id))) AS copies,
           max(pinned) AS pinned,
           max(evidence_count) AS evidence_count,
           max(reinforcement_count) AS reinforcement_base
    FROM loom.memory FINAL
    WHERE org = {{org:String}} AND {names}
      AND memory_key IN {{keys:Array(String)}} AND tombstoned_at IS NULL{scope}
    GROUP BY namespace, memory_key
"""


async def _usage_rows(
    ch: CHClient,
    org: str,
    nss: list[str],
    keys: list[str],
    *,
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    run_id: str | None,
) -> list[dict[str, Any]]:
    """`_usage_rows_sql`'s rows of `keys` in the namespaces `nss`, inside the read's
    agent, user, session, session set and run (each required; None, or an empty set,
    names every one), none of them a version only an open publication request lets the
    reader read (`label_scope.without_requested`)."""
    params: dict[str, Any] = {"org": org, "keys": keys}
    bounds: list[str] = []
    if agent is not None:
        bounds.append("agent = {agent:String}")
        params["agent"] = agent
    bounds += user_session_bounds(user_id, session_id, session_ids, params, alias="")
    bounds += run_bound(run_id, params, alias="")
    names = await label_scope.where(
        params, org=org, targets=nss, table="loom.memory", requested=False
    )
    return await ch.query_all(_usage_rows_sql(bounds, names), params)


# The usage ledger's sums for those ids: a primary-key read on
# (org, namespace, memory_id); `recall` (the bulk of the table) is not summed. Each
# credit counts inside the usage window while it holds its label, and at least zero: a
# retention change can take an over-cancel's put-back and keep its compensations.
_USAGE_COUNTS_SQL = f"""
    SELECT namespace, mid,
           sumIf(credit, event_type = 'used') AS used_count,
           sumIf(credit, event_type = 'used_cited') AS used_cited_count,
           sumIf(credit, event_type = 'harm') AS harm_count,
           sumIf(credit, event_type = 'evidence') AS evidence_count,
           sumIf(credit, event_type = 'acted') AS acted_count
    FROM (
        SELECT namespace, toString(memory_id) AS mid, event_type,
               greatest(sum(event_count), 0) AS credit
        FROM loom.memory_usage_events
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND memory_id IN {{ids:Array(UUID)}}
          AND event_type IN ('used', 'used_cited', 'harm', 'evidence', 'acted')
          AND {USAGE_WINDOW}
        GROUP BY namespace, memory_id, event_type, credited_at
        HAVING {LABEL_KEPT}
    )
    GROUP BY namespace, mid
"""


_USAGE_COUNTERS = ("used_count", "used_cited_count", "harm_count", "evidence_count", "acted_count")


def _blank_usage(h: Any) -> None:
    for name in _USAGE_COUNTERS:
        setattr(h, name, 0)
    h.reinforcement_count = 0
    h.pinned = False


async def _folded_by_key(
    ch: Any, org: str, rows_by_key: dict[tuple[str, str], dict[str, Any]]
) -> dict[tuple[str, str], int]:
    """The largest folded count of each read row's key: each copy of the key the read serves
    (`copies`) takes the folded row of its own memory under the name it is stored in, a
    row of the derived shadow too, and only those rows are read (`reinforcement.fetch_folds`).
    The served copies are the scope's own user's and session's already, so a fold written
    for one of them is that user's too."""
    from server.memory.app.reinforcement import fetch_folds

    copies = {
        (ns, key): [(ns, str(a), str(u), key, str(m)) for a, u, m in r.get("copies") or ()]
        for (ns, key), r in rows_by_key.items()
    }
    folded = await fetch_folds(ch, org=org, keys=[own for held in copies.values() for own in held])
    out: dict[tuple[str, str], int] = {}
    for named, held in copies.items():
        scores = [folded[own].score for own in held if own in folded]
        if scores:
            out[named] = max(scores)
    return out


def _credit_owners(
    rows_by_key: dict[tuple[str, str], dict[str, Any]],
) -> dict[tuple[str, str], tuple[str, str]]:
    """The (namespace, memory_key) of the served row each ledger credit counts for, by the
    (namespace, memory id) the credit was recorded under: every writer records a credit
    under the name its row is stored in, and one id can be live under a target and in its
    shadow, a kept version keeping the shared row's id, so a credit counts for the row of
    its id under its name alone."""
    return {
        (ns, str(mid)): (ns, key)
        for (ns, key), r in rows_by_key.items()
        for mid in r.get("mids") or ()
    }


async def _fill_hit_usage(hits: list[Any], input: Any, namespaces: list[str] | None = None) -> int:
    """Under `include_usage`, every served hit carries its reliance counters —
    `reinforcement_count` (`greatest(folded, write-time base)`, the key's: the largest
    folded count of the copies of the key the read serves, each copy's own under the name
    it is stored in, as the fact leg takes it), `used_count` (an agent's label),
    `used_cited_count` (memory.ask's own credit), `harm_count`, `evidence_count`,
    `acted_count` and `pinned`. Three keyed statements over the served fact keys only; chunk /
    digest / derived hits read 0 / false. A hit's row is the one in the namespace it is stored
    in (`hit_row`), a labelled row's shadow, where the hit names its target. A credit counts
    for the row of its id stored under the name the credit was recorded under
    (`_credit_owners`), so a hit shows only its own copy's credits, and a fold only when it
    was written for a copy the read serves (`_folded_by_key`). Off (the default) this
    touches nothing, so a client that never asked sees its payload unchanged. Fail-open: a
    failed read leaves zeros rather than failing the search."""
    if not bool(getattr(input, "include_usage", False)) or not hits:
        return 0
    for h in hits:
        _blank_usage(h)
    facts = [
        h
        for h in hits
        if (getattr(h, "source", "fact") or "fact") == "fact"
        and not str(getattr(h, "memory_key", "") or "").startswith("chunk:")
        # a governed hit's key also names other rows, whose counters are not its own
        and not getattr(h, "governed", None)
    ]
    if not facts:
        return 0
    idents = [(hit_row(h, input.namespace)[0], str(h.memory_key)) for h in facts]
    nss = sorted({target_of(ns) for ns, _k in idents} | set(namespaces or []))
    keys = sorted({key for _ns, key in idents})
    rows_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    counts_by_key: dict[tuple[str, str], dict[str, int]] = {}
    try:
        ch = get_client()
        scope = _usage_scope(input)
        if pg.enabled():
            rows = await pg_memory.usage_rows(input.org, nss, keys, **scope)
        else:
            rows = await _usage_rows(ch, input.org, nss, keys, **scope)
        for r in rows:
            rows_by_key[(str(r["namespace"]), str(r["memory_key"]))] = r
        key_of_mid = _credit_owners(rows_by_key)
        if key_of_mid:
            counts = await ch.query_all(
                _USAGE_COUNTS_SQL,
                {
                    "org": input.org,
                    "nss": sorted({ns for ns, _m in key_of_mid}),
                    "ids": sorted({m for _ns, m in key_of_mid}),
                    **usage_window_params(),
                },
            )
            for c in counts:
                owner = key_of_mid.get((str(c["namespace"]), str(c["mid"])))
                if owner is None:
                    continue
                acc = counts_by_key.setdefault(owner, dict.fromkeys(_USAGE_COUNTERS, 0))
                for name in _USAGE_COUNTERS:
                    acc[name] += int(c.get(name) or 0)
        folded_by_key = await _folded_by_key(ch, input.org, rows_by_key)
    except Exception as e:  # noqa: BLE001 — counters are additive, never a failure
        degradations.partial("memory.search", "usage_unread", e)
        log.warning("memory.search: include_usage read failed: %s", e)
        return 0
    filled = 0
    for h, ident in zip(facts, idents, strict=True):
        row = rows_by_key.get(ident)
        if row is None:
            continue
        summed = counts_by_key.get(ident) or {}
        for name in _USAGE_COUNTERS:
            setattr(h, name, int(summed.get(name) or 0))
        # The row's counter (its write's +1 credit, or a seeded count) raised to that credit
        # plus the ledger's sum, as every read of loom.memory takes it (`usage_counters`).
        h.evidence_count = max(int(row.get("evidence_count") or 0), 1 + int(h.evidence_count or 0))
        h.reinforcement_count = max(
            int(row.get("reinforcement_base") or 1), folded_by_key.get(ident, 0)
        )
        h.pinned = bool(int(row.get("pinned") or 0))
        filled += 1
    return filled


async def _fill_optional_hit_fields(
    hits: list[Any], input: Any, namespaces: list[str] | None = None
) -> dict[str, int]:
    """The opt-in hit fields — `tags` and the reliance counters — each read only when its flag
    is set; the returned counters land on `retrieval_work`."""
    work: dict[str, int] = {}
    if getattr(input, "include_tags", False):
        work["tags_filled"] = await _fill_hit_tags(hits, input, namespaces, work=work)
    if getattr(input, "include_usage", False):
        work["usage_filled"] = await _fill_hit_usage(hits, input, namespaces)
    return work


async def _fill_hit_tags(
    hits: list[Any],
    input: Any,
    namespaces: list[str] | None = None,
    *,
    work: dict[str, int] | None = None,
) -> int:
    """Under `include_tags`, every served hit carries `tags`. Every leg that serves a fact
    or anchor row (dense, lexical, key-match, anchor, digest descent, tiers) selects the
    row's tags and stamps them on the hit (`_row_tags`). A fact hit without them, a row on
    a page parked without its tags, is point-read here in one statement over the served
    keys only, and stamped when the read tells its row from another writer's under the key
    (`tags_of_hit`); chunk / digest / derived hits read as []. Off (the default) this
    touches nothing, so a client that never asked sees its payload unchanged. Fail-open: a
    failed read leaves [] on the gaps rather than failing the search, and stamps nothing,
    so a scope check still sees the tags as unread (`serve_line.drop_out_of_line`);
    `work["tags_unread"]` counts the fact hits whose tags were not read (a failed read, or
    a row it missed or could not tell apart); a parked page, which reports no work, passes
    no `work`."""
    if not bool(getattr(input, "include_tags", False)) or not hits:
        return 0
    # A hit whose leg read the row's tags (`_row_tags`) needs no
    # point read; only rows no leg stamped are read here.
    gaps = [
        h
        for h in hits
        if getattr(h, "tags", None) is None
        and getattr(h, "_row_tags", None) is None
        and (getattr(h, "source", "fact") or "fact") == "fact"
        and not str(getattr(h, "memory_key", "") or "").startswith("chunk:")
        # loom.shared holds no tags; a read by a governed hit's key would return other rows'
        and not getattr(h, "governed", None)
    ]
    by_key: RowTags = {}
    if gaps:
        nss = sorted(
            {str(getattr(h, "namespace", "") or input.namespace) for h in gaps}
            | set(namespaces or [])
        )
        try:
            by_key = await _read_row_tags(input.org, nss, [str(h.memory_key) for h in gaps])
        except Exception as e:  # noqa: BLE001 — tags are additive, never a failure
            degradations.partial("memory.search", "tags_unread", e)
            log.warning("memory.search: include_tags read failed: %s", e)
            by_key = {}
        unread = 0
        for h in gaps:
            got = tags_of_hit(h, by_key, input.namespace)
            if got is None:
                unread += 1
            else:
                stamp_row_tags(h, got)
        if work is not None:
            work["tags_unread"] = unread
    filled = 0
    for h in hits:
        if getattr(h, "tags", None) is not None:
            continue
        got = getattr(h, "_row_tags", None)
        try:
            h.tags = list(got) if got else []
        except Exception:  # noqa: BLE001 — only a foreign hit type refuses the field
            continue
        if got:
            filled += 1
    return filled


def _get_call(h: Any, input: Any) -> str:
    """The `memory.get` call that reads `h`'s row, or "" for a shared row, whose copy no
    client read reaches by key. memory.get reads the addressed namespace as the caller's
    agent, user '-' and session '-' unless the call names others, and the row of that
    identity wins (`handlers._point_lookup`); its fallback reads the newest row of the key,
    which one key's other writers and sessions can hold. So the call names the row's
    namespace, its agent, and its user and session where they are not '-'. The namespace is
    named even when it is the addressed one: the client that follows the call (an MCP tool,
    a hook) fills a missing one with its own default, which need not be the namespace the
    search addressed. Every MCP toolset lists `agent`, `user_id` and `session_id` on
    `loom_memory_get` (`mcp_tools._with_identity`), so a model can pass what the call
    names."""
    if is_shared_row(h):
        return ""
    who = getattr(h, "_row_identity", None)
    fields = [("memory_key", str(h.memory_key))]
    if ns := str(getattr(h, "namespace", "") or getattr(input, "namespace", "") or ""):
        fields.insert(0, ("namespace", ns))
    if who is not None:
        agent, user_id, session_id = (str(v) for v in who)
        fields.append(("agent", agent))
        fields += [
            (n, v) for n, v in (("user_id", user_id), ("session_id", session_id)) if v != SENTINEL
        ]
    if getattr(input, "as_of", None) is not None or getattr(input, "known_as_of", None) is not None:
        # A historical excerpt must lead back to the revision it quotes.
        fields.append(("version", str(h.version)))
    args = (f"{name}={_call_value(value)}" for name, value in fields)
    return f"memory.get({', '.join(args)})"


# What the text around a call would rewrite in its values: `escape_data` turns `<` and `>`
# into entities, and `one_item` breaks a line at U+0085, U+2028 and U+2029, which JSON
# leaves raw (it escapes every other break `str.splitlines` splits at).
_CALL_REWRITTEN = re.compile("[<>\u0085\u2028\u2029]")


def _call_value(value: str) -> str:
    """`value` as a call names it: a JSON string, so a quote or a backslash stays in it,
    with `_CALL_REWRITTEN` written as `\\uXXXX`, which decodes to the same value. The
    plugins' per-prompt recall writes a call's values the same way (`prompt-recall.mjs`)."""
    text = json.dumps(value, ensure_ascii=False)
    return _CALL_REWRITTEN.sub(lambda m: f"\\u{ord(m[0]):04x}", text)


@dataclass(frozen=True)
class _Copy:
    """A shared row's copy, as a body read returned it (`shared_repo.shared_values`)."""

    namespace: str
    text: str
    version: int
    sha256: str


# (hit, its whole value or None, its cost, the read the value came from: a row of
# loom.memory, a `_Copy`, or None for a governed hit, whose copy the term leg read)
_Bodied = list[tuple[Any, str | None, int, Any]]


async def _expand_unit_bodies(
    hits: list[Any],
    input: Any,
    prefer_entities: list[str] | None = None,
    *,
    checked_page: bool = False,
) -> tuple[int, int, int]:
    """bodies="unit", and "source" before its passages: replace each hit's clip with the
    STORED VALUE, in the order the hits are served (`kinds_first` included), until
    `body_budget_tokens` (len/4) is spent; hits past the budget keep the clip, get
    body_truncated=True and a `next` naming the memory.get that reads that row
    (`_get_call`). A row of loom.memory is read under the identity its hit names. A shared
    row is read from its copy by key (loom.shared, or the shared head under the Postgres
    authority), since a read of its key in loom.memory answers with another row; a governed
    hit carries its whole value already. Past the budget a shared row keeps its clip (a
    governed one is cut to it), and its `next` names no memory.get, which reads no copy
    (`_spend_bodies` says what it names). A record (a row of loom.memory_records) keeps the
    text its leg read from its own row, as a chunk / summary / code hit keeps its excerpt. A
    hit no read answers for keeps its excerpt, marked body_truncated when it is as long as
    the write-time clip; so does a shared copy whose text reads as high, judged by its text
    alone, which still takes its room in the budget. One bulk read per distinct (namespace,
    identity), and one per namespace of shared rows. Fail-open: a read error leaves each hit
    its clip, marked as one no read returned. A pass merged into its parent (the iterative
    retry) reads none: the parent reads every row it serves, and spends its budget on them
    in its own order. Returns (bodies_returned, bodies_elided, tokens_returned)."""
    if (
        (getattr(input, "bodies", "full") or "full") not in ("unit", "source")
        or not hits
        or getattr(input, "_merged_into_parent", False)
    ):
        return (0, 0, 0)
    budget = int(getattr(input, "body_budget_tokens", 4000) or 4000)
    bodied = await _read_bodies(hits, input, prefer_entities, checked_page=checked_page)
    return await _spend_bodies(bodied, budget, input)


async def _read_bodies(
    hits: list[Any],
    input: Any,
    prefer_entities: list[str] | None = None,
    *,
    checked_page: bool = False,
    max_value_chars: int | None = None,
) -> _Bodied:
    """Read each fact's value under its writer's identity, or its own shared copy. A hit
    that names no row and no session is read under the read's own session, or under no
    session (`-`) for a read bounded to none; under a session set alone no one session
    is the read's, so such a hit is not read and keeps its clip."""
    from server.memory.store import Identity, get_many_by_keys
    from server.memory.store import shared as shared_repo

    # The session of a hit that names none; None under a session set alone.
    read_sid = str(input.session_id or "") or (None if input.session_ids else "-")

    def _ns(h: Any) -> str:
        return str(getattr(h, "namespace", "") or input.namespace)

    def _sid(h: Any) -> str | None:
        # The body lives under the session the row was WRITTEN in (the hit carries it). Search
        # fans out across sessions, so a point read under the caller's session misses every row
        # another session wrote — and silently: no body returned, no flag.
        return str(getattr(h, "session_id", "") or "") or read_sid

    def _writer(h: Any) -> tuple[str, str, str, str] | None:
        # Read under the row the hit names; a hit whose leg named none, under the caller's.
        who = getattr(h, "_row_identity", None)
        if who is not None:
            return (_ns(h), *who)
        sid = _sid(h)
        if sid is None:
            return None
        return (_ns(h), str(input.agent or "*"), _reader_user_id(input), sid)

    valued = [h for h in hits if str(getattr(h, "source", "fact") or "fact") in ("fact", "memory")]
    by_writer: dict[tuple[str, str, str, str], list[Any]] = {}
    copies_by_ns: dict[str, set[str]] = {}
    for h in valued:
        if getattr(h, "governed", None):
            continue  # the term leg read its whole value
        if is_shared_row(h):
            copies_by_ns.setdefault(_ns(h), set()).add(str(h.memory_key))
        elif (writer := _writer(h)) is not None:
            by_writer.setdefault(writer, []).append(h)

    # Concurrent reads share one allowance. Check the stored JSON before
    # decoding or hashing it, including the copies in shared namespaces.
    groups = len(by_writer) + len(copies_by_ns)
    share = max_value_chars // groups if groups and max_value_chars is not None else None

    read_many = (
        get_many_by_keys if share is None else partial(get_many_by_keys, max_value_chars=share)
    )

    async def _read(writer: tuple[str, str, str, str], group: list[Any]) -> list[Any]:
        ns, agent, user_id, sid = writer
        try:
            return await read_many(
                Identity(org=input.org, namespace=ns, agent=agent, user_id=user_id, session_id=sid),
                [str(h.memory_key) for h in group],
                scope=request_scope(),
                exclude_high_sensitivity=True,
            )
        except Exception as e:  # noqa: BLE001 — a body read never fails a search
            if share is not None and isinstance(e, TimeoutError):
                return []  # The optional batch exceeded its hydration budget.
            degradations.partial("memory.search", "unit_bodies_unread", e)
            log.debug("unit bodies read failed for %s/%s: %s", ns, sid, e)
            return []

    async def _read_copies(ns: str, keys: set[str]) -> dict[str, _Copy]:
        try:
            got = await shared_repo.shared_values(input.org, ns, sorted(keys))
        except Exception as e:  # noqa: BLE001 — a body read never fails a search
            degradations.partial("memory.search", "unit_bodies_unread", e)
            log.debug("unit bodies shared read failed for %s: %s", ns, e)
            return {}
        out: dict[str, _Copy] = {}
        left = share
        for key, (value, version) in got.items():
            if left is not None:
                if len(value) > left:
                    continue
                left -= len(value)
            try:
                text = _value_text(json.loads(value))
            except ValueError:  # that copy alone is left its clip
                log.debug("unit bodies: the copy of %s in %s does not decode", key, ns)
                continue
            out[key] = _Copy(ns, text, version, live_sha256(None, value))
        return out

    # one read per writer the hits span and per namespace of shared rows, overlapped
    reads, copy_reads = await asyncio.gather(
        asyncio.gather(*(_read(w, group) for w, group in by_writer.items())),
        asyncio.gather(*(_read_copies(ns, keys) for ns, keys in copies_by_ns.items())),
    )
    stored: dict[tuple[str, ...], Any] = {
        (*writer, str(r.memory_key)): r
        for writer, rows in zip(by_writer, reads, strict=True)
        for r in rows
    }
    copies: dict[tuple[str, str], _Copy] = {
        (ns, key): copy
        for ns, got in zip(copies_by_ns, copy_reads, strict=True)
        for key, copy in got.items()
    }

    def _whole(h: Any) -> tuple[str | None, Any]:
        # The whole value the hit is served with the read it came from, or None where no
        # read returned it.
        if getattr(h, "governed", None):
            return str(h.content_excerpt), None
        if is_shared_row(h):
            copy = copies.get((_ns(h), str(h.memory_key)))
            return (None, None) if copy is None else (copy.text, copy)
        writer = _writer(h)
        row = None if writer is None else stored.get((*writer, str(h.memory_key)))
        return (None, None) if row is None else (_value_text(row.value), row)

    # When the query names entities, the budget buys one whole
    # body per cited entity before it buys a second body for any of them — a
    # constraint that cites three earlier steps needs all three, not the top
    # one twice. Output order is untouched; only the spend order changes.
    order = list(hits)
    if prefer_entities:
        first: list[Any] = []
        for ent in prefer_entities:
            el = str(ent).lower()
            for h in hits:
                if h in first:
                    continue
                if el in {str(x).lower() for x in (getattr(h, "entities", None) or [])}:
                    first.append(h)
                    break
        order = first + [h for h in hits if h not in first]
    row_ids = {id(h) for h in valued}
    bodied: _Bodied = []
    for h in order:
        if id(h) in row_ids:
            text, read = _whole(h)
            if (
                (checked_page or (getattr(h, "score_components", None) or {}).get("named_match"))
                and not getattr(h, "governed", None)
                and not _matched_body(h, read)
            ):
                h._body_unconfirmed = True
                text, read = None, None
            bodied.append((h, text, 0 if text is None else max(1, len(text) // 4), read))
    return bodied


def _set_excerpt(hit: Any, text: str, input: Any, *, value: str | None = None) -> None:
    """A summary served short keeps its read call whichever limit cut it first."""
    previous = getattr(hit, "content_excerpt", "")
    if text == previous:
        return
    hit.content_excerpt = text
    if text and getattr(input, "short_summaries", False) and served_by_its_head(hit):
        if getattr(input, "snippet_chars", None) is not None:
            whole = value if value is not None else excerpt_value(previous, hit.memory_key)
            if text == whole:
                return  # Only the key or JSON quoting was removed.
        hit.body_truncated = True
        hit.next = _get_call(hit, input)


def _resolve_dates(hits: list[_MemorySearchHit], input: MemorySearchInput) -> int:
    """Resolve an event day first, then ground any remaining bare relative phrase."""
    from server.memory.domain.reader_dates import ground_hits

    _resolve_relative_words(hits)
    return ground_hits(hits) if _ground_relative_excerpts_enabled(input) else 0


async def _snippet_bodies(hits: list[_MemorySearchHit], input: MemorySearchInput) -> _Bodied:
    """Read clipped hits in rank order, stopping when another clip cannot fit."""
    left = SNIPPET_SCAN_CHARS
    rows: _Bodied = []
    # Limit the keys fetched together even when the store rejects an oversized batch.
    width = 8
    for start in range(0, min(len(hits), SNIPPET_SCAN_CHARS // EXCERPT_LIMIT), width):
        if left < EXCERPT_LIMIT:
            break
        batch = hits[start : start + min(width, left // EXCERPT_LIMIT)]
        for row in await _read_bodies(batch, input, max_value_chars=left):
            text = row[1]
            if text is not None and len(text) <= left:
                left -= len(text)
                rows.append(row)
    return rows


async def _apply_snippets(
    hits: list[_MemorySearchHit],
    input: MemorySearchInput,
    *,
    read_clipped: bool = True,
    dates_resolved: bool = False,
) -> int | None:
    """Fit the served revision, returning the grounded count or None for ordinary bodies."""
    chars = input.snippet_chars
    if chars is None or input.bodies not in ("full", "excerpt"):
        return None
    if input._merged_into_parent:
        return 0  # Keep the clip intact until the parent scores it under its own query.
    terms = recall.query_tokens(input.query)
    eligible = [h for h in hits if not served_whole(h)]
    clipped = [
        h
        for h in eligible
        if (len(h.content_excerpt) >= EXCERPT_LIMIT or h._clipped_before_dates)
        and h._row_identity is not None
        and not h._row_chunk
        and not h.governed
        and (h.version or h._row_version)
    ]
    values: dict[int, str] = {}
    if read_clipped and terms and clipped:
        from server.memory.domain.search_types import hit_row

        for h, text, _, row in await _snippet_bodies(clipped, input):
            if text is None or row.version != (h._row_version or h.version):
                continue
            if not isinstance(row, _Copy):
                ns, key = hit_row(h, input.namespace)
                if identity_key(row) != (input.org, ns, *h._row_identity, key):
                    continue
            # A parked hit keeps the digest but not the guidance head's version.
            # Its own version was checked above.
            served = h._guidance_content_sha256 or h._row_content_sha256
            if served and served != (
                row.sha256 if isinstance(row, _Copy) else row_content_sha256(row)
            ):
                continue
            if not await _copy_reads_high(h, text):
                values[id(h)] = text
    # The anchor belongs to the first relative phrase of the original text.
    # Cutting first could assign it to a later event instead.
    grounded = 0 if dates_resolved else _resolve_dates(hits, input)
    for hit in eligible:
        value = values.get(id(hit))
        if value is not None:
            whole = hit.model_copy(update={"content_excerpt": value})
            _resolve_dates([whole], input)
            value = whole.content_excerpt
        snippet = query_snippet(hit.content_excerpt, terms, chars, value=value, key=hit.memory_key)
        _set_excerpt(hit, snippet, input, value=value)
    return grounded


def _fills(bodied: _Bodied, cap: int) -> set[int]:
    """The id() of each row the spend fills at `cap`: in order, each that fits takes its
    room, a copy that reads as high included."""
    room, filled = cap, set()
    for h, text, cost, _read in bodied:
        if text is not None and cost <= room:
            room -= cost
            filled.add(id(h))
    return filled


async def _copy_reads_high(h: Any, text: str) -> bool:
    """Whether `h` is a shared copy whose text holds a high shape. loom.shared holds no
    label, and the sweep that labels a source row never reaches its copy, so a copy is
    judged by its text: as raw text, as a passage is (`reads_high`), and decoded, as a
    stored value is (`value_reads_high`). Each reads a shape the other misses: the decoded
    reading sees a keyed secret longer than a raw-text pair is read, and the raw one a JSON
    fragment inside a string. Only a copy a fill placed is read, so a fill reads at most its
    budget's characters; the scan reads up to about a second per megabyte, and the loop gets
    a turn before each copy. One copy is one scan, as one passage is: a copy the size of the
    largest budget (128,000 characters) holds the loop up to about 0.13 s."""
    if getattr(h, "governed", None) or not is_shared_row(h):
        return False
    await asyncio.sleep(0)
    return reads_high(text) or value_reads_high(text)


# What a reply holds besides the body a larger budget serves: the hit's other fields, the
# answer's sections and coverage and, over MCP, the reading rule (about 4,300 characters)
# and the summary's own lines.
REPLY_REST_CHARS = 8_000


def _larger_reach(bodied: _Bodied, budget: int) -> set[int]:
    """The id() of each row the fill places at the largest body budget a larger-budget call
    can be served, or none where that is not above `budget`. With no reply budget it is
    `SEARCH_BODY_BUDGET_MAX`. Under one it is, where lower, what the reply budget leaves
    past `REPLY_REST_CHARS`, in tokens, and each body is costed as MCP measures it, its JSON
    with non-ASCII text escaped (`units.reply_chars`; HTTP's measure is never longer), / 4,
    since a body the reply cannot hold is cut again by the transport. An estimate: the rest
    of the reply is not measured, and where it takes more the transport still cuts the
    body."""
    chars = current_budget().chars
    if chars is None:
        return _fills(bodied, SEARCH_BODY_BUDGET_MAX) if SEARCH_BODY_BUDGET_MAX > budget else set()
    largest = min(SEARCH_BODY_BUDGET_MAX, max(chars - REPLY_REST_CHARS, 0) // 4)
    if largest <= budget:
        return set()
    # The escaped cost, quotes included, is never below the body's own, so a body whose own
    # cost passes `largest` cannot be placed and is not measured.
    measured: _Bodied = [
        (h, text, cost if text is None or cost > largest else _escaped_cost(text, cost), read)
        for h, text, cost, read in bodied
    ]
    return _fills(measured, largest)


def _escaped_cost(text: str, cost: int) -> int:
    """`text`'s JSON, non-ASCII escaped and quoted, in tokens, at least its own `cost`."""
    return max(cost, (escaped_len(text) + 2) // 4)


async def _spend_bodies(bodied: _Bodied, budget: int, input: Any) -> tuple[int, int, int]:
    """Serve each body `_fills` places at `budget`, and mark each row it cuts and each row
    no read returned whose clip is as long as the write-time clip. A row cut here names
    the memory.get that reads it, and a shared row cut here names the input's
    `_larger_budget_next` when the same fill at the largest budget (`_larger_reach`) serves
    it whole: places it, and its copy does not read as high. Its `next` is "" otherwise.
    Returns (returned, elided, tokens)."""
    returned = elided = tokens = 0
    served = _fills(bodied, budget)
    pending: list[tuple[Any, str]] = []  # shared rows the budget cut, with their copy
    for h, text, cost, read in bodied:
        if text is not None and id(h) in served and await _copy_reads_high(h, text):
            text = None  # served as a copy no read returned; it keeps the room it took
        if text is None:
            # No read returned the body: say so. A clip that claims to be the whole body is an
            # invisible failure; body_truncated + next make it visible and give the caller the
            # one call that fetches it, where one does.
            if len(str(getattr(h, "content_excerpt", "") or "")) >= EXCERPT_LIMIT:
                h.body_truncated = True
                h.next = _get_call(h, input)
                elided += 1
            continue
        if id(h) in served:
            if getattr(h, "use_guidance", None) is not None and not _guidance_read(h, read):
                h.use_guidance = None  # built on another revision than the body served
            h.content_excerpt = text
            h.body_truncated = False
            _note_served(h, read)
            returned += 1
            tokens += cost
            continue
        h.body_truncated = True
        elided += 1
        if getattr(h, "governed", None):
            h.content_excerpt = build_excerpt(h.content_excerpt)  # it carried its whole value
        if is_shared_row(h):
            pending.append((h, text))
        else:
            h.next = _get_call(h, input)
    if pending:
        reach = _larger_reach(bodied, budget)
        call = getattr(input, "_larger_budget_next", LARGER_BUDGET_NEXT)
        for h, text in pending:
            whole = id(h) in reach and not await _copy_reads_high(h, text)
            h.next = call if whole else ""
    return (returned, elided, tokens)


def _note_served(h: Any, read: Any) -> None:
    """The answer now carries the text of the row `read`, read after the legs: the hit's
    receipt names that row's revision, not the search document's, and a later page serves
    the hit only while its head holds that row's content. A governed hit has no read here:
    the term leg noted the copy its text came from."""
    if isinstance(read, _Copy):
        h._row_version, h._guidance_content_sha256 = read.version, read.sha256
        note_memory(read.namespace, str(h.memory_key), version=read.version, sha256=read.sha256)
    elif read is not None:
        h._row_version = int(getattr(read, "version", 0) or 0)
        h._guidance_content_sha256 = hash_text(getattr(read, "content_sha256", ""))
        note_row(read)


def _revision(read: Any) -> tuple[int, str]:
    if isinstance(read, _Copy):
        return read.version, read.sha256
    return int(getattr(read, "version", 0) or 0), row_content_sha256(read)


def _matched_body(h: Any, read: Any) -> bool:
    """A later read cannot borrow the match or verification of a different body."""
    if read is None:
        return False
    if h._guidance_head_version:
        return _guidance_read(h, read)
    version, digest = _revision(read)
    return version == (h.version or h._row_version) and (
        not is_content_hash(h._row_content_sha256) or h._row_content_sha256 == digest
    )


def _guidance_read(h: Any, read: Any) -> bool:
    """Whether the hit's guidance was built on the revision `read` holds: the head's
    version and content hash, each hash as its store's head read gives it (a copy's hash
    of its value, a loom.memory row's `row_content_sha256`). A governed hit has no read
    here: it carried its whole value, so the text its guidance was built on is served."""
    if read is None:
        return True
    return _revision(read) == (h._guidance_head_version, h._guidance_content_sha256)


def _value_text(v: Any) -> str:
    """A stored value as a body: text as it is, anything else as JSON."""
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)


class _Passage(NamedTuple):
    evidence_id: str
    text: str
    span: tuple[int, int]  # of the fact in the text, (0, 0) when its link carries none
    source_class: str  # the class its evidence row stores, '' for none
    memory_held: bool  # its memory's newest version is an `external` row nobody attested


# The columns of a link the passages read, and the links of the memories' keys under each
# name they can be stored in.
_LINK_COLUMNS = (
    "namespace, memory_key, memory_id AS link_memory, evidence_id, char_start, char_end,"
    " created_at, tombstoned_at IS NOT NULL AS tombstoned"
)
_LINKS_OF_MEMORIES = (
    "org = {org:String} AND namespace IN {linked:Array(String)}"
    " AND memory_key IN (SELECT arrayJoin(arrayMap(m -> m.1, read_memories)))"
)


def _source_links_sql(terms: Sequence[MemoryTerm], in_scope: str) -> str:
    """The live links of the memories `terms` read, oldest first, each with the `name` a hit
    has for its memory and the `namespace` the link is stored in. The innermost query is the
    merge (`named_memories.latest_links_sql`): the latest row of each key and turn, on the
    granules the memories' keys select, with its span and second. The middle query keeps a
    link whose latest row is live and names a memory the terms read, before the outer one
    names it, so the names are copied for those links alone. The memories are read once,
    into `memories`: each memory's key and newest id, then each with its `name` and whether
    its newest version is an `external` row no attestation covers (`memory_held`), since a
    record's class is its own, not that of the memory it cites or of the writer's row it
    stands for. A link opens for each name of its memory stored under a name `homes` pairs
    with the link's (`named_memories.link_names`), since a link holds its memory's id and no
    identity."""
    return f"""
        WITH (
            SELECT (groupUniqArray((memory_key, mid)),
                    groupUniqArray((memory_key, mid, name, held)))
            FROM ({memories_sql(terms, in_scope, named=True, held=True)}
            )
        ) AS memories,
        memories.1 AS read_memories, memories.2 AS memory_names
        SELECT named.3 AS name, named.4 AS memory_held, link.namespace AS namespace,
               toString(link.evidence_id) AS evidence_id,
               link.char_start AS char_start, link.char_end AS char_end
        FROM (
            SELECT namespace, memory_key, link_memory, evidence_id, char_start, char_end,
                   created_at
            FROM ({latest_links_sql(_LINK_COLUMNS, _LINKS_OF_MEMORIES)}
            )
            WHERE NOT tombstoned AND has(read_memories, (memory_key, link_memory))
        ) AS link
        ARRAY JOIN arrayFilter(
            m -> m.1 = link.memory_key AND m.2 = link.link_memory, memory_names
        ) AS named
        WHERE (link.namespace, named.3[1]) IN {{homes:Array(Tuple(String, String))}}
        ORDER BY link.created_at, link.evidence_id
    """


async def _source_passages(hits: list[Any], input: Any) -> dict[tuple[str, ...], _Passage]:
    """The passage of each memory `hits` name, by that name (`memory_name`): the text of its
    oldest link whose evidence row the request's scope admits, a link dated and judged by
    its latest row, as a merge keeps it (`_source_links_sql`), with the class that row
    stores and whether probation holds the memory. A memory is read under the name it is
    stored in, under its target's label scope, and its links and turns under that name
    and, for a shadow, its target's (`named_memories.fill_terms`, `link_names`), the turns
    of every name in one read keyed by name and id. Both reads prune by the names and keys
    alone and judge the rows after, so before the first the request's store figures are
    held back by the scope it reads under (`request_work.withhold_store_parts_under`). The
    links read is sequential with the decision settings (`apart_turns.retire_links`;
    docs/architecture/labels.md)."""
    ch = get_client()
    namespaces = sorted({memory_name(h, input.namespace)[0] for h in hits})
    # Each name a link is stored in, beside the name of a memory it may join.
    homes = sorted({(linked, name) for name in namespaces for linked in link_names(name)})
    params: dict[str, Any] = {
        "org": input.org,
        "linked": sorted({linked for linked, _ in homes}),
        "homes": homes,
    }
    in_scope = scope_and(request_scope(), params)
    by_key, by_id, _ = memory_terms(hits, input, params)
    labels = await label_scope.scope(input.org, sorted({target_of(ns) for ns in namespaces}))
    # No FINAL on either read. The link read picks the latest row of each key and turn
    # itself (`named_memories.latest_links_sql`): measured against FINAL, it reads the same
    # rows and bytes on a key 10,000 memories link, where FINAL takes less memory, and 30%
    # fewer rows and 16% fewer bytes over keys whose links are spread across parts. An
    # evidence row's id is minted per insert, so GROUP BY over it collapses only a tombstone
    # re-insert, which hides the row; measured over the same 8 granules, the evidence read
    # takes 20.28 MiB under FINAL and 2.71 MiB without.
    links_sql = fill_terms(_source_links_sql([*by_key, *by_id], in_scope), labels, params)
    await request_work.withhold_store_parts_under(input.org, labels)
    with sequential_reads(), decision_reads():
        links = await ch.query_all(links_sql, params)
    if not links:
        return {}
    scope_sql = ""
    asked: dict[str, Any] = {"org": input.org}
    if run_id := str(getattr(input, "run_id", "") or ""):
        scope_sql += " AND run_id = {run_id:String}"
        asked["run_id"] = run_id
    # The read scope the hits were served under binds their passages too.
    if getattr(input, "user_id", None) is not None:
        scope_sql += " AND user_id = {uid:String}"
        asked["uid"] = str(input.user_id)
    if getattr(input, "session_id", None) is not None:
        scope_sql += " AND session_id = {sid:String}"
        asked["sid"] = str(input.session_id)
    if sessions := getattr(input, "session_ids", None):
        scope_sql += " AND session_id IN {sessions:Array(String)}"
        asked["sessions"] = list(sessions)
    # Each link's turn under the name the link is stored in or, for a link of a shadow, its
    # target (`link_turns`), so a turn is served only through a link stored beside it or in
    # the shadow of its name.
    turns = [link_turns(str(r["namespace"]), str(r["evidence_id"])) for r in links]
    pairs = sorted({turn for of_link in turns for turn in of_link})
    rows = await ch.query_all(
        f"""
        SELECT namespace, toString(evidence_id) AS eid,
               argMax(content, created_at) AS body,
               argMax(source_class, created_at) AS source_class,
               argMax(tombstoned_at IS NULL, {TIE_TO_TOMBSTONE}) AS live
        FROM loom.memory_evidence
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND (namespace, evidence_id) IN {{pairs:Array(Tuple(String, UUID))}}{scope_sql}
        GROUP BY namespace, evidence_id
        HAVING live
        """,
        {**asked, "nss": sorted({name for name, _ in pairs}), "pairs": pairs},
    )
    # A passage has no sensitivity of its own; one that reads as `high` is not served.
    bodies = {
        (str(r["namespace"]), str(r["eid"])): (
            str(r["body"] or ""),
            str(r.get("source_class") or ""),
        )
        for r in rows
        if not reads_high(str(r["body"] or ""))
    }
    passages: dict[tuple[str, ...], _Passage] = {}
    for r, of_link in zip(links, turns, strict=True):
        eid = str(r["evidence_id"])
        turn = next((t for t in of_link if t in bodies), None)
        text, stored = bodies[turn] if turn else ("", "")
        if text:
            span = (int(r.get("char_start") or 0), int(r.get("char_end") or 0))
            held_memory = bool(r.get("memory_held"))
            passages.setdefault(tuple(r["name"]), _Passage(eid, text, span, stored, held_memory))
    return passages


async def _expand_source_bodies(
    hits: list[Any], input: Any, prefer_entities: list[str] | None = None
) -> tuple[int, int]:
    """bodies="source": a fact hit whose own memory links to a source
    evidence row is served that passage — the trace, the transcript turn, the
    tool output the fact was extracted from — instead of the fact. A shared row
    names a copy, which has no links, and keeps its text. One passage
    per evidence id (the first hit served that links to it; later hits keep
    their fact text), spent against `body_budget_tokens` (len/4) in the order
    served, cited entities' hits first as `_expand_unit_bodies` does. The
    evidence read carries the request's run. Fail-open. A pass merged into its parent
    reads none, as `_expand_unit_bodies`. A hit served its passage names the stricter of
    its own class and the class the evidence row stores (`strictest_of`): the text it
    now shows is that row's. No attestation binds a passage, so the hit names none
    (`verified`), and probation holds it (`is_probationary`) when it held the hit before,
    when the evidence row stores `external`, or when that row stores no class Loom knows
    under an `external` fact or under a memory that is an `external` row nobody attested,
    which a record of another class can cite.
    Returns (passages_served, hits_linked_but_over_budget)."""
    if (
        (getattr(input, "bodies", "full") or "full") != "source"
        or not hits
        or getattr(input, "_merged_into_parent", False)
    ):
        return (0, 0)
    fact_hits = [
        h
        for h in hits
        if str(getattr(h, "source", "fact") or "fact") in ("fact", "memory", "record")
        and not getattr(h, "governed", None)  # it carries the admin's text
        and not getattr(h, "_body_unconfirmed", False)
        and not is_shared_row(h)
        and names_memory(h)
    ]
    if not fact_hits:
        return (0, 0)
    try:
        passages = await _source_passages(fact_hits, input)
    except Exception as e:  # noqa: BLE001 — a body read never fails a search
        degradations.partial("memory.search", "source_bodies_unread", e)
        log.debug("source bodies read failed: %s", e)
        return (0, 0)
    budget = int(getattr(input, "body_budget_tokens", 4000) or 4000)
    order = list(fact_hits)
    if prefer_entities:
        first: list[Any] = []
        for ent in prefer_entities:
            el = str(ent).lower()
            for h in fact_hits:
                if h not in first and el in {
                    str(x).lower() for x in (getattr(h, "entities", None) or [])
                }:
                    first.append(h)
                    break
        order = first + [h for h in fact_hits if h not in first]
    served: set[str] = set()
    spent = n_served = n_over = 0
    span_chars = int(getattr(input, "source_span_chars", 0) or 0)
    for h in order:
        passage = passages.get(memory_name(h, input.namespace))
        if passage is None or passage.evidence_id in served:
            continue
        text = passage.text
        # A capsule around the span the fact came from, when the caller asked for one and the
        # link carries a span.
        cs, ce = passage.span
        if span_chars > 0 and ce > cs and len(text) > span_chars:
            mid = (cs + ce) // 2
            lo = max(0, min(mid - span_chars // 2, len(text) - span_chars))
            text = text[lo : lo + span_chars]
        cost = max(1, len(text) // 4)
        if spent + cost > budget:
            n_over += 1
            continue
        h.content_excerpt = text
        # The hold is read before the class changes. No attestation binds a passage, so
        # the hit names none, and it is held too when the passage's row stores `external`,
        # or no class Loom knows under an `external` fact or a memory probation holds.
        own = str(getattr(h, "source_class", "") or "")
        h._repeats_unattested_external = is_probationary(h) or turn_is_probationary(
            passage.source_class, behind_external=own == "external" or passage.memory_held
        )
        if getattr(h, "_row_fact", None) is None:
            h._row_fact = (
                getattr(h, "memory_type", ""),
                getattr(h, "status", ""),
                own,
                bool(getattr(h, "verified", False)),
            )
        h.verified = False
        h.source_class = strictest_of(own, passage.source_class)
        # served its passage: the `next` the unit step left names nothing to read
        h.body_truncated, h.next = False, ""
        h.score_components = {**(getattr(h, "score_components", {}) or {}), "source_body": 1.0}
        if getattr(h, "use_guidance", None) is not None:
            h.use_guidance = None
        served.add(passage.evidence_id)
        spent += cost
        n_served += 1
    return (n_served, n_over)


def _apply_bodies(hits: list[Any], input: Any) -> int:
    """Apply the request's `bodies` mode in place. "full" is a no-op. "excerpt" clips each
    body to LOOM_MEMORY_SEARCH_EXCERPT_CHARS; a decision or a constraint keeps its stored
    excerpt, because it is read in full, never by its first sentence. "none" blanks
    every body. Under `short_summaries`, a row tagged `kind:summary` is clipped the same
    way under "full" too, marked `body_truncated` with the memory.get that reads its row in
    `next` (`_get_call`): a summary is read by its head. Keys, types and scores are
    untouched, so a caller can still cite and memory.get what it needs. The wire tier of
    the per-hit explanation is decided here too — both are "what a hit carries", on the
    main and the read-your-writes path alike. Returns how many summaries were served
    short."""
    apply_explain_default(hits, input)
    bodies = getattr(input, "bodies", "full") or "full"
    short = bool(getattr(input, "short_summaries", False))
    if (
        bodies in ("full", "excerpt")
        and getattr(input, "snippet_chars", None) is not None
        and input._merged_into_parent
    ):
        return 0
    if bodies in ("unit", "source") or (bodies == "full" and not short) or not hits:
        return 0
    from server.settings import settings as _s

    limit = int(_s.memory_search_excerpt_chars)
    shortened = 0
    for h in hits:
        body = getattr(h, "content_excerpt", "") or ""
        summary = short and served_by_its_head(h)
        if bodies == "none":
            new = ""
        elif served_whole(h):
            new = body
        elif bodies == "excerpt" or summary:
            # The excerpt limit can be smaller than the window the caller requested.
            if getattr(input, "snippet_chars", None) is not None:
                new = query_snippet(body, recall.query_tokens(input.query), limit, key=h.memory_key)
            else:
                new = body if len(body) <= limit else body[: limit - 1] + "…"
        else:
            new = body
        _set_excerpt(h, new, input)
        # a summary the iterative retry's pass clipped is served short here too
        shortened += bool(summary and getattr(h, "body_truncated", False))
    return shortened
