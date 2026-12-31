"""Dictionary facet rules: the names a dataset gives an item's codes, read once a wave at
the snapshot the dataset's live document serves, and the statement that reads them. A
defect these fail on: a code with no name stored as text, a dataset with no served
snapshot naming nothing silently, a field another rule set overwritten, a column name
formatted into the statement, a slot outside the dataset's columns read, a code two rows
hold named by either at random, a row with an empty name naming its code "None", a code
read again while its snapshot's name is cached, a dataset found missing once left
unnamed after it is ingested, a slot a later build's schema names failing the wave, and
a dataset read for a rule with no code to name, a dataset whose document carries a
removal entry naming codes, and a cached catalog answering past its document's live
version."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from typing import Any

import pytest

from server.knowledge.app import facet_dictionaries
from server.knowledge.domain import datasets as ds
from server.knowledge.domain.facets import (
    Dictionary,
    FacetResult,
    FacetRule,
    FacetValue,
    apply_dictionaries,
    dictionary_inputs,
)
from server.knowledge.store import datasets as datasets_store
from server.knowledge.store import documents as documents_store

DATASET = "kb://acme/error-codes.csv"
NAMED: dict[str, Any] = {
    "id": "error_name",
    "field": "error_name",
    "type": "keyword",
    "rule": {
        "kind": "dictionary",
        "input": "error_code",
        "source_uri": DATASET,
        "dataset_id": "t1",
        "key_column": "code",
        "value_column": "name",
    },
}


def _rule(**over: Any) -> FacetRule:
    return FacetRule.model_validate({**NAMED, **over})


def _codes(*codes: str) -> FacetResult:
    return FacetResult(
        [FacetValue("error_code", c, "keyword", rule_id="code") for c in codes],
        Counter(),
        Counter(),
    )


def test_each_code_takes_its_name_and_the_dataset_it_came_from() -> None:
    rule = _rule()
    assert dictionary_inputs(_codes("E1", "E2"), [rule]) == {"error_name": {"E1", "E2"}}
    named = {"error_name": Dictionary(77, {"E1": "Disk full", "E2": None})}
    res = apply_dictionaries(_codes("E1", "E2"), [rule], named, limit=64)
    assert [(v.field, v.value) for v in res.values] == [
        ("error_code", "E1"),
        ("error_code", "E2"),
        ("error_name", "Disk full"),
    ]
    assert res.values[-1].explain == {
        "input": "derived",
        "inputs": ["error_code"],
        "dataset": f"{DATASET}#t1",
        "snapshot": "77",
    }
    assert res.dropped == {"error_name:dictionary_unknown": 1}


def test_a_dataset_with_no_served_snapshot_counts_every_code_unavailable() -> None:
    res = apply_dictionaries(_codes("E1", "E2"), [_rule()], {"error_name": None}, limit=64)
    assert [v.field for v in res.values] == ["error_code", "error_code"]
    assert res.dropped == {"error_name:dictionary_unavailable": 2}


def test_one_name_for_a_rule_that_keeps_one_and_the_item_bound_holds() -> None:
    named = {"error_name": Dictionary(1, {"E1": "Disk full", "E2": "Timeout"})}
    res = apply_dictionaries(_codes("E1", "E2"), [_rule(multi=False)], named, limit=64)
    assert [v.value for v in res.values if v.field == "error_name"] == ["Disk full"]
    assert res.dropped == {"error_name:multi": 1}
    capped = apply_dictionaries(_codes("E1", "E2"), [_rule()], named, limit=3)
    assert len(capped.values) == 3 and capped.dropped == {"error_name:cap": 1}


def test_a_field_another_rule_set_keeps_its_values() -> None:
    base = _codes("E1")
    base.values.append(FacetValue("error_name", "Set by hand", "keyword", rule_id="other"))
    named = {"error_name": Dictionary(1, {"E1": "Disk full"})}
    res = apply_dictionaries(base, [_rule()], named, limit=64)
    assert [v.value for v in res.values if v.field == "error_name"] == ["Set by hand"]


# ---- the statement ----


class _Client:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, params))
        return self.rows


CATALOG: dict[str, Any] = {
    "org": "acme",
    "namespace": "eng",
    "dataset_id": "t1",
    "snapshot_id": 77,
    "schema": json.dumps([
        ds.DatasetColumn("code", "string", "string", "s1").to_dict(),
        ds.DatasetColumn("name", "string", "string", "s2").to_dict(),
        ds.DatasetColumn("added", "date", "date", "t1").to_dict(),
    ]),
}  # fmt: skip


def test_the_lookup_sends_its_slots_as_identifiers_in_one_keyed_read() -> None:
    ch = _Client([{"k": "E1", "v": "Disk full"}])
    got = asyncio.run(datasets_store.lookup(CATALOG, "s1", "s2", ["E1", "E9"], ch=ch))  # type: ignore[arg-type]
    assert got == {"E1": "Disk full"}
    ((sql, params),) = ch.sent
    assert "{key:Identifier}" in sql and "{value:Identifier}" in sql and "s1" not in sql
    # A code two rows hold names the first row's value at every read.
    assert "ORDER BY row_id LIMIT 1 BY k" in sql
    assert (params["key"], params["value"], params["snap"]) == ("s1", "s2", 77)
    assert params["keys"] == ["E1", "E9"]


def test_a_row_whose_value_cell_is_empty_names_nothing() -> None:
    """An empty cell is NULL, which would read as the text "None": the statement passes
    over such a row, so the code's first row with a name gives it, and a code no row
    names stays unnamed."""
    ch = _Client([{"k": "E1", "v": "Disk full"}])
    got = asyncio.run(datasets_store.lookup(CATALOG, "s1", "s2", ["E1", "E2"], ch=ch))  # type: ignore[arg-type]
    assert got == {"E1": "Disk full"}
    ((sql, _),) = ch.sent
    assert "AND {value:Identifier} IS NOT NULL ORDER BY row_id LIMIT 1 BY k" in sql


def test_a_slot_outside_the_slot_columns_is_refused_before_any_statement() -> None:
    ch = _Client([])
    with pytest.raises(ValueError, match="slot"):
        asyncio.run(datasets_store.lookup(CATALOG, "s1; DROP", "s2", ["E1"], ch=ch))  # type: ignore[arg-type]
    assert asyncio.run(datasets_store.lookup(CATALOG, "s1", "s2", [], ch=ch)) == {}  # type: ignore[arg-type]
    assert ch.sent == []


def test_the_version_read_for_every_reader_leaves_out_a_document_with_a_removal_entry() -> None:
    for every_reader in (False, True):
        ch = _Client([{"source_uri": DATASET, "version": 3}])
        got = asyncio.run(
            documents_store.live_versions(
                "acme",
                "eng",
                [DATASET],
                every_reader=every_reader,
                ch=ch,  # type: ignore[arg-type]
            )
        )
        assert got == {DATASET: 3}
        ((sql, _),) = ch.sent
        assert ("AND empty(reach_removed)" in sql) is every_reader
        assert "superseded_at IS NULL" in sql


def test_only_a_text_or_number_column_is_read() -> None:
    served = facet_dictionaries.ServedCatalog.of(CATALOG)
    assert served.slots == {"code": "s1", "name": "s2"}
    assert served.snapshot == 77


# ---- a wave's lookups ----

# The live version of the dataset's document, and the documents that carry a removal entry.
LIVE: dict[str, Any] = {"version": 3, "removed": set()}


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """The dataset is served at the document version `LIVE` holds, 3, unless `LIVE` lists
    its document as one that carries a removal entry; every read is recorded."""
    calls: list[tuple[str, Any]] = []
    facet_dictionaries._CATALOGS.clear()
    facet_dictionaries._NAMES.clear()

    async def fresh(org: str, ns: str, uris: list[str]) -> list[str]:
        calls.append(("served", tuple(uris)))
        return uris

    async def versions(
        org: str, ns: str, uris: list[str], *, every_reader: bool = False
    ) -> dict[str, int]:
        calls.append(("versions", every_reader))
        return {u: LIVE["version"] for u in uris if not (every_reader and u in LIVE["removed"])}

    async def at_version(org: str, ns: str, uri: str, v: int, **kw: Any) -> list[dict[str, Any]]:
        calls.append(("catalog", kw["dataset_id"]))
        return [CATALOG] if kw["dataset_id"] == "t1" else []

    async def lookup(catalog: Any, key: str, value: str, keys: list[str]) -> dict[str, str]:
        calls.append(("lookup", tuple(keys)))
        return {k: f"name of {k}" for k in keys if k != "E9"}

    monkeypatch.setattr(facet_dictionaries.copy_freshness, "served", fresh)
    monkeypatch.setattr(facet_dictionaries.documents_store, "live_versions", versions)
    monkeypatch.setattr(facet_dictionaries.datasets_store, "at_version", at_version)
    monkeypatch.setattr(facet_dictionaries.datasets_store, "lookup", lookup)
    monkeypatch.setitem(LIVE, "version", 3)
    monkeypatch.setitem(LIVE, "removed", set())
    return calls


def test_one_read_names_every_rules_codes_and_a_second_wave_reads_only_the_live_version(
    served: list[tuple[str, Any]],
) -> None:
    needs = [
        facet_dictionaries.need(_rule(), ["E1", "E9"]),
        facet_dictionaries.need(_rule(id="again", field="again"), ["E2"]),
    ]
    got = asyncio.run(facet_dictionaries.lookup_many("acme", "eng", needs))
    key = facet_dictionaries.need_key(_rule())
    assert got[key] == Dictionary(77, {"E1": "name of E1", "E2": "name of E2", "E9": None})
    assert [c for c in served if c[0] == "lookup"] == [("lookup", ("E1", "E2", "E9"))]
    served.clear()
    again = asyncio.run(facet_dictionaries.lookup_many("acme", "eng", needs))
    # the live version is read again; the catalog and the names are not
    assert again == got and served == [("served", (DATASET,)), ("versions", True)]


def test_a_new_document_version_is_read_at_the_next_ask_whatever_the_cache_holds(
    served: list[tuple[str, Any]],
) -> None:
    needs = [facet_dictionaries.need(_rule(), ["E1"])]
    asyncio.run(facet_dictionaries.lookup_many("acme", "eng", needs))
    LIVE["version"] = 4
    served.clear()
    asyncio.run(facet_dictionaries.lookup_many("acme", "eng", needs))
    assert ("catalog", "t1") in served


def test_a_dataset_whose_document_carries_a_removal_entry_names_nothing_once_cached(
    served: list[tuple[str, Any]],
) -> None:
    """A name is served to every reader of the item that holds its code: a document some
    reader of the namespace may not read names no code, and a catalog cached while it
    carried none answers nothing once it does."""
    needs = [facet_dictionaries.need(_rule(), ["E1"])]
    key = facet_dictionaries.need_key(_rule())
    assert asyncio.run(facet_dictionaries.lookup_many("acme", "eng", needs))[key] is not None
    LIVE["removed"].add(DATASET)
    served.clear()
    assert asyncio.run(facet_dictionaries.lookup_many("acme", "eng", needs)) == {key: None}
    assert [c[0] for c in served] == ["served", "versions"]
    catalogs = asyncio.run(facet_dictionaries.served_catalogs("acme", "eng", [(DATASET, "t1")]))
    assert catalogs == {(DATASET, "t1"): None}


def test_a_dataset_with_no_served_snapshot_or_no_such_column_names_nothing(
    served: list[tuple[str, Any]],
) -> None:
    gone = _rule(rule={**NAMED["rule"], "dataset_id": "t2"})
    dated = _rule(rule={**NAMED["rule"], "value_column": "added"})
    needs = [facet_dictionaries.need(r, ["E1"]) for r in (gone, dated)]
    got = asyncio.run(facet_dictionaries.lookup_many("acme", "eng", needs))
    assert got == {
        facet_dictionaries.need_key(gone): None,
        facet_dictionaries.need_key(dated): None,
    }
    assert not [c for c in served if c[0] == "lookup"]


def test_a_dataset_with_no_served_snapshot_is_read_again_at_the_next_ask(
    served: list[tuple[str, Any]],
) -> None:
    gone = [facet_dictionaries.need(_rule(rule={**NAMED["rule"], "dataset_id": "t2"}), ["E1"])]
    for _ in range(2):
        served.clear()
        assert list(asyncio.run(facet_dictionaries.lookup_many("acme", "eng", gone)).values()) == [
            None
        ]
        assert ("catalog", "t2") in served


def test_a_slot_a_later_build_adds_reads_as_no_column(
    served: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A schema a build with more slot columns wrote names a slot this build's statement
    refuses: its column is left out of the catalog, so its rule names nothing rather
    than failing every wave of the source."""
    later = ds.DatasetColumn("name", "string", "string", f"s{ds.SLOTS['s'] + 1}").to_dict()
    schema = [ds.DatasetColumn("code", "string", "string", "s1").to_dict(), later]
    catalog = {**CATALOG, "schema": json.dumps(schema)}
    assert facet_dictionaries.ServedCatalog.of(catalog).slots == {"code": "s1"}

    async def at_version(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [catalog]

    monkeypatch.setattr(facet_dictionaries.datasets_store, "at_version", at_version)
    needs = [facet_dictionaries.need(_rule(), ["E1"])]
    got = asyncio.run(facet_dictionaries.lookup_many("acme", "eng", needs))
    assert got == {facet_dictionaries.need_key(_rule()): None}
    assert not [c for c in served if c[0] == "lookup"]


def test_a_rule_whose_input_holds_no_code_reads_no_dataset(
    served: list[tuple[str, Any]],
) -> None:
    gone = _rule(rule={**NAMED["rule"], "dataset_id": "t2"})
    needs = [facet_dictionaries.need(gone, []), facet_dictionaries.need(_rule(), [])]
    assert asyncio.run(facet_dictionaries.lookup_many("acme", "eng", needs)) == {}
    assert served == []
