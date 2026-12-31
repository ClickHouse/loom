"""The scope of an org-wide read (`context.resolve_org_scope`) for a member under
ClickHouse-only reads grants twice over: the grant maps the gate decides on (`grant_cache`:
the caller's, `everyone`'s and `public`'s), and the namespaces the caller's spellings hold a
live grant on (`context._granted_namespaces`), with the spellings the account registry ties
to the caller (`aliases.aliases_of`). `loom.namespace_grants` is sorted by `(org,
namespace, subject)` and `loom.namespaces` by `(org, namespace)`, so each read takes in
every grant row, or every account, of the org, whoever holds it. The gate's read of one
namespace's grants (`authz.read_grant_role`) takes in every principal's grants there, and
the account registry's reads of a subject's accounts and aliases (`aliases._rows`,
`aliases._tie_rows`, `aliases.account_handles`, `alias_rows.admitted`) every account and
alias of the org. Inside a request each runs as private work: the request counts the same
statements, rows and bytes, and so the same `ch` part of `Server-Timing`, whether the org
holds other principals' grants, accounts and aliases or not, and their statements name the
op alone in `log_comment`. A worker pass, which reads for no caller, counts them. Each
statement runs on clickhouse-local over the production tables, and its rows read are
clickhouse-local's own progress. The Postgres authority's registry snapshots
(`registry_snapshots.OrgSnapshots`) are checked with reads that note what a store's client
notes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from server.auth import alias_rows, aliases, authz, context, pg_alias_rows, reach, service_accounts
from server.auth.jwt import AuthInfo
from server.core import ch, diagnostics, grant_cache, pg, registry_snapshots, request_work
from server.identity.api.models import NamespaceJoinInput
from server.identity.app import (
    namespace_classification,
    namespace_kinds,
    namespace_membership,
    reviewers,
)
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
_GRANTS = (
    "INSERT INTO loom.namespace_grants"
    " (org, namespace, subject, role, granted_by, revoked_at, version, status) VALUES"
)
# The caller's own grants, the same in every world, beside one under an address on its
# namespace, at which a grant listing reads the aliases (`aliases.alias_holders`).
_MINE = f"""{_GRANTS}
('o', 'mine', 'eve', 'writer', 'op', NULL, 1, 'active'),
('o', 'mine', 'pat@example.com', 'viewer', 'op', NULL, 1, 'active'),
('o', 'team', 'eve', 'viewer', 'op', NULL, 1, 'active')"""
# The caller's grant on the restricted namespace `hr`, for its own sign-in.
_HR = f"{_GRANTS} ('o', 'hr', 'eve', 'viewer', 'op', NULL, 1, 'active')"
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
# Those principals' verified aliases.
_OTHER_ALIASES = (
    "INSERT INTO loom.person_aliases (org, person, address, origin, state, entered_by, version)"
    " SELECT 'o', concat('member', toString(number)),"
    " concat('member', toString(number), '@mail.example.com'), 'user', 'verified',"
    " concat('member', toString(number)), 1 FROM numbers(300)"
)
# A per-process copy's refresh, which runs apart from every request under a tag of its own.
_COPY_REFRESH = "namespace_classification.refresh"

Failing = Callable[[str, dict[str, Any]], bool]


def _world(path: Path, *rows: str) -> Path:
    run([*(ddl(t) for t in _TABLES), *rows], "SELECT 1", path=path)
    return path


@pytest.fixture(scope="module")
def worlds(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Orgs' stores that differ only in other principals' grants or accounts."""
    made = {
        "alone": (_MINE,),
        "granted": (_MINE, _OTHER_GRANTS),
        "registered": (_MINE, _OTHER_ACCOUNTS, _OTHER_ALIASES),
        "alone, hr": (_MINE, _HR),
        "granted, hr": (_MINE, _HR, _OTHER_GRANTS),
    }
    return {
        name: _world(tmp_path_factory.mktemp(name.replace(", ", "-")), *rows)
        for name, rows in made.items()
    }


class _Measured:
    """A client over a world: each statement's rows read noted on the bound work, as the
    client notes a statement's summary (64 bytes a row), and the `log_comment` each one
    would send, but a copy's refresh. A statement `fail` matches raises."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.comments: list[str] = []
        self.statements: list[str] = []
        self.fail: Failing = lambda sql, params: False

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if self.fail(sql, params or {}):
            raise ConnectionResetError("the read failed")
        rows, read = rows_read(sql, params, path=self.path)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 64 * read, "elapsed_ns": 1_000_000}
        )
        comment = str(ch.query_settings().get("log_comment", ""))
        if comment != _COPY_REFRESH:
            self.comments.append(comment)
            self.statements.append(sql)
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


def _as(*, roles: tuple[Role, ...] = (Role.VIEWER,), session_id: str = "") -> AuthInfo:
    """The caller's flat token that names no namespace; with `session_id`, its own sign-in
    in one of Loom's own clients, which keeps an org admin's reach."""
    auth = AuthInfo(
        subject=CALLER,
        org=ORG,
        namespaces=(),
        roles=roles,
        is_service_account=False,
        session_id=session_id,
        first_party=bool(session_id),
    )
    context.set_current_auth(auth)
    return auth


@pytest.fixture(autouse=True)
def _member() -> Iterator[None]:
    """A member with a flat token that names no namespace."""
    _as()
    yield
    context.set_current_auth(None)


def _cold() -> None:
    """No grant map, org value, tied spelling or namespace kind of the org is cached."""
    grant_cache.clear()
    aliases.invalidate_org(ORG)
    namespace_kinds.reset_cache()


class _Counted(NamedTuple):
    """What one cold read answered and left on the work it ran in."""

    answer: Any
    # The counted statements, rows read and bytes read.
    work: tuple[int, int, int]
    timing: str  # the `Server-Timing` a request would send
    comments: list[str]  # each statement's `log_comment`
    statements: list[str]  # each statement's text


async def _counted(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    read: Callable[[], Awaitable[Any]],
    *,
    request: bool = True,
) -> _Counted:
    """One cold `read` in its own HTTP request under `TAG`, or with `request` False in a
    worker pass's own work."""
    _cold()
    client = _Measured(path)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}) if request else nullcontext(),
        request_work.bind(bag),
        ch.query_tag(TAG),
    ):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
    return _Counted(answer, work, timing, client.comments, client.statements)


async def _scope() -> tuple[Any, ...]:
    """The current caller's org scope: the names it lists and those it hides."""
    scope = await context.resolve_org_scope(ORG)
    return scope.names, scope.hidden


@pytest.mark.parametrize("other", ["granted", "registered"])
async def test_other_principals_rows_count_no_work_on_the_request(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    """Fails when a read of the caller's scope counts on the request: the tied spellings'
    read, a grant map's or the granted namespaces' read, each of which reads every account
    or every grant row of the org, would tell the caller through its statements' rows and
    bytes, and the `ch` part of `Server-Timing`, how many grants or accounts other
    principals hold."""
    alone = await _counted(monkeypatch, worlds["alone"], _scope)
    crowded = await _counted(monkeypatch, worlds[other], _scope)
    assert alone.answer == crowded.answer == (("mine", "team"), ())
    assert (crowded.work, crowded.timing) == (alone.work, alone.timing)
    # Every read ran, each as private work that names the op alone.
    assert crowded.comments == alone.comments == [OP] * READS


async def test_a_worker_pass_counts_the_reads(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside a request the reads are for no caller, so the pass counts them where it
    counts its work, the org's every grant row included, under its own tag."""
    alone = await _counted(monkeypatch, worlds["alone"], _scope, request=False)
    crowded = await _counted(monkeypatch, worlds["granted"], _scope, request=False)
    assert crowded.answer == (("mine", "team"), ())
    assert (alone.work[0], crowded.work[0]) == (READS, READS)
    # Three grant maps and the granted namespaces read each of the 500 grants.
    assert crowded.work[1] - alone.work[1] == 4 * 500
    assert crowded.comments == [TAG] * READS


@pytest.fixture
def hr_restricted(monkeypatch: pytest.MonkeyPatch) -> None:
    """`hr` is the org's one restricted namespace."""

    async def restricted(org: str) -> frozenset[str]:
        return frozenset({"hr"}) if org == ORG else frozenset()

    monkeypatch.setattr(namespace_classification, "restricted_set", restricted)


@pytest.mark.usefixtures("hr_restricted")
async def test_an_org_admins_scope_that_hides_a_restricted_namespace_counts_no_grant_map(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the grant maps an org admin's restricted verdicts decide on count on the
    request: each reads every grant row of the org. The admin's token holds no grant on
    `hr`, which its scope hides."""
    _as(roles=(Role.ORG_ADMIN,))
    alone = await _counted(monkeypatch, worlds["alone"], _scope)
    crowded = await _counted(monkeypatch, worlds["granted"], _scope)
    assert alone.answer == crowded.answer == (None, ("hr",))
    assert (crowded.work, crowded.timing) == (alone.work, alone.timing)
    assert crowded.comments and set(crowded.comments) == {OP}


@pytest.mark.usefixtures("hr_restricted")
async def test_an_org_admins_own_sign_in_reads_no_restricted_namespaces_grant_rows(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org admin's own sign-in, which holds a grant on the restricted `hr`,
    has its restricted verdict read `hr`'s grant rows on the request
    (`authz.read_grant_role`), every principal's there: the scope's verdicts take the
    caller's grant map, read once (`authz.held_grants`), and read no namespace's rows."""
    _as(roles=(Role.ORG_ADMIN,), session_id="s1")
    alone = await _counted(monkeypatch, worlds["alone, hr"], _scope)
    crowded = await _counted(monkeypatch, worlds["granted, hr"], _scope)
    assert alone.answer == crowded.answer == (None, ())
    assert (crowded.work, crowded.timing) == (alone.work, alone.timing)
    assert crowded.comments and set(crowded.comments) == {OP}
    # No statement reads one namespace's grant rows.
    assert not [sql for sql in crowded.statements if "namespace = {ns:String}" in sql]


# Each path to the gate's read of one namespace's grants (`authz.read_grant_role`): the
# subject's own grant, a delegated token's creator's, and the gate for a flat token that
# holds no grant on the namespace and whose claim does not name it.
async def _own_grant() -> Any:
    return await authz.grant_role_for(ORG, "hr", CALLER)


async def _creator_grant() -> Any:
    return await authz.creator_grant(ORG, "hr", CALLER)


async def _gate_on_unnamed() -> Any:
    try:
        await authz.check_authorized(context.current_auth(), Role.VIEWER, ORG, "secret")
    except PermissionError:
        return "refused"
    return "admitted"


@pytest.mark.parametrize(
    ("read", "answer"),
    [(_own_grant, None), (_creator_grant, None), (_gate_on_unnamed, "refused")],
    ids=["own grant", "creator grant", "gate on an unnamed namespace"],
)
async def test_a_namespaces_grant_read_counts_no_work_on_the_request(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[], Awaitable[Any]],
    answer: Any,
) -> None:
    """Fails when the gate's read of one namespace's grants counts on the request: it reads
    every principal's grants there, and the rest of the granules they lie in."""
    alone = await _counted(monkeypatch, worlds["alone"], read)
    crowded = await _counted(monkeypatch, worlds["granted"], read)
    assert alone.answer == crowded.answer == answer
    assert (crowded.work, crowded.timing) == (alone.work, alone.timing)
    assert crowded.comments and set(crowded.comments) == {OP}


# Paths to a read of the account registry: a reviewer's own aliases
# (`reviewers.personal_subjects`, behind `skill_approvals.reviews_for`), the login handle a
# connected-account check folds an address onto (`reach.login_handle`), the spellings a
# join reads the caller's rows under (`namespace_membership._row_spellings`), an inheriting
# service account's creator's (`namespace_membership._inherited_role`), the alias holders a
# grant listing folds (`grants.list`), the readers of one subject or a list of them
# behind people, decision review, person removal and a person entry's user, and the
# admission of the aliases a read finds (`alias_rows.admitted`).
async def _reviewer_subjects() -> Any:
    return sorted((await reviewers.personal_subjects(ORG, _as())).subjects)


async def _connected_login_handle() -> Any:
    return await reach.login_handle(ORG, "eve@example.com")


async def _join_spellings() -> Any:
    return await namespace_membership._row_spellings(ORG, CALLER)


async def _creator_spellings() -> Any:
    join = NamespaceJoinInput(org=ORG, namespace="mine")
    return await namespace_membership._inherited_role(join, "sa:helper")


async def _listing_alias_holders() -> Any:
    return await aliases.alias_holders(ORG, (), granted_on=["mine"], fresh=False)


async def _one_login_handle() -> Any:
    return await aliases.login_handle(ORG, "eve@example.com")


async def _verified_ties() -> Any:
    return await aliases.verified_ties(ORG, ["eve@example.com"])


async def _verified_handles() -> Any:
    return await aliases.verified_handles(ORG, "eve@example.com")


async def _alias_holder() -> Any:
    return await aliases.alias_holder(ORG, "eve@example.com")


async def _account_handle() -> Any:
    return await aliases.account_handle(ORG, CALLER)


async def _alias_admission() -> Any:
    return await alias_rows.admitted(ORG, [(CALLER, "eve@mail.example.com")], ch.get_client())


@pytest.fixture
def eve_created_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """The service account `sa:helper` inherits the grants of its creator, the caller."""

    async def creator(org: str, sa_subject: str, **_: Any) -> str | None:
        return CALLER if (org, sa_subject) == (ORG, "sa:helper") else None

    monkeypatch.setattr(service_accounts, "read_inheriting_creator", creator)


@pytest.mark.usefixtures("eve_created_helper")
@pytest.mark.parametrize(
    ("read", "answer"),
    [
        (_reviewer_subjects, ["eve"]),
        (_connected_login_handle, "eve@example.com"),
        (_join_spellings, ["eve"]),
        (_creator_spellings, "writer"),
        (_listing_alias_holders, {}),
        (_one_login_handle, "eve@example.com"),
        (_verified_ties, {}),
        (_verified_handles, []),
        (_alias_holder, None),
        (_account_handle, None),
        (_alias_admission, {}),
    ],
    ids=[
        "reviewer's aliases",
        "connected account's login handle",
        "join's spellings",
        "creator's spellings",
        "grant listing's alias holders",
        "login handle",
        "verified ties",
        "verified handles",
        "alias holder",
        "account handle",
        "alias admission",
    ],
)
async def test_an_account_registry_read_counts_no_work_on_the_request(
    worlds: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[], Awaitable[Any]],
    answer: Any,
) -> None:
    """Fails when a read of the account registry counts on the request: under
    ClickHouse-only it reads every account of the org, or every alias."""
    alone = await _counted(monkeypatch, worlds["alone"], read)
    crowded = await _counted(monkeypatch, worlds["registered"], read)
    assert alone.answer == crowded.answer == answer
    assert (crowded.work, crowded.timing) == (alone.work, alone.timing)
    assert crowded.comments and set(crowded.comments) == {OP}


def _granted_namespaces(sql: str, params: dict[str, Any]) -> bool:
    return "loom.namespace_grants FINAL)" in sql


def _everyones_grant_map(sql: str, params: dict[str, Any]) -> bool:
    return "ALL RIGHT JOIN" in sql and params.get("sub") == "everyone"


@pytest.mark.parametrize(
    "fail", [_granted_namespaces, _everyones_grant_map], ids=["granted namespaces", "grant map"]
)
async def test_an_unread_grant_list_still_refuses(
    worlds: dict[str, Path], monkeypatch: pytest.MonkeyPatch, fail: Failing
) -> None:
    """Private work keeps a failed grant read the request's: the scope refuses, as it
    does outside private work, and the reads that ran before it count nothing."""
    _cold()
    client = _Measured(worlds["granted"])
    client.fail = fail
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        with pytest.raises(Exception, match="read failed|grants could not be read"):
            await context.resolve_org_scope(ORG)
        assert not diagnostics.codes_only()
    # The caller's grant map and its tied spellings, at least, ran before the failure.
    assert len(client.comments) >= 2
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


@pytest.mark.parametrize("request_bound", [True, False], ids=["request", "pass"])
@pytest.mark.parametrize("read", ["cold", "pending name"])
async def test_a_registry_snapshot_read_is_private_work_in_a_request(
    monkeypatch: pytest.MonkeyPatch, read: str, request_bound: bool
) -> None:
    """Fails when a read of a registry snapshot (`registry_snapshots.OrgSnapshots`, the
    Postgres authority's copy of an org's kinds and classification) counts on the request
    that makes it: a whole read takes in every namespace of the org, and whether a request
    reads, whole or a pending name, depends on the snapshot's age and on other principals'
    changes. A pass counts the read where it counts its work."""
    monkeypatch.setattr(grant_cache, "_namespace_hooks", [])
    monkeypatch.setattr(grant_cache, "_marks", {})

    async def whole(org: str) -> dict[str, int]:
        await _noted_read()
        return {"mine": 1}

    async def some(org: str, names: list[str]) -> dict[str, int]:
        await _noted_read()
        return dict.fromkeys(names, 2)

    snapshots = registry_snapshots.OrgSnapshots(whole, some, lambda: 600)
    if read == "pending name":
        await snapshots.snapshot(ORG)
        snapshots.heard(ORG, "mine")
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}) if request_bound else nullcontext(),
        request_work.bind(bag),
        ch.query_tag(TAG),
    ):
        snapshot = await snapshots.snapshot(ORG)
    assert snapshot.rows == {"mine": 1 if read == "cold" else 2}
    counted = (bag.ch_statements, bag.ch_read_rows, bag.pg_statements)
    assert counted == ((0, 0, 0) if request_bound else (1, 500, 1))


async def _pg_account_handle() -> Any:
    return await aliases.account_handle(ORG, CALLER)


async def _pg_alias_admission() -> Any:
    return await alias_rows.admitted(ORG, [(CALLER, "eve@mail.example.com")], None)


@pytest.mark.parametrize("request_bound", [True, False], ids=["request", "pass"])
@pytest.mark.parametrize(
    ("read", "answer"),
    [(_pg_account_handle, None), (_pg_alias_admission, {})],
    ids=["account handle", "alias admission"],
)
async def test_an_account_registry_read_under_postgres_is_private_work_in_a_request(
    monkeypatch: pytest.MonkeyPatch,
    read: Callable[[], Awaitable[Any]],
    answer: Any,
    request_bound: bool,
) -> None:
    """Fails when the Postgres arm of an account registry read counts on the request that
    makes it (`aliases._handles_in_postgres`, `pg_alias_rows.accounts`): each sits in a
    private block of its own, apart from the ClickHouse arm's. A pass counts the read where
    it counts its work."""

    async def rows(*_: Any) -> list[dict[str, Any]]:
        await _noted_read()
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(aliases, "_handles_in_postgres", rows)
    monkeypatch.setattr(pg_alias_rows, "accounts", rows)
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}) if request_bound else nullcontext(),
        request_work.bind(bag),
        ch.query_tag(TAG),
    ):
        assert await read() == answer
    counted = (bag.ch_statements, bag.ch_read_rows, bag.pg_statements)
    assert counted == ((0, 0, 0) if request_bound else (1, 500, 1))
