"""A search reads no version that only an open publication request lets its holder read
(`label_scope.without_requested`): such a version is read by its id alone, so its holder's
search answers as if it were missing. The legs' label scope (`retrieval.label.labelled`)
holds no requested version, nor do the reads of a hit's usage counters, in ClickHouse
(`payload._usage_rows`) or under the Postgres authority (`pg_memory.usage_rows`).

The fixture: a namespace's derived shadow holds a shared row of a label set the holder
reads and, under another user of the same key, a person's kept version of a set the
holder does not read, which the person's open request names."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope, RequestedRow
from server.memory.app.retrieval import pool
from server.memory.app.retrieval.label import labelled
from server.memory.app.search import payload
from server.memory.domain.search_types import RowKey
from server.memory.store import pg_memory
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl
from tests.unit.test_memory_search_service import _q

ORG, NS = "acme", "eng"
SHADOW = naming.shadow_of(NS)
SHARED_SET, KEPT_SET = 11, 12
SHARED_ID = "00000000-0000-0000-0000-0000000000a1"
KEPT_ID = "00000000-0000-0000-0000-0000000000b2"
KEPT_SHA = "b" * 64
# The holder reads the shared set, and the kept version through the request alone.
HOLDER = LabelScope(
    targets=(NS,),
    org=ORG,
    shadows={SHADOW: (SHARED_SET,)},
    loaded={SHADOW: frozenset({SHARED_SET, KEPT_SET})},
    kept={SHADOW: frozenset({KEPT_SET})},
    requested={SHADOW: (RequestedRow(KEPT_ID, KEPT_SET, KEPT_SHA, NS),)},
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def holder(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A loader whose scope of the namespace is the request holder's."""

    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(HOLDER, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    yield


def _memory_row(
    namespace: str,
    user: str,
    memory_id: str,
    label_set: int,
    sha: str,
    value: str,
    *,
    key: str = "k",
    pinned: int = 0,
    evidence: int = 1,
    reinforcement: int = 1,
    session: str = "-",
    entries: tuple[str, ...] = (),
    removed: tuple[str, ...] = (),
) -> str:
    """A live `loom.memory` row of agent `bot`, carrying the label entries `entries` and
    the removals `removed`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, memory_id, label_set_id, content_sha256, pinned, "
        "evidence_count, reinforcement_count, input_namespaces, reach_removed) VALUES "
        f"('{ORG}', '{namespace}', 'bot', '{user}', '{session}', '{key}', 'semantic', "
        f"'{value}', 1, '{memory_id}', {label_set}, '{sha}', {pinned}, {evidence}, "
        f"{reinforcement}, {list(entries)}, {list(removed)})"
    )


def _credit(memory_id: str, event_type: str, count: int, namespace: str = NS) -> str:
    """A usage ledger credit of `memory_id`, recorded under `namespace`."""
    return (
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count) VALUES ('{memory_id}', '{ORG}', '{namespace}', '{event_type}', {count})"
    )


SHARED_ROWS = (
    _memory_row(SHADOW, "-", SHARED_ID, SHARED_SET, "a" * 64, "shared", evidence=2),
    _credit(SHARED_ID, "used", 1),
)
KEPT_ROWS = (
    _memory_row(SHADOW, "pat", KEPT_ID, KEPT_SET, KEPT_SHA, "kept", pinned=1, evidence=7),
    _credit(KEPT_ID, "used", 4),
    _credit(KEPT_ID, "harm", 2),
)
USAGE_TABLES = (ddl("memory"), ddl("memory_usage_events"), ddl("memory_reinforcement"))


def fact_hit(key: str, stored: str) -> SimpleNamespace:
    """A fact hit of the row at `key` stored in `stored`, named by the target."""
    return SimpleNamespace(
        source="fact", memory_key=key, governed=None, namespace=NS, row_namespace=stored
    )


async def usage(
    monkeypatch: pytest.MonkeyPatch, hits: list[SimpleNamespace], *rows: str
) -> tuple[list[dict[str, Any]], int]:
    """The usage counters `memory.search` serves on `hits` over the stored `rows`, and the
    statements it sent."""
    ch = RecordedCH(*USAGE_TABLES, *rows)
    monkeypatch.setattr(payload, "get_client", lambda: ch)
    asked = SimpleNamespace(
        include_usage=True, org=ORG, namespace=NS, user_id=None, session_id=None
    )
    await payload._fill_hit_usage(hits, asked)
    return [vars(h) for h in hits], len(ch.answers)


async def _usage(monkeypatch: pytest.MonkeyPatch, *rows: str) -> tuple[list[dict[str, Any]], int]:
    """The usage counters on the holder's hit of the shared row."""
    return await usage(monkeypatch, [fact_hit("k", SHADOW)], *rows)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_hits_usage_counts_no_version_only_a_request_admits(
    holder: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the usage read lets in the requested version: the kept version's pin,
    counter and ledger credits are summed onto the shared row's hit, which the holder's
    search serves, so its holder reads them where every other reader reads the row's own."""
    served = await _usage(monkeypatch, *SHARED_ROWS, *KEPT_ROWS)
    missing = await _usage(monkeypatch, *SHARED_ROWS)
    assert served == missing
    (counters,), _statements = served
    assert (counters["used_count"], counters["harm_count"], counters["pinned"]) == (1, 0, False)


async def test_the_postgres_usage_read_names_no_requested_version(
    holder: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the heads' usage read under the Postgres authority binds the requested
    version's term: its holder's search would sum that version's counters too."""
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    assert await pg_memory.usage_rows(ORG, [NS], ["k"]) == []
    ((sql, args),) = calls
    assert [SHARED_SET] in args  # the shadow's readable set is still read
    assert "c.memory_id, " not in sql and "unnest(" not in sql
    assert not any(isinstance(a, list) and (KEPT_SHA in a or KEPT_SET in a) for a in args)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_search_legs_scope_reads_no_requested_version(holder: None) -> None:
    """Fails when the label scope a search's legs read under holds the requested versions:
    the value read behind a set chunk's row (`pool._row_values`) would take the kept
    version stored under the shared row's identity, and the chunk would be judged against
    a value no search serves the holder."""
    q = await labelled(_q(org=ORG, namespace=NS))
    shared = _memory_row(NS, "u", SHARED_ID, 0, "a" * 64, "shared", session="s")
    kept = _memory_row(SHADOW, "u", KEPT_ID, KEPT_SET, KEPT_SHA, "kept", session="s")
    served = [{"agent": "bot", "user_id": "u", "session_id": "s", "memory_key": "k"}]
    row = RowKey(NS, "bot", "u", "s", "k")
    for rows, values in (
        ((kept,), {}),
        ((shared, kept), {row: ("shared", "semantic")}),
    ):
        ch = RecordedCH(ddl("memory"), *rows)
        assert await pool._row_values(ch, q, served) == values  # type: ignore[arg-type]


async def test_a_parked_page_serves_no_version_only_a_request_admits(holder: None) -> None:
    """Fails when a parked page's label test admits the requested version: a page another
    reader's search parked, sent by its handle, would serve its holder that version's hit,
    which a page of their own search never holds."""
    from server.memory.app.search import guidance

    asked = SimpleNamespace(org=ORG, namespace=NS)
    hit = SimpleNamespace(memory_key="k", namespace=NS, _row_namespace=SHADOW, _row_label=None)
    key = (ORG, SHADOW, "bot", "pat", "-", "k")
    head = {
        "memory_id": KEPT_ID,
        "label_set_id": KEPT_SET,
        "content_sha256": KEPT_SHA,
        "reach_removed": [],
        "actor": "pat",
    }
    stored = await guidance._label_denied(asked, [hit], {0: key}, {key: head})  # type: ignore[arg-type]
    gone = await guidance._label_denied(asked, [hit], {0: key}, {})  # type: ignore[arg-type]
    assert stored == gone == {0}
