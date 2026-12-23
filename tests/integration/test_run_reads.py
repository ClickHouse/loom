"""A run's record of the namespaces it read against a real ClickHouse
(`server.memory.store.run_reads`): a record reads back through its chain, a run of
another org is no run, rows past their expiry are not read, and each erasure step's
statement is pruned by its skip index and leaves none of its scope's rows."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any

import pytest

from server.core import ch
from server.core.datetimes import naive_utc_now
from server.erasure.store import steps_ledgers
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
def raw() -> Iterator[Any]:
    client = ch_client_from_env()
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    run_reads._families.clear()
    yield connected
    await connected.disconnect()


BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
PERSON = principal_of(Claims("p1@example.com", token_id="jti-p", person="p1@example.com"))
DELEGATED = principal_of(Claims("p1@example.com", token_id="jti-d", act="sa:x"))


def _read(
    org: str, key: str, ns: str, p: Any, *, user: str = "-", session: str = "-"
) -> dict[str, Any]:
    ident = run_reads.Ident(user_id=user, session_id=session, actor=p.subject)
    return run_reads._row(org, key, "read", ns, 0, "", p, ident)


async def _count(raw: Any, org: str, where: str = "1") -> int:
    return int(
        raw.query(
            f"SELECT count() FROM loom.run_reads WHERE org = '{org}' AND {where}"
        ).result_rows[0][0]
    )


async def test_a_record_reads_back_through_its_chain(client: Any) -> None:
    org = unique_org("runreads")
    await run_reads.begin(org, "x0", BOT)
    await run_reads.begin(org, "x1", BOT, parent="x0")
    await run_reads.store.insert(
        [_read(org, "run:x0", "r1", BOT), _read(org, "tok:jti-x::", "r1", BOT)]
    )
    got = await run_reads.reads_of(org, "run:x1")
    assert got.chain == ("run:x1", "run:x0") and got.entries == frozenset({"r1#0"})
    assert (await run_reads.reads_of(org, "tok:jti-x::")).audiences == frozenset({""})
    assert (await run_reads.family_of_run(unique_org("other"), "x0")) is None


async def test_a_row_past_its_expiry_is_not_read(client: Any) -> None:
    org = unique_org("runreads")
    row = _read(org, "run:old", "r1", BOT)
    row["first_read_at"] = naive_utc_now() - timedelta(days=2)
    row["expires_at"] = (naive_utc_now() - timedelta(days=1)).replace(microsecond=0)
    await run_reads.store.insert([row])
    assert not (await run_reads.reads_of(org, "run:old")).recorded


async def test_each_erasure_step_leaves_none_of_its_scope(client: Any, raw: Any) -> None:
    org = unique_org("runreads")
    await run_reads.store.insert(
        [
            _read(org, "run:a", "r1", BOT),
            _read(org, "run:b", "r2", PERSON, user="p1@example.com", session="s1"),
            _read(org, "tok:jti-d:p1@example.com:", "r3", DELEGATED),
            _read(org, "tok:jti-x::", "r4", BOT),
        ]
    )
    await steps_ledgers.delete_run_reads_by_namespace(org, "r1")
    assert await _count(raw, org, "namespace = 'r1'") == 0
    await steps_ledgers.delete_run_reads_by_session(org, "team", "s1")
    assert await _count(raw, org, "session_id = 's1'") == 0
    # The person's erasure reaches the reads made for them, and keeps the bot's own.
    await steps_ledgers.delete_run_reads_by_user(org, ["P1@example.com"])
    assert await _count(raw, org, "has(subjects, 'p1@example.com')") == 0
    assert await _count(raw, org) == 1


@pytest.mark.parametrize(
    ("where", "index"),
    [
        ("namespace = 'r1'", "ns_bloom"),
        ("hasAny(subjects, ['p1@example.com'])", "user_bloom"),
        ("session_id = 's1'", "session_bloom"),
    ],
)
async def test_each_step_statement_is_pruned_by_its_skip_index(
    raw: Any, where: str, index: str
) -> None:
    plan = "\n".join(
        str(r[0])
        for r in raw.query(
            f"EXPLAIN indexes = 1 SELECT count() FROM loom.run_reads WHERE org = 'o' AND {where}"
        ).result_rows
    )
    assert index in plan
