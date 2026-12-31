"""Same-key supersession judges only the rows its writer's label scope reads.

Under `newest_wins` a write retires the older live rows of its key, and leaves a row that
stands above it live with both flagged for review (`refuse_outranked`). An older row of
the key that carries a removal the writer does not hold is a row the writer is not served:
it is neither retired nor flagged, so what the write answers (its row's `conflicted`
status, a batch's `conflicted` keys, the count it returns) and its audit rows
(`memory.auto_supersede`, `memory.auto_supersede_refused`) name and count only the rows
the writer reads, as for a key that never held the hidden row. While the removals could
not be read, a row carrying any entry the writer does not hold is left out. The same read
under Postgres (the authority's heads) and the same-key mark outside `newest_wins`
(`keys_held_elsewhere`) leave it out too, and the read holds the request's store figures
back under the scope it reads by."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.memory.app import auto_resolution as ar
from server.memory.app import key_supersession
from tests.unit import clickhouse_local
from tests.unit.test_auto_resolution import _fake_supersede

NS, KEY = "ns", "user_city"
# A removal the hidden row carries.
REMOVAL = "hr#3:default_label"
# The writer's label scope over the namespace: one that lacks the removal, one whose
# removals could not be read and holds another label's holder alone, and one that holds it.
READERS = {
    "lacking": LabelScope(targets=(NS,), unheld={NS: (REMOVAL,)}),
    "unread": LabelScope(targets=(NS,), summary_unread=True, allowed=frozenset({"ops#1"})),
    "holding": LabelScope(targets=(NS,)),
}
NEW = "00000000-0000-0000-0000-0000000000a1"
SHOWN = "00000000-0000-0000-0000-0000000000b2"
HIDDEN = "00000000-0000-0000-0000-0000000000c3"
SESSIONS = {NEW: "s-new", SHOWN: "s-shown", HIDDEN: "s-hidden"}


@pytest.fixture(autouse=True)
def _no_erasure(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.claims_fake import no_erasure

    no_erasure(monkeypatch)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    async def _emit(event_type: str, **kw: Any) -> str:
        out.append({"event_type": event_type, **kw})
        return "h"

    monkeypatch.setattr("server.observability.audit.emit", _emit)
    return out


@pytest.fixture
def flagged(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """The pairs sent to review, as `mark_peers_conflicted` hears them."""
    out: list[tuple[str, list[str]]] = []

    async def mark(*, org: str, new_memory_id: str, peer_ids: list[str], namespace: str) -> str:
        out.append((new_memory_id, list(peer_ids)))
        return "conflict"

    monkeypatch.setattr("server.memory.app.conflicts.mark_peers_conflicted", mark)
    return out


def _reader(monkeypatch: pytest.MonkeyPatch, reader: str) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(READERS[reader], targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


def _row(mid: str, **over: Any) -> dict[str, Any]:
    """A live row of the key, as the same-key read answers it."""
    return {
        "memory_id": mid,
        "namespace": NS,
        "agent": "a",
        "user_id": "u",
        "session_id": SESSIONS[mid],
        "memory_key": KEY,
        "memory_type": "semantic",
        "status": "active",
        "value": f"value of {SESSIONS[mid]}",
        "pinned": False,
        "tags": [],
        "reach_removed": [REMOVAL] if mid == HIDDEN else [],
        **over,
    }


def _insert(rows: list[dict[str, Any]]) -> str:
    values = ", ".join(
        f"('o', '{r['namespace']}', '{r['agent']}', '{r['user_id']}', '{r['session_id']}',"
        f" '{r['memory_key']}', toUUID('{r['memory_id']}'), '{r['memory_type']}',"
        f" '{r['value']}', {r['tags']}, '{r['status']}', {r['reach_removed']})"
        for r in rows
    )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, memory_type, value, tags, status, reach_removed) VALUES {values}"
    )


class _LocalCH:
    """The statements of the same-key read, run on clickhouse-local over `rows`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.setup = [clickhouse_local.ddl("memory"), _insert(rows)]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list:
        return clickhouse_local.run(self.setup, sql, params)


class _HeadsCH:
    """Under Postgres the read takes the authority's heads, never ClickHouse."""

    async def query_all(self, *_a: Any, **_k: Any) -> list:
        raise AssertionError("read ClickHouse under Postgres")


def _postgres(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
    from server.memory.store import pg_memory
    from server.settings import settings

    async def heads(org: str, namespace: str, keys: list[str], *, scope: object) -> list:
        return [r for r in rows if r["namespace"] == namespace and r["memory_key"] in keys]

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "live_key_heads", heads)


def _client(monkeypatch: pytest.MonkeyPatch, store: str, rows: list[dict[str, Any]]) -> Any:
    if store == "postgres":
        _postgres(monkeypatch, rows)
        return _HeadsCH()
    if clickhouse_local.CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    return _LocalCH(rows)


def _audits(emitted: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [e["subject"] for e in emitted if e["event_type"] == event_type]


async def _supersede(ch: Any, landed: set[str]) -> tuple[int, bool]:
    """The write's same-key supersession of NEW, an extracted row, inside a request: how
    many rows it retired, and whether the request held its store figures back."""
    new = {**_row(NEW), "source_class": "extracted"}
    with _request() as work:
        n = await key_supersession.supersede_same_key_rows(
            follows=[],
            org="o",
            namespace=NS,
            new_rows=[new],
            ch=ch,
            policy="newest_wins",
            flagged=landed,
        )
    return n, work.store_parts_withheld


STORES = ["clickhouse", "postgres"]


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("reader", ["lacking", "unread"])
async def test_a_hidden_row_that_outranks_the_write_is_neither_flagged_nor_recorded(
    monkeypatch, emitted, flagged, store: str, reader: str
) -> None:
    """Fails when an older row of the key the writer is not served, which stands above
    the new row, is flagged beside it: the write would answer its own row `conflicted`
    and its refusal record would name the hidden row's id, identity and key."""
    _reader(monkeypatch, reader)
    ch = _client(monkeypatch, store, [_row(NEW), _row(SHOWN), _row(HIDDEN)])
    wrote = _fake_supersede(
        monkeypatch,
        {SHOWN, HIDDEN},
        current={SHOWN: {"source_class": "extracted"}, HIDDEN: {"source_class": "asserted"}},
    )
    landed: set[str] = set()
    n, withheld = await _supersede(ch, landed)
    assert (n, wrote) == (1, [SHOWN])
    assert flagged == [] and landed == set()
    assert _audits(emitted, ar.REFUSED_EVENT_TYPE) == []
    (record,) = _audits(emitted, ar.EVENT_TYPE)
    assert [e["memory_id"] for e in record["retired"]] == [SHOWN]
    assert HIDDEN not in repr(emitted) and "s-hidden" not in repr(emitted)
    assert withheld or store == "postgres"


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize("reader", ["lacking", "unread"])
async def test_a_hidden_row_of_equal_standing_is_not_retired(
    monkeypatch, emitted, flagged, store: str, reader: str
) -> None:
    """Fails when a write retires an older row of its key that the writer is not served:
    it would change a row its writer never read and name it in the retirement record."""
    _reader(monkeypatch, reader)
    ch = _client(monkeypatch, store, [_row(NEW), _row(SHOWN), _row(HIDDEN)])
    extracted = {"source_class": "extracted"}
    wrote = _fake_supersede(
        monkeypatch, {SHOWN, HIDDEN}, current={SHOWN: extracted, HIDDEN: extracted}
    )
    n, _ = await _supersede(ch, set())
    assert (n, wrote, flagged) == (1, [SHOWN], [])
    (record,) = _audits(emitted, ar.EVENT_TYPE)
    assert [e["memory_id"] for e in record["retired"]] == [SHOWN]
    assert HIDDEN not in repr(emitted)


@pytest.mark.parametrize("store", STORES)
async def test_a_writer_who_holds_the_removal_judges_the_row_as_before(
    monkeypatch, emitted, flagged, store: str
) -> None:
    """The row is read by a writer whose labels let it in: it outranks the new row, so
    both are flagged and the refusal recorded, beside the row that retired."""
    _reader(monkeypatch, "holding")
    ch = _client(monkeypatch, store, [_row(NEW), _row(SHOWN), _row(HIDDEN)])
    wrote = _fake_supersede(
        monkeypatch,
        {SHOWN, HIDDEN},
        current={SHOWN: {"source_class": "extracted"}, HIDDEN: {"source_class": "asserted"}},
    )
    landed: set[str] = set()
    n, _ = await _supersede(ch, landed)
    assert (n, wrote) == (1, [SHOWN])
    assert flagged == [(NEW, [HIDDEN])] and landed == {NEW}
    (refusal,) = _audits(emitted, ar.REFUSED_EVENT_TYPE)
    assert [e["memory_id"] for e in refusal["kept"]] == [HIDDEN]


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize(
    ("reader", "held"), [("lacking", set()), ("unread", set()), ("holding", {KEY})]
)
async def test_the_same_key_mark_leaves_out_a_row_the_writer_is_not_served(
    monkeypatch, store: str, reader: str, held: set[str]
) -> None:
    """Fails when another session's row of the key that the writer is not served owes the
    write a judgement outside `newest_wins`: the resolver would then judge the writer's
    row against it."""
    _reader(monkeypatch, reader)
    rule = {"memory_type": "preference", "tags": ["source:claude-code", "source_role:user"]}
    ch = _client(monkeypatch, store, [_row(HIDDEN, **rule)])
    writer = {"agent": "a", "user_id": "u", "session_id": "s-new", "memory_key": KEY}
    found = await key_supersession.keys_held_elsewhere(
        org="o", namespace=NS, memory_rows=[writer], ch=ch
    )
    assert found == held


@pytest.mark.parametrize("store", STORES)
@pytest.mark.parametrize(("reader", "read"), [("lacking", [SHOWN]), ("holding", [HIDDEN, SHOWN])])
async def test_the_rows_a_named_supersession_reads_are_those_the_caller_is_served(
    monkeypatch, store: str, reader: str, read: list[str]
) -> None:
    """`decision.record` with `supersedes` takes the named keys' rows from the same read:
    a row the caller is not served is not among them, so it stays live and a key that
    holds no other answers `unknown`."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    _reader(monkeypatch, reader)
    ch = _client(monkeypatch, store, [_row(SHOWN), _row(HIDDEN)])
    rows = await key_supersession.live_rows("o", NS, [KEY], ch=ch, scope=WHOLE_NAMESPACE)
    assert sorted(r["memory_id"] for r in rows) == sorted(read)
