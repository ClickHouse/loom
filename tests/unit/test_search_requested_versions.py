"""A search reads no version that only an open publication request lets its holder read
(`label_scope.without_requested`): such a version is read by its id alone, so its holder's
search answers as if it were missing. The legs' label scope (`retrieval.label.labelled`)
holds no requested version, nor do the reads of a hit's usage counters, in ClickHouse
(`payload._usage_rows`) or under the Postgres authority (`pg_memory.usage_rows`, read here
through a fake of the heads that serves a version only when the read binds what admits
it).

The fixture: a namespace's derived shadow holds a shared row of a label set the holder
reads and, under another user of the same key, a person's kept version of a set the
holder does not read, which the person's open request names."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, NamedTuple
from uuid import UUID

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope, RequestedRow
from server.memory.app.retrieval import pool
from server.memory.app.retrieval.label import labelled
from server.memory.app.search import payload
from server.memory.domain.search_types import RowKey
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
    status: str = "active",
) -> str:
    """A live `loom.memory` row of agent `bot` in `status`, carrying the label entries
    `entries` and the removals `removed`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, memory_id, label_set_id, content_sha256, pinned, "
        "evidence_count, reinforcement_count, input_namespaces, reach_removed, status) VALUES "
        f"('{ORG}', '{namespace}', 'bot', '{user}', '{session}', '{key}', 'semantic', "
        f"'{value}', 1, '{memory_id}', {label_set}, '{sha}', {pinned}, {evidence}, "
        f"{reinforcement}, {list(entries)}, {list(removed)}, '{status}')"
    )


def _credit(memory_id: str, event_type: str, count: int, namespace: str = NS) -> str:
    """A usage ledger credit of `memory_id`, recorded under `namespace`."""
    return (
        "INSERT INTO loom.memory_usage_events (memory_id, org, namespace, event_type, "
        f"event_count) VALUES ('{memory_id}', '{ORG}', '{namespace}', '{event_type}', {count})"
    )


# Each row's credits, recorded under the shadow it is stored in.
SHARED_CREDITS = (_credit(SHARED_ID, "used", 1, SHADOW),)
KEPT_CREDITS = (_credit(KEPT_ID, "used", 4, SHADOW), _credit(KEPT_ID, "harm", 2, SHADOW))
SHARED_ROWS = (
    _memory_row(SHADOW, "-", SHARED_ID, SHARED_SET, "a" * 64, "shared", evidence=2),
    *SHARED_CREDITS,
)
KEPT_ROWS = (
    _memory_row(SHADOW, "pat", KEPT_ID, KEPT_SET, KEPT_SHA, "kept", pinned=1, evidence=7),
    *KEPT_CREDITS,
)
USAGE_TABLES = (ddl("memory"), ddl("memory_usage_events"), ddl("memory_folds"))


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
        include_usage=True,
        org=ORG,
        namespace=NS,
        scope="namespace",
        agent="",
        user_id=None,
        session_id=None,
        session_ids=[],
        run_id=None,
    )
    await payload._fill_hit_usage(hits, asked)
    return [vars(h) for h in hits], len(ch.answers)


class Head(NamedTuple):
    """A live head the Postgres authority holds."""

    namespace: str
    memory_key: str
    memory_id: str
    label_set: int
    sha: str
    pinned: int = 0
    evidence: int = 1


def _admits(head: Head, args: tuple[Any, ...]) -> bool:
    """Whether the label term `label_scope.where_pg` bound as `args` admits `head`: a
    target's head when the target is named, a shadow's when the shadow is named with the
    head's set beside it, and a requested version when its id and content hash are both
    bound."""
    bound = args[2:]
    if any(isinstance(a, list) and head.namespace in a for a in bound):
        return True
    if any(
        name == head.namespace and isinstance(sets, list) and head.label_set in sets
        for name, sets in zip(bound, bound[1:], strict=False)
    ):
        return True
    ids = {x for a in bound if isinstance(a, list) for x in a if isinstance(x, UUID)}
    hashes = {x for a in bound if isinstance(a, list) for x in a if isinstance(x, str)}
    return UUID(head.memory_id) in ids and head.sha in hashes


def heads_read(monkeypatch: pytest.MonkeyPatch, *heads: Head) -> None:
    """Under the Postgres authority, `pg.fetch` answers the usage read
    (`pg_memory.usage_rows`) from `heads`: one row per (namespace, key) of the heads the
    bound label term admits, each head written by agent `bot` for no user."""

    async def fetch(_sql: str, *args: Any) -> list[dict[str, Any]]:
        groups: dict[tuple[str, str], list[Head]] = {}
        for h in heads:
            if h.memory_key in args[1] and _admits(h, args):
                groups.setdefault((h.namespace, h.memory_key), []).append(h)
        return [
            {
                "namespace": ns,
                "memory_key": key,
                "mids": [h.memory_id for h in rows],
                "copies": [["bot", "-", h.memory_id] for h in rows],
                "pinned": max(h.pinned for h in rows),
                "evidence_count": max(h.evidence for h in rows),
                "reinforcement_base": 1,
            }
            for (ns, key), rows in groups.items()
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)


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


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_under_postgres_a_hits_usage_counts_no_version_only_a_request_admits(
    holder: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the heads' usage read under the Postgres authority binds the requested
    version's term: the heads then answer the kept version's id beside the shared row's,
    and its pin and its ledger credits are summed onto the shared row's hit."""
    shared = Head(SHADOW, "k", SHARED_ID, SHARED_SET, "a" * 64, evidence=2)
    requested = Head(SHADOW, "k", KEPT_ID, KEPT_SET, KEPT_SHA, pinned=1, evidence=7)
    heads_read(monkeypatch, shared, requested)
    served = await _usage(monkeypatch, *SHARED_CREDITS, *KEPT_CREDITS)
    heads_read(monkeypatch, shared)
    missing = await _usage(monkeypatch, *SHARED_CREDITS)
    assert served == missing
    (counters,), _statements = served
    assert (counters["used_count"], counters["harm_count"], counters["pinned"]) == (1, 0, False)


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
