"""The replay of an `entity_edges` failure: the observation of the write that failed, of
the pairs its rows still declare.

A later write can declare other entities for the text a row already holds. The row then
keeps its id and its value's hash, so the test that it still holds its value admits the old
entries, and the links the declaration would have removed (`drop_redeclared_links`) were not
in yet. The failure therefore keeps the list each row stored (`EDGES_STORED_LISTS`), and
the replay compares it with the list the row holds now."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import timedelta
from typing import Any

from server.core.ch import decision_reads
from server.core.datetimes import parse_iso_dt
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetResult
from server.memory.app import projections
from server.memory.app.projection_errors import (
    EDGES_LINKED_PAIRS,
    EDGES_STORED_LISTS,
    EDGES_WRITE_TOKEN,
    EDGES_WRITTEN_AT,
    ProjectionScope,
)
from server.memory.domain.entity_sentinels import public_entities
from server.memory.domain.graph_quality import canonical_entity_text
from server.memory.store import edge_row_links
from server.memory.store.rows import MemoryRow, version_time

Pair = tuple[str, str]
# (memory_id, content_sha256)
Value = tuple[str, str]


async def replay_edges(
    input: MemoryBulkSetInput,
    results: list[_BulkSetResult],
    payload: Mapping[str, Any],
    *,
    ch: Any,
    dedup_token: str,
) -> None:
    """Write the edges of `input`'s entries, whose rows hold their values, as the failed
    write would have: under its token and at its time, so a pair is observed once. Left out
    are the pairs a row's later declaration does not make, and those a later write already
    observed for the value. A failure recorded without the token, the time or the lists
    replays every entry whole, under its own id (`dedup_token`)."""
    written_at = parse_iso_dt(payload.get(EDGES_WRITTEN_AT))
    stored = _stored_lists(payload)
    rows = {
        (r.memory_id, projections.value_sha256(e)): (e, r)
        for e, r in zip(input.entries, results, strict=True)
    }
    with decision_reads():
        heads = await _heads(input, rows, stored, ch=ch)
        left_out = {
            value[0]: {
                pair
                for pair in projections.edge_pairs(rows[value][0])
                if not set(pair) <= _nodes(head)
            }
            for value, head in heads.items()
            if redeclared(stored[value], head)
        }
        if written_at is not None:
            for memory_id, _sha, a, b in await edge_row_links.links_seen_after(
                ch,
                org=input.org,
                namespace=input.namespace,
                values=[value for value in rows if value[0]],
                after=written_at,
            ):
                left_out.setdefault(memory_id, set()).add((a, b))
    await projections.write_entity_edges(
        input,
        results,
        ch=ch,
        dedup_token=str(payload.get(EDGES_WRITE_TOKEN) or dedup_token),
        written_at=written_at,
        linked={(a, b) for a, b in payload.get(EDGES_LINKED_PAIRS) or ()},
        left_out=left_out,
    )
    await _drop_undeclared(input, rows, stored, ch=ch)


def redeclared(stored: Mapping[str, Any], head: MemoryRow) -> bool:
    """Whether a write since declared another entity list for the value `head` holds than
    the one `stored` with it. Not the entity worker's tags: it fills only an empty list,
    in a later copy of the row that keeps the row's `updated_at`."""
    if set(stored["entities"]) == set(head.entities or ()):
        return False
    if stored["entities"] or head.updated_at is None:
        return True
    edited = head.updated_at.replace(tzinfo=None, microsecond=0)
    # A write draws its version before it stamps `updated_at`, the worker's copy after.
    copied = version_time(head.version) >= edited + timedelta(seconds=1)
    return not (copied and edited == parse_iso_dt(str(stored["updated_at"])[:19]))


def _nodes(head: MemoryRow) -> set[str]:
    return {c for e in public_entities(head.entities) if (c := canonical_entity_text(e))}


def _stored_lists(payload: Mapping[str, Any]) -> dict[Value, Mapping[str, Any]]:
    return {
        (str(s["memory_id"]), str(s["content_sha256"])): s
        for s in payload.get(EDGES_STORED_LISTS) or ()
    }


async def _heads(
    input: MemoryBulkSetInput,
    rows: Mapping[Value, tuple[Any, _BulkSetResult]],
    stored: Collection[Value],
    *,
    ch: Any,
) -> dict[Value, MemoryRow]:
    """The head of each row of `rows` whose stored list the failure kept, by value: absent
    when the row holds another value by now."""
    import server.memory.store as memory_repo

    identity = (input.org, input.namespace, input.agent, input.user_id, input.session_id)
    keys = {value: (*identity, r.memory_key) for value, (_e, r) in rows.items() if value in stored}
    if not keys:
        return {}
    heads = await memory_repo.memory_rows_by_identity_keys(
        sorted(set(keys.values())), ch=ch, sequential=True
    )
    return {
        value: head
        for value, key in keys.items()
        if (head := heads.get(key)) is not None
        and (str(head.memory_id), str(head.content_sha256)) == value
    }


async def _drop_undeclared(
    input: MemoryBulkSetInput,
    rows: Mapping[Value, tuple[Any, _BulkSetResult]],
    stored: Mapping[Value, Mapping[str, Any]],
    *,
    ch: Any,
) -> None:
    """A declaration that ran while the replay wrote found none of its links to remove, nor
    one that ran before a link of the failed write landed late: remove them now."""
    from server.memory.app.edge_links import drop_redeclared_links

    scope = ProjectionScope(input.org, input.namespace, str(input.agent), str(input.user_id))
    with decision_reads():
        heads = await _heads(input, rows, stored, ch=ch)
    for (memory_id, sha), head in heads.items():
        if redeclared(stored[(memory_id, sha)], head):
            await drop_redeclared_links(scope, memory_id, sha, int(head.version), ch=ch)


__all__: Sequence[str] = ("redeclared", "replay_edges")
