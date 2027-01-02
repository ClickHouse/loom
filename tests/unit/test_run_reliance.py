"""run.reliance: what a run was served, at which revisions, and what its client
reported relying on.

One pure function derives an item's state from the run's read receipts (the record)
and the run row's `memories_used` (the report). The handler reads both under the
addressed `(org, namespace)` and prints versions, never a content hash or a reader.
"""

from __future__ import annotations

import ast
import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import server.core.ch as ch_core
from server.code.app.call_identity import OwnPrincipals
from server.core.errors import ValidationError
from server.memory.domain.past_time import LadderVersion
from server.memory.domain.read_receipts import (
    CODE_CATCH_UP,
    DOCUMENT,
    LIST_ENTRY,
    LIVE_ITEM,
    LIVE_OP,
    MEMORY,
    SKILL,
    SOURCE_COPY,
)
from server.operations.base import Role
from server.tasks.api.models_run import RunCompleteInput, RunRelianceInput, RunRelianceOutput
from server.tasks.domain.reliance import (
    Held,
    Reported,
    Revision,
    Served,
    reliance,
    resolve,
    revisions_of,
)
from server.tasks.store import runs as runs_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run
from tests.unit.test_run_ledger import (
    T0,
    _FakeCH,
    _items_stored,
    _none_hidden,
    _run_row,
    _shadow_holds_no_label_set,  # noqa: F401 — autouse: the shadow's live sets, none
)
from tests.unit.test_run_reads_statement_sql import (
    SESSION_RUN,
    _opened,
    statement_for_a_run_opened_over_mcp,
)
from tests.unit.test_run_reads_statement_sql import _run_row as _ledger_row

ROOT = Path(__file__).resolve().parents[2]
# The session's window is a rule of the statement, so its tests run the statement.
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

V1 = 1_780_000_000_000_000_001
V2 = 1_780_000_000_000_000_002
V3 = 1_780_000_000_000_000_003
H1 = "a" * 64
H2 = "b" * 64
T1 = T0 + timedelta(seconds=30)


def _served(
    key: str,
    seen: list[tuple[str, int]],
    kind: str = MEMORY,
    at: datetime = T0,
    namespace: str = "n",
) -> Served:
    return Served(namespace, kind, key, _triples(seen), at)


def _listed(key_id: tuple[str, str, str, str], version: int, sha256: str) -> LadderVersion:
    """A version the memory ladder lists, in the namespace, readable, live and active, counting
    from its stamp."""
    return LadderVersion(key_id, version, sha256, "n", True, False, "active", version)


def _triples(seen: list[tuple[str, int]]) -> list[tuple[str, int, bool]]:
    """`seen` as the receipts of reads that carried no time field."""
    return [(sha256, version, False) for sha256, version in seen]


# ------------------------------------------------------------------ the function


def test_each_state_follows_the_record_and_the_report() -> None:
    served = [
        _served("served-only", [(H1, V1)]),
        _served("by-version", [(H1, V1)]),
        _served("by-hash", [(H2, V2)]),
        _served("other-revision", [(H1, V1)]),
        _served("docs://guide", [("", 3)], kind=DOCUMENT, at=T1),
    ]
    reported = [
        Reported("by-version", version=V1),
        Reported("by-hash", sha256=H2),
        Reported("other-revision", version=V3, sha256=H2),
        Reported("no-record", version=V1, sha256=H1),
    ]

    out = {(i.kind, i.key): i for i in reliance(served, reported, "n")}

    # A run that retrieves an item and does not report it.
    assert out[(MEMORY, "served-only")].state == "returned"
    assert out[(MEMORY, "served-only")].revisions == (Revision(H1, (V1,)),)
    # A report whose version or hash is in the run's record.
    assert out[(MEMORY, "by-version")].state == "reported_and_served"
    assert out[(MEMORY, "by-hash")].state == "reported_and_served"
    # A report of a revision the record does not hold keeps the revisions served.
    assert out[(MEMORY, "other-revision")].state == "reported"
    assert out[(MEMORY, "other-revision")].revisions == (Revision(H1, (V1,)),)
    # A report with no record: no revision, never the item's latest, and no time.
    missing = out[(MEMORY, "no-record")]
    assert missing.state == "not_recorded"
    assert missing.revisions == () and missing.last_served is None
    # A document is recorded by its revision number.
    doc = out[(DOCUMENT, "docs://guide")]
    assert doc.state == "returned" and doc.last_served == T1
    assert doc.revisions == (Revision("", (3,)),)
    assert len(out) == 6


def test_a_key_only_report_of_a_served_item_reads_reported_beside_its_revisions() -> None:
    [item] = reliance([_served("k", [(H1, V1), (H2, V2)], at=T1)], [Reported("k")], "n")

    assert item.state == "reported"
    assert item.revisions == (Revision(H2, (V2,)), Revision(H1, (V1,)))
    assert item.last_served == T1


def test_a_zero_version_or_an_empty_hash_never_matches_a_report() -> None:
    # The record holds the item with no revision; the report names none either.
    [unrevised] = reliance([_served("k", [("", 0)])], [Reported("k", version=0, sha256="")], "n")
    assert unrevised.state == "reported"
    # A hash recorded with no version is not matched by a zero version.
    [hashed] = reliance([_served("k", [(H1, 0)])], [Reported("k", version=0)], "n")
    assert hashed.state == "reported"
    # A version recorded with no hash is not matched by an empty hash.
    [versioned] = reliance([_served("k", [("", V1)])], [Reported("k", sha256="")], "n")
    assert versioned.state == "reported"


def test_versions_under_one_hash_are_one_revision() -> None:
    # One content read as the row, as its search document and by hash alone.
    assert revisions_of(_triples([(H1, V2), (H1, V1), (H1, 0), (H1, V2)])) == (
        Revision(H1, (V1, V2)),
    )


def test_a_hashless_receipt_joins_the_revision_that_lists_its_version() -> None:
    # A leg that reads no hash held the stored row another read hashed.
    assert revisions_of(_triples([(H1, V1), ("", V1)])) == (Revision(H1, (V1,)),)
    # A version no hashed revision lists is a revision of its own, highest version first.
    assert revisions_of(_triples([(H1, V1), ("", V2)])) == (
        Revision("", (V2,)),
        Revision(H1, (V1,)),
    )


def test_a_hash_with_no_version_is_a_revision_with_no_versions() -> None:
    # Two contents served by hash alone are two revisions, listed after a versioned one.
    assert revisions_of(_triples([(H2, 0), (H1, 0), ("", V1)])) == (
        Revision("", (V1,)),
        Revision(H1, ()),
        Revision(H2, ()),
    )


def test_a_served_item_with_no_version_or_hash_lists_no_revision_and_keeps_its_time() -> None:
    assert revisions_of(_triples([("", 0)])) == ()
    [item] = reliance([_served("k", [("", 0)], at=T1)], [], "n")
    assert item.state == "returned" and item.revisions == () and item.last_served == T1


def test_every_reported_key_is_an_item_and_reported_items_lead() -> None:
    served = [_served("s1", [(H1, V1)]), _served("r2", [(H1, V1)]), _served("s2", [(H1, V1)])]
    reported = [Reported("r1"), Reported("r2"), Reported("r1", version=V1)]

    out = reliance(served, reported, "n")

    # One item per reported key in the order reported, then the rest in the order given.
    assert [(i.key, i.state) for i in out] == [
        ("r1", "not_recorded"),
        ("r2", "reported"),
        ("s1", "returned"),
        ("s2", "returned"),
    ]


def test_a_report_matches_a_memory_item_only() -> None:
    out = reliance(
        [_served("docs://guide", [("", 3)], kind=DOCUMENT)], [Reported("docs://guide")], "n"
    )

    assert [(i.kind, i.key, i.state) for i in out] == [
        (MEMORY, "docs://guide", "not_recorded"),
        (DOCUMENT, "docs://guide", "returned"),
    ]


def test_an_item_of_another_namespace_is_returned_only() -> None:
    """A report names keys of the run's own namespace. Matched by key alone, a report of
    `k` would mark another namespace's `k` as relied on."""
    served = [
        _served("k", [(H2, V2)], namespace="team", at=T1),
        _served("k", [(H1, V1)]),
        _served("elsewhere", [(H1, V1)], namespace="team"),
    ]

    out = reliance(served, [Reported("k", version=V2), Reported("elsewhere")], "n")

    assert [(i.namespace, i.key, i.state) for i in out] == [
        # The run's own item: the reported version is the other namespace's, not its own.
        ("n", "k", "reported"),
        ("n", "elsewhere", "not_recorded"),
        ("team", "k", "returned"),
        ("team", "elsewhere", "returned"),
    ]


def test_items_carry_their_namespace() -> None:
    """Two namespaces' items with one key are two items, each with its own revisions, and
    a reported key with no record is an item of the run's namespace."""
    served = [
        _served("docs://guide", [("", 3)], kind=DOCUMENT, namespace="team", at=T1),
        _served("docs://guide", [("", 2)], kind=DOCUMENT),
    ]

    out = reliance(served, [Reported("never-read")], "n")

    assert [(i.namespace, i.kind, i.key, i.state, i.revisions) for i in out] == [
        ("n", MEMORY, "never-read", "not_recorded", ()),
        ("team", DOCUMENT, "docs://guide", "returned", (Revision("", (3,)),)),
        ("n", DOCUMENT, "docs://guide", "returned", (Revision("", (2,)),)),
    ]


def test_an_answer_with_no_namespace_on_an_item_decodes() -> None:
    """A build one release behind sends no `namespace` on an item. The field is not
    required on the wire, so a client that decodes the answer strictly still reads it,
    and the item is the run's. Fails when the wire model requires the field."""
    from server.tasks.api.models_run import RunRelianceItem, RunRelianceOutput

    assert "namespace" not in RunRelianceItem.model_json_schema().get("required", [])
    item = {"kind": "memory", "key": "k", "state": "returned"}
    answer = RunRelianceOutput.model_validate({"found": True, "items": [item]})
    assert answer.items[0].namespace == ""
    rust = (ROOT / "sdk" / "rust" / "src" / "wire_models.rs").read_text()
    model = rust.split("pub struct RunRelianceItem {")[1].split("}")[0]
    assert '#[serde(default = "default_run_reliance_item_namespace")]' in model


def test_a_revision_is_past_time_only_when_every_receipt_of_it_is() -> None:
    """Fails when one read of today's state beside a read at another time still marks
    the revision, or when a revision every read of which carried a time field is not."""
    assert revisions_of([(H1, V1, True), (H1, V2, True)]) == (Revision(H1, (V1, V2), True),)
    assert revisions_of([(H1, V1, True), (H1, V1, False)]) == (Revision(H1, (V1,), False),)
    # A hashless read of the same stored row counts with the revision that lists it.
    assert revisions_of([(H1, V1, True), ("", V1, False)]) == (Revision(H1, (V1,), False),)
    assert revisions_of([("", V2, True), (H1, V1, False)]) == (
        Revision("", (V2,), True),
        Revision(H1, (V1,), False),
    )


# ----------------------------------------------------------------------- the ladder

_W1 = ("writer-a", "-", "-")
_W2 = ("writer-b", "-", "-")


@pytest.mark.parametrize(
    ("revision", "held", "expected"),
    [
        # 1. hash: the version with the hash the read held
        (Revision(H1, (V1,)), [Held(_W1, V2, H2, True), Held(_W1, V1, H1, True)], ("hash", V1)),
        # a hash under several versions: the one the receipt names, else the newest
        (Revision(H1, (V1,)), [Held(_W1, V3, H1, True), Held(_W1, V1, H1, True)], ("hash", V1)),
        (Revision(H1, ()), [Held(_W1, V3, H1, True), Held(_W1, V1, H1, True)], ("hash", V3)),
        (Revision(H1, (V2,)), [Held(_W1, V3, H1, True), Held(_W1, V1, H1, True)], ("hash", V3)),
        # the hash decides before the version: a rewrite at the same stamp never stands in
        (Revision(H1, (V2,)), [Held(_W1, V2, H2, True), Held(_W1, V1, H1, True)], ("hash", V1)),
        # 2. version: no hash on the receipt, or a hash the history does not hold
        (Revision("", (V2,)), [Held(_W1, V2, H2, True), Held(_W1, V1, H1, True)], ("version", V2)),
        # a writer's hidden row at the version under the other name: one version, readable
        (Revision("", (V2,)), [Held(_W1, V2, "", False), Held(_W1, V2, H2, True)], ("version", V2)),
        # the writer's readable rows at the version under both names: one version
        (Revision("", (V2,)), [Held(_W1, V2, H2, True), Held(_W1, V2, H2, True)], ("version", V2)),
        # a version the caller may not read alone: none, never the version below it
        (Revision("", (V2,)), [Held(_W1, V2, "", False), Held(_W1, V1, H1, True)], ("none", None)),
        (Revision("c" * 64, (V2,)), [Held(_W1, V2, H2, True)], ("version", V2)),
        # 3. nearest_version: the newest at or below, under one identity
        (
            Revision("", (V3,)),
            [Held(_W1, V2, H2, True), Held(_W1, V1, H1, True)],
            ("nearest_version", V2),
        ),
        # two writers hold the key at or below the version: not told apart
        (Revision("", (V3,)), [Held(_W1, V2, H2, True), Held(_W2, V1, H1, True)], ("none", None)),
        # the writer's hidden version between its readable one and the receipt's: none
        (Revision("", (V3,)), [Held(_W1, V2, "", False), Held(_W1, V1, H1, True)], ("none", None)),
        # its hidden row at the readable version under the other name: the readable one
        (
            Revision("", (V3,)),
            [Held(_W1, V2, "", False), Held(_W1, V2, H2, True), Held(_W1, V1, H1, True)],
            ("nearest_version", V2),
        ),
        # another writer's hidden version at or below the version: not told apart
        (Revision("", (V3,)), [Held(_W1, V2, H2, True), Held(_W2, V1, "", False)], ("none", None)),
        # a second writer above the version does not count
        (
            Revision("", (V2,)),
            [Held(_W2, V3, H2, True), Held(_W1, V1, H1, True)],
            ("nearest_version", V1),
        ),
        # 4. none: nothing at or below, no version and no hash, or an empty history
        (Revision("", (V1,)), [Held(_W1, V2, H2, True)], ("none", None)),
        (Revision("", ()), [Held(_W1, V1, H1, True)], ("none", None)),
        (Revision(H1, (V1,)), [], ("none", None)),
    ],
)
def test_resolve_takes_the_first_rung_that_holds(
    revision: Revision, held: list[Held], expected: tuple[str, int | None]
) -> None:
    """Fails when a rung is skipped, when a hash held under several versions answers
    with another than the receipt's, when `nearest_version` is given for a key two
    writers hold, when a writer's rows at the version named under the two names are
    taken for two writers, or when a rung answers with a version the caller may not
    read."""
    found = resolve(revision, held)
    assert (found.match, found.held.version if found.held else None) == expected
    assert found.held is None or found.held.readable


def test_resolve_reads_the_shared_copy_at_the_receipts_version() -> None:
    """Fails when a version the history of shared copies holds answers `none` or a
    neighbour of the memory history, or when a shared copy stands in for a version the
    memory history holds or for a hash it holds."""
    below = [Held(_W1, V1, H1, True)]
    assert resolve(Revision("", (V2,)), below, {V2}) == ("version", None, V2)
    assert resolve(Revision("", (V2,)), [], {V2}) == ("version", None, V2)
    # The memory history comes first: its hash, then its version.
    assert resolve(Revision(H1, (V2,)), below, {V2}) == ("hash", below[0], 0)
    assert resolve(Revision("", (V1,)), below, {V1}) == ("version", below[0], 0)
    # Another version of the shared copy is not the one the read held.
    assert resolve(Revision("", (V2,)), below, {V3}) == ("nearest_version", below[0], 0)
    assert resolve(Revision("", (V2,)), [], {V3}) == ("none", None, 0)


def test_resolve_answers_none_below_the_lowest_version_of_a_cut_list() -> None:
    """A ladder that lists the newest versions of a key and no more (`floor`: the lowest
    one it lists) may hold the version a receipt names below them. Fails when a version
    named below the floor is answered by a neighbour, by another writer's row at that
    version or by the shared copy: only a content hash names a version there."""
    held = [Held(_W2, V3, H2, True), Held(_W1, V1, H1, True)]
    # The second writer's list is cut at V3: it may hold V2, so the first writer's V1
    # is not the nearest version of the key.
    assert resolve(Revision("", (V2,)), held, floor=V3) == ("none", None, 0)
    assert resolve(Revision("", (V1,)), held, floor=V3) == ("none", None, 0)
    assert resolve(Revision("", (V2,)), held[1:], {V2}, floor=V3) == ("none", None, 0)
    # A hash the history holds is the text itself, whichever list is cut.
    assert resolve(Revision(H1, (V2,)), held, floor=V3) == ("hash", held[1], 0)
    # At the floor and above it every version is listed.
    assert resolve(Revision("", (V3,)), held, floor=V3) == ("version", held[0], 0)
    assert resolve(Revision("", (V2,)), held, floor=V1) == ("nearest_version", held[1], 0)


# ------------------------------------------------------------------- the validator


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"run_id": "r1", "request_id": "q1"},
        {"request_id": "q1", "namespaces": ["team"]},
        {"run_id": "r1", "namespaces": ["team"], "include_content": True},
        {"run_id": "r1", "keys": [f"k{n}" for n in range(201)]},
    ],
)
def test_the_input_names_one_label_and_reads_content_in_one_namespace(body: dict) -> None:
    """Fails when a call with no id, with both, or with content over several namespaces
    is accepted: each would read receipts no window bounds, or text of a namespace
    whose removal rules the call did not read."""
    from pydantic import ValidationError as Invalid

    with pytest.raises(Invalid):
        RunRelianceInput(org="o", namespace="n", **body)


def test_a_run_id_or_a_request_id_alone_is_accepted() -> None:
    assert RunRelianceInput(org="o", namespace="n", run_id="r1").request_id == ""
    by_request = RunRelianceInput(org="o", namespace="n", request_id="q1", include_content=True)
    assert (by_request.run_id, by_request.keys) == ("", [])


# -------------------------------------------------------------------- the coverage


def _gaps(coverage: Any) -> list[tuple[str, str, int | None]]:
    return [(gap.kind, gap.reason, gap.count) for gap in coverage.gaps]


def test_a_run_with_no_receipt_is_never_complete() -> None:
    """Fails when an empty list reads as "nothing was served", or when a namespace with
    no receipt as old as the run reads as one whose receipts were kept."""
    from server.tasks.app.run_as_served import reliance_coverage

    empty = reliance_coverage("n", [], kept=True, truncated=False, content=None)
    assert empty.complete is False and _gaps(empty) == [("receipts", "not_recorded", None)]
    unkept = reliance_coverage("n", [], kept=False, truncated=False, content=None)
    assert _gaps(unkept) == [
        ("receipts", "before_retained_history", None),
        ("receipts", "not_recorded", None),
    ]
    items = reliance(
        [_served("served", [(H1, V1)])], [Reported("served"), Reported("unrecorded")], "n"
    )
    reported = reliance_coverage("n", items, kept=True, truncated=True, content=None)
    assert _gaps(reported) == [("receipts", "not_recorded", 1), ("receipts", "cut", None)]
    served = reliance_coverage("n", items[:1], kept=True, truncated=False, content=None)
    assert served.complete is True and [k.kind for k in served.kinds] == ["receipts"]
    assert served.kinds[0].level == "identified" and served.record_defaulted is True
    assert served.summary.startswith("Receipts as recorded at ")


def test_the_coverage_of_content_counts_what_was_not_returned() -> None:
    """Fails when a revision that is not returned leaves the answer complete, or when
    a nearest-version match still reads as exact."""
    from server.tasks.app.run_as_served import Content, reliance_coverage

    items = reliance([_served("k", [(H1, V1)])], [], "n")
    exact = reliance_coverage("n", items, kept=True, truncated=False, content=Content())
    assert exact.complete is True and exact.retention_days is None
    assert [(k.kind, k.level) for k in exact.kinds] == [
        ("receipts", "identified"),
        ("memory", "exact"),
        ("documents", "identified"),
        ("skills", "exact"),
    ]
    content = Content(
        not_recorded={"memory": 2, "skills": 1},
        retention_window=3,
        retention_days=30,
        nearest=True,
        cut={"documents"},
    )
    partial = reliance_coverage("n", items, kept=True, truncated=True, content=content)
    assert partial.complete is False
    # The window that removed the keys counted under `retention_window` is named.
    assert partial.retention_days == 30
    assert [(k.kind, k.level) for k in partial.kinds][1] == ("memory", "identified")
    assert _gaps(partial) == [
        ("receipts", "cut", None),
        ("memory", "retention_window", 3),
        ("memory", "not_recorded", 2),
        ("skills", "not_recorded", 1),
        ("documents", "cut", None),
    ]


# ------------------------------------------------------------ the content read


def _memory_content(monkeypatch: pytest.MonkeyPatch, admit: Any) -> tuple[Any, list[str]]:
    """A call that reads the content of one memory item whose receipt names a version
    the history does not hold, with the delivery barrier `admit` and every statement of
    the read recorded in the order sent: the call, and the record."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import past_time
    from server.memory.app.search import pg_validation
    from server.memory.store import past_time as store
    from server.tasks.app import run_as_served

    sent: list[str] = []

    def statement(name: str, answer: Any) -> Any:
        async def read(*_a: Any, **_k: Any) -> Any:
            sent.append(name)
            return answer

        return read

    async def barrier(org: str, namespaces: list[str], *, owed: int, **_kw: object) -> None:
        sent.append("barrier")
        await admit()

    held = {"k": [_listed(("writer-a", "-", "-", "k"), V1, H1)]}
    monkeypatch.setattr(pg_validation, "admit", barrier)
    monkeypatch.setattr(past_time, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(store, "ladder", statement("ladder", (held, {})))
    monkeypatch.setattr(store, "shared_ladder", statement("shared ladder", ({}, {})))
    monkeypatch.setattr(store, "versions_naming", statement("versions", {}))
    monkeypatch.setattr(store, "bounds_and_heads", statement("heads", ({}, {}, None)))
    monkeypatch.setattr(past_time, "_fence_and_sizes", statement("ledger", (past_time.Fence(), {})))
    monkeypatch.setattr(past_time, "_refused", statement("probe", set()))
    items = reliance([_served("k", [("", V2)])], [], "n")
    label = runs_store.run_label("r1", (T0, T1))
    return lambda: run_as_served.read_content("o", "n", items, label, None, started_s=0), sent


async def test_a_fenced_shared_copy_is_not_answered_by_another_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run was served the namespace's shared copy of a key one writer also holds a
    lower version of, and an erasure that may reach the shared copies is unfinished.
    Fails when the fence hides that the history of shared copies holds the receipt's
    version: the revision then falls to the nearest version and returns the writer's
    own text as what the run was served. Fails too when the answer shows the copy of
    today."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import past_time
    from server.memory.store import past_time as store
    from server.tasks.app import run_as_served

    sent: list[str] = []

    def statement(name: str, answer: Any) -> Any:
        async def read(*_a: Any, **_k: Any) -> Any:
            sent.append(name)
            return answer

        return read

    async def admitted(*_a: Any, **_k: Any) -> None:
        return None

    mine = [_listed(("writer-a", "-", "-", "k"), V1, H1)]
    monkeypatch.setattr(past_time, "_admit", admitted)
    monkeypatch.setattr(past_time, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(store, "ladder", statement("ladder", ({"k": mine}, {})))
    # The history of shared copies holds the receipt's version, and the copy is current.
    monkeypatch.setattr(store, "shared_ladder", statement("ladder", ({"k": [(V2, False)]}, {})))
    monkeypatch.setattr(store, "shared_heads", statement("heads", {"k": (V2, False)}))
    monkeypatch.setattr(store, "shared_rows", statement("shared text", []))
    monkeypatch.setattr(past_time, "shared_fenced", statement("ledger", True))
    monkeypatch.setattr(store, "versions_naming", statement("the writer's text", {}))
    monkeypatch.setattr(store, "bounds_and_heads", statement("heads", ({}, {}, None)))
    monkeypatch.setattr(past_time, "_fence_and_sizes", statement("ledger", (past_time.Fence(), {})))
    monkeypatch.setattr(past_time, "_refused", statement("probe", set()))

    fenced = await past_time.shared_versions_served("o", "n", [("k", V2)], 0)
    assert fenced.held == {("k", V2)} and fenced.served == {} and fenced.heads == {}

    sent.clear()
    items = reliance([_served("k", [("", V2)])], [], "n")
    label = runs_store.run_label("r1", (T0, T1))
    content = await run_as_served.read_content("o", "n", items, label, None, started_s=0)

    [revision] = content.revisions[(MEMORY, "k")]
    assert (revision.match, revision.served) == ("none", None)
    assert "the writer's text" not in sent and content.nearest is False
    assert content.now[(MEMORY, "k")].found is False
    assert content.not_recorded == {"memory": 1}


@pytest.mark.parametrize("cut_list", ["memory", "shared"])
async def test_a_version_below_a_cut_list_is_not_answered_by_a_neighbour(
    monkeypatch: pytest.MonkeyPatch, cut_list: str
) -> None:
    """A key holds more versions than a ladder lists, under a second writer (`memory`)
    or as the namespace's shared copy (`shared`), and a receipt names a version below
    the lowest one listed, above a lower version the first writer holds. Fails when the
    revision is answered with that writer's text as the nearest version: the versions
    the list left out may hold the one named. The answer is `none`, the cut is listed
    under memory, and no text is read."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import past_time
    from server.memory.store import past_time as store
    from server.tasks.app import run_as_served

    def statement(answer: Any) -> Any:
        async def read(*_a: Any, **_k: Any) -> Any:
            return answer

        return read

    async def admitted(*_a: Any, **_k: Any) -> None:
        return None

    whole: list[tuple[Any, int]] = []

    async def versions_naming(org: str, namespace: str, asked: Any, **kw: Any) -> dict:
        whole.extend(kw["whole"])
        return {}

    mine = _listed(("writer-a", "-", "-", "k"), V1, H1)
    theirs = _listed(("writer-b", "-", "-", "k"), V3, H2)
    if cut_list == "memory":
        ladder: Any = ({"k": [theirs, mine]}, {"k": V3})
        shared: Any = ({}, {})
    else:
        ladder = ({"k": [mine]}, {})
        shared = ({"k": [(V3, False)]}, {"k": V3})
    monkeypatch.setattr(past_time, "_admit", admitted)
    monkeypatch.setattr(past_time, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(store, "ladder", statement(ladder))
    monkeypatch.setattr(store, "shared_ladder", statement(shared))
    monkeypatch.setattr(store, "shared_heads", statement({"k": (V3, False)}))
    monkeypatch.setattr(store, "versions_naming", versions_naming)
    monkeypatch.setattr(store, "bounds_and_heads", statement(({}, {}, None)))
    monkeypatch.setattr(past_time, "_fence_and_sizes", statement((past_time.Fence(), {})))
    monkeypatch.setattr(past_time, "_refused", statement(set()))

    items = reliance([_served("k", [("", V2)])], [], "n")
    label = runs_store.run_label("r1", (T0, T1))
    content = await run_as_served.read_content("o", "n", items, label, None, started_s=0)

    [revision] = content.revisions[(MEMORY, "k")]
    assert (revision.match, revision.served) == ("none", None)
    assert content.nearest is False and content.cut == {"memory"}
    # No version is read for its text: a key read for its guards alone names none whole.
    assert whole == []
    assert content.not_recorded == {"memory": 1}


@pytest.mark.parametrize("erasure", [True, False], ids=["a user's erasure", "no erasure"])
async def test_a_key_no_revision_matched_is_judged_over_its_versions(
    monkeypatch: pytest.MonkeyPatch, erasure: bool
) -> None:
    """A run read a version of a key the history no longer holds. One writer holds the
    key, with a version a consolidation wrote. While a user's erasure is unfinished
    that version hides the key from a read by key. Fails when the item then shows the
    row of today: its guards were judged over no version of the key, and the answer
    tells the key from one that never existed. Fails too when a version is read for
    its text, or when the key shows no row of today while no erasure is unfinished."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app import past_time
    from server.memory.store import past_time as store
    from server.memory.store.rows import MemoryRow
    from server.tasks.app import run_as_served

    written = T0.replace(tzinfo=UTC)
    holder = ("writer-a", "-", "-", "k")

    def row(version: int, tags: list[str]) -> MemoryRow:
        return MemoryRow(
            memory_id=f"k-{version}",
            org="o",
            namespace="n",
            agent="writer-a",
            user_id="-",
            session_id="-",
            memory_key="k",
            memory_type="semantic",
            value="",
            confidence=1.0,
            version=version,
            pinned=False,
            created_at=written,
            expires_at=None,
            tags=tags,
        )

    history = [row(V3, []), row(V2, ["consolidated"])]

    def statement(answer: Any) -> Any:
        async def read(*_a: Any, **_k: Any) -> Any:
            return answer

        return read

    named: list[tuple[Any, int]] = []
    whole: list[tuple[Any, int]] = []

    async def versions_naming(org: str, namespace: str, asked: Any, **kw: Any) -> dict:
        named.extend(asked)
        whole.extend(kw["whole"])
        return {(key, v): [r for r in history if r.version <= v] for key, v in asked}

    bounds = store.KeyBounds(
        newest=V3,
        last_delete=None,
        next_above=None,
        anonymized_through=None,
        high=False,
        first_write=written,
        newest_sha256="",
        newest_status="active",
    )
    heads = {holder: {"n": store.Head(V3, None, None, written, "active")}}
    fence = past_time.Fence(users=frozenset({"erased-user"})) if erasure else past_time.Fence()
    monkeypatch.setattr(past_time, "_admit", statement(None))
    monkeypatch.setattr(past_time, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(past_time.settings, "retention_memory_days", 0)
    monkeypatch.setattr(
        store,
        "ladder",
        statement(({"k": [_listed(holder, V3, H2), _listed(holder, V2, H1)]}, {})),
    )
    monkeypatch.setattr(store, "shared_ladder", statement(({}, {})))
    monkeypatch.setattr(store, "versions_naming", versions_naming)
    monkeypatch.setattr(
        store, "bounds_and_heads", statement(({holder: {"n": bounds}}, heads, None))
    )
    monkeypatch.setattr(past_time, "_fence_and_sizes", statement((fence, {})))
    monkeypatch.setattr(past_time, "_refused", statement(set()))

    # The receipt names a version below every version the history holds of the key.
    items = reliance([_served("k", [("", V1)])], [], "n")
    label = runs_store.run_label("r1", (T0, T1))
    content = await run_as_served.read_content("o", "n", items, label, None, started_s=0)

    [revision] = content.revisions[(MEMORY, "k")]
    assert (revision.match, revision.served) == ("none", None)
    today = content.now[(MEMORY, "k")]
    assert (today.found, today.version) == ((False, "") if erasure else (True, str(V3)))
    # The key's versions are read at its newest version, with no version read for its text.
    assert (named, whole) == ([(holder, V3)], [])


def test_a_key_the_guards_hide_shows_no_row_of_today() -> None:
    """While an erasure that may reach a key is unfinished, and once the key's retention
    window has passed, the item shows no row of today, as an item of a key the history
    never held shows none. Fails when such a key shows today's version: the answer
    would then tell it from a key that never existed, before the erasure or the window
    removes its row."""
    from server.memory.app.past_time import KeyAnswer, VersionsRead
    from server.memory.domain.past_time import Decision
    from server.memory.store.past_time import Head
    from server.tasks.app.run_as_served import _item_now

    holder = ("writer-a", "-", "-", "k")
    at = T0.replace(tzinfo=UTC)
    head = Head(V2, None, None, at, "active")

    def today(*answers: KeyAnswer) -> tuple[bool, str]:
        asked = {(holder, V1 + n): answer for n, answer in enumerate(answers)}
        shown, _, _ = _item_now(holder, VersionsRead(asked, {holder: {"n": head}}, {}, None), at)
        return shown.found, shown.version

    held = KeyAnswer(Decision("no_recorded_assertion"))
    assert today(held) == (True, str(V2))
    fenced = KeyAnswer(Decision("no_recorded_assertion"), dropped=True)
    assert today(fenced) == (False, "")
    # One version the fence hides is enough: the head lies above it.
    assert today(held, fenced) == (False, "")
    assert today(KeyAnswer(Decision("not_retained"))) == (False, "")


async def test_postgres_barrier_then_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the Postgres authority the content read waits once at the delivery barrier
    a read by key waits at, before its first statement. Fails when a statement is sent
    before the wait, or when the request waits a second time."""

    async def met() -> None:
        return None

    read, sent = _memory_content(monkeypatch, met)
    content = await read()
    assert sent[:2] == ["barrier", "ladder"] and sent.count("barrier") == 1
    assert {"shared ladder", "versions", "heads", "ledger"} <= set(sent)
    # The history holds no row at the version the ladder named: no text, and counted.
    [revision] = content.revisions[(MEMORY, "k")]
    assert (revision.match, revision.served) == ("none", None)
    assert content.not_recorded == {"memory": 1}


async def test_projection_behind_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the wait the call answers 503 PROJECTION_BEHIND. Fails when a statement of
    the content read is sent first: the history then lacks the write of a moment ago,
    and the answer would say a revision is not retained."""
    from server.memory.app.pg_admission import ProjectionBehindError

    async def behind() -> None:
        raise ProjectionBehindError("the namespace's rows are not in ClickHouse yet")

    read, sent = _memory_content(monkeypatch, behind)
    with pytest.raises(ProjectionBehindError) as refused:
        await read()
    assert (refused.value.status_code, refused.value.code) == (503, "PROJECTION_BEHIND")
    assert sent == ["barrier"]


async def test_todays_text_of_many_identities_is_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Items that changed under several identities read today's text in one read, each
    at the name, identity and version its head was judged at, from the history. Fails
    when each identity costs a read, when the read opens an identity axis, when it asks
    another version or name than the head's, when a row labelled high fills an item, or
    when a key the read does not answer gains a text."""
    from types import SimpleNamespace

    from server.memory.app import past_time
    from server.tasks.api.models_run import RunRelianceNow
    from server.tasks.app import run_as_served

    def row(value: str, sensitivity: str = "") -> Any:
        return SimpleNamespace(value=value, sensitivity=sensitivity)

    def key_id(agent: str, key: str) -> tuple[str, str, str, str]:
        return (agent, "-", "-", key)

    reads: list[list[tuple[str, tuple[str, str, str, str], int]]] = []
    # Every agent holds one key of its own at version 5 under the namespace's name, and
    # agent a0 a second one, labelled since, and a third judged under the shadow at
    # version 9. The history no longer holds agent a3's version.
    held = {("n", key_id(f"a{i}", f"k{i}"), 5): row(f"text {i}") for i in range(3)}
    held[("n", key_id("a0", "labelled"), 5)] = row("a text labelled high", "high")
    held[("n-shadow", key_id("a0", "shadowed"), 9)] = row("the shadow's text")

    async def rows_at(_org: str, _ns: str, versions: Any) -> dict[Any, Any]:
        reads.append(list(versions))
        return {v: held[v] for v in versions if v in held}

    monkeypatch.setattr(past_time, "rows_at", rows_at)
    content = run_as_served.Content()
    asked = [*held, ("n", key_id("a3", "k3"), 5)]
    for _, (*_, key), version in asked:
        content.now[(MEMORY, key)] = RunRelianceNow(found=True, version=str(version))
    await run_as_served._todays_values("o", "n", [(n, k) for n, k, _ in asked], content)

    assert reads == [asked]
    now = {key: (item.value, item.withheld) for (_, key), item in content.now.items()}
    assert now == {
        **{f"k{i}": (f"text {i}", "") for i in range(3)},
        "labelled": (None, "high"),
        "shadowed": ("the shadow's text", ""),
        "k3": (None, ""),
    }


# ------------------------------------------- passages under a hidden field class

ONE = "doc://made-up/one"
STORED = "Renewal call. ACME-7 asked for a second seat."
SHOWN = "Renewal call. masked asked for a second seat."


def _document_content(monkeypatch: pytest.MonkeyPatch, stored_in: str = "n") -> Any:
    """A call that reads the content of one document item of namespace `n` whose receipt
    names revision 3 and one passage, which the ingestion `V1`, the live one, stored under
    `stored_in`, holds as `STORED`."""
    from server.knowledge.app import past_time
    from server.tasks.app import run_as_served

    async def receipted(*_a: Any, **_k: Any) -> Any:
        return {ONE: [(3, V1, 0)]}, False

    async def as_served(org: str, namespace: str, named: Any) -> Any:
        assert (org, namespace, named) == ("o", "n", {ONE: [(V1, 0)]})
        return past_time.ServedPassages(
            text={(ONE, V1, 0): STORED},
            stored=frozenset({(ONE, V1)}),
            live={ONE: (3, V1)},
            retired={},
            stored_in={(ONE, V1): stored_in},
        )

    monkeypatch.setattr(runs_store, "receipted_passages", receipted)
    monkeypatch.setattr(past_time, "passages_as_served", as_served)
    items = reliance([_served(ONE, [("", 3)], DOCUMENT)], [], "n")
    label = runs_store.run_label("r1", (T0, T1))
    return lambda: run_as_served.read_content("o", "n", items, label, None, started_s=0)


def _class_declared() -> list[Any]:
    from server.core.field_classes import Declaration

    return [Declaration("n", "customer", "customer_id", "facet:plans/customer")]


async def test_a_reliance_passage_of_the_shadow_is_masked_under_the_shadows_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The passage's ingestion is stored in the namespace's derived shadow, whose document
    holds the value; the namespace's document at the address holds none. Fails when the
    text is masked under the namespace's document, which leaves the shadow's value in
    it."""
    from tests.unit._field_class_world import classed_world

    classed = classed_world(monkeypatch, _class_declared())
    classed.value(ONE, "ACME-7", ns="n~derived")
    read = _document_content(monkeypatch, stored_in="n~derived")

    [masked] = (await read()).revisions[(DOCUMENT, ONE)]
    assert masked.served is not None
    assert [(p.chunk_idx, p.text) for p in masked.served.passages] == [(0, SHOWN)]
    assert [items for items, _, _ in classed.reads] == [[("n~derived", ONE)]]


async def test_a_reliance_passage_masks_the_values_of_a_class_the_request_does_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A passage's `text` is the stored chunk masked under its document, counted under
    the surface `fetch`, and nothing else of the revision moves: its `match`, `version`
    and `since` are those a request that reads the class is answered, with the stored
    text and no values read. A class read while a role it rests on could not be still
    masks."""
    from server.core.field_classes import EVERY
    from tests.unit._field_class_world import classed_world

    classed = classed_world(monkeypatch, _class_declared())
    classed.value(ONE, "ACME-7", ns="n")
    read = _document_content(monkeypatch)

    [masked] = (await read()).revisions[(DOCUMENT, ONE)]
    assert masked.served is not None
    assert [(p.chunk_idx, p.text) for p in masked.served.passages] == [(0, SHOWN)]
    assert (masked.match, masked.served.version, masked.served.since) == ("version", "3", "current")
    assert classed.counted == [("customer_id", "fetch", 1)]
    assert [items for items, _, _ in classed.reads] == [[("n", ONE)]]
    classed.unverified.add("n")
    [unverified] = (await read()).revisions[(DOCUMENT, ONE)]
    assert unverified == masked
    classed.held["n"] = EVERY
    [whole] = (await read()).revisions[(DOCUMENT, ONE)]
    assert whole.served is not None
    assert [(p.chunk_idx, p.text) for p in whole.served.passages] == [(0, STORED)]
    passages = {"served": {"passages"}}
    assert whole.model_dump(exclude=passages) == masked.model_dump(exclude=passages)
    assert len(classed.reads) == len(classed.counted) == 2


async def test_a_reliance_read_whose_classes_cannot_be_read_answers_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Declarations that cannot be read fail the content read with 503
    `field_classes_unavailable` and a 5 s retry hint: no passage is answered."""
    from server.knowledge.app import field_masking

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    read = _document_content(monkeypatch)

    with pytest.raises(field_masking.FieldClassesUnavailable) as refused:
        await read()

    e = refused.value
    assert (e.status_code, e.extra["reason"]) == (503, "field_classes_unavailable")
    assert e.extra["retry_after_s"] == 5 and "ACME-7" not in e.message


async def test_a_reliance_read_through_another_party_masks_its_passages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The classes a request reads are those every party of it reads: `read_content` masks
    the passage for an admin of the namespace whose read runs through a bot or through a
    trusted caller, and for an agent of a bot, where that party's grant lists no class.
    The first request is the reach the audience step binds for `run.reliance`, which the
    read-scope step refuses on a server: `read_content` masks under it all the same. The
    same person alone reads the stored text, with no values read."""
    from server.auth import reach
    from server.knowledge.store import field_classes as store
    from tests.unit._field_class_world import parties_world, requests_with_another_party
    from tests.unit.principals import acting_as, principal

    parties_world(monkeypatch, _class_declared())
    reads: list[list[tuple[str, str]]] = []

    async def item_values(org: str, items: Any, pairs: Any, *, limit: int, **_: Any) -> list[Any]:
        reads.append(list(items))
        return [store.ItemValue("n", ONE, "customer", "ACME-7", "keyword")]

    monkeypatch.setattr(store, "item_values", item_values)
    read = _document_content(monkeypatch)

    async def served(auth: Any, bound: Any) -> str:
        with acting_as(auth), reach.bound(bound, metered=False):
            [revision] = (await read()).revisions[(DOCUMENT, ONE)]
        assert revision.served is not None
        return revision.served.passages[0].text

    requests = await requests_with_another_party(
        monkeypatch, "run.reliance", org="o", namespace="n"
    )
    assert len(requests) == 5
    for auth, bound in requests:
        assert await served(auth, bound) == SHOWN, auth
    assert reads == [[("n", ONE)]] * 5
    alone = principal("admin", org="o", namespaces=("n",), subject="u1", service_account=False)
    assert await served(alone, reach.for_token(alone, "o")) == STORED
    assert len(reads) == 5


# ------------------------------------------------------- the handler and the read


@pytest.fixture(autouse=True)
def _caller_reads_every_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """The keys of a run's report and of the memory items its receipts name take run.get's
    judgment: the caller reads every row at each, unless a case says otherwise. Every
    document and skill its receipts name is stored and read."""
    from server.memory import store as memory_repo

    monkeypatch.setattr(memory_repo, "hidden_keys", _none_hidden)
    _items_stored(monkeypatch)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    from server.tasks.app import run as h

    fake = _FakeCH()
    with patch.object(h, "get_client", return_value=fake):
        yield fake, h


def _receipts(
    key: str,
    seen: list[tuple[str, int]],
    kind: str = MEMORY,
    at: datetime = T0,
    namespace: str = "n",
) -> dict:
    return {
        "namespace": namespace,
        "kind": kind,
        "item_key": key,
        "last_served": at,
        "seen": _triples(seen),
    }


def _reliance(
    h: Any,
    run_id: str = "r1",
    org: str = "o",
    namespace: str = "n",
    namespaces: tuple[str, ...] = (),
) -> RunRelianceOutput:
    return asyncio.run(
        h.handle_run_reliance(
            RunRelianceInput(
                org=org, namespace=namespace, run_id=run_id, namespaces=list(namespaces)
            )
        )
    )


def _readable(h: Any, *names: str) -> Any:
    """The handler with every one of `names` readable: the check is the knowledge
    plane's, tested there."""

    async def readable(org: str, namespace: str, named: list[str]) -> list[str]:
        assert set(named) <= set(names), named
        return [namespace, *dict.fromkeys(n for n in named if n != namespace)]

    return patch.object(h, "readable_namespaces", readable)


def test_an_unknown_run_reads_no_receipt(env) -> None:
    fake, h = env

    out = _reliance(h, "zz")

    assert out.found is False and out.items == [] and out.truncated is False
    assert [kind for kind, _, _ in fake.calls] == ["one"]


def test_the_label_of_a_read_made_outside_a_run_names_no_run(env) -> None:
    """`-` labels a read made outside a run, and `run.begin` never stores a row under it:
    the call is refused before the store is read, so those reads are never listed as a
    run's."""
    from pydantic import ValidationError as Invalid

    fake, h = env

    with pytest.raises(Invalid, match="send exactly one of run_id and request_id"):
        _reliance(h, "-")


def test_the_receipt_read_binds_the_addressed_org_namespace_and_run_id(env) -> None:
    fake, h = env
    fake.one.append(_run_row(org="o", namespace="n", run_id="r1", memories_used=["k1", "k2"]))

    out = _reliance(h, "r1", org="o", namespace="n")

    assert out.found is True and [i.state for i in out.items] == ["not_recorded", "not_recorded"]
    (_, run_sql, run_params), (_, kept_sql, kept_params), (kind, sql, params) = fake.calls
    assert "FROM loom.agent_runs FINAL" in run_sql
    assert run_params == {"org": "o", "ns": "n", "rid": "r1"}
    # Whether receipts were being kept when the run started: one keyed row, no label.
    assert "FROM loom.read_receipts" in kept_sql and "LIMIT 1" in kept_sql
    assert kept_params == {"org": "o", "ns": "n", "start": T0}
    assert kind == "all" and "FROM loom.read_receipts" in sql and "FINAL" not in sql
    assert "WHERE org = {org:String} AND namespace IN {nss:Array(String)}\n" in sql
    assert "AND (namespace = {ns:String} OR (ts >= " in sql and "AND run_id = {rid:String}\n" in sql
    assert params == {
        "org": "o",
        "ns": "n",
        "nss": ["n"],
        "memory_in": ["n"],
        "rid": "r1",
        "opened": T0,
        "closed": params["closed"],
        "reported": ["k1", "k2"],
        "named": [0, 0],
        "memory": MEMORY,
        "recalled": [MEMORY, DOCUMENT, SKILL, CODE_CATCH_UP],
        "pairs": runs_store.RECEIPT_PAIRS + 1,
        # Every item the judgment may take, so one left out holds no place in the cut.
        "lim": h.STORED_KEYS_JUDGED_MAX + 1,
    }


def test_the_statement_selects_no_reader_column_and_the_answer_has_no_hash_or_reader_field(
    env,
) -> None:
    fake, h = env
    fake.one.append(_run_row(memories_used=["k1"]))
    fake.all.append([_receipts("k1", [(H1, V1)]), _receipts("k2", [(H2, 0)])])

    out = _reliance(h)

    sql = fake.calls[-1][1]
    for column in ("actor", "token_id", "agent", "user_id", "session_id", "request_id"):
        assert column not in sql, column
    assert "operation" not in sql
    text = out.model_dump_json()
    assert H1 not in text and H2 not in text
    readers = {"actor", "token_id", "agent", "user_id", "session_id", "request_id", "operation"}
    hashes = {"sha256", "content_sha256", "hash"}
    # A served revision's `actor` is the writer of that version, as memory.get returns
    # it; no model names who read.
    writers = {"RunRelianceServed": {"actor"}}
    for model in (RunRelianceOutput, *_nested_models(RunRelianceOutput)):
        named = set(model.model_fields) - writers.get(model.__name__, set())
        assert not (named & (readers | hashes)), model.__name__
    # The hash still tells two contents apart: each is one revision.
    assert [len(i.revisions) for i in out.items] == [1, 1]
    assert out.items[1].revisions[0].versions == []


def _nested_models(model: Any) -> list[Any]:
    from pydantic import BaseModel

    found: list[Any] = []
    for info in model.model_fields.values():
        for arg in getattr(info.annotation, "__args__", ()):
            if isinstance(arg, type) and issubclass(arg, BaseModel):
                found += [arg, *_nested_models(arg)]
    return found


def test_a_cut_answer_says_so_and_keeps_every_reported_item(env) -> None:
    fake, h = env
    # The statement orders a reported item first and asks for one row more than it keeps.
    rows = [_receipts("reported", [(H1, V1)])] + [
        _receipts(f"k{i:03d}", [(H1, V1)]) for i in range(runs_store.DERIVED_LIMIT)
    ]
    fake.one.append(_run_row(memories_used=["reported", "unrecorded"]))
    fake.all.append(rows)

    out = _reliance(h)

    assert out.truncated is True
    assert [(i.key, i.state) for i in out.items[:2]] == [
        ("reported", "reported"),
        ("unrecorded", "not_recorded"),
    ]
    recorded = [i for i in out.items if i.state != "not_recorded"]
    assert len(recorded) == runs_store.DERIVED_LIMIT
    assert rows[-1]["item_key"] not in {i.key for i in out.items}


def test_a_cut_history_is_a_gap_of_its_kind_and_not_a_cut_list(env) -> None:
    """A key with more versions than the ladder names, or a document with more passages
    than are read, cuts the text of that item and no item of the list. Fails when the
    answer says its list is cut, which sends the caller to `keys` for an item the
    answer already holds, when the coverage lists a cut of the receipts, or when the
    answer reads as complete."""
    from server.tasks.app import run_as_served

    fake, h = env
    # The run, then a receipt as old as its start: the receipts were being kept.
    fake.one += [_run_row(), {"kept": 1}]
    fake.all.append([_receipts("k", [(H1, V1)])])

    async def read_content(*_a: Any, **_k: Any) -> run_as_served.Content:
        return run_as_served.Content(cut={"memory", "documents"})

    with patch.object(run_as_served, "read_content", read_content):
        out = asyncio.run(
            h.handle_run_reliance(
                RunRelianceInput(org="o", namespace="n", run_id="r1", include_content=True)
            )
        )

    assert [i.key for i in out.items] == ["k"] and out.truncated is False
    assert out.coverage is not None and out.coverage.complete is False
    assert _gaps(out.coverage) == [("memory", "cut", None), ("documents", "cut", None)]


def test_a_report_holds_no_more_keys_than_the_cap() -> None:
    # Reported items sort first, so the cut keeps them all only while this holds.
    (bound,) = [
        m.max_length
        for m in RunCompleteInput.model_fields["memories_used"].metadata
        if hasattr(m, "max_length")
    ]
    assert bound <= runs_store.DERIVED_LIMIT


def test_a_cut_answer_keeps_the_first_pairs_of_an_item(env) -> None:
    fake, h = env
    # Highest version first, as the statement sorts them; one pair more than is kept.
    pairs = [("", V1 + n) for n in range(runs_store.RECEIPT_PAIRS, -1, -1)]
    fake.one.append(_run_row())
    fake.all.append([_receipts("k", pairs), _receipts("other", [(H1, V1)])])

    out = _reliance(h)

    assert out.truncated is True
    listed = [int(r.versions[0]) for r in out.items[0].revisions]
    assert listed == [V1 + n for n in range(runs_store.RECEIPT_PAIRS, 0, -1)]


def _read_both_ways(versions: int) -> list[tuple[str, int]]:
    """`versions` versions of one item, each read with its hash and without, highest
    first as the statement sorts them."""
    return [pair for n in range(versions, 0, -1) for pair in ((f"{n:064x}", V1 + n), ("", V1 + n))]


def test_the_pair_cap_counts_a_version_read_with_and_without_its_hash_twice(env) -> None:
    fake, h = env
    half = runs_store.RECEIPT_PAIRS // 2
    # Each call reads its run row, then whether receipts were kept by its start.
    fake.one.extend([_run_row(), None, _run_row()])
    # Half the cap's count of versions fills it; the pair past it names no revision.
    fake.all.append([_receipts("k", [*_read_both_ways(half), ("", 0)])])
    # One version more is two pairs more: the statement returns one pair more than is kept.
    fake.all.append([_receipts("k", _read_both_ways(half + 1)[: runs_store.RECEIPT_PAIRS + 1])])

    nothing_dropped, lowest_dropped = _reliance(h), _reliance(h)

    # Cut, with every version the record holds listed.
    assert nothing_dropped.truncated is True
    listed = [[int(v) for v in r.versions] for r in nothing_dropped.items[0].revisions]
    assert listed == [[V1 + n] for n in range(half, 0, -1)]
    # Cut, with fewer versions listed than the cap's count: the highest of them.
    assert lowest_dropped.truncated is True
    listed = [[int(v) for v in r.versions] for r in lowest_dropped.items[0].revisions]
    assert listed == [[V1 + n] for n in range(half + 1, 1, -1)]


def test_an_answer_within_both_caps_is_not_cut(env) -> None:
    fake, h = env
    pairs = [("", V1 + n) for n in range(runs_store.RECEIPT_PAIRS)]
    fake.one.append(_run_row())
    fake.all.append([_receipts(f"k{i:03d}", pairs) for i in range(runs_store.DERIVED_LIMIT)])

    out = _reliance(h)

    assert out.truncated is False and len(out.items) == runs_store.DERIVED_LIMIT


def test_versions_are_decimal_strings(env) -> None:
    fake, h = env
    fake.one.append(_run_row())
    fake.all.append(
        [
            _receipts("k", [(H1, V2), (H1, V1)], at=datetime(2026, 9, 11, 12, 0, 5)),
            _receipts("docs://guide", [("", 3)], kind=DOCUMENT),
        ]
    )

    out = _reliance(h)

    memory, document = out.items
    # A memory version is above 2^53: a JSON number would lose its last digits.
    assert V1 > 2**53
    assert memory.revisions[0].versions == [str(V1), str(V2)]
    assert memory.last_served_at == "2026-09-11T12:00:05.000Z"
    assert (document.kind, document.key) == (DOCUMENT, "docs://guide")
    assert document.revisions[0].versions == ["3"]


@pytest.mark.parametrize("named", [(), ("team",)], ids=["the_runs_namespace", "a_named_one"])
def test_a_failed_receipt_read_fails_the_call(env, named: tuple[str, ...]) -> None:
    fake, h = env
    fake.one.append(_run_row(memories_used=["k1"]))

    async def failing(sql, params=None):
        raise RuntimeError("read deadline")

    fake.query_all = failing

    # No partial answer: a failed read never prints a report as having no record, or a
    # run as having read nothing in a named namespace.
    with _readable(h, "team"), pytest.raises(RuntimeError, match="read deadline"):
        _reliance(h, namespaces=named)


def test_the_named_namespaces_are_checked_before_the_run_row_is_read(env) -> None:
    """A refusal does not depend on whether the run exists: a check made after the row
    read would answer `found: false` for a missing run and refuse for a stored one."""
    from server.core.errors import AuthInsufficientError

    fake, h = env

    async def refusing(org: str, namespace: str, names: list[str]) -> list[str]:
        raise AuthInsufficientError("viewer on o/secret is required")

    with patch.object(h, "readable_namespaces", refusing), pytest.raises(AuthInsufficientError):
        _reliance(h, "zz", namespaces=("secret",))

    assert fake.calls == []


def test_the_read_binds_the_checked_namespaces_and_each_item_names_its_own(env) -> None:
    fake, h = env
    fake.one.append(_run_row(org="o", namespace="n", run_id="r1", memories_used=["k1"]))
    fake.all.append(
        [
            _receipts("k1", [(H1, V1)]),
            _receipts("k1", [(H2, V2)], namespace="team"),
            _receipts("docs://guide", [("", 3)], kind=DOCUMENT, namespace="kb"),
        ]
    )

    with _readable(h, "team", "kb", "n"):
        out = _reliance(h, namespaces=("team", "n", "kb", "team"))

    params = fake.calls[-1][2]
    # The run's namespace once, then each other name once, in the order named.
    assert (params["ns"], params["nss"]) == ("n", ["n", "team", "kb"])
    assert [(i.namespace, i.kind, i.key, i.state) for i in out.items] == [
        ("n", MEMORY, "k1", "reported"),
        ("team", MEMORY, "k1", "returned"),
        ("kb", DOCUMENT, "docs://guide", "returned"),
    ]


def test_a_missing_run_is_not_found_whatever_was_named(env) -> None:
    fake, h = env

    with _readable(h, "team"):
        out = _reliance(h, "zz", namespaces=("team",))

    assert out.found is False and out.items == []
    # The run row alone was read: no receipt of a named namespace.
    assert [kind for kind, _, _ in fake.calls] == ["one"]


@pytest.mark.parametrize(
    ("read_s", "shaped_s", "bound_s"),
    [
        (30.0, 30.0, 30),
        (0.0, 30.0, 30),
        (10.0, 30.0, 10),
        (60.0, 30.0, 30),
        (30.0, 0.5, 0.5),
        (30.0, 0.0, 30),
        (0.0, 0.0, None),
    ],
    ids=[
        "equal",
        "no_read_deadline",
        "shorter_deadline",
        "longer_deadline",
        "fraction",
        "no_time_ceiling",
        "neither",
    ],
)
def test_no_read_of_the_items_runs_under_the_caller_shaped_ceilings(
    env, monkeypatch, read_s: float, shaped_s: float, bound_s: float | None
) -> None:
    """The receipt read groups the receipts of every key under the run's labels, those of
    keys the caller is not served too, so no caller-shaped row or memory ceiling refuses
    it: whether one did would follow those receipts. Its grouping spills to disk, and
    its time is bounded by the caller-shaped time ceiling, as set, or by the read
    deadline where that is shorter: with one of them 0 the other bounds it, and with both
    0 nothing does, so no time limit is sent. The point read of the run's row and the one
    keyed row that says receipts were kept are not caller-shaped either."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_timeout_read_s", read_s)
    monkeypatch.setattr(settings, "ch_caller_shaped_max_execution_s", shaped_s)
    fake, h = env
    fake.one.append(_run_row())
    sent: list[tuple[str, bool, dict[str, Any]]] = []
    query_one, query_all = fake.query_one, fake.query_all

    def note(kind: str, sql: str) -> None:
        sent.append((kind, ch_core.caller_shaped_var.get(), ch_core.statement_settings(sql)))

    async def one(sql, params=None):
        note("one", sql)
        return await query_one(sql, params)

    async def every(sql, params=None):
        note("all", sql)
        return await query_all(sql, params)

    fake.query_one, fake.query_all = one, every

    _reliance(h)

    assert [(kind, shaped) for kind, shaped, _ in sent] == [
        ("one", False),
        ("one", False),
        ("all", False),
    ]
    read = sent[-1][2]
    assert "max_rows_to_read" not in read and "max_memory_usage" not in read
    assert read["max_bytes_before_external_group_by"] == runs_store._RECEIPTS_SPILL_BYTES
    assert read.get("max_execution_time") == bound_s


# A statement ClickHouse stopped at its `max_execution_time`.
_TIMED_OUT = RuntimeError(
    "Code: 159. DB::Exception: Timeout exceeded: elapsed 10.000123 seconds, maximum: 10. "
    "(TIMEOUT_EXCEEDED)"
)


class _Failing:
    """A client whose every read raises `error`."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def query_all(self, sql: str, params: Any = None) -> Any:
        raise self.error


@pytest.mark.parametrize(
    ("read_s", "shaped_s", "bound_s"),
    [(30.0, 10.0, 10.0), (5.0, 30.0, 5.0), (0.0, 0.5, 0.5)],
    ids=["time_ceiling", "read_deadline", "fraction_alone"],
)
def test_a_receipt_read_stopped_at_its_time_bound_answers_504(
    monkeypatch, read_s: float, shaped_s: float, bound_s: float
) -> None:
    """Fails when the receipt read, stopped by ClickHouse at the time bound it was sent,
    fails the op with 500 instead of the 504 a read past its deadline answers, or names
    another bound than the one in force: the lower of the read deadline and the
    caller-shaped time ceiling."""
    from server.core.errors import BackendTimeoutError
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_timeout_read_s", read_s)
    monkeypatch.setattr(settings, "ch_caller_shaped_max_execution_s", shaped_s)
    label = runs_store.run_label("r1", (T0, T0))
    with pytest.raises(BackendTimeoutError) as stopped:
        asyncio.run(
            runs_store.receipted_items(_Failing(_TIMED_OUT), "o", "n", label, [], memory_in=["n"])
        )
    assert stopped.value.status_code == 504
    assert stopped.value.extra == {"statement_class": "read", "timeout_s": bound_s}
    assert str(stopped.value) == f"ClickHouse read statement exceeded {bound_s:g} s"


def test_a_receipt_read_failing_otherwise_fails_with_its_own_error() -> None:
    """Fails when an error of the receipt read other than its time limit is answered as
    a timeout."""
    other = RuntimeError("Code: 210. DB::NetException: Connection refused. (NETWORK_ERROR)")
    label = runs_store.run_label("r1", (T0, T0))
    with pytest.raises(RuntimeError) as failed:
        asyncio.run(runs_store.receipted_items(_Failing(other), "o", "n", label, [], memory_in=[]))
    assert failed.value is other


@pytest.mark.parametrize(
    ("label", "narrow"),
    [
        (runs_store.run_label("r1", (T0, T0)), "one run id for each run"),
        (
            runs_store.run_label("r1", (T0, T0), SESSION_RUN),
            "close the run, and open the next one in a new MCP session",
        ),
        (
            runs_store.request_label("q1", admin=["n"], own_subjects=[]),
            "one request id for each request",
        ),
    ],
    ids=["own_id", "session_run", "request"],
)
def test_a_passage_read_past_a_ceiling_is_refused_with_the_way_to_narrow_it(
    label: runs_store.ReceiptLabel, narrow: str
) -> None:
    """The read of the passages of the documents an answer lists reads their receipts
    alone, so it stays caller-shaped. A run opened in an MCP session has an id of its own,
    and its read grows with the receipts of the session's run: the refusal names what
    bounds those, not a run id."""
    over = RuntimeError(
        "Code: 241. DB::Exception: Query memory limit exceeded: would use 3.74 GiB "
        "(attempt to allocate chunk of 4.00 MiB), maximum: 3.73 GiB: While executing "
        "AggregatingTransform. (MEMORY_LIMIT_EXCEEDED)"
    )

    class Capped:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            # As the client does for a statement's own cap inside the scope.
            ch_core._raise_if_caller_cap(over)
            raise over

    with pytest.raises(ValidationError) as refused:
        asyncio.run(runs_store.receipted_passages(Capped(), "o", "n", label, ["docs://guide"]))
    assert str(refused.value).endswith(f"narrow it ({narrow})")


def test_a_closed_run_with_no_report_lists_no_reported_item(env) -> None:
    fake, h = env
    # The row holds no report.
    fake.one.append(_run_row(status="completed", memories_used=[]))
    fake.all.append([_receipts("k1", [(H1, V1)])])

    out = _reliance(h)

    assert [(i.key, i.state) for i in out.items] == [("k1", "returned")]
    assert fake.calls[-1][2]["reported"] == []


# ------------------------------------------------------------- the version a report names


def test_a_reported_version_the_run_was_served_reads_reported_and_served(env) -> None:
    fake, h = env
    # The run was served two contents of the key; the report names the older one.
    fake.one.append(_run_row(memories_used=["k"], used_versions=[V1]))
    fake.all.append([_receipts("k", [(H2, V2), (H1, V1)])])

    [item] = _reliance(h).items

    assert item.state == "reported_and_served"
    # The answer says which served revision was named, as decimal text.
    assert item.reported_version == str(V1)
    assert [r.versions for r in item.revisions] == [[str(V2)], [str(V1)]]


def test_a_reported_version_never_served_reads_reported_and_is_answered(env) -> None:
    fake, h = env
    fake.one.append(_run_row(memories_used=["k", "unread"], used_versions=[V3, V3]))
    fake.all.append([_receipts("k", [(H1, V1)])])

    served, unread = _reliance(h).items

    # A report alone never reaches the state: the record holds no read at that version.
    assert (served.state, served.reported_version) == ("reported", str(V3))
    assert [r.versions for r in served.revisions] == [[str(V1)]]
    # No read of the key on record, whatever version the report names.
    assert (unread.state, unread.reported_version) == ("not_recorded", str(V3))


def test_a_report_with_no_version_reads_reported(env) -> None:
    fake, h = env
    # One key with a version, one reported as unknown, and one item nobody reported.
    fake.one.append(_run_row(memories_used=["named", "unknown"], used_versions=[V1, 0]))
    fake.all.append(
        [
            _receipts("named", [(H1, V1)]),
            _receipts("unknown", [(H1, V1)]),
            _receipts("unreported", [(H1, V1)]),
        ]
    )

    named, unknown, unreported = _reliance(h).items

    assert (named.state, named.reported_version) == ("reported_and_served", str(V1))
    assert (unknown.state, unknown.reported_version) == ("reported", "")
    assert (unreported.state, unreported.reported_version) == ("returned", "")


@pytest.mark.parametrize("versions", [[V1], [V1, V2, V3]], ids=["fewer", "more"])
def test_a_row_whose_lists_disagree_reads_no_versions(env, versions: list[int]) -> None:
    from server.tasks.domain.reliance import reported_entries

    # No version is guessed for a key: which entry belongs to which key is not known.
    assert reported_entries(["a", "b"], versions) == [Reported("a"), Reported("b")]
    assert reported_entries(["a", "b"], [V1, V2]) == [Reported("a", V1), Reported("b", V2)]
    assert reported_entries(["a", "b"], []) == [Reported("a"), Reported("b")]

    fake, h = env
    row = _run_row(memories_used=["a", "b"], used_versions=versions)
    fake.one.append(row)
    fake.all.append([_receipts("a", [(H1, V1)]), _receipts("b", [(H2, V2)])])

    out = _reliance(h)

    assert [(i.state, i.reported_version) for i in out.items] == [("reported", "")] * 2
    assert h._row_to_model(row).used_versions == []


def test_the_keys_filter_keeps_each_reported_version_with_its_key(env) -> None:
    fake, h = env
    fake.one.append(_run_row(memories_used=["a", "b"], used_versions=[V1, V2]))
    fake.all.append([_receipts("b", [(H2, V2)])])

    out = asyncio.run(
        h.handle_run_reliance(RunRelianceInput(org="o", namespace="n", run_id="r1", keys=["b"]))
    )

    assert [(i.key, i.state, i.reported_version) for i in out.items] == [
        ("b", "reported_and_served", str(V2))
    ]
    # The statement keeps the pairs of the version each key names, so the two lists it
    # binds stay parallel under the filter.
    params = fake.calls[-1][2]
    assert (params["reported"], params["named"]) == (["b"], [V2])


# ------------------------------------------------------------------ the session's reads


@pytest.mark.parametrize(
    "metadata",
    ['{"k": 1}', "", '{"session_run": "r2"}', json.dumps({"session_run": SESSION_RUN.upper()})],
    ids=["no_key", "no_metadata", "another_runs_id", "upper_case"],
)
def test_a_run_with_no_session_label_reads_one_label(env, metadata: str) -> None:
    """A row that names no session run, or holds a value of another form under the key,
    is read by its own id with no time bound. Read raw, such a value would list the
    receipts of whatever run it names."""
    fake, h = env
    fake.one.append(_run_row(metadata=metadata))

    _reliance(h)

    _, sql, params = fake.calls[-1]
    assert "AND run_id = {rid:String}\n" in sql
    # The one window left is another namespace's: nothing bounds the run's own label in
    # the namespace that holds its row.
    assert "run_id IN" not in sql and sql.count("ts >=") == sql.count("ts <=") == 1
    assert "(namespace = {ns:String} OR (ts >= " in sql
    assert set(params) == {
        "org",
        "ns",
        "nss",
        "memory_in",
        "rid",
        "opened",
        "closed",
        "reported",
        "named",
        "memory",
        "recalled",
        "pairs",
        "lim",
    }
    assert params["nss"] == [params["ns"]]


def test_the_session_label_is_read_in_the_addressed_namespace_inside_the_runs_window(env) -> None:
    """The stored value chooses which receipts and never whose: the session's label is
    read under the org and namespace the caller addressed, from the run's start to its
    close. Without the namespace the answer would name another namespace's items."""
    fake, h = env
    closed = T0 + timedelta(seconds=5, milliseconds=750)
    fake.one.append(
        _run_row(
            org="o",
            namespace="n",
            status="completed",
            completed_at=closed,
            metadata=json.dumps({"session_run": SESSION_RUN}),
        )
    )

    _reliance(h, "r1", org="o", namespace="n")

    _, sql, params = fake.calls[-1]
    assert "WHERE org = {org:String} AND namespace IN {nss:Array(String)}\n" in sql
    assert "AND run_id IN ({rid:String}, {session:String}) AND (run_id = {rid:String} OR (" in sql
    assert (params["org"], params["ns"], params["nss"], params["rid"]) == ("o", "n", ["n"], "r1")
    assert (params["session"], params["opened"], params["closed"]) == (SESSION_RUN, T0, closed)


def test_an_open_runs_session_label_is_read_up_to_now(env) -> None:
    fake, h = env
    now = T0 + timedelta(minutes=3)
    fake.one.append(_run_row(metadata=json.dumps({"session_run": SESSION_RUN})))

    with patch.object(h, "_now", return_value=now):
        _reliance(h)

    params = fake.calls[-1][2]
    assert (params["opened"], params["closed"]) == (T0, now)


def _receipt(
    opened: datetime,
    second: int,
    key: str,
    run_id: str,
    *,
    namespace: str = "n",
    version: int = 0,
    sha256: str = "",
    kind: str = MEMORY,
) -> str:
    """A receipt of `key` (a memory key by default), stamped `second` whole seconds after
    the run's."""
    ts = (opened + timedelta(seconds=second)).isoformat(sep=" ", timespec="seconds")
    return (
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, version,"
        f" content_sha256, operation, run_id) VALUES ('{ts}', 'o', '{namespace}', '{kind}',"
        f" '{key}', {version}, '{sha256}', 'memory.get', '{run_id}')"
    )


def _stored(tmp_path: Path, *rows: str) -> KeptCH:
    ch = KeptCH(tmp_path, ddl("agent_runs"), ddl("read_receipts"))
    ch.create(*rows)
    return ch


def _keys_listed(ch: KeptCH) -> list[str]:
    """The keys `run.reliance` lists for run `r1` of `o/n`, in the answer's order."""
    from server.tasks.app import run as h

    with patch.object(h, "get_client", return_value=ch):
        return [item.key for item in _reliance(h, "r1").items]


def _places_listed(ch: KeptCH, *named: str) -> list[tuple[str, str]]:
    """The (namespace, key) of each item `run.reliance` lists for run `r1` of `o/n` when
    the call names `named`, in the answer's order."""
    from server.tasks.app import run as h

    with patch.object(h, "get_client", return_value=ch), _readable(h, *named):
        items = _reliance(h, "r1", namespaces=named).items
    return [(item.namespace, item.key) for item in items]


@needs_clickhouse
def test_a_named_namespaces_receipts_are_listed_inside_the_runs_window_only(
    tmp_path: Path,
) -> None:
    """A label is a client's value. In the namespace that holds the run's row it has no
    time bound; in a named one it takes the receipts stamped while the run was open, the
    opening and the closing second included, under the run's own label and under the
    session's. A namespace the call does not name is not read, whatever its receipts."""
    opened = _opened()
    ch = _stored(
        tmp_path,
        _ledger_row(opened, {"session_run": SESSION_RUN}),
        _receipt(opened, -60, "own_before_the_begin", "r1"),
        _receipt(opened, -1, "team_the_second_before", "r1", namespace="team"),
        _receipt(opened, 0, "team_the_opening_second", "r1", namespace="team"),
        _receipt(opened, 2, "team_by_the_session", SESSION_RUN, namespace="team"),
        _receipt(opened, 5, "team_the_closing_second", "r1", namespace="team"),
        _receipt(opened, 6, "team_the_second_after", "r1", namespace="team"),
        _receipt(opened, 6, "team_session_after", SESSION_RUN, namespace="team"),
        _receipt(opened, 3, "team_another_label", "r2", namespace="team"),
        _receipt(opened, 3, "not_named", "r1", namespace="other"),
    )

    assert _places_listed(ch, "team") == [
        ("team", "team_the_closing_second"),
        ("team", "team_by_the_session"),
        ("team", "team_the_opening_second"),
        ("n", "own_before_the_begin"),
    ]
    # With nothing named the run's namespace alone is read.
    assert _places_listed(ch) == [("n", "own_before_the_begin")]


@needs_clickhouse
def test_another_namespaces_item_with_a_reported_key_sorts_after_the_runs_reported_items(
    tmp_path: Path,
) -> None:
    """The statement puts the reported items of the run's namespace first, so its limit
    never cuts one. A sort by key alone would put a named namespace's item of the same
    key among them, ahead of the run's own when it was read later."""
    opened = _opened()
    ch = _stored(
        tmp_path,
        _receipt(opened, 1, "k", "r1"),
        _receipt(opened, 4, "k", "r1", namespace="team"),
        _receipt(opened, 3, "newer", "r1"),
    )
    window = (opened, opened + timedelta(seconds=5))

    served, cut = runs_store.cut_receipts(
        asyncio.run(
            runs_store.receipted_items(
                ch,
                "o",
                "n",
                runs_store.run_label("r1", window),
                [Reported("k")],
                others=["team"],
                memory_in=["n", "team"],
            )
        )
    )

    assert cut is False
    assert [(i.namespace, i.key) for i in served] == [("n", "k"), ("team", "k"), ("n", "newer")]


def _reporting_run(opened: datetime, keys: list[str], versions: list[int]) -> str:
    """Run `r1` of `o/n`, closed five seconds after it opened, whose report names `keys`
    at `versions`."""
    start, close = (
        (opened + timedelta(seconds=s)).isoformat(sep=" ", timespec="seconds") for s in (0, 5)
    )
    return (
        "INSERT INTO loom.agent_runs (org, namespace, agent, run_id, status, started_at,"
        " completed_at, memories_used, used_versions, version) VALUES ('o', 'n', 'a', 'r1',"
        f" 'completed', '{start}', '{close}', {keys}, {versions}, 1)"
    )


@needs_clickhouse
def test_the_pairs_of_a_reported_version_are_kept_through_the_cut(tmp_path: Path) -> None:
    """A run served one key at more versions than an answer lists, whose report names
    the oldest, was served what it reports. A cut by version alone drops that pair, and
    the answer says the run was not served it. A report that names no version keeps no
    pair, and another namespace's item of a reported key is not reported: each lists its
    highest versions."""
    from server.tasks.app import run as h

    opened = _opened()
    past_the_cap = range(runs_store.RECEIPT_PAIRS + 1)
    ch = _stored(
        tmp_path,
        _reporting_run(opened, ["named", "unknown"], [V1, 0]),
        *(_receipt(opened, 1, "named", "r1", version=V1 + n) for n in past_the_cap),
        *(
            _receipt(opened, 1, "named", "r1", namespace="team", version=V1 + n)
            for n in past_the_cap
        ),
        # A read that recorded no version, then as many versions as an answer lists.
        _receipt(opened, 1, "unknown", "r1"),
        *(_receipt(opened, 1, "unknown", "r1", version=V1 + n) for n in past_the_cap[1:]),
    )

    with patch.object(h, "get_client", return_value=ch), _readable(h, "team"):
        out = _reliance(h, "r1", namespaces=("team",))

    assert out.truncated is True
    named, unknown, team = out.items
    highest = [[str(V1 + n)] for n in past_the_cap[:0:-1]]
    assert (named.state, named.reported_version) == ("reported_and_served", str(V1))
    assert [r.versions for r in named.revisions] == [*highest[:-1], [str(V1)]]
    assert (unknown.state, unknown.reported_version) == ("reported", "")
    assert [r.versions for r in unknown.revisions] == highest
    assert (team.namespace, team.key, team.state) == ("team", "named", "returned")
    assert [r.versions for r in team.revisions] == highest


@needs_clickhouse
def test_a_session_read_inside_the_window_is_listed(tmp_path: Path) -> None:
    """The run of the page's fixture opens a quarter of a second into its second and
    closes three quarters into the fifth after it. A receipt's `ts` has no fraction, so
    the session's reads of the opening and the closing second are the run's, whichever
    side of the open or the close they were made on. A window cut to the fraction would
    drop both."""
    opened = _opened()
    ch = _stored(
        tmp_path,
        _ledger_row(opened, {"session_run": SESSION_RUN}),
        _receipt(opened, 0, "the_opening_second", SESSION_RUN),
        _receipt(opened, 2, "labelled", SESSION_RUN),
        _receipt(opened, 3, "named", "r1"),
        _receipt(opened, 5, "the_closing_second", SESSION_RUN),
    )

    # Last served first.
    assert _keys_listed(ch) == ["the_closing_second", "named", "labelled", "the_opening_second"]


@needs_clickhouse
def test_a_runs_list_reads_copies_and_live_legs_are_not_listed(tmp_path: Path) -> None:
    """The list holds what the run's answers recalled and the catch-up positions it kept.
    A list read leaves a receipt for each entry, a copy and a live leg one of their own
    kind: listing them would name every key a listing showed as served."""
    opened = _opened()
    ch = _stored(
        tmp_path,
        _ledger_row(opened, {}),
        _receipt(opened, 1, "recalled", "r1"),
        _receipt(opened, 2, "prefix:src/", "r1", kind=CODE_CATCH_UP),
        *(
            _receipt(opened, 3, f"{kind}_row", "r1", kind=kind)
            for kind in (LIST_ENTRY, SOURCE_COPY, LIVE_OP, LIVE_ITEM)
        ),
    )

    assert _keys_listed(ch) == ["prefix:src/", "recalled"]


@needs_clickhouse
def test_an_open_runs_session_reads_are_listed_up_to_now(tmp_path: Path) -> None:
    opened = _opened()
    ch = _stored(
        tmp_path,
        _ledger_row(opened, {"session_run": SESSION_RUN}, closed=False),
        _receipt(opened, -1, "the_second_before", SESSION_RUN),
        _receipt(opened, 60, "a_minute_in", SESSION_RUN),
    )

    assert _keys_listed(ch) == ["a_minute_in"]


@needs_clickhouse
def test_a_session_read_outside_the_window_is_not_listed(tmp_path: Path) -> None:
    """The session's label is bounded by the run's window and by the namespace: its
    reads before the run opened, after it closed and of another namespace's items are
    not the run's, nor is a read under another session's label. The run's own label has
    no bound: a read can name the run before its row is written and after it closes."""
    opened = _opened()
    ch = _stored(
        tmp_path,
        _ledger_row(opened, {"session_run": SESSION_RUN}),
        _receipt(opened, -1, "the_second_before", SESSION_RUN),
        _receipt(opened, 6, "the_second_after", SESSION_RUN),
        _receipt(opened, 2, "another_namespace", SESSION_RUN, namespace="m"),
        _receipt(opened, 2, "another_session", "mcp-" + "6f" * 20),
        _receipt(opened, 2, "no_run", "-"),
        _receipt(opened, -60, "named_before_the_begin", "r1"),
        _receipt(opened, 60, "named_after_the_close", "r1"),
    )

    assert _keys_listed(ch) == ["named_after_the_close", "named_before_the_begin"]


@needs_clickhouse
def test_the_op_lists_what_the_pages_statement_returns_for_the_namespace(tmp_path: Path) -> None:
    """The op and the statement docs/architecture/read-receipts.md prints read the
    session's label by one window. A change to either window alone leaves a boundary
    read in one answer only."""
    opened = _opened()
    rows = (
        _ledger_row(opened, {"session_run": SESSION_RUN}),
        _receipt(opened, -1, "the_second_before", SESSION_RUN),
        _receipt(opened, 0, "the_opening_second", SESSION_RUN),
        _receipt(opened, 3, "named", "r1"),
        _receipt(opened, 5, "the_closing_second", SESSION_RUN),
        _receipt(opened, 6, "the_second_after", SESSION_RUN),
    )
    page = run(
        [ddl("agent_runs"), ddl("read_receipts"), *rows],
        statement_for_a_run_opened_over_mcp(),
        {"org": "o", "namespace": "n", "run": "r1"},
    )

    assert sorted(_keys_listed(_stored(tmp_path, *rows))) == sorted(r["item_key"] for r in page)


@needs_clickhouse
def test_the_two_label_statement_returns_the_union_of_the_two_single_label_reads(
    tmp_path: Path,
) -> None:
    """One statement reads both labels. An item read under each is one row that holds
    the pairs and the newest time of both reads: two statements merged in the handler
    would have to do the same, and a statement that kept one label's rows would drop the
    other's revision."""
    opened = _opened()
    ch = _stored(
        tmp_path,
        _receipt(opened, 1, "own_only", "r1", version=V1, sha256=H1),
        _receipt(opened, 2, "session_only", SESSION_RUN, version=V2, sha256=H2),
        _receipt(opened, 3, "both", "r1", version=V1, sha256=H1),
        _receipt(opened, 4, "both", SESSION_RUN, version=V2, sha256=H2),
        _receipt(opened, 4, "both", SESSION_RUN, version=V1, sha256=H1),
    )
    window = (opened, opened + timedelta(seconds=5))

    def read(run_id: str, session_run: str = "") -> dict[str, Served]:
        served, cut = runs_store.cut_receipts(
            asyncio.run(
                runs_store.receipted_items(
                    ch,
                    "o",
                    "n",
                    runs_store.run_label(run_id, window, session_run),
                    [],
                    memory_in=["n"],
                )
            )
        )
        assert cut is False
        return {item.key: item for item in served}

    own, session, both = read("r1"), read(SESSION_RUN), read("r1", SESSION_RUN)

    assert set(own) == {"own_only", "both"} and set(session) == {"session_only", "both"}
    assert set(both) == set(own) | set(session)
    for key, item in both.items():
        parts = [label[key] for label in (own, session) if key in label]
        pairs = {(sha256, version) for part in parts for sha256, version, _ in part.seen}
        assert {(sha256, version) for sha256, version, _ in item.seen} == pairs, key
        assert len(item.seen) == len(pairs), key
        assert item.last_served == max(part.last_served for part in parts), key
    assert [key for key in both] == ["both", "session_only", "own_only"]


# ------------------------------------------------------------------ one request's reads

ANA = "ana@example.com"
BEN = "ben@example.com"


def _request_receipt(
    opened: datetime, second: int, key: str, actor: str, request_id: str = "q1"
) -> str:
    """A receipt of memory `key` in `o/n` that a read made with the token of subject
    `actor` left under `request_id`, `second` whole seconds after `opened`."""
    ts = (opened + timedelta(seconds=second)).isoformat(sep=" ", timespec="seconds")
    return (
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, operation,"
        f" request_id, actor) VALUES ('{ts}', 'o', 'n', '{MEMORY}', '{key}', 'memory.get',"
        f" '{request_id}', '{actor}')"
    )


@contextmanager
def _calling_as(
    subject: str, held: Role, *, theirs: frozenset[str] = frozenset()
) -> Iterator[None]:
    """A caller whose token has `subject` and holds `held` on every namespace: what the
    grant check answers for it, and the subjects that are its own. `theirs`: the
    namespaces that are another person's own place."""
    from server.code.app import coding_session_reach
    from server.insights.app import session_receipt

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return held >= role

    async def others_places(org: str, asked: Any) -> frozenset[str]:
        return theirs.intersection(asked)

    async def own_principals(org: str) -> OwnPrincipals:
        return OwnPrincipals(subjects=[subject], actors=[f"human:{subject}"])

    with (
        patch.object(coding_session_reach, "row_reach", row_reach),
        patch.object(coding_session_reach, "others_places", others_places),
        patch.object(session_receipt, "own_principals", own_principals),
    ):
        yield


def _request(h: Any, request_id: str = "q1", **body: Any) -> RunRelianceOutput:
    """`run.reliance` of `o/n` by `request_id`, the instant its coverage names held
    still: two answers then differ only in what was read."""
    from server.tasks.app import run_as_served

    with patch.object(run_as_served, "utc_now", return_value=T0.replace(tzinfo=UTC)):
        return asyncio.run(
            h.handle_run_reliance(
                RunRelianceInput(org="o", namespace="n", request_id=request_id, **body)
            )
        )


@needs_clickhouse
def test_a_members_own_request_lists_its_items(tmp_path: Path) -> None:
    """A request id is the caller's to choose, so two members' reads can stand under one
    id. Fails when a member who does not administer the namespace is not listed its own
    receipts, in whatever case a receipt holds its subject, or is listed another
    member's under the same id."""
    from server.tasks.app import run as h

    opened = _opened()
    ch = _stored(
        tmp_path,
        _request_receipt(opened, 1, "mine", "Ana@Example.com"),
        _request_receipt(opened, 2, "theirs", BEN),
        _request_receipt(opened, 3, "another_request", ANA, request_id="q2"),
    )

    with patch.object(h, "get_client", return_value=ch), _calling_as(ANA, Role.VIEWER):
        out = _request(h)

    assert out.found is True
    assert [(item.key, item.state) for item in out.items] == [("mine", "returned")]


@needs_clickhouse
@pytest.mark.parametrize("held", [Role.VIEWER, Role.WRITER], ids=["viewer", "writer"])
def test_another_members_request_answers_as_a_request_that_holds_no_receipt(
    tmp_path: Path, held: Role
) -> None:
    """Fails when a caller who does not administer the namespace is told another
    member's request apart from an id that holds no receipt: by an item, by `found`, by
    the coverage or by an error, with or without the text."""
    from server.tasks.app import run as h

    ch = _stored(tmp_path, _request_receipt(_opened(), 1, "theirs", BEN))

    with patch.object(h, "get_client", return_value=ch), _calling_as(ANA, held):
        for body in ({}, {"include_content": True}):
            theirs, never = _request(h, "q1", **body), _request(h, "never", **body)
            assert theirs == never
            assert (theirs.found, theirs.items) == (False, [])
            assert theirs.coverage is not None and theirs.coverage.complete is False


@needs_clickhouse
def test_a_namespace_admin_lists_another_members_request(tmp_path: Path) -> None:
    """Fails when the caller who administers the namespace is not listed every reader's
    receipts of the request."""
    from server.tasks.app import run as h

    opened = _opened()
    ch = _stored(
        tmp_path,
        _request_receipt(opened, 1, "theirs", BEN),
        _request_receipt(opened, 2, "a_services", "sa:indexer"),
    )

    with patch.object(h, "get_client", return_value=ch), _calling_as(ANA, Role.ADMIN):
        out = _request(h)

    assert out.found is True
    assert [item.key for item in out.items] == ["a_services", "theirs"]


@needs_clickhouse
def test_a_request_found_through_its_keys_is_the_callers_own(tmp_path: Path) -> None:
    """A request whose items the named keys leave out is still found, by a second read
    of the request with no key. Fails when that read finds another member's request for
    a caller who does not administer the namespace, or misses the caller's own."""
    from server.tasks.app import run as h

    opened = _opened()
    ch = _stored(
        tmp_path,
        _request_receipt(opened, 1, "theirs", BEN, request_id="q1"),
        _request_receipt(opened, 2, "mine", ANA, request_id="q2"),
    )

    with patch.object(h, "get_client", return_value=ch), _calling_as(ANA, Role.WRITER):
        theirs = _request(h, "q1", keys=["left_out"])
        never = _request(h, "never", keys=["left_out"])
        own = _request(h, "q2", keys=["left_out"])
        named = _request(h, "q1", keys=["theirs"])

    assert theirs == never == named and theirs.found is False
    assert (own.found, own.items) == (True, [])


def test_the_request_statement_binds_who_the_caller_is_and_a_runs_binds_neither(env) -> None:
    """The reader term is the one a session's reads hold (`session_sql.seen`): the
    caller's own subjects in lower case, and the namespace only where the caller
    administers it. Fails when either read of a request sends another list, when the
    second read (a request whose items the keys leave out) or the read of a document's
    passages drops the term, or when a run's statement, whose receipts every viewer of
    the namespace is listed, takes it."""
    fake, h = env
    term = (
        "AND request_id = {req:String} AND (namespace IN {admin:Array(String)}"
        " OR lowerUTF8(actor) IN {own_subjects:Array(String)})"
    )

    with _calling_as(ANA, Role.WRITER):
        _request(h, keys=["k"])
    with _calling_as(ANA, Role.ADMIN):
        _request(h)
    fake.one.append(_run_row())
    _reliance(h)
    own = runs_store.request_label("q1", admin=[], own_subjects=[ANA])
    asyncio.run(runs_store.receipted_passages(fake, "o", "n", own, ["doc://a"]))

    statements = [(sql, params) for kind, sql, params in fake.calls if kind == "all"]
    (first, bound), (probe, probed), (admins, administered), (runs, a_runs), passages = statements
    for sql, params in ((first, bound), (probe, probed), passages):
        assert term in sql
        assert (params["req"], params["admin"], params["own_subjects"]) == ("q1", [], [ANA])
    assert "item_key IN {keys:Array(String)}" in first and "item_key IN" not in probe
    assert term in admins
    assert (administered["admin"], administered["own_subjects"]) == (["n"], [ANA])
    assert "actor" not in runs and "{admin:" not in runs
    assert not {"req", "admin", "own_subjects"} & set(a_runs)


def test_an_administrator_lists_its_own_receipts_alone_in_another_persons_place(env) -> None:
    """A namespace that is another person's own place is one its administrator is listed
    no other reader's receipts in, as a session's reads hold (`session_reach`). Fails
    when the statement takes the namespace from the admin check alone."""
    fake, h = env

    with _calling_as(ANA, Role.ADMIN, theirs=frozenset({"n"})):
        _request(h)

    (_, bound), *_ = [(sql, params) for kind, sql, params in fake.calls if kind == "all"]
    assert (bound["req"], bound["admin"], bound["own_subjects"]) == ("q1", [], [ANA])


def test_a_request_an_unverified_check_leaves_empty_is_the_servers(env) -> None:
    """A check of the caller's grant that could not be verified counts as a refusal: the
    request is read as a member's. Fails when such a check lists every reader's
    receipts, when the answer it leaves empty is not marked the server's (an outage of
    the grants is no missing request), or when an answer that still lists the caller's
    own receipts is marked."""
    from server.auth import fail_closed
    from server.code.app import coding_session_reach
    from server.core import request_work
    from server.observability import degradations

    fake, h = env

    async def unread(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return True if role is Role.VIEWER else None

    async def asked() -> tuple[RunRelianceOutput, bool, list[str]]:
        degradations.begin()
        request_work.begin()
        out = await h.handle_run_reliance(RunRelianceInput(org="o", namespace="n", request_id="q1"))
        return out, fail_closed.answered_unverified(), degradations.current()

    with _calling_as(ANA, Role.ADMIN), patch.object(coding_session_reach, "row_reach", unread):
        emptied, marked, noted = asyncio.run(asked())
        fake.all.append([_receipts("mine", [(H1, V1)])])
        listed, own_marked, _ = asyncio.run(asked())

    assert emptied.found is False and marked
    assert any("session_reach_unverified" in note for note in noted)
    assert [params["admin"] for kind, _, params in fake.calls if kind == "all"] == [[], []]
    assert [item.key for item in listed.items] == ["mine"] and not own_marked


def test_with_authentication_off_a_request_lists_every_readers_receipts(env) -> None:
    """With authentication off no caller has a subject and every check admits the one
    user there is: the request is read as the namespace's administrator reads it, and
    the caller's own subject is the empty one a receipt then holds. Fails when the
    answer narrows to no receipt, or to the receipts that name a subject."""
    from server.code.app import coding_session_reach
    from server.settings import settings

    fake, h = env
    fake.all.append([_receipts("k", [(H1, V1)])])

    async def admitted(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return True

    with (
        patch.object(type(settings), "auth_actually_required", lambda self: False),
        patch.object(coding_session_reach, "row_reach", admitted),
    ):
        out = _request(h)

    assert out.found is True and [item.key for item in out.items] == ["k"]
    params = fake.calls[-1][2]
    assert (params["admin"], params["own_subjects"]) == (["n"], [""])


# ------------------------------------------------------------------ the contract

_STATES = ("returned", "reported", "reported_and_served", "not_recorded")
_DOMAIN = "server/tasks/domain/reliance.py"
# The two names no other code has a reason to write as a whole string, and the files
# that may: `not_recorded` is also a reason a read of the past gives for a gap, the
# state of a proposal's source when its row holds no trace, the worklist's word for
# run numbers a deployment does not record, and the refusal reason of a bot approval
# cut off after its link was spent.
_SPELLED_IN = {
    "reported_and_served": {_DOMAIN},
    "not_recorded": {
        _DOMAIN,
        "server/auth/consent.py",
        "server/core/past_time.py",
        "server/identity/api/models_worklist.py",
        "server/knowledge/app/past_time.py",
        "server/memory/app/worklist.py",
        "server/memory/domain/provenance.py",
        "server/memory/domain/worklist.py",
        "server/tasks/app/run_as_served.py",
    },
}


def test_only_the_domain_module_spells_a_state() -> None:
    """Every surface takes a state from the function: no other module of the server or
    of the Python SDK's run client compares against one or builds one."""
    from typing import get_args

    from server.tasks.domain.reliance import RelianceState

    assert get_args(RelianceState) == _STATES
    spelled: dict[str, set[str]] = {mark: set() for mark in _SPELLED_IN}
    for path in [*sorted((ROOT / "server").rglob("*.py")), ROOT / "sdk/python/loom/run.py"]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and node.value in spelled:
                spelled[node.value].add(path.relative_to(ROOT).as_posix())
    assert spelled == _SPELLED_IN


def test_the_op_is_viewer_read_only_experimental_and_unlisted() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.toolsets import _MCP_HIDDEN_OPS, listed_under_all
    from server.transport import mcp_op

    op = OPERATIONS_BY_NAME["run.reliance"]
    assert op.required_role == Role.VIEWER and op.read_only and op.idempotent and not op.audit
    assert op.maturity == "experimental"
    # Callable by name through `loom_op`, in no listing.
    assert not listed_under_all(op) and op.name not in _MCP_HIDDEN_OPS
    # The catalogue row lists no identity key as an argument, so its purpose names the one
    # the caller must send.
    assert "`run_id`" in mcp_op._row(op)["purpose"]
    # A run's receipts name rows other users wrote: a narrowed token is refused.
    assert not honours_read_scope(op.name)


def test_the_reference_row_of_items_names_each_state() -> None:
    page = (ROOT / "docs/reference/operations/run.md").read_text(encoding="utf-8")
    section = page.split("## `run.reliance`", 1)[1].split("\n## ", 1)[0]
    [row] = [ln for ln in section.splitlines() if ln.startswith("| `items` |")]
    for state in _STATES:
        assert f"`{state}`" in row, state
