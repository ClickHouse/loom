"""The mirrored-item rule, `catalog_card.visible_item`, over every input, the viewer the
catalogue builds from the caller's grants, and a card's tier, items and clocks read per
reader for every access but a namespace-wide one."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.reach import Audience, Reach, bound
from server.knowledge.api.models_catalog import CatalogCard, SourceCardSummary
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerQualification
from server.knowledge.app import catalog, conformance
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.catalog_card import Viewer, access_digest, visible_item
from server.knowledge.domain.contract_choice import card_contract
from server.knowledge.domain.source_contract import PERSON_LISTING, WORDS, Word
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store.catalog import stat_row
from server.operations.base import Role

MEMBER = Viewer(namespace_admin=False, platform_admin=False)
ADMIN = Viewer(namespace_admin=True, platform_admin=False)
PLATFORM = Viewer(namespace_admin=False, platform_admin=True)
BOTH = Viewer(namespace_admin=True, platform_admin=True)
VIEWERS = (MEMBER, ADMIN, PLATFORM, BOTH)

# The rule as a table: (item_private, mirrored, admitted) and what MEMBER, ADMIN, PLATFORM
# and BOTH see. An item every reader of the namespace sees is full; a mirrored item is
# full when its access lists admit the reader, and to a platform admin; a namespace admin
# sees any other by name; anyone else sees nothing.
RULE = {
    (False, False, False): ("full", "full", "full", "full"),
    (False, False, True): ("full", "full", "full", "full"),
    (False, True, False): ("hidden", "name_only", "full", "full"),
    (False, True, True): ("full", "full", "full", "full"),
    (True, False, False): ("hidden", "name_only", "full", "full"),
    (True, False, True): ("hidden", "name_only", "full", "full"),
    (True, True, False): ("hidden", "name_only", "full", "full"),
    (True, True, True): ("full", "full", "full", "full"),
}


@pytest.mark.parametrize(
    ("item_private", "mirrored", "admitted", "viewer", "seen"),
    [
        (*inputs, v, seen)
        for inputs, row in RULE.items()
        for v, seen in zip(VIEWERS, row, strict=True)
    ],
)
def test_visible_item_follows_the_rule(
    item_private: bool, mirrored: bool, admitted: bool, viewer: Viewer, seen: str
) -> None:
    assert visible_item(item_private, mirrored, admitted, viewer) == seen


# A channel waiting for its notice has no copies, so no access list admits anyone: a
# public one shows to every reader, a private one to an admin alone, whether its source is
# mirrored or the reader admitted.
PENDING = {False: ("full", "full", "full", "full"), True: ("hidden", "full", "full", "full")}


@pytest.mark.parametrize(
    ("item_private", "mirrored", "admitted", "viewer", "seen"),
    [
        (private, mirrored, admitted, v, seen)
        for private, row in PENDING.items()
        for mirrored in (False, True)
        for admitted in (False, True)
        for v, seen in zip(VIEWERS, row, strict=True)
    ],
)
def test_a_waiting_channel_shows_by_its_privacy_alone(
    item_private: bool, mirrored: bool, admitted: bool, viewer: Viewer, seen: str
) -> None:
    assert visible_item(item_private, mirrored, admitted, viewer, pending=True) == seen


def test_the_access_digest_keys_only_a_mirrored_list() -> None:
    assert access_digest('{"users":["m@example.com"]}', mirrored=False) == ""
    one = access_digest('{"users":["m@example.com"]}', mirrored=True)
    assert len(one) == 64
    assert one != access_digest('{"users":["o@example.com"]}', mirrored=True)
    assert access_digest("", mirrored=True) != ""  # a list that admits no one is one row too


@pytest.mark.parametrize(("reach", "admin"), [(True, True), (False, False), (None, False)])
def test_an_unverifiable_admin_grant_is_no_grant(
    monkeypatch: pytest.MonkeyPatch, reach: bool | None, admin: bool
) -> None:
    asked: list[Any] = []

    async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
        asked.append((org, namespace, role))
        return reach

    monkeypatch.setattr(catalog.authz, "row_reach", row_reach)
    viewer = asyncio.run(catalog._viewer(None, "acme", "team"))
    assert viewer == Viewer(namespace_admin=admin, platform_admin=False)
    assert asked == [("acme", "team", Role.ADMIN)]


def test_a_read_narrowed_to_an_audience_is_no_administrator_of_the_catalogue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the catalogue reads a request narrowed to an audience as a namespace
    admin or a platform admin, or asks the gate for the admin role to decide it, or when
    a request for the caller alone that holds both roles reads as neither."""
    asked: list[Any] = []

    async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
        asked.append((org, namespace, role))
        return True

    monkeypatch.setattr(catalog.authz, "row_reach", row_reach)
    monkeypatch.setattr(catalog.authz, "is_platform_admin", lambda auth: True)
    with bound(Reach(org="acme", audience=Audience("group", name="g", sent="group:g"))):
        assert asyncio.run(catalog._viewer(None, "acme", "team")) == MEMBER
    assert asked == []
    assert asyncio.run(catalog._viewer(None, "acme", "team")) == BOTH
    assert asked == [("acme", "team", Role.ADMIN)]


# A card's per-reader parts by the source's access

NS = "support"
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
DIGEST = "ab" * 32
M_LIST = json.dumps({"users": ["m@example.com"]})
# The words an index needs in a team's namespace besides the access word, then with the
# observed source's own.
INDEX_WORDS: tuple[Word, ...] = ("listing", "list_changes", "removal_evidence", "service_auth")
PROVEN = (*INDEX_WORDS, PERSON_LISTING)


def _worker(access: str) -> KnowledgeSource:
    """A worker source whose copies `access` places, its row encoded as a namespace-wide
    one's, since the assignment encoder refuses an access other than namespace or
    mirrored."""
    config = AssignedSourceConfig(
        version=1,
        reader="sitemap",
        ref="docs-1",
        generation=1,
        profile_digest=DIGEST,
        selection="listed",
        changed_since=False,
        max_documents=100,
        paused=False,
    )
    row = encode_assigned_source(
        org="acme",
        namespace=NS,
        name="docs",
        source_id="22222222-2222-4333-8444-555555555555",
        worker_subject="sa:worker",
        registrant="sa:control",
        access=NAMESPACE_ACCESS,
        config=config,
        items=(AssignedItem(id="site"),),
    )
    return dataclasses.replace(row, access=access)


def _detail(proven: tuple[Word, ...]) -> dict[str, Any]:
    """A sync state holding a live report that proves `proven` for DIGEST."""
    results: list[dict[str, Any]] = [
        {"word": w, "outcome": "proven" if w in proven else "not_claimed"} for w in WORDS
    ]
    if PERSON_LISTING in proven:
        results[WORDS.index(PERSON_LISTING)]["enumeration_complete"] = True
    report = KnowledgeSourceWorkerQualification.model_validate(
        {"spec_digest": DIGEST, "stage": "live", "results": results, "ran_at": NOW.isoformat()}
    )
    detail, status = conformance.recorded(
        {}, report, profile_digest=DIGEST, done=True, now=NOW, claimed_at=NOW
    )
    assert status == "stored"
    return detail


def _stats(src: KnowledgeSource) -> catalog._Stats:
    """One item, counted under one access list, and every clock current."""
    clock = {"at": NOW.isoformat(), "bound_s": 3600, "state": "current"}
    body = {
        "clocks": dict.fromkeys(("content", "permissions", "discoverability", "deletion"), clock)
    }

    def row(kind: Any, **columns: Any) -> Any:
        return dict(
            stat_row(
                "acme",
                NS,
                src.source_id,
                home_namespace=NS,
                source_name=src.name,
                kind=kind,
                computed_at=NOW,
                **columns,
            )
        )

    item = row("item", item_key="", item_name="site", listing_state="fresh")
    count = row("count", item_key="", access_json=M_LIST, documents=3)
    return catalog._Stats(json.dumps(body), items=[item], counts=[count], counted=True)


def _seen_card(
    access: str, viewer: Viewer, *, admitted: bool = False, proven: tuple[Word, ...] = PROVEN
) -> CatalogCard:
    src = _worker(access)
    sets = frozenset({(NS, src.source_id, M_LIST)}) if admitted else frozenset()
    seen = catalog._Seen(_stats(src), sets, viewer, viewer.namespace_admin)
    return catalog._card(
        src,
        SourceCardSummary(),
        card_contract(None),
        _detail(proven),
        seen,
        {},
        want=catalog._Want(parts=None, include_items=True),
        lint=False,
        now=NOW,
    ).card


@pytest.mark.parametrize(
    ("access", "tier"),
    [(NAMESPACE_ACCESS, "indexed_namespace"), ("observed", "indexed_mirrored")],
)
def test_an_observed_index_is_indexed_per_reader(access: str, tier: str) -> None:
    """Fails when an observed source at `index` claims reach over the whole namespace."""
    card = _seen_card(access, ADMIN)
    assert card.mode is not None and card.mode.computed.name == "index"
    assert card.quality_tier == tier


@pytest.mark.parametrize(
    ("access", "missing"),
    [(MIRRORED_ACCESS, ["document_permissions"]), ("observed", [PERSON_LISTING]), ("other", [])],
)
def test_a_card_names_the_word_that_proves_who_reads_its_copies(
    access: str, missing: list[str]
) -> None:
    """Over every word an index needs but the access words, a source stops at `live`, and
    the copy rung above it misses the word of its own access; an access no build knows
    misses nothing, since no word would keep its copies."""
    card = _seen_card(access, ADMIN, proven=(*INDEX_WORDS, "live_ops"))
    assert card.mode is not None and card.mode.computed.name == "live"
    assert card.mode.missing == missing and card.quality_tier == "live"


@pytest.mark.parametrize("access", ["observed", MIRRORED_ACCESS, "other"])
def test_an_item_read_per_reader_shows_to_the_readers_its_copies_admit(access: str) -> None:
    """Fails when an observed source's item, or one of an access no build knows, shows in
    full to a reader none of its copies admits, as a namespace-wide item does."""
    seen = {
        (viewer, admitted): [
            i.visibility for i in _seen_card(access, viewer, admitted=admitted).items
        ]
        for viewer in (MEMBER, ADMIN)
        for admitted in (False, True)
    }
    assert seen == {
        (MEMBER, False): [],
        (ADMIN, False): ["name_only"],
        (MEMBER, True): ["full"],
        (ADMIN, True): ["full"],
    }
    assert [i.visibility for i in _seen_card(NAMESPACE_ACCESS, MEMBER).items] == ["full"]


def test_a_viewer_below_namespace_admin_sees_an_observed_sources_content_clock_alone() -> None:
    clocks = _seen_card("observed", MEMBER).clocks
    assert clocks is not None and clocks.content is not None
    assert (clocks.permissions, clocks.discoverability, clocks.deletion) == (None, None, None)
    shared = _seen_card(NAMESPACE_ACCESS, MEMBER).clocks
    assert shared is not None and shared.permissions is not None
    assert shared.permissions.at is not None
