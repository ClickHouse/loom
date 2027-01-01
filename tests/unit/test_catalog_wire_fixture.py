"""The dashboard's `knowledge.catalog` types are the server's: each interface in
frontend/src/api/catalog.ts names the fields of its server model, and
`frontend/src/api/catalog.fixture.json`, a viewer's and a namespace admin's page and a live
source's card written from the server models, type-checks against those interfaces
(`catalog.test.ts`) and feeds the Catalogue's tests. `LOOM_UPDATE_CATALOG_FIXTURE=1` writes
the file again.

The pages' values are picked to exercise each part of a card; what turns on who reads it
(the admin parts, what a reader is sent of a mirrored source) and the defaults the server
fills (a source card's lifecycle, no admin choice of mode) are held to the answers
`knowledge.catalog` gives a viewer and a namespace admin over the fake stores of
test_catalog_cards.py."""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from server.core.read_envelope import AudienceEcho, Envelope, NextCall
from server.knowledge.api.models_catalog import (
    CardLifecycle,
    CardLintFinding,
    CatalogCard,
    CatalogItem,
    ClocksView,
    ClockView,
    CompositeCardView,
    ContractView,
    CostView,
    DataSetView,
    ExampleResult,
    KnowledgeCatalogInput,
    KnowledgeCatalogOutput,
    KnowledgeSourceRate,
    LagBoundsView,
    LinkPatternView,
    LiveCardView,
    LiveOperationView,
    LiveParamView,
    ModeAdvice,
    ModeMove,
    ModeView,
    PendingItem,
    ProbeView,
    PushedSet,
    QualificationView,
    RevisionView,
    RungView,
    SourceCardSummary,
    TermsView,
    WordView,
)
from server.knowledge.app import catalog, composites
from server.knowledge.domain import composites as composite_dom
from server.knowledge.domain.catalog_card import CardExample, ExpectedCall, ExpectedProperty
from server.knowledge.store.composites import CompositeRow
from server.settings.catalog import COMPOSITE_PARTS_CEILING
from tests.fixtures.composite_decl import composite_decl
from tests.unit import test_catalog_cards as world_of

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "frontend/src/api/catalog.fixture.json"
CATALOG_TS = ROOT / "frontend/src/api/catalog.ts"

AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
NS = "eng"
ROLLING = RungView(name="rolling", days=28)
MODE = ModeView(
    computed=ROLLING,
    capability_ceiling=RungView(name="index"),
    terms_ceiling=RungView(name="index"),
    missing=["list_changes"],
)
EXAMPLES = [
    CardExample(query="Which runbook covers a failed deploy?", tags=["team:platform"]),
    CardExample(
        query="Who owns the paging rota?",
        fields=["label"],
        expected_call=ExpectedCall(op="knowledge.search", arguments={"top_k": 3}),
        expected_property=ExpectedProperty(min_hits=2, contains="rota"),
    ),
    CardExample(query="What changed in the release checklist?"),
]


def _contract(
    words: dict[str, WordView], mode: ModeView, *, qualified: bool = False
) -> ContractView:
    """The contract a card's mode, words and data set are read from; `qualified` fills
    the qualification report, the waiting request, the link pattern and the revision a
    worker source's contract carries to an admin, so the fixture types every field."""
    pattern = LinkPatternView(
        pattern="https://docs.example.com/pages/{id}", proven=True, proven_at=AT
    )
    revision = RevisionView(
        spec_digest="cd" * 32,
        requested_at=AT,
        words=words,
        link_pattern=LinkPatternView(
            pattern="https://docs.example.com/p/{id}",
            proven=False,
            reason="link_pattern:no_match (fixture e0/page-2.json)",
        ),
        qualification=QualificationView(stage="live", api_version="v2", ran_at=AT),
        refusal="link_pattern_failed",
    )
    return ContractView(
        engine="native",
        words=words,
        lag_bounds=LagBoundsView(
            content_s=900, permissions_s=3600, discoverability_s=3600, deletion_s=259200
        ),
        terms=TermsView(storage="bounded", bounded_days=30, note="Copies kept 30 days."),
        credential_mode="service",
        data_sets=[DataSetView(name="documents", mode=mode)],
        qualification=(
            QualificationView(stage="live", api_version="v2", ran_at=AT, requalify=True)
            if qualified
            else None
        ),
        qualify_requested_at=AT if qualified else None,
        link_pattern=pattern if qualified else None,
        revision=revision if qualified else None,
    )


def _advice(*, admin: bool) -> ModeAdvice:
    """A move from rolling to live of a copy seldom read at a cost, its figures and the
    right to apply it an admin's alone."""
    return ModeAdvice(
        computed_at=AT,
        window_days=30,
        moves=[
            ModeMove(
                data_set="documents",
                current=ROLLING,
                to=RungView(name="live"),
                reasons=["reads_low", "cost_high"],
                signals={"reads_per_week": 0.2, "sync_cost_usd": 6.5} if admin else None,
                applicable=admin,
            )
        ],
    )


def _runbooks(*, admin: bool) -> CatalogCard:
    """A source every reader of the namespace reads: every part filled, a probe that found
    nothing for one example, mode advice, and to an admin its spend, budget, lint,
    qualification and the advice's figures."""
    words = {
        "listing": WordView(declared=True, proven=True, proven_at=AT),
        "list_changes": WordView(declared=True, proven=False, reason="no_report" if admin else ""),
    }
    return CatalogCard(
        name="runbooks",
        namespace=NS,
        kind="web",
        engine="native",
        authority="authoritative",
        owner="namespace",
        state="current",
        description="Holds the team's runbooks since 2024; dates are edit dates.",
        tags=["team:platform"],
        documents=120,
        facet_prefixes=["created:", "path:"],
        mode=MODE,
        quality_tier="rolling",
        capabilities=words,
        clocks=ClocksView(
            content=ClockView(at=AT, bound_s=900, state="current"),
            permissions=None,
            discoverability=ClockView(bound_s=0, state="not_applicable"),
            deletion=ClockView(at=AT, bound_s=259200, state="behind"),
        ),
        data_sets=[DataSetView(name="documents", mode=MODE)],
        items=[
            CatalogItem(
                key="folder:ops",
                name="Operations",
                visibility="full",
                description="Deploy and incident runbooks.",
                tags=["topic:incidents"],
                documents=80,
                oldest_at=AT,
                newest_at=AT,
                content_state="current",
            )
        ],
        tags_pending=False,
        lifecycle=CardLifecycle(
            status="current", archived_on=date(2027, 1, 31), preferred=["eng/handbook"]
        ),
        card_lint=(
            [
                CardLintFinding(
                    rule="missing_limits",
                    action="advise",
                    field="description",
                    detail="where it stops",
                )
            ]
            if admin
            else None
        ),
        examples=EXAMPLES,
        probe=ProbeView(
            ran_at=AT,
            failing=True,
            examples=[
                ExampleResult(example=0, outcome="ok", card_rank=1),
                ExampleResult(example=1, outcome="no_hit", reason="min_hits", card_rank=3),
                ExampleResult(example=2, outcome="unknown", reason="TimeoutError"),
            ],
            hit_at_1=0.5,
        ),
        missing_fields=["label"],
        rate=(
            KnowledgeSourceRate(
                state="throttled",
                declared_rps=2.0,
                learned_rps=0.5,
                rate_rps=0.5,
                rate_limited_24h=3,
            )
            if admin
            else None
        ),
        cost_30d=(
            CostView(embedding_usd=0.42, extraction_usd=0.1, includes_mirrors=True)
            if admin
            else None
        ),
        contract=_contract(words, MODE, qualified=admin),
        mode_advice=_advice(admin=admin),
    )


def _private(*, admin: bool) -> CatalogCard:
    """A mirrored chat source: a viewer reads its content clock and none of its items; an
    admin its clocks as codes, its private channel `p` by name and the channel waiting for
    its notice, its budget, none recorded yet, and its spend without its mirror's."""
    mode = ModeView(
        computed=RungView(name="index"),
        capability_ceiling=RungView(name="index"),
        terms_ceiling=RungView(name="index"),
    )
    # The same words as the other card's: a JSON import types a list of cards with
    # different capability keys as optional undefined ones, which no record admits.
    words = {
        "listing": WordView(declared=True, proven=True, proven_at=AT),
        "list_changes": WordView(declared=False, proven=False),
    }
    return CatalogCard(
        name="private-chat",
        namespace=NS,
        kind="slack",
        engine="native",
        owner="namespace",
        state="behind",
        documents=4,
        facet_prefixes=["channel:", "created:"],
        mode=mode,
        quality_tier="indexed_mirrored",
        capabilities=words,
        data_sets=[DataSetView(name="documents", mode=mode)],
        clocks=ClocksView(
            content=ClockView(at=AT, bound_s=900, state="behind"),
            permissions=ClockView(bound_s=3600, state="current") if admin else None,
            discoverability=ClockView(bound_s=0, state="not_applicable") if admin else None,
            deletion=ClockView(bound_s=259200, state="withheld") if admin else None,
        ),
        items=(
            [
                CatalogItem(
                    key="channel:P001",
                    name="p",
                    visibility="name_only",
                    follow_state="ok",
                    confirmation="confirmed",
                    listing_state="stale",
                )
            ]
            if admin
            else []
        ),
        pending_notice=(
            [
                PendingItem(
                    namespace=NS,
                    source="private-chat",
                    item_key="channel:W002",
                    name="incident-review",
                    private=True,
                    pending_since=AT,
                    age_s=10800,
                )
            ]
            if admin
            else []
        ),
        lifecycle=CardLifecycle(),
        card_lint=[] if admin else None,
        rate=KnowledgeSourceRate() if admin else None,  # no budget recorded yet
        cost_30d=(
            CostView(embedding_usd=0.0034, extraction_usd=0.0, includes_mirrors=False)
            if admin
            else None
        ),
        contract=_contract(words, mode),
    )


def _page(*, admin: bool) -> KnowledgeCatalogOutput:
    return KnowledgeCatalogOutput(
        sources=[_runbooks(admin=admin), _private(admin=admin)],
        repository_sets=[
            CatalogCard(
                type="repository_set",
                name="repo:acme-docs",
                namespace=NS,
                kind="repository",
                engine="native",
                owner="namespace",
                state="unknown",
                description="The design notes of the acme repository.",
                documents=12,
            )
        ],
        pushed_sets=[PushedSet(namespace=NS, tag="release:2026.12", documents=3, newest_at=AT)],
        summary=[f"{NS}/follow: follows 500 channels"],
    )


def _live() -> CatalogCard:
    """A live source's card, as its provider builds it: one operation, whose parameters
    fill every field, with its last probe and its call, and its one table's schema card."""
    live = RungView(name="live")
    address = f"{NS}/events/errors_by_service"
    return CatalogCard(
        type="registration",
        name="events",
        namespace=NS,
        kind="live_clickhouse",
        engine="native",
        owner="namespace",
        state="current",
        description="Error events of the acme services.",
        date_kind="event",
        mode=ModeView(computed=live, capability_ceiling=live, terms_ceiling=live),
        quality_tier="live",
        live=LiveCardView(
            source_name="events",
            engine="clickhouse",
            active_spec="9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            operations=[
                LiveOperationView(
                    id="errors_by_service",
                    address=address,
                    kind="query",
                    title="Errors by service",
                    description="Error counts of each service over a window.",
                    params=[
                        LiveParamView(
                            name="start",
                            type="datetime",
                            required=True,
                            max_range_s=86400.0,
                            pair="end",
                            description="The window's start, included.",
                        ),
                        LiveParamView(name="level", type="enum", values=["error", "fatal"]),
                    ],
                    columns=[("service", "String"), ("errors", "UInt64")],
                    probe_state="failing",
                    probed_at=AT,
                    probe_reason="TimeoutError",
                    example=NextCall(
                        op="live.query",
                        arguments={"calls": [{"op": address, "params": {"start": "now-1h"}}]},
                    ),
                )
            ],
            schema_cards=["live-card:events:db.errors"],
        ),
    )


def _composite() -> CatalogCard:
    """An approved composite read's card, as its provider builds it: the declaration
    fixture's parameter, its four parts and its call."""
    decl = composite_dom.parse(composite_decl(), max_parts=COMPOSITE_PARTS_CEILING)
    row = CompositeRow(
        org="acme",
        namespace=NS,
        name=decl.name,
        digest=composite_dom.digest(decl),
        description=decl.description,
        declaration=composite_dom.declaration_json(decl),
        state="approved",
        set_at=AT,
        approved_at=AT,
        version=1,
    )
    return composites._card(row, decl)


def _written() -> dict[str, Any]:
    return {
        "viewer": _page(admin=False).model_dump(mode="json"),
        "admin": _page(admin=True).model_dump(mode="json"),
        "live": _live().model_dump(mode="json"),
        "composite": _composite().model_dump(mode="json"),
    }


# Fails when a server model's change is not written to the fixture the dashboard's types
# are checked against.
def test_the_fixture_is_the_server_models_answer() -> None:
    written = _written()
    text = json.dumps(written, indent=2, ensure_ascii=False) + "\n"
    if os.environ.get("LOOM_UPDATE_CATALOG_FIXTURE") == "1":
        FIXTURE.write_text(text, encoding="utf-8")
    assert json.loads(FIXTURE.read_text(encoding="utf-8")) == written, (
        "frontend/src/api/catalog.fixture.json is stale: run with LOOM_UPDATE_CATALOG_FIXTURE=1"
    )


def _gated(card: dict[str, Any]) -> dict[str, Any]:
    """What of a dumped card turns on who reads it, or on a default the server fills: the
    admin parts (the spend's mirror rule with it), the lifecycle, an admin's choice of
    mode, how its items show, its private waiting channels and, of a mirrored source, the
    clocks the reader is sent."""
    clocks = card["clocks"] or {}
    return {
        "rate": card["rate"] is None,
        "cost_30d": card["cost_30d"] and card["cost_30d"]["includes_mirrors"],
        "card_lint": card["card_lint"] is None,
        "lifecycle": card["lifecycle"] is None,
        "admin_choice": (card["mode"] or {}).get("admin_choice") is None,
        "items": sorted({item["visibility"] for item in card["items"]}),
        "waiting": [p["private"] for p in card["pending_notice"]],
        "clocks": sorted(k for k, v in clocks.items() if v) if card["name"] == "private" else [],
    }


def _served(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A viewer's and a namespace admin's answer over the catalogue tests' fake stores, to
    the request the dashboard sends each (`lint` for an admin alone): a source every reader
    reads and a mirrored one whose item no list admits, each with a stored card and spend,
    a private channel waiting for its notice and a repository set."""
    world = world_of._World(
        {world_of.NS: [world_of.SHARED, world_of.PRIVATE]}, world_of._stats()
    ).install(monkeypatch)
    waiting = world_of.NOW - timedelta(hours=3)
    world.stats.append(
        world_of._waiting(world_of.PRIVATE, world_of.MIRROR, "channel:w", waiting, private=True)
    )
    for src in (world_of.SHARED, world_of.PRIVATE):
        # A stored card each, as the fixture's sources have: an admin's lint reads it.
        world.cards[(src.name, src.source_id)] = {}
    world.costs = {s.source_id: (0.1, 0.0) for s in (world_of.SHARED, world_of.PRIVATE)}
    world_of._with_sets(world)
    out: dict[str, Any] = {}
    for role, admin in (("viewer", set()), ("admin", {world_of.NS})):
        world.admin = admin
        answer = catalog.handle_catalog(
            KnowledgeCatalogInput(org=world_of.ORG, namespace=world_of.NS, lint=bool(admin))
        )
        out[role] = asyncio.run(answer).model_dump(mode="json")
    return out


# Fails when the fixture sends a reader a part the server leaves out for them, or leaves
# out one it sends, or holds a default the server does not send, so the dashboard's tests
# read an answer no server gives.
def test_the_fixtures_reader_parts_are_the_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    served, written = _served(monkeypatch), _written()
    for role in ("viewer", "admin"):
        server, fixture = served[role], written[role]
        mirrored = [c for c in server["sources"] if c["name"] == "private"]
        shared = [c for c in server["sources"] if c["name"] == "chat"]
        for card, like in zip(fixture["sources"], [*shared, *mirrored], strict=True):
            mine = _gated({**card, "name": like["name"]})
            assert mine == _gated(like), (role, card["name"])
        for card, like in zip(fixture["repository_sets"], server["repository_sets"], strict=True):
            assert _gated(card) == _gated(like), (role, card["name"])
        assert bool(fixture.get("ignored_args")) == bool(server.get("ignored_args")), role
    # Why a word is unproven is an admin's alone.
    reasons = [
        w["reason"] for c in written["viewer"]["sources"] for w in c["capabilities"].values()
    ]
    assert not any(reasons)


def _keys(value: Any, model: type[BaseModel], found: set[str]) -> None:
    """Every field of `model` the dumped `value` (or any value nested in it) carries."""
    if isinstance(value, dict):
        found.update(k for k in value if k in model.model_fields)
        for v in value.values():
            _keys(v, model, found)
    elif isinstance(value, list):
        for v in value:
            _keys(v, model, found)


# The models the dashboard reads a catalogue answer through, each to its interface.
MIRRORED: dict[str, type[BaseModel]] = {
    "WordView": WordView,
    "RungView": RungView,
    "ModeView": ModeView,
    "ClockView": ClockView,
    "ClocksView": ClocksView,
    "DataSetView": DataSetView,
    "LagBoundsView": LagBoundsView,
    "TermsView": TermsView,
    "QualificationView": QualificationView,
    "LinkPatternView": LinkPatternView,
    "RevisionView": RevisionView,
    "ContractView": ContractView,
    "CatalogItem": CatalogItem,
    "PendingItem": PendingItem,
    "ExampleResult": ExampleResult,
    "ProbeView": ProbeView,
    "CardExample": CardExample,
    "ExpectedCall": ExpectedCall,
    "ExpectedProperty": ExpectedProperty,
    "CardLifecycle": CardLifecycle,
    "CostView": CostView,
    "ModeMove": ModeMove,
    "ModeAdvice": ModeAdvice,
    "CardLintFinding": CardLintFinding,
    "SourceCardSummary": SourceCardSummary,
    "LiveParamView": LiveParamView,
    "LiveOperationView": LiveOperationView,
    "LiveCardView": LiveCardView,
    "CompositeCardView": CompositeCardView,
    "CatalogCard": CatalogCard,
    "PushedSet": PushedSet,
}


def _interfaces() -> dict[str, set[str]]:
    """Each interface of catalog.ts by name, with the names of its fields."""
    out: dict[str, set[str]] = {}
    for name, body in re.findall(
        r"^export interface (\w+) \{\n(.*?)^\}", CATALOG_TS.read_text(), re.M | re.S
    ):
        out[name] = set(re.findall(r"^  (\w+)\??:", body, re.M))
    return out


# Fails when a dashboard type lacks a field its server model answers, names one the server
# does not send, or the fixture leaves a field out, so the type check would not see it.
def test_each_dashboard_type_names_its_server_models_fields() -> None:
    interfaces = _interfaces()
    page = _written()
    for name, model in MIRRORED.items():
        assert interfaces.get(name) == set(model.model_fields), name
        if model is not SourceCardSummary:  # the card of inspect and a write, not this op's
            found: set[str] = set()
            _keys(page, model, found)
            # A card leaves these out when false, and no page of the fixture sets them.
            assert found >= set(model.model_fields) - {"continued", "counts_withheld"}, name
    # The answer's own fields, less the envelope's and the audience echo's, which the
    # dashboard does not read.
    output = set(KnowledgeCatalogOutput.model_fields)
    unread = set(Envelope.model_fields) | set(AudienceEcho.model_fields)
    assert interfaces["KnowledgeCatalogOutput"] <= output
    assert output - unread <= interfaces["KnowledgeCatalogOutput"]
