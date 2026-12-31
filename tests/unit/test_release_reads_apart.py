"""The reads a namespace's release (`person.remove`, `/v1/admin/claim_release`) makes of
tables whose sort key does not lead with the org count in no part of the request. Under
ClickHouse-only `loom.revoked_tokens` sorts by `jti` and `loom.machine_identities` by
`name`, so a read of one subject's revocation, or of one bot, takes in the rest of its
granule, other orgs' rows, and the read of the bots that name a namespace takes in every
org's bots. So ending a bot's tokens (`account_admin.end_tokens`), reading a subject's
revocations (`revocation.cutoffs`) or whether it is revoked for good
(`revocation.revoked_outright`) and dropping the namespace from its bots
(`machines.forget_namespace`) read apart (`ch.uncounted_in_request`) and count their
writes alone. `loom.namespaces` and `loom.namespace_grants` are partitioned by org, so the
identity index's read of the org's accounts (`identity_index.named`) and a grant revoke's
read of the org's grants under an email prune to the caller's org; they take in every
account, or grant, of it, which a namespace admin's revoke cannot read, so they read apart
too. The request counts the same statements, rows and bytes, the same `ch` part of
`Server-Timing` and the same figures on its ledger row whether the stores hold those other
rows or not, and answers the same. Each statement runs on clickhouse-local over the
production tables, and its rows read are clickhouse-local's own progress."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, cast

import pytest

from server.auth import grant_claims, identity_index, machines, revocation
from server.core import ch, leases, pg, pg_registry, request_work
from server.identity.app import account_admin, grants
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.claims_fake import MemoryClaims
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run

ORG = "o"
TAG, OP = "person.remove req-1", "person.remove"
_TABLES = ("revoked_tokens", "oauth_state", "machine_identities", "namespaces", "namespace_grants")


def _bot(name: str, org: str, namespaces: str, *, active: int = 1) -> str:
    """A bot row of `org` granted writer on each of `namespaces` (an array literal)."""
    return (
        "INSERT INTO loom.machine_identities"
        " (name, org, ns_roles, active, updated_by, updated_at, version)"
        f" SELECT {name}, {org}, arrayMap(n -> (n, 'writer'), {namespaces}), {active},"
        " 'admin:ops', now64(3), 1"
    )


# The org's own rows, the same in every world: a revocation of one of its people, its bots
# on the released namespace (one disabled) and beside it, its accounts and its grants.
_OWN = (
    "INSERT INTO loom.revoked_tokens"
    " (jti, expires_at, reason, revoked_by, version, issued_before) VALUES"
    " ('\\0cutoff:\\0in_org:o/pat', now64(3) + toIntervalDay(30), 'left', 'admin', 1,"
    " '2026-01-01 00:00:00'),"
    " ('sa:retired', now64(3) + toIntervalDay(30), 'retired', 'admin', 1, NULL)",
    _bot("'ci'", "'o'", "['home-lee', 'mine']"),
    _bot("'ci-old'", "'o'", "['home-lee']", active=0),
    _bot("'triage'", "'o'", "['mine']"),
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)"
    " VALUES ('o', 'home-pat', 'pat', 'pat@example.com')",
    "INSERT INTO loom.namespace_grants"
    " (org, namespace, subject, role, granted_at, granted_by, revoked_at, version, status)"
    " VALUES ('o', 'mine', 'pat', 'admin', '2026-01-01 00:00:01', 'op', NULL, 1, 'active')",
)
# Other orgs' revocations (bots' outright ones beside the org's own, cutoffs, revoked tokens)
# and bots, some on a namespace of the same name, and the org's
# other accounts and other namespaces' grants, merged, as a store's parts come to be.
_OTHERS = (
    "INSERT INTO loom.revoked_tokens (jti, expires_at, reason, revoked_by, version)"
    " SELECT concat(['\\0cutoff:sa:bot', 'tok-', '\\0cutoff:\\0in_org:p/user', 'sa:bot']"
    "[number % 4 + 1],"
    " toString(number)), now64(3) + toIntervalDay(30), 'r', 'admin', 1 FROM numbers(3000)",
    _bot("concat('bot', toString(number))", "concat('p', toString(number % 50))", "['home-lee']")
    + " FROM numbers(300)",
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)"
    " SELECT 'o', concat('home-m', toString(number)), concat('m', toString(number)),"
    " concat('m', toString(number), '@example.com') FROM numbers(300)",
    "INSERT INTO loom.namespace_grants"
    " (org, namespace, subject, role, granted_at, granted_by, revoked_at, version, status)"
    " SELECT 'o', concat('ns', toString(number)), concat('m', toString(number)), 'viewer',"
    " '2026-01-01 00:00:01', 'op', NULL, 1, 'active' FROM numbers(300)",
    *(f"OPTIMIZE TABLE loom.{t} FINAL" for t in _TABLES),
)


@pytest.fixture(scope="module")
def worlds(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Two stores that differ only in other orgs' revocations and bots, and in the org's
    other accounts and other namespaces' grants. The cases run real SQL, so they skip
    without the `clickhouse` binary."""
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    made = {"alone": _OWN, "crowded": (*_OWN, *_OTHERS)}
    out = {}
    for name, rows in made.items():
        path = tmp_path_factory.mktemp(name)
        run([*(ddl(t) for t in _TABLES), *rows], "SELECT 1", path=path)
        out[name] = path
    return out


class _Measured:
    """A client over a world: each statement's rows read noted on the bound work, as the
    client notes a statement's summary (64 bytes a row), and the `log_comment` it would
    send. An insert is noted as a statement that reads nothing and kept here: every case
    shares the world. A revocation's cutoff comes back typed as the driver types it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.comments: list[str] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], *_: Any, **__: Any) -> None:
        request_work.note_ch_summary({"read_rows": 0, "read_bytes": 0, "elapsed_ns": 1_000_000})
        self.comments.append(str(ch.query_settings().get("log_comment", "")))
        self.inserted.append((table, rows))

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows, read = rows_read(sql, params, path=self.path)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        self.comments.append(str(ch.query_settings().get("log_comment", "")))
        for r in rows:
            if isinstance(r.get("issued_before"), str):
                r["issued_before"] = datetime.fromisoformat(r["issued_before"]).replace(tzinfo=UTC)
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


class _Counted(NamedTuple):
    """What one call answered and left on the request it ran in."""

    answer: Any
    # The counted statements, rows read and bytes read.
    work: tuple[int, int, int]
    timing: str  # the `Server-Timing` the request would send
    ledger: dict[str, str]  # the request's figures on its ledger row
    comments: list[str]  # each statement's `log_comment`


@asynccontextmanager
async def _held(name: str, **_: Any) -> AsyncIterator[bool]:
    """A subject's revocation claim, held at once."""
    yield True


@pytest.fixture(autouse=True)
def _claims(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """The claims in process memory, a cell with its router whose posts are noted, and no
    process copy of a revocation outliving a case (`remember_row` applies a written row to
    the token check's copy, which no case reads)."""
    posts: list[tuple[str, dict[str, Any]]] = []

    async def post(what: str, path: str, body: dict[str, Any], org: str) -> None:
        posts.append((path, body))

    monkeypatch.setattr(grant_claims, "take", MemoryClaims().take)
    monkeypatch.setattr(leases, "holding", _held)
    monkeypatch.setattr(revocation, "remember_row", lambda row: None)
    monkeypatch.setattr(identity_index, "on", lambda: True)
    monkeypatch.setattr(identity_index, "_best_effort", post)
    return posts


async def _counted(
    monkeypatch: pytest.MonkeyPatch, path: Path, call: Callable[[], Awaitable[Any]]
) -> _Counted:
    """One `call` in its own HTTP request under `TAG`."""
    client = _Measured(path)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(machines, "get_client", lambda: client)
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        answer = await call()
        timing = server_timing_header(5, narrowed=False)
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
    return _Counted(answer, work, timing, request_work_columns(bag), client.comments)


async def _apart(
    monkeypatch: pytest.MonkeyPatch, worlds: dict[str, Path], call: Callable[[], Awaitable[Any]]
) -> tuple[_Counted, _Counted]:
    """`call` in both worlds; fails when the request's figures or the answer differ."""
    alone = await _counted(monkeypatch, worlds["alone"], call)
    crowded = await _counted(monkeypatch, worlds["crowded"], call)
    assert crowded.answer == alone.answer
    assert (crowded.work, crowded.timing, crowded.ledger) == (
        alone.work,
        alone.timing,
        alone.ledger,
    )
    return alone, crowded


def _written(table: str) -> list[dict[str, Any]]:
    client = cast(_Measured, ch.get_client())
    return [r for t, rows in client.inserted if t == table for r in rows]


async def _bot_tokens_ended() -> Any:
    """A release ending the tokens of a bot on the namespace: its cutoff is written."""
    await account_admin.end_tokens(machines.subject("ci"), by="admin:ops", reason="released")
    return [(r["jti"], r["reason"], r["revoked_by"]) for r in _written("loom.revoked_tokens")]


async def _bots_forgotten() -> Any:
    """A release dropping the namespace from the org's bots on it, a disabled one too."""
    changed = await machines.forget_namespace(ORG, "home-lee", ch=ch.get_client())
    saved = {r["name"]: (r["ns_roles"], r["active"]) for r in _written(machines.TABLE)}
    return sorted(changed), saved


@pytest.mark.parametrize(
    ("call", "answer", "writes"),
    [
        (_bot_tokens_ended, [(revocation.CUTOFF_PREFIX + "sa:ci", "released", "admin:ops")], 1),
        (
            _bots_forgotten,
            (["ci", "ci-old"], {"ci": ([("mine", "writer")], 1), "ci-old": ([], 0)}),
            2,
        ),
    ],
    ids=["bot tokens ended", "bots forgotten"],
)
async def test_a_release_counts_its_writes_alone(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[], Awaitable[Any]],
    answer: Any,
    writes: int,
) -> None:
    """Fails when a release counts a read of the revocations or the bots: a subject's
    revocation and its newest version, read by `jti`, take in the rest of the granule, as
    does a bot's row and its newest version, read by name; the bots naming the namespace
    are read from every org's. Only the writes count, the same in both worlds, under the
    request's tag; the reads carry the op alone."""
    alone, crowded = await _apart(monkeypatch, worlds, call)
    assert crowded.answer == answer
    assert crowded.work == (writes, 0, 0)
    assert crowded.comments.count(TAG) == writes
    assert set(crowded.comments) == {TAG, OP}


async def _cutoffs_read() -> Any:
    """A revocation's finish reading the subject's revocations in the org."""
    return await revocation.cutoffs(["pat"], org=ORG)


async def _bot_revoked() -> Any:
    """A bot's save, or its own cell admin request, asking whether the bot is revoked for
    good, from the store."""
    return await revocation.revoked_outright(machines.subject("retired"))


async def _account_gone() -> Any:
    """A release that took an address off the org's last account naming it: the router's
    row goes."""
    await identity_index.account_gone("lee@example.com", ORG)


async def _invitation_gone() -> Any:
    """A namespace admin's revoke of a grant stored under an email no account or grant of
    the org holds: the router's row goes."""
    await grants._invitation_gone(ORG, "inv@example.com")


@pytest.mark.parametrize(
    ("call", "answer"),
    [
        # pat's cutoff in the org, at its time in unix seconds
        (_cutoffs_read, {"pat": int(datetime(2026, 1, 1, tzinfo=UTC).timestamp())}),
        (_bot_revoked, True),
        (_account_gone, None),
        (_invitation_gone, None),
    ],
    ids=["revocations read", "bot revoked", "account gone", "invitation gone"],
)
async def test_a_read_past_the_callers_rows_counts_no_work_on_the_request(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    _claims: list[tuple[str, dict[str, Any]]],
    call: Callable[[], Awaitable[Any]],
    answer: Any,
) -> None:
    """Fails when the read counts on the request: a subject's revocations, and whether it
    is revoked for good, read by `jti`, take in the rest of their granules, other orgs'
    revocations; the accounts that name an
    address, and the grants stored under one, are every account and every grant of the
    org."""
    alone, crowded = await _apart(monkeypatch, worlds, call)
    assert crowded.answer == answer
    assert crowded.work == (0, 0, 0)
    assert crowded.comments and set(crowded.comments) == {OP}


async def test_a_router_post_follows_the_read(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    _claims: list[tuple[str, dict[str, Any]]],
) -> None:
    """The reads still decide: an address an account of the org names keeps its row, and
    one none names, nor any grant, loses it."""
    await _counted(monkeypatch, worlds["crowded"], _account_gone)
    await _counted(monkeypatch, worlds["crowded"], _invitation_gone)
    await _counted(
        monkeypatch,
        worlds["crowded"],
        lambda: identity_index.account_gone("m7@example.com", ORG),
    )
    assert [(path, body["email"]) for path, body in _claims] == [
        ("remove", "lee@example.com"),
        ("remove", "inv@example.com"),
    ]


async def test_under_postgres_the_index_read_of_the_accounts_counts_no_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the accounts' read is pruned to the org and takes in
    every account of it, so it is private work too."""

    async def select(*_: Any, **__: Any) -> list[dict[str, Any]]:
        request_work.note_pg_statement(1.0)
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_registry, "select", select)
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        assert not await identity_index.named(ORG, "pat@example.com")
    assert (bag.pg_statements, request_work_columns(bag)) == (0, {})
