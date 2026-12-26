"""Each Postgres checklist item judges what its statement read as the candidate role,
numbered in the Postgres checklist: its fixed sentence, a subject that names what failed,
and the statements that fix it, every name in them quoted as a Postgres identifier."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.live.domain import checks, pgcheck
from server.live.domain.checks import CheckResult

LOGIN = "loom_reader"
OBJECTS = ("public.orders", "public.items")


def _role(**held: bool | int) -> dict[str, Any]:
    return {
        "rolsuper": False,
        "rolbypassrls": False,
        "rolcreaterole": False,
        "rolcreatedb": False,
        "rolreplication": False,
        "rolconnlimit": 8,
        **held,
    }


def _setting(name: str, value: str, *, for_role: bool = True, in_database: bool = False) -> Any:
    """A row of `SETTINGS_SQL`: a setting stored for the role, the database, or both."""
    return {"name": name, "value": value, "for_role": for_role, "in_database": in_database}


# A role stored read-only by default, with a 30 s statement timeout.
_SETTINGS = [
    _setting("statement_timeout", "30s"),
    _setting("default_transaction_read_only", "on"),
]


def _table(name: str, *, schema_usage: bool = True, table_select: bool = True) -> Any:
    """A row of `OBJECTS_SQL`: a table of `public`, and whether the role holds USAGE on the
    schema and SELECT on the table."""
    return {
        "schema": "public",
        "name": name,
        "kind": "r",
        "comment": None,
        "schema_usage": schema_usage,
        "table_select": table_select,
    }


def _catalog(**kw: Any) -> pgcheck.Catalog:
    fields: dict[str, Any] = {
        "settings": _SETTINGS,
        "role": _role(),
        "listed": [],
        "writes": [],
        "outside": [],
        "creates": [],
        "hosts": [],
        "tables": [_table(n) for n in ("orders", "items")],
        "columns": [
            {
                "schema": "public",
                "name": "orders",
                "column_name": "id",
                "type": "integer",
                "comment": None,
                "primary_key": True,
            }
        ],
    }
    return pgcheck.Catalog(**(fields | kw))


def _judged(**kw: Any) -> list[dict[str, Any]]:
    found, _ = pgcheck.judge(_catalog(**kw), login=LOGIN, objects=OBJECTS, max_execution_s=60)
    return checks.items_of(found, login=LOGIN)


def _failing(**kw: Any) -> dict[str, Any]:
    [item] = [i for i in _judged(**kw) if not i["ok"]]
    return item


def test_a_read_only_role_passes_items_4_to_13_in_order() -> None:
    items = _judged()
    assert [(i["item"], i["code"], i["ok"]) for i in items] == [
        (4, "pg_read_only_default", True),
        (5, "pg_role_attributes", True),
        (6, "pg_listed_roles", True),
        (7, "pg_write_privileges", True),
        (8, "pg_select_outside_objects", True),
        (9, "pg_schema_create", True),
        (10, "pg_other_hosts", True),
        (11, "pg_statement_timeout", True),
        (12, "pg_connection_limit", True),
        (13, "pg_objects", True),
    ]
    assert all(i["statement"] == "" for i in items)


@pytest.mark.parametrize(
    ("kw", "item", "sentence", "subject", "statement"),
    [
        (
            {"settings": [_setting("statement_timeout", "30s")]},
            4,
            "The role's transactions are not read-only by default.",
            "",
            'ALTER ROLE "loom_reader" SET default_transaction_read_only = on;',
        ),
        (
            {"role": _role(rolsuper=True, rolbypassrls=True)},
            5,
            "The role has an attribute that bypasses privileges.",
            "SUPERUSER, BYPASSRLS",
            'ALTER ROLE "loom_reader" NOSUPERUSER NOBYPASSRLS;',
        ),
        (
            {"listed": [{"rolname": "pg_write_server_files"}]},
            6,
            "The role is a member of a role that reads or writes server files, runs programs "
            "or reads or writes all data, or can switch to another role.",
            "pg_write_server_files",
            'REVOKE "pg_write_server_files" FROM "loom_reader";',
        ),
        (
            {"listed": [{"rolname": "reporting"}]},
            6,
            "The role is a member of a role that reads or writes server files, runs programs "
            "or reads or writes all data, or can switch to another role.",
            "reporting",
            'REVOKE "reporting" FROM "loom_reader";',
        ),
        (
            {"writes": [{"schema": "public", "name": "t", "priv": "INSERT", "sequence": False}]},
            7,
            "The role can write.",
            "INSERT on public.t",
            'REVOKE INSERT ON "public"."t" FROM "loom_reader";',
        ),
        (
            {"writes": [{"schema": "public", "name": "s", "priv": "UPDATE", "sequence": True}]},
            7,
            "The role can write.",
            "UPDATE on public.s",
            'REVOKE UPDATE ON SEQUENCE "public"."s" FROM "loom_reader";',
        ),
        (
            {"outside": [{"schema": "public", "name": "users"}]},
            8,
            "The role can read a table that is not registered.",
            "public.users",
            'REVOKE SELECT ON "public"."users" FROM "loom_reader";',
        ),
        (
            {"creates": [{"kind": "schema", "name": "public"}]},
            9,
            "The role can create objects.",
            "schema public",
            'REVOKE CREATE ON SCHEMA "public" FROM PUBLIC, "loom_reader";',
        ),
        (
            {
                "hosts": [
                    {"kind": "function", "schema": "ext", "name": "dblink_connect", "args": "text"}
                ]
            },
            10,
            "The role can open connections to other servers.",
            "function ext.dblink_connect(text)",
            'REVOKE EXECUTE ON FUNCTION "ext"."dblink_connect"(text) FROM PUBLIC, "loom_reader";',
        ),
        (
            {"hosts": [{"kind": "server", "schema": "", "name": "other", "args": ""}]},
            10,
            "The role can open connections to other servers.",
            "foreign server other",
            'REVOKE USAGE ON FOREIGN SERVER "other" FROM PUBLIC, "loom_reader";',
        ),
        (
            {"settings": [_setting("default_transaction_read_only", "on")]},
            11,
            "The role has no statement timeout at or below the live source's maximum execution "
            "time.",
            "not set",
            "ALTER ROLE \"loom_reader\" SET statement_timeout = '60s';",
        ),
        (
            {"tables": [_table("orders", table_select=False)]},
            13,
            "A registered table is not readable.",
            "public.items (not found), public.orders (no SELECT)",
            'GRANT SELECT ON "public"."orders" TO "loom_reader";',
        ),
        (
            {"tables": [_table("orders", schema_usage=False), _table("items")]},
            13,
            "A registered table is not readable.",
            "public.orders (no USAGE on its schema)",
            'GRANT USAGE ON SCHEMA "public" TO "loom_reader";',
        ),
        (
            {
                "tables": [
                    _table(n, schema_usage=False, table_select=False) for n in ("orders", "items")
                ]
            },
            13,
            "A registered table is not readable.",
            "public.orders (no USAGE on its schema, no SELECT), "
            "public.items (no USAGE on its schema, no SELECT)",
            'GRANT USAGE ON SCHEMA "public" TO "loom_reader"; '
            'GRANT SELECT ON "public"."orders" TO "loom_reader"; '
            'GRANT SELECT ON "public"."items" TO "loom_reader";',
        ),
    ],
)
def test_a_failing_item_names_what_failed_and_its_fix(
    kw: dict[str, Any], item: int, sentence: str, subject: str, statement: str
) -> None:
    found = _failing(**kw)
    assert (found["item"], found["sentence"], found["subject"], found["statement"]) == (
        item,
        sentence,
        subject,
        statement,
    )


@pytest.mark.parametrize("limit", [-1, 0, 33])
def test_a_connection_limit_outside_1_to_32_fails(limit: int) -> None:
    found = _failing(role=_role(rolconnlimit=limit))
    assert found["item"] == 12
    assert found["sentence"] == "The role has no connection limit at or below 32."
    assert found["subject"] == str(limit)
    assert found["statement"] == 'ALTER ROLE "loom_reader" CONNECTION LIMIT 16;'


@pytest.mark.parametrize("limit", [1, 32])
def test_a_connection_limit_of_1_to_32_passes(limit: int) -> None:
    assert all(i["ok"] for i in _judged(role=_role(rolconnlimit=limit)))


@pytest.mark.parametrize(
    ("stored", "ok", "subject"),
    [
        (("60s", "role"), True, ""),
        (("1", "database"), True, ""),
        (("0.5min", "role in database"), True, ""),
        (("60001", "role"), False, "60001 ms (role)"),
        (("0", "role"), False, "0 ms (role)"),
        (("0x10", "role"), False, "unreadable (role)"),
        (None, False, "not set"),
    ],
)
def test_the_statement_timeout_is_the_stored_one_and_within_the_bound(
    stored: tuple[str, str] | None, ok: bool, subject: str
) -> None:
    found = pgcheck.statement_timeout(stored, LOGIN, max_execution_s=60)
    assert (found.ok, found.subject) == (ok, subject)


def test_a_fractional_bound_is_fixed_in_milliseconds() -> None:
    found = pgcheck.statement_timeout(None, LOGIN, max_execution_s=2.5)
    assert found.fix == "ALTER ROLE \"loom_reader\" SET statement_timeout = '2500ms';"


def test_the_most_specific_stored_setting_is_judged() -> None:
    """A login applies the setting stored for the role in its database over the role's,
    and the role's over the database's, in `SETTINGS_SQL`'s order."""
    in_database = _setting("statement_timeout", "0", in_database=True)
    database = _setting("default_transaction_read_only", "on", for_role=False, in_database=True)
    rows = [
        in_database,
        _setting("statement_timeout", "30s"),
        _setting("default_transaction_read_only", "off"),
        database,
    ]
    assert pgcheck.stored_settings(rows) == {
        "statement_timeout": ("0", "role in database"),
        "default_transaction_read_only": ("off", "role"),
    }
    failing = {i["code"]: i["subject"] for i in _judged(settings=rows) if not i["ok"]}
    assert failing == {
        "pg_read_only_default": "",
        "pg_statement_timeout": "0 ms (role in database)",
    }


def test_settings_that_could_not_be_read_fail_items_4_and_11_as_unread() -> None:
    failing = {i["code"]: i["subject"] for i in _judged(settings=None) if not i["ok"]}
    assert failing == {
        "pg_read_only_default": "the catalog could not be read",
        "pg_statement_timeout": "the catalog could not be read",
    }


@pytest.mark.parametrize(
    ("value", "ms"),
    [
        ("30s", 30_000),
        ("30000", 30_000),
        (" 10 min ", 600_000),
        ("1.5h", 5_400_000),
        ("1d", 86_400_000),
        (".5s", 500),
        ("1e3", 1000),
        # A fraction rounds to the next smaller unit, then to the millisecond, half to even.
        ("0.0001min", 0),
        ("1.0005s", 1000),
        ("2.5", 2),
        ("3.5ms", 4),
        ("1500us", 2),
        # Hexadecimal and octal, and a unit Postgres does not have.
        ("0x10", None),
        ("010", None),
        ("10 sec", None),
        ("", None),
    ],
)
def test_a_stored_duration_reads_as_postgres_reads_it(value: str, ms: int | None) -> None:
    assert pgcheck.duration_ms(value) == ms


@pytest.mark.parametrize(
    ("value", "on"),
    [
        ("on", True),
        ("true", True),
        ("TRUE", True),
        ("t", True),
        ("ye", True),
        ("1", True),
        ("off", False),
        ("o", False),
        ("false", False),
        ("0", False),
        ("", False),
    ],
)
def test_a_stored_boolean_reads_as_postgres_reads_it(value: str, on: bool) -> None:
    assert pgcheck.is_on(value) is on


def test_identifiers_are_quoted_with_their_quotes_doubled() -> None:
    assert pgcheck.pg_ident('we"ird') == '"we""ird"'
    found = pgcheck.read_only_default(False, 'a"b')
    assert found.fix == 'ALTER ROLE "a""b" SET default_transaction_read_only = on;'


def test_a_long_list_names_ten_then_how_many_more() -> None:
    writes = [
        {"schema": "public", "name": f"t{i:02}", "priv": "INSERT", "sequence": False}
        for i in range(12)
    ]
    found = pgcheck.write_privileges(writes, LOGIN)
    assert found.subject.endswith("INSERT on public.t09 and 2 more")
    assert found.fix.count("REVOKE") == 10
    capped = writes * 5  # the statement's row limit: there may be more than it read
    assert pgcheck.write_privileges(capped[: pgcheck.LISTED_MAX], LOGIN).subject.endswith(
        "and at least 40 more"
    )


def test_item_13_s_fix_grants_each_table_its_subject_names_and_their_schema_once() -> None:
    """Tables of one schema share its USAGE grant: the fix holds it once, then the SELECT
    grant of every unreadable table the subject names, after any it names as not found."""
    names = [f"t{i:02}" for i in range(12)]
    tables = [_table(n, schema_usage=False, table_select=False) for n in names]
    objects = [f"public.{n}" for n in names]
    usage = 'GRANT USAGE ON SCHEMA "public" TO "loom_reader";'

    def selects(count: int) -> list[str]:
        return [f'GRANT SELECT ON "public"."{n}" TO "loom_reader";' for n in names[:count]]

    found, _ = pgcheck.objects_result(objects, tables, [], LOGIN)
    assert found.subject.endswith("public.t09 (no USAGE on its schema, no SELECT) and 2 more")
    assert found.fix == " ".join([usage, *selects(10)])
    found, _ = pgcheck.objects_result(["public.gone", *objects], tables, [], LOGIN)
    assert found.subject.startswith("public.gone (not found), public.t00 ")
    assert found.fix == " ".join([usage, *selects(9)])


@pytest.mark.parametrize(("version", "switch"), [(150013, "'MEMBER'"), (160004, "'SET'")])
def test_item_6_lists_every_role_the_login_can_switch_to(version: int, switch: str) -> None:
    """A role reached by `SET ROLE` lends its privileges and attributes without the login
    inheriting them, so items 5, 7, 8 and 10 never see them: from Postgres 16 a membership
    may withhold the switch (`WITH SET FALSE`), before it every membership grants it."""
    sql = pgcheck.listed_roles_sql(version)
    assert f"OR pg_has_role(current_user, r.oid, {switch})" in sql
    assert "r.rolname <> current_user" in sql and f"LIMIT {pgcheck.LISTED_MAX}" in sql


def test_a_registered_table_read_through_a_column_grant_is_readable() -> None:
    """Item 13 takes a grant on some columns as a read, as item 8 does, with USAGE on the
    table's schema, which every read needs; only the columns the role reads are
    described."""
    usage = "has_schema_privilege(current_user, n.oid, 'USAGE')"
    assert f"{usage} AS schema_usage" in pgcheck.OBJECTS_SQL
    assert "has_any_column_privilege(current_user, c.oid, 'SELECT') AS table_select" in (
        pgcheck.OBJECTS_SQL
    )
    assert f"AND {usage} " in pgcheck.COLUMNS_SQL
    assert "has_column_privilege(current_user, c.oid, a.attnum, 'SELECT')" in pgcheck.COLUMNS_SQL


def test_a_statement_that_failed_fails_its_item_with_fixed_words() -> None:
    found = _failing(writes=None)
    assert (found["code"], found["subject"]) == (
        "pg_write_privileges",
        "the catalog could not be read",
    )


def test_the_objects_description_names_each_table_and_its_columns() -> None:
    _, described = pgcheck.judge(_catalog(), login=LOGIN, objects=OBJECTS, max_execution_s=60)
    orders, items = json.loads(described)
    assert (orders["object"], orders["engine"], orders["comment"]) == ("public.orders", "table", "")
    assert orders["columns"] == [{"name": "id", "type": "integer", "comment": "", "key": "primary"}]
    assert (items["object"], items["columns"]) == ("public.items", [])


def test_a_column_read_cut_at_its_limit_marks_the_tables_it_cut() -> None:
    columns = [
        {
            "schema": "public",
            "name": "orders",
            "column_name": f"c{i}",
            "type": "integer",
            "comment": None,
            "primary_key": False,
        }
        for i in range(pgcheck.COLUMNS_READ_MAX)
    ]
    _, described = pgcheck.judge(
        _catalog(columns=columns), login=LOGIN, objects=OBJECTS, max_execution_s=60
    )
    assert [o["columns_capped"] for o in json.loads(described)] == [True, True]


def test_a_postgres_registration_numbers_its_golden_check_14() -> None:
    stored = json.dumps(
        checks.items_of(
            [
                checks.result("login", True),
                checks.result("pg_connection_limit", True, engine="postgres"),
                checks.result("golden", True, engine="postgres"),
            ]
        )
    )
    assert [r.item for r in checks.results_of(stored, engine="postgres")] == [3, 12, 14]
    # A ClickHouse registration's golden check is 12 whatever number it was stored under.
    assert [r.item for r in checks.results_of(stored, engine="clickhouse")][-1] == 12
    fresh = CheckResult("pg_objects", False, item=13, subject="public.orders (not found)")
    merged = checks.merge_items(stored, [fresh], login=LOGIN, engine="postgres")
    assert [(d["item"], d["code"]) for d in merged] == [
        (3, "login"),
        (12, "pg_connection_limit"),
        (13, "pg_objects"),
        (14, "golden"),
    ]
