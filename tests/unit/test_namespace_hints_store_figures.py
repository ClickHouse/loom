"""A bare decision key's namespace hints (`decision_targets.namespace_hints`): the
org-wide lookup of the namespaces holding an active record at the key
(`records.namespaces_holding`), the caller's reach check of each holder and the read of
the key's rows in each holder it reaches. What that pass reads follows active records at
the key in namespaces the caller cannot reach, so it runs apart from the request: none of
its statements counts in `Server-Timing` or the request's ledger row, and it reads and
fills copies of the request's memos. What its checks note for the caller stays the
request's.

A defect these fail on: a hint pass whose lookup, reach checks or reads count in the
request, so that its figures grow with active records at the key in a namespace the
caller cannot reach, under either memory authority; one that fills the request's memos;
one whose check could not be verified and leaves the request unmarked; and one whose
failed lookup answers anything but the error.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from server.auth import context, fail_closed
from server.auth.jwt import AuthInfo
from server.core import grant_cache, pg, request_work
from server.core.ttl_cache import clear_all
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import decision_mark_reads
from server.memory.app import decision_targets
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.record_identity import KEY_HEX
from server.memory.store import pg_records, records
from server.memory.store.records import ScopedRow
from server.observability.event_args import request_work_columns
from server.operations.base import Role
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, figures_read, run

# The caller reads NS, where the document is, and PEER; it cannot reach APART, whose name
# sorts first, so its check runs before PEER's.
ORG, NS, PEER, APART = "acme", "team", "peer", "apart"
KEY = f"{SCHEMA_NAME}:" + "0" * KEY_HEX
SCHEMA_ID = "00000000-0000-0000-0000-0000000000aa"
MID = "00000000-0000-0000-0000-000000000001"
AUTH = AuthInfo(
    subject="user:ada",
    org=ORG,
    namespaces=(NS, PEER),
    roles=(Role.VIEWER,),
    is_service_account=False,
)

# One statement the request sends outside the hint pass.
_OWN = {"read_rows": 5, "read_bytes": 2048, "elapsed_ns": 2 * 10**6}
_OWN_TIMING = 'app;dur=9, handler;dur=8, ch;dur=2.0;desc="1 statement, 2 kB"'

# The statements the kept tables answer: the lookup's and the read of the key's rows.
_KEPT = re.compile(r"FROM loom\.memory(?:_records)? FINAL")


def _record(namespace: str, n: int, body: str = "{}") -> str:
    """An active record at KEY in `namespace`, its id the `n`th."""
    return (
        "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name, "
        "memory_key, record_json, status) VALUES "
        f"('00000000-0000-0000-0001-{n:012d}', '{ORG}', '{namespace}', '{SCHEMA_ID}', "
        f"'{SCHEMA_NAME}', '{KEY}', '{body}', 'active')"
    )


def _decision_row(namespace: str) -> str:
    """The live decision row at KEY in `namespace`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, status, memory_type) VALUES "
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{KEY}', '{MID}', 'blue-green', 1, "
        f"'active', '{SCHEMA_NAME}')"
    )


# What each world stores: the records at KEY in NS and PEER, and PEER's live row; the
# second adds three active records at KEY in APART, each insert a part of its own.
HIDDEN = '{"outcome": "' + "h" * 4000 + '"}'
WORLDS = {
    "alone": [_record(NS, 1), _record(PEER, 2), _decision_row(PEER)],
    "beside records it cannot reach": [
        _record(NS, 1),
        _record(PEER, 2),
        _decision_row(PEER),
        *(_record(APART, 10 + i, HIDDEN) for i in range(3)),
    ],
}


class _LocalCH:
    """A ClickHouse client whose statements on the decision tables run on clickhouse-local
    over the database kept under `path`, each folded into the request as the client
    folds a statement's summary, with the rows and bytes it read; any other statement (a
    grant, directory or label state read) answers no row and folds one row of 100 bytes.
    Each takes 1 ms."""

    def __init__(self, path: Path) -> None:
        self.path = path

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        read, nbytes = 1, 100
        if _KEPT.search(sql):
            rows, read, nbytes = figures_read(sql, params, path=self.path)
        request_work.note_ch_summary({"read_rows": read, "read_bytes": nbytes, "elapsed_ns": 10**6})
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any]:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else {}

    async def insert(self, *_: Any, **__: Any) -> None:
        return None


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request of AUTH's and its bag, as the transports bind them, that sends one
    statement of its own first."""
    context.set_current_auth(AUTH)
    try:
        with request_work.http_owner({}):
            bag = request_work.begin()
            request_work.note_ch_summary(dict(_OWN))
            yield bag
    finally:
        context.set_current_auth(None)


Hints = dict[str, tuple[str, ...]]


async def _hinted(
    may_read_ns: Callable[[str], Awaitable[bool]] | None = None,
) -> tuple[Hints, str, dict[str, str]]:
    """The hints of KEY for a document in NS in a request on cold caches, the request's
    `Server-Timing` and its ledger row's figures."""
    grant_cache.clear()
    clear_all()
    with _request() as bag:
        got = await decision_targets.namespace_hints(
            ORG,
            [KEY],
            home_ns=NS,
            may_read_ns=may_read_ns or decision_mark_reads.reads_namespace(ORG),
            scope=WHOLE_NAMESPACE,
        )
        header = server_timing_header(9, 8, narrowed=False)
    return got, header, request_work_columns(bag)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.claim_cap
@pytest.mark.sharing_loads
@pytest.mark.label_state
async def test_records_at_the_key_the_caller_cannot_reach_count_in_no_figure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two worlds differ only by three active records at the key in APART. The lookup
    reads them, the real reach check of APART reads that namespace's grant rows, and the
    answer is PEER alone in both. The request's `Server-Timing` and its ledger row's
    figures are those of the one statement it sent itself, with those records or
    without them."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    got: dict[str, tuple[Hints, str, dict[str, str]]] = {}
    for case, rows in WORLDS.items():
        with tempfile.TemporaryDirectory() as path:
            run([ddl("memory_records"), ddl("memory"), *rows], "SELECT 1", path=Path(path))
            ch = _LocalCH(Path(path))
            monkeypatch.setattr(records, "_default_client", lambda ch=ch: ch)
            monkeypatch.setattr("server.core.ch.get_client", lambda ch=ch: ch)
            got[case] = await _hinted()
    alone, beside = got["alone"], got["beside records it cannot reach"]
    assert beside == alone
    assert alone[0] == {KEY: (PEER,)}
    assert alone[1] == _OWN_TIMING
    assert alone[2]["out_ch_statements"] == "1"
    assert alone[2]["out_ch_read_bytes"] == "2048"


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Callable[[list[str]], None]:
    """The namespaces holding an active record at KEY, under either authority, read as one
    statement whose time grows with them; PEER's live row read as one statement."""

    def install(holders: list[str]) -> None:
        async def on_postgres(org: str, schema: str, key: str, *, limit: int) -> list[str]:
            request_work.note_pg_statement(float(len(holders)))
            return holders[:limit]

        async def on_clickhouse(org: str, key: str, *, limit: int, **_: Any) -> list[str]:
            if pg.enabled():
                return await pg_records.namespaces_holding(org, SCHEMA_NAME, key, limit=limit)
            n = len(holders)
            request_work.note_ch_summary(
                {"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": n * 10**6}
            )
            return holders[:limit]

        monkeypatch.setattr(pg_records, "namespaces_holding", on_postgres)
        monkeypatch.setattr(records, "namespaces_holding", on_clickhouse)

    async def rows(org: str, namespace: str, keys: list[str], **_: Any) -> Any:
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 10**6})
        return {k: [ScopedRow("-", "-", "human:ann", 1, True)] for k in keys}

    monkeypatch.setattr(records, "decision_rows_in_scope", rows)
    return install


async def _reaches(namespace: str) -> bool:
    """The caller's reach of `namespace`: one that is not NS or PEER is refused after a
    read of its grant rows, one statement."""
    if namespace in (NS, PEER):
        return True
    request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 10**6})
    return False


@pytest.mark.parametrize("on_postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_the_lookup_counts_in_no_store_part_under_either_authority(
    on_postgres: bool, held: Callable[[list[str]], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres the lookup is a Postgres statement whose time grows with the holders:
    the `pg` part, like the `ch` part, is the same with a holder the caller cannot reach."""
    monkeypatch.setattr(pg, "enabled", lambda: on_postgres)
    got = {}
    for case, holders in {"alone": [PEER, NS], "beside": [APART, PEER, NS]}.items():
        held(holders)
        got[case] = await _hinted(_reaches)
    assert got["beside"] == got["alone"]
    assert got["alone"][0] == {KEY: (PEER,)}
    assert got["alone"][1] == _OWN_TIMING
    assert "out_pg_statements" not in got["alone"][2]


async def test_the_pass_fills_no_memo_of_the_request(held: Callable[[list[str]], None]) -> None:
    """A check of a holder keeps what it learns in a copy of the request's memo, so no
    later read of the request runs fewer statements for a holder the caller cannot
    reach."""
    held([APART, PEER, NS])

    async def remembers(namespace: str) -> bool:
        request_work.memo("test.reach")[namespace] = True
        return namespace == PEER

    with _request():
        got = await decision_targets.namespace_hints(
            ORG, [KEY], home_ns=NS, may_read_ns=remembers, scope=WHOLE_NAMESPACE
        )
        assert got == {KEY: (PEER,)}
        assert request_work.memo("test.reach") == {}


async def test_a_check_the_pass_could_not_verify_marks_the_request(
    held: Callable[[list[str]], None],
) -> None:
    """A holder whose grant could not be read is hinted at no more than a refused one, and
    the request is marked answered unverified once the pass ends, as a check it ran
    itself would mark it."""
    held([APART, PEER, NS])

    async def unverified(namespace: str) -> bool:
        if namespace == APART:
            fail_closed.note_answered_unverified()
            return False
        return namespace == PEER

    with _request() as bag:
        got = await decision_targets.namespace_hints(
            ORG, [KEY], home_ns=NS, may_read_ns=unverified, scope=WHOLE_NAMESPACE
        )
    assert got == {KEY: (PEER,)}
    assert bag.answered_unverified


async def test_a_failed_lookup_answers_its_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass names no namespace it could not read: the lookup's error is the answer,
    which a knowledge read turns into its generic hint, and the request counts the
    statements it sends after it again."""

    async def fails(*_: Any, **__: Any) -> list[str]:
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(records, "namespaces_holding", fails)
    with _request() as bag:
        with pytest.raises(RuntimeError, match="lookup failed"):
            await decision_targets.namespace_hints(
                ORG, [KEY], home_ns=NS, may_read_ns=_reaches, scope=WHOLE_NAMESPACE
            )
        request_work.note_ch_summary(dict(_OWN))
    assert bag.ch_statements == 2
