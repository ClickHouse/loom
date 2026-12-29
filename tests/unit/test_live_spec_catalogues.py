"""The entity catalogues a live source's spec declares: read around every engine's parser,
kept in the canonical form and the digest only when declared, refused with field paths,
stored in the header row and read back, read deployment-wide for the catalogue worker, and
compared by the diff an approval reads."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.catalogue_declaration import CatalogueDeclaration
from server.live.app import engines, sources
from server.live.domain import spec
from server.live.domain.model import Limits, Spec
from server.live.domain.spec import SpecRefusal
from server.live.store import specs as spec_store
from tests.fixtures.live.clickhouse import clickhouse_registration, source_row
from tests.unit.ch_fake import RecordingCH

ROOT = Path(__file__).resolve().parents[2]
RAW: dict[str, Any] = json.loads((ROOT / "tests/fixtures/live/spec_events.json").read_text())
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

# An operation a catalogue can run: no parameter.
SERVICES: dict[str, Any] = {
    "id": "services",
    "kind": "query",
    "title": "Services",
    "description": "Every service with its tier and region.",
    "sql": "SELECT service, tier, region FROM services",
    "params": [],
    "columns": [
        {"name": "service", "type": "String"},
        {"name": "tier", "type": "String"},
        {"name": "region", "type": "String"},
    ],
    "golden_params": {},
}
DECL: dict[str, Any] = {
    "operation": "services",
    "entity_kind": "service",
    "columns": {"key": "service", "names": ["service"], "attributes": {"tier": "tier"}},
    "partition_column": "region",
    "identity_attributes": ["tier"],
}


def _raw(*catalogues: dict[str, Any]) -> dict[str, Any]:
    raw = copy.deepcopy(RAW)
    raw["operations"].append(copy.deepcopy(SERVICES))
    if catalogues:
        raw["catalogues"] = [copy.deepcopy(c) for c in catalogues]
    return raw


def _parse(raw: dict[str, Any]) -> Spec | list[SpecRefusal]:
    return spec.with_catalogues(spec.parse_spec)(
        raw, namespace="ns", source_name="events", limits=Limits(), now=NOW
    )


def _spec(raw: dict[str, Any]) -> Spec:
    parsed = _parse(raw)
    assert isinstance(parsed, Spec), parsed
    return parsed


def _refusals(raw: dict[str, Any]) -> list[tuple[str, str, str]]:
    parsed = _parse(raw)
    assert isinstance(parsed, list), "the spec parsed"
    return [(r.field, r.rule, r.detail) for r in parsed]


# ---- parsing and the canonical form


def test_a_spec_without_catalogues_keeps_its_canonical_form_and_digest() -> None:
    """Fails when a spec approved before catalogues existed reads as another digest."""
    bare = _spec(_raw())
    assert spec.CATALOGUES not in spec.canonical(bare)
    assert spec.CATALOGUES not in bare.header
    empty = _spec({**_raw(), "catalogues": []})
    assert empty.digest == bare.digest
    assert spec.declarations(bare) == []


def test_declared_catalogues_are_sorted_into_the_header_and_the_digest() -> None:
    other = {**DECL, "operation": "event", "partition_column": None}
    parsed = _spec(_raw(DECL, other))
    held = parsed.header[spec.CATALOGUES]
    assert [d["operation"] for d in held] == ["event", "services"]
    # Every default is named, so the digest does not depend on what a writer left out.
    assert held[1]["columns"] == {
        "key": "service",
        "names": ["service"],
        "aliases": [],
        "match_keys": {},
        "attributes": {"tier": "tier"},
    }
    assert parsed.digest != _spec(_raw()).digest
    assert [d.operation for d in spec.declarations(parsed)] == ["event", "services"]
    # The order a writer sent them in is not another spec.
    assert _spec(_raw(other, DECL)).digest == parsed.digest


def test_the_canonical_form_round_trips_with_catalogues() -> None:
    parsed = _spec(_raw(DECL))
    form = spec.canonical(parsed)
    assert form[spec.CATALOGUES] == parsed.header[spec.CATALOGUES]
    assert _spec(form) == parsed
    assert spec.stored_spec(form, namespace="ns", source_name="events") == parsed


def test_a_changed_declaration_is_another_digest() -> None:
    moved = {**DECL, "partition_column": "tier"}
    assert _spec(_raw(moved)).digest != _spec(_raw(DECL)).digest


@pytest.mark.parametrize(
    ("catalogues", "refusal"),
    [
        (
            [{**DECL, "columns": {"key": "no spaces"}}],
            ("catalogues[0].columns.key", "shape", "string_pattern_mismatch"),
        ),
        ([{**DECL, "schedule": "hourly"}], ("catalogues[0].schedule", "shape", "extra_forbidden")),
        (
            [{**DECL, "operation": "Services"}],
            ("catalogues[0].operation", "shape", "string_pattern_mismatch"),
        ),
        ([DECL, DECL], ("catalogues[1].operation", "duplicate_id", "services")),
        ([{**DECL, "operation": f"op_{i}"} for i in range(9)], ("catalogues", "shape", "too_long")),
        ({"services": DECL}, ("catalogues", "shape", "list_type")),
    ],
)
def test_a_malformed_catalogue_is_refused_at_its_field_path(
    catalogues: Any, refusal: tuple[str, str, str]
) -> None:
    raw = _raw()
    raw["catalogues"] = catalogues
    assert refusal in _refusals(raw)


def test_catalogue_refusals_come_with_the_operations_refusals() -> None:
    """Fails when a spec with a broken operation hides its broken catalogue, or the
    reverse, so the writer fixes one and meets the other."""
    raw = _raw({**DECL, "columns": {"key": "no spaces"}})
    raw["operations"][0]["id"] = "Bad Id"
    found = _refusals(raw)
    assert any(f.startswith("catalogues[0]") for f, _, _ in found)
    assert any(f.startswith("operations[0]") for f, _, _ in found)


def test_a_stored_spec_serves_without_a_catalogue_this_build_cannot_read() -> None:
    """Fails when a declaration a later build wrote takes the whole spec, and with it every
    operation of the registration, offline, or the spec read without it passes for the
    approved one."""
    stored = _spec(_raw(DECL, {**DECL, "operation": "event"}))
    form = copy.deepcopy(spec.canonical(stored))
    form[spec.CATALOGUES][0]["schedule"] = "hourly"
    read = spec.stored_spec(form, namespace="ns", source_name="events")
    assert read is not None and read.operations == stored.operations
    assert [d.operation for d in spec.declarations(read)] == ["services"]
    assert read.digest != stored.digest
    form[spec.CATALOGUES] = form[spec.CATALOGUES][:1]
    bare = spec.stored_spec(form, namespace="ns", source_name="events")
    assert bare is not None and spec.CATALOGUES not in bare.header
    assert bare.digest == _spec(_raw()).digest


def test_catalogues_of_reads_a_document_without_them_as_none() -> None:
    assert spec.catalogues_of({}) == ([], [])
    assert spec.catalogues_of({"catalogues": None}) == ([], [])


def test_an_engine_parser_never_sees_the_catalogues() -> None:
    """Fails when the catalogues reach an engine's own parser: one that reads a closed
    document of its own refuses the key, and one that reads what it knows drops it."""
    seen: list[set[str]] = []

    def closed(raw: dict[str, Any], **options: Any) -> Spec | list[SpecRefusal]:
        seen.append(set(raw))
        if extra := sorted(set(raw) - {"description", "cards", "operations"}):
            return [SpecRefusal(extra[0], "shape", "extra_forbidden")]
        return spec.parse_spec(raw, **options)

    parse = spec.with_catalogues(closed)
    options: dict[str, Any] = {
        "namespace": "ns",
        "source_name": "events",
        "limits": Limits(),
        "now": NOW,
    }
    raw = {"description": "Services.", "operations": [SERVICES], "catalogues": [DECL]}
    parsed = parse(raw, **options)
    assert isinstance(parsed, Spec), parsed
    assert seen == [{"description", "operations"}]
    assert spec.declarations(parsed) == [CatalogueDeclaration.model_validate(DECL)]
    bare = closed({k: v for k, v in raw.items() if k != "catalogues"}, **options)
    assert isinstance(bare, Spec) and bare.digest != parsed.digest
    assert parse(spec.canonical(parsed), **options) == parsed
    # A refused document still names its broken catalogue.
    broken = parse({**raw, "operations": [], "catalogues": [{**DECL, "schedule": "x"}]}, **options)
    assert isinstance(broken, list)
    assert [r.field for r in broken][-1] == "catalogues[0].schedule"


# Each engine's minimal spec with one operation a catalogue can run: no parameter
# without a default.
_ENGINE_SPECS: dict[str, dict[str, Any]] = {
    "clickhouse": {"description": "Services.", "operations": [SERVICES]},
    "postgres": {
        "description": "Services of the example fleet, each with its tier.",
        "operations": [
            {
                "id": "services",
                "kind": "query",
                "title": "Services",
                "description": "Every service with its tier.",
                "sql": "SELECT service, tier FROM public.services",
                "params": [],
                "columns": [
                    {"name": "service", "type": "text"},
                    {"name": "tier", "type": "text"},
                ],
                "golden_params": {},
            }
        ],
    },
    "promql": {
        "description": "Request metrics of the example services.",
        "operations": [
            {
                "id": "services",
                "title": "Services",
                "description": "Whether each service is up.",
                "promql": "up",
                "query": "instant",
                "params": [{"name": "time", "type": "datetime"}],
                "columns": [
                    {"name": "metric", "type": "Map(String, String)"},
                    {"name": "ts", "type": "Float64"},
                    {"name": "value", "type": "String"},
                ],
                "golden_params": {},
            }
        ],
    },
    "mapped": {
        "live_ops": [
            {
                "name": "services",
                "description": "Every service with its tier and region.",
                "call": {"path": ["v1", "services"]},
                "parameters": {"type": "object", "properties": {}},
                "golden": {},
                "columns": [
                    {"name": "service", "path": "$.name"},
                    {"name": "tier", "path": "$.tier"},
                    {"name": "region", "path": "$.region"},
                ],
            }
        ]
    },
}


@pytest.mark.parametrize("engine", sorted(engines.ENGINES))
def test_every_engines_spec_keeps_a_declared_catalogue(engine: str) -> None:
    """Fails when the parser a handler reads for an engine drops `catalogues`: its
    approval would carry no catalogue line, no digest change and no check, and the
    catalogue would never run. An engine added without a spec here fails until it has
    one."""
    parse, _, _ = sources._spec_engine(engine)
    raw = {**copy.deepcopy(_ENGINE_SPECS[engine]), "catalogues": [DECL]}
    parsed = parse(raw, namespace="ns", source_name="inventory", limits=Limits(), now=NOW)
    assert isinstance(parsed, Spec), parsed
    assert spec.declarations(parsed) == [CatalogueDeclaration.model_validate(DECL)]
    bare = parse(
        _ENGINE_SPECS[engine], namespace="ns", source_name="inventory", limits=Limits(), now=NOW
    )
    assert isinstance(bare, Spec) and bare.digest != parsed.digest


@pytest.mark.parametrize("engine", sorted(engines.ENGINES))
def test_every_engines_catalogue_survives_the_rows_an_approval_reads(engine: str) -> None:
    """Fails when an engine's spec loses its catalogue or its digest between the rows
    `live.source.set_spec` stores and the spec `live.source.approve` reads back from them:
    the approval would answer `spec_incomplete`, or approve a catalogue that never runs."""
    parse, _, adapter = sources._spec_engine(engine)
    options: dict[str, Any] = {
        "namespace": "ns",
        "source_name": "inventory",
        "limits": Limits(),
        "now": NOW,
    }
    raw = {**copy.deepcopy(_ENGINE_SPECS[engine]), "catalogues": [DECL]}
    parsed = parse(raw, **options)
    assert isinstance(parsed, Spec), parsed
    row = source_row(clickhouse_registration("inventory"))
    stored = spec_store.pending_rows(row, parsed, actor="human:admin", now=NOW)
    again = spec_store.spec_of(stored, namespace="ns", name="inventory")
    assert again is not None and again.digest == parsed.digest
    assert spec.declarations(again) == [CatalogueDeclaration.model_validate(DECL)]
    # The approval parses the stored spec again against the source's limits as they are.
    document, attested = adapter.spec_input(again)
    checked = parse(document, **options, attest_read_posts=attested)
    assert isinstance(checked, Spec), checked


# ---- the stored rows


def test_the_header_row_stores_the_catalogues_and_gives_them_back() -> None:
    row = source_row(clickhouse_registration())
    parsed = _spec(_raw(DECL))
    stored = spec_store.pending_rows(row, parsed, actor="human:admin", now=NOW)
    header = json.loads(next(r["definition"] for r in stored if r["operation"] == ""))
    assert header[spec.CATALOGUES] == parsed.header[spec.CATALOGUES]
    again = spec_store.spec_of(stored, namespace="ns", name="events")
    assert again is not None and again.digest == parsed.digest
    bare = spec_store.pending_rows(row, _spec(_raw()), actor="human:admin", now=NOW)
    assert spec.CATALOGUES not in json.loads(
        next(r["definition"] for r in bare if r["operation"] == "")
    )


async def test_headers_answer_each_specs_catalogues(monkeypatch: pytest.MonkeyPatch) -> None:
    row = source_row(clickhouse_registration())
    parsed = _spec(_raw(DECL))
    stored = spec_store.pending_rows(row, parsed, actor="human:admin", now=NOW)
    head = next(r for r in stored if r["operation"] == "")
    RecordingCH().on("operation = ''", [head]).install(monkeypatch)
    found = await spec_store.headers(row.org, [(row.namespace, row.source_name, parsed.digest)])
    assert found[(row.namespace, row.source_name)][spec.CATALOGUES] == parsed.header["catalogues"]


def _approved(name: str, definition: dict[str, Any]) -> dict[str, Any]:
    """A row of the read, with the header's fields as `JSONExtractRaw` answers them."""
    return {
        "org": "acme",
        "namespace": "ns",
        "source_name": name,
        "spec_digest": "d" * 64,
        **{
            k: json.dumps(definition[k]) if k in definition else ""
            for k in ("format", "catalogues")
        },
    }


async def test_the_approved_catalogues_are_one_read_of_current_approvals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = {"format": spec_store.HEADER_FORMAT, "catalogues": [DECL]}
    ch = RecordingCH().on("JSONLength(definition, 'catalogues')", [_approved("events", head)])
    found, complete = await spec_store.approved_catalogues(ch=ch)  # type: ignore[arg-type]
    assert complete
    assert [(a.source_name, a.catalogues) for a in found] == [("events", (DECL,))]
    (call,) = ch.calls
    # Only a registration's current approval: a retired or pending spec never runs.
    assert "state = 'active'" in call.sql
    assert "active_spec" in call.sql and "deleted = 0" in call.sql
    # Only the header's format and catalogues, never its card texts.
    selected = call.sql.split(" FROM ")[0]
    assert "definition" not in selected.replace("JSONExtractRaw(definition, ", "")


async def test_a_cut_or_unreadable_read_of_the_approved_catalogues_is_not_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a cut read lets the worker take an absent catalogue as removed."""
    head = {"format": spec_store.HEADER_FORMAT, "catalogues": [DECL]}
    rows = [_approved("a", head), _approved("b", head)]
    monkeypatch.setattr(spec_store, "APPROVED_CATALOGUES_MAX", 1)
    found, complete = await spec_store.approved_catalogues(
        ch=RecordingCH().on("JSONLength", rows)  # type: ignore[arg-type]
    )
    assert ([a.source_name for a in found], complete) == (["a"], False)
    monkeypatch.setattr(spec_store, "APPROVED_CATALOGUES_MAX", 10)
    other = [_approved("a", head), _approved("b", {"format": "later", "catalogues": [DECL]})]
    found, complete = await spec_store.approved_catalogues(
        ch=RecordingCH().on("JSONLength", other)  # type: ignore[arg-type]
    )
    assert ([a.source_name for a in found], complete) == (["a"], False)


# ---- the diff an approval reads


def test_the_diff_names_each_catalogue_added_changed_and_removed() -> None:
    hosts = {**DECL, "operation": "event", "entity_kind": "host", "partition_column": None}
    teams = {**DECL, "operation": "recent", "entity_kind": "team"}
    active = _spec(_raw(hosts, teams))
    new = _spec(_raw({**hosts, "partition_column": "region"}, DECL))
    diff = spec.spec_diff(active, new)
    assert diff.changes == () and diff.header is None
    by_op = {c.operation: c for c in diff.catalogue_changes}
    assert [c.operation for c in diff.catalogue_changes] == ["event", "recent", "services"]
    assert by_op["services"].change == "added"
    assert by_op["services"].after == new.header[spec.CATALOGUES][1]
    assert by_op["services"].before is None
    assert by_op["recent"].change == "removed"
    assert by_op["recent"].before is not None and by_op["recent"].before["entity_kind"] == "team"
    every = ("entity_kind", "columns", "partition_column", "identity_attributes")
    assert by_op["services"].fields == by_op["recent"].fields == every
    changed = by_op["event"]
    assert (changed.change, changed.fields) == ("changed", ("partition_column",))
    assert (changed.before, changed.after) == (
        {"partition_column": None},
        {"partition_column": "region"},
    )


def test_the_diff_lists_changed_fields_in_their_order() -> None:
    active = _spec(_raw(DECL))
    new = _spec(
        _raw(
            {
                **DECL,
                "identity_attributes": [],
                "columns": {"key": "service"},
                "entity_kind": "host",
            }
        )
    )
    (change,) = spec.spec_diff(active, new).catalogue_changes
    assert change.fields == ("entity_kind", "columns", "identity_attributes")


def test_a_spec_with_no_catalogue_change_lists_none() -> None:
    parsed = _spec(_raw(DECL))
    assert spec.spec_diff(parsed, parsed).catalogue_changes == ()
    assert spec.spec_diff(None, _spec(_raw())).catalogue_changes == ()
