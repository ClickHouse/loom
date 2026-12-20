"""The SQL surface under the Postgres authority, on the deployment's ClickHouse and
Postgres: its views, tables and Postgres role, and what `loom doctor` and `loom migrate` say
of them. Skips without LOOM_CH_HOST or under ClickHouse-only."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.cli.sql_access import _login_check
from server.core import pg, pg_code_repos, pg_mirrors, pg_profile, pg_registry
from server.core.ch import get_client
from server.core.ch_names import database
from server.insights.app import sql_access, sql_surface_pg
from server.insights.domain import sql_surface_pg as surface_pg
from server.insights.domain.sql_surface import Scope
from server.insights.store import sql_surface_pg as store
from server.settings import settings
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("SQL access runs as separate ClickHouse users, which chDB lacks"),
    pytest.mark.skipif(
        settings.storage_authority != "postgres", reason="the SQL surface reads Postgres only there"
    ),
]

_MEMORY = ["org", "namespace", "agent", "user_id", "session_id", "memory_key", "memory_type"]
_MEMORY += ["value", "version", "status"]
_MEMORIES = "SELECT namespace, memory_key FROM loom.sql_v1_memories"
# The end of role_problem's `it holds ...`: what the role should hold.
_BEYOND = "beyond USAGE on schema loom and SELECT on the three views"
# The grants a role made on schema loom, its relations and their columns.
_GRANTS_BY = """
SELECT count(*) FROM (
  SELECT nspacl AS acl FROM pg_namespace WHERE nspname = 'loom'
  UNION ALL SELECT c.relacl FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = 'loom'
  UNION ALL SELECT t.attacl FROM pg_attribute t JOIN pg_class c ON c.oid = t.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'loom'
) o, aclexplode(o.acl) a
WHERE a.grantor = (SELECT oid FROM pg_roles WHERE rolname = $1)
"""


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


def _rows(client: Any, sql: str) -> list[tuple[Any, ...]]:
    return sorted(tuple(r) for r in client.query(sql).result_rows)


async def _unsent(org: str, seqs: list[int]) -> None:
    return None


async def test_a_grant_is_read_from_postgres_at_its_commit(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = ch_client_from_env()
    org, user = unique_org("sqlpg"), f"pg_reader_{uuid.uuid4().hex[:8]}"
    raw.insert(
        "loom.memory",
        [[org, ns, "a", "-", "-", f"k-{ns}", "fact", "v", 1, "active"] for ns in ("one", "two")],
        column_names=_MEMORY,
    )
    try:
        granted = await sql_access.grant(
            user, Scope(org, ("one",)), login_check=_login_check, ch=ch
        )
        assert granted.password
        reader = ch_client_from_env(username=user, password=granted.password)
        assert _rows(reader, _MEMORIES) == [("one", "k-one")]
        # The grant is Postgres's row alone.
        held = await pg.fetch_rows(
            "SELECT org, namespace, granted FROM loom.sql_access WHERE user_name = $1", user
        )
        assert held == [{"org": org, "namespace": "one", "granted": True}]
        mirrored = raw.query(
            "SELECT count() FROM loom.sql_access WHERE user_name = {u:String}",
            parameters={"u": user},
        ).result_rows
        assert mirrored == [(0,)]
        # A rescope narrows the views at its commit, on any replica.
        await sql_access.grant(user, Scope(org, ("two",)), login_check=_login_check, ch=ch)
        assert _rows(reader, _MEMORIES) == [("two", "k-two")]
        # So does a namespace the head classifies restricted, before its mirror row lands.
        monkeypatch.setattr(pg_mirrors, "landed", _unsent)
        await pg_registry.write([{"org": org, "namespace": "two", "classification": "restricted"}])
        assert _rows(reader, _MEMORIES) == []
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_a_repository_the_code_registry_restricts_leaves_the_views_at_its_commit(
    ch: Any,
) -> None:
    """The code registry's restricted repositories are read from its Postgres head, as the
    directory's namespaces are: the registry write waits for no mirror row."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlpgrepo"), f"pg_repo_{uuid.uuid4().hex[:8]}"
    raw.insert(
        "loom.memory",
        [[org, ns, "a", "-", "-", f"k-{ns}", "fact", "v", 1, "active"] for ns in ("code", "notes")],
        column_names=_MEMORY,
    )
    try:
        granted = await sql_access.grant(
            user, Scope(org, ("code", "notes")), login_check=_login_check, ch=ch
        )
        reader = ch_client_from_env(username=user, password=granted.password)
        assert _rows(reader, _MEMORIES) == [("code", "k-code"), ("notes", "k-notes")]
        repo = {"org": org, "namespace": "code", "repo": "example/repo"}
        await pg_code_repos.put({**repo, "classification": "restricted"})
        assert _rows(reader, _MEMORIES) == [("notes", "k-notes")]
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_pointing_the_views_again_keeps_them_open(ch: Any) -> None:
    raw = ch_client_from_env()
    org, user = unique_org("sqlpgrot"), f"pg_rotated_{uuid.uuid4().hex[:8]}"
    raw.insert(
        "loom.memory",
        [[org, "one", "a", "-", "-", "k", "fact", "v", 1, "active"]],
        column_names=_MEMORY,
    )
    try:
        granted = await sql_access.grant(
            user, Scope(org, ("one",)), login_check=_login_check, ch=ch
        )
        reader = ch_client_from_env(username=user, password=granted.password)
        # A boot finds them pointed; `loom migrate` gives the role a new password.
        assert await sql_surface_pg.point(ch, rotate=False) == sql_surface_pg.Verdict()
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        found = await store.read_surface(ch)
        assert found.pointed(surface_pg.collection(database()))
        assert _rows(reader, _MEMORIES) == [("one", "k")]
    finally:
        await sql_access.revoke(user, ch=ch)
        raw.close()


async def test_closed_views_answer_no_row_while_the_link_fails(ch: Any) -> None:
    """A closed surface reads no PostgreSQL table, so a granted user's query answers no row
    rather than the failed connection; `loom migrate`'s run opens it again."""
    raw = ch_client_from_env()
    org, user = unique_org("sqlpgclosed"), f"pg_closed_{uuid.uuid4().hex[:8]}"
    raw.insert(
        "loom.memory",
        [[org, "one", "a", "-", "-", "k", "fact", "v", 1, "active"]],
        column_names=_MEMORY,
    )
    name = surface_pg.collection(database())
    try:
        granted = await sql_access.grant(
            user, Scope(org, ("one",)), login_check=_login_check, ch=ch
        )
        reader = ch_client_from_env(username=user, password=granted.password)
        await store.close_views(ch)
        # Every table now logs in with a password the role does not have.
        await store.run(ch, [f"ALTER NAMED COLLECTION `{name}` SET password = 'wrong'"])
        await store.make_tables(
            ch, name, replace=True, split=surface_pg.Split(1, settings.sql_surface_pg_connections)
        )
        assert _rows(reader, _MEMORIES) == []
    finally:
        reopened = await sql_surface_pg.point(ch, rotate=True)
        await sql_access.revoke(user, ch=ch)
        raw.close()
    assert reopened == sql_surface_pg.Verdict()
    assert (await store.read_surface(ch)).pointed(name)


async def test_the_analyst_compute_reads_the_tables_on_a_client_of_its_own(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With LOOM_CH_ANALYST_HOST set, the setup reads the tables on that compute too; here it
    names the same server, so the surface opens as before."""
    other = "127.0.0.1" if settings.ch_host == "localhost" else settings.ch_host
    monkeypatch.setattr(settings, "ch_analyst_host", other)
    raw = ch_client_from_env()
    try:
        started = raw.command("SELECT toString(now64(3))")
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        raw.command("SYSTEM FLUSH LOGS query_log")
        tables = raw.query(
            "SELECT DISTINCT extract(query, 'sql_surface_[a-z]+_pg') FROM system.query_log "
            "WHERE type = 'QueryFinish' AND event_time_microseconds >= toDateTime64({t:String}, 3) "
            "AND position(http_user_agent, ' analyst') > 0",
            parameters={"t": started},
        ).result_rows
    finally:
        raw.close()
    assert sorted(t for (t,) in tables if t) == sorted(surface_pg.TABLES)


async def test_the_tables_record_their_split_and_the_doctor_checks_it(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each table's comment records the replicas `loom migrate` counted and the role's limit.
    A doctor run that counts more replicas than that, or finds the comment changed, fails
    and asks for `loom migrate`, which records the split again."""
    db = database()
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    _, counted = await store.replicas(ch)
    rows = await ch.query_all(
        "SELECT name, comment FROM system.tables "
        "WHERE database = {db:String} AND name IN {names:Array(String)}",
        params={"db": db, "names": list(surface_pg.TABLES)},
    )
    limit = settings.sql_surface_pg_connections
    recorded = surface_pg.split_comment(surface_pg.Split(len(counted), limit))
    assert sorted((r["name"], r["comment"]) for r in rows) == [
        (t, recorded) for t in sorted(surface_pg.TABLES)
    ]

    real = store.replicas

    async def added(client: Any) -> tuple[bool, dict[str, str]]:
        replicated, storage = await real(client)
        return replicated, {**storage, **{f"added-{i}": "keeper" for i in range(5)}}

    monkeypatch.setattr(store, "replicas", added)
    pool = surface_pg.pool_size(limit, len(counted))
    sessions = len(surface_pg.TABLES) * (len(counted) + 5) * pool
    name, grade, text = (await sql_surface_pg.doctor_checks(ch))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert (
        f"split for {len(counted)} replica(s) under the role's limit of {limit}, and the "
        f"{len(counted) + 5} that read them could open {sessions} sessions, past it: "
        "run `loom migrate`"
    ) in text
    monkeypatch.setattr(store, "replicas", real)

    try:
        await store.run(ch, [f"ALTER TABLE {db}.{t} MODIFY COMMENT ''" for t in surface_pg.TABLES])
        name, grade, text = (await sql_surface_pg.doctor_checks(ch))[0]
        assert (name, grade) == ("sql_surface", "FAIL")
        assert "the source tables record no split, or differing ones: run `loom migrate`" in text
    finally:
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    assert (await store.read_surface(ch)).split() == (len(counted), limit)
    name, grade, text = (await sql_surface_pg.doctor_checks(ch))[0]
    assert "source tables" not in text


async def test_the_doctor_reads_the_role_as_postgres_holds_it(ch: Any) -> None:
    """A limit or a grant changed in Postgres since `loom migrate` fails the doctor, which
    reads the role as it is now. Loom owns the role here, so the doctor names `loom migrate`
    for the limit and for a grant in schema loom that the owner made, on a sequence, a
    column or the schema, or the grant option on its USAGE, which it resets, and an admin
    for a membership, which it leaves and the setup refuses."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role = surface_pg.role_name(await pg_profile.deployment_id())
    limit = settings.sql_surface_pg_connections
    reset = [
        (
            f"ALTER ROLE {role} CONNECTION LIMIT {limit + 1}",
            f"its connection limit is {limit + 1}, not LOOM_SQL_SURFACE_PG_CONNECTIONS {limit}",
        ),
        (
            f"GRANT USAGE ON SEQUENCE loom.lease_tokens TO {role}",
            f"it holds loom.lease_tokens USAGE, {_BEYOND}",
        ),
        # The owner's revoke on a table takes back its grants on the table's columns too.
        (
            f"GRANT SELECT (org) ON loom.sql_access TO {role}",
            f"it holds loom.sql_access.org SELECT, {_BEYOND}",
        ),
        (f"GRANT CREATE ON SCHEMA loom TO {role}", f"it holds loom CREATE, {_BEYOND}"),
        (
            f"GRANT USAGE ON SCHEMA loom TO {role} WITH GRANT OPTION",
            f"it holds loom USAGE WITH GRANT OPTION, {_BEYOND}",
        ),
    ]
    try:
        for change, problem in reset:
            async with pg.dedicated() as conn:
                await conn.execute(change)
            name, grade, text = (await sql_surface_pg.doctor_checks(ch))[0]
            assert (name, grade) == ("sql_surface", "FAIL")
            assert f"the Postgres role {role}: {problem}: run `loom migrate`" in text
            assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            await conn.execute(f"GRANT pg_read_all_data TO {role}")
        text = (await sql_surface_pg.doctor_checks(ch))[0][2]
        assert (
            f"the Postgres role {role}: it is a member of pg_read_all_data: an admin fixes it "
            "before the next `loom migrate`"
        ) in text
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"ALTER ROLE {role} CONNECTION LIMIT {limit}")
            await conn.execute(f"REVOKE ALL ON SEQUENCE loom.lease_tokens FROM {role}")
            await conn.execute(f"REVOKE SELECT (org) ON loom.sql_access FROM {role}")
            await conn.execute(f"REVOKE CREATE ON SCHEMA loom FROM {role}")
            await conn.execute(f"REVOKE GRANT OPTION FOR USAGE ON SCHEMA loom FROM {role}")
            await conn.execute(f"REVOKE pg_read_all_data FROM {role}")
    text = (await sql_surface_pg.doctor_checks(ch))[0][2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize(
    ("privilege", "held", "to"),
    [
        ("USAGE ON SCHEMA loom", "loom USAGE WITH GRANT OPTION", "another role"),
        (
            "SELECT ON loom.sql_surface_scope",
            "loom.sql_surface_scope SELECT WITH GRANT OPTION",
            "another role",
        ),
        # A grant the role made to itself is its own, not another grantor's.
        (
            "SELECT ON loom.sql_access",
            "loom.sql_access SELECT, loom.sql_access SELECT WITH GRANT OPTION",
            "itself",
        ),
    ],
)
async def test_migrate_takes_a_grant_the_role_made_through_the_owners_option(
    ch: Any, privilege: str, held: str, to: str
) -> None:
    """A grant the role made through a grant option the owner gave it depends on that
    option, so the setup's revokes cascade to it: the doctor names `loom migrate`, which
    opens the surface and leaves no grant the role made."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role = surface_pg.role_name(await pg_profile.deployment_id())
    created = f"loom_test_grantee_{uuid.uuid4().hex[:12]}"
    grantee = {"another role": created, "itself": role}[to]
    async with pg.dedicated() as conn:
        if grantee == created:
            await conn.execute(f"CREATE ROLE {grantee} NOLOGIN")
        await conn.execute(f"GRANT {privilege} TO {role} WITH GRANT OPTION")
        async with conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {role}")
            await conn.execute(f"GRANT {privilege} TO {grantee}")
    try:
        name, grade, text = (await sql_surface_pg.doctor_checks(ch))[0]
        assert (name, grade) == ("sql_surface", "FAIL")
        assert f"the Postgres role {role}: it holds {held}, {_BEYOND}: run `loom migrate`" in text
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchval(_GRANTS_BY, role) == 0
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE GRANT OPTION FOR {privilege} FROM {role} CASCADE")
            if grantee == created:
                await conn.execute(f"DROP ROLE {grantee}")
    text = (await sql_surface_pg.doctor_checks(ch))[0][2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize("to", ["another role", "PUBLIC", "itself"])
async def test_a_column_grant_the_role_made_is_left_to_an_admin(ch: Any, to: str) -> None:
    """A column grant the role made through the owner's grant option on the table sits in
    the column's ACL, which the setup's cascading revoke of that option does not reach: the
    doctor names an admin, and the setup refuses the role before it alters it. A revoke of
    the option leaves the grant, one the role made to itself too; the step the refusal gives
    the table's owner clears it without acting as the role."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role = surface_pg.role_name(await pg_profile.deployment_id())
    created = f"loom_test_grantee_{uuid.uuid4().hex[:12]}"
    grantee = {"another role": created, "PUBLIC": "PUBLIC", "itself": role}[to]
    scope = f"loom.{surface_pg.SCOPE}"
    option = f"{scope} SELECT WITH GRANT OPTION"
    made = f"{scope}.user_name SELECT to {grantee}"
    problem = (
        f"the Postgres role {role}: it granted {made}; for each grant, the owner of the table "
        "grants the role that privilege on the column WITH GRANT OPTION, then revokes it from "
        "the role with CASCADE"
    )
    grant = f"GRANT SELECT (user_name) ON {scope} TO {grantee}"
    # The refusal's step; Postgres runs a superuser's GRANT and REVOKE as the owner's.
    owners_step = [
        f"GRANT SELECT (user_name) ON {scope} TO {role} WITH GRANT OPTION",
        f"REVOKE SELECT (user_name) ON {scope} FROM {role} CASCADE",
    ]
    async with pg.dedicated() as conn:
        if grantee == created:
            await conn.execute(f"CREATE ROLE {grantee} NOLOGIN")
        await conn.execute(f"GRANT SELECT ON {scope} TO {role} WITH GRANT OPTION")
        async with conn.transaction():
            await conn.execute(f"SET LOCAL ROLE {role}")
            await conn.execute(grant)
    try:
        name, grade, text = (await sql_surface_pg.doctor_checks(ch))[0]
        assert (name, grade) == ("sql_surface", "FAIL")
        assert f"{problem}: an admin fixes it before the next `loom migrate`" in text
        # The doctor is right: the setup's revokes leave the column grant.
        async with pg.dedicated() as conn:
            tx = conn.transaction()
            await tx.start()
            for sql in surface_pg.role_access_sql(role, await store.version_num(conn)):
                await conn.execute(sql)
            assert (await store.role_state(conn, role)).made == (made,)
            await tx.rollback()
        closed = (await sql_surface_pg.point(ch, rotate=True)).closed
        assert closed == f"{problem}: an admin fixes it, then run `loom migrate`"
        async with pg.dedicated() as conn:
            assert option in (await store.role_state(conn, role)).privileges
            await conn.execute(f"REVOKE GRANT OPTION FOR SELECT ON {scope} FROM {role} CASCADE")
            state = await store.role_state(conn, role)
            assert option not in state.privileges and state.made == (made,)
        assert (await sql_surface_pg.point(ch, rotate=True)).closed == closed
        async with pg.dedicated() as conn:
            for sql in owners_step:
                await conn.execute(sql)
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
        async with pg.dedicated() as conn:
            assert await conn.fetchval(_GRANTS_BY, role) == 0
    finally:
        async with pg.dedicated() as conn:
            for sql in owners_step:
                await conn.execute(sql)
            await conn.execute(f"REVOKE GRANT OPTION FOR SELECT ON {scope} FROM {role} CASCADE")
            if grantee == created:
                await conn.execute(f"DROP ROLE {grantee}")
    text = (await sql_surface_pg.doctor_checks(ch))[0][2]
    assert "the Postgres role" not in text


async def test_a_column_option_another_role_gave_is_named_before_the_owners_step(
    ch: Any,
) -> None:
    """The owner's step takes only the owner's grant of the column option, so a column grant
    the role made through the option a second role gave it stays: the refusal names that
    role, whose revoke with CASCADE takes the role's grant too, and the surface opens."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role = surface_pg.role_name(await pg_profile.deployment_id())
    grantor = f"loom_test_grantor_{uuid.uuid4().hex[:12]}"
    scope = f"loom.{surface_pg.SCOPE}"
    column = f"SELECT (user_name) ON {scope}"
    held = f"{scope}.user_name SELECT WITH GRANT OPTION"
    problem = f"the Postgres role {role}: it holds {held} (granted by {grantor}, who revokes it)"
    # The owner's step; Postgres runs a superuser's GRANT and REVOKE as the owner's.
    owners_step = [
        f"GRANT {column} TO {role} WITH GRANT OPTION",
        f"REVOKE {column} FROM {role} CASCADE",
    ]
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE ROLE {grantor} NOLOGIN")
    try:
        async with pg.dedicated() as conn:
            await conn.execute(f"GRANT USAGE ON SCHEMA loom TO {grantor}")
            await conn.execute(f"GRANT {column} TO {grantor} WITH GRANT OPTION")
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {grantor}")
                await conn.execute(f"GRANT {column} TO {role} WITH GRANT OPTION")
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {role}")
                await conn.execute(f"GRANT {column} TO PUBLIC")
            for sql in owners_step:
                await conn.execute(sql)
            made = f"{scope}.user_name SELECT to PUBLIC"
            assert (await store.role_state(conn, role)).made == (made,)
        name, grade, text = (await sql_surface_pg.doctor_checks(ch))[0]
        assert (name, grade) == ("sql_surface", "FAIL")
        assert f"{problem}, {_BEYOND}: an admin fixes it before the next `loom migrate`" in text
        closed = (await sql_surface_pg.point(ch, rotate=True)).closed
        assert closed == f"{problem}, {_BEYOND}: an admin fixes it, then run `loom migrate`"
        async with pg.dedicated() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {grantor}")
                await conn.execute(f"REVOKE {column} FROM {role} CASCADE")
            assert await conn.fetchval(_GRANTS_BY, role) == 0
        assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE {column} FROM {grantor} CASCADE")
            for sql in owners_step:
                await conn.execute(sql)
            await conn.execute(f"REVOKE USAGE ON SCHEMA loom FROM {grantor}")
            await conn.execute(f"DROP ROLE {grantor}")
    text = (await sql_surface_pg.doctor_checks(ch))[0][2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize(
    ("privilege", "option", "held"),
    [
        ("SELECT ON loom.sql_access", "", "loom.sql_access SELECT"),
        ("SELECT (org) ON loom.sql_access", "", "loom.sql_access.org SELECT"),
        ("CREATE ON SCHEMA loom", "", "loom CREATE"),
        # With the grant option the role could grant the view on, to PUBLIC too.
        (
            "SELECT ON loom.sql_surface_scope",
            " WITH GRANT OPTION",
            "loom.sql_surface_scope SELECT WITH GRANT OPTION",
        ),
        ("TEMPORARY ON DATABASE {db}", "", "TEMPORARY on database {db}"),
    ],
)
async def test_a_grant_another_role_made_is_left_to_an_admin(
    ch: Any, privilege: str, option: str, held: str
) -> None:
    """The owner's revoke leaves another grantor's grant, so a privilege on a table, a
    column, schema loom or the database, or the grant option on a view, that a second role
    holding the grant option gave the surface's role survives `loom migrate`, which refuses
    the role and closes the surface: the doctor names an admin, not `loom migrate`, and the
    grantor, whose revoke takes the grant back."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role = surface_pg.role_name(await pg_profile.deployment_id())
    grantor = f"loom_test_grantor_{uuid.uuid4().hex[:12]}"
    async with pg.dedicated() as conn:
        db = await conn.fetchval("SELECT current_database()")
    privilege, held = privilege.format(db=db), held.format(db=db)
    problem = f"it holds {held} (granted by {grantor}, who revokes it), {_BEYOND}"
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE ROLE {grantor} NOLOGIN")
    try:
        async with pg.dedicated() as conn:
            await conn.execute(f"GRANT USAGE ON SCHEMA loom TO {grantor}")
            await conn.execute(f"GRANT {privilege} TO {grantor} WITH GRANT OPTION")
            async with conn.transaction():
                await conn.execute(f"SET LOCAL ROLE {grantor}")
                await conn.execute(f"GRANT {privilege} TO {role}{option}")
        name, grade, text = (await sql_surface_pg.doctor_checks(ch))[0]
        assert (name, grade) == ("sql_surface", "FAIL")
        assert (
            f"the Postgres role {role}: {problem}: an admin fixes it before the next `loom migrate`"
        ) in text
        assert ": run `loom migrate`" not in text
        # The doctor is right: the owner's revokes, as the setup sends them, leave the grant.
        async with pg.dedicated() as conn:
            access = surface_pg.role_access_sql(role, await store.version_num(conn))
            await store.run_pg(conn, access)
            assert held in (await store.role_state(conn, role)).privileges
        # So the setup refuses the role, before it alters it.
        closed = (await sql_surface_pg.point(ch, rotate=True)).closed
        assert closed == (
            f"the Postgres role {role}: {problem}: an admin fixes it, then run `loom migrate`"
        )
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"REVOKE {privilege} FROM {grantor} CASCADE")
            await conn.execute(f"REVOKE USAGE ON SCHEMA loom FROM {grantor}")
            await conn.execute(f"DROP ROLE {grantor}")
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    text = (await sql_surface_pg.doctor_checks(ch))[0][2]
    assert "the Postgres role" not in text


@pytest.mark.parametrize(
    ("make", "held", "undo"),
    [
        (
            "CREATE SCHEMA {schema} AUTHORIZATION {role}",
            "ownership of schema {schema}",
            "DROP SCHEMA {schema}",
        ),
        (
            "GRANT TEMPORARY ON DATABASE {db} TO {role}",
            "TEMPORARY on database {db}",
            "REVOKE TEMPORARY ON DATABASE {db} FROM {role}",
        ),
        (
            "GRANT CONNECT ON DATABASE {db} TO {role} WITH GRANT OPTION",
            "CONNECT WITH GRANT OPTION on database {db}",
            "REVOKE CONNECT ON DATABASE {db} FROM {role}",
        ),
        # CONNECT alone, which an admin grants when PUBLIC lacks it, is the role's to hold.
        (
            "GRANT CONNECT ON DATABASE {db} TO {role}",
            "",
            "REVOKE CONNECT ON DATABASE {db} FROM {role}",
        ),
    ],
)
async def test_what_the_role_owns_or_holds_beyond_schema_loom_is_left_to_an_admin(
    ch: Any, make: str, held: str, undo: str
) -> None:
    """An object the role owns, whose ACL may name no one, is read from Postgres's shared
    dependencies, and a privilege on the database from the database's ACL, which names it:
    `loom migrate` resets neither, so the doctor names an admin and the setup refuses the
    role before it alters it."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role = surface_pg.role_name(await pg_profile.deployment_id())
    async with pg.dedicated() as conn:
        db = await conn.fetchval("SELECT current_database()")
    names = {"role": role, "db": db, "schema": f"loom_test_owned_{uuid.uuid4().hex[:12]}"}
    async with pg.dedicated() as conn:
        await conn.execute(make.format(**names))
    try:
        name, grade, text = (await sql_surface_pg.doctor_checks(ch))[0]
        if held:
            problem = f"the Postgres role {role}: it holds {held.format(**names)}, {_BEYOND}"
            assert (name, grade) == ("sql_surface", "FAIL")
            assert f"{problem}: an admin fixes it before the next `loom migrate`" in text
            closed = (await sql_surface_pg.point(ch, rotate=True)).closed
            assert closed == f"{problem}: an admin fixes it, then run `loom migrate`"
        else:
            assert "the Postgres role" not in text
            assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(undo.format(**names))
        reopened = await sql_surface_pg.point(ch, rotate=True)
    assert reopened == sql_surface_pg.Verdict()
    text = (await sql_surface_pg.doctor_checks(ch))[0][2]
    assert "the Postgres role" not in text


async def _setup_problem_as(conn: Any, as_role: str, name: str) -> tuple[str, str]:
    """`_setup_problem` for the role `name`, with Loom's session set to `as_role`."""
    async with conn.transaction():
        await conn.execute(f"SET LOCAL ROLE {as_role}")
        state = await store.role_state(conn, name)
        version = await store.version_num(conn)
        limit = settings.sql_surface_pg_connections
        return await sql_surface_pg._setup_problem(conn, name, state, limit, version)


async def test_loom_sets_the_role_up_as_postgres_lets_it(ch: Any) -> None:
    """Set to each of two roles in turn, Loom's session finds what Postgres allows: with
    CREATEROLE it may create a role but alter one only with the ADMIN option on it, which
    the grant in the admin's steps gives, and as a superuser it may do both without
    CREATEROLE."""
    assert await sql_surface_pg.point(ch, rotate=True) == sql_surface_pg.Verdict()
    role = surface_pg.role_name(await pg_profile.deployment_id())
    suffix = uuid.uuid4().hex[:12]
    creator, root = f"loom_test_creator_{suffix}", f"loom_test_root_{suffix}"
    missing = f"loom_test_missing_{suffix}"
    async with pg.dedicated() as conn:
        await conn.execute(f"CREATE ROLE {creator} NOLOGIN CREATEROLE")
        await conn.execute(f"CREATE ROLE {root} NOLOGIN SUPERUSER NOCREATEROLE")
    try:
        async with pg.dedicated() as conn:
            assert await _setup_problem_as(conn, creator, missing) == ("", "")
            why, steps = await _setup_problem_as(conn, creator, role)
            assert why == "Loom's Postgres role lacks the ADMIN option on the surface's role"
            grant = surface_pg.admin_option_sql(role, creator)
            assert steps.startswith(f"an admin runs {grant}, then run `loom migrate`; or ")
            assert await _setup_problem_as(conn, root, role) == ("", "")
            assert await _setup_problem_as(conn, root, missing) == ("", "")
            await conn.execute(grant)
            assert await _setup_problem_as(conn, creator, role) == ("", "")
    finally:
        async with pg.dedicated() as conn:
            await conn.execute(f"DROP ROLE {creator}")
            await conn.execute(f"DROP ROLE {root}")
