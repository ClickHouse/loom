"""An entity kind is namespace data: `namespace.register_ontology` stores an entity type's
spec once every live replica runs the entity records migration, keeps it when a register
leaves it out, clears it on null, refuses it on another kind or with every refusal of the
spec checks, checks a live binding set or changed under the live sources' claim once every
live replica keeps one, keeps a stored binding a spec leaves out, and the ontology snapshot
serves it as the namespace's entity kinds. The namespaces of a kind and the person kinds of
an org are read within a caller's scope, at each call for a listed scope and once per
process until a register for an org-wide one, a page past a full one only where the
caller's gate refused part of it, and the cap counts the ones the gate keeps."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context as auth_ctx
from server.auth import machines
from server.core import ch, rmt_carry
from server.core.ch_params import one_of
from server.core.errors import OverloadedError, ValidationError
from server.core.leases import LeaseUnavailable
from server.identity.api.models_namespace_catalog import (
    NamespaceListOntologyInput,
    NamespaceRegisterOntologyInput,
)
from server.identity.app import namespace_ontology as onto
from server.identity.app import ontology_lease
from server.identity.store import ontology as ontology_store
from server.knowledge.domain.entity_catalog import ENTITY_CATALOG_MIGRATION
from server.live.app import catalogues
from server.memory.domain.entity_kinds import ENTITY_RECORDS_MIGRATION, EntitySpec, LiveBinding
from tests.unit.ch_fake import RecordingCH
from tests.unit.claims_fake import memory_claims
from tests.unit.test_namespace_ontology import T0, Ontology, RefRows

SPEC: dict[str, Any] = {
    "key_pattern": "[a-z][a-z0-9-]{1,62}",
    "names": ["title"],
    "match_keys": [{"name": "repo_url"}],
    "context": ["team"],
    "identity_attributes": ["tier"],
    "tie_rule": {"context": "team", "window_s": 0},
}
# A live source's operation that reads a service's current state by its key.
BINDING: dict[str, Any] = {"registration": "events", "operation": "service", "key_param": "key"}
# The claim every write of the namespace's live sources holds.
LIVE_CLAIM = "live.sources/acme/eng"
PERSON: dict[str, Any] = {
    "key_pattern": "[a-z][a-z0-9-]{1,62}",
    "names": ["name"],
    "match_keys": [{"name": "email", "contact": True}],
    "person": True,
}


class EntityOntology(Ontology):
    """The ontology table, with the read of an entity kind's namespaces routed first."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ch = RecordingCH()
        self.ch.on("JSONExtractBool(entity_spec, 'person')", self._person_kinds)
        self.ch.on("AND entity_spec != ''", self._kind_namespaces)
        self.ch.on("AND name = {name:String}", self._entry)
        self.ch.on("IN {keys:Array(Tuple(String, String))}", self._layers)
        self.ch.on("leftUTF8(description", self._snapshot)
        self.ch.on("FROM loom.namespace_ontology FINAL", self._entries)
        self.ch.install(monkeypatch, "server.identity.app.namespace_ontology")

    def _kind_namespaces(self, _sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        names = sorted(
            r["namespace"]
            for r in self.final()
            if r["org"] == params["org"]
            and (r["kind"], r["name"], r["status"]) == ("entity_type", params["kind"], "accepted")
            and r["entity_spec"]
            and r["namespace"] > params.get("after", "")
            and _within(params, r["namespace"])
        )
        return [{"namespace": n} for n in names[: params["limit"]]]

    def _person_kinds(self, _sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        found = sorted(
            (r["namespace"], r["name"], r["entity_spec"])
            for r in self.final()
            if r["org"] == params["org"]
            and (r["kind"], r["status"]) == ("entity_type", "accepted")
            and r["entity_spec"]
            and json.loads(r["entity_spec"]).get("person") is True
            and (r["namespace"], r["name"])
            > (params.get("after_ns", ""), params.get("after_name", ""))
            and _within(params, r["namespace"])
        )
        return [{"namespace": n, "name": k, "entity_spec": e} for n, k, e in found][
            : params["limit"]
        ]


def _within(params: dict[str, Any], namespace: str) -> bool:
    """Whether the lists a statement binds (`reach` and a scope's `kind_reach`, each in
    parts past one parameter) hold `namespace`: true when it binds none."""
    for name in ("reach", "kind_reach"):
        parts = [v for k, v in params.items() if k == name or k.startswith(f"{name}_")]
        if parts and not any(namespace in part for part in parts):
            return False
    return True


def _scope(*namespaces: str) -> onto.Scope:
    """The scope of a caller that may read `namespaces`, as the entity read lists them."""
    term, params = one_of("namespace", list(namespaces), "kind_reach")
    return f" AND {term}", params


# the scope of a caller whose reach the statement does not list
EVERY: onto.Scope = ("", {})


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> EntityOntology:
    onto._ontology_cache.clear()
    memory_claims(monkeypatch)
    return EntityOntology(monkeypatch)


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    asked: list[int] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return asked


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    now = [T0]
    monkeypatch.setattr(onto, "naive_utc_now_seconds", lambda: now[0])
    return now


@pytest.fixture(autouse=True)
def ref_rows(monkeypatch: pytest.MonkeyPatch) -> RefRows:
    return RefRows(monkeypatch)


@pytest.fixture(autouse=True)
def admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        auth_ctx,
        "current_auth",
        lambda: SimpleNamespace(subject="admin@example.com", wields_platform_admin=False),
    )


def _register(namespace: str = "eng", **fields: Any) -> Any:
    body = {"org": "acme", "namespace": namespace, "kind": "entity_type", **fields}
    return onto.handle_namespace_register_ontology(NamespaceRegisterOntologyInput(**body))


async def test_a_spec_is_stored_after_the_fleet_gate_and_served_as_an_entity_kind(
    table: EntityOntology, fleet: list[int]
) -> None:
    await _register(name="service", entity=SPEC)
    assert ENTITY_RECORDS_MIGRATION in fleet
    (row,) = table.final()
    assert json.loads(row["entity_spec"]) == EntitySpec(**SPEC).model_dump(mode="json")
    spec = await onto.entity_kind("acme", "eng", "service")
    assert spec == EntitySpec(**SPEC)
    assert await onto.entity_kind("acme", "eng", "team") is None
    listed = await onto.handle_namespace_list_ontology(
        NamespaceListOntologyInput(org="acme", namespace="eng", kind="entity_type")
    )
    (entry,) = [e for e in listed.entries if e.name == "service"]
    assert entry.entity == EntitySpec(**SPEC)


async def test_a_register_without_the_field_keeps_the_spec_and_null_clears_it(
    table: EntityOntology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="service", entity=SPEC)
    stored = table.final()[0]["entity_spec"]
    clock[0] = T0.replace(minute=1)
    await _register(name="service", description="A deployable service.")
    assert table.final()[0]["entity_spec"] == stored
    clock[0] = T0.replace(minute=2)
    await _register(name="service", entity=None)
    assert table.final()[0]["entity_spec"] == ""
    onto._ontology_cache.clear()
    assert await onto.entity_kind("acme", "eng", "service") is None


async def test_a_spec_waits_for_the_fleet_and_a_register_without_one_is_served(
    table: EntityOntology, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind(_ch: Any, migration: int) -> bool:
        return migration != ENTITY_RECORDS_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", behind)
    with pytest.raises(OverloadedError) as waiting:
        await _register(name="service", entity=SPEC)
    assert waiting.value.extra["reason"] == "rollout_incomplete"
    assert waiting.value.extra["retry_after_s"] == 30
    assert table.ch.inserted("namespace_ontology") == []
    out = await _register(name="service")
    assert out.registered and table.final()[0]["entity_spec"] == ""


async def test_a_live_binding_is_checked_and_stored_under_the_live_sources_claim(
    table: EntityOntology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a kind's live binding is checked outside the claim `live.source.approve`
    checks the bindings to its operations under, so an approval giving the operation an
    audience can land between the binding's check and its write."""
    claims = memory_claims(monkeypatch)
    checked: list[bool] = []

    async def binding_problem(org: str, ns: str, kind: str, binding: LiveBinding) -> None:
        checked.append(LIVE_CLAIM in claims.held)

    monkeypatch.setattr(catalogues, "binding_problem", binding_problem)
    claims.held.add(LIVE_CLAIM)
    with pytest.raises(OverloadedError):
        await _register(name="service", entity={**SPEC, "live": BINDING})
    assert checked == [] and table.ch.inserted("namespace_ontology") == []
    claims.held.clear()
    await _register(name="service", entity={**SPEC, "live": BINDING})
    assert ENTITY_CATALOG_MIGRATION in fleet and checked == [True] and not claims.held
    assert json.loads(table.final()[0]["entity_spec"])["live"] == BINDING


async def test_an_unanswered_binding_insert_keeps_the_live_sources_claim(
    table: EntityOntology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the live sources claim is released while the kind's insert that sets a
    binding is sent and not answered: an approval taking the claim next could miss the
    binding, give its operation an audience, and then the binding lands."""
    claims = memory_claims(monkeypatch)
    stored = ontology_store.insert_entry

    async def unanswered(row: Any, **kw: Any) -> None:
        await stored(row, **kw)
        rmt_carry.note_send("binding insert")  # sent; the server's answer never comes

    async def binding_problem(org: str, ns: str, kind: str, binding: LiveBinding) -> None:
        return None

    monkeypatch.setattr(catalogues, "binding_problem", binding_problem)
    monkeypatch.setattr(ontology_store, "insert_entry", unanswered)
    with pytest.raises(LeaseUnavailable) as cut:
        await _register(name="service", entity={**SPEC, "live": BINDING})
    assert cut.value.extra["outcome_unknown"] is True
    assert claims.held == {LIVE_CLAIM, ontology_lease.lease_name("acme", "eng")}


async def test_a_live_binding_waits_for_the_fleet_and_its_check_refuses_before_a_write(
    table: EntityOntology, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a binding is stored while an older build would rewrite the kind without
    it, or when its check refuses."""
    at = {ENTITY_RECORDS_MIGRATION}

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration in at

    async def binding_problem(org: str, ns: str, kind: str, binding: LiveBinding) -> str:
        return "entity kind service: registration events has no approved operation service"

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(catalogues, "binding_problem", binding_problem)
    with pytest.raises(OverloadedError) as waiting:
        await _register(name="service", entity={**SPEC, "live": BINDING})
    assert waiting.value.extra["reason"] == "rollout_incomplete"
    at.add(ENTITY_CATALOG_MIGRATION)
    with pytest.raises(ValidationError) as refused:
        await _register(name="service", entity={**SPEC, "live": BINDING})
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "live_binding_invalid",
        "entity.live",
    )
    assert table.ch.inserted("namespace_ontology") == []


async def test_a_stored_binding_is_kept_unchecked_and_null_clears_it(
    table: EntityOntology, fleet: list[int], clock: list[datetime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a save of a kind's other fields checks its stored binding again, so one
    whose source was removed since refuses every edit of the kind, or waits on the live
    sources claim; or when a spec sent without `live` drops the stored binding."""
    claims = memory_claims(monkeypatch)
    problem: list[str | None] = [None]

    async def binding_problem(org: str, ns: str, kind: str, binding: LiveBinding) -> str | None:
        return problem[0]

    monkeypatch.setattr(catalogues, "binding_problem", binding_problem)
    await _register(name="service", entity={**SPEC, "live": BINDING})
    # The source is removed since, and another write of the namespace's sources runs.
    problem[0] = "entity kind service: live binding names registration events, which is gone"
    del fleet[:]
    claims.held.add(LIVE_CLAIM)
    claims.taken.clear()
    clock[0] = T0.replace(minute=1)
    await _register(name="service", entity={**SPEC, "names": ["name"], "live": BINDING})
    clock[0] = T0.replace(minute=2)
    await _register(name="service", entity={**SPEC, "names": ["title", "name"]})
    stored = json.loads(table.final()[0]["entity_spec"])
    assert (stored["names"], stored["live"]) == (["title", "name"], BINDING)
    assert ENTITY_CATALOG_MIGRATION not in fleet and LIVE_CLAIM not in claims.taken
    clock[0] = T0.replace(minute=3)
    await _register(name="service", entity={**SPEC, "live": None})
    assert json.loads(table.final()[0]["entity_spec"])["live"] is None


async def test_a_spec_on_a_relation_is_refused_before_the_fleet_is_asked(
    table: EntityOntology, fleet: list[int]
) -> None:
    with pytest.raises(ValidationError) as refused:
        await _register(kind="relation_verb", name="owns", entity=SPEC)
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "field_not_allowed",
        "entity",
    )
    assert table.ch.inserted("namespace_ontology") == [] and fleet == []


async def test_a_kind_name_no_address_can_hold_is_refused(
    table: EntityOntology, fleet: list[int]
) -> None:
    with pytest.raises(ValidationError) as refused:
        await _register(name="Web Service", entity=SPEC)
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "kind_name_invalid",
        "name",
    )
    assert table.ch.inserted("namespace_ontology") == []


async def test_every_refusal_of_a_spec_is_answered_at_once(
    table: EntityOntology, fleet: list[int]
) -> None:
    bad = {
        "key_pattern": "(?<=x)y",
        "names": ["title", "title"],
        "match_keys": [{"name": "owner_email", "contact": True}],
        "identity_attributes": ["owner_email"],
        "tie_rule": {"context": "region"},
    }
    with pytest.raises(ValidationError) as refused:
        await _register(name="service", entity=bad)
    reasons = [(r["field"], r["reason"]) for r in refused.value.extra["refusals"]]
    assert reasons[0] == ("entity.key_pattern", "key_pattern_invalid")
    assert refused.value.extra["reason"] == "key_pattern_invalid"
    assert {r for _f, r in reasons} >= {
        "duplicate_name",
        "contact_attribute",
        "contact_needs_person_kind",
        "tie_context_undeclared",
    }
    assert table.ch.inserted("namespace_ontology") == [] and fleet == []


async def test_a_spec_this_build_cannot_read_leaves_its_kind_out(
    table: EntityOntology, fleet: list[int], caplog: pytest.LogCaptureFixture
) -> None:
    await _register(name="service", entity=SPEC)
    await _register(name="host", entity=SPEC)
    rows = table.ch.inserted("namespace_ontology")
    rows[-1]["entity_spec"] = json.dumps({"key_pattern": 7})
    onto._ontology_cache.clear()
    with caplog.at_level(logging.WARNING, logger=onto.log.name):
        kinds = await onto.load_entity_kinds("acme", "eng")
    assert set(kinds) == {"service"}
    assert "host" in caplog.text


async def test_the_namespaces_of_a_kind_are_read_within_the_scope_at_each_call(
    table: EntityOntology, fleet: list[int], clock: list[datetime]
) -> None:
    """A caller's read binds its scope into the statement and keeps no copy: a register is
    read by the next call, and a namespace the scope does not list is never found."""

    def sent() -> list[Any]:
        return table.ch.statements("AND name = {kind:String}")

    await _register(name="service", entity=SPEC)
    assert await onto.readable_kind_namespaces("acme", "service", EVERY, _every) == (
        ("eng",),
        False,
    )
    await _register(namespace="ops", name="service", entity=SPEC)
    reads = len(sent())
    assert await onto.readable_kind_namespaces("acme", "service", EVERY, _every) == (
        ("eng", "ops"),
        False,
    )
    assert await onto.readable_kind_namespaces("acme", "service", _scope("ops"), _every) == (
        ("ops",),
        False,
    )
    assert len(sent()) == reads + 2
    assert "namespace IN {kind_reach:Array(String)}" in sent()[-1].sql
    assert sent()[-1].params["kind_reach"] == ["ops"] and "kind_reach" not in sent()[-2].sql


async def test_the_pages_of_the_namespaces_of_a_kind_cut_none(
    table: EntityOntology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What an erasure decides by: every call reads the table, page after page by name
    until a short one, and given namespaces reads among them alone."""
    for ns in ("eng", "ops", "sre"):
        await _register(namespace=ns, name="service", entity=SPEC)
    reads = len(table.ch.statements("AND entity_spec != ''"))
    monkeypatch.setattr(onto, "KIND_NAMESPACES_MAX", 2)

    async def pages(namespaces: list[str] | None = None) -> list[tuple[str, ...]]:
        return [p async for p in onto.kind_namespace_pages("acme", "service", namespaces)]

    assert await pages() == [("eng", "ops"), ("sre",)]
    assert await pages(["sre", "ops", "qa"]) == [("ops", "sre")]
    sent = table.ch.statements("AND entity_spec != ''")[reads:]
    # each page past the last name read, the reach bound as its own list; a full page
    # asks for one more
    assert [(s.params.get("after"), s.params.get("reach")) for s in sent] == [
        (None, None),
        ("ops", None),
        (None, ["ops", "qa", "sre"]),
        ("sre", ["ops", "qa", "sre"]),
    ]
    assert "namespace > {after:String}" in sent[1].sql
    assert "namespace IN {reach:Array(String)}" in sent[2].sql
    assert "after" not in sent[0].sql and "reach" not in sent[0].sql


async def _every(names: list[str]) -> list[str]:
    return names


class _Reads:
    """The gate of a caller that reads `names`, recording each list of namespaces asked."""

    def __init__(self, *names: str) -> None:
        self.names = set(names)
        self.asked: list[list[str]] = []

    async def __call__(self, page: list[str]) -> list[str]:
        self.asked.append(page)
        return [ns for ns in page if ns in self.names]


async def test_a_kinds_pages_go_on_only_past_a_full_page_the_gate_refused_part_of(
    table: EntityOntology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate applies before the cap: a full page it refused part of is followed by the
    next, until the namespaces end or the cap is passed, with no other bound, and the cap
    counts what the gate keeps. A page the gate keeps whole is the last one read."""
    for ns in ("a", "b", "c", "d", "e"):
        await _register(namespace=ns, name="service", entity=SPEC)
    monkeypatch.setattr(onto, "KIND_NAMESPACES_MAX", 2)
    gate = _Reads("b", "d", "e")
    got = await onto.readable_kind_namespaces("acme", "service", EVERY, gate)
    assert got == (("b", "d"), True)
    assert gate.asked == [["a", "b", "c"], ["d", "e"]]
    gate = _Reads("d")
    assert await onto.readable_kind_namespaces("acme", "service", EVERY, gate) == (("d",), False)
    assert gate.asked == [["a", "b", "c"], ["d", "e"]]
    gate = _Reads("a", "b", "c", "d", "e")
    assert await onto.readable_kind_namespaces("acme", "service", EVERY, gate) == (
        ("a", "b"),
        True,
    )
    assert gate.asked == [["a", "b", "c"]]


async def test_the_person_kinds_are_read_within_the_scope_at_each_call(
    table: EntityOntology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="service", entity=SPEC)
    await _register(name="employee", entity=PERSON)
    assert await onto.readable_person_kinds("acme", EVERY, _every) == (
        (("eng", "employee"),),
        False,
    )
    await _register(namespace="ops", name="member", entity=PERSON)
    assert await onto.readable_person_kinds("acme", EVERY, _every) == (
        (("eng", "employee"), ("ops", "member")),
        False,
    )
    assert await onto.readable_person_kinds("acme", _scope("ops"), _every) == (
        (("ops", "member"),),
        False,
    )
    assert await onto.readable_person_kinds("other", EVERY, _every) == ((), False)
    sent = table.ch.statements("JSONExtractBool")
    assert [s.params.get("kind_reach") for s in sent[-4:]] == [None, None, ["ops"], None]


async def test_the_person_kinds_cap_counts_the_readable_ones_alone(
    table: EntityOntology,
    fleet: list[int],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate applies before the cap: a caller that reads one namespace past the first
    page is served its kind uncut, one that reads more than the cap is served the first
    ones it reads, cut; the pages go on past the last (namespace, kind) read."""
    for ns in ("eng", "ops", "qa", "sre"):
        await _register(namespace=ns, name="employee", entity=PERSON)
    await _register(namespace="ops", name="member", entity=PERSON)
    monkeypatch.setattr(onto, "KIND_NAMESPACES_MAX", 2)
    gate = _Reads("sre")
    assert await onto.readable_person_kinds("acme", EVERY, gate) == ((("sre", "employee"),), False)
    assert gate.asked == [["eng", "ops"], ["qa", "sre"]]
    sent = table.ch.statements("JSONExtractBool")
    assert [(s.params.get("after_ns"), s.params.get("after_name")) for s in sent] == [
        (None, None),
        ("ops", "member"),
    ]
    assert "(namespace, name) > ({after_ns:String}, {after_name:String})" in sent[1].sql
    gate = _Reads("eng", "ops", "sre")
    assert await onto.readable_person_kinds("acme", EVERY, gate) == (
        (("eng", "employee"), ("ops", "employee")),
        True,
    )
    assert gate.asked == [["eng", "ops"]]


async def test_an_org_wide_scopes_pages_are_kept_per_process_until_a_register_of_the_kind(
    table: EntityOntology,
    fleet: list[int],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An org-wide scope, which many requests share, keeps each page per process by its
    filter and parameters, read with sequential consistency: another call sends no
    statement and its gate still decides each namespace, another scope reads its own
    pages, and a register of an entity type drops the org's pages of its kind and of its
    person kinds. A listed scope is read at each call."""
    sequential: list[bool] = []
    stored = ontology_store.entity_kind_namespaces

    async def recording(*args: Any, **kw: Any) -> list[str]:
        sequential.append(ch.sequential_reads_active())
        return await stored(*args, **kw)

    monkeypatch.setattr(ontology_store, "entity_kind_namespaces", recording)
    onto._kind_pages.clear()
    onto._person_pages.clear()

    def sent() -> list[Any]:
        return table.ch.statements("AND name = {kind:String}")

    def people() -> list[Any]:
        return table.ch.statements("JSONExtractBool")

    await _register(name="service", entity=SPEC)
    await _register(name="employee", entity=PERSON)
    reads, person_reads = len(sent()), len(people())

    async def kind(scope: onto.Scope, gate: onto.Readable = _every) -> tuple[Any, bool]:
        return await onto.readable_kind_namespaces("acme", "service", scope, gate, cached=True)

    assert await kind(EVERY) == (("eng",), False)
    assert await kind(EVERY, _Reads()) == ((), False)
    assert len(sent()) == reads + 1 and sequential == [True]
    hidden: onto.Scope = (" AND namespace NOT IN {ns_hidden:Array(String)}", {"ns_hidden": ["qa"]})
    assert await kind(hidden) == (("eng",), False)
    assert len(sent()) == reads + 2
    await onto.readable_kind_namespaces("acme", "service", _scope("eng"), _every)
    await onto.readable_kind_namespaces("acme", "service", _scope("eng"), _every)
    assert len(sent()) == reads + 4 and sequential[-2:] == [False, False]
    for _ in range(2):
        assert await onto.readable_person_kinds("acme", EVERY, _every, cached=True) == (
            (("eng", "employee"),),
            False,
        )
    assert len(people()) == person_reads + 1
    await _register(namespace="ops", name="service", entity=SPEC)
    assert await kind(EVERY) == (("eng", "ops"), False)
    await onto.readable_person_kinds("acme", EVERY, _every, cached=True)
    assert len(people()) == person_reads + 2


def test_the_audit_keeps_a_digest_of_the_spec_never_its_patterns() -> None:
    spec = EntitySpec(**SPEC).model_dump(mode="json")
    term = NamespaceRegisterOntologyInput(
        org="acme", namespace="eng", kind="entity_type", name="service"
    )
    subject = onto.register_audit_subject(
        term, {"previous": {"status": "accepted"}, "entry": {"status": "accepted", "entity": spec}}
    )
    assert subject["before"]["entity_sha256"] == ""
    assert len(subject["after"]["entity_sha256"]) == 64
    assert SPEC["key_pattern"] not in json.dumps(subject)
