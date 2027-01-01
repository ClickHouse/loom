"""A decision move's edges on clickhouse-local (schema.sql): the move copies the edges of
its key that are not `deleted` (`decision_moves._EDGES`), and its clean-up at the source
writes the moved decision's edges `deleted` with the cause `moved`, which no cascade count
takes (`decision_sources.set_edge_state`). A `deleted` row records what left the namespace
that holds it at the key: an earlier decision purged for good there, which counts there, or
one that moved away, which counts nowhere. The copy leaves it there, and the clean-up keeps
a counted one where it holds the key's address-less row at a document namespace, so each
deletion counts once, in the namespace where it happened, and the target's counts depend on
no row of the source. Each row is read back whole."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.app import decision_lineage, decision_purge
from server.memory.domain.lineage import (
    EXTRACTOR_AGENT,
    MOVED_CAUSE,
    UNKNOWN_LABEL,
    LineageEdge,
    PurgedLabel,
    extractor_key,
)
from server.memory.store import decision_moves as move_store
from server.memory.store import decision_sources as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, MIRROR, COLLECTION = "o", "acl-0123456789abcdef01234567", "docs"
KEY = "decision:k"
LAPSED = "r#0:default_label"


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _edge(
    n: int,
    doc_namespace: str,
    uri: str,
    *,
    state: str = "live",
    cause: str = "",
    namespace: str = MIRROR,
) -> LineageEdge:
    """An edge of the extractor's decision `KEY` of `namespace` with the id `_id(n)` to
    `uri` of `doc_namespace`; a `deleted` one names no address, as a purge leaves it."""
    return LineageEdge(
        org=ORG,
        key=(namespace, EXTRACTOR_AGENT, "-", "-", KEY),
        doc_namespace=doc_namespace,
        source_uri="" if state == "deleted" else uri,
        memory_id=_id(n),
        source_name="calls",
        section="",
        doc_revision=1,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=state,
        cause=cause,
        kept_by="",
        pass_id="",
        doc_user_id="",
        version=1,
    )


def _stored(edge: LineageEdge, version: int, label: PurgedLabel | None = None) -> dict:
    """`edge` as a row at `version`, recording `label` (the column's default for None)."""
    row: dict[str, Any] = store._row(edge, version)
    if label is not None:
        row["purged_label"] = {"namespace": label[0], "reach_removed": list(label[1])}
    return row


# Decisions at the key purged for good in the mirror before the one it holds now was
# mined: one whose purge recorded the mirror's plain label, at the document namespace the
# moved decision cites too, and one whose label is not known, at another.
_PURGED = dataclasses.replace(
    _edge(1, MIRROR, "", state="deleted", cause="source_removed"), pass_id="purge"
)
_PURGED_ELSEWHERE = dataclasses.replace(_PURGED, memory_id=_id(3), doc_namespace="other")
# The decision the move takes to the collection: a live edge at the mirror's documents and
# a kept one at a document namespace where no deletion stands, each with the text and the
# address a clean-up takes off and the scope the copy replaces.
_LIVE = dataclasses.replace(
    _edge(2, MIRROR, "a.md"),
    section="Intro",
    doc_user_id="u1",
    speaker="speaker-1",
    speaker_keys=("k1",),
    record_ids=("r1",),
    judged_version=3,
    scope="item-1",
)
_KEPT = dataclasses.replace(_LIVE, doc_namespace="third", source_uri="b.md", state="kept")
_KEPT = dataclasses.replace(_KEPT, kept_by="attested")
# An earlier incarnation's edge the cascade retired, at a document namespace of its own: its
# version moves with the key's history, and so does the edge.
_RETIRED = dataclasses.replace(
    _LIVE, memory_id=_id(5), doc_namespace="fourth", source_uri="c.md", state="retired"
)
_RETIRED = dataclasses.replace(_RETIRED, cause="source_retired")


def _full(edge: LineageEdge, version: int, label: PurgedLabel = UNKNOWN_LABEL) -> dict:
    """Every column of `edge`'s row at `version`, recording `label`, but `changed_at`, the
    store's clock: what `_rows` reads back."""
    return store._row(edge, version) | {"purged_label": label}


def _copied(edge: LineageEdge) -> LineageEdge:
    """`edge` as a move to the collection copies it: the namespace replaced, no scope."""
    return dataclasses.replace(edge, key=(COLLECTION, *edge.key[1:]), scope="")


def _cleaned(edge: LineageEdge, pass_id: str) -> LineageEdge:
    """`edge` as a move's clean-up writes its address-less row: `deleted` with the cause
    `moved`, with no address, text or speaker."""
    return dataclasses.replace(
        edge,
        source_uri="",
        section="",
        doc_user_id="",
        quotes=(),
        check_flags=(),
        speaker="",
        speaker_keys=(),
        state="deleted",
        cause=MOVED_CAUSE,
        kept_by="",
        pass_id=pass_id,
    )


_INTS = ("doc_revision", "judged_version", "version")


async def _rows(ch: KeptCH, namespace: str) -> dict[tuple[str, str], dict[str, Any]]:
    """(document namespace, address) → every column of each edge of the key but
    `changed_at`, as `_full` gives them."""
    rows = await ch.query_all(
        "SELECT * EXCEPT (memory_id, purged_label, changed_at), toString(memory_id) AS"
        " memory_id, purged_label.namespace AS label_namespace,"
        " purged_label.reach_removed AS label_removed"
        " FROM loom.decision_sources FINAL WHERE namespace = {ns:String}",
        {"ns": namespace},
    )
    out = {}
    for r in rows:
        row = {k: int(v) if k in _INTS else v for k, v in r.items()}
        row["purged_label"] = (row.pop("label_namespace"), tuple(row.pop("label_removed")))
        out[(row["doc_namespace"], row["source_uri"])] = row
    return out


def _install(monkeypatch: pytest.MonkeyPatch, scope: LabelScope, possible: bool) -> None:
    """The caller's scope over the targets asked, and the org's label check."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(scope, targets=targets)

    async def check(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", check)


async def test_a_move_counts_each_deletion_at_its_key_once_where_it_happened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a move copies a `deleted` row of its key into the target, where the
    deletion did not happen: a copy whose purge recorded no label counts there for a caller
    whose scope leaves no row out, beside the row the source keeps, and in an org that holds
    no labelled row every copy counts there. Fails too when the move's clean-up at the
    source writes its `moved` row over a deletion the counts take at the same key and
    document namespace, so that deletion counts for no caller."""
    ch = KeptCH(tmp_path, ddl("decision_sources"), ddl("memory"))
    await ch.insert(
        store.TABLE,
        [
            _stored(_PURGED, 5, (MIRROR, ())),
            _stored(_PURGED_ELSEWHERE, 5),
            _stored(_LIVE, 10),
            _stored(_KEPT, 10),
            _stored(_RETIRED, 10),
        ],
    )
    monkeypatch.setattr(store, "_default_client", lambda: ch)

    # The move's edge copy, then its source side's confirm, as `_purge` runs it once the
    # rows of the key are gone from the mirror.
    await move_store.copy_edges(
        ORG, KEY, from_namespace=MIRROR, to_namespace=COLLECTION, to_key=KEY, scope="", ch=ch
    )
    confirmed = await decision_purge._confirm(
        ORG, [extractor_key(MIRROR, KEY)], cause=MOVED_CAUSE, pass_id="move"
    )

    assert confirmed == [KEY]

    lacking = {MIRROR: (LAPSED,), COLLECTION: (LAPSED,)}
    counted = {}
    for caller, scope, possible in (
        ("unlabelled org", LabelScope(targets=()), False),
        ("reads every row", LabelScope(targets=()), True),
        ("lacks an entry", LabelScope(targets=(), unheld=lacking), True),
    ):
        _install(monkeypatch, scope, possible)
        counted[caller] = (
            (await decision_lineage.cascade_counts(ORG, MIRROR)).deleted,
            (await decision_lineage.cascade_counts(ORG, COLLECTION)).deleted,
        )
    # The purged decisions count in the mirror alone: the plain label for every caller, the
    # one not known only for a caller whose scope leaves no row of the mirror out.
    assert counted == {
        "unlabelled org": (2, 0),
        "reads every row": (2, 0),
        "lacks an entry": (1, 0),
    }
    # The target holds the standing edges, the earlier incarnation's retired one too, as
    # stored but for the namespace and the scope; the source keeps each counted deletion as
    # its purge wrote it, and the clean-up's row stands at the other document namespaces.
    assert await _rows(ch, COLLECTION) == {
        (MIRROR, "a.md"): _full(_copied(_LIVE), 10),
        ("third", "b.md"): _full(_copied(_KEPT), 10),
        ("fourth", "c.md"): _full(_copied(_RETIRED), 10),
    }
    assert await _rows(ch, MIRROR) == {
        (MIRROR, ""): _full(_PURGED, 5, (MIRROR, ())),
        ("other", ""): _full(_PURGED_ELSEWHERE, 5),
        ("third", ""): _full(_cleaned(_KEPT, "move"), 11),
        ("fourth", ""): _full(_cleaned(_RETIRED, "move"), 11),
    }


async def test_a_moves_clean_up_writes_its_row_where_no_counted_deletion_stands(
    tmp_path: Path,
) -> None:
    """Fails when the clean-up of a move, or of a copy a removal left (`_edges_deleted`,
    with no recorded label), writes its `moved` row over a deletion the counts take, writes
    none at a document namespace whose address-less row is another `moved` row, or answers
    an edge whose deletion it left standing as not written, which would keep its key
    unconfirmed."""
    earlier_move = dataclasses.replace(
        _edge(4, "third", "", state="deleted", cause=MOVED_CAUSE), pass_id="earlier"
    )
    ch = KeptCH(tmp_path, ddl("decision_sources"), ddl("memory"))
    await ch.insert(
        store.TABLE,
        [
            _stored(_PURGED, 5, (MIRROR, ())),
            _stored(earlier_move, 5),
            _stored(_LIVE, 10),
            _stored(_KEPT, 10),
        ],
    )
    edges = (await store.edges_of_decisions(ORG, [_LIVE.key], ch=ch))[_LIVE.key]
    standing = [e for e in edges if e.state != "deleted"]
    written = await store.set_edge_state(
        standing, state="deleted", cause=MOVED_CAUSE, pass_id="removal", ch=ch
    )
    assert written == 2
    assert await _rows(ch, MIRROR) == {
        (MIRROR, ""): _full(_PURGED, 5, (MIRROR, ())),
        ("third", ""): _full(_cleaned(_KEPT, "removal"), 11),
    }
