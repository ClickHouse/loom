"""A hypothesis's status, derived from its assessments and written to its rows' tags.

`recompute` reads every evidence edge into the keys (`operator_edges.evidence_into`), every
live row at the keys and at the edges' experiments (`reads.kind_heads`, over the whole
namespace: a status is the namespace's, whoever asked; at most `KIND_HEADS_PER_KEY` a key,
the calling writer's row always among them), and the active record of the writer of each
hypothesis row read, which holds the status that writer stated. Each live
hypothesis row gets the status of its latest assessment (`record_kinds.status_from`) as its
`kind-status*` tags. An experiment assesses a row only when every reader of the row can
read the experiment (`record_kinds.reaches`), so no label names an experiment its reader
cannot read.

One pass reads, derives and writes, over the heads it read: a head that moved before the
write starts the pass again, so an older pass never overwrites a newer status, and a pass
that wrote is checked by the next. The call ends at the first pass that writes nothing,
whether every row holds its status or the rows it would write are gone, and answers each
status it wrote, though a concurrent write may have set another since. A status that keeps
moving answers 503, retryable, and what was written stands. A status version carries the
head's `source_class`, since the claim is unchanged, and the caller's `actor`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from typing import Final

from server.core.ch import sequential_reads
from server.core.datetimes import end_of_second
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_kinds import StatusSet
from server.memory.domain.record_kinds import (
    EVIDENCE,
    KINDS,
    Assessment,
    KindHead,
    reaches,
    state_of,
    status_from,
    with_status,
    writer_assessment,
)
from server.memory.domain.upstream import Edge
from server.memory.store import (
    KindRecord,
    MemoryRow,
    active_kind_records,
    operator_edges,
    pg_memory,
    write_versions_by_ids,
)
from server.memory.store.reads import kind_heads

# not a setting: passes without one that writes nothing before the call answers 503
PASSES: Final = 3


class _HeadMoved(Exception):
    """A head was written since the pass read it."""


async def recompute(
    org: str,
    namespace: str,
    keys: Collection[str],
    *,
    actor: str,
    writer: tuple[str, str, str] | None = None,
) -> list[StatusSet]:
    """Write each live hypothesis row at `keys` the status its assessments give, pass by
    pass until one writes nothing; each row written, with the last status this call wrote
    there, which a concurrent write may have changed since. A key's rows past its
    first `KIND_HEADS_PER_KEY` by identity keep their tags, but the row of `writer`
    (agent, user_id, session_id), the caller's own, is always read. At most
    `operator_edges.EDGE_KEYS` keys (ValueError beyond)."""
    wanted = sorted({k for k in keys if k})
    if len(wanted) > operator_edges.EDGE_KEYS:
        raise ValueError(f"a recompute takes at most {operator_edges.EDGE_KEYS} keys")
    written: dict[str, StatusSet] = {}
    for _ in range(PASSES):
        try:
            batch = await _pass(org, namespace, wanted, actor=actor, writer=writer)
        except (pg_memory.AdmissionContendedError, _HeadMoved):
            # Nothing of this pass was written; the next reads again.
            continue
        if batch is None:
            return list(written.values())
        written |= batch
    raise pg_memory.AdmissionContendedError("hypothesis status kept changing while it was set")


async def _pass(
    org: str, namespace: str, keys: list[str], *, actor: str, writer: tuple[str, str, str] | None
) -> dict[str, StatusSet] | None:
    """One pass: read, derive, and write over the heads read. The rows written, by memory
    id; None when it wrote nothing, every row holding its status or gone by the write.
    Raises `_HeadMoved` before any write when a head was written since the read."""
    at = set(keys)
    with sequential_reads():
        edges = await operator_edges.evidence_into(org, namespace, keys)
        heads = await kind_heads(
            org,
            namespace,
            [*keys, *(e.from_key for e in edges)],
            scope=WHOLE_NAMESPACE,
            first=writer,
        )
        hypotheses = [h for h in heads if h.memory_key in at and h.memory_type == "hypothesis"]
        # The records of the rows read, each its writer's alone, so the read holds one for
        # every row it sets.
        stated = await active_kind_records(
            org,
            namespace,
            KINDS["hypothesis"].schema,
            [(h.memory_key, h.agent, h.user_id, h.session_id) for h in hypotheses],
        )
    tags = {h.memory_id: h.tags for h in heads}
    # Compared as sets: a status already held in another tag order is not written again.
    changed = {
        mid: win
        for mid, win in _winners(hypotheses, edges, heads, stated).items()
        if set(with_status(tags[mid], win)) != set(tags[mid])
    }
    if not changed:
        return None
    # `kind_heads` and the write's re-read both spell an id as str() of the UUID column,
    # and the write re-reads only the ids given here, so `str(row.memory_id)` in `skip`
    # and `update` is always a key of `seen` and `changed`.
    seen = {h.memory_id: h.version for h in heads}
    batch: dict[str, StatusSet] = {}

    def skip(row: MemoryRow) -> bool:
        mid = str(row.memory_id)
        if row.version > seen[mid]:
            raise _HeadMoved
        return set(with_status(row.tags, changed[mid])) == set(row.tags)

    def update(row: MemoryRow) -> dict[str, object]:
        mid = str(row.memory_id)
        new = with_status(row.tags, changed[mid])
        batch[mid] = _status_set(row, new)
        return {"tags": new, "actor": actor}

    await write_versions_by_ids(
        org,
        list(changed),
        update,
        namespace=namespace,
        skip=skip,
        exact=True,
        strong=True,
        carry=("tags", "memory_type"),
    )
    # A pass that wrote nothing leaves nothing for a next pass to check.
    return batch or None


def _winners(
    hypotheses: Iterable[KindHead],
    edges: Sequence[Edge],
    heads: Sequence[KindHead],
    stated: Iterable[KindRecord],
) -> dict[str, Assessment | None]:
    """The assessment that sets each of the live `hypotheses` rows, by memory id."""
    experiments: dict[str, list[tuple[str, str]]] = {}
    for h in heads:
        if h.memory_type == "experiment":
            experiments.setdefault(h.memory_key, []).append((h.user_id, h.session_id))
    # Each writer's stated status, by key and writer.
    told = {
        (r.memory_key, r.identity): a
        for r in stated
        if (a := writer_assessment(r.record_json, r.created_at))
    }
    win: dict[str, Assessment | None] = {}
    for h in hypotheses:
        row = (h.user_id, h.session_id)
        found = [
            Assessment(
                "experiment",
                e.from_key,
                e.relation,
                EVIDENCE[e.relation] or "",
                e.declared or end_of_second(e.written_at),
                e.author,
            )
            for e in edges
            if e.to_key == h.memory_key
            and any(reaches(x, row) for x in experiments.get(e.from_key, ()))
        ]
        writer = told.get((h.memory_key, (h.agent, h.user_id, h.session_id)))
        win[h.memory_id] = status_from([*found, writer] if writer else found)
    return win


def _status_set(row: MemoryRow, tags: list[str]) -> StatusSet:
    """What a status write of `tags` on `row` sets."""
    state = state_of("hypothesis", tags)
    assert state is not None  # every hypothesis row reads a state
    return StatusSet(
        memory_key=row.memory_key,
        memory_id=str(row.memory_id),
        agent=row.agent,
        user_id=row.user_id,
        session_id=row.session_id,
        status=state.status,
        status_by=state.status_by,
        status_on=state.status_on,
    )
