"""Reads of `loom.memory` and of its search documents that render the label condition for
the table they read, on clickhouse-local. A reader whose shadow set is read on its own rows
alone (`own_only`, or a set that carries items under per-item `own`) is served its own row
of that set, never another writer's. The reads that report on rows serve none of the
version an open publication request names; `memory.evidence`'s read of a key under an open
user or session axis serves it to the request's holder, as the op's exact read does."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as core_ch
from server.core import label_scope, naming
from server.core.label_scope import LabelScope, RequestedRow
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_graph import MemoryLineageInput
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.app import dedup, evidence_reads
from server.memory.store import curator, lookups
from tests.unit._own_row_readers import LABEL_SET, ORG, OWN_MODES, TARGET, WRITER, own_reader
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

SHADOW = naming.shadow_of(TARGET)
TEXT = "c" * 64
MINE, THEIRS, ASKED = (str(uuid.UUID(int=i)) for i in (1, 2, 3))
# The label set of the version an open publication request names, which the reader holds
# no grant to.
REQUESTED_SET = 9


def _install(monkeypatch: pytest.MonkeyPatch, reader: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return reader

    monkeypatch.setattr(label_scope, "_loader", load)


def _row(
    memory_id: str,
    *,
    actor: str,
    agent: str,
    version: int = 1,
    label_set: int = LABEL_SET,
    namespace: str = SHADOW,
    status: str = "active",
    source: str = "",
    expires_at: str = "NULL",
) -> dict[str, str]:
    """One version of the key `k`, in the target's shadow unless `namespace` says
    otherwise, under the identity `agent`, as SQL values; `source` is its
    `source_resource_id`, which a lineage names."""
    return {
        "org": f"'{ORG}'",
        "namespace": f"'{namespace}'",
        "agent": f"'{agent}'",
        "user_id": "'-'",
        "session_id": "'-'",
        "memory_key": "'k'",
        "memory_id": f"'{memory_id}'",
        "memory_type": "'fact'",
        "value": "'v'",
        "status": f"'{status}'",
        "content_sha256": f"'{TEXT}'",
        "version": str(version),
        "actor": f"'{actor}'",
        "label_set_id": str(label_set),
        "source_resource_id": f"'{source}'",
        "expires_at": expires_at,
    }


async def _insert(kept: KeptCH, *rows: dict[str, str]) -> None:
    """`rows` in one insert, so one part holds them in the table's sort order."""
    values = ", ".join(f"({', '.join(r.values())})" for r in rows)
    await kept.execute(f"INSERT INTO loom.memory ({', '.join(rows[0])}) VALUES {values}")


async def _write(kept: KeptCH, memory_id: str, *, actor: str, agent: str, **kw: Any) -> None:
    await _insert(kept, _row(memory_id, actor=actor, agent=agent, **kw))


async def _mine_and_theirs(kept: KeptCH) -> None:
    """The reader's row of the set and another writer's row of it, under two identities."""
    await _write(kept, MINE, actor=WRITER, agent="a")
    await _write(kept, THEIRS, actor="other", agent="b")


def _requesting() -> LabelScope:
    """A reader of the target alone that an open publication request names as a holder
    of the shadow's version `ASKED`."""
    asked = RequestedRow(ASKED, REQUESTED_SET, TEXT, TARGET)
    return LabelScope(targets=(TARGET,), org=ORG, requested={SHADOW: (asked,)})


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_curators_read_by_key_serves_the_readers_own_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """Fails when the curator's reads render the condition for no table, where a set read
    on the reader's own rows reads as none."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _mine_and_theirs(kept)
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        rows = await curator.rows_by_key(ORG, TARGET, ["k"], statuses=["active"], limit=10, ch=kept)
    assert [r["id"] for r in rows] == [MINE]


def _open_axis(agent: str) -> MemoryEvidenceInput:
    """memory.evidence of `k` under `agent` and a `*` user and session."""
    return MemoryEvidenceInput(
        org=ORG, namespace=TARGET, agent=agent, user_id="*", session_id="*", memory_key="k"
    )


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_evidence_open_axis_read_serves_the_readers_own_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """`memory.evidence`'s read of a key under an open user or session axis
    (`evidence_reads._key_head`) finds the reader's own row of the set under its agent,
    and another writer's under theirs never. Fails when it renders the condition for no
    table, where a set read on the reader's own rows reads as none."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _mine_and_theirs(kept)
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        mine = await evidence_reads._key_head(kept, _open_axis("a"), WHOLE_NAMESPACE)
        theirs = await evidence_reads._key_head(kept, _open_axis("b"), WHOLE_NAMESPACE)
    assert (mine or {}).get("memory_id") == MINE
    assert theirs is None


async def test_the_evidence_open_axis_read_serves_a_requested_version_to_its_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only row of the key is the shadow's version an open publication request names
    the reader as a holder of: the open-axis read serves it, as the op's exact read
    (`get_by_key`) does. Fails when it renders the condition for no table."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _write(kept, ASKED, actor="other", agent="a", label_set=REQUESTED_SET)
    _install(monkeypatch, _requesting())
    hit = await evidence_reads._key_head(kept, _open_axis("a"), WHOLE_NAMESPACE)
    assert (hit or {}).get("memory_id") == ASKED


@pytest.mark.parametrize("own", OWN_MODES)
async def test_an_identifier_lookup_finds_the_readers_own_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """`memory.ask`'s identifier lookup reads the search documents, whose own-row term
    finds the writer on the memory row each one is of. Fails when it names no table."""
    kept = KeptCH(tmp_path, ddl("memory"), ddl_less_vector_codec("memory_embeddings"))
    await _mine_and_theirs(kept)
    for agent in ("a", "b"):
        document = {
            "org": f"'{ORG}'",
            "namespace": f"'{SHADOW}'",
            "agent": f"'{agent}'",
            "user_id": "'-'",
            "session_id": "'-'",
            "memory_key": "'k'",
            "memory_type": "'fact'",
            "scope": "'private'",
            "status": "'active'",
            "content_excerpt": "'PR 109741 was merged'",
            "embedding_dim": "1",
            "embedding": "[0.1]",
            "version": "1",
            "label_set_id": str(LABEL_SET),
        }
        await kept.execute(
            f"INSERT INTO loom.memory_embeddings ({', '.join(document)}) "
            f"SELECT {', '.join(document.values())}"
        )
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        found = await lookups.find_by_identifier(
            org=ORG,
            namespace=TARGET,
            identifiers=["109741"],
            session_id=None,
            session_ids=[],
            ch=kept,
        )
    assert [row["agent"] for row in found] == ["a"]


async def test_the_curators_reads_report_no_requested_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The curator reports on the namespace's rows and feeds its model step, so the
    version an open publication request names is none of them."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _write(kept, ASKED, actor="other", agent="a", label_set=REQUESTED_SET)
    _install(monkeypatch, _requesting())
    rows = await curator.rows_by_key(ORG, TARGET, ["k"], statuses=["active"], limit=10, ch=kept)
    assert rows == []


def _lineage(monkeypatch: pytest.MonkeyPatch, kept: KeptCH) -> MemoryLineageInput:
    monkeypatch.setattr(core_ch, "get_client", lambda: kept)
    return MemoryLineageInput(org=ORG, namespace=TARGET, agent="a", memory_key="k")


async def test_a_lineage_reads_no_requested_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only row of the key is the shadow's version an open publication request names
    the reader as a holder of: the lineage finds no row. Fails when the lineage reads
    the requested version."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _write(kept, ASKED, actor="other", agent="a", label_set=REQUESTED_SET)
    _install(monkeypatch, _requesting())
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert not lineage.found


def _target_row(memory_id: str, *, agent: str, version: int, **kw: Any) -> dict[str, str]:
    """A row of the key in the target, by another writer, under no label set."""
    return _row(
        memory_id, actor="other", agent=agent, version=version, label_set=0, namespace=TARGET, **kw
    )


async def test_a_lineage_names_the_newest_of_the_keys_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two identities hold the key in the target, the second written later: the lineage
    names the newer row, as a key read with an open axis serves it. Fails when the read
    takes the first row in the table's order."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _insert(
        kept,
        _target_row(MINE, agent="a", version=1, source="older"),
        _target_row(THEIRS, agent="b", version=2, source="newer"),
    )
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert lineage.source_resource_id == "newer"


async def test_a_lineage_names_a_served_row_before_a_newer_superseded_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newer of two rows of the key is superseded: the lineage names the served one,
    as a key read serves it. Fails when the newest row answers whatever its status."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _insert(
        kept,
        _target_row(MINE, agent="a", version=2, status="superseded"),
        _target_row(THEIRS, agent="b", version=1, source="served"),
    )
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert lineage.source_resource_id == "served"


async def test_a_lineage_names_the_readers_newer_own_row_over_the_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's own row in the shadow is newer than the target's row of the key: the
    lineage names the own row, as `memory.get` serves the newer of the two. Fails when the
    target's row answers first."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _insert(
        kept,
        _target_row(THEIRS, agent="a", version=1, source="target"),
        _row(MINE, actor=WRITER, agent="a", version=2, source="own row"),
    )
    reader, _ = own_reader("own_only")
    _install(monkeypatch, reader)
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert lineage.source_resource_id == "own row"


async def test_a_lineage_names_no_row_past_its_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newer of two served rows of the key is past its `expires_at`: the lineage names
    the live one, as `memory.get` serves it. Fails when the expired row answers."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _insert(
        kept,
        _target_row(MINE, agent="a", version=1, source="live"),
        _target_row(THEIRS, agent="b", version=2, expires_at="now() - INTERVAL 1 DAY"),
    )
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert lineage.source_resource_id == "live"
