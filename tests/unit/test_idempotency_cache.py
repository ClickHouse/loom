"""The idempotency cache replays only to the caller who caused the answer.

`server.core.idempotency` covers every branch: the row key is scoped to (org,
subject, operation, client key); a stored answer replays only under that
exact scope and body; a changed body under the same key is a conflict; an
expired row is a miss. A keyed call fails closed: a stored answer that cannot be
read, or an in-progress claim that cannot be taken, refuses it with a retryable 503
before the handler runs. A failed write of the answer after the handler is a no-op:
the write has applied. Under the Postgres authority a call that stored no answer gives
its claim up when its tail settles.

The table is faked as a dict with the row semantics `check` reads.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, Field

import server.core.idempotency as idem
from server.core.errors import BackendUnavailableError
from server.core.label_scope import ItemRef
from server.operations.base import CREDENTIAL


class _Table:
    """`loom.idempotency` as the client sees it: one row per key, last write
    wins (ReplacingMergeTree under FINAL)."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.fail_reads = False
        self.fail_writes = False

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        assert "FINAL" in sql and "idempotency_key = {k:String}" in sql
        if self.fail_reads:
            raise ConnectionError("replica down")
        return self.rows.get(params["k"])

    async def insert(self, table: str, rows: list[dict[str, Any]], **_k: Any) -> None:
        assert table == "loom.idempotency"
        if self.fail_writes:
            raise ConnectionError("replica down")
        for r in rows:
            self.rows[r["idempotency_key"]] = dict(r)


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    t = _Table()
    monkeypatch.setattr(idem, "get_client", lambda: t)
    return t


def _key(org: str = "acme", subject: str = "alice", op: str = "memory.set", k: str = "k1") -> str:
    return idem.scoped_key(k, org=org, subject=subject, operation=op)


BODY = {"org": "acme", "namespace": "team", "memory_key": "a", "value": "x"}


async def _store(
    key: str,
    body: dict[str, Any] = BODY,
    response: Any = None,
    *,
    org: str = "acme",
    subject: str = "alice",
    row_namespace: str = "",
    handler_checks: dict[str, str] | None = None,
) -> None:
    await idem.store(
        key,
        idem.hash_body(body),
        "memory.set",
        200,
        {"version": 1} if response is None else response,
        {"X-Request-Id": "r1"},
        org=org,
        subject=subject,
        row_namespace=row_namespace,
        handler_checks=handler_checks or {},
        touched_labelled=False,
    )


# ------------------------------------------------------------------ scoping


def test_the_row_key_differs_for_every_scope_component() -> None:
    keys = {
        _key(),
        _key(org="rival"),
        _key(subject="bob"),
        _key(op="memory.delete"),
        _key(k="k2"),
    }
    assert len(keys) == 5
    assert all(len(k) == 64 for k in keys)  # fixed-width ORDER BY column


def test_the_key_components_cannot_be_shifted_into_each_other() -> None:
    assert _key(org="a\x1fb", subject="c") != _key(org="a", subject="b\x1fc")


def test_the_parties_of_a_call_are_a_key_part_no_other_part_spells() -> None:
    """The parties a call runs through are hashed as one object keyed by claim, a part of
    its own: one value under two claims is two keys, neither a pin nor a client key whose
    text is that object makes the key, no party and a blank claim are the key with none,
    and the order the claims are given in changes nothing."""
    scope = {"org": "acme", "subject": "alice", "operation": "memory.set"}
    plain = _key()
    by_bot = idem.scoped_key("k1", **scope, acting_parties={"act": "sa:ci"})
    by_caller = idem.scoped_key("k1", **scope, acting_parties={"impersonated_by": "sa:ci"})
    assert len({plain, by_bot, by_caller}) == 3
    assert all(len(k) == 64 for k in (by_bot, by_caller))

    spelled = '{"act":"sa:ci"}'
    assert by_bot != idem.scoped_key("k1", **scope, pinned_user=spelled)
    for forged in (f"k1{spelled}", f'k1",{spelled}', f'k1", {spelled}'):
        assert by_bot != idem.scoped_key(forged, **scope)

    for no_party in ({}, None, {"act": ""}):
        assert idem.scoped_key("k1", **scope, acting_parties=no_party) == plain
    both = {"impersonated_by": "issuer", "agent_principal": "agent:a"}
    turned = dict(reversed(both.items()))
    assert list(both) != list(turned)
    assert idem.scoped_key("k1", **scope, acting_parties=both) == idem.scoped_key(
        "k1", **scope, acting_parties=turned
    )


async def test_the_same_caller_and_body_replay_the_stored_answer(table: _Table) -> None:
    await _store(_key())
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.conflict is False and got.hit is not None
    assert (got.hit.status_code, got.hit.body, got.hit.headers) == (
        200,
        {"version": 1},
        {"X-Request-Id": "r1"},
    )


@pytest.mark.parametrize("recorded", ["team", "-", ""])
async def test_the_stored_answer_returns_the_namespace_it_records(
    table: _Table, recorded: str
) -> None:
    """Fails when the namespace an answer is stored with is not the one its read returns:
    a name, "-" for a call admitted on no namespace, or "" for a row that records none."""
    await _store(_key(), row_namespace=recorded)
    assert table.rows[_key()]["row_namespace"] == recorded
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.row_namespace == recorded


@pytest.mark.parametrize("recorded", [{"team": "ADMIN", "other": "VIEWER"}, {}])
async def test_the_stored_answer_returns_the_checks_it_records(
    table: _Table, recorded: dict[str, str]
) -> None:
    """Fails when the checks an answer is stored with (namespace to role name) are not
    the ones its read returns, or when a row that records none reads as anything but
    none."""
    await _store(_key(), handler_checks=recorded)
    assert table.rows[_key()]["handler_checks"] == recorded
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.handler_checks == recorded


async def test_the_stored_answer_returns_the_documents_it_served(table: _Table) -> None:
    """A stored answer keeps each mirrored document its call served, which its replay
    records again; one that served none reads back none."""
    served = (ItemRef("acl-" + "1" * 24, "https://docs.example.com/a"),)
    await idem.store(
        _key(),
        idem.hash_body(BODY),
        "memory.set",
        200,
        {"version": 1},
        org="acme",
        subject="alice",
        row_namespace="",
        handler_checks={},
        served_namespaces=[served[0].mirror],
        served_items=served,
        touched_labelled=False,
    )
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.served_items == served
    await _store(_key(k="k2"))
    got = await idem.check(_key(k="k2"), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.served_items == ()


@pytest.mark.parametrize(
    "other",
    [
        {"org": "rival"},
        {"subject": "bob"},
        {"op": "memory.delete"},
        {"k": "k2"},
    ],
    ids=["another org", "another subject", "another op", "another client key"],
)
async def test_nobody_else_is_replayed_another_callers_answer(
    table: _Table, other: dict[str, str]
) -> None:
    await _store(_key())
    got = await idem.check(_key(**other), idem.hash_body(BODY))
    assert got == idem.CacheResult(hit=None, conflict=False)


async def test_the_same_key_for_another_namespace_is_a_conflict_not_a_replay(
    table: _Table,
) -> None:
    """The namespace is in the body, not the key: reusing a key for a call
    into another namespace is refused, never answered with the first call's
    result."""
    await _store(_key())
    got = await idem.check(_key(), idem.hash_body({**BODY, "namespace": "other"}))
    assert got == idem.CacheResult(hit=None, conflict=True)


async def test_a_different_body_under_the_same_key_is_a_conflict(table: _Table) -> None:
    await _store(_key())
    got = await idem.check(_key(), idem.hash_body({**BODY, "value": "y"}))
    assert got.hit is None and got.conflict is True


# ------------------------------------------------------------------ lifetime


async def test_an_expired_row_is_a_miss_even_with_a_conflicting_body(table: _Table) -> None:
    await _store(_key())
    table.rows[_key()]["expires_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    assert await idem.check(_key(), idem.hash_body(BODY)) == idem.CacheResult(None, False)
    assert await idem.check(_key(), idem.hash_body({"other": 1})) == idem.CacheResult(None, False)


async def test_a_stored_row_lives_for_the_ttl(table: _Table) -> None:
    before = datetime.now(UTC).replace(tzinfo=None)
    await _store(_key())
    row = table.rows[_key()]
    assert row["expires_at"] - row["created_at"] == idem.TTL
    assert before <= row["created_at"] <= datetime.now(UTC).replace(tzinfo=None)


async def test_an_unreadable_expiry_does_not_expire_the_row(table: _Table) -> None:
    await _store(_key())
    table.rows[_key()]["expires_at"] = None
    assert (await idem.check(_key(), idem.hash_body(BODY))).hit is not None


async def test_a_miss_on_an_unknown_key(table: _Table) -> None:
    assert await idem.check(_key(), idem.hash_body(BODY)) == idem.CacheResult(None, False)


# ------------------------------------------------------------------ stored shapes


async def test_bytes_columns_and_empty_bodies_decode(table: _Table) -> None:
    await _store(_key())
    row = table.rows[_key()]
    row["body_hash"] = row["body_hash"].encode("utf-8")
    row["response_body"] = ""
    row["response_headers"] = None
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.body is None and got.hit.headers == {}


async def test_non_dict_answers_round_trip(table: _Table) -> None:
    await _store(_key(), response=[1, "two"])
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.body == [1, "two"]


# ------------------------------------------------------------------ fail closed


async def test_a_failed_read_refuses_the_call_as_retryable(
    table: _Table, caplog: pytest.LogCaptureFixture
) -> None:
    await _store(_key())
    table.fail_reads = True
    with (
        caplog.at_level(logging.WARNING, logger="server.core.idempotency"),
        pytest.raises(BackendUnavailableError) as refused,
    ):
        await idem.check(_key(), idem.hash_body(BODY))
    assert refused.value.status_code == 503 and refused.value.extra["retryable"] is True
    assert refused.value.extra["retry_after_s"] == 1
    # the error's type, never its text: the message may quote a stored answer
    assert any("ConnectionError" in r.getMessage() for r in caplog.records)
    assert not any("replica down" in r.getMessage() for r in caplog.records)


async def test_a_claim_the_lease_store_cannot_take_refuses_the_call(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import leases, request_tail

    async def _take(*_a: Any, **_k: Any) -> Any:
        raise leases.LeaseUnavailable("lease store down")

    monkeypatch.setattr(request_tail, "active", lambda: True)
    monkeypatch.setattr(leases, "take", _take)
    with pytest.raises(BackendUnavailableError) as refused:
        await idem.check(_key(), idem.hash_body(BODY))
    assert refused.value.code == "BACKEND_UNAVAILABLE" and refused.value.extra["retryable"]
    assert refused.value.extra["reason"] == "idempotency_unavailable"


async def test_a_stored_answer_or_a_conflict_needs_no_claim(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hit and another body under the key run no handler: a lease store that cannot
    answer refuses only a miss."""
    from server.core import leases, request_tail

    async def _take(*_a: Any, **_k: Any) -> Any:
        raise leases.LeaseUnavailable("lease store down")

    await _store(_key())
    monkeypatch.setattr(request_tail, "active", lambda: True)
    monkeypatch.setattr(leases, "take", _take)
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.body == {"version": 1}
    other = await idem.check(_key(), idem.hash_body({**BODY, "value": "y"}))
    assert other == idem.CacheResult(hit=None, conflict=True)
    with pytest.raises(BackendUnavailableError):
        await idem.check(_key(k="k2"), idem.hash_body(BODY))


async def test_a_postgres_that_cannot_answer_refuses_the_call_as_the_store_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the key's row lives in Postgres: one that cannot
    answer refuses the keyed call as `check` does, so a client resends it with its key."""
    from contextlib import asynccontextmanager

    from server.core import pg

    @asynccontextmanager
    async def _down() -> Any:
        raise pg.PostgresUnavailableError("could not connect")
        yield

    monkeypatch.setattr(pg, "transaction", _down)
    owner = idem.Scope(key=_key(), org="acme", subject="alice")
    with pytest.raises(BackendUnavailableError) as refused:
        await idem.check_owned(owner, "memory.update", idem.hash_body(BODY))
    assert refused.value.status_code == 503 and refused.value.extra["retryable"] is True
    assert refused.value.extra["reason"] == "idempotency_unavailable"


class _PgKeys:
    """`loom.idempotency` under the Postgres authority, as `check_owned` and the release
    of a claim read and write it: one row a key, with its state and its lease token."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}

    async def fetchrow(self, sql: str, org: str, key: str) -> dict[str, Any] | None:
        assert "FROM loom.idempotency" in sql and "FOR UPDATE" in sql
        return self.rows.get((org, key))

    async def fetchval(self, sql: str, org: str, key: str, *args: Any) -> int | None:
        """The claim of a key that has no row: `running`, under token 1."""
        assert sql.startswith("INSERT INTO loom.idempotency")
        if (org, key) in self.rows:
            return None
        claimed = {"request_digest": args[2], "state": "running", "lease_token": 1}
        self.rows[org, key] = {**claimed, "held": True, "expired": False}
        return 1

    async def execute(self, sql: str, org: str, key: str, token: int) -> str:
        """The release: a row still `running` under `token` is deleted."""
        assert sql.startswith("WITH gone AS (DELETE FROM loom.idempotency")
        row = self.rows.get((org, key))
        if row is not None and (row["state"], row["lease_token"]) == ("running", token):
            del self.rows[org, key]
        return "UPDATE 0"


async def test_a_call_that_stored_no_answer_gives_up_its_claim_under_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a keyed call claims its key's row. One that stores no
    answer, as a call that kept a publication proof does, gives the claim up when its
    tail settles: the same key sent while it runs is in progress, and sent after it is a
    miss that claims the row again, so the handler runs."""
    from contextlib import asynccontextmanager

    from server.core import pg, request_tail
    from tests.unit.cross_replica_fake import in_request

    keys = _PgKeys()

    @asynccontextmanager
    async def _transaction() -> Any:
        yield keys

    async def _unfenced(conn: Any, org: str) -> bool:
        return True

    monkeypatch.setattr(pg, "transaction", _transaction)
    monkeypatch.setattr(pg, "try_claim_lock", _unfenced)
    monkeypatch.setattr(pg, "execute", keys.execute)
    owner = idem.Scope(key=_key(), org="acme", subject="alice")
    digest = idem.hash_body(BODY)
    miss = idem.CacheResult(hit=None, conflict=False)

    with in_request() as tail:
        assert await idem.check_owned(owner, "memory.set", digest) == miss
        assert [row["state"] for row in keys.rows.values()] == ["running"]
        with in_request():
            busy = await idem.check_owned(owner, "memory.set", digest)
        assert busy.conflict and busy.in_progress
        await request_tail.settle(tail)  # the answer starts, and nothing was stored
    assert keys.rows == {}
    with in_request() as tail:
        assert await idem.check_owned(owner, "memory.set", digest) == miss
        await request_tail.settle(tail)
    assert keys.rows == {}
    await asyncio.gather(*idem._releases, return_exceptions=True)  # the renewals, cancelled


async def test_a_failed_write_never_raises_and_stores_nothing(
    table: _Table, caplog: pytest.LogCaptureFixture
) -> None:
    table.fail_writes = True
    before = idem.outcomes().get(("memory.set", "store_failed"), 0)
    with caplog.at_level(logging.ERROR, logger="server.core.idempotency"):
        await _store(_key())
    assert table.rows == {}
    assert any("idempotency.store failed" in r.getMessage() for r in caplog.records)
    assert idem.outcomes()[("memory.set", "store_failed")] == before + 1


# ------------------------------------------------------------------ the body hash


class _In(BaseModel):
    org: str
    namespace: str
    run_id: str = "-"
    tags: list[str] = []


def test_the_body_hash_ignores_key_order_and_treats_none_as_empty() -> None:
    assert idem.hash_body({"a": 1, "b": 2}) == idem.hash_body({"b": 2, "a": 1})
    assert idem.hash_body(None) == idem.hash_body({})
    assert idem.hash_body({"a": 1}) != idem.hash_body({"a": 2})


def test_the_request_hash_is_the_validated_input_with_transport_fields_reset() -> None:
    plain = _In(org="o", namespace="n")
    stamped = _In(org="o", namespace="n", run_id="session-run")
    assert idem.request_hash(plain) != idem.request_hash(stamped)
    assert idem.request_hash(stamped, unset=("run_id",)) == idem.request_hash(plain)
    # a name the model does not have is ignored, not added
    assert idem.request_hash(plain, unset=("nope",)) == idem.request_hash(plain)
    # defaults count: an explicit default hashes as the omitted field
    assert idem.request_hash(_In(org="o", namespace="n", tags=[])) == idem.request_hash(plain)


def test_the_request_hash_of_a_raw_body_is_its_body_hash() -> None:
    assert idem.request_hash({"a": 1}) == idem.hash_body({"a": 1})
    assert idem.request_hash(["x"], unset=("a",)) == idem.hash_body(["x"])


class _WithCredential(BaseModel):
    org: str
    password: str = Field(json_schema_extra=CREDENTIAL)


def test_a_body_with_a_credential_is_hashed_under_the_deployments_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored hash of a body that carries a password gives a reader of the table
    nothing to test a guessed one against: without the deployment's key it is not the
    plain hash, and it still tells two credentials apart."""
    from server.settings import settings

    body = _WithCredential(org="o", password="hunter2")
    keyed = idem.request_hash(body)
    assert keyed != idem.hash_body(body.model_dump(mode="json"))
    assert keyed == idem.request_hash(_WithCredential(org="o", password="hunter2"))
    assert keyed != idem.request_hash(_WithCredential(org="o", password="hunter3"))
    monkeypatch.setattr(settings, "jwt_secret", "another-deployment-secret-" + "0" * 32)
    assert idem.request_hash(body) != keyed


class _HoldsCredential(BaseModel):
    org: str
    logins: list[_WithCredential]


def test_a_body_whose_nested_model_holds_a_credential_is_hashed_under_the_key() -> None:
    body = _HoldsCredential(org="o", logins=[_WithCredential(org="o", password="hunter2")])
    assert idem.request_hash(body) != idem.hash_body(body.model_dump(mode="json"))


def test_every_input_that_carries_a_credential_is_hashed_under_the_key() -> None:
    """Fails when the walk that decides the key and the tests' own walk disagree on
    whether an op's input holds a credential, at any depth."""
    from server.core.credential_fields import carries_credential
    from server.operations.registry import ALL_OPERATIONS
    from tests.unit._credential_fields import input_fields, marked

    for op in ALL_OPERATIONS:
        held = [path for path, info in input_fields(op.input_model) if marked(info)]
        assert carries_credential(op.input_model) == bool(held), (op.name, held)
