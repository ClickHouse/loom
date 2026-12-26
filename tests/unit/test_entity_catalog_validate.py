"""What stands before an entity catalogue or a live binding is stored, and what a source's
row shows of its catalogues: a spec's catalogues wait for every process to read them (503
`rollout_incomplete`) and are checked against its operations, its registration and the
namespace's kinds; a binding against the registration's approved operation, and a later
spec against the bindings to its operations; the approved declarations the worker reads;
each catalogue's card, whose detail only a namespace admin reads; and the columns a
record's catalogue fills it from. The register's own gate and claim around a binding are in
`test_namespace_ontology_entity.py`."""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import OverloadedError, ValidationError
from server.identity.app import namespace_ontology
from server.knowledge.app import entity_catalog as catalog_app
from server.knowledge.domain.catalogue_declaration import CatalogueDeclaration
from server.knowledge.domain.entity_catalog import (
    ENTITY_CATALOG_MIGRATION,
    CatalogState,
    PartitionState,
)
from server.live.app import catalogues, registrations
from server.live.app import sources as live_sources
from server.live.domain import spec
from server.live.domain.model import Limits, Spec
from server.live.store import specs as spec_store
from server.memory.domain.entity_kinds import EntitySpec, LiveBinding, live_call, stored_spec
from server.observability import degradations
from tests.fixtures.live.clickhouse import clickhouse_registration, source_row

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
RAW: dict[str, Any] = json.loads((ROOT / "tests/fixtures/live/spec_events.json").read_text())
SERVICE = EntitySpec(key_pattern="[a-z][a-z0-9-]{1,62}", identity_attributes=["level"])
DECL: dict[str, Any] = {
    "operation": "services",
    "entity_kind": "service",
    "columns": {"key": "service", "attributes": {"level": "level"}},
    "identity_attributes": ["level"],
}
SERVICES_OP: dict[str, Any] = {
    "id": "services",
    "kind": "query",
    "title": "Services",
    "description": "Every service with its level.",
    "sql": "SELECT service, level FROM errors",
    "params": [],
    "columns": [{"name": "service", "type": "String"}, {"name": "level", "type": "String"}],
    "golden_params": {},
}


def _parsed(*decls: dict[str, Any]) -> Spec:
    raw = copy.deepcopy(RAW)
    raw["operations"].append(copy.deepcopy(SERVICES_OP))
    if decls:
        raw["catalogues"] = list(decls)
    parsed = spec.with_catalogues(spec.parse_spec)(
        raw, namespace="team", source_name="events", limits=Limits(), now=NOW
    )
    assert isinstance(parsed, Spec), parsed
    return parsed


@pytest.fixture(autouse=True)
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, CatalogState]:
    """The namespace's catalogue states, by `<source_name>:<operation>`."""
    held: dict[str, CatalogState] = {}

    async def namespace_states(org: str, ns: str) -> dict[str, CatalogState]:
        return held

    monkeypatch.setattr(catalog_app, "namespace_states", namespace_states)
    return held


@pytest.fixture
def kinds() -> dict[str, EntitySpec]:
    """The namespace's entity kinds the catalogue checks are handed."""
    return {"service": SERVICE}


def _fleet(monkeypatch: pytest.MonkeyPatch, *, at: bool) -> list[int]:
    asked: list[int] = []

    async def require_fleet(_ch: Any, migration: int) -> None:
        asked.append(migration)
        if not at:
            raise machines.rollout_refusal()

    monkeypatch.setattr(machines, "require_fleet", require_fleet)
    monkeypatch.setattr(live_sources, "get_client", lambda: None)
    return asked


# ---- a spec's catalogues


async def test_a_spec_with_catalogues_waits_for_every_process(
    monkeypatch: pytest.MonkeyPatch, kinds: dict[str, EntitySpec]
) -> None:
    """Fails when a spec with catalogues is stored while an older build could approve or
    rewrite it without them."""
    asked = _fleet(monkeypatch, at=False)
    head = source_row(clickhouse_registration())
    with pytest.raises(OverloadedError) as e:
        await live_sources._check_catalogues(kinds, "team", head, _parsed(DECL))
    assert e.value.extra.get("reason") == "rollout_incomplete"
    assert asked == [ENTITY_CATALOG_MIGRATION]


async def test_a_spec_whose_catalogues_pass_every_check_is_taken(
    monkeypatch: pytest.MonkeyPatch, kinds: dict[str, EntitySpec]
) -> None:
    _fleet(monkeypatch, at=True)
    await live_sources._check_catalogues(
        kinds, "team", source_row(clickhouse_registration()), _parsed(DECL)
    )


async def test_each_problem_of_a_spec_is_named_with_the_first_as_its_reason(
    monkeypatch: pytest.MonkeyPatch, kinds: dict[str, EntitySpec]
) -> None:
    _fleet(monkeypatch, at=True)
    kinds.clear()
    head = source_row(clickhouse_registration(), credential_mode="obo")
    with pytest.raises(ValidationError) as e:
        await live_sources._check_catalogues(
            kinds, "team", head, _parsed({**DECL, "operation": "event"})
        )
    extra = e.value.extra
    assert extra["reason"] == "catalogue_operation_parameters"
    assert [p["code"] for p in extra["problems"]] == [
        "catalogue_operation_parameters",
        "catalogue_needs_service_identity",
        "catalogue_kind_unknown",
    ]
    assert all(p["operation"] == "event" for p in extra["problems"])
    assert str(e.value).startswith("catalogue event: ")
    assert "entity kind service is not registered in namespace 'team'" in str(e.value)


async def test_a_catalogue_of_an_operation_with_an_audience_is_refused(
    monkeypatch: pytest.MonkeyPatch, kinds: dict[str, EntitySpec]
) -> None:
    """Fails when a catalogue copies the rows of an operation its audience restricts into
    records every reader of the namespace reads."""
    _fleet(monkeypatch, at=True)
    parsed = _parsed(DECL)
    held = replace(parsed.operations["services"], audience=("role:admin",))
    restricted = replace(parsed, operations={**parsed.operations, "services": held})
    with pytest.raises(ValidationError) as e:
        await live_sources._check_catalogues(
            kinds, "team", source_row(clickhouse_registration()), restricted
        )
    assert e.value.extra["reason"] == "catalogue_operation_audience"


@pytest.mark.parametrize(
    ("own", "registration", "refused"),
    [
        ("connected", "service", True),
        ("obo", "service", True),
        ("service", "obo", False),
        ("none", "connected", False),
    ],
)
def test_a_catalogue_reads_the_credential_mode_its_operation_runs_under(
    kinds: dict[str, EntitySpec], own: str, registration: str, refused: bool
) -> None:
    """Fails when an operation that names a person's mode of its own passes as a catalogue,
    which runs under no caller, or when one that names a mode without a person is refused
    for its registration's."""
    parsed = _parsed(DECL)
    op = replace(parsed.operations["services"], credential_mode=own)
    found = catalogues.problems(
        kinds,
        {},
        "team",
        source_row(clickhouse_registration(), credential_mode=registration),
        replace(parsed, operations={**parsed.operations, "services": op}),
    )
    assert [p.code for p in found] == (["catalogue_needs_service_identity"] if refused else [])


async def test_a_catalogue_whose_records_are_of_another_kind_is_refused(
    monkeypatch: pytest.MonkeyPatch, kinds: dict[str, EntitySpec], stored: dict[str, CatalogState]
) -> None:
    """Fails when a spec moves a catalogue to another kind while its records remain: a
    run, a retirement and a removal each read one kind, so nothing would retire them."""
    _fleet(monkeypatch, at=True)
    head = source_row(clickhouse_registration())
    stored["events:services"] = CatalogState(state="fresh", entity_kind="host", rows=3)
    with pytest.raises(ValidationError) as e:
        await live_sources._check_catalogues(kinds, "team", head, _parsed(DECL))
    assert e.value.extra["reason"] == "catalogue_kind_changed"
    assert str(e.value).startswith("catalogue services: its records are of entity kind host")
    # Once its records are all gone, the operation may carry another kind.
    stored["events:services"] = CatalogState(state="removed", entity_kind="host", purged=True)
    await live_sources._check_catalogues(kinds, "team", head, _parsed(DECL))


# ---- an entity kind's live binding


def _registered(
    monkeypatch: pytest.MonkeyPatch, *, active: Spec | None, present: bool = True
) -> None:
    reg = clickhouse_registration()

    async def head(org: str, ns: str, name: str, *, fresh: bool = False) -> Any:
        assert fresh, "a binding is checked against the registration as it is now"
        return reg if present else None

    async def active_spec(_reg: Any) -> Spec | None:
        return active

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "active_spec", active_spec)


@pytest.mark.parametrize(
    ("binding", "present", "words"),
    [
        (
            LiveBinding(registration="events", operation="search_events", key_param="query"),
            True,
            None,
        ),
        (
            LiveBinding(registration="events", operation="event", key_param="id"),
            False,
            "names registration events, which namespace 'team' does not hold",
        ),
        # A call hands a record's key over as a string, which an int parameter refuses.
        (
            LiveBinding(registration="events", operation="event", key_param="id"),
            True,
            "operation event takes id as int; a record's key is a string",
        ),
        (
            LiveBinding(registration="events", operation="missing", key_param="id"),
            True,
            "no approved operation",
        ),
        (
            LiveBinding(registration="events", operation="event", key_param="key"),
            True,
            "takes no parameter key",
        ),
        (
            LiveBinding(registration="events", operation="errors_by_service", key_param="service"),
            True,
            "no default other than service",
        ),
    ],
)
async def test_a_binding_names_an_approved_operation_that_takes_the_key(
    monkeypatch: pytest.MonkeyPatch, binding: LiveBinding, present: bool, words: str | None
) -> None:
    _registered(monkeypatch, active=_parsed(), present=present)
    found = await catalogues.binding_problem("acme", "team", "service", binding)
    assert (found is None) if words is None else (found is not None and words in found)


async def test_a_binding_to_an_operation_with_an_audience_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when every reader of a kind's records is handed a call of an operation whose
    audience keeps it from some of them."""
    parsed = _parsed()
    held = replace(parsed.operations["event"], audience=("role:admin",))
    _registered(
        monkeypatch, active=replace(parsed, operations={**parsed.operations, "event": held})
    )
    binding = LiveBinding(registration="events", operation="event", key_param="id")
    found = await catalogues.binding_problem("acme", "team", "service", binding)
    assert found is not None and "operation event has an audience" in found


async def test_a_spec_may_not_give_a_bound_operation_an_audience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a later spec gives the operation an entity kind binds to an audience,
    after which every reader of the kind's records is handed a call it may not see, or
    when the check reads this process's cached kinds, which miss a binding another replica
    registered since."""
    bound = SERVICE.model_copy(
        update={"live": LiveBinding(registration="events", operation="event", key_param="id")}
    )

    async def load_entity_kinds(org: str, ns: str, *, fresh: bool = False) -> dict[str, EntitySpec]:
        return {"service": bound if fresh else SERVICE}

    monkeypatch.setattr(namespace_ontology, "load_entity_kinds", load_entity_kinds)
    parsed = _parsed()
    held = replace(parsed.operations["event"], audience=("role:admin",))
    restricted = replace(parsed, operations={**parsed.operations, "event": held})
    with pytest.raises(ValidationError) as e:
        await live_sources._check_bound_audiences("acme", "team", "events", restricted)
    assert e.value.extra["reason"] == "bound_operation_audience"
    assert "entity kind service binds to operation event" in str(e.value)
    # Another source's operation of that name, and the spec without the audience, pass.
    await live_sources._check_bound_audiences("acme", "team", "other", restricted)
    await live_sources._check_bound_audiences("acme", "team", "events", parsed)


async def test_a_spec_without_an_audience_reads_no_entity_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def load_entity_kinds(org: str, ns: str, *, fresh: bool = False) -> dict[str, EntitySpec]:
        raise AssertionError("a spec without an audience binds nothing it could hide")

    monkeypatch.setattr(namespace_ontology, "load_entity_kinds", load_entity_kinds)
    await live_sources._check_bound_audiences("acme", "team", "events", _parsed())


async def test_a_binding_without_an_approved_spec_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registered(monkeypatch, active=None)
    binding = LiveBinding(registration="events", operation="event", key_param="id")
    assert await catalogues.binding_problem("acme", "team", "service", binding) is not None


async def test_a_records_columns_are_those_its_catalogue_declares_in_the_approved_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a record is masked by another catalogue's columns, or by any where the
    approved spec declares its catalogue no more, or when a record no catalogue wrote
    reads a registration."""
    asked: list[tuple[str, str, str]] = []
    approved = {"spec": _parsed(DECL)}

    async def head(org: str, ns: str, name: str, *, fresh: bool = False) -> Any:
        asked.append((org, ns, name))
        return clickhouse_registration()

    async def active_spec(_reg: Any) -> Spec | None:
        return approved["spec"]

    monkeypatch.setattr(registrations, "head", head)
    monkeypatch.setattr(registrations, "active_spec", active_spec)

    got = await catalogues.record_columns("acme", "team", "catalog:events/services")
    assert got == CatalogueDeclaration.model_validate(DECL).columns
    assert await catalogues.record_columns("acme", "team", "catalog:events/other") is None
    assert await catalogues.record_columns("acme", "team", "stream:events") is None
    approved["spec"] = _parsed()
    assert await catalogues.record_columns("acme", "team", "catalog:events/services") is None
    assert asked == [("acme", "team", "events")] * 3


def test_a_stored_binding_reads_back_and_a_later_builds_field_in_it_is_ignored() -> None:
    bound = SERVICE.model_copy(
        update={"live": LiveBinding(registration="events", operation="event", key_param="id")}
    )
    doc = json.loads(bound.model_dump_json())
    doc["live"]["timeout_s"] = 5
    again = stored_spec(json.dumps(doc))
    assert again is not None and again.live == bound.live
    assert stored_spec(SERVICE.model_dump_json()) == SERVICE
    assert live_call(bound.live, "api").params == {"id": "api"}  # type: ignore[arg-type]


# ---- the approved declarations


async def test_the_worker_reads_each_approved_declaration_and_an_unreadable_one_is_not_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = spec_store.ApprovedCatalogues("acme", "team", "events", "d1", (DECL,))
    later = spec_store.ApprovedCatalogues(
        "acme", "team", "other", "d2", ({**DECL, "schedule": "x"},)
    )

    async def approved(*, ch: Any = None) -> tuple[list[spec_store.ApprovedCatalogues], bool]:
        return [good, later], True

    monkeypatch.setattr(catalogues.spec_store, "approved_catalogues", approved)
    monkeypatch.setattr(catalogues.ch, "get_client", lambda: None)
    found = await catalogues.declarations()
    assert [(r.source_name, r.key, r.spec_digest) for r in found.refs] == [
        ("events", "events:services", "d1")
    ]
    assert not found.complete


# ---- a source's catalogue cards

DECLARED = CatalogueDeclaration.model_validate({**DECL, "partition_column": "level"})
STORED = CatalogState(
    spec_digest="d1",
    entity_kind="service",
    state="stale",
    failures=2,
    last_error="row_cap",
    rows=12,
    last_accepted_at="2026-12-01T10:00:00.000Z",
    partitions={
        "error": PartitionState(rows=12, baseline=12, accepted_at="2026-12-01T10:00:00.000Z")
    },
    dropped={"duplicate_key": 1},
)


def test_a_reader_sees_the_state_and_counts_and_an_admin_the_detail() -> None:
    """Fails when a reader below admin is shown what a catalogue reads, its partitions or
    its failures' detail."""
    states = {"events:services": STORED}
    (reader,) = catalogues.card_states(states, {"events": ([DECLARED], True)}, admin=False)[
        "events"
    ]
    assert (reader.state, reader.rows, reader.failures) == ("stale", 12, 2)
    assert (reader.columns, reader.partitions, reader.last_error, reader.dropped) == (
        None,
        [],
        "",
        {},
    )
    (admin,) = catalogues.card_states(states, {"events": ([DECLARED], True)}, admin=True)["events"]
    assert admin.columns == DECLARED.columns and admin.partition_column == "level"
    assert [(p.name, p.rows) for p in admin.partitions] == [("error", 12)]
    assert admin.last_error == "row_cap" and admin.last_error_text.startswith(
        "The operation returned"
    )
    assert admin.dropped == {"duplicate_key": 1}


def test_a_catalogue_with_no_run_waits_for_its_approval_or_its_first_run() -> None:
    pending = catalogues.card_states({}, {"events": ([DECLARED], False)}, admin=True)["events"]
    approved = catalogues.card_states({}, {"events": ([DECLARED], True)}, admin=True)["events"]
    assert [c.state for c in pending + approved] == ["awaiting_approval", "first_run"]
    assert approved[0].entity_kind == "service"


def test_a_catalogue_the_spec_no_longer_declares_still_shows_its_state() -> None:
    removed = STORED.model_copy(update={"state": "removed"})
    states = {"events:services": removed, "other:services": STORED}
    cards = catalogues.card_states(states, {"events": ([], True)}, admin=False)["events"]
    assert [(c.operation, c.entity_kind, c.state) for c in cards] == [
        ("services", "service", "removed")
    ]


async def test_the_list_reads_a_readers_approved_spec_and_an_admins_pending_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = source_row(clickhouse_registration(), active_spec="a1", pending_spec="p1")
    asked: list[list[tuple[str, str, str]]] = []

    async def headers(org: str, keys: list[tuple[str, str, str]], **_: Any) -> dict[Any, Any]:
        asked.append(list(keys))
        return {("team", "events"): {"catalogues": [DECL]}}

    async def namespace_states(org: str, ns: str) -> dict[str, CatalogState]:
        return {}

    monkeypatch.setattr(live_sources.spec_store, "headers", headers)
    monkeypatch.setattr(catalog_app, "namespace_states", namespace_states)
    reader = await live_sources._catalogue_cards("acme", "team", [row], {}, admin=False)
    admin = await live_sources._catalogue_cards("acme", "team", [row], {}, admin=True)
    assert asked == [[("team", "events", "a1")], [("team", "events", "p1")]]
    assert [c.state for c in reader["events"]] == ["first_run"]
    assert [c.state for c in admin["events"]] == ["awaiting_approval"]


async def test_an_unread_catalogue_state_leaves_the_cards_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = source_row(clickhouse_registration())
    noted: list[tuple[str, str]] = []

    async def headers(*_: Any, **__: Any) -> dict[Any, Any]:
        raise ConnectionResetError("reset")

    async def namespace_states(org: str, ns: str) -> dict[str, CatalogState]:
        return {}

    monkeypatch.setattr(live_sources.spec_store, "headers", headers)
    monkeypatch.setattr(catalog_app, "namespace_states", namespace_states)
    monkeypatch.setattr(
        degradations, "partial", lambda op, effect, reason="": noted.append((op, effect))
    )
    assert await live_sources._catalogue_cards("acme", "team", [row], {}, admin=True) == {}
    assert noted == [("live.source.list", "catalogues_unread")]


async def test_the_lists_catalogue_reads_run_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the list reads the catalogue states only once the specs' headers are
    read, one round trip after the other."""
    row = source_row(clickhouse_registration())
    started = asyncio.Event()

    async def headers(*_: Any, **__: Any) -> dict[Any, Any]:
        await asyncio.wait_for(started.wait(), 5)
        return {}

    async def namespace_states(org: str, ns: str) -> dict[str, CatalogState]:
        started.set()
        return {}

    monkeypatch.setattr(live_sources.spec_store, "headers", headers)
    monkeypatch.setattr(catalog_app, "namespace_states", namespace_states)
    found = await live_sources._catalogue_cards("acme", "team", [row], {}, admin=False)
    assert found == {row.source_name: []}
