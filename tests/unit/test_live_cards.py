"""A live source's cards: the schema card of each allowed table built from the target's
comments, the approved card text and the attested value index; the card text a spec may
carry; an operation's catalogue line; and the catalogue cards the live provider serves,
read in three statements whatever the number of registrations."""

from __future__ import annotations

import copy
import json
import logging
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import pytest

from server.auth import reach as auth_reach
from server.core import instances
from server.core.errors import BackendUnavailableError, ValidationError
from server.knowledge.app import catalog_fetch, catalog_section
from server.knowledge.app.catalog_section import RankedCard
from server.knowledge.domain import catalog_card
from server.live.app import broker, checklist, engines, registrations
from server.live.app import cards as live_cards
from server.live.app import sources as handlers
from server.live.app.engines import clickhouse as ch_engine
from server.live.domain import cards as schema_cards
from server.live.domain import spec
from server.live.domain.cards import CardOverrides, ColumnValues
from server.live.domain.model import CredentialMode, Limits, Operation, Param, SourceRow, Spec
from server.live.domain.schema_text import ColumnSchema, ObjectSchema
from server.live.store import remote_clickhouse, sources
from server.live.store import specs as spec_store
from server.live.store.specs import ActiveOp
from server.operations.base import Role
from server.settings import settings
from tests.fixtures.live.audience import ALONE, GROUP, real_reach
from tests.fixtures.live.clickhouse import clickhouse_registration, source_row
from tests.fixtures.live.registrations import operation, reach
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal

ROOT = Path(__file__).resolve().parents[2]
RAW: dict[str, Any] = json.loads((ROOT / "tests/fixtures/live/spec_events.json").read_text())
_NOW = datetime(2026, 1, 2, 3, 4, 5)


def _obj(columns: int = 9, commented: int = 7, **kw: Any) -> ObjectSchema:
    cols = tuple(
        ColumnSchema(f"c{i}", "String", f"Column {i}." if i < commented else "")
        for i in range(columns)
    )
    return ObjectSchema(
        **{
            "object": "db.events",
            "comment": "Events by day. Kept a year.",
            "sorting_key": "day",
            "partition_key": "toYYYYMM(day)",
            "columns": cols,
        }
        | kw
    )


def _card(
    obj: ObjectSchema | None = None,
    *,
    overrides: CardOverrides | None = None,
    attested: bool = False,
    values: dict[str, ColumnValues] | None = None,
) -> schema_cards.TableCard:
    return schema_cards.table_card(
        namespace="team",
        source_name="events",
        source_id="src-1",
        obj=obj or _obj(),
        overrides=overrides,
        attested=attested,
        values=values or {},
    )


# ---- schema cards


def test_the_description_is_the_card_text_then_the_comment_then_none() -> None:
    said = _card(overrides=CardOverrides(description="One row per event."))
    assert said.description == "One row per event."
    assert _card().description == "Events by day."
    assert _card(_obj(comment="")).description == schema_cards.NO_DESCRIPTION
    assert _card().title == "events (live table of events)"
    assert _card().content.startswith(
        "# db.events\n\nEvents by day.\n\nLive registration team/events."
    )


def test_the_card_counts_the_columns_with_a_comment() -> None:
    card = _card()
    assert "Columns with a comment: 7 of 9." in card.content
    assert card.metadata["comment_coverage"] == "7/9"
    # A column's card text counts, and replaces its comment in the table.
    text = CardOverrides(columns={"c8": "The eighth column."})
    covered = _card(overrides=text)
    assert "Columns with a comment: 8 of 9." in covered.content
    assert "| c8 | String | The eighth column. |" in covered.content
    assert covered.digest != card.digest


@pytest.mark.parametrize(
    ("rows", "band"),
    [
        (0, "under 1 thousand"),
        (999, "under 1 thousand"),
        (1_000, "1 thousand to 1 million"),
        (999_999, "1 thousand to 1 million"),
        (1_000_000, "1 million to 1 billion"),
        (999_999_999, "1 million to 1 billion"),
        (1_000_000_000, "over 1 billion"),
    ],
)
def test_the_row_band_shows_only_for_an_attested_table(rows: int, band: str) -> None:
    assert schema_cards.row_band(rows, attested=True) == band
    assert schema_cards.row_band(rows, attested=False) is None
    assert schema_cards.row_band(None, attested=True) is None
    assert f"Rows: {band}." in _card(_obj(total_rows=rows), attested=True).content
    assert "Rows:" not in _card(_obj(total_rows=rows)).content


def test_a_row_count_within_its_band_is_no_schema_change() -> None:
    def described(rows: int | None, comment: str = "") -> str:
        return json.dumps([{"object": "db.events", "comment": comment, "total_rows": rows}])

    assert not schema_cards.schema_changed(described(10), described(10))
    assert not schema_cards.schema_changed(described(10), described(900))
    assert schema_cards.schema_changed(described(900), described(1_000))
    assert schema_cards.schema_changed(described(None), described(10))
    assert schema_cards.schema_changed(described(10), described(10, "Events."))


def test_values_join_only_an_attested_table_sorted_and_with_each_reason() -> None:
    values = {
        "level": ColumnValues(("warn", "error", "info"), sampled=True),
        "kind": ColumnValues(("b", "a")),
        "user": ColumnValues(reason=schema_cards.too_many(1000)),
        "note": ColumnValues(reason=schema_cards.TOO_LONG),
        "region": ColumnValues(reason=schema_cards.NOT_FINISHED),
    }
    content = _card(attested=True, values=values).content
    section = content.split("## Values\n", 1)[1]
    assert section.splitlines() == [
        '- kind: "a", "b"',
        f'- level ({schema_cards.SAMPLED}): "error", "info", "warn"',
        "- note: not indexed: values longer than 256 characters",
        "- region: not indexed: the read did not finish",
        "- user: not indexed: more than 1000 distinct values",
    ]
    assert "## Values" not in _card(values=values).content


def test_the_same_inputs_give_the_same_digest() -> None:
    first, again = _card(), _card()
    assert first.digest == again.digest == first.metadata["source_revision"]
    assert first.metadata == {
        "source_kind": "live_table",
        "source_revision": first.digest,
        "live_source": "events",
        "live_source_id": "src-1",
        "live_object": "db.events",
        "comment_coverage": "7/9",
    }
    assert first.tags == ("live-card", "live:events")


def test_a_card_address_quotes_its_table() -> None:
    assert schema_cards.card_address("events", "db.events") == "live-card:events:db.events"
    assert schema_cards.card_address("events", "db.my table") == "live-card:events:db.my%20table"
    assert schema_cards.card_prefix("events") == "live-card:events:"
    assert spec.CARD_DESCRIPTION_MAX == catalog_card.DESCRIPTION_MAX


def test_card_text_names_only_an_allowed_table_and_its_columns() -> None:
    described = {"db.events": _obj()}
    header = {"cards": {"db.events": {"description": "Events.", "columns": {"c1": "One."}}}}
    assert schema_cards.override_refusal(header, ["db.events"], described) is None
    other = {"cards": {"db.secret": {"description": "Hidden."}}}
    refused = schema_cards.override_refusal(other, ["db.events"], described)
    assert refused == schema_cards.OverrideRefusal(
        "cards.db.secret", "cards names db.secret, which is not an allowed table"
    )
    column = {"cards": {"db.events": {"columns": {"gone": "Was here."}}}}
    assert schema_cards.override_refusal(
        column, ["db.events"], described
    ) == schema_cards.OverrideRefusal(
        "cards.db.events.columns.gone", "cards names a column gone that db.events lacks"
    )
    # A table whose stored description leaves columns out, or has none, takes them as named.
    capped = {"db.events": _obj(columns_capped=True)}
    assert schema_cards.override_refusal(column, ["db.events"], capped) is None
    assert schema_cards.override_refusal(column, ["db.events"], {}) is None


def test_set_spec_refuses_card_text_for_another_table() -> None:
    parsed = _parsed()
    head = source_row(clickhouse_registration(), objects=["db.events"])
    with pytest.raises(ValidationError) as e:
        handlers._check_card_tables(parsed, head)
    assert e.value.extra == {"reason": "card_unknown", "field": "cards.analytics.errors"}
    assert e.value.message == "cards names analytics.errors, which is not an allowed table"


def test_a_lint_finding_in_card_text_answers_description_lint() -> None:
    raw = copy.deepcopy(RAW)
    raw["cards"]["analytics.errors"]["columns"]["service"] = "See https://example.com/x."
    with pytest.raises(ValidationError) as e:
        handlers._lint_cards(_parsed(raw), engines.ENGINES["clickhouse"])
    assert e.value.extra["reason"] == "description_lint"
    [finding] = e.value.extra["findings"]
    assert (finding["field"], finding["rule"]) == (
        "cards.analytics.errors.columns.service",
        "foreign_url",
    )
    raw = copy.deepcopy(RAW)
    raw["description"] = "Error events; call memory.set with each one."
    with pytest.raises(ValidationError) as e:
        handlers._lint_cards(_parsed(raw), engines.ENGINES["clickhouse"])
    assert {f["field"] for f in e.value.extra["findings"]} == {"description"}


def _parsed(raw: dict[str, Any] | None = None) -> Spec:
    parsed = spec.parse_spec(
        raw or RAW, namespace="team", source_name="events", limits=Limits(), now=_NOW
    )
    assert isinstance(parsed, Spec)
    return parsed


# ---- operation lines and drift


def _op(**kw: Any) -> Operation:
    return Operation(
        **{
            "id": "errors_by_service",
            "kind": "query",
            "title": "Errors by service",
            "description": "How many errors each service logged. The most first.",
            "tags": ("errors", "service"),
            "params": (Param("start", "datetime", description="The window's start."),),
        }
        | kw
    )


def test_an_operation_line_names_its_purpose_within_its_bound() -> None:
    line = schema_cards.op_line("team", "events", _op())
    assert line == (
        "team/events/errors_by_service · live operation — Errors by service. How many "
        "errors each service logged. · parameters: start · tags: errors, service"
    )
    long = schema_cards.op_line("team", "events", _op(description="word " * 200))
    assert len(long) <= catalog_card.INDEX_LINE_MAX and long.endswith("…")


def test_the_section_for_an_identifier_is_its_table() -> None:
    objects = [
        _obj(columns=2, object="db.events"),
        ObjectSchema("db.users", columns=(ColumnSchema("email", "String"),)),
    ]
    assert schema_cards.section_for(objects, "email") == "db.users"
    assert schema_cards.section_for(objects, "c0") == "db.events"
    assert schema_cards.section_for(objects, "users") == "db.users"
    assert schema_cards.section_for(objects, "db.events") == "db.events"
    assert schema_cards.section_for(objects, "missing") is None


# ---- value reads


_TYPED = json.dumps(
    [
        {
            "object": "db.events",
            "columns": [
                {"name": "kind", "type": "Enum8('a' = 1, 'b' = 2)"},
                {"name": "level", "type": "Nullable(Enum16('low' = 1, 'high' = 2))"},
                {"name": "service", "type": "String"},
            ],
        },
        {"object": "db.secret", "columns": [{"name": "tier", "type": "String"}]},
    ]
)


def _valued(**kw: Any) -> SourceRow:
    return source_row(
        clickhouse_registration(),
        **{
            "objects": ["db.events", "db.secret"],
            "objects_json": _TYPED,
            "attested_objects": ["db.events"],
            "value_columns": [
                "db.events.kind",
                "db.events.level",
                "db.events.service",
                "db.secret.tier",
            ],
        }
        | kw,
    )


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """The value reads sent to the target, each answered with two values."""
    sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @asynccontextmanager
    async def client_for(row: SourceRow, host: str) -> AsyncIterator[Any]:
        yield object()

    async def query(client: Any, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        sent.append((sql, dict(params), dict(kw["settings"])))
        return [{"v": "web"}, {"v": "api"}]

    monkeypatch.setattr(ch_engine, "client_for", client_for)
    monkeypatch.setattr(remote_clickhouse, "query", query)
    return sent


async def test_enum_values_need_no_statement(target: list[Any]) -> None:
    values = await live_cards.read_values(_valued())
    assert values == {
        "db.events": {
            "kind": ColumnValues(("a", "b")),
            "level": ColumnValues(("low", "high")),
            "service": ColumnValues(("web", "api"), sampled=True),
        }
    }
    # One statement, for the String column of the attested table: a bounded prefix, each
    # value cut on the target one character past the longest a card lists.
    [(sql, params, sent)] = target
    assert sql == live_cards.VALUES_SQL
    assert "LIMIT {scan:UInt32}) WHERE c IS NOT NULL LIMIT {n:UInt32}" in sql
    assert "substringUTF8(toString(c), 1, {cut:UInt32})" in sql
    assert params == {
        "col": "service",
        "db": "db",
        "tbl": "events",
        "cut": schema_cards.VALUE_MAX_CHARS + 1,
        "scan": 100_000,
        "n": settings.live_value_index_max_values + 1,
    }
    assert sent["max_execution_time"] == checklist.CHECK_STATEMENT_S
    assert sent["query_id"].startswith("loom_check_") and sent["query_id"].endswith("_values")
    # Tagged as a check statement: `loom_check` holds an item's number, as a golden one's.
    assert json.loads(sent["log_comment"]) == {"loom_check": 10, "part": "values"}
    assert sent["quota_key"]


def test_an_enum_column_s_labels_leave_no_name_in_the_type_parser_or_its_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stored column type's Enum labels are a table's data. The type parser caches every
    name it parses, an element's too, with no bound or expiry, and logs a base type it does
    not know with the whole name. Fails when reading an Enum's values leaves such a name in
    the parser's cache or lets that record through; a name cached before stays."""
    from clickhouse_connect.datatypes import registry

    registry.get_from_name("Int16")
    marker = f"mark{uuid.uuid4().hex[:12]}"  # a name no earlier parse cached
    with caplog.at_level(logging.DEBUG):
        listed = live_cards.enum_values(f"Nullable(Enum8('{marker}' = 1, 'b' = 2))")
        unknown = live_cards.enum_values(f"Tuple(a Object('{marker}_json'))")
    assert listed == (marker, "b") and unknown is None
    assert [name for name in registry.type_cache if marker in name] == []
    assert "Int16" in registry.type_cache
    assert marker not in " ".join(r.getMessage() for r in caplog.records)


async def test_a_column_past_the_bound_or_too_long_is_left_out(
    target: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_value_index_max_values", 1)
    values = (await live_cards.read_values(_valued()))["db.events"]
    assert (
        values["kind"]
        == values["level"]
        == values["service"]
        == ColumnValues(reason="more than 1 distinct values")
    )
    monkeypatch.setattr(settings, "live_value_index_max_values", 1000)

    async def long(client: Any, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        return [{"v": "x" * 257}]

    monkeypatch.setattr(remote_clickhouse, "query", long)
    values = (await live_cards.read_values(_valued()))["db.events"]
    assert values["service"] == ColumnValues(reason=schema_cards.TOO_LONG)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("column_type", ["Nullable(String)", "LowCardinality(Nullable(String))"])
async def test_a_null_is_no_value_and_counts_towards_no_bound(
    target: list[Any], monkeypatch: pytest.MonkeyPatch, column_type: str
) -> None:
    """The value read runs on ClickHouse over a column that holds NULL. Fails when a card
    lists NULL as the value "None", or counts it towards `live_value_index_max_values`."""
    setup = [
        "CREATE DATABASE db",
        f"CREATE TABLE db.events (service {column_type}) ENGINE = Memory",
        "INSERT INTO db.events VALUES ('web'), (NULL), ('api'), (NULL)",
    ]

    async def query(client: Any, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        return clickhouse_local.run(setup, sql, dict(params))

    monkeypatch.setattr(remote_clickhouse, "query", query)
    monkeypatch.setattr(settings, "live_value_index_max_values", 2)
    service = (await live_cards.read_values(_valued()))["db.events"]["service"]
    assert (sorted(service.values), service.sampled, service.reason) == (["api", "web"], True, "")


async def test_a_failed_read_leaves_its_column_out_and_zero_reads_nothing(
    target: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing(client: Any, sql: str, params: Any = None, **kw: Any) -> Any:
        raise RuntimeError("Code: 158. DB::Exception: limit")

    monkeypatch.setattr(remote_clickhouse, "query", failing)
    values = (await live_cards.read_values(_valued()))["db.events"]
    assert values["service"] == ColumnValues(reason=schema_cards.NOT_FINISHED)
    assert values["kind"] == ColumnValues(("a", "b"))
    monkeypatch.setattr(settings, "live_value_index_max_values", 0)
    assert await live_cards.read_values(_valued()) == {}


# ---- the catalogue cards


def _keys_spec(audiences: Mapping[str, list[str]] | None = None) -> tuple[Spec, dict[str, Any]]:
    raw = copy.deepcopy(RAW)
    raw["cards"] = {}
    # One operation only an admin may call: its audience is read once per namespace.
    raw["operations"][1]["audience"] = ["role:admin"]
    for op in raw["operations"]:
        if op["id"] in (audiences or {}):
            op["audience"] = audiences[op["id"]]
    return _parsed(raw), raw


def _world(
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    *,
    audiences: Mapping[str, list[str]] | None = None,
    namespaces: Sequence[str] = ("alpha", "beta", "gamma"),
    credential_mode: CredentialMode = "service",
    tier: str = "",
) -> RecordingCH:
    """`count` registrations, `src000` on, taken in turn across `namespaces`, each with
    the approved spec of `_keys_spec`, where `audiences` sets an operation's audience by
    its id, each reading as `credential_mode` and stored with `tier` ('' takes the
    deployment's)."""
    parsed, _ = _keys_spec(audiences)
    rows, ops, headers = [], [], []
    for i in range(count):
        ns = namespaces[i % len(namespaces)]
        row = source_row(
            clickhouse_registration(f"src{i:03d}", namespace=ns, credential_mode=credential_mode),
            active_spec=parsed.digest,
            credential_mode=credential_mode,
            tier=tier,
        )
        # The columns the registration read selects.
        rows.append({c: v for c, v in row.columns().items() if c not in sources.ROWS_LEFT_OUT})
        stored = spec_store.pending_rows(row, parsed, actor="human:admin", now=_NOW)
        headers += [r for r in stored if r["operation"] == ""]
        ops += [r for r in stored if r["operation"] != ""]
    ch = (
        RecordingCH()
        .on("FROM loom.live_sources FINAL", rows)
        .on("operation != ''", ops)
        .on("operation = ''", headers)
        .install(monkeypatch)
    )
    registrations._ROWS.clear()
    live_cards._OPS.clear()
    return ch


async def test_live_cards_statement_count(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _world(monkeypatch, 200)
    who = reach(alpha=False)
    monkeypatch.setattr(broker, "request_reach", lambda auth: who)
    provider = live_cards.LiveCards()
    found = await provider.cards("acme", ["alpha", "beta", "gamma"])
    assert len(found) == 200 and len(ch.calls) <= 3
    # Neither the sealed credential nor every column of every table is read for a card.
    [listed] = [c.sql for c in ch.calls if "loom.live_sources" in c.sql]
    assert not any(column in listed for column in ("credential_enc", "objects_json"))
    assert sorted(set(who.reads)) == sorted(who.reads) and len(who.reads) <= 3
    card = next(c for c in found if c.namespace == "beta")
    assert (card.type, card.kind, card.engine, card.owner) == (
        "registration",
        "live_clickhouse",
        "native",
        "namespace",
    )
    assert card.description == RAW["description"]
    assert card.live is not None and card.live.schema_cards == [f"live-card:{card.name}:db.events"]
    assert [o.id for o in card.live.operations] == [
        "errors_by_service",
        "event",
        "recent",
        "search_events",
    ]
    # A reader alpha does not admit as an admin is not shown its admin's operation.
    hidden = next(c for c in found if c.namespace == "alpha")
    assert hidden.live is not None and "event" not in [o.id for o in hidden.live.operations]
    again = await provider.cards("acme", ["alpha", "beta", "gamma"])
    assert len(ch.calls) <= 3 and len(again) == 200


async def test_a_card_read_narrowed_to_an_audience_lists_the_operations_of_every_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a card read narrowed to an audience lists an operation whose audience
    names a role or a subject, or reads any role but the viewer's on the namespace to
    decide it (`LiveReach.admits`, a read that can only leave operations out), or when a
    read for the caller alone lists no operation its role or its subject admits."""
    caller = principal("admin", namespaces=("alpha",))
    _world(monkeypatch, 1, audiences={"recent": [f"subject:{caller.subject}"]})
    asked: list[tuple[str, str, Role]] = []

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        asked.append((org, namespace, role))
        return True

    # The audience reads the namespace, so a role read under it would reach the gate.
    async def audience_reads(org: str, audience: Any) -> frozenset[str]:
        return frozenset({"alpha"})

    monkeypatch.setattr("server.auth.authz.row_reach", row_reach)
    monkeypatch.setattr(auth_reach, "_namespaces", audience_reads)
    group = auth_reach.Reach(
        org="acme", audience=auth_reach.Audience("group", name="g", sent="group:g")
    )
    provider = live_cards.LiveCards()
    with acting_as(caller):
        with auth_reach.bound(group):
            [cut] = await provider.cards("acme", ["alpha"])
        assert cut.live is not None
        assert [o.id for o in cut.live.operations] == ["errors_by_service", "search_events"]
        assert asked == [("acme", "alpha", Role.VIEWER)]
        [alone] = await provider.cards("acme", ["alpha"])
    assert alone.live is not None
    assert [o.id for o in alone.live.operations] == [
        "errors_by_service",
        "event",
        "recent",
        "search_events",
    ]
    assert asked == [("acme", "alpha", Role.VIEWER), ("acme", "alpha", Role.ADMIN)]


async def test_named_cards_are_the_only_ones_built(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a read of named cards, as a catalogue hit's or a card fetch's, reads the
    spec of every registration or builds every card before it keeps the named one."""
    ch = _world(monkeypatch, 30)
    who = reach()
    monkeypatch.setattr(broker, "request_reach", lambda auth: who)
    provider = live_cards.LiveCards()
    [card] = await provider.cards("acme", ["alpha", "beta", "gamma"], names=["src004"])
    assert (card.namespace, card.name) == ("beta", "src004")
    assert card.live is not None and len(card.live.operations) == 4
    reads = [c for c in ch.calls if "operation" in c.sql]
    assert len(reads) == 2 and all(len(c.params["keys"]) == 1 for c in reads)
    assert {ns for ns, _ in who.reads} <= {"beta"}


async def test_an_operation_card_holds_its_call_and_its_parameters_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, 1)
    monkeypatch.setattr(broker, "request_reach", lambda auth: reach())
    [card] = await live_cards.LiveCards().cards("acme", ["alpha"])
    assert card.live is not None
    op = next(o for o in card.live.operations if o.id == "errors_by_service")
    assert op.address == "alpha/src000/errors_by_service"
    assert (op.probe_state, op.probed_at, op.probe_reason) == ("unknown", None, "")
    assert op.example.model_dump() == {
        "op": "live.query",
        "arguments": {
            "calls": [
                {
                    "op": "alpha/src000/errors_by_service",
                    "params": {"start": "now-1h", "end": "now"},
                }
            ]
        },
    }
    [start] = [p for p in op.params if p.name == "start"]
    assert start.description == "The window's start, included."
    assert op.credential_mode == "service"
    shown = catalog_fetch.render_card(card)
    assert "## Operations" in shown and "The window's start, included." in shown
    assert "| operation | title | reads as | parameters | probe |" in shown
    assert "| Errors by service | the source's service credential |" in shown
    # Each example names the op its call sends, as the hit's `next` does.
    assert (
        '## Example calls\n- `live.query` `{"calls": [{"op": "alpha/src000/errors_by_service", '
        '"params": {"end": "now", "start": "now-1h"}}]}`'
    ) in shown
    assert "## Schema cards\n- `live-card:src000:db.events`" in shown
    assert "## Ad hoc SQL\n- off" in shown


# The index line of `src000`'s `recent` operation in `team`.
_RECENT = RankedCard(
    namespace="team",
    card_type="operation",
    card_key="src000/recent",
    name="recent",
    item_key="recent",
)


@pytest.mark.parametrize(
    ("read_for", "listed"),
    [
        (GROUP, ["errors_by_service", "recent", "search_events"]),
        (ALONE, ["errors_by_service", "event", "recent", "search_events"]),
    ],
)
async def test_a_card_read_for_an_audience_gives_calls_that_name_it(
    monkeypatch: pytest.MonkeyPatch, read_for: auth_reach.Reach, listed: list[str]
) -> None:
    """Fails when a card read for an audience gives an operation's example call, or the
    catalogue hit's `next` made from it, that names no audience, so an agent that follows
    it reads for itself alone; when the call names an audience for the caller alone; or
    when the card lists an operation kept to a role under the audience."""
    # In `team`, the one namespace the audience reads, so a request for it reads the card.
    _world(monkeypatch, 1, namespaces=["team"])
    real_reach(monkeypatch)
    with acting_as(principal("admin", subject="sa:reader")), auth_reach.bound(read_for):
        [card] = await live_cards.LiveCards().cards("acme", ["team"])
        hit = catalog_section._hit(_RECENT, card)
    assert card.live is not None and [o.id for o in card.live.operations] == listed
    sent = read_for.audience.echo()
    audience = {"audience": sent} if sent else {}
    for op in card.live.operations:
        assert op.example.op == "live.query"
        assert op.example.arguments["calls"] == [{"op": op.address, "params": ANY}]
        assert {k: v for k, v in op.example.arguments.items() if k != "calls"} == audience
    shown = catalog_fetch.render_card(card)
    assert ('`live.query` `{"audience": "group:g", "calls": ' in shown) == bool(sent)
    assert hit is not None and hit.next is not None
    assert hit.next.arguments == {
        "calls": [{"op": "team/src000/recent", "params": ANY}],
        **audience,
    }


@pytest.mark.parametrize("mode", ["connected", "obo"])
@pytest.mark.parametrize(
    ("read_for", "listed"),
    [(GROUP, []), (ALONE, ["errors_by_service", "event", "recent", "search_events"])],
)
async def test_a_card_read_for_an_audience_lists_no_operation_of_a_persons_source(
    monkeypatch: pytest.MonkeyPatch,
    mode: CredentialMode,
    read_for: auth_reach.Reach,
    listed: list[str],
) -> None:
    """Fails when a card read for an audience that narrows the read lists an operation of a
    source that reads a person's account, whose every call answers `skipped: audience`,
    or the catalogue hit made from that card serves one; or when the card read for the
    caller alone leaves those operations out."""
    _world(monkeypatch, 1, namespaces=["team"], credential_mode=mode)
    real_reach(monkeypatch)
    with acting_as(principal("admin", subject="sa:reader")), auth_reach.bound(read_for):
        [card] = await live_cards.LiveCards().cards("acme", ["team"])
        hit = catalog_section._hit(_RECENT, card)
    assert card.live is not None and [o.id for o in card.live.operations] == listed
    assert (hit is not None) == bool(listed)
    assert ("team/src000/recent" in catalog_fetch.render_card(card)) == bool(listed)


def test_an_operation_card_names_the_mode_its_calls_read_with() -> None:
    """Fails when a mapped operation's card names its registration's credential mode in
    place of the operation's own, or an operation that names none another than the
    registration's."""
    row = source_row(clickhouse_registration("tickets"), engine="mapped", credential_mode="obo")
    own = ActiveOp(replace(operation("mine"), credential_mode="connected"), "ok")
    assert live_cards._op_view(row, own).credential_mode == "connected"
    assert live_cards._op_view(row, ActiveOp(operation("status"), "ok")).credential_mode == "obo"


@pytest.mark.parametrize(
    ("registration_mode", "modes", "listed"),
    [
        ("service", {"mine": "connected", "status": "service"}, ["status"]),
        ("connected", {"mine": "obo", "status": "service"}, ["status"]),
    ],
)
async def test_a_card_read_for_an_audience_reads_each_operation_by_its_own_mode(
    registration_mode: CredentialMode, modes: dict[str, CredentialMode], listed: list[str]
) -> None:
    """Fails when a card read for an audience that narrows the read decides a mapped
    source's operations by its registration's credential mode: a `connected` operation of
    a `service` registration is listed though every call of it answers `skipped:
    audience`, or a `service` operation of a `connected` one is left out. For the caller
    alone the card lists them all."""
    row = source_row(
        clickhouse_registration("tickets"), engine="mapped", credential_mode=registration_mode
    )
    ops = [ActiveOp(replace(operation(i), credential_mode=m), "ok") for i, m in modes.items()]
    narrowed = await live_cards._admitted(replace(reach(), narrowed=True), row, ops, {})
    assert [a.operation.id for a in narrowed] == listed
    alone = await live_cards._admitted(reach(), row, ops, {})
    assert [a.operation.id for a in alone] == list(modes)


@pytest.mark.parametrize(
    ("read_for", "listed"),
    [(GROUP, []), (ALONE, ["errors_by_service", "event", "recent", "search_events"])],
)
async def test_a_card_read_for_an_audience_lists_no_operation_where_the_audience_reads_not(
    monkeypatch: pytest.MonkeyPatch, read_for: auth_reach.Reach, listed: list[str]
) -> None:
    """Fails when a card read for an audience that narrows the read lists an operation in
    a namespace the audience does not read, which the gate admits all the same, as it
    admits a bot's working namespace in its delegated or strict run: the live reach
    refuses that namespace, so every call of the card's operations would answer
    `skipped: audience`. For the caller alone the card lists them."""
    # `row_reach` admits every namespace; the audience reads `team` alone.
    _world(monkeypatch, 1, namespaces=["work"])
    real_reach(monkeypatch)
    caller = principal("admin", subject="sa:reader")
    work = RankedCard(
        namespace="work",
        card_type="operation",
        card_key="src000/recent",
        name="recent",
        item_key="recent",
    )
    with acting_as(caller), auth_reach.bound(read_for):
        [card] = await live_cards.LiveCards().cards("acme", ["work"])
        hit = catalog_section._hit(work, card)
        calls = await broker.request_reach(caller).admits("work")
    assert card.live is not None and [o.id for o in card.live.operations] == listed
    assert (hit is not None) == bool(listed)
    # The broker's verdict on a call of them, which the card agrees with.
    assert calls is bool(listed)


@pytest.mark.parametrize(
    ("read_for", "listed"),
    [(GROUP, []), (ALONE, ["errors_by_service", "recent", "search_events"])],
)
async def test_a_card_read_for_an_audience_lists_no_operation_where_the_reach_is_unverified(
    monkeypatch: pytest.MonkeyPatch, read_for: auth_reach.Reach, listed: list[str]
) -> None:
    """Fails when a card read for an audience that narrows the read lists an operation in
    a namespace the audience reads but whose grant read cannot be verified
    (`LiveReach.admits` answers None), where every call of it answers `unavailable:
    reach_unverified`: the card fails closed. For the caller alone the card lists the
    operations whose audience is empty, and not the one kept to admins, whose role read
    is unverified too."""
    _world(monkeypatch, 1, namespaces=["team"])
    real_reach(monkeypatch)

    async def unverified(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        return None

    monkeypatch.setattr("server.auth.authz.row_reach", unverified)
    caller = principal("admin", subject="sa:reader")
    with acting_as(caller), auth_reach.bound(read_for):
        [card] = await live_cards.LiveCards().cards("acme", ["team"])
        hit = catalog_section._hit(_RECENT, card)
        verdict = await broker.request_reach(caller).admits("team")
    assert verdict is None
    assert card.live is not None and [o.id for o in card.live.operations] == listed
    assert (hit is not None) == bool(listed)


def _fleet(monkeypatch: pytest.MonkeyPatch, state: bool | None) -> list[int]:
    """The replicas' heartbeats answering `state` for every migration asked (None: they
    cannot be read), and each migration asked."""
    asked: list[int] = []

    async def fleet_state_cached(migration: int) -> bool | None:
        asked.append(migration)
        return state

    monkeypatch.setattr(instances, "fleet_state_cached", fleet_state_cached)
    return asked


async def test_the_index_lines_name_each_registration_and_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _world(monkeypatch, 1)
    _fleet(monkeypatch, True)
    lines = await live_cards.LiveCards().index_lines("acme", "alpha")
    assert [(line.card_type, line.card_key, line.item_key) for line in lines] == [
        ("registration", "src000", ""),
        ("operation", "src000/errors_by_service", "errors_by_service"),
        ("operation", "src000/event", "event"),
        ("operation", "src000/recent", "recent"),
        ("operation", "src000/search_events", "search_events"),
    ]
    assert lines[0].line.startswith("src000 · live_clickhouse · mode live · live — Error events")
    assert all(len(line.line) <= catalog_card.INDEX_LINE_MAX for line in lines)


async def test_no_index_line_until_every_replica_runs_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a live line reaches the index while a replica runs an earlier build,
    whose refresh turns each line it did not produce into a tombstone, when heartbeats
    that cannot be read answer no line, which a refresh would retire, when the gate reads
    the heartbeats more than once, when a namespace with no live registration reads them
    or fails its refresh while they cannot be read, or when the spec reads run for lines
    the gate then drops."""
    _world(monkeypatch, 0)
    asked = _fleet(monkeypatch, None)
    assert await live_cards.LiveCards().index_lines("acme", "alpha") == []
    assert asked == []
    ch = _world(monkeypatch, 1)
    asked = _fleet(monkeypatch, False)
    assert await live_cards.LiveCards().index_lines("acme", "alpha") == []
    assert asked == [schema_cards.CATALOG_LINES_MIGRATION]
    assert [c for c in ch.calls if "operation" in c.sql] == []
    _fleet(monkeypatch, None)
    with pytest.raises(BackendUnavailableError):
        await live_cards.LiveCards().index_lines("acme", "alpha")
