"""`memory.dedup_resolve` over a pair stored in the derived shadow, on the production
`loom.memory` under clickhouse-local: the flag clear and the tombstone each write a new
version of the row under the name it is stored in, read back here whole, and the target
gains no row."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.memory import store as memory_repo
from server.memory.api.models_graph import MemoryDedupResolveInput
from server.memory.app.dedup import handle_memory_dedup_resolve
from server.memory.store.rows import MemoryRow, build_first_version_row
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl_less_vector_codec
from tests.unit.test_delete_version_sql import ch  # noqa: F401 — fixture reuse

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.asyncio,
]

ORG, NS = "o", "n"  # the `ch` fixture's identity
SHADOW = naming.shadow_of(NS)
READ = 7  # the shadow's label set the caller reads
CANON = "00000000-0000-0000-0000-0000000000c1"
DUP = "00000000-0000-0000-0000-0000000000d2"
# (memory id, agent, key) of each side of the pair
_SIDES = {CANON: ("canon-writer", "deploy_window"), DUP: ("dup-writer", "deploy_window_copy")}
# What a flag clear and a tombstone change; every other column is carried as stored.
_CHANGED = {"version", "status", "duplicate_of", "tombstoned_at"}


def _stored(memory_id: str, drawn: int) -> dict[str, Any]:
    """A side of the pair as a labelled write stores it: in the shadow, under `READ`."""
    agent, key = _SIDES[memory_id]
    value = f"Deploys run on Thursdays ({key})"
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": SHADOW,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "memory_id": memory_id,
        "memory_key": key,
        "memory_type": "procedural",
        "value": json.dumps(value),
        "value_json": "{}",
        "content_sha256": sha256_value(value),
        "actor": f"process:{agent}",
        "source_class": "imported",
        "confidence": 1.0,
        "version": drawn,
        "label_set_id": READ,
        "input_namespaces": ["legal#0", f"{NS}#0"],
    }
    if memory_id == DUP:
        row |= {"status": "duplicate", "duplicate_of": CANON}
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    return build_first_version_row(row, now=now)


async def _heads(ch: KeptCH) -> dict[str, MemoryRow]:  # noqa: F811
    """Each side's newest version under the shadow, a deleted one too."""
    keys = [(ORG, SHADOW, agent, "-", "-", key) for agent, key in _SIDES.values()]
    heads = await memory_repo.memory_rows_by_identity_keys(
        keys, ch=ch, sequential=True, include_tombstoned=True
    )
    return {row.memory_id: row for row in heads.values()}


@pytest.mark.parametrize("decision", ["keep_canonical", "keep_duplicate"])
async def test_a_shadow_pair_is_written_where_it_is_stored(
    ch: KeptCH,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
) -> None:
    """Fails when a side's new version is written under the target's name, or not at all:
    the resolve answers 404 for a pair the list names, or the target gains a row."""
    ch.create("SET enable_quantized_codec = 1", ddl_less_vector_codec("memory_embeddings"))

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets != (NS,):
            return LabelScope(targets=targets)
        return LabelScope(targets=targets, org=org, shadows={SHADOW: (READ,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    drawn = time.time_ns() - 10_000_000_000
    await ch.insert("loom.memory", [_stored(CANON, drawn), _stored(DUP, drawn)])
    before = await _heads(ch)
    out = await handle_memory_dedup_resolve(
        MemoryDedupResolveInput(
            org=ORG,
            namespace=NS,
            canonical_id=CANON,
            duplicate_id=DUP,
            decision=decision,
            confirm_canonical_key=_SIDES[CANON][1],
        )
    )
    after = await _heads(ch)
    # keep_canonical tombstones the duplicate; keep_duplicate clears its flag and
    # tombstones the canonical.
    gone = DUP if decision == "keep_canonical" else CANON
    assert (out.duplicate_tombstoned, out.canonical_tombstoned) == (gone == DUP, gone == CANON)
    for memory_id, row in after.items():
        was = before[memory_id]
        changed = memory_id == gone or decision == "keep_duplicate"
        assert row.version > was.version if changed else row.version == was.version
        assert row.model_dump(exclude=_CHANGED) == was.model_dump(exclude=_CHANGED)
        assert row.namespace == SHADOW and row.label_set_id == READ
        assert (row.tombstoned_at is not None) is (memory_id == gone)
        if memory_id == gone:
            assert (row.status, row.duplicate_of) == ("tombstoned", was.duplicate_of)
        elif decision == "keep_duplicate":  # the flag cleared
            assert (row.status, row.duplicate_of) == ("active", "")
        else:
            assert (row.status, row.duplicate_of) == (was.status, was.duplicate_of)
    (count,) = await ch.query_all(
        "SELECT count() AS n FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": ORG, "ns": NS},
    )
    assert int(count["n"]) == 0
