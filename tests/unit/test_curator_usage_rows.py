"""The curator's usage reads count a credit for a live row the request reads, by the name
the credit was recorded under (`curator._read_rows`, and the usage label probe's own read
of `loom.memory` with `FINAL`, `curator._USAGE_LABELLED_SQL`), on clickhouse-local.

A person's kept version keeps the shared row's memory id in the namespace's derived shadow,
beside the shared row in the namespace, and its credits are recorded under the shadow. A
reader who reads the shared row and not the kept version, nor another row of the shadow
under a set it does not hold, is answered as if those rows were missing: their harm reports
neither list nor count, their `used` labels neither label the namespace nor count for the
shared row's pin. The person, who reads both copies of the id, counts both."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import replace

import pytest

from server.core import label_scope, request_work
from server.core.event_source import STORE_PARTS_WITHHELD
from server.core.label_scope import LabelScope
from server.identity.api.models_namespace_guide import NamespaceGuideGetOutput
from server.memory.api.models_curator import CuratorPrimer, CuratorStatusInput
from server.memory.app import curator_status
from server.memory.app.search import pg_validation
from server.memory.domain import curator as codes
from server.memory.store import curator, reads
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_change_read_store_figures import _SummarizedCH
from tests.unit.test_search_requested_versions import (
    HOLDER,
    KEPT_ID,
    KEPT_SET,
    KEPT_SHA,
    NS,
    ORG,
    SHADOW,
    SHARED_ID,
    SHARED_SET,
    _credit,
    _memory_row,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

# The one memory id of the shared row and the person's kept version of it.
X = "00000000-0000-0000-0000-0000000000c3"
# A row of the shadow under the set every reader of the namespace reads.
Y = "00000000-0000-0000-0000-0000000000d4"
# A row of the shadow under a set no reader here holds.
Z = "00000000-0000-0000-0000-0000000000e5"
HIDDEN_SET = 13
KEPT = (label_scope.kept_entry("pat"),)

SHARED = _memory_row(NS, "-", X, 0, "a" * 64, "shared", pinned=1)
KEPT_COPY = _memory_row(SHADOW, "-", X, KEPT_SET, "b" * 64, "kept", entries=KEPT, pinned=1)
LABELLED = _memory_row(SHADOW, "-", Y, SHARED_SET, "c" * 64, "labelled", key="k2")
HIDDEN = _memory_row(SHADOW, "-", Z, HIDDEN_SET, "d" * 64, "hidden", key="k3")
TABLES = (ddl("memory"), ddl("memory_usage_events"), ddl("memory_usage_totals"))


def _total(memory_id: str, column: str, count: int, namespace: str = NS) -> str:
    """A usage totals row of `memory_id` under `namespace`, as the totals view folds a
    credit."""
    return (
        f"INSERT INTO loom.memory_usage_totals (org, namespace, memory_id, {column}) "
        f"VALUES ('{ORG}', '{namespace}', '{memory_id}', {count})"
    )


def _scoped(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A reader of the namespace and of the shadow's shared set: the shared row and the
    labelled row, neither the kept version nor the hidden row."""
    _scoped(
        monkeypatch,
        LabelScope(
            targets=(NS,),
            org=ORG,
            shadows={SHADOW: (SHARED_SET,)},
            kept={SHADOW: frozenset({KEPT_SET})},
        ),
    )
    yield


@pytest.fixture
def person(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The kept version's person, who reads the shared row and the kept version."""
    _scoped(
        monkeypatch,
        LabelScope(
            targets=(NS,),
            org=ORG,
            shadows={SHADOW: (KEPT_SET,)},
            kept={SHADOW: frozenset({KEPT_SET})},
        ),
    )
    yield


async def _harmed(*rows: str) -> list[dict[str, object]]:
    return await curator.harmed(ORG, NS, limit=10, ch=LocalCH(*TABLES, *rows))


HARM = (
    _total(X, "harm_count", 1),
    _total(X, "harm_count", 4, SHADOW),
    _total(Z, "harm_count", 3, SHADOW),
)


async def test_a_harm_report_counts_for_the_rows_the_reader_reads(reader: None) -> None:
    """Fails when the kept version's harm, recorded under the shadow, is summed onto the
    shared row's id, and when a row the reader does not read is listed: the read summed
    the totals by id under both names whatever the reader read (`[X: 5, Z: 3]`)."""
    served = await _harmed(SHARED, KEPT_COPY, HIDDEN, *HARM)
    missing = await _harmed(SHARED, *HARM)
    assert served == missing == [{"id": X, "harm": 1}]


async def test_the_person_counts_the_harm_of_both_copies_of_the_id(person: None) -> None:
    assert await _harmed(SHARED, KEPT_COPY, HIDDEN, *HARM) == [{"id": X, "harm": 5}]


async def test_a_labelled_rows_harm_counts_under_its_own_name_alone(reader: None) -> None:
    """A credit counts for the row stored under the name it was recorded under: one under
    the namespace's name, where no row holds the id, counts for no row of the shadow."""
    harm = (_total(Y, "harm_count", 2), _total(Y, "harm_count", 1, SHADOW))
    assert await _harmed(SHARED, LABELLED, *harm) == [{"id": Y, "harm": 1}]


async def test_only_a_label_of_a_row_the_reader_reads_labels_the_namespace(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `used` label of a row the reader does not read, the hidden row's or the
    kept version's, says that callers label what they use here: the probe read the totals
    of both names whatever the reader read (`True`)."""
    hidden = (_total(Z, "used_count", 1, SHADOW), _total(X, "used_count", 2, SHADOW))
    stored = LocalCH(*TABLES, SHARED, KEPT_COPY, HIDDEN, *hidden)
    assert await curator.usage_labelled(ORG, NS, ch=stored) is False
    own = LocalCH(*TABLES, SHARED, KEPT_COPY, HIDDEN, *hidden, _total(X, "used_count", 1))
    assert await curator.usage_labelled(ORG, NS, ch=own) is True


USED = (_credit(X, "used", 1), _credit(X, "used", 4, SHADOW))
SERVED = ("active", "conflicted")


async def _pins_used(ch: LocalCH) -> dict[tuple[str, str], int]:
    """The `used` labels of the pins the request reads, as the `unpin` section reads them:
    the pinned rows, then the labels under each pin's stored name."""
    pins = await curator.pinned_rows(ORG, NS, statuses=SERVED, limit=10, ch=ch)
    found = [(str(r["namespace"]), str(r["id"])) for r in pins]
    return await curator.used_since(ORG, found, days=30, ch=ch)


async def test_a_pins_used_labels_are_its_own_copys(reader: None) -> None:
    """Fails when the kept version's `used` labels count for the shared row's pin, which
    they share an id with: the read summed both names' labels by id (`{X: 5}`)."""
    served = LocalCH(*TABLES, SHARED, KEPT_COPY, *USED)
    missing = LocalCH(*TABLES, SHARED, USED[0])
    assert await _pins_used(served) == await _pins_used(missing) == {(NS, X): 1}


async def test_the_persons_pins_count_the_labels_of_their_own_copies(person: None) -> None:
    """The person reads both pins of the id, and each counts the labels recorded under
    the name it is stored in."""
    stored = LocalCH(*TABLES, SHARED, KEPT_COPY, *USED)
    assert await _pins_used(stored) == {(NS, X): 1, (SHADOW, X): 4}


async def test_two_pins_of_one_id_are_measured_and_lifted_apart(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person's two pins of the id, the shared row's and their kept version, share a
    version too: each spends its own tokens and counts its own labels in the `primer` and
    `unpin` sections. Fails when the pins are keyed by id: one length stands for both
    (20 or 4 tokens), and one pin's count is listed for the other."""
    shared = _memory_row(NS, "-", X, 0, "a" * 64, "s" * 40, pinned=1)
    kept = _memory_row(SHADOW, "-", X, KEPT_SET, "b" * 64, "k" * 8, entries=KEPT, pinned=1)
    ch = LocalCH(*TABLES, shared, kept, *USED)

    async def no_guide(org: str, ns: str) -> NamespaceGuideGetOutput:
        return NamespaceGuideGetOutput(found=False)

    monkeypatch.setattr(curator, "_default_client", lambda: ch)
    monkeypatch.setattr(curator_status, "current_guide", no_guide)
    monkeypatch.setattr(codes, "PINNED_BUDGET_TOKENS", 5)
    primer, unpin = await curator_status._pinned(ORG, NS, 10, primer=True, unpin=True)
    assert primer is not None and unpin is not None
    # 40 characters are 10 tokens, 8 are 2.
    assert (primer.pinned, primer.pinned_tokens, primer.over) == (2, 12, True)
    # Over a budget of 5, the less used pin, the shared row's with one label, is lifted,
    # which leaves the kept version's 2 tokens.
    assert [(f.memory_id, f.code, f.count) for f in unpin.listed] == [(X, codes.OVER_BUDGET_PIN, 1)]


async def _unpin_report(
    monkeypatch: pytest.MonkeyPatch, *rows: str
) -> tuple[list[tuple[str, str, int, bool]], int]:
    """The `unpin` section `curator.status` answers over `rows`, with every pin over a
    budget of 0 tokens, as (memory_key, code, count, whether it names a write) for each
    item, and the count a scheduled pass stores of the same section. The revisions the
    answer cites are read by the report's own read (`finding_evidence.revisions_for`)."""
    ch = LocalCH(*TABLES, *rows)
    monkeypatch.setattr(curator, "_default_client", lambda: ch)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(codes, "PINNED_BUDGET_TOKENS", 0)

    async def running(org: str, ns: str) -> curator_status._Running:
        return curator_status._Running("off", "off", None, None, [], False)

    monkeypatch.setattr(curator_status, "_running", running)
    out = await curator_status.handle_curator_status(
        CuratorStatusInput(org=ORG, namespace=NS, sections=["unpin"])
    )
    assert out.unpin is not None and out.unpin.unavailable == ""
    items = [(i.memory_key, i.code, i.count, i.apply is not None) for i in out.unpin.items]
    stored, _ = (await curator_status.count_sections(ORG, NS, ["unpin"], 20))["unpin"]
    return items, stored


async def test_each_copy_the_person_reads_is_its_own_pin_to_lift(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person's two pins of the id, the shared row's and their kept version, are two
    items of the answer, as they are two of the count a scheduled pass stores. Neither
    names a write: `memory.unpin` addresses the key, which both copies hold. Fails when
    the report keeps one revision an id: the copy it cites is listed alone, and the pass
    stores 1."""
    items, stored = await _unpin_report(monkeypatch, SHARED, KEPT_COPY, *USED)
    assert sorted(items) == [
        ("k", codes.OVER_BUDGET_PIN, 1, False),
        ("k", codes.OVER_BUDGET_PIN, 4, False),
    ]
    assert stored == len(items)


async def test_a_restored_copy_at_another_key_is_its_own_pin_to_lift(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restored copy keeps the id at another key: each pinned copy is an item, under its
    own key. Fails when the report keeps one revision an id: the copy it cites is listed
    alone, and the pass stores 1."""
    restored = _memory_row(NS, "-", X, 0, "c" * 64, "restored", key="k9", pinned=1)
    items, stored = await _unpin_report(monkeypatch, SHARED, restored, *USED)
    assert sorted(items) == [
        ("k", codes.OVER_BUDGET_PIN, 1, False),
        ("k9", codes.OVER_BUDGET_PIN, 1, False),
    ]
    assert stored == len(items)


async def test_a_copy_the_reader_does_not_read_neither_lists_nor_withholds_a_write(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kept version the reader does not read is no pin of theirs: the shared row is
    listed alone, counted once, and names its write, as it does with no kept version."""
    with_kept = await _unpin_report(monkeypatch, SHARED, KEPT_COPY, *USED)
    alone = await _unpin_report(monkeypatch, SHARED, *USED)
    assert with_kept == alone == ([("k", codes.OVER_BUDGET_PIN, 1, True)], 1)


# A removal the reader does not hold, on a row of the namespace itself.
REMOVAL = "finance#1:default_label"
W = "00000000-0000-0000-0000-0000000000f6"
REMOVED = _memory_row(NS, "-", W, 0, "e" * 64, "removed", key="k4", removed=(REMOVAL,))


@pytest.fixture
def unremoved(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A reader of the namespace who does not hold the removal on `REMOVED`."""
    _scoped(monkeypatch, LabelScope(targets=(NS,), org=ORG, unheld={NS: (REMOVAL,)}))
    yield


async def test_a_hidden_row_of_the_namespace_neither_lists_nor_labels(unremoved: None) -> None:
    """A row of the namespace itself that a removal hides from the reader answers like a
    missing one. Fails when its harm is listed or its `used` label labels the namespace."""
    used = _total(W, "used_count", 1)
    stored = LocalCH(*TABLES, SHARED, REMOVED, _total(W, "harm_count", 2), used)
    assert await curator.harmed(ORG, NS, limit=10, ch=stored) == []
    assert await curator.usage_labelled(ORG, NS, ch=stored) is False


@pytest.fixture
def holder(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The holder of an open publication request, who reads the kept version it names by
    its id alone (`test_search_requested_versions.HOLDER`)."""
    _scoped(monkeypatch, HOLDER)
    yield


SHARED_VERSION = _memory_row(SHADOW, "-", SHARED_ID, SHARED_SET, "a" * 64, "shared", pinned=1)
REQUESTED = _memory_row(SHADOW, "pat", KEPT_ID, KEPT_SET, KEPT_SHA, "kept", pinned=1)


async def test_a_version_only_a_request_admits_counts_for_nothing(holder: None) -> None:
    """A report on a namespace reads no version that only an open publication request lets
    its holder read. Fails when the requested version's harm is listed, its `used` label
    labels the namespace, or its pin's labels are counted."""
    usage = (
        _total(KEPT_ID, "harm_count", 3, SHADOW),
        _total(KEPT_ID, "used_count", 2, SHADOW),
        _credit(KEPT_ID, "used", 2, SHADOW),
    )
    stored = LocalCH(*TABLES, SHARED_VERSION, REQUESTED, *usage)
    assert await curator.harmed(ORG, NS, limit=10, ch=stored) == []
    assert await curator.usage_labelled(ORG, NS, ch=stored) is False
    assert await _pins_used(stored) == {}


def _served_on(memory_id: str, days_ago: int, namespace: str = NS) -> str:
    """One agent label's reads of `memory_id` under `namespace` on one day."""
    return (
        "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day, served, "
        f"last_at) VALUES ('{ORG}', '{namespace}', '{memory_id}', 'bot', today() - {days_ago}, "
        "1, now())"
    )


async def test_a_hidden_rows_served_days_are_not_counted(unremoved: None) -> None:
    """A pin candidate is a row the reader reads, not pinned, with a served status: a row of
    the namespace that a removal hides from it answers like a missing one, and so does a
    row that is pinned already. Fails when the hidden or the pinned row's served days are
    counted, so its id is listed and takes a place under the section's bound."""
    candidate = _memory_row(NS, "-", X, 0, "a" * 64, "shared")
    served = [_served_on(X, day) for day in range(3)] + [_served_on(W, day) for day in range(4)]
    stored = LocalCH(*TABLES, ddl("memory_served_daily"), candidate, REMOVED, *served)
    missing = LocalCH(*TABLES, ddl("memory_served_daily"), candidate, *served)
    pinned = LocalCH(*TABLES, ddl("memory_served_daily"), SHARED, *served)
    for ch, listed in ((stored, [(X, 3)]), (missing, [(X, 3)]), (pinned, [])):
        rows = await curator.served_days(
            ORG, NS, window_days=7, min_days=3, statuses=SERVED, limit=1, ch=ch
        )
        assert [(r["id"], int(r["days"])) for r in rows] == listed


# The curator's reads of `loom.memory` FINAL by id (`_read_rows`, the usage label probe).
BY_ID: dict[str, Callable[[LocalCH], Awaitable[object]]] = {
    "harmed": lambda ch: curator.harmed(ORG, NS, limit=10, ch=ch),
    "served_days": lambda ch: curator.served_days(
        ORG, NS, window_days=7, min_days=1, statuses=SERVED, limit=10, ch=ch
    ),
    "usage_labelled": lambda ch: curator.usage_labelled(ORG, NS, ch=ch),
}


@pytest.mark.parametrize("hidden", [True, False], ids=["a hidden row", "no hidden row"])
@pytest.mark.parametrize("name", sorted(BY_ID))
async def test_a_read_by_id_holds_the_store_figures_back_whatever_it_finds(
    reader: None, name: str, hidden: bool
) -> None:
    """Each read binds `loom.memory` by the names and ids alone and judges the rows after,
    so the rows and bytes it reads grow with a row the reader is not served: here the
    hidden row of the shadow, with a harm report, a `used` label and a served day. The
    request holds its store figures back before the read, decided by its label scope, so
    `Server-Timing` and the ledger row read the same whether or not that row is there.
    Fails when a read keeps its figures."""
    rows = [SHARED]
    if hidden:
        rows += [
            HIDDEN,
            _total(Z, "harm_count", 3, SHADOW),
            _total(Z, "used_count", 1, SHADOW),
            _served_on(Z, 0, SHADOW),
        ]
    work = request_work.RequestWork()
    with request_work.bind(work):
        await BY_ID[name](LocalCH(*TABLES, ddl("memory_served_daily"), *rows))
    assert work.store_parts_withheld


# A pin of the shadow under the set no reader here holds.
HIDDEN_PIN = _memory_row(SHADOW, "-", Z, HIDDEN_SET, "d" * 64, "hidden", key="k3", pinned=1)


async def _primer_alone(
    monkeypatch: pytest.MonkeyPatch, *rows: str
) -> tuple[CuratorPrimer | None, str, dict[str, str]]:
    """A `curator.status` that asks for the `primer` section alone over `rows`, in a request
    of its own whose statements fold the rows and bytes clickhouse-local reports them
    reading: the section, and the `Server-Timing` and ledger row's statement columns the
    request's builders give. The rows are merged into one part, as a table's parts merge,
    so a hidden row shares its granule with the served one: the label set's skip index
    then cannot prune it."""
    ch = _SummarizedCH(*TABLES, *rows, "OPTIMIZE TABLE loom.memory FINAL")

    async def running(org: str, ns: str) -> curator_status._Running:
        return curator_status._Running("off", "off", None, None, [], False)

    async def no_guide(org: str, ns: str) -> NamespaceGuideGetOutput:
        return NamespaceGuideGetOutput(found=False)

    monkeypatch.setattr(curator, "_default_client", lambda: ch)
    monkeypatch.setattr(curator_status, "_running", running)
    monkeypatch.setattr(curator_status, "current_guide", no_guide)
    with request_work.http_owner({}):
        work = request_work.begin()
        out = await curator_status.handle_curator_status(
            CuratorStatusInput(org=ORG, namespace=NS, sections=["primer"])
        )
        timing = server_timing_header(1, narrowed=False)
        columns = request_work_columns(work)
    return out.primer, timing, columns


async def test_a_primer_alone_reports_the_same_figures_beside_a_pin_the_reader_is_not_served(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call for the primer alone reads the pinned rows by the names and judges their label
    columns after the merge, so the rows and bytes it reads grow with a pin the reader is
    not served: the kept version and the pin of a set it does not read. No other read of
    such a call holds the figures back. Fails when the request keeps them: the two worlds'
    `Server-Timing` and ledger rows differ by the hidden pins' rows and bytes."""
    alone = await _primer_alone(monkeypatch, SHARED)
    beside = await _primer_alone(monkeypatch, SHARED, KEPT_COPY, HIDDEN_PIN)
    assert alone == beside
    primer, timing, columns = alone
    assert primer is not None and primer.pinned == 1
    assert timing == "app;dur=1"
    assert columns == {STORE_PARTS_WITHHELD: "true"}


@pytest.mark.parametrize(
    ("scope", "possible", "held"),
    [
        (LabelScope(targets=(NS,), org=ORG, shadows={SHADOW: (SHARED_SET,)}), False, True),
        (LabelScope(targets=(NS,), org=ORG), True, True),
        (LabelScope(targets=(NS,), org=ORG), False, False),
    ],
    ids=["reads a set", "plain, org may hold labels", "plain, org holds none"],
)
async def test_the_call_decides_its_figures_before_the_barrier_and_any_section(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, possible: bool, held: bool
) -> None:
    """Several sections read labelled rows by the names and hold nothing on their own: the
    primer, the unpin pins, the queue's counts, the stale and the opinion reads. The scope
    and the org decide the store figures once, before the first read: before the Postgres
    publication barrier, whose statements and wait count in the request's figures, and
    before any section. Fails when the hold waits for the barrier or a section's read."""
    _scoped(monkeypatch, scope)

    async def check(org: str) -> bool:
        return possible

    seen: list[tuple[str, bool]] = []

    @contextlib.asynccontextmanager
    async def barrier(org: str, namespaces: Sequence[str], **_kw: object) -> AsyncIterator[None]:
        seen.append(("barrier", request_work.store_parts_withheld()))
        yield

    async def status(input: CuratorStatusInput, *, served: object) -> None:
        seen.append(("sections", request_work.store_parts_withheld()))

    monkeypatch.setattr(label_scope, "_labels_possible", check)
    monkeypatch.setattr(pg_validation, "published_reads", barrier)
    monkeypatch.setattr(curator_status, "_status", status)
    with request_work.http_owner({}):
        request_work.begin()
        await curator_status.handle_curator_status(
            CuratorStatusInput(org=ORG, namespace=NS, sections=["primer"])
        )
    assert seen == [("barrier", held), ("sections", held)]


@pytest.fixture
def kept_only(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The kept version's person, who does not hold the removal on the shared row: they
    read the kept version of the id and not the shared row."""
    _scoped(
        monkeypatch,
        LabelScope(
            targets=(NS,),
            org=ORG,
            shadows={SHADOW: (KEPT_SET,)},
            kept={SHADOW: frozenset({KEPT_SET})},
            unheld={NS: (REMOVAL,)},
        ),
    )
    yield


async def test_a_breadth_candidates_days_are_its_own_copys(kept_only: None) -> None:
    """A fact listed for its readers is read under the name it is stored in, where its
    served days are recorded. Fails when the days of the shared row the reader does not
    read, which keeps the same id under the namespace, are counted for the kept version
    (`{X: 4}`)."""
    shared = _memory_row(NS, "-", X, 0, "a" * 64, "shared", removed=(REMOVAL,))
    kept = _memory_row(SHADOW, "-", X, KEPT_SET, "b" * 64, "kept", entries=KEPT)
    served = [_served_on(X, day) for day in range(4)] + [_served_on(X, 0, SHADOW)]
    ch = LocalCH(*TABLES, ddl("memory_served_daily"), shared, kept, *served)
    # The key's one row the reader reads is the kept version.
    rows = await curator.rows_by_key(ORG, NS, ["k"], statuses=SERVED, limit=10, ch=ch)
    assert [r["id"] for r in rows] == [X]
    candidates = await curator.unpinned_ids(ORG, NS, [X], statuses=SERVED, ch=ch)
    assert candidates == {(SHADOW, X)}
    assert await curator.served_days_of(ORG, sorted(candidates), window_days=7, ch=ch) == {X: 1}


@pytest.mark.parametrize("present", [True, False])
async def test_a_kept_version_takes_no_place_of_the_limit(person: None, present: bool) -> None:
    """The shared row and its kept version are one row of the read by key, and one toward
    its limit. Fails when the copy takes a place another fact would have, or when another
    writer's row of the key is taken for a copy."""
    other = _memory_row(NS, "sam", Z, 0, "d" * 64, "other")
    ch = LocalCH(*TABLES, SHARED, KEPT_COPY, other)

    async def ids(limit: int) -> list[str]:
        rows = await curator.rows_by_key(
            ORG, NS, ["k"], statuses=SERVED, limit=limit, present=present, ch=ch
        )
        return sorted(r["id"] for r in rows)

    assert await ids(10) == [X, Z]
    assert await ids(2) == [X, Z]


# A set the reader reads on the rows it wrote alone, and that writer.
OWN_SET = 21
WRITER = "human:pat"
MINE = "00000000-0000-0000-0000-0000000000a7"
THEIRS = "00000000-0000-0000-0000-0000000000b8"


def _written(memory_id: str, actor: str, key: str, *, pinned: int) -> str:
    """A live row of the shadow under `OWN_SET` that `actor` wrote."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, memory_id, label_set_id, pinned, actor, status) VALUES "
        f"('{ORG}', '{SHADOW}', 'bot', '-', '-', '{key}', 'semantic', 'v', 1, '{memory_id}', "
        f"{OWN_SET}, {pinned}, '{actor}', 'active')"
    )


@pytest.fixture
def own_rows(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A reader of the namespace who reads the shadow's `OWN_SET` on the rows it wrote."""
    _scoped(
        monkeypatch,
        LabelScope(
            targets=(NS,), org=ORG, own_only={SHADOW: frozenset({OWN_SET})}, own_actor=WRITER
        ),
    )
    yield


@pytest.mark.parametrize("pinned", [1, 0])
async def test_the_readers_own_row_is_a_pin_and_a_candidate(own_rows: None, pinned: int) -> None:
    """A row of a set the reader reads on its own rows alone is read as the harm and
    served-day reads read it: the reader's own row is a pin, with its text measured, or a
    candidate under its key, and another writer's row of the set is neither. Fails when
    the condition is rendered for no table, which reads none of the set's rows."""
    ch = LocalCH(
        *TABLES,
        _written(MINE, WRITER, "k5", pinned=pinned),
        _written(THEIRS, "human:sam", "k6", pinned=pinned),
    )
    pins = await curator.pinned_rows(ORG, NS, statuses=SERVED, limit=10, ch=ch)
    by_key = await curator.rows_by_key(ORG, NS, ["k5", "k6"], statuses=SERVED, limit=10, ch=ch)
    unpinned = await curator.unpinned_ids(ORG, NS, [MINE, THEIRS], statuses=SERVED, ch=ch)
    chars = await curator.shown_chars(ORG, NS, pins, ch=ch)
    read = (
        [(r["id"], r["namespace"]) for r in pins],
        chars,
        [r["id"] for r in by_key],
        unpinned,
    )
    if pinned:
        mine = (MINE, 1, SHADOW, "bot", "-", "-", "k5")
        assert read == ([(MINE, SHADOW)], {mine: 1}, [MINE], set())
    else:
        assert read == ([], {}, [MINE], {(SHADOW, MINE)})
