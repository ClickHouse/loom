"""A tracker binding on Loom's store for unit tests: `bind` registers one in the registry
snapshot, and `LoomGate` is the source gate over it, which builds the caller's read scope
with `loom_gate.read_scope` (the reach verdicts given) and answers each projected
statement from `respond`, keeping it."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

import server.tracker.store.source as src
from server.auth import authz
from server.core import label_scope
from server.identity.domain import relations
from server.knowledge.app import copy_freshness
from server.knowledge.app.copy_freshness import Withheld
from server.settings import settings
from server.tracker.app import loom_gate, registry_sources
from server.tracker.domain import sources as tracker_sources
from server.tracker.domain import store_loom
from server.tracker.domain.relation_names import RelationNames
from server.tracker.domain.scope import ReadScope
from server.tracker.domain.sources import DbSource
from server.tracker.store.source import base

ORG = "acme"
NAME = "code"
NAMESPACE = "qa-team"
REPO = "acme/widgets"
READ = ("team",)

Respond = Callable[[str, dict[str, Any]], list[dict[str, Any]]]
# a derived rule's definition: its links are computed at read
RULE = '{"path":[],"project":""}'


def no_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return []


# A spec over the `tickets` kind (`tickets_keep_case`), whose addresses keep containers as
# given
TICKETS_SPEC: dict[str, Any] = {
    "read_namespaces": list(READ),
    "kinds": {"issue": {"kind": "tickets", "address": "tickets://{container}/{number}"}},
}


def tickets_keep_case(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `tickets` source kind beside the others: it numbers its items, as the github kind
    does, and spells containers as given in its addresses."""
    import dataclasses

    from server.knowledge.domain import kinds
    from server.knowledge.domain.kinds import NumberedItems

    github, spec_of = kinds.spec("github"), kinds.spec
    assert github is not None
    tickets = dataclasses.replace(github, kind="tickets", numbered=NumberedItems("tickets://"))
    monkeypatch.setattr(kinds, "spec", lambda kind: tickets if kind == "tickets" else spec_of(kind))


def loom_row(
    *,
    spec: store_loom.StoreSpec | None = None,
    raw_spec: str | None = None,
    repos: Sequence[str] = (REPO,),
    restricted: bool = False,
    name: str = NAME,
    namespace: str = NAMESPACE,
) -> DbSource:
    """The registry row of a binding on Loom's store."""
    stored = (
        raw_spec
        if raw_spec is not None
        else store_loom.spec_json(spec or store_loom.default_spec(READ))
    )
    return DbSource(
        org=ORG,
        name=name,
        host="",
        port=0,
        secure=True,
        database="",
        user="",
        password="",
        namespaces={namespace: {"repos": list(repos), "restricted": restricted, "join_policy": ""}},
        store="loom",
        store_spec_json=stored,
    )


def bind(monkeypatch: pytest.MonkeyPatch, *rows: DbSource) -> None:
    """Self-service on, no operator source, and `rows` (a default binding when none) as the
    registry snapshot, which the test's end restores with the tracker map built from it."""
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(settings, "tracker_sources_json", "")
    monkeypatch.setattr(settings, "tracker_credentials_json", "")
    monkeypatch.setattr(settings, "tracker_live_serve", True)
    for module, name in (
        (tracker_sources, "_registered"),
        (tracker_sources, "_generation"),
        (tracker_sources, "_memo"),
        (registry_sources, "_LOADED_AT"),
    ):
        monkeypatch.setattr(module, name, getattr(module, name))
    tracker_sources.reset_for_tests()
    store_loom.reset_for_tests()
    src.reset_cache_for_tests()
    registry_sources.reset_for_tests(list(rows) or [loom_row()])


def reach(
    monkeypatch: pytest.MonkeyPatch,
    verdicts: Mapping[str, bool | None],
    *,
    restricted: Sequence[str] = (),
    strong: Sequence[tuple[str, str]] = (),
    rules: Sequence[str] = (),
    held: Withheld | None = None,
) -> None:
    """The caller's view verdict of each read namespace (False for any other), which read
    namespaces the directory classifies restricted, the `(namespace, asserter)` extractor
    versions whose links serve strong, the relations each read namespace registers as
    derived rules, what a read of the namespaces withholds (nothing for None), and no
    label loader: the plain filter."""
    from server.identity.app import namespace_classification
    from server.knowledge.app import link_audits
    from server.knowledge.app.item_links_read import StrongOnly

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        return verdicts.get(namespace, False)

    async def is_restricted(org: str, namespace: str) -> bool:
        return namespace in restricted

    async def downgrade_for(org: str, namespaces: Any) -> StrongOnly:
        return StrongOnly(frozenset(strong))

    async def load_relations(org: str, namespace: str) -> relations.RelationIndex:
        return relations.index([relations.RelationDef(r, derived=RULE) for r in rules])

    async def withheld(org: str, namespaces: Sequence[str]) -> Withheld:
        return held if held is not None else Withheld()

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(namespace_classification, "is_restricted", is_restricted)
    monkeypatch.setattr(link_audits, "downgrade_for", downgrade_for)
    monkeypatch.setattr(loom_gate, "load_relations", load_relations)
    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(settings, "auth_required", False)


@dataclass
class Captured:
    tag: str
    sql: str
    params: dict[str, Any]


@dataclass
class LoomGate:
    """The source gate over a binding on Loom's store: the real read scope, statements
    answered by `respond` with the scope's values bound, edge reads answered by `edges`."""

    respond: Respond = no_rows
    # the tracker namespaces the directory classifies restricted
    restricted: set[str] = field(default_factory=set)
    edge_rows: list[dict[str, Any]] = field(default_factory=list)
    statements: list[Captured] = field(default_factory=list)
    edge_calls: list[tuple[tuple[str, ...], tuple[str, ...] | None]] = field(default_factory=list)
    scopes: list[ReadScope] = field(default_factory=list)

    async def refresh_sources(self) -> None:
        return None

    async def active_binding(self, cfg: Any) -> Any:
        return cfg

    def configured(self, cfg: Any) -> bool:
        return loom_gate.configured(cfg)

    async def ensure_contract(self, cfg: Any) -> None:
        await loom_gate.ensure(cfg)

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return namespace in self.restricted

    async def relations(self, org: str, namespace: str) -> RelationNames:
        return RelationNames.of(relations.index(()))

    async def read_scope(self, cfg: Any) -> ReadScope:
        scope = await loom_gate.read_scope(cfg)
        self.scopes.append(scope)
        return scope

    async def edges(
        self, source: Any, refs: Sequence[str], rel_types: Sequence[str] | None
    ) -> list[dict[str, Any]]:
        self.edge_calls.append((tuple(refs), None if rel_types is None else tuple(rel_types)))
        return [e for e in self.edge_rows if e["src_ref"] in refs]

    async def query_rows(
        self,
        sql: str,
        params: dict[str, Any],
        *,
        cfg: Any,
        scope: ReadScope,
        tag: str,
        max_execution_s: float | None,
        query_settings: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        bound = {**params, **scope.params}
        self.statements.append(Captured(tag, sql, bound))
        return self.respond(sql, bound)


def install(monkeypatch: pytest.MonkeyPatch, gate: LoomGate) -> LoomGate:
    monkeypatch.setattr(base, "_gate", gate)
    return gate
