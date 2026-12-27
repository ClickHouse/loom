"""`memory.keys` counts the per-item documents its rows were drawn from when its request
serves none.

Under `include_per_item` false or "own", or a bulk read that sends none, the read serves
no row that carries items, and its answer's `include_per_item` entry counts each document
of the namespace's label sets whose every item's list admits the caller, once, whatever
rows the read found. The sets are checked under `per_item_scope.checking_rows`, which
records no read of an item. Defects these fail on: a count that a caller no list admits
can tell from 0, a document counted once per set or row that carries it, a count under a
request that serves items, a check that records a read, a failed read counted as exact,
and an answer that drops the entry or carries an empty one.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from server.core import label_scope, per_item_scope
from server.core.label_scope import ItemRef, LabelScope
from server.core.naming import shadow_of
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.memory import store
from server.memory.api.models_crud import MemoryKeysInput, MemoryKeysOutput
from server.memory.app import labels, query
from server.transport import gates

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
DOC = ItemRef("acl-" + "a" * 24, "https://docs.example.com/plan")
OTHER_DOC = replace(DOC, source_uri="https://docs.example.com/pricing")
# Set 8 carries DOC, on a row another writer labelled; set 9 carries DOC and OTHER_DOC, on
# the caller's own row kept for them.
LABELLED, KEPT = 8, 9
CARRIED = {(SHADOW, LABELLED): (1, (DOC,)), (SHADOW, KEPT): (2, (DOC, OTHER_DOC))}
KEY = {"agent": "bot", "user_id": "-", "session_id": "-", "memory_key": "plain"}


class _Loaded:
    """The label scope loader: the scope it answers, and the per-item scope each load ran
    under."""

    def __init__(self, scope: LabelScope) -> None:
        self.scope = scope
        self.under: list[PerItemScope] = []

    async def __call__(self, org: str, targets: tuple[str, ...] | None) -> LabelScope:
        self.under.append(per_item_scope.current())
        return self.scope


@pytest.fixture
def loaded(monkeypatch: pytest.MonkeyPatch) -> _Loaded:
    """A namespace whose shadow holds the two sets, each read by the caller; one row of
    the namespace itself is found."""
    loader = _Loaded(LabelScope(targets=(NS,), per_item={SHADOW: frozenset({LABELLED, KEPT})}))

    async def live_keys(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        return [KEY]

    async def items_of_sets(org: str, wanted: Any) -> dict[tuple[str, int], Any]:
        return {pair: CARRIED[pair] for pair in wanted}

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(store, "live_keys", live_keys)
    monkeypatch.setattr(labels, "items_of_sets", items_of_sets)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_: None)
    return loader


def _scope(items: Items, rows: Rows, *, counts: bool, sent: Any) -> PerItemScope:
    return PerItemScope(items, rows, counts=counts, requested=sent)


# `include_per_item` false, "own", and none on a bulk read, as `per_item_scope.resolve`
# binds them.
SERVING_NONE = [
    _scope(Items.NONE, Rows.NONE, counts=True, sent=False),
    _scope(Items.NONE, Rows.OWN, counts=True, sent="own"),
    _scope(Items.NONE, Rows.OWN, counts=True, sent=None),
]


async def _keys(scope: PerItemScope) -> dict[str, Any]:
    """The answer to `memory.keys` under `scope`, as the transport sends it."""
    with per_item_scope.bound(scope):
        out = await query.handle_memory_keys(MemoryKeysInput(org=ORG, namespace=NS))
        answer: dict[str, Any] = gates._with_per_item_entry(out).model_dump(mode="json")
        return answer


@pytest.mark.parametrize("scope", SERVING_NONE, ids=lambda s: str(s.requested))
async def test_each_document_the_caller_may_open_counts_once(
    loaded: _Loaded, scope: PerItemScope
) -> None:
    answer = await _keys(scope)
    assert answer["keys"] == [KEY]
    assert answer["applied"] == [
        {
            "field": "include_per_item",
            "requested": scope.requested,
            "served": {"items": "none", "rows": scope.rows.value},
            "setting": None,
            "reason": "left_out",
            "left_out": 2,
        }
    ]
    # The sets were checked as a read that serves no document checks its rows' items,
    # which notes none of the sets that carry items and marks no copy read.
    (under,) = loaded.under
    assert (under.items, under.rows, under.checks_rows, under.counts) == (
        Items.ADMITTED,
        Rows.ADMITTED,
        True,
        False,
    )


async def test_a_caller_no_list_admits_gets_the_same_entry_with_0(loaded: _Loaded) -> None:
    loaded.scope = LabelScope(targets=(NS,))
    (entry,) = (await _keys(SERVING_NONE[0]))["applied"]
    assert entry["left_out"] == 0


@pytest.mark.parametrize(
    "scope",
    [
        _scope(Items.ADMITTED, Rows.ADMITTED, counts=False, sent=True),
        _scope(Items.ADMITTED, Rows.ADMITTED, counts=True, sent=True),
        PerItemScope(Items.NONE, Rows.NONE),
    ],
    ids=["true", "true-clamped", "unbound"],
)
async def test_a_request_that_serves_items_or_counts_nothing_checks_no_set(
    loaded: _Loaded, scope: PerItemScope
) -> None:
    """A read that serves items leaves none of these rows out for that, and one that does
    not count answers no entry: neither loads a scope to count."""
    answer = await _keys(scope)
    assert "applied" not in answer and loaded.under == []


async def test_a_failed_read_of_the_items_names_no_count(
    loaded: _Loaded, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(org: str, wanted: Any) -> dict[tuple[str, int], Any]:
        raise RuntimeError("item sets unread")

    monkeypatch.setattr(labels, "items_of_sets", unread)
    (entry,) = (await _keys(SERVING_NONE[0]))["applied"]
    assert entry["left_out"] is None


async def test_unread_label_state_names_no_count(loaded: _Loaded) -> None:
    loaded.scope = LabelScope(targets=(NS,), shadows_unread=True)
    (entry,) = (await _keys(SERVING_NONE[0]))["applied"]
    assert entry["left_out"] is None


def test_an_answer_with_no_entry_carries_no_applied() -> None:
    assert MemoryKeysOutput(keys=[]).model_dump() == {"keys": [], "truncated": False}
