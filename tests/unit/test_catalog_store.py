"""The statements of `loom.knowledge_source_cards`: the one row builder, which starts from
the stored row of the same source id and changes only what it is asked to, the columns
the dump declares, and the reads and deletes, every value bound as a parameter."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import rmt_carry
from server.knowledge.store import catalog as store
from server.knowledge.store.catalog import (
    CARD_COLUMNS,
    CARD_DEFAULTS,
    ROW_COLUMNS,
    TABLE_CARDS,
    CardRow,
    card_row,
)
from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import column_names

# The card table's own statements run, not the unit default's drop.
pytestmark = pytest.mark.source_controls


def _stored(**over: Any) -> CardRow:
    row = card_row(
        None,
        "acme",
        "support",
        "help-center",
        source_id="s_1",
        changes={
            "description": "Holds the help articles",
            "tags": ["team:a"],
            "item_descriptions": {"channel:C1": "one"},
            "item_tags": {"channel:C1": ["team:x"]},
            "authority": "primary",
        },
        actor="alice",
        version=1,
    )
    return {**row, **over}  # type: ignore[typeddict-item]


def test_the_row_has_exactly_the_tables_columns_and_carries_them() -> None:
    assert set(_stored()) == set(CARD_COLUMNS)
    assert rmt_carry.carries(TABLE_CARDS)
    assert rmt_carry.key(TABLE_CARDS) == ("org", "namespace", "card_key")


def test_the_dumps_columns_are_the_row_and_the_registered_card_columns() -> None:
    assert set(column_names("knowledge_source_cards")) == {*ROW_COLUMNS, *CARD_DEFAULTS}


def test_the_row_names_the_writer_and_an_asserted_class() -> None:
    row = _stored()
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
    assert row["actor"] == row["updated_by"] == "alice"
    assert row["source_class"] == "asserted"
    assert row["version"] == 1


def test_a_write_starts_from_the_stored_row_and_changes_only_its_keys() -> None:
    stored = _stored()
    row = card_row(
        stored,
        "acme",
        "support",
        "help-center",
        source_id="s_1",
        changes={"tags": ["team:b"]},
        actor="bob",
        version=2,
    )
    assert row["tags"] == ["team:b"]
    for column in CARD_DEFAULTS:
        if column != "tags":
            assert row[column] == stored[column], column  # type: ignore[literal-required]
    assert row["updated_by"] == "bob"
    assert row["version"] == 2


def test_a_row_of_another_source_id_is_not_a_start() -> None:
    row = card_row(
        _stored(),
        "acme",
        "support",
        "help-center",
        source_id="s_2",
        changes={"tags": ["team:b"]},
        actor="bob",
        version=2,
    )
    assert row["source_id"] == "s_2"
    assert row["tags"] == ["team:b"]
    assert row["description"] == "" and row["authority"] == "unrated"
    assert row["item_descriptions"] == {} and row["item_tags"] == {}


def test_a_change_outside_the_registered_columns_raises() -> None:
    with pytest.raises(ValueError, match="not a card column: source_id"):
        card_row(
            None,
            "acme",
            "support",
            "x",
            source_id="s_1",
            changes={"source_id": "s_9"},
            actor="a",
            version=1,
        )


def test_the_row_shares_no_list_or_map_with_its_inputs() -> None:
    stored = _stored()
    row = card_row(
        stored, "acme", "support", "x", source_id="s_1", changes={}, actor="a", version=2
    )
    row["tags"].append("team:z")
    row["item_tags"]["channel:C1"].append("team:z")
    assert stored["tags"] == ["team:a"]
    assert stored["item_tags"] == {"channel:C1": ["team:x"]}
    blank = store.blank_changes()
    blank["tags"].append("team:z")
    assert CARD_DEFAULTS["tags"] == []


async def test_read_cards_binds_every_value(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().on(f"FROM {TABLE_CARDS} FINAL", [dict(_stored())]).install(monkeypatch)
    rows = await store.read_cards("acme", "support", ["help-center", "help-center", "b"])
    assert list(rows) == ["help-center"]
    (read,) = ch.statements(TABLE_CARDS)
    assert read.params == {"org": "acme", "ns": "support", "keys": ["b", "help-center"], "limit": 2}
    assert "acme" not in read.sql and "help-center" not in read.sql


async def test_a_read_across_namespaces_binds_every_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().on(f"FROM {TABLE_CARDS} FINAL", [dict(_stored())]).install(monkeypatch)
    pairs = [("support", "help-center"), ("archive", "repo:r1"), ("support", "help-center")]
    rows = await store.read_cards_across("acme", pairs)
    assert list(rows) == [("support", "help-center")]
    (read,) = ch.statements(TABLE_CARDS)
    assert "(namespace, card_key) IN {keys:Array(Tuple(String, String))}" in read.sql
    assert read.params == {
        "org": "acme",
        "keys": [("archive", "repo:r1"), ("support", "help-center")],
        "limit": 2,
    }


async def test_a_shown_read_takes_only_the_item_maps_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on(f"FROM {TABLE_CARDS} FINAL", []).install(monkeypatch)
    await store.read_shown_cards("acme", "support", ["a"])
    await store.read_shown_cards("acme", "support", ["a"], maps=("item_descriptions",))
    plain, described = (s.sql for s in ch.statements(TABLE_CARDS))
    assert "item_descriptions" not in plain and "item_tags" not in plain
    assert "item_descriptions" in described and "item_tags" not in described
    for sql in (plain, described):
        for column in ("card_key", "source_id", "description", "tags", "authority"):
            assert f" {column}," in sql or f" {column} FROM" in sql, (column, sql)


async def test_a_namespace_delete_is_a_lightweight_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)
    await store.delete_namespaces("acme", ["b", "a", "b"])
    (stmt,) = ch.statements("DELETE FROM")
    assert stmt.sql.startswith(f"DELETE FROM {TABLE_CARDS} ")
    assert "ALTER" not in stmt.sql
    assert stmt.params == {"org": "acme", "namespaces": ["a", "b"]}


async def test_a_write_inserts_the_built_row(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)
    row = _stored()
    await store.write_card(row)
    assert ch.inserted(TABLE_CARDS) == [dict(row)]


async def test_the_link_hosts_read_asks_for_the_hosts_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on("FROM loom.documents", [{"host": "wiki.example.com"}])
    ch.install(monkeypatch)
    asked = ["wiki.example.com", "example.com", "wiki.example.com"]
    hosts = await store.source_link_hosts("acme", "support", "source-id:s_1", asked)
    assert hosts == ["wiki.example.com"]
    (read,) = ch.statements("FROM loom.documents")
    assert read.params == {
        "org": "acme",
        "ns": "support",
        "tag": "source-id:s_1",
        "hosts": ["example.com", "wiki.example.com"],
        "limit": 2,
    }
    assert "IN {hosts:Array(String)}" in read.sql and "LIMIT 1 BY host" in read.sql
    assert "wiki.example.com" not in read.sql
