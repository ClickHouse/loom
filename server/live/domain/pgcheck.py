"""The Postgres checklist's statements and what their rows say: one `CheckResult` per item,
its subject naming what failed and its fix the statements the owner runs, each name in
them quoted as a Postgres identifier.

The statements read the catalog as the candidate role, inside one read-only transaction:
`$1` is the login and `$2` the registered `schema.table` names. A privilege the role holds
through `PUBLIC` or another role still names the table or object it reaches.

No I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.live.domain import checks
from server.live.domain.checks import PG_CONNECTION_LIMIT_MAX, CheckCode, CheckResult

# A subject names this many entries, then how many more there are.
_SUBJECT_ENTRIES: Final = 10
# not a setting: the subject's stored bound (`CheckResult.subject`)
_SUBJECT_CHARS: Final = 512
# The rows a statement that lists what fails reads at most.
# not a setting: a protocol bound, alike on every deployment
LISTED_MAX: Final = 50
# The column rows the objects' description reads at most.
# not a setting: the stored description is sized for it (`checks.describe_objects`)
COLUMNS_READ_MAX: Final = 20_000
# A checklist item whose statement failed for a reason its item does not judge.
_UNREAD: Final = "the catalog could not be read"
# The connection limit a fix sets: half the most allowed, so the owner has room.
_FIX_CONNECTION_LIMIT: Final = 16
# Where a statement timeout counts as the role's own: a role, database or both setting.
_ROLE_SOURCES: Final = frozenset({"user", "database", "database user"})
# The attributes that bypass privileges, as `pg_roles` and `ALTER ROLE` name them.
_ATTRIBUTES: Final = (
    ("rolsuper", "SUPERUSER"),
    ("rolbypassrls", "BYPASSRLS"),
    ("rolcreaterole", "CREATEROLE"),
    ("rolcreatedb", "CREATEDB"),
    ("rolreplication", "REPLICATION"),
)
# The predefined roles that read or write server files, run programs, read or write all
# data, signal other sessions or change the server.
LISTED_ROLES: Final = (
    "pg_read_server_files",
    "pg_write_server_files",
    "pg_execute_server_program",
    "pg_write_all_data",
    "pg_read_all_data",
    "pg_signal_backend",
    "pg_checkpoint",
    "pg_create_subscription",
    "pg_maintain",
)
# The extension functions that open a connection to another server.
OTHER_HOST_FUNCTIONS: Final = (
    "dblink",
    "dblink_exec",
    "dblink_connect",
    "dblink_connect_u",
    "dblink_send_query",
    "dblink_open",
)
_WRITES: Final = ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
# The server version from which a table has the MAINTAIN privilege.
_MAINTAIN_SINCE: Final = 170000
# The server version from which a membership may be granted without the right to
# `SET ROLE` to it (`WITH SET FALSE`); before it every membership carries that right.
_SET_OPTION_SINCE: Final = 160000
# A relation as the checks name it: the tables, partitioned tables, views, materialized
# views and foreign tables outside the system schemas.
_RELATIONS: Final = (
    "c.relkind IN ('r','p','v','m','f') "
    "AND n.nspname NOT IN ('pg_catalog','information_schema') "
    "AND n.nspname NOT LIKE 'pg\\_toast%'"
)
_RELKINDS: Final = {
    "r": "table",
    "p": "partitioned table",
    "v": "view",
    "m": "materialized view",
    "f": "foreign table",
}

READ_ONLY_SQL: Final = (
    "SELECT setting = 'on' AS ok FROM pg_settings WHERE name = 'default_transaction_read_only'"
)
TIMEOUT_SQL: Final = (
    "SELECT setting::bigint AS ms, source FROM pg_settings WHERE name = 'statement_timeout'"
)
ROLE_SQL: Final = (
    "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication, rolconnlimit "
    "FROM pg_roles WHERE rolname = current_user"
)
SELECT_OUTSIDE_SQL: Final = (
    "SELECT n.nspname AS schema, c.relname AS name "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    f"WHERE {_RELATIONS} "
    "AND has_any_column_privilege(current_user, c.oid, 'SELECT') "
    "AND (n.nspname || '.' || c.relname) <> ALL($1::text[]) "
    f"ORDER BY 1, 2 LIMIT {LISTED_MAX}"
)
SCHEMA_CREATE_SQL: Final = (
    "SELECT 'schema' AS kind, nspname AS name FROM pg_namespace "
    "WHERE nspname NOT IN ('pg_catalog','information_schema') AND nspname NOT LIKE 'pg\\_%' "
    "AND has_schema_privilege(current_user, oid, 'CREATE') "
    "UNION ALL SELECT 'database', current_database() "
    "WHERE has_database_privilege(current_user, current_database(), 'CREATE') "
    f"ORDER BY 1, 2 LIMIT {LISTED_MAX}"
)
OTHER_HOSTS_SQL: Final = (
    "SELECT 'server' AS kind, '' AS schema, srvname AS name, '' AS args FROM pg_foreign_server "
    "WHERE has_server_privilege(current_user, oid, 'USAGE') "
    "UNION ALL SELECT 'function', n.nspname, p.proname, pg_get_function_identity_arguments(p.oid) "
    "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
    "WHERE p.proname = ANY($1::text[]) AND has_function_privilege(current_user, p.oid, 'EXECUTE') "
    f"ORDER BY 1, 2, 3, 4 LIMIT {LISTED_MAX}"
)
OBJECTS_SQL: Final = (
    "SELECT n.nspname AS schema, c.relname AS name, c.relkind::text AS kind, "
    "obj_description(c.oid, 'pg_class') AS comment, "
    "has_any_column_privilege(current_user, c.oid, 'SELECT') AS readable "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    f"WHERE {_RELATIONS} AND (n.nspname || '.' || c.relname) = ANY($1::text[]) "
    "ORDER BY 1, 2"
)
COLUMNS_SQL: Final = (
    "SELECT n.nspname AS schema, c.relname AS name, a.attname AS column_name, "
    "format_type(a.atttypid, a.atttypmod) AS type, "
    "col_description(c.oid, a.attnum) AS comment, "
    "EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid AND i.indisprimary "
    "AND a.attnum = ANY(i.indkey)) AS primary_key "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    f"WHERE {_RELATIONS} AND (n.nspname || '.' || c.relname) = ANY($1::text[]) "
    "AND has_column_privilege(current_user, c.oid, a.attnum, 'SELECT') "
    f"ORDER BY 1, 2, a.attnum LIMIT {COLUMNS_READ_MAX}"
)


def listed_roles_sql(server_version_num: int) -> str:
    """The statement that lists the roles the login must not reach: a listed predefined
    role it is a member of in any way, and any other role it can switch to with `SET ROLE`,
    which a read-only transaction allows. The other items read the login's own privileges,
    and those of the roles it inherits, so a role it can switch to without inheriting it
    (`WITH INHERIT FALSE`, a `NOINHERIT` login) would escape them."""
    switch = "SET" if server_version_num >= _SET_OPTION_SINCE else "MEMBER"
    return (
        "SELECT r.rolname FROM pg_roles r WHERE r.rolname <> current_user "
        "AND ((r.rolname = ANY($1::text[]) AND pg_has_role(current_user, r.oid, 'MEMBER')) "
        f"OR pg_has_role(current_user, r.oid, '{switch}')) "
        f"ORDER BY 1 LIMIT {LISTED_MAX}"
    )


def write_privileges_sql(server_version_num: int) -> str:
    """The statement that lists the writes the role may make: a table privilege that
    writes (MAINTAIN too from Postgres 17), a column's INSERT, UPDATE or REFERENCES, and a
    sequence's UPDATE (`setval`)."""
    writes = (*_WRITES, "MAINTAIN") if server_version_num >= _MAINTAIN_SINCE else _WRITES
    listed = ",".join(f"'{w}'" for w in writes)
    return (
        "SELECT n.nspname AS schema, c.relname AS name, p.priv, false AS sequence "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"CROSS JOIN unnest(ARRAY[{listed}]) AS p(priv) "
        f"WHERE {_RELATIONS} "
        "AND (has_table_privilege(current_user, c.oid, p.priv) "
        "OR (p.priv IN ('INSERT','UPDATE','REFERENCES') "
        "AND has_any_column_privilege(current_user, c.oid, p.priv))) "
        "UNION ALL SELECT n.nspname, c.relname, 'UPDATE', true "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind = 'S' AND n.nspname NOT IN ('pg_catalog','information_schema') "
        "AND has_sequence_privilege(current_user, c.oid, 'UPDATE') "
        f"ORDER BY 1, 2, 3 LIMIT {LISTED_MAX}"
    )


def pg_ident(name: str) -> str:
    """`name` as a quoted Postgres identifier: in double quotes, each one inside doubled."""
    return '"' + name.replace('"', '""') + '"'


def _relation(schema: str, name: str) -> str:
    return f"{pg_ident(schema)}.{pg_ident(name)}"


def _subject(entries: Sequence[str], *, capped: bool = False) -> str:
    """The first entries, then how many more there are: "at least" that many when the
    statement stopped at its row limit (`capped`)."""
    text = ", ".join(entries[:_SUBJECT_ENTRIES])
    if (more := len(entries) - _SUBJECT_ENTRIES) > 0:
        text += f" and {'at least ' if capped else ''}{more} more"
    return text[:_SUBJECT_CHARS]


def _fix(statements: Sequence[str]) -> str:
    return " ".join(dict.fromkeys(statements[:_SUBJECT_ENTRIES]))


def _result(code: CheckCode, ok: bool, *, subject: str = "", fix: str = "") -> CheckResult:
    if ok:
        return checks.result(code, True, engine="postgres")
    return checks.result(code, False, engine="postgres", subject=subject, fix=fix)


def read_only_default(on: bool, login: str) -> CheckResult:
    """Item 4: the role's transactions are read-only unless a session asks otherwise."""
    fix = f"ALTER ROLE {pg_ident(login)} SET default_transaction_read_only = on;"
    return _result("pg_read_only_default", on, fix=fix)


def role_attributes(role: Mapping[str, Any], login: str) -> CheckResult:
    """Item 5: the role holds no attribute that bypasses privileges."""
    held = [word for column, word in _ATTRIBUTES if role.get(column)]
    fix = f"ALTER ROLE {pg_ident(login)} {' '.join('NO' + w for w in held)};"
    return _result("pg_role_attributes", not held, subject=", ".join(held), fix=fix)


def listed_roles(names: Sequence[str], login: str) -> CheckResult:
    """Item 6: the role is a member of no listed predefined role and can switch to no
    other role (`listed_roles_sql`)."""
    fix = _fix([f"REVOKE {pg_ident(n)} FROM {pg_ident(login)};" for n in names])
    capped = len(names) >= LISTED_MAX
    return _result("pg_listed_roles", not names, subject=_subject(names, capped=capped), fix=fix)


def write_privileges(rows: Sequence[Mapping[str, Any]], login: str) -> CheckResult:
    """Item 7: the role can write nothing, each privilege that writes named with the
    table or sequence it reaches."""
    entries = [f"{r['priv']} on {r['schema']}.{r['name']}" for r in rows]
    fix = _fix(
        [
            f"REVOKE {r['priv']} ON {'SEQUENCE ' if r['sequence'] else ''}"
            f"{_relation(r['schema'], r['name'])} FROM {pg_ident(login)};"
            for r in rows
        ]
    )
    capped = len(rows) >= LISTED_MAX
    return _result(
        "pg_write_privileges", not rows, subject=_subject(entries, capped=capped), fix=fix
    )


def select_outside_objects(rows: Sequence[Mapping[str, Any]], login: str) -> CheckResult:
    """Item 8: the role reads no table outside the registered ones."""
    entries = [f"{r['schema']}.{r['name']}" for r in rows]
    fix = _fix(
        [
            f"REVOKE SELECT ON {_relation(r['schema'], r['name'])} FROM {pg_ident(login)};"
            for r in rows
        ]
    )
    capped = len(rows) >= LISTED_MAX
    return _result(
        "pg_select_outside_objects", not rows, subject=_subject(entries, capped=capped), fix=fix
    )


def schema_create(rows: Sequence[Mapping[str, Any]], login: str) -> CheckResult:
    """Item 9: the role creates nothing, in a schema or in the database."""
    entries = [f"{r['kind']} {r['name']}" for r in rows]
    fix = _fix(
        [
            f"REVOKE CREATE ON {str(r['kind']).upper()} {pg_ident(r['name'])} "
            f"FROM PUBLIC, {pg_ident(login)};"
            for r in rows
        ]
    )
    return _result("pg_schema_create", not rows, subject=_subject(entries), fix=fix)


def other_hosts(rows: Sequence[Mapping[str, Any]], login: str) -> CheckResult:
    """Item 10: the role can use no foreign server and run no function that connects to
    another server."""
    entries: list[str] = []
    statements: list[str] = []
    for r in rows:
        if r["kind"] == "server":
            entries.append(f"foreign server {r['name']}")
            target = f"FOREIGN SERVER {pg_ident(r['name'])}"
            statements.append(f"REVOKE USAGE ON {target} FROM PUBLIC, {pg_ident(login)};")
        else:
            entries.append(f"function {r['schema']}.{r['name']}({r['args']})")
            target = f"FUNCTION {_relation(r['schema'], r['name'])}({r['args']})"
            statements.append(f"REVOKE EXECUTE ON {target} FROM PUBLIC, {pg_ident(login)};")
    capped = len(rows) >= LISTED_MAX
    return _result(
        "pg_other_hosts", not rows, subject=_subject(entries, capped=capped), fix=_fix(statements)
    )


def statement_timeout(ms: int, source: str, login: str, *, max_execution_s: float) -> CheckResult:
    """Item 11: the role's own statement timeout, set for the role or the database, is
    above zero and at most the live source's `max_execution_s`."""
    most = int(max_execution_s * 1000)
    ok = 0 < ms <= most and source in _ROLE_SOURCES
    value = f"{most // 1000}s" if most % 1000 == 0 else f"{most}ms"
    fix = f"ALTER ROLE {pg_ident(login)} SET statement_timeout = '{value}';"
    return _result("pg_statement_timeout", ok, subject=f"{ms} ms ({source})", fix=fix)


def connection_limit(limit: int, login: str) -> CheckResult:
    """Item 12: the role's connection limit, which bounds the connections every Loom
    process holds together, is 1 to `PG_CONNECTION_LIMIT_MAX`; -1 is none."""
    ok = 1 <= limit <= PG_CONNECTION_LIMIT_MAX
    fix = f"ALTER ROLE {pg_ident(login)} CONNECTION LIMIT {_FIX_CONNECTION_LIMIT};"
    return _result("pg_connection_limit", ok, subject=str(limit), fix=fix)


def objects_result(
    objects: Sequence[str],
    tables: Sequence[Mapping[str, Any]],
    columns: Sequence[Mapping[str, Any]],
    login: str,
) -> tuple[CheckResult, str]:
    """Item 13 and the objects' description: (whether every registered table exists and
    the role reads it, or some of its columns, the description as JSON, which names the
    columns the role reads). `tables` are `OBJECTS_SQL`'s rows and `columns`
    `COLUMNS_SQL`'s; a column read that stopped at `COLUMNS_READ_MAX` marks the tables it
    cut."""
    found = {
        f"{t['schema']}.{t['name']}": {
            "database": t["schema"],
            "name": t["name"],
            "engine": _RELKINDS.get(str(t["kind"]), ""),
            "comment": t["comment"] or "",
            "readable": bool(t["readable"]),
        }
        for t in tables
    }
    described_columns = [
        {
            "database": c["schema"],
            "table": c["name"],
            "name": c["column_name"],
            "type": c["type"],
            "comment": c["comment"] or "",
            "is_in_primary_key": bool(c["primary_key"]),
        }
        for c in columns
    ]
    missing = [o for o in objects if o not in found]
    unreadable = [o for o in objects if o in found and not found[o]["readable"]]
    entries = [f"{o} (not found)" for o in missing] + [f"{o} (no SELECT)" for o in unreadable]
    fix = _fix(
        [f"GRANT SELECT ON {_relation(*o.split('.', 1))} TO {pg_ident(login)};" for o in unreadable]
    )
    result = _result("pg_objects", not entries, subject=_subject(entries), fix=fix)
    described = checks.describe_objects(
        objects,
        list(found.values()),
        described_columns,
        columns_cut=len(columns) >= COLUMNS_READ_MAX,
    )
    return result, described


Rows = Sequence[Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class Catalog:
    """What the checklist's statements read as the candidate role: one row, or the rows,
    of each; None for a statement that failed."""

    timeout: Mapping[str, Any] | None
    read_only: Mapping[str, Any] | None
    role: Mapping[str, Any] | None
    listed: Rows | None
    writes: Rows | None
    outside: Rows | None
    creates: Rows | None
    hosts: Rows | None
    tables: Rows | None
    columns: Rows | None


def _unread(code: CheckCode) -> CheckResult:
    return checks.result(code, False, engine="postgres", subject=_UNREAD)


def judge(
    c: Catalog, *, login: str, objects: Sequence[str], max_execution_s: float
) -> tuple[list[CheckResult], str]:
    """Items 4 to 13 of what `c` read, in item order, and the objects' description as
    JSON ("[]" when the tables could not be read). An item whose statement failed fails
    with its fixed subject."""
    role = c.role
    found = [
        read_only_default(bool(c.read_only["ok"]), login)
        if c.read_only is not None
        else _unread("pg_read_only_default"),
        role_attributes(role, login) if role is not None else _unread("pg_role_attributes"),
        listed_roles([str(r["rolname"]) for r in c.listed], login)
        if c.listed is not None
        else _unread("pg_listed_roles"),
        write_privileges(c.writes, login)
        if c.writes is not None
        else _unread("pg_write_privileges"),
        select_outside_objects(c.outside, login)
        if c.outside is not None
        else _unread("pg_select_outside_objects"),
        schema_create(c.creates, login) if c.creates is not None else _unread("pg_schema_create"),
        other_hosts(c.hosts, login) if c.hosts is not None else _unread("pg_other_hosts"),
        statement_timeout(
            int(c.timeout["ms"]), str(c.timeout["source"]), login, max_execution_s=max_execution_s
        )
        if c.timeout is not None
        else _unread("pg_statement_timeout"),
        connection_limit(int(role["rolconnlimit"]), login)
        if role is not None
        else _unread("pg_connection_limit"),
    ]
    if c.tables is None or c.columns is None:
        return [*found, _unread("pg_objects")], "[]"
    readable, described = objects_result(objects, c.tables, c.columns, login)
    return [*found, readable], described
