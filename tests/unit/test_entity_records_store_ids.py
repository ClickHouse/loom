"""The store id read of person records and the person kinds read, over clickhouse-local:
a store id finds the person keys of the served records of the asked kinds that one
origin keyed by it, the union over the kinds; a record with names only, another
origin's, another namespace's and one retired past the window give nothing; a `person`
record's key is looked up case-folded. The person kinds read keeps only the accepted
entity types whose spec marks people, and pages past the (namespace, kind) the page before
ended on, a boundary inside one namespace included; it and the read of a kind's namespaces
keep what a caller's scope admits."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.ch_params import none_of, one_of
from server.core.datetimes import naive_utc_now_ms
from server.identity.store import ontology
from server.memory.domain import entity_kinds as ek
from server.memory.domain.entity_kinds import EntitySpec
from server.memory.store import entity_records as store
from tests.unit import item_link_rows as rows
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG = "acme"
NS = "eng"
STREAM = "stream:chat"
SPEC = EntitySpec(
    key_pattern="[A-Za-z0-9]{2,20}",
    names=["name"],
    match_keys=[{"name": "email", "contact": True}],  # type: ignore[list-item]
    person=True,
)


def _row(
    kind: str,
    key: str,
    person_keys: list[str],
    *,
    ns: str = NS,
    origin: str = STREAM,
    retired_days: int | None = None,
) -> dict[str, Any]:
    now = naive_utc_now_ms()
    r = ek.record_input(ORG, kind, SPEC, key=key, names=["Ada"])
    row = store.record_row(
        ORG,
        ns,
        kind,
        origin,
        r,
        actor="process:entity-import",
        source_class="external",
        first_seen=now,
        now=now,
        version=1,
        digest="d",
    )
    row["person_keys"] = person_keys
    if retired_days is not None:
        row["state"] = "retired"
        row["retired_at"] = now - timedelta(days=retired_days)
    return row


async def _read(ch: KeptCH, kinds: list[str], ids: list[str], **kw: Any) -> Any:
    return await store.store_id_records(
        ORG,
        kw.get("ns", NS),
        kinds,
        ids,
        origin=kw.get("origin", STREAM),
        history_days=30,
        ch=ch,  # type: ignore[arg-type]
    )


async def test_a_store_id_finds_the_served_keys_of_its_origins_records(tmp_path: Path) -> None:
    ch = rows.kept(tmp_path, ddl("entity_records"))
    await rows.insert(
        ch,
        "loom.entity_records",
        [
            _row("employee", "U01ADA", ["k-ada-1"]),
            _row("member", "U01ADA", ["k-ada-2", "k-ada-1"]),
            _row("employee", "U02NAMES", []),
            _row("employee", "U03OTHER", ["k-other"], origin="catalog:hr/list"),
            _row("employee", "U04ELSE", ["k-else"], ns="ops"),
            _row("employee", "U05GONE", ["k-gone"], retired_days=90),
            _row("employee", "U06RECENT", ["k-recent"], retired_days=3),
            _row("person", "U07CASE", ["k-case"]),
        ],
    )
    ids = ["U01ADA", "U02NAMES", "U03OTHER", "U04ELSE", "U05GONE", "U06RECENT", "U07CASE"]
    got = await _read(ch, ["employee", "member", "person"], ids)
    assert got == {
        "U01ADA": ("k-ada-1", "k-ada-2"),
        "U06RECENT": ("k-recent",),
        "U07CASE": ("k-case",),
    }
    assert await _read(ch, ["employee"], ["U03OTHER"], origin="catalog:hr/list") == {
        "U03OTHER": ("k-other",)
    }
    assert await _read(ch, ["employee"], ["U04ELSE"], ns="ops") == {"U04ELSE": ("k-else",)}


async def test_no_kind_or_no_key_a_record_can_hold_reads_nothing(tmp_path: Path) -> None:
    ch = rows.kept(tmp_path, ddl("entity_records"))
    assert await _read(ch, [], ["U01ADA"]) == {}
    assert await _read(ch, ["employee"], ["", "a@example.com"]) == {}


async def test_the_person_kinds_read_keeps_the_accepted_types_marked_people(
    tmp_path: Path,
) -> None:
    ch = rows.kept(tmp_path, ddl("namespace_ontology"))
    person = json.dumps({"key_pattern": ".+", "person": True})
    other = json.dumps({"key_pattern": ".+"})
    base = {"org": ORG, "kind": "entity_type", "status": "accepted"}
    await rows.insert(
        ch,
        "loom.namespace_ontology",
        [
            {**base, "namespace": NS, "name": "employee", "entity_spec": person},
            {**base, "namespace": "ops", "name": "member", "entity_spec": person},
            {**base, "namespace": NS, "name": "service", "entity_spec": other},
            {**base, "namespace": NS, "name": "label", "entity_spec": ""},
            {**base, "namespace": NS, "name": "draft", "entity_spec": person, "status": "proposed"},
            {**base, "org": "other", "namespace": NS, "name": "staff", "entity_spec": person},
        ],
    )
    got = await ontology.person_kind_specs(ORG, limit=10, ch=ch)  # type: ignore[arg-type]
    assert got == [(NS, "employee", person), ("ops", "member", person)]
    assert await ontology.person_kind_specs(ORG, limit=1, ch=ch) == [(NS, "employee", person)]  # type: ignore[arg-type]


async def test_the_person_kinds_page_past_a_kind_and_both_reads_keep_a_scope(
    tmp_path: Path,
) -> None:
    """Fails when a page of the person kinds skips or repeats a kind of the namespace the
    page before ended in, or when a caller's scope, listed or hidden, lets a namespace
    past it."""
    ch = rows.kept(tmp_path, ddl("namespace_ontology"))
    person = json.dumps({"key_pattern": ".+", "person": True})
    base = {"org": ORG, "kind": "entity_type", "status": "accepted", "entity_spec": person}
    held = [("eng", "employee"), ("eng", "member"), ("eng", "staff"), ("ops", "employee")]
    held.append(("qa", "member"))
    await rows.insert(
        ch, "loom.namespace_ontology", [{**base, "namespace": n, "name": k} for n, k in held]
    )

    async def kinds(limit: int, after: tuple[str, str] | None, *scope: Any) -> list[Any]:
        got = await ontology.person_kind_specs(
            ORG,
            limit=limit,
            after=after,
            scope=scope[0] if scope else "",
            scope_params=scope[1] if scope else None,
            ch=ch,
        )
        return [(n, k) for n, k, _spec in got]

    assert await kinds(2, None) == held[:2]
    assert await kinds(2, ("eng", "member")) == held[2:4]
    assert await kinds(2, ("ops", "employee")) == held[4:]
    assert await kinds(10, ("eng", "employee")) == held[1:]
    assert await kinds(10, ("qa", "member")) == []
    listed, listed_params = one_of("namespace", ["eng", "qa"], "kind_reach")
    assert await kinds(10, ("eng", "member"), f" AND {listed}", listed_params) == [
        ("eng", "staff"),
        ("qa", "member"),
    ]

    async def namespaces(*scope: Any) -> list[str]:
        return await ontology.entity_kind_namespaces(
            ORG,
            "employee",
            limit=10,
            scope=scope[0] if scope else "",
            scope_params=scope[1] if scope else None,
            ch=ch,
        )

    hidden, hidden_params = none_of("namespace", ["eng"], "ns_hidden")
    assert await namespaces() == ["eng", "ops"]
    assert await namespaces(f" AND {listed}", listed_params) == ["eng"]
    assert await namespaces(f" AND {hidden}", hidden_params) == ["ops"]
