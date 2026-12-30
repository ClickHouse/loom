"""The scope of an org-wide read (`context.resolve_org_scope`) for a member under
ClickHouse-only reads grants twice over: the grant maps the gate decides on (`grant_cache`:
the caller's, `everyone`'s and `public`'s), and the namespaces the caller's spellings hold a
live grant on (`context._granted_namespaces`), with the spellings the account registry ties
to the caller (`aliases.aliases_of`). `loom.namespace_grants` is sorted by `(org,
namespace, subject)` and `loom.namespaces` by `(org, namespace)`, so each read takes in
every grant row, or every account, of the org, whoever holds it. Inside a request they run
as private work: the request counts the same statements, rows and bytes, and so the same
`ch` part of `Server-Timing`, whether the org holds other principals' grants and accounts
or not, and their statements name the op alone in `log_comment`. A worker pass, which reads
for no caller, counts them. Each statement runs on clickhouse-local over the production
tables, and its rows read are clickhouse-local's own progress."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from server.auth import aliases, context
from server.auth.jwt import AuthInfo
from server.core import ch, diagnostics, grant_cache, request_work
from server.identity.app import namespace_classification
from server.operations.base import Role
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run

# `claim_cap`: the gate reads the real grant rows through the grant cache.
pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.claim_cap,
]

ORG, CALLER = "o", "eve"
# The query tag of the request or the pass, and the op its first word names.
TAG, OP = "tracker.list req-1", "tracker.list"
# The reads of one cold scope: the caller's tied spellings, three grant maps and the
# granted namespaces.
READS = 5
# The tables those reads take in.
_TABLES = ("namespace_grants", "namespaces", "sso_links", "person_aliases")
# The caller's own grants, the same in every world.
_MINE = """INSERT INTO loom.namespace_grants
(org, namespace, subject, role, granted_by, revoked_at, version, status) VALUES
('o', 'mine', 'eve', 'writer', 'op', NULL, 1, 'active'),
('o', 'team', 'eve', 'viewer', 'op', NULL, 1, 'active')"""
# Other principals' grants: on the caller's namespaces and on others it does not read.
_OTHER_GRANTS = (
    "INSERT INTO loom.namespace_grants (org, namespace, subject, role, granted_by, version)"
    " SELECT 'o', ['mine', 'team', 'secret', 'hr'][number % 4 + 1],"
    " concat('member', toString(number)), 'viewer', 'op', 1 FROM numbers(500)"
)
# Other principals' accounts, each with a verified email (no password: a sign-in's).
_OTHER_ACCOUNTS = (
    "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email)"
    " SELECT 'o', concat('home-member', toString(number)), concat('member', toString(number)),"
    " concat('member', toString(number), '@example.com') FROM numbers(300)"
)
# A per-process copy's refresh, which runs apart from every request under a tag of its own.
_COPY_REFRESH = "namespace_classification.refresh"


def _world(path: Path, *rows: str) -> Path:
    run([*(ddl(t) for t in _TABLES), *rows], "SELECT 1", path=path)
    return path


@pytest.fixture(scope="module")
def worlds(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Orgs' stores that differ only in other principals' grants or accounts."""
    return {
        "alone": _world(tmp_path_factory.mktemp("alone"), _MINE),
        "granted": _world(tmp_path_factory.mktemp("granted"), _MINE, _OTHER_GRANTS),
        "registered": _world(tmp_path_factory.mktemp("registered"), _MINE, _OTHER_ACCOUNTS),
    }


class _Measured:
    """A client over a world: each statement's rows read noted on the bound work, as the
    client notes a statement's summary (64 bytes a row), and the `log_comment` each one
    would send, but a copy's refresh. `fail` names a part of the statement whose read
    raises."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.comments: list[str] = []
        self.fail = ""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if self.fail and self.fail in sql:
            raise ConnectionResetError("the read failed")
        rows, read = rows_read(sql, params, path=self.path)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        comment = str(ch.query_settings().get("log_comment", ""))
        if comment != _COPY_REFRESH:
            self.comments.append(comment)
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


@pytest.fixture(autouse=True)
def _member() -> Iterator[None]:
    """A member with a flat token that names no namespace."""
    context.set_current_auth(
        AuthInfo(
            subject=CALLER, org=ORG, namespaces=(), roles=(Role.VIEWER,), is_service_account=False
        )
    )
    yield
    context.set_current_auth(None)


def _cold() -> None:
    """No grant map, org value or tied spelling of the org is cached."""
    grant_cache.clear()
    aliases.invalidate_org(ORG)


async def _scoped(
    monkeypatch: pytest.MonkeyPatch, path: Path, *, request: bool = True
) -> tuple[Any, tuple[int, ...], str, list[str]]:
    """The scope's names and the names it hides, the counted work, the `Server-Timing` and
    the `log_comment` of each statement of one cold scope in its own HTTP request under
    `TAG`, or with `request` False in a worker pass's own work."""
    _cold()
    client = _Measured(path)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}) if request else nullcontext(),
        request_work.bind(bag),
        ch.query_tag(TAG),
    ):
        scope = await context.resolve_org_scope(ORG)
        timing = server_timing_header(5, narrowed=False)
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
    return (scope.names, scope.hidden), work, timing, client.comments


@pytest.mark.parametrize("other", ["granted", "registered"])
async def test_other_principals_rows_count_no_work_on_the_request(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    """Fails when a read of the caller's scope counts on the request: the tied spellings'
    read, a grant map's or the granted namespaces' read, each of which reads every account
    or every grant row of the org, would tell the caller through its statements' rows and
    bytes, and the `ch` part of `Server-Timing`, how many grants or accounts other
    principals hold."""
    alone = await _scoped(monkeypatch, worlds["alone"])
    crowded = await _scoped(monkeypatch, worlds[other])
    assert alone[0] == crowded[0] == (("mine", "team"), ())
    assert crowded[1:3] == alone[1:3]
    # Every read ran, each as private work that names the op alone.
    assert crowded[3] == alone[3] == [OP] * READS


async def test_a_worker_pass_counts_the_reads(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside a request the reads are for no caller, so the pass counts them where it
    counts its work, the org's every grant row included, under its own tag."""
    alone = await _scoped(monkeypatch, worlds["alone"], request=False)
    crowded = await _scoped(monkeypatch, worlds["granted"], request=False)
    assert crowded[0] == (("mine", "team"), ())
    assert (alone[1][0], crowded[1][0]) == (READS, READS)
    # Three grant maps and the granted namespaces read each of the 500 grants.
    assert crowded[1][1] - alone[1][1] == 4 * 500
    assert crowded[3] == [TAG] * READS


async def test_an_org_admins_scope_counts_no_grant_read_of_a_restricted_namespace(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check of a restricted namespace that an org admin's scope leaves out
    counts on the request: the gate decides it on grant maps, each of which reads every
    grant row of the org."""

    async def restricted(org: str) -> frozenset[str]:
        return frozenset({"hr"}) if org == ORG else frozenset()

    monkeypatch.setattr(namespace_classification, "restricted_set", restricted)
    context.set_current_auth(
        AuthInfo(
            subject=CALLER,
            org=ORG,
            namespaces=(),
            roles=(Role.ORG_ADMIN,),
            is_service_account=False,
        )
    )
    alone = await _scoped(monkeypatch, worlds["alone"])
    crowded = await _scoped(monkeypatch, worlds["granted"])
    assert alone[0] == crowded[0] == (None, ("hr",))
    assert crowded[1:3] == alone[1:3]
    assert crowded[3] and set(crowded[3]) == {OP}


@pytest.mark.parametrize("table", ["loom.namespace_grants FINAL)", "ALL RIGHT JOIN"])
async def test_an_unread_grant_list_still_refuses(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    """Private work keeps a failed grant read the request's: the scope refuses, as it
    does outside private work, and nothing is counted for it."""
    _cold()
    client = _Measured(worlds["granted"])
    client.fail = table
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        with pytest.raises(Exception, match="read failed|grants could not be read"):
            await context.resolve_org_scope(ORG)
        assert not diagnostics.codes_only()
    assert (bag.ch_statements, bag.ch_read_rows) == (0, 0)


async def _filled(kind: str) -> None:
    """One cold read of the grant cache of `kind`: a grant map, an org value, a member's
    groups, or a grant map in a `stored_reads` block."""

    async def value(*_: str) -> int:
        await _noted_read()
        return 1

    if kind == "grant map":
        await grant_cache.grant_map(ORG, CALLER)
    elif kind == "org value":
        await grant_cache.org_value(grant_cache.COLLECTIONS, ORG, value)
    elif kind == "member value":
        await grant_cache.member_value(ORG, CALLER, value)
    else:
        with grant_cache.stored_reads():
            await grant_cache.grant_map(ORG, CALLER)


async def _noted_read() -> None:
    """A read as the store's clients note one: a ClickHouse statement of 500 rows and a
    pooled Postgres one, whichever authority holds the rows."""
    request_work.note_ch_summary({"read_rows": 500, "read_bytes": 32_000, "elapsed_ns": 1})
    request_work.note_pg_statement(1.0)


@pytest.mark.parametrize("request_bound", [True, False], ids=["request", "pass"])
@pytest.mark.parametrize("kind", ["grant map", "org value", "member value", "stored read"])
async def test_every_grant_cache_read_is_private_work_in_a_request(
    monkeypatch: pytest.MonkeyPatch, kind: str, request_bound: bool
) -> None:
    """Fails when a read of the grant cache counts on the request that misses: whether a
    request reads at all depends on other principals' changes since the last read, and
    what a grant map or an org value reads on the rows of the whole org. A pass counts
    the read where it counts its work."""

    async def read(org: str, subject: str) -> grant_cache.GrantMap:
        await _noted_read()
        return grant_cache.GrantMap(ranks={"mine": 2})

    monkeypatch.setattr(grant_cache, "_read", read)
    grant_cache.clear()
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}) if request_bound else nullcontext(),
        request_work.bind(bag),
        ch.query_tag(TAG),
    ):
        await _filled(kind)
    counted = (bag.ch_statements, bag.ch_read_rows, bag.pg_statements)
    assert counted == ((0, 0, 0) if request_bound else (1, 500, 1))
