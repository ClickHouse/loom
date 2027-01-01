"""knowledge.list with `deleted_only` judges an address as `documents.label_split` does
(`documents.list_deleted`): of the newest row under the namespace and under its derived
shadow, whatever label each carries, the live rows, else the newest deleted one
(`label_scope.judged_rows`), listed only when that one is deleted and the caller's label
scope admits it. Another person's own kept version, of a set the caller does not read,
takes no part (`label_scope.unkept_and`). So an address deleted under both names is listed
once, a deleted row beside a live document under the other name is not listed, and a
deleted row the caller cannot read keeps the older one under the other name out, as if the
address held nothing. The statement reads the shadow's rows at its addresses whatever
their label, so the request holds its store figures back by the scope and the org. A list
with `include_superseded`, by time or by folder, lists a deleted row by the same judgement
beside the live rows, in an org that may hold a labelled row, each namespace's addresses
judged apart. The statements run on clickhouse-local against the real table, its parts
left unmerged, under a loader that answers as the real one does."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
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
KEPT = 11  # another person's own kept version's set, which the caller does not read
REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold
NOW = datetime(2026, 5, 17, 12, 0, 0)
SINCE = NOW - timedelta(days=30)

SCOPE = LabelScope(
    targets=(NS,),
    shadows={SHADOW: (READ,)},
    unheld={NS: (REMOVAL,)},
    loaded={SHADOW: frozenset({READ, HIDDEN, KEPT})},
    kept={SHADOW: frozenset({KEPT})},
)
# The person whose kept version it is reads its set too.
KEEPER = replace(SCOPE, shadows={SHADOW: (READ, KEPT)})
# A reader of no set of the shadow, which the loader read whole.
NO_SET = replace(SCOPE, shadows={})
PLAIN = LabelScope(targets=(NS,))


@pytest.fixture(autouse=True)
def scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope of the namespace: its shadow's readable set, and a removal of
    the namespace the caller does not hold."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert targets == (NS,)
        return SCOPE

    monkeypatch.setattr(label_scope, "_loader", load)


def _scope_is(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        assert targets == (NS,)
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


class Row:
    """One head of an address: its version, its deletion time (None while live), its
    label set with its entries, and its removal entries."""

    def __init__(
        self,
        namespace: str,
        version: int,
        deleted: int | None,
        *,
        label: int = 0,
        entries: Sequence[str] = (),
        removed: Sequence[str] = (),
    ) -> None:
        self.namespace, self.version, self.label = namespace, version, label
        self.entries, self.removed = tuple(entries), tuple(removed)
        self.deleted_at = None if deleted is None else NOW - timedelta(hours=deleted)

    def insert(self, uri: str) -> str:
        deleted = (
            "NULL"
            if self.deleted_at is None
            else f"toDateTime('{self.deleted_at:%Y-%m-%d %H:%M:%S}', 'UTC')"
        )
        return (
            "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
            " content_sha256, label_set_id, input_namespaces, reach_removed, superseded_at,"
            " ingested_at) VALUES"
            f" ('{ORG}', '{self.namespace}', '{uri}', '{uri}', 'text', {self.version},"
            f" 'h-{uri}', {self.label}, {list(self.entries)}, {list(self.removed)}, {deleted},"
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
    """The rows, each in a part of its own, none merged: several versions of an address
    under one name stay apart, as before a merge."""
    return LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("documents"),
        "SYSTEM STOP MERGES loom.documents",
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
    listed twice under one name in the reply, where `label_split` judges it by the newer
    of the two."""
    older = SHADOW if newer == NS else NS
    rows = [
        Row(older, 1, 3, label=READ if older == SHADOW else 0),
        Row(newer, 2, 2, label=READ if newer == SHADOW else 0),
    ]
    assert await _listed({"a.md": rows}) == [(newer, "a.md")]


# A deleted row, and a live document under the other name that the caller is served
# (`label_split` keeps the live one) or is not (it keeps none: the address is hidden).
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
    of a document at an address `label_split` judges live, and to a caller who cannot read
    the live document it shows when a write it cannot read landed there."""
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
    """Fails when the older deleted row the caller reads is listed: `label_split` judges the
    address by the newest deletion, which the caller cannot read, so the address holds
    nothing for it."""
    assert await _listed({"a.md": rows}) == []


# Another person keeps their own version of the shared document, live, in the shadow, and
# the shared one is then deleted; or the kept version is deleted after the shared one.
_KEPT_CASES = {
    "kept version live, shared one deleted": [Row(SHADOW, 1, None, label=KEPT), Row(NS, 2, 2)],
    "shared one deleted, then the kept version": [Row(NS, 2, 3), Row(SHADOW, 3, 1, label=KEPT)],
}
# What each reader is listed: one who reads some set of the shadow but not the kept one,
# one who reads no set of it, and the person whose kept version it is.
_KEPT_READERS = {
    "another reader": (SCOPE, [[(NS, "a.md")], [(NS, "a.md")]]),
    "a reader of no shadow set": (NO_SET, [[(NS, "a.md")], [(NS, "a.md")]]),
    "the keeper": (KEEPER, [[], [(SHADOW, "a.md")]]),
}


@needs_clickhouse
@pytest.mark.parametrize("reader", list(_KEPT_READERS))
@pytest.mark.parametrize("case", list(_KEPT_CASES))
async def test_another_persons_kept_version_decides_nothing_for_this_reader(
    monkeypatch: pytest.MonkeyPatch, case: str, reader: str
) -> None:
    """A person's own kept version of a shared document is read by that person alone, and
    every other reader reads the shared one: fails when the kept version, live or deleted
    after it, keeps the shared one's deletion out of another reader's list, or when the
    keeper's own list ignores it."""
    scope, expected = _KEPT_READERS[reader]
    _scope_is(monkeypatch, scope)
    assert await _listed({"a.md": _KEPT_CASES[case]}) == expected[list(_KEPT_CASES).index(case)]


@needs_clickhouse
@pytest.mark.parametrize(("reader", "expected"), [("q@x.io", [(NS, "a.md")]), ("p@x.io", [])])
async def test_a_capped_shadow_leaves_out_another_persons_kept_version_in_sql(
    monkeypatch: pytest.MonkeyPatch, reader: str, expected: list[tuple[str, str]]
) -> None:
    """A shadow whose sets the loader read short is judged in SQL over `loom.label_sets`:
    fails when the kept version of `p@x.io`, live, keeps the shared document's deletion out
    of another reader's list, or when its keeper's list takes the deletion over it."""
    kept = [label_scope.kept_entry("p@x.io")]
    _scope_is(
        monkeypatch,
        LabelScope(
            targets=(NS,),
            shadows={SHADOW: (READ,)},
            capped=frozenset({SHADOW}),
            org=ORG,
            admit=label_scope.AdmitContext(allowed=frozenset({f"{NS}#0"}), reader=reader),
            kept={SHADOW: frozenset({KEPT})},
        ),
    )
    local = _local({"a.md": [Row(SHADOW, 1, None, label=KEPT, entries=kept), Row(NS, 2, 2)]})
    local.setup += [
        ddl("label_sets"),
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces, version)"
        f" VALUES ('{ORG}', '{SHADOW}', {KEPT}, {kept}, 1)",
    ]
    rows = await documents_repo.list_deleted(ORG, NS, window_start=SINCE, before=None, ch=local)
    assert [(r["namespace"], r["source_uri"]) for r in rows] == expected


# Several versions of one address under one name, each in a part of its own: the newest
# under each name decides, as `FINAL` resolves it, and another person's kept version is
# left out only once it is the shadow's newest.
_UNMERGED = {
    "a deletion over an older live version": (
        [Row(NS, 1, None), Row(NS, 3, 1), Row(SHADOW, 2, 2, label=READ)],
        [(NS, "a.md")],
    ),
    "a live version over an older deletion": (
        [Row(NS, 1, 2), Row(NS, 3, None), Row(SHADOW, 2, 3, label=READ)],
        [],
    ),
    "a kept version over a readable live one": (
        [Row(SHADOW, 1, None, label=READ), Row(SHADOW, 4, None, label=KEPT), Row(NS, 3, 2)],
        [(NS, "a.md")],
    ),
}


@needs_clickhouse
@pytest.mark.parametrize("case", list(_UNMERGED))
async def test_each_names_newest_version_decides_over_its_unmerged_older_ones(
    case: str,
) -> None:
    """Fails when a version below a name's newest one at the address decides: a live
    version a deletion replaced keeps the address out, a deletion a write replaced lists
    it, or the readable version a kept one replaced stands in for it."""
    rows, expected = _UNMERGED[case]
    assert await _listed({"a.md": rows}) == expected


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


# Each head an address can hold under one name: none, live or deleted, served or hidden,
# and under the shadow another person's own kept version.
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
    "kept by another, live": Row(SHADOW, 4, None, label=KEPT),
    "kept by another, deleted": Row(SHADOW, 6, 1, label=KEPT),
}


def _others_kept(head: Row) -> bool:
    """Whether `head` is a version another person keeps, of a set the caller does not read,
    which takes no part in judging the address (`label_scope.unkept_and`)."""
    return head.namespace == SHADOW and head.label in SCOPE.kept[SHADOW] - {*SCOPE.shadows[SHADOW]}


@needs_clickhouse
async def test_the_list_keeps_exactly_the_addresses_label_split_judges_deleted() -> None:
    """Every pair of heads under the two names, in one namespace: the list keeps an
    address exactly when its judged rows (`label_scope.judged_rows`), of the heads that are
    no other person's kept version, hold no live row and the caller's scope admits the
    newest deleted one, and lists that row, as `documents.label_split` judges an address.
    Fails on any pair the statement judges otherwise."""
    addresses: dict[str, list[Row]] = {}
    expected: set[tuple[str, str]] = set()
    for (t, target), (s, shadow) in product(_TARGET_HEADS.items(), _SHADOW_HEADS.items()):
        heads = [h for h in (target, shadow) if h is not None]
        if not heads:
            continue
        uri = f"{t}+{s}.md".replace(" ", "-").replace("'", "").replace(",", "")
        addresses[uri] = heads
        judged = label_scope.judged_rows(
            [h.judged() for h in heads if not _others_kept(h)], deleted_column="superseded_at"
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


# --- a list that keeps deleted documents (`include_superseded`) -----------------------------

OTHER = "notes"  # a second namespace a list reads beside `NS`
OTHER_SHADOW = naming.shadow_of(OTHER)
# A reader of both namespaces: each shadow's readable set and another person's kept set.
BOTH = replace(
    SCOPE,
    targets=(NS, OTHER),
    shadows={SHADOW: (READ,), OTHER_SHADOW: (READ,)},
    loaded={s: frozenset({READ, HIDDEN, KEPT}) for s in (SHADOW, OTHER_SHADOW)},
    kept={SHADOW: frozenset({KEPT}), OTHER_SHADOW: frozenset({KEPT})},
)


def _org_may_hold_labels(monkeypatch: pytest.MonkeyPatch, possible: bool = True) -> None:
    async def labels_possible(org: str) -> bool:
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)


def _listing(addresses: dict[str, Sequence[Row]]) -> LocalCH:
    """`_local`, with the chunk tables a list's chunk counts read."""
    local = _local(addresses)
    local.setup[2:2] = [ddl("chunks"), ddl("chunk_supersessions")]
    return local


async def _kept_with_deleted(
    addresses: dict[str, Sequence[Row]], namespaces: Sequence[str] = (NS,)
) -> set[tuple[str, str]]:
    rows = await documents_repo.list_with_chunk_counts(
        ORG, list(namespaces), include_superseded=True, limit=200, ch=_listing(addresses)
    )
    return {(r["namespace"], r["source_uri"]) for r in rows}


def _heads_listed(heads: Sequence[Row], uri: str, scope: LabelScope) -> set[tuple[str, str]]:
    """The rows of `heads`, one address's newest under each name, that a list keeping
    deleted documents lists under `scope`: each live one the scope admits, and a deleted one
    only when it is the row the address is judged by (`label_scope.judged_rows`, of the
    heads that are no other person's kept version) and the scope admits it."""
    judged = label_scope.judged_rows(
        [h.judged() for h in heads if not _others_kept(h)], deleted_column="superseded_at"
    )
    return {
        (h.namespace, uri)
        for h in heads
        if label_scope.admits(h.judged(), scope) and (h.deleted_at is None or h.judged() in judged)
    }


@needs_clickhouse
async def test_a_list_with_deleted_documents_keeps_a_tombstone_only_where_it_is_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every pair of heads under the two names: a list with `include_superseded` keeps
    every live row the caller's scope admits, and a deleted row only where it is the row its
    address is judged by, as `list_deleted` judges it. Fails on any pair it lists otherwise:
    among them the tombstone a labelled write left under the namespace when it moved the
    document into the shadow under a set the caller does not read, which the list would
    show as a deleted document at an address that holds nothing for that caller."""
    _org_may_hold_labels(monkeypatch)
    addresses: dict[str, list[Row]] = {}
    expected: set[tuple[str, str]] = set()
    for (t, target), (s, shadow) in product(_TARGET_HEADS.items(), _SHADOW_HEADS.items()):
        heads = [h for h in (target, shadow) if h is not None]
        if not heads:
            continue
        uri = f"{t}+{s}.md".replace(" ", "-").replace("'", "").replace(",", "")
        addresses[uri] = heads
        expected |= _heads_listed(heads, uri, SCOPE)
    assert ("docs", "deleted-older+live-hidden.md") not in expected
    assert await _kept_with_deleted(addresses) == expected


@needs_clickhouse
async def test_a_list_of_two_namespaces_judges_each_address_under_its_own_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One address in two namespaces: fails when a list with `include_superseded` judges the
    rows of both namespaces at the address together, so a document live in one keeps the
    other's deletion out, or when one namespace's kept sets leave out the other's."""
    _scope_is_any(monkeypatch, BOTH)
    _org_may_hold_labels(monkeypatch)
    rows = {
        # Moved out of reach in one namespace, deleted in the other.
        "a.md": [Row(NS, 1, 2), Row(SHADOW, 2, None, label=HIDDEN), Row(OTHER, 3, 1)],
        # Deleted beside another person's kept version, in each namespace.
        "k.md": [
            Row(SHADOW, 1, None, label=KEPT),
            Row(NS, 2, 2),
            Row(OTHER_SHADOW, 1, None, label=KEPT),
            Row(OTHER, 2, 2),
        ],
        # Moved within reach in the other namespace.
        "m.md": [Row(OTHER, 1, 2), Row(OTHER_SHADOW, 2, None, label=READ), Row(NS, 1, 3)],
    }
    assert await _kept_with_deleted(rows, (NS, OTHER)) == {
        (OTHER, "a.md"),
        (NS, "k.md"),
        (OTHER, "k.md"),
        (OTHER_SHADOW, "m.md"),
        (NS, "m.md"),
    }


@needs_clickhouse
async def test_a_folder_with_deleted_documents_keeps_and_counts_what_the_list_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A folder listing's filter terms are the list's: fails when a folder with
    `include_superseded` lists or counts under a prefix the tombstone of a document a
    labelled write moved out of the caller's reach."""
    _org_may_hold_labels(monkeypatch)
    rows: dict[str, Sequence[Row]] = {
        "moved.md": [Row(NS, 1, 2), Row(SHADOW, 2, None, label=HIDDEN)],
        "f/moved.md": [Row(NS, 1, 2), Row(SHADOW, 2, None, label=HIDDEN)],
        "f/deleted.md": [Row(NS, 1, 2)],
        "read.md": [Row(NS, 1, 2), Row(SHADOW, 2, None, label=READ)],
    }
    entries = await documents_repo.directory_entries(
        ORG, [NS], prefix="", limit=100, include_superseded=True, ch=_listing(rows)
    )
    assert entries == [
        documents_repo.DirectoryEntry(NS, "f/", True, 1),
        documents_repo.DirectoryEntry(SHADOW, "read.md", False, 1),
    ]


def _scope_is_any(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


async def _list_page(ch: Any) -> None:
    await documents_repo.list_with_chunk_counts(ORG, [NS], include_superseded=True, ch=ch)


async def _folder_page(ch: Any) -> None:
    await documents_repo.directory_entries(
        ORG, [NS], prefix="", limit=10, include_superseded=True, ch=ch
    )


@pytest.mark.parametrize("read", [_list_page, _folder_page], ids=["by time", "folder"])
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
@pytest.mark.parametrize("scope", [SCOPE, PLAIN], ids=["scope reads labels", "plain scope"])
async def test_a_list_with_deleted_documents_holds_its_store_figures_back_first(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, possible: bool, read: Any
) -> None:
    """A list with `include_superseded` in an org that may hold a labelled row judges a
    deleted row across the names, reading the rows of both at the shadow's addresses
    whatever their labels: fails when the request keeps its store figures then, or when
    the statement leaves that term out. In an org that holds no labelled row no shadow row
    can outrank a tombstone, and the statement is sent as before, without the term: fails
    when it carries it. The page scans the names, so a scope that reads a label column
    holds the figures back in any org, and the plain scope only where the org may hold a
    labelled row: fails when the request keeps them then, or holds them otherwise."""
    _scope_is_any(monkeypatch, scope)
    _org_may_hold_labels(monkeypatch, possible)
    seen: list[tuple[bool, bool]] = []

    class _Client:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            seen.append((request_work.store_parts_withheld(), "jd_shadows" in sql))
            return []

    work = request_work.RequestWork()
    with request_work.bind(work):
        await read(_Client())
    held = possible or scope.reads_labels
    assert (seen, work.store_parts_withheld) == ([(held, possible)], held)
