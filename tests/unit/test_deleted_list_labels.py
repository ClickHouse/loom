"""knowledge.list with `deleted_only` lists an address the way `knowledge.restore` judges
it (`documents.list_deleted`): of the newest row under the namespace and under its derived
shadow, whatever label each carries, the live rows, else the newest deleted one
(`label_scope.judged_rows`), and only when that one is deleted and the caller's label
scope admits it. So an address deleted under both names is listed once, a deleted row
beside a live document under the other name is not listed, and a deleted row the caller
cannot read keeps the older one under the other name out, as if the address held nothing.
The statement reads the shadow's rows at its addresses whatever their label, so the
request holds its store figures back by the scope and the org. The statements run on
clickhouse-local against the real table, under a loader that answers as the real one
does."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from itertools import product
from typing import Any

import pytest

from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.store import documents as documents_repo
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "docs"
SHADOW = naming.shadow_of(NS)
READ, HIDDEN = 7, 9  # the shadow's label set the caller reads, and one it does not
REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold
NOW = datetime(2026, 5, 17, 12, 0, 0)
SINCE = NOW - timedelta(days=30)

SCOPE = LabelScope(
    targets=(NS,),
    shadows={SHADOW: (READ,)},
    unheld={NS: (REMOVAL,)},
    loaded={SHADOW: frozenset({READ, HIDDEN})},
)
PLAIN = LabelScope(targets=(NS,))


@pytest.fixture(autouse=True)
def scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope of the namespace: its shadow's readable set, and a removal of
    the namespace the caller does not hold."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert targets == (NS,)
        return SCOPE

    monkeypatch.setattr(label_scope, "_loader", load)


class Row:
    """One head of an address: its version, its deletion time (None while live), its
    label set and its removal entries."""

    def __init__(
        self,
        namespace: str,
        version: int,
        deleted: int | None,
        *,
        label: int = 0,
        removed: Sequence[str] = (),
    ) -> None:
        self.namespace, self.version, self.label = namespace, version, label
        self.removed = tuple(removed)
        self.deleted_at = None if deleted is None else NOW - timedelta(hours=deleted)

    def insert(self, uri: str) -> str:
        deleted = (
            "NULL"
            if self.deleted_at is None
            else f"toDateTime('{self.deleted_at:%Y-%m-%d %H:%M:%S}', 'UTC')"
        )
        return (
            "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
            " content_sha256, label_set_id, reach_removed, superseded_at, ingested_at) VALUES"
            f" ('{ORG}', '{self.namespace}', '{uri}', '{uri}', 'text', {self.version},"
            f" 'h-{uri}', {self.label}, {list(self.removed)}, {deleted},"
            " toDateTime('2026-04-01 12:00:00', 'UTC'))"
        )

    def judged(self) -> dict[str, Any]:
        """The row as `label_scope.judged_rows` and `label_scope.admits` take it."""
        return {
            "namespace": self.namespace,
            "version": self.version,
            "superseded_at": self.deleted_at,
            "label_set_id": self.label,
            "reach_removed": list(self.removed),
        }


def _local(addresses: dict[str, Sequence[Row]]) -> LocalCH:
    return LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("documents"),
        *(row.insert(uri) for uri, rows in addresses.items() for row in rows),
    )


async def _listed(addresses: dict[str, Sequence[Row]], **kw: Any) -> list[tuple[str, str]]:
    rows = await documents_repo.list_deleted(
        ORG, NS, window_start=SINCE, before=kw.pop("before", None), ch=_local(addresses), **kw
    )
    return [(r["namespace"], r["source_uri"]) for r in rows]


@needs_clickhouse
@pytest.mark.parametrize("newer", [NS, SHADOW])
async def test_an_address_deleted_under_both_names_is_listed_once_by_its_newest_row(
    newer: str,
) -> None:
    """Fails when the list takes each name's deleted row at the address: the address is
    listed twice under one name in the reply, though a restore brings back only the newest
    of the two."""
    older = SHADOW if newer == NS else NS
    rows = [
        Row(older, 1, 3, label=READ if older == SHADOW else 0),
        Row(newer, 2, 2, label=READ if newer == SHADOW else 0),
    ]
    assert await _listed({"a.md": rows}) == [(newer, "a.md")]


# A deleted row, and a live document under the other name that the caller is served (a
# restore answers `live`) or is not (it answers `not_found`).
_BESIDE_LIVE = {
    "a labelled write's tombstone, the document served": [
        Row(NS, 1, 2),
        Row(SHADOW, 2, None, label=READ),
    ],
    "a labelled write's tombstone, the document hidden": [
        Row(NS, 1, 2),
        Row(SHADOW, 2, None, label=HIDDEN),
    ],
    "a deleted labelled document, a plain one served": [
        Row(SHADOW, 1, 2, label=READ),
        Row(NS, 2, None),
    ],
    "a deleted labelled document, a plain one hidden": [
        Row(SHADOW, 1, 2, label=READ),
        Row(NS, 2, None, removed=(REMOVAL,)),
    ],
    "a newer deletion beside an older live document": [
        Row(NS, 1, None),
        Row(SHADOW, 2, 2, label=READ),
    ],
}


@needs_clickhouse
@pytest.mark.parametrize("case", list(_BESIDE_LIVE))
async def test_a_deleted_row_beside_a_live_document_under_the_other_name_is_not_listed(
    case: str,
) -> None:
    """Fails when the list judges each name's row alone: the Deleted view offers a restore
    of a document a restore answers `live` or `not_found` for, and to a caller who cannot
    read the live document it shows when a write it cannot read landed there."""
    assert await _listed({"a.md": _BESIDE_LIVE[case]}) == []


@needs_clickhouse
@pytest.mark.parametrize(
    "rows",
    [
        [Row(NS, 1, 3), Row(SHADOW, 2, 2, label=HIDDEN)],
        [Row(SHADOW, 1, 3, label=READ), Row(NS, 2, 2, removed=(REMOVAL,))],
    ],
    ids=["hidden in the shadow", "hidden in the namespace"],
)
async def test_a_newer_deletion_the_caller_cannot_read_keeps_the_older_one_out(
    rows: list[Row],
) -> None:
    """Fails when the older deleted row the caller reads is listed: a restore judges the
    address by the newest deletion, answers `not_found` and brings nothing back."""
    assert await _listed({"a.md": rows}) == []


@needs_clickhouse
async def test_a_hidden_address_takes_no_place_on_the_page_nor_moves_its_cursor() -> None:
    """A page with an address the caller's labels hide is the page of a namespace without
    it, the rows past the cursor too: fails when the hidden address takes a row of the
    limit, so the page, whether there is more and the next cursor would tell it is
    there."""
    readable = {
        "a.md": [Row(NS, 1, 1)],
        "c.md": [Row(SHADOW, 1, 3, label=READ)],
        "d.md": [Row(NS, 1, 4)],
    }
    hidden = {
        **readable,
        "b.md": [Row(NS, 1, 2), Row(SHADOW, 2, None, label=HIDDEN)],
        "e.md": [Row(NS, 1, 5, removed=(REMOVAL,))],
        "f.md": [Row(SHADOW, 1, 2, label=HIDDEN)],
    }
    first = [(NS, "a.md"), (SHADOW, "c.md")]
    assert await _listed(hidden, limit=2) == await _listed(readable, limit=2) == first
    past = (NOW - timedelta(hours=1), "a.md")
    rest = [(SHADOW, "c.md"), (NS, "d.md")]
    assert await _listed(hidden, before=past) == await _listed(readable, before=past) == rest


# Each head an address can hold under one name: none, live or deleted, served or hidden.
_TARGET_HEADS: dict[str, Row | None] = {
    "none": None,
    "live": Row(NS, 3, None),
    "live hidden": Row(NS, 3, None, removed=(REMOVAL,)),
    "deleted older": Row(NS, 1, 5),
    "deleted newer": Row(NS, 5, 1),
    "deleted hidden": Row(NS, 5, 1, removed=(REMOVAL,)),
}
_SHADOW_HEADS: dict[str, Row | None] = {
    "none": None,
    "live": Row(SHADOW, 4, None, label=READ),
    "live hidden": Row(SHADOW, 4, None, label=HIDDEN),
    "deleted": Row(SHADOW, 3, 3, label=READ),
    "deleted hidden": Row(SHADOW, 3, 3, label=HIDDEN),
    "deleted at the target's version": Row(SHADOW, 5, 3, label=READ),
}


@needs_clickhouse
async def test_the_list_keeps_exactly_the_addresses_a_restore_judges_restorable() -> None:
    """Every pair of heads under the two names, in one namespace: the list keeps an
    address exactly when its judged rows (`label_scope.judged_rows`) hold no live row and
    the caller's scope admits the newest deleted one, and lists that row, as
    `knowledge.restore` judges the address it restores. Fails on any pair the statement
    judges otherwise."""
    addresses: dict[str, list[Row]] = {}
    expected: set[tuple[str, str]] = set()
    for (t, target), (s, shadow) in product(_TARGET_HEADS.items(), _SHADOW_HEADS.items()):
        heads = [h for h in (target, shadow) if h is not None]
        if not heads:
            continue
        uri = f"{t}+{s}.md".replace(" ", "-").replace("'", "")
        addresses[uri] = heads
        judged = label_scope.judged_rows(
            [h.judged() for h in heads], deleted_column="superseded_at"
        )
        served = [row for row in judged if label_scope.admits(row, SCOPE)]
        if served and all(row["superseded_at"] is not None for row in judged):
            expected.add((max(served, key=lambda r: r["version"])["namespace"], uri))
    assert set(await _listed(addresses, limit=100)) == expected


async def _held(scope: LabelScope, possible: bool, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether the request held its store figures back when the list's statement was sent,
    and after, under `scope`, in an org that may hold a labelled row or holds none."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    async def labels_possible(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    seen: list[bool] = []

    class _Client:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            seen.append(request_work.store_parts_withheld())
            return []

    work = request_work.RequestWork()
    with request_work.bind(work):
        await documents_repo.list_deleted(ORG, NS, window_start=SINCE, before=None, ch=_Client())
    return [*seen, work.store_parts_withheld]


@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
@pytest.mark.parametrize("scope", [SCOPE, PLAIN], ids=["scope reads labels", "plain scope"])
async def test_the_list_holds_its_store_figures_back_before_its_statement(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, possible: bool
) -> None:
    """The statement reads the shadow's rows at its addresses and the namespace's rows
    whatever their labels, so its rows and bytes read would tell a hidden row from none:
    fails when the request keeps its store figures (`Server-Timing`, its ledger row) under
    a scope that reads a label column, or under the plain filter in an org that may hold a
    labelled row, or holds them back where no row can be hidden."""
    held = scope.reads_labels or possible
    assert await _held(scope, possible, monkeypatch) == [held, held]
