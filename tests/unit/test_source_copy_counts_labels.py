"""The withheld copies `knowledge.source.list` and `knowledge.source.inspect` count for an
assigned source are the copies the caller is served. A namespace source's copy can carry a
removal entry (its upload's label drops a namespace every reader of the home reads, and
names none), and it stays in the namespace itself, so a count by the source's key range
would count a copy the caller's label condition hides, which every other read of the
source answers as missing. Both ops count under the caller's scope of the namespace: a
copy that carries a removal the caller does not hold is left out, and while the removals
cannot be read every copy that carries one the caller does not hold is left out, failing
closed. A count that decides what happens to the copies (a retirement, a worker's room)
counts every copy.

A defect these fail on: a reader's count that reaches a copy its scope hides, a count whose
removals are unread that keeps a copy carrying one, a count under a scope of another
namespace, and a decision count that leaves a copy out.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Callable
from pathlib import Path

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.api.models_sources import (
    KnowledgeSourceEntry,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceSync,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.sources import NAMESPACE_ACCESS, SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as source_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG, HOME = "acme", "team"
MINE = "11111111-2222-4333-8444-555555555555"
OTHER = "99999999-2222-4333-8444-555555555555"
ENTRY = "ops#1:everyone"
SRC = KnowledgeSource(
    org=ORG,
    namespace=HOME,
    name="notes",
    kind="mcp",
    source_id=MINE,
    access=NAMESPACE_ACCESS,
    credential_mode="worker",
    worker_subject="worker:w1",
)
# A reader of HOME who does not hold the lapsed removal ENTRY; one whose scope's removals
# could not be read, holding none; and one who reads every row.
UNHELD = LabelScope(targets=(HOME,), unheld={HOME: (ENTRY,)})
UNREAD = LabelScope(targets=(HOME,), summary_unread=True)
EVERY = LabelScope(targets=(HOME,))


@pytest.fixture
def copies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """Three copies of MINE in HOME, a fourth that carries ENTRY, and one copy of OTHER
    that carries it, as the store's client."""
    ch = KeptCH(tmp_path, ddl("documents"))
    rows = [(MINE, f"page-{n}", []) for n in range(3)]
    rows += [(MINE, "removed", [ENTRY]), (OTHER, "page-0", [ENTRY])]
    for source_id, document_id, removed in rows:
        asyncio.run(
            ch.execute(
                "INSERT INTO loom.documents (org, namespace, source_uri, content, version, "
                "actor, reach_removed) SELECT {org:String}, {ns:String}, {uri:String}, "
                "'text', 1, {actor:String}, {removed:Array(String)}",
                {
                    "org": ORG,
                    "ns": HOME,
                    "uri": assigned_uri(source_id, document_id),
                    "actor": SYNC_WORKER_ACTOR,
                    "removed": removed,
                },
            )
        )
    monkeypatch.setattr(source_store, "_default_client", lambda: ch)
    return ch


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope of HOME is the one given."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


def _inspected() -> int | None:
    output = KnowledgeSourceInspectOutput(
        name=SRC.name, kind="mcp", sync=KnowledgeSourceSync(copies_withheld=0)
    )
    asyncio.run(source_ops._fill_inspected_sync(SRC, output, {}))
    return output.sync.copies_withheld


def _listed() -> int | None:
    entry = KnowledgeSourceEntry(
        name=SRC.name, kind="mcp", sync=KnowledgeSourceSync(copies_withheld=0)
    )
    asyncio.run(source_ops._count_withheld(ORG, HOME, [SRC], [entry], counted=True))
    return entry.sync.copies_withheld


@pytest.mark.parametrize("answer", [_inspected, _listed], ids=["inspect", "list"])
def test_a_withheld_count_leaves_out_a_copy_whose_removal_the_caller_does_not_hold(
    answer: Callable[[], int | None], copies: KeptCH, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(UNHELD)
    assert answer() == 3


@pytest.mark.parametrize("answer", [_inspected, _listed], ids=["inspect", "list"])
def test_a_withheld_count_whose_removals_are_unread_leaves_out_every_copy_that_carries_one(
    answer: Callable[[], int | None], copies: KeptCH, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(UNREAD)
    assert answer() == 3
    # A caller the gate admits to the removed namespace holds the entry while it is unread.
    scope_of(dataclasses.replace(UNREAD, allowed=frozenset({"ops#1"})))
    assert answer() == 4


@pytest.mark.parametrize("answer", [_inspected, _listed], ids=["inspect", "list"])
def test_a_withheld_count_of_a_caller_served_every_copy_counts_every_copy(
    answer: Callable[[], int | None], copies: KeptCH, scope_of: Callable[[LabelScope], None]
) -> None:
    scope_of(EVERY)
    assert answer() == 4


def test_a_decision_count_counts_every_copy(copies: KeptCH) -> None:
    """A count with no reader's scope decides what happens to the copies: every one."""
    assert asyncio.run(source_store.count_assigned_copies(ORG, HOME, MINE)) == 4
    counted = source_store.count_copies_by_source(ORG, HOME, [MINE, OTHER])
    assert asyncio.run(counted) == {MINE: 4, OTHER: 1}


def test_a_readers_count_by_source_leaves_out_each_sources_hidden_copies(
    copies: KeptCH,
) -> None:
    counted = source_store.count_copies_by_source(ORG, HOME, [MINE, OTHER], labels=UNHELD)
    assert asyncio.run(counted) == {MINE: 3}
    one = source_store.count_assigned_copies(ORG, HOME, MINE, labels=UNHELD)
    assert asyncio.run(one) == 3


def test_a_readers_count_takes_a_scope_of_its_namespace_alone(copies: KeptCH) -> None:
    other = LabelScope(targets=("other",))
    with pytest.raises(ValueError):
        asyncio.run(source_store.count_assigned_copies(ORG, HOME, MINE, labels=other))
    with pytest.raises(ValueError):
        asyncio.run(source_store.count_copies_by_source(ORG, HOME, [MINE], labels=other))
