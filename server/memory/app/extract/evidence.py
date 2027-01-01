"""Source-evidence write + memory<->evidence linking for the extract path.

Imports no extract or search handler module, so the extract cluster stays
acyclic.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from server.core.ch import get_client, sequential_reads
from server.core.datetimes import parse_iso_dt
from server.core.naming import shadow_of
from server.memory.app.chunk_projection import message_index_to_evidence_id
from server.memory.app.projection_errors import (
    messages_source_resource_id,
    record_input_projection_failure,
)
from server.memory.app.projection_failures import BELIEF_SOURCES_APART, behind_clickhouse
from server.memory.domain.labels import LabelIds
from server.memory.domain.provenance import repo_from_tags, source_class_for
from server.memory.store import apart_turns, pg_memory, pg_publish
from server.memory.store.rows import IdentityKey
from server.settings import settings

log = logging.getLogger(__name__)

# How a memory's evidence refs were found (`_scoped_evidence_refs`).
SCOPE_CITED = "cited"  # the extractor named the supporting message(s)
SCOPE_LEXICAL = "lexical"  # the server matched the fact to its best message
SCOPE_NONE = "none"  # nothing matched; the whole window is linked

# `loom.memory_belief_sources.support_type` per scope.
SUPPORT_CITED = "extracted_from"
SUPPORT_LEXICAL = "lexical_support"
SUPPORT_WINDOW = "window"

# The lexical fallback links at most this many messages per fact.
_LEXICAL_MAX_MESSAGES = 2


async def _write_source_evidence(
    input: Any,
    msgs: list[dict[str, str]],
    *,
    observation_date: str | None = None,
) -> list[str]:
    """Persist one evidence row per source message.

    `observed_at` is the day the turn was said: the message's own `timestamp` when it carries
    one, else the request's `observation_date` (the bench and any client replaying history
    send the session's date there), and only when neither is known the write time. Stamping
    replayed history with the ingest time would blind `memory.recall` by time and any dated
    reading of a raw turn.
    """

    from server.memory.app.evidence import EvidenceInput, write_evidence_rows
    from server.memory.app.provenance import session_owner

    if not msgs:
        return []
    source_resource_id = messages_source_resource_id(input)
    # The request's person or token; on a deferred replay, the owner stored at enqueue.
    writer = session_owner()
    session_day = parse_iso_dt(observation_date) if observation_date else None
    # The checkout's repository, so session search can keep to it.
    repo = repo_from_tags(input.extra_tags)
    # The turns take the class the request's facts do: its downgrade, else `extracted`.
    source_class = source_class_for(default="extracted", requested=input.source_class)
    rows = await write_evidence_rows(
        [
            EvidenceInput(
                org=input.org,
                namespace=input.namespace,
                agent=input.agent,
                user_id=input.user_id,
                session_id=input.session_id,
                run_id=getattr(input, "run_id", "-") or "-",
                source_type="message",
                role=str(msg.get("role") or "user"),
                actor=str(msg.get("role") or "user"),
                content=str(msg.get("content") or ""),
                source_resource_id=source_resource_id,
                # A timestamped message is evidence of that moment, not of the write.
                observed_at=parse_iso_dt(msg.get("timestamp")) or session_day,
                metadata={
                    "operation": "memory.set_from_messages",
                    "index": idx,
                    **({"repo": repo} if repo else {}),
                    # The turn's msg_id names it in the thread the row's session_id names.
                    **({"msg_id": msg["msg_id"]} if msg.get("msg_id") else {}),
                },
                writer=writer,
                source_class=source_class,
            )
            for idx, msg in enumerate(msgs)
            if str(msg.get("content") or "").strip()
        ],
    )
    return [row.evidence_id for row in rows]


async def _written_links(ch: Any, input: Any, memory_keys: list[str]) -> list[tuple[str, str]]:
    """(memory_key, memory_id) of each of `memory_keys` this request's identity wrote."""
    # The rows were inserted moments ago by this request. On shared-storage replicas a plain
    # read can land on a replica that has not seen them yet and return nothing, silently
    # linking nothing (22% of the facts of a whole-session conversation re-ingest ended up with
    # evidence rows and no links). Read with the write's consistency, and count what still
    # fails to resolve.
    with sequential_reads():
        rows = await ch.query_all(
            """
            SELECT memory_key, toString(memory_id) AS memory_id
            FROM loom.memory FINAL
            WHERE org = {org:String}
              AND namespace = {ns:String}
              AND agent = {agent:String}
              AND user_id = {uid:String}
              AND session_id = {sid:String}
              AND memory_key IN {keys:Array(String)}
              AND tombstoned_at IS NULL
            """,
            params={
                "org": input.org,
                "ns": input.namespace,
                "agent": input.agent,
                "uid": input.user_id,
                "sid": input.session_id,
                "keys": memory_keys,
            },
        )
    links = [
        (str(row["memory_key"]), str(row["memory_id"])) for row in rows if row.get("memory_id")
    ]
    missing = set(memory_keys) - {memory_key for memory_key, _memory_id in links}
    if missing:
        from server.memory.app.drops import record_drop

        log.warning(
            "evidence link: %d of %d written memories not readable after write (ns=%s); "
            "their links are not written",
            len(missing),
            len(memory_keys),
            input.namespace,
        )
        record_drop(
            input.org, input.namespace, "evidence.link", "unresolved_after_write", n=len(missing)
        )
    return links


class ApartLink(NamedTuple):
    """A row a capture stored apart for its label, linked by its id."""

    memory_key: str
    memory_id: str
    # The user it is stored under.
    user_id: str
    # The version the write stored.
    version: int
    # That version's (label_set_id, reach_removed); None when the write did not answer them.
    label: LabelIds | None


async def _link_written_memories_to_evidence(
    input: Any,
    memory_keys: list[str],
    evidence_ids: list[str],
    *,
    evidence_ids_by_memory_key: dict[str, list[str]] | None = None,
    evidence_refs_by_memory_key: dict[str, list[tuple[str, int, int]]] | None = None,
    evidence_scope_by_memory_key: dict[str, str] | None = None,
    known_links: Sequence[tuple[str, str]] = (),
    apart_links: Sequence[ApartLink] = (),
) -> int:
    """Best-effort source links from written memories to evidence rows.

    ``evidence_scope_by_memory_key`` (from `_scoped_evidence_refs`) labels
    how each memory's refs were found; it selects the ``support_type`` the
    link rows are written under: ``extracted_from`` when the extractor cited
    the message, ``lexical_support`` when the server picked the best-matching
    message, ``window`` when nothing matched and the whole window is linked.

    ``known_links`` are ``(memory_key, memory_id)`` pairs linked as they are: the
    memories this request adopted, which belong to another session, so the
    identity-scoped read below cannot find them. ``apart_links`` are the rows stored apart
    for their label (`ApartLink`, `_link_apart`).
    """

    if not (memory_keys or known_links or apart_links) or not evidence_ids:
        return 0
    ch = get_client()
    scoped: dict[str, Any] = {
        "evidence_ids_by_memory_key": evidence_ids_by_memory_key,
        "evidence_refs_by_memory_key": evidence_refs_by_memory_key,
        "evidence_scope_by_memory_key": evidence_scope_by_memory_key,
    }
    # First: a failed link of a row stored apart is recorded here, and the call goes on.
    linked = await _link_apart(ch, input, apart_links, evidence_ids, scoped)
    links = await _written_links(ch, input, memory_keys) if memory_keys else []
    if pairs := [*links, *known_links]:
        linked += await _link_pairs(ch, input.org, input.namespace, pairs, evidence_ids, **scoped)
    return linked


async def _link_apart(
    ch: Any,
    input: Any,
    apart_links: Sequence[ApartLink],
    evidence_ids: list[str],
    scoped: dict[str, Any],
) -> int:
    """The links of the rows stored apart for their label (`ApartLink`), keyed under the
    target's derived shadow (`labels.store_namespace`), as a user erasure, its census and
    search key a row's links by the namespace the row is in. Once written, each row is
    read again and the links of a row whose head no longer stands for the version the
    write stored, under its label, are retired (`evidence.unlink_moved`): the turns were
    stored under that label, and a later version under another may admit other readers (a
    declassification's). A failed write or recheck retires the call's links of those rows
    up to the first retirement that fails (`_retire_own`), since a recheck that did not
    run leaves no link known to stand. It is recorded for the repair loop
    (`BELIEF_SOURCES_APART`) under that shadow and under each user the rows are stored
    under, naming their ids and what the write stored of each, the version and its label
    columns: a retry links those rows alone, not another user's row of the same key, and
    only while each stands for that version, to the turns and spans the call would have
    linked it to; that user's erasure finds the record. Under the Postgres authority a row
    is linked only once ClickHouse's head of its key is at the version stored
    (`projection_failures.behind_clickhouse`): ClickHouse may still hold an older version,
    under the same id and another label, and the readers judge the row's links by
    ClickHouse's copy. The call waits a bounded time for the publication of the rows it is
    behind on (`_behind_once_due`), links those published by then and records the rest for
    that repair. Those reads, the links, the recheck, the retirement, the log line and the
    records run as private work (`labels.privately`): which rows ClickHouse holds can turn
    on versions the call is not served."""
    from server.memory.app.evidence import unlink_moved
    from server.memory.app.labels import privately

    if not apart_links:
        return 0
    shadow = shadow_of(input.namespace)
    # What each row was stored at: the newest version, for a key the call wrote twice.
    stored: dict[str, tuple[str, int, LabelIds | None]] = {}
    for link in apart_links:
        if link.memory_id not in stored or link.version > stored[link.memory_id][1]:
            stored[link.memory_id] = (link.memory_key, link.version, link.label)
    # Each row's identity in the shadow, as the write stores it, at the version stored.
    versions = {
        mid: (
            (input.org, shadow, input.agent, _user_of(apart_links, mid), input.session_id, key),
            version,
        )
        for mid, (key, version, _) in stored.items()
    }
    with privately(True):
        try:
            waiting = await _behind_once_due(versions, ch=ch)
            ready = {mid: row for mid, row in stored.items() if mid not in waiting}
            linked = 0
            if ready:
                pairs = [
                    (link.memory_key, link.memory_id)
                    for link in apart_links
                    if link.memory_id in ready
                ]
                linked = await _link_pairs(ch, input.org, shadow, pairs, evidence_ids, **scoped)
                await unlink_moved(input.org, shadow, ready, evidence_ids, ch=ch)
            if waiting:
                behind = [link for link in apart_links if link.memory_id in waiting]
                await _record_apart(input, behind, stored, evidence_ids, scoped, _BEHIND)
            return linked
        except Exception as e:  # noqa: BLE001 — a projection; the write stands
            log.warning("memory_belief_sources link of rows stored apart failed (non-fatal): %s", e)
            await _retire_own(ch, input.org, shadow, stored, evidence_ids)
            await _record_apart(input, apart_links, stored, evidence_ids, scoped, e)
            return 0


# The error a row recorded for the repair since ClickHouse does not hold its version yet.
_BEHIND = "a row stored apart is not in ClickHouse at the version stored yet"


async def _behind_once_due(versions: Mapping[str, tuple[IdentityKey, int]], *, ch: Any) -> set[str]:
    """The ids among `versions` whose key ClickHouse still holds behind the version stored,
    or holds no row for (`behind_clickhouse`), once the publication lanes have had the time
    to publish the call's writes. A write alone answers at its commit
    (`pg_publish.publish(wait=False)`), and its delivery comes due `pg_memory.DUE_AFTER_S`
    after its transaction began, for the next lane pass (`LOOM_PG_PUBLISH_INTERVAL_MS`) to
    send. So the read is sent again for the rows still behind, `pg_publish.POLL_S` apart for
    two lane passes, then twice as long after each read up to a pass, as a writer waits for
    its commit (`pg_publish._published`), until `DUE_AFTER_S` and two lane passes have
    passed since the first read. With LOOM_PG_DELIVERY_ENABLED off no lane publishes them,
    and the first read answers."""
    waiting = await behind_clickhouse(versions, ch=ch)
    if not waiting or not settings.pg_delivery_enabled:
        return waiting
    interval = max(pg_publish.POLL_S, settings.pg_publish_interval_ms / 1000)
    first = time.monotonic()
    deadline, slow_from = first + pg_memory.DUE_AFTER_S + 2 * interval, first + 2 * interval
    pause = pg_publish.POLL_S
    while waiting and (now := time.monotonic()) < deadline:
        if now >= slow_from:
            pause = min(2 * pause, interval)
        await asyncio.sleep(min(pause, deadline - now))
        waiting = await behind_clickhouse({mid: versions[mid] for mid in waiting}, ch=ch)
    return waiting


def _user_of(apart_links: Sequence[ApartLink], memory_id: str) -> str:
    """The user the row `memory_id` is stored under."""
    return next(link.user_id for link in apart_links if link.memory_id == memory_id)


async def _record_apart(
    input: Any,
    apart_links: Sequence[ApartLink],
    stored: Mapping[str, tuple[str, int, LabelIds | None]],
    evidence_ids: list[str],
    scoped: dict[str, Any],
    error: BaseException | str,
) -> None:
    """The `BELIEF_SOURCES_APART` failures of the rows `apart_links` names, one for each
    user they are stored under, in the target's derived shadow: their keys, ids, the
    version stored of each (`stored`) and the turns and spans the call links each to
    (`_row_links` under `scoped`), by which the repair links them."""
    by_user: dict[str, list[tuple[str, str]]] = {}
    for link in apart_links:
        row = (link.memory_key, link.memory_id)
        if row not in by_user.setdefault(link.user_id, []):
            by_user[link.user_id].append(row)
    for user_id, rows in by_user.items():
        await record_input_projection_failure(
            input,
            projection=BELIEF_SOURCES_APART,
            error=error,
            memory_keys=[key for key, _ in rows],
            payload={
                "evidence_ids": evidence_ids,
                "memory_ids": [mid for _, mid in rows],
                "versions": {mid: _stored_entry(*stored[mid][1:]) for _, mid in rows},
                "links": {mid: _links_entry(key, evidence_ids, scoped) for key, mid in rows},
            },
            namespace=shadow_of(input.namespace),
            user_id=user_id,
        )


async def _retire_own(
    ch: Any,
    org: str,
    shadow: str,
    stored: Mapping[str, tuple[str, int, LabelIds | None]],
    evidence_ids: list[str],
) -> None:
    """Retire the call's links (`evidence_ids`) of each row it stored apart in `shadow`, up
    to the first retirement that fails: the repair the call records next names every row,
    reads each again and retires those links of a row that no longer stands
    (`projection_failures._retry_apart_links`)."""
    try:
        for memory_id, (key, _, _) in sorted(stored.items()):
            await apart_turns.retire_links(org, shadow, key, memory_id, only=evidence_ids, ch=ch)
    except Exception as e:  # noqa: BLE001 — the repair recorded next retires them
        log.warning("retirement of a capture's unchecked links failed (repaired): %s", e)


def _stored_entry(version: int, label: LabelIds | None) -> dict[str, Any]:
    """What a `BELIEF_SOURCES_APART` failure records of a row stored apart: its version
    and, when the write answered them, that version's `label_set_id` and `reach_removed`,
    by which the repair tells whether a later version still stands for it."""
    if label is None:
        return {"version": version}
    return {"version": version, "label_set_id": label[0], "reach_removed": list(label[1])}


def _links_entry(key: str, evidence_ids: list[str], scoped: dict[str, Any]) -> dict[str, Any]:
    """What a `BELIEF_SOURCES_APART` failure records of the links of a row of `key`: the
    support type and the `[evidence_id, char_start, char_end]` refs the call links it to."""
    support, refs = _row_links(key, evidence_ids, **scoped)
    return {"support_type": support, "refs": [list(ref) for ref in refs]}


def _row_links(
    memory_key: str,
    evidence_ids: list[str],
    *,
    evidence_ids_by_memory_key: dict[str, list[str]] | None,
    evidence_refs_by_memory_key: dict[str, list[tuple[str, int, int]]] | None,
    evidence_scope_by_memory_key: dict[str, str] | None,
) -> tuple[str, list[tuple[str, int, int]]]:
    """The support type and `(evidence_id, char_start, char_end)` refs `_link_pairs` links a
    row of `memory_key` to: with scoped refs, its own cited or lexical refs, else every turn
    under `window`; without them, its own turns, else every turn, under `extracted_from`
    with no span."""
    if evidence_refs_by_memory_key:
        refs = evidence_refs_by_memory_key.get(memory_key)
        if not refs:
            return SUPPORT_WINDOW, [(eid, 0, 0) for eid in evidence_ids]
        lexical = (evidence_scope_by_memory_key or {}).get(memory_key) == SCOPE_LEXICAL
        return (SUPPORT_LEXICAL if lexical else SUPPORT_CITED), list(refs)
    own = (evidence_ids_by_memory_key or {}).get(memory_key) or evidence_ids
    return "extracted_from", [(eid, 0, 0) for eid in own]


async def _link_pairs(
    ch: Any,
    org: str,
    namespace: str,
    links: list[tuple[str, str]],
    evidence_ids: list[str],
    *,
    evidence_ids_by_memory_key: dict[str, list[str]] | None,
    evidence_refs_by_memory_key: dict[str, list[tuple[str, int, int]]] | None,
    evidence_scope_by_memory_key: dict[str, str] | None,
) -> int:
    """`_link_written_memories_to_evidence`'s links of the `(memory_key, memory_id)` pairs
    `links`, keyed under `namespace`; the number of links written."""
    from server.memory.app.evidence import link_belief_sources

    scoped: dict[str, Any] = {
        "evidence_ids_by_memory_key": evidence_ids_by_memory_key,
        "evidence_refs_by_memory_key": evidence_refs_by_memory_key,
        "evidence_scope_by_memory_key": evidence_scope_by_memory_key,
    }
    if evidence_refs_by_memory_key:
        # Scoped refs (cited by the extractor, or the lexical fallback) link one memory to the
        # one to three messages that support it. Only a memory with no refs at all links the
        # whole window, under its own support_type, so the share of window-scoped links is
        # readable from the table. The LLM often omits source indices, so without the lexical
        # fallback most links would be whole-window links with a (0,0) span.
        by_support: dict[str, list[tuple[str, str]]] = {}
        for memory_key, memory_id in links:
            support, _ = _row_links(memory_key, evidence_ids, **scoped)
            by_support.setdefault(support, []).append((memory_key, memory_id))
        linked = 0
        for support, scoped_links in by_support.items():
            await link_belief_sources(
                org=org,
                namespace=namespace,
                memory_links=scoped_links,
                evidence_ids=evidence_ids,
                evidence_spans_by_memory_key=(
                    evidence_refs_by_memory_key if support != SUPPORT_WINDOW else None
                ),
                support_type=support,
                ch=ch,
            )
            linked += sum(
                len(evidence_refs_by_memory_key.get(memory_key) or evidence_ids)
                for memory_key, _memory_id in scoped_links
            )
        return linked

    linked = 0
    grouped_links: dict[tuple[str, ...], list[tuple[str, str]]] = {}
    for memory_key, memory_id in links:
        _, refs = _row_links(memory_key, evidence_ids, **scoped)
        scoped_evidence_ids = [eid for eid, _, _ in refs]
        if not scoped_evidence_ids:
            continue
        grouped_links.setdefault(tuple(scoped_evidence_ids), []).append((memory_key, memory_id))
    for group_evidence_ids, scoped_links in grouped_links.items():
        await link_belief_sources(
            org=org,
            namespace=namespace,
            memory_links=scoped_links,
            evidence_ids=list(group_evidence_ids),
            support_type="extracted_from",
            ch=ch,
        )
        linked += len(scoped_links) * len(group_evidence_ids)
    return linked


def _evidence_ids_by_memory_key(
    msgs: list[dict[str, str]],
    facts: list[dict[str, Any]],
    evidence_ids: list[str],
) -> dict[str, list[str]]:
    """Build per-memory evidence links from extractor source indices."""

    evidence_by_index = message_index_to_evidence_id(msgs, evidence_ids)
    if not evidence_by_index:
        return {}
    out: dict[str, list[str]] = {}
    for fact in facts:
        key = str(fact.get("key") or fact.get("memory_key") or "").strip()
        if not key:
            continue
        raw_indices = fact.get("source_message_indices") or []
        if not isinstance(raw_indices, list):
            continue
        scoped_ids: list[str] = []
        seen_ids: set[str] = set()
        for idx_raw in raw_indices:
            try:
                idx = int(idx_raw)
            except (TypeError, ValueError):
                continue
            evidence_id = evidence_by_index.get(idx)
            if evidence_id and evidence_id not in seen_ids:
                seen_ids.add(evidence_id)
                scoped_ids.append(evidence_id)
        if scoped_ids:
            out[key] = scoped_ids
    return out


def _best_support_span(content: str, fact: dict[str, Any]) -> tuple[int, int]:
    """Return a best-effort support span for one extracted fact.

    The extractor emits source message indices but not character offsets. Use
    exact value/entity/key matches when possible, then fall back to the shortest
    sentence containing relevant terms, and finally link the full message.
    """

    if not content:
        return (0, 0)
    candidates: list[str] = []
    value = str(fact.get("value") or "").strip()
    if value:
        candidates.append(value)
    key = str(fact.get("key") or fact.get("memory_key") or "").strip()
    if key:
        candidates.append(key.replace("_", " "))
        candidates.append(key)
    for ent in list(fact.get("entities") or []):
        ent_text = str(ent).strip()
        if ent_text:
            candidates.append(ent_text)

    content_lc = content.lower()
    for term in candidates:
        term = " ".join(str(term).split())
        if len(term) < 3 or len(term) > 240:
            continue
        idx = content_lc.find(term.lower())
        if idx >= 0:
            return (idx, idx + len(term))

    term_tokens: set[str] = set()
    for term in candidates:
        cur: list[str] = []
        for ch in str(term).lower():
            if ch.isalnum():
                cur.append(ch)
            else:
                if len(cur) >= 4:
                    term_tokens.add("".join(cur))
                cur = []
        if len(cur) >= 4:
            term_tokens.add("".join(cur))
    if term_tokens:
        # Split into sentence spans (each terminator ends one; trailing text
        # is its own), then keep the highest-scoring, shortest-on-tie span.
        spans: list[tuple[int, int]] = []
        start = 0
        for idx, ch in enumerate(content):
            if ch in ".!?\n":
                spans.append((start, idx + 1))
                start = idx + 1
        if start < len(content):
            spans.append((start, len(content)))

        best: tuple[int, int, int] | None = None
        for s, e in spans:
            score = sum(1 for token in term_tokens if token in content[s:e].lower())
            if score and (
                best is None or score > best[0] or (score == best[0] and e - s < best[2] - best[1])
            ):
                best = (score, s, e)
        if best is not None:
            return (max(0, best[1]), max(0, best[2]))

    return (0, len(content))


def _evidence_refs_by_memory_key(
    msgs: list[dict[str, str]],
    facts: list[dict[str, Any]],
    evidence_ids: list[str],
) -> dict[str, list[tuple[str, int, int]]]:
    """Build per-memory evidence refs with best-effort source spans."""

    evidence_by_index = message_index_to_evidence_id(msgs, evidence_ids)
    if not evidence_by_index:
        return {}
    out: dict[str, list[tuple[str, int, int]]] = {}
    for fact in facts:
        key = str(fact.get("key") or fact.get("memory_key") or "").strip()
        if not key:
            continue
        raw_indices = fact.get("source_message_indices") or []
        if not isinstance(raw_indices, list):
            continue
        scoped_refs: list[tuple[str, int, int]] = []
        seen: set[tuple[str, int, int]] = set()
        for idx_raw in raw_indices:
            try:
                idx = int(idx_raw)
            except (TypeError, ValueError):
                continue
            evidence_id = evidence_by_index.get(idx)
            if not evidence_id:
                continue
            content = str((msgs[idx] or {}).get("content") or "")
            start, end = _best_support_span(content, fact)
            ref = (evidence_id, start, end)
            if ref in seen:
                continue
            seen.add(ref)
            scoped_refs.append(ref)
        if scoped_refs:
            out[key] = scoped_refs
    return out


def _fact_terms(fact: dict[str, Any]) -> tuple[list[str], set[str]]:
    """Phrases and word tokens that describe one fact, for lexical support."""

    phrases: list[str] = []
    value = str(fact.get("value") or "").strip()
    if value:
        phrases.append(value)
    key = str(fact.get("key") or fact.get("memory_key") or "").strip()
    if key:
        phrases.append(key.replace("_", " "))
    for ent in list(fact.get("entities") or []):
        ent_text = str(ent).strip()
        if ent_text:
            phrases.append(ent_text)
    tokens: set[str] = set()
    for phrase in phrases:
        cur: list[str] = []
        for ch in phrase.lower():
            if ch.isalnum():
                cur.append(ch)
            else:
                if len(cur) >= 4:
                    tokens.add("".join(cur))
                cur = []
        if len(cur) >= 4:
            tokens.add("".join(cur))
    return phrases, tokens


def _lexical_support_scores(
    msgs: list[dict[str, str]],
    fact: dict[str, Any],
) -> list[tuple[int, int]]:
    """Score every non-empty message as support for `fact`.

    Returns ``[(score, index), ...]`` sorted best first, zero-score messages
    omitted. An exact entity or key phrase found in the message outranks any
    token overlap; otherwise the score is the number of distinct fact tokens
    (4+ chars) the message contains. Ties keep message order, so the earlier
    turn wins when two messages match equally.
    """

    phrases, tokens = _fact_terms(fact)
    exact = [
        " ".join(p.split()).lower()
        for p in phrases[1:]  # entities and the key; the value is rarely verbatim
        if 3 <= len(p) <= 120
    ]
    scored: list[tuple[int, int]] = []
    for idx, msg in enumerate(msgs):
        content = str(msg.get("content") or "")
        if not content.strip():
            continue
        content_lc = content.lower()
        score = sum(1 for tok in tokens if tok in content_lc)
        if any(term in content_lc for term in exact):
            score += 100
        if score > 0:
            scored.append((score, idx))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return scored


def _scoped_evidence_refs(
    msgs: list[dict[str, str]],
    facts: list[dict[str, Any]],
    evidence_ids: list[str],
) -> tuple[dict[str, list[tuple[str, int, int]]], dict[str, str]]:
    """Per-memory evidence refs plus how each was found.

    Cited indices from the extractor win (`_evidence_refs_by_memory_key`).
    A fact the extractor did not cite is matched to its best one or two
    messages lexically (`_lexical_support_scores`), with a best-effort span.
    A fact nothing matches gets no refs and the ``none`` scope; the caller
    links the whole window for it under its own support_type.

    Returns ``(refs_by_key, scope_by_key)`` where scope is one of
    SCOPE_CITED / SCOPE_LEXICAL / SCOPE_NONE. Keys without a usable
    ``key`` are skipped, as in the cited path.
    """

    refs = _evidence_refs_by_memory_key(msgs, facts, evidence_ids)
    scope: dict[str, str] = {key: SCOPE_CITED for key in refs}
    evidence_by_index = message_index_to_evidence_id(msgs, evidence_ids)
    if not evidence_by_index:
        return refs, scope
    for fact in facts:
        key = str(fact.get("key") or fact.get("memory_key") or "").strip()
        if not key or key in refs:
            continue
        picked: list[tuple[str, int, int]] = []
        scored = _lexical_support_scores(msgs, fact)
        top = scored[0][0] if scored else 0
        for score, idx in scored:
            # A second message only rides along when it matches as well as
            # the first; a weaker runner-up is noise.
            if picked and score < top:
                break
            evidence_id = evidence_by_index.get(idx)
            if not evidence_id:
                continue
            content = str((msgs[idx] or {}).get("content") or "")
            start, end = _best_support_span(content, fact)
            picked.append((evidence_id, start, end))
            if len(picked) >= _LEXICAL_MAX_MESSAGES:
                break
        if picked:
            refs[key] = picked
            scope[key] = SCOPE_LEXICAL
        else:
            scope[key] = SCOPE_NONE
    return refs, scope
