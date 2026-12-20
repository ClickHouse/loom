"""Every statement that points the SQL surface's source views at Postgres
(`server.insights.app.sql_surface_pg`): ClickHouse's catalog reads, its PostgreSQL-engine
tables and named collection, and the Postgres role's catalog reads and writes."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

from server.core import pg
from server.core.ch_names import database
from server.insights.domain import sql_surface as surface
from server.insights.domain import sql_surface_pg as surface_pg
from server.insights.store import sql_access
from server.settings import settings

_LOCK_KEY = "hashtextextended('loom.sql_surface', 0)"
# The role's privileges on every relation, column and schema of the database and on every
# database, a plain CONNECT on this one aside (`held`), and every other object of the
# cluster it owns or whose ACL names it, from pg_shdepend (`other_objects`), spelled as
# `RoleState.privileges` says; then the grantor of each privilege in `held` that neither the
# object's owner nor the role itself granted, and each grant the role made on a column
# (`RoleState.made`).
_ROLE = """
WITH objects AS (
  SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname) AS object,
         c.relowner AS owner, c.relacl AS acl, false AS col
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  UNION ALL
  SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname) || '.' || quote_ident(t.attname),
         c.relowner, t.attacl, true
  FROM pg_attribute t JOIN pg_class c ON c.oid = t.attrelid
       JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE t.attacl IS NOT NULL AND NOT t.attisdropped
  UNION ALL
  SELECT quote_ident(n.nspname), n.nspowner, n.nspacl, false FROM pg_namespace n
), here AS (
  SELECT oid FROM pg_database WHERE datname = current_database()
), held AS (
  SELECT o.object || ' ' || a.privilege_type
           || CASE WHEN a.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END AS privilege,
         a.grantor, a.grantee, o.owner, o.col
  FROM objects o, aclexplode(o.acl) a
  UNION ALL
  SELECT a.privilege_type || CASE WHEN a.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END
           || ' on database ' || quote_ident(db.datname),
         a.grantor, a.grantee, db.datdba, false
  FROM pg_database db, here d, aclexplode(db.datacl) a
  WHERE a.grantee <> db.datdba
    AND NOT (db.oid = d.oid AND a.privilege_type = 'CONNECT' AND NOT a.is_grantable)
), other_objects AS (
  SELECT s.refobjid AS holder,
    CASE s.deptype WHEN 'o' THEN 'ownership of ' ELSE 'privileges on ' END
      || CASE WHEN s.dbid IN (0, d.oid) THEN pg_describe_object(s.classid, s.objid, s.objsubid)
         ELSE 'an object in database '
           || (SELECT quote_ident(datname) FROM pg_database WHERE oid = s.dbid) END AS privilege
  FROM pg_shdepend s, here d
  WHERE s.refclassid = 'pg_authid'::regclass AND s.deptype IN ('o', 'a')
    AND NOT (s.deptype = 'a' AND (s.classid = 'pg_database'::regclass
             OR s.dbid = d.oid AND s.classid IN ('pg_class'::regclass, 'pg_namespace'::regclass)))
)
SELECT r.rolconnlimit AS conn_limit, coalesce(r.rolconfig, '{}') AS config,
  ARRAY(SELECT h.privilege FROM held h WHERE h.grantee = r.oid
        UNION ALL SELECT o.privilege FROM other_objects o WHERE o.holder = r.oid
        ORDER BY 1) AS privileges,
  ARRAY(SELECT ARRAY[h.privilege, pg_get_userbyid(h.grantor)::text] FROM held h
        WHERE h.grantee = r.oid AND h.grantor NOT IN (h.owner, r.oid)
        ORDER BY 1) AS granted_by_others,
  ARRAY(SELECT h.privilege || ' to '
          || CASE h.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(h.grantee)::text END
        FROM held h WHERE h.grantor = r.oid AND h.col ORDER BY 1) AS made,
  ARRAY(SELECT g.rolname::text FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid
        WHERE m.member = r.oid ORDER BY 1) AS member_of,
  array_remove(ARRAY[
    CASE WHEN r.rolsuper THEN 'SUPERUSER' END, CASE WHEN r.rolcreaterole THEN 'CREATEROLE' END,
    CASE WHEN r.rolcreatedb THEN 'CREATEDB' END,
    CASE WHEN r.rolreplication THEN 'REPLICATION' END,
    CASE WHEN r.rolbypassrls THEN 'BYPASSRLS' END], NULL) AS attributes,
  pg_has_role(current_user, r.oid, 'USAGE WITH ADMIN OPTION') AS admin_option
FROM pg_roles r WHERE r.rolname = $1
"""
_LOOM_ROLE = (
    "SELECT quote_ident(current_user) AS name, rolsuper, rolcreaterole FROM pg_roles "
    "WHERE rolname = current_user"
)


def _db() -> str:
    return sql_access.target_database()


async def read_surface(ch: Any) -> surface_pg.Surface:
    """The source views' bodies and the tables' engines and comments, in one catalog
    read."""
    rows = await ch.query_all(
        "SELECT name, engine_full, as_select, comment FROM system.tables "
        "WHERE database = {db:String} AND name IN {names:Array(String)}",
        params={
            "db": database(),
            "names": [surface_pg.SCOPE, surface_pg.RESTRICTED, *surface_pg.TABLES],
        },
    )
    found = {str(r["name"]): r for r in rows}

    def body(name: str) -> str:
        return str(found[name]["as_select"]) if name in found else ""

    tables = {t: str(found[t]["engine_full"]) for t in surface_pg.TABLES if t in found}
    comments = {t: str(found[t]["comment"]) for t in surface_pg.TABLES if t in found}
    return surface_pg.Surface(body(surface_pg.SCOPE), body(surface_pg.RESTRICTED), tables, comments)


async def replicas(ch: Any) -> tuple[bool, dict[str, str]]:
    """Whether the schema's database is replicated, and each replica's named collection
    storage (system.server_settings) by host: a single server answers for itself."""
    engine = await ch.query_one(
        "SELECT engine FROM system.databases WHERE name = {db:String}", params={"db": database()}
    )
    replicated = bool(settings.ch_replicated_mergetree) or (
        engine is not None and str(engine["engine"]) in ("Replicated", "Shared")
    )
    source = "system.server_settings"
    if replicated:
        source = f"clusterAllReplicas('{settings.ch_cluster}', {source})"
    rows = await ch.query_all(
        f"SELECT hostName() AS host, any(value) AS storage FROM {source} "
        "WHERE name = 'named_collections_storage.type' GROUP BY host ORDER BY host"
    )
    return replicated, {str(r["host"]): str(r["storage"]) for r in rows}


async def run(ch: Any, statements: list[str]) -> None:
    """Statements that may carry the role's password: out of system.query_log and of the
    statement capture file."""
    await sql_access.run(statements, ch=ch)


async def make_tables(ch: Any, name: str, *, replace: bool, split: surface_pg.Split) -> None:
    """The three tables, each recording the replica count and the limit its pool was split
    for."""
    await run(
        ch,
        [
            surface_pg.table_sql(_db(), t, name, replace=replace, split=split)
            for t in surface_pg.TABLES
        ],
    )


async def read_tables(ch: Any, everywhere: bool) -> None:
    """Read each table once, as this process's ClickHouse user, so that each connects,
    checks Postgres's certificate and logs in; with `everywhere`, on every replica."""
    db = _db()
    no_row = f" WHERE user_name = '{surface_pg.NO_USER}'"
    for table in surface_pg.TABLES:
        where = "" if table == surface_pg.LINK_TABLE else no_row
        source = f"{db}.{table}"
        if everywhere:
            source = f"clusterAllReplicas('{settings.ch_cluster}', {source})"
        await ch.query_all(f"SELECT count() AS n FROM {source}{where}")


async def point_views(ch: Any) -> None:
    """The restricted view first: the scope view opens the surface once both read
    Postgres."""
    await run(ch, [surface_pg.restricted_sql(_db()), surface_pg.scope_sql(_db())])


async def close_views(ch: Any) -> None:
    await run(ch, surface_pg.closed_sql(_db()))


def view_counts(client: Any) -> list[tuple[str, int]]:
    """Each sql_v1 view's rows as `client`'s user reads them, in one statement, so the
    client's one timeout bounds the read."""
    db = _db()
    sql = " UNION ALL ".join(
        f"SELECT '{view}' AS view, count() AS n FROM {db}.`{view}`" for view in surface.VIEWS
    )
    return [(str(view), int(n)) for view, n in client.query(sql).result_rows]


async def source_counts(ch: Any, everywhere: bool) -> list[dict[str, Any]]:
    """Each replica's read of the two source views (`loom doctor`): an error names the
    replica that cannot load a table, reach Postgres or log in."""
    db = _db()
    rows: list[dict[str, Any]] = []
    for view in (surface_pg.SCOPE, surface_pg.RESTRICTED):
        source = f"{db}.{view}"
        if everywhere:
            source = f"clusterAllReplicas('{settings.ch_cluster}', {source})"
        rows += await ch.query_all(
            f"SELECT '{view}' AS view, hostName() AS host, count() AS n FROM {source} GROUP BY host"
        )
    return rows


async def link_rows(ch: Any, everywhere: bool) -> list[dict[str, Any]]:
    """The session each replica opens to Postgres, as Postgres reports it."""
    sql = f"SELECT hostName() AS host, * FROM {_db()}.{surface_pg.LINK_TABLE}"
    if everywhere:
        sql = f"SELECT * FROM clusterAllReplicas('{settings.ch_cluster}', view({sql}))"
    rows: list[dict[str, Any]] = await ch.query_all(sql)
    return rows


async def lacking_grants(ch: Any, name: str) -> list[str]:
    """The grants the surface uses that this process's ClickHouse user lacks. Of NAMED
    COLLECTION ADMIN, which `loom ch-setup` grants, the step uses the collection's create,
    alter and use alone."""
    wanted = [
        f"CREATE NAMED COLLECTION, ALTER NAMED COLLECTION, NAMED COLLECTION ON `{name}`",
        "TABLE ENGINE ON PostgreSQL",
        "SELECT ON system.server_settings",
    ]
    out = []
    for grant in wanted:
        # Its one result column has no name, so it is read as text.
        if (await ch.raw_bytes(f"CHECK GRANT {grant}")).strip() != b"1":
            out.append(grant)
    return out


@contextlib.asynccontextmanager
async def locked(*, wait: bool) -> AsyncIterator[Any | None]:
    """A Postgres session holding the surface's advisory lock until the block ends, or with
    `wait` False None when another session holds it."""
    async with pg.migration_session() if wait else pg.dedicated(marked=False) as conn:
        if wait:
            await conn.execute(f"SELECT pg_advisory_lock({_LOCK_KEY})")
        elif not await conn.fetchval(f"SELECT pg_try_advisory_lock({_LOCK_KEY})"):
            yield None
            return
        yield conn


async def loom_role(conn: Any) -> tuple[str, bool, bool]:
    """Loom's own Postgres role: its name as SQL spells it, whether it is a superuser, and
    whether it holds CREATEROLE."""
    row = await conn.fetchrow(_LOOM_ROLE)
    return str(row["name"]), bool(row["rolsuper"]), bool(row["rolcreaterole"])


async def version_num(conn: Any) -> int:
    return int(await conn.fetchval("SELECT current_setting('server_version_num')::int"))


async def role_state(conn: Any, role: str) -> surface_pg.RoleState:
    row = await conn.fetchrow(_ROLE, role)
    if row is None:
        return surface_pg.RoleState(False)
    return surface_pg.RoleState(
        True,
        int(row["conn_limit"]),
        tuple(row["config"]),
        tuple(row["privileges"]),
        tuple(row["member_of"]),
        tuple(row["attributes"]),
        tuple((str(p), str(g)) for p, g in row["granted_by_others"]),
        tuple(row["made"]),
        bool(row["admin_option"]),
    )


async def run_pg(conn: Any, statements: list[str]) -> None:
    """The role's statements, in one transaction. A password goes as its SCRAM verifier."""
    async with conn.transaction():
        for sql in statements:
            await conn.execute(sql)
