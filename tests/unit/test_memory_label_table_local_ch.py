"""Reads of `loom.memory` and of its search documents that render the label condition for
the table they read, on clickhouse-local. A reader whose shadow set is read on its own rows
alone (`own_only`, or a set that carries items under per-item `own`) is served its own row
of that set, never another writer's. A listing that serves a holder reads the version an
open publication request names, and a read that reports on the namespace reads none."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope, RequestedRow
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.store import conflicts, curator, history, instructions, lookups
from server.memory.store.rows import Identity
from tests.unit._own_row_readers import LABEL_SET, ORG, OWN_MODES, TARGET, WRITER, own_reader
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

SHADOW = naming.shadow_of(TARGET)
TEXT = "c" * 64
MINE, THEIRS, ASKED = (str(uuid.UUID(int=i)) for i in (1, 2, 3))
# The label set of the version an open publication request names, which the reader holds
# no grant to.
REQUESTED_SET = 9
REPO = "repo:octo/widgets"


def _install(monkeypatch: pytest.MonkeyPatch, reader: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return reader

    monkeypatch.setattr(label_scope, "_loader", load)


async def _write(
    kept: KeptCH,
    memory_id: str,
    *,
    actor: str,
    agent: str,
    version: int = 1,
    label_set: int = LABEL_SET,
    **columns: str,
) -> None:
    """One version of the key `k` in the target's shadow, under the identity `agent`."""
    row = {
        "org": f"'{ORG}'",
        "namespace": f"'{SHADOW}'",
        "agent": f"'{agent}'",
        "user_id": "'-'",
        "session_id": "'-'",
        "memory_key": "'k'",
        "memory_id": f"'{memory_id}'",
        "memory_type": "'fact'",
        "value": "'v'",
        "status": "'active'",
        "content_sha256": f"'{TEXT}'",
        "version": str(version),
        "actor": f"'{actor}'",
        "label_set_id": str(label_set),
        **columns,
    }
    await kept.execute(
        f"INSERT INTO loom.memory ({', '.join(row)}) SELECT {', '.join(row.values())}"
    )


async def _mine_and_theirs(kept: KeptCH, **columns: str) -> None:
    """The reader's row of the set and another writer's row of it, under two identities."""
    await _write(kept, MINE, actor=WRITER, agent="a", **columns)
    await _write(kept, THEIRS, actor="other", agent="b", **columns)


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


@pytest.mark.parametrize("own", OWN_MODES)
async def test_a_keys_history_lists_the_readers_own_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The reader's version of a key in the shadow and another writer's later version of
    it: the history lists the reader's alone. Fails when the condition names no table."""
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    await _write(kept, MINE, actor=WRITER, agent="a", version=1)
    await _write(kept, MINE, actor="other", agent="a", version=2)
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    identity = Identity(org=ORG, namespace=TARGET, agent="a")
    with block:
        versions = await history.list_history(identity, "k", scope=WHOLE_NAMESPACE, ch=kept)
    assert [(v.memory_id, v.version) for v in versions] == [(MINE, 1)]


@pytest.mark.parametrize("own", OWN_MODES)
async def test_a_repository_locate_finds_the_readers_own_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The locate groups each key's versions and tests the condition on the newest one,
    with its writer. Fails when the condition names no table, and when the grouping
    selects no writer for the own-row term to test."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _mine_and_theirs(kept, tags=f"['{REPO}']")
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        located = await instructions.locate_repo_keys(
            ORG, [TARGET], REPO, scope=WHOLE_NAMESPACE, ch=kept
        )
    assert [(row.agent, row.memory_id) for row in located] == [("a", MINE)]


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
            org=ORG, namespace=TARGET, identifiers=["109741"], ch=kept
        )
    assert [row["agent"] for row in found] == ["a"]


async def test_the_conflict_list_serves_a_holder_the_requested_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Review queue counts the version an open publication request names
    (`conflicts.count_review`), so its listing lists it, value included. Fails when the
    listing names no table, where no requested version is read."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _write(
        kept, ASKED, actor="other", agent="a", label_set=REQUESTED_SET, status="'conflicted'"
    )
    _install(monkeypatch, _requesting())
    listed = await conflicts.list_conflicted(ORG, TARGET, scope=WHOLE_NAMESPACE, ch=kept)
    assert [(str(r["memory_id"]), r["value"]) for r in listed] == [(ASKED, "v")]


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
