"""The ad hoc guard reads a Postgres statement as Postgres reads it: standard strings, in
which a backslash is a character, `E''` strings with backslash escapes, dollar quotes and
nested block comments are found first, so a `;` inside one is never the statement's own.
The guard is minimal, since the role and the read-only transaction are the boundary: one
statement that starts with SELECT, WITH, VALUES or TABLE, with no placeholder and no name
that reaches the role's other sessions or runs a query written in a string. A spec's
operation holds one such statement, its placeholders `$1` to `$n` its parameters in
declared order."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.live.domain import outcomes, spec, sqltext
from server.live.domain.guard import GuardRefusal
from server.live.domain.model import Limits, Spec


def _check(sql: str) -> sqltext.Lexed | GuardRefusal:
    return sqltext.check(sql, None, "postgres")


def test_a_backslash_ends_no_standard_string() -> None:
    found = _check("SELECT 'a\\'; DELETE FROM t; --'")
    assert isinstance(found, GuardRefusal) and found.rule == "multiple_statements"
    # ClickHouse reads the same text as one string.
    assert isinstance(sqltext.check("SELECT 'a\\'; DELETE FROM t; --'"), sqltext.Lexed)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT $$;$$",
        "SELECT $tag$ ; $$ ; $tag$",
        "SELECT E'\\';'",
        "SELECT 'it''s; fine'",
        'SELECT 1 AS "a;b"',
        "SELECT /* /* ; */ ; */ 1",
        "SELECT 1 -- ; DELETE\n",
        "SELECT 1;",
        "(VALUES (1), (2))",
        "TABLE public.orders",
        "with d as (select 1) select * from d",
    ],
)
def test_one_statement_passes_whatever_its_strings_and_comments_hold(sql: str) -> None:
    assert isinstance(_check(sql), sqltext.Lexed)


def test_a_data_modifying_cte_starts_with_with_and_reaches_the_database() -> None:
    found = _check("WITH d AS (DELETE FROM t RETURNING 1) SELECT count(*) FROM d")
    assert isinstance(found, sqltext.Lexed) and found.leading == "with"


@pytest.mark.parametrize(
    ("sql", "rule", "subject"),
    [
        ("DELETE FROM t", "pg_leading_keyword", "DELETE"),
        ("SET work_mem = '1GB'", "pg_leading_keyword", "SET"),
        ("", "pg_leading_keyword", "no keyword"),
        ("SELECT 1; SELECT 2", "multiple_statements", ""),
        # A `--` comment ends at a lone `\r` too, as Postgres reads it.
        ("--\rSET ROLE other /*\nSELECT */", "pg_leading_keyword", "SET"),
        ("SELECT 1 --\r; SELECT 2", "multiple_statements", ""),
        ("SELECT * FROM t WHERE id = $1", "parameter", "$1"),
        ("SELECT 'open", "syntax", "an unterminated string"),
        ("SELECT $$open", "syntax", "an unterminated dollar quote"),
        ("SELECT /* /* */ 1", "syntax", "an unterminated comment"),
    ],
)
def test_a_statement_that_breaks_a_rule_is_refused(sql: str, rule: str, subject: str) -> None:
    found = _check(sql)
    assert isinstance(found, GuardRefusal)
    assert (found.rule, found.subject) == (rule, subject)


@pytest.mark.parametrize(
    ("sql", "subject"),
    [
        ("SELECT pg_terminate_backend(pid) FROM pg_stat_activity", "pg_terminate_backend"),
        ("SELECT PG_CANCEL_BACKEND(1)", "pg_cancel_backend"),
        ('SELECT query FROM pg_catalog."pg_stat_activity"', "pg_stat_activity"),
        ("SELECT pg_stat_get_backend_activity(1)", "pg_stat_get_backend_activity"),
        ("SELECT query_to_xml('SELECT 1', true, false, '')", "query_to_xml"),
        ("SELECT ts_stat('SELECT v FROM t')", "ts_stat"),
        # A name written with Unicode escapes is read as Postgres reads it.
        ('SELECT * FROM U&"pg_s\\0074at_activity"', "pg_stat_activity"),
        ("SELECT * FROM U&\"pg_s!+000074at_activity\" UESCAPE '!'", "pg_stat_activity"),
        ("SELECT * FROM U&\"pg_s!0074at_activity\" UESCAPE E'!'", "pg_stat_activity"),
        ('SELECT * FROM U&"pg_s!0074at_activity" UESCAPE $$!$$', "pg_stat_activity"),
        ('SELECT U&"pg_t!0065rminate_backend" UESCAPE $t$!$t$ (1)', "pg_terminate_backend"),
    ],
)
def test_a_name_that_reaches_the_roles_sessions_or_runs_a_string_is_refused(
    sql: str, subject: str
) -> None:
    """Every reader of a source shares its role, which may read and end its own sessions
    without a grant; a query written in a string is one the guard cannot read."""
    found = _check(sql)
    assert isinstance(found, GuardRefusal)
    assert (found.rule, found.subject) == ("pg_refused_name", subject)


@pytest.mark.parametrize("escape", ["E'\\041'", "'!'\n''", "'!!'", "''", "x", "U&'!'", ""])
def test_a_uescape_the_guard_cannot_read_as_one_plain_character_is_refused(escape: str) -> None:
    """Postgres reads an `E''` string's escapes after UESCAPE, and joins a string
    continued on the next line: the escaped name could stand for any name."""
    sql = f'SELECT * FROM U&"pg_s!0074at_activity" UESCAPE {escape}'
    found = _check(sql)
    assert isinstance(found, GuardRefusal)
    assert (found.rule, found.subject) == ("syntax", "a UESCAPE that is not one plain character")
    assert found.pos == sql.index("UESCAPE")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'pg_stat_activity' AS t",
        'SELECT 1 AS U&"d!0061y" UESCAPE $$!$$',
        'SELECT 1 FROM "PG_STAT_ACTIVITY"',
        'SELECT * FROM U & "pg_s\\0074at_activity"',
    ],
)
def test_a_string_or_a_name_postgres_reads_as_another_passes(sql: str) -> None:
    assert isinstance(_check(sql), sqltext.Lexed)


def test_the_refusal_sentence_names_the_postgres_forms() -> None:
    text = outcomes.guard_text("pg_leading_keyword", subject="DELETE")
    assert text == (
        "Ad hoc SQL on a Postgres source runs SELECT, WITH, VALUES and TABLE only. This "
        "statement starts with DELETE."
    )


def test_a_dollar_inside_a_name_is_the_name_s() -> None:
    tokens = sqltext.lex("SELECT a$1 FROM t", "postgres")
    assert isinstance(tokens, tuple)
    assert [t.text for t in tokens] == ["SELECT", "a$1", "FROM", "t"]


# ---- an operation's statement in a spec

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def _raw(sql: str, params: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "description": "Orders of the example shop.",
        "operations": [
            {
                "id": "by_id",
                "title": "One order",
                "description": "An order by its id.",
                "kind": "get",
                "sql": sql,
                "params": params if params is not None else [{"name": "id", "type": "int"}],
                "columns": [{"name": "id", "type": "int4"}, {"name": "note", "type": "text"}],
                "golden_params": {"id": 1},
            }
        ],
    }


def _parse(raw: dict[str, Any]) -> Spec | list[spec.SpecRefusal]:
    return spec.parse_spec(
        raw,
        namespace="ns",
        source_name="orders",
        limits=Limits(),
        now=NOW,
        rules=spec.POSTGRES,
    )


def test_a_postgres_operation_takes_its_parameters_as_numbered_placeholders() -> None:
    parsed = _parse(_raw("SELECT id, note FROM public.orders WHERE id = $1"))
    assert isinstance(parsed, Spec)
    assert parsed.operations["by_id"].columns == (("id", "int4"), ("note", "text"))


@pytest.mark.parametrize(
    ("sql", "params", "found"),
    [
        (
            "SELECT 1; DELETE FROM public.orders",
            None,
            [("operations[0].sql", "pg_statement", "more than one statement")],
        ),
        (
            "DELETE FROM public.orders WHERE id = $1",
            None,
            [("operations[0].sql", "pg_statement", "not SELECT, WITH, VALUES or TABLE")],
        ),
        (
            "SELECT id FROM public.orders WHERE id = $2",
            None,
            [
                ("operations[0].sql", "placeholder_undeclared", "$2"),
                ("operations[0].params[0].name", "param_unused", "id"),
            ],
        ),
        (
            "SELECT id FROM public.orders WHERE note = '$1'",
            None,
            [("operations[0].params[0].name", "param_unused", "id")],
        ),
    ],
)
def test_a_postgres_statement_that_breaks_a_rule_is_refused(
    sql: str, params: list[dict[str, Any]] | None, found: list[tuple[str, str, str]]
) -> None:
    parsed = _parse(_raw(sql, params))
    assert isinstance(parsed, list)
    assert [(r.field, r.rule, r.detail) for r in parsed] == found


def test_a_postgres_operation_runs_sql_only() -> None:
    raw = _raw("SELECT 1 AS id, 'a' AS note")
    op = raw["operations"][0]
    del op["sql"]
    op["view"] = "public.orders_by_id"
    parsed = _parse(raw)
    assert isinstance(parsed, list)
    assert [(r.field, r.rule) for r in parsed] == [("operations[0]", "pg_body")]
