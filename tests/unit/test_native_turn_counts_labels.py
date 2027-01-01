"""What the source reads show of a native source's turns and of its mining follows the
caller's labels.

A native source's document can carry a removal entry: a labelled write over its address
stores the entry, and the sync's later writes keep the row's label
(`documents.STICKY_COLUMNS`). Once the entry's rule lapses, a reader who does not hold it is
not served the document. A turn records its counts once, over every document it reads (the
sync block's counts, held files, block issues and error, the listing progress, the pass
records' counts and write rate, the extractor counters and the re-derivation lap), and the
mining worker keeps its counts once, over every document it mines (pending, mined, failed,
queued, the day's spend and whether it still backfills). None of them can be counted again
for one caller, so `knowledge.source.list` and `knowledge.source.inspect` show them only to
a caller whose scope keeps every row of the namespace and of its shadow
(`served_counts.counts_whole`), decided before any of them is read, and say they were not
made (`counts_withheld`); `knowledge.catalog` and `knowledge.source.list_org` decide the
same for each namespace (`served_counts.rows_whole`). Such a caller still reads when the
source was asked for and synced, its status and what holds it.

Each two-worlds case runs two worlds that differ only in a document carrying a removal
entry the caller does not hold, which the turn and the mining counted. A defect these fail
on: an answer that tells the world with the hidden document from the one without it, or a
caller served every row who is not shown what the turn and the mining counted.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import instances, label_scope, request_work
from server.core.label_scope import LabelScope
from server.knowledge.api.models_source_health import OrgSourceRow
from server.knowledge.api.models_sources import (
    FailedCountsOut,
    KnowledgeSourceDerivation,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import (
    decision_mining,
    item_derive,
    legal_holds,
    source_health,
    source_passes,
    source_profile,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import mining, reference_rules
from server.knowledge.domain import source_profile as profiles
from server.knowledge.store import decision_mining as mining_store
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import mining_spend
from server.knowledge.store import source_passes as passes_store
from server.knowledge.store import source_rules as rules_store
from server.observability import degradations
from tests.unit.test_knowledge_sources import NS, ORG, _add, _mined, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_counts_served import _install
from tests.unit.test_source_governance_counts_served import _differs

NAME = "design-decks"
SHOWN, HIDDEN = "https://x/1", "https://x/2"
AT = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
# The source's one extractor, a shipped default, by the name its counters are kept under.
EXTRACTOR = f"default/url_references@{reference_rules.default_rule('url_references').version}"


def _detail(n: int, hidden: bool) -> dict[str, Any]:
    """The sync state a native turn leaves that read `n` documents, HIDDEN among them where
    `hidden`: its counts, a held file and a block issue at HIDDEN's address, an error that
    names it, the listing's progress, its extractor counters and the mining counts an older
    process kept in the sync state. Its status is the same in both worlds: every reader is
    shown it, as of a mirrored source."""
    held = [SHOWN, *([HIDDEN] if hidden else [])]
    return {
        "requested_at": "2026-03-01T11:00:00+00:00",
        "last_synced_at": "2026-03-01T12:00:00+00:00",
        "status": "failed",
        "error": f"could not convert {HIDDEN}" if hidden else "",
        "last_full_at": "2026-03-01T12:00:00+00:00",
        "documents_seen": n,
        "changed": n,
        "removed": n,
        "unconverted": n,
        "unconverted_reasons": {"encrypted": n},
        "skipped": n,
        "too_large": n,
        "secrets_masked": n,
        "links_written": n,
        "facets_written": n,
        "pending_extract": n,
        "extracted": n,
        "unextracted": n,
        "block_issues": [{"address": u, "block": "b", "reason": "r"} for u in held],
        "checks_held": {
            u: {"source_uri": u, "suite": "style", "suite_revision": 1, "state": "failed"}
            for u in held
        },
        "listing": {
            "started_at": "2026-03-01T11:00:00+00:00",
            "ended_at": "2026-03-01T12:00:00+00:00",
            "base_pages": n,
            "base_done": n,
            "total_estimate": n,
        },
        "extractor_counts": {EXTRACTOR: {"matched": n, "linked": n}},
    }


@dataclasses.dataclass
class _World:
    """Whether HIDDEN was read by the source's last turn and mined, and the reads made."""

    fake: _Store
    hidden: bool = False
    made: list[str] = dataclasses.field(default_factory=list)

    @property
    def n(self) -> int:
        """What a count over every stored document answers: HIDDEN counts once."""
        return 1 + self.hidden

    def enter(self, hidden: bool) -> None:
        """The world with HIDDEN or the one without it."""
        self.hidden = hidden
        detail = json.dumps(_detail(self.n, hidden))
        self.fake.states[NAME] = {"state_value": "stamp", "detail": detail}


@pytest.fixture
def world(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> _World:
    """A native Drive source that mines, with what its last turn and the mining worker
    recorded over every stored document, HIDDEN's included in the world with it: its sync
    state, its pass records and write rate, the mining counts, the day's spend and the
    backfill. Every live replica records passes and mines; inspect's documents hide none."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    _mined(fake)
    w = _World(fake)
    w.enter(False)
    fleet = instances.fleet_at_cached
    recorded = {passes_store.PASSES_MIGRATION, mining.DECISION_MINING_MIGRATION}

    async def at(migration: int) -> bool:
        return migration in recorded or await fleet(migration)

    async def last_good(org: str, nss: Any, ids: Any, since: Any) -> list[dict[str, Any]]:
        row = {"listed": w.n, "written": w.n, "unchanged": 0, "retired": 0, "failed": 0}
        row |= {"withheld": 0, "pass_id": "p1", "trigger": "schedule", "full": True}
        row |= {"started_at": AT, "last_ended_at": AT, "engine": "native"}
        return [{**row, "source_id": i, "namespace": NS} for i in ids]

    async def written(org: str, nss: Any, ids: Any, since: Any) -> dict[Any, int]:
        return {(i, NS): w.n for i in ids}

    async def kept(org: str, srcs: Any) -> dict[str, mining_store.Counts]:
        w.made.append("mining_counts")
        counts = mining_store.Counts(pending=w.n + 1, mined=w.n, failed=w.n, queued=w.n)
        return {s.source_id: counts for s in srcs}

    async def spend(org: str, srcs: Any, day: Any) -> dict[str, float]:
        w.made.append("mining_spend")
        return {sid: 0.5 * w.n for _, sid in srcs}

    async def backfilling(org: str, ids: Any) -> set[str]:
        w.made.append("mining_discovery")
        return set(ids) if w.hidden else set()

    async def none_hidden(*_: Any, **__: Any) -> set[str]:
        return set()

    async def no_hold(org: str, namespaces: Any) -> dict[str, Any]:
        return {}

    profile = profiles.SourceProfile.model_validate({"extractors": [{"default": "url_references"}]})

    async def profile_rows(org: str, namespace: str, names: list[str]) -> dict[str, list[Any]]:
        src = fake.rows[(ORG, NS, NAME)]
        return {
            NAME: [
                rules_store.profile_row(
                    src, kind, rule_id, value, created_by="ops", created_at=AT, version=1
                )
                for kind, rule_id, value in profiles.encode(profile, 1, extra={})
            ]
        }

    monkeypatch.setattr(instances, "fleet_at_cached", at)
    monkeypatch.setattr(passes_store, "last_good", last_good)
    monkeypatch.setattr(passes_store, "written_since", written)
    monkeypatch.setattr(decision_mining, "kept_counts", kept)
    monkeypatch.setattr(mining_spend, "for_day", spend)
    monkeypatch.setattr(decision_mining, "backfilling", backfilling)
    monkeypatch.setattr(documents_repo, "label_hidden", none_hidden)
    monkeypatch.setattr(legal_holds, "admin_held_sets", no_hold)
    monkeypatch.setattr(source_profile, "read_profile_rows", profile_rows)
    return w


def _read() -> dict[str, Any]:
    """The source's list entry and inspect answer."""
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME)
        )
    )
    return {
        "list": listed.sources[0].model_dump(mode="json"),
        "inspect": inspected.model_dump(mode="json"),
    }


def _scope_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """A label state that cannot be read."""

    async def down(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise RuntimeError("label state unavailable")

    monkeypatch.setattr(label_scope, "_loader", down)


def test_a_hidden_document_changes_nothing_a_native_turn_or_mining_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when list or inspect answers a caller whose labels hide a document of the
    namespace anything of a native source's turn or mining that tells the world with that
    document from the one without it: a turn count, a held file or block issue at its
    address, the error that names it, the listing's progress, a last good pass's counts,
    the write rate, an extractor counter, a mining count, the day's spend or the backfill
    flag. Fails too when either read reads the mining counts, spend or discovery state for
    such a caller, or does not say the counts were not made."""
    _install(monkeypatch, partial=True)
    seen = []
    for hidden in (False, True):
        world.enter(hidden)
        seen.append(_read())
    assert _differs(seen[0], seen[1]) == []
    assert not {"mining_counts", "mining_spend", "mining_discovery"} & set(world.made)
    for entry in (seen[1]["list"], seen[1]["inspect"]):
        assert entry["counts_withheld"] is True
        sync = entry["sync"]
        # When it was asked for and synced is still answered.
        assert (sync["requested_at"], sync["last_full_at"]) == (
            "2026-03-01T11:00:00+00:00",
            "2026-03-01T12:00:00+00:00",
        )
        assert (sync["documents_seen"], sync["checks_held"], sync["error"]) == (0, [], "")
        assert (sync["extracted"], sync["pending_extract"]) == (0, 0)
        progress = entry["progress"]
        assert (progress["scope"], progress["documents_done"]) == ("admitted", None)
        assert [p["listed"] for p in entry["last_good_pass"]] == [0]
        assert (entry["mining"]["pending"], entry["mining"]["spent_today_usd"]) == (0, 0.0)
    assert [(e["matched"], e["linked"]) for e in seen[1]["list"]["extractors"]] == [(0, 0)]


def test_a_native_turn_and_mining_counts_go_to_a_caller_served_every_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose labels hide no row of the namespace, the hidden document's
    included, is not shown what the turn and the mining counted, or is told they were
    withheld."""
    _install(monkeypatch, partial=False)
    world.enter(True)
    got = _read()
    for entry in (got["list"], got["inspect"]):
        assert "counts_withheld" not in entry
        sync = entry["sync"]
        assert (sync["documents_seen"], sync["changed"], sync["checks_held_total"]) == (2, 2, 2)
        assert sync["error"] == f"could not convert {HIDDEN}"
        assert (sync["pending_extract"], sync["extracted"], sync["mining_queued"]) == (3, 2, 2)
        assert (entry["progress"]["documents_done"], entry["progress"]["rate_per_hour"]) == (2, 2)
        assert [p["listed"] for p in entry["last_good_pass"]] == [2]
        mined = entry["mining"]
        assert (mined["pending"], mined["spent_today_usd"], mined["discovering"]) == (1, 1.0, True)
    assert [(e["matched"], e["linked"]) for e in got["list"]["extractors"]] == [(2, 2)]
    assert {"mining_counts", "mining_spend", "mining_discovery"} <= set(world.made)


def test_an_unread_scope_withholds_a_native_turn_s_counts_and_is_noted(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a list whose label scope cannot be read shows a native source's turn or
    mining counts, or fails instead of withholding them and naming the unread scope."""
    _scope_down(monkeypatch)
    world.enter(True)

    async def read() -> tuple[Any, list[str]]:
        degradations.begin()
        listed = await app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS)
        )
        return listed, list(degradations.current())

    listed, noted = asyncio.run(read())
    entry = listed.sources[0]
    assert entry.counts_withheld is True
    assert (entry.sync.documents_seen, entry.sync.extracted, entry.sync.status) == (0, 0, "failed")
    assert entry.progress is not None and entry.progress.documents_done is None
    assert not {"mining_counts", "mining_spend"} & set(world.made)
    assert any("label_scope_unread" in n for n in noted)


@pytest.mark.parametrize("partial", [True, False], ids=["labels_may_hide", "every_row"])
def test_a_native_source_s_derivation_lap_counts_follow_the_read_s_decision(
    world: _World, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """The re-derivation lap counts every document of the source it derives again. Fails
    when a caller whose labels may hide one is shown the lap's counts by list or inspect,
    or one served every row is not."""
    asked: list[bool] = []

    async def states(org: str, found: Any, stored: Any, **_: Any) -> dict[str, Any]:
        return {s.name: (s.namespace, item_derive.DeriveState()) for s in found}

    async def derivation(src: Any, stored: Any, *, counts: bool) -> KnowledgeSourceDerivation:
        asked.append(counts)
        return KnowledgeSourceDerivation()

    def shown(state: Any, *, counts: bool) -> KnowledgeSourceDerivation:
        asked.append(counts)
        return KnowledgeSourceDerivation()

    monkeypatch.setattr(item_derive, "current_states", states)
    monkeypatch.setattr(item_derive, "shown_derivation", derivation)
    monkeypatch.setattr(item_derive, "shown", shown)
    _install(monkeypatch, partial=partial)
    _read()
    assert asked == [not partial, not partial]


@pytest.mark.parametrize("partial", [True, False], ids=["labels_may_hide", "every_row"])
def test_coverage_decides_a_native_source_s_counts_by_the_caller_s_scope(
    world: _World, fake: _Store, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """The catalogue and the org's source list read a source's progress and passes with no
    decision of their own (`source_passes.coverage`). Fails when a caller whose labels may
    hide a document of the namespace is shown a native source's listing, pass counts or
    rate, or the catalogue's count of every document in their place, or has the store
    figures kept; or when one served every row is not shown them."""
    _install(monkeypatch, partial=partial)
    world.enter(True)
    src = fake.rows[(ORG, NS, NAME)]
    work = request_work.RequestWork()

    async def read() -> Any:
        with request_work.bind(work):
            return await source_passes.coverage(
                ORG,
                NS,
                [src],
                {NAME: _detail(2, True)},
                op="knowledge.catalog",
                sync_block_shown={NAME},
                admitted={NAME: 2},
            )

    covered = asyncio.run(read())[NAME]
    progress, [good] = covered.progress, covered.last_good_pass
    assert (progress.scope, progress.documents_done, progress.rate_per_hour) == (
        ("admitted", None, None) if partial else ("all", 2, 2)
    )
    assert good.listed == (0 if partial else 2)
    assert work.store_parts_withheld == partial


def test_coverage_withholds_a_native_source_s_counts_where_the_scope_is_unread(
    world: _World, fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when coverage shows a native source's counts where the caller's label scope
    cannot be read, or fails the read instead of withholding them and naming the unread
    scope."""
    _scope_down(monkeypatch)
    src = fake.rows[(ORG, NS, NAME)]

    async def read() -> tuple[Any, list[str]]:
        degradations.begin()
        covered = await source_passes.coverage(
            ORG, NS, [src], {NAME: _detail(2, True)}, op="knowledge.catalog", sync_block_shown=()
        )
        return covered, list(degradations.current())

    covered, noted = asyncio.run(read())
    assert covered[NAME].progress.documents_done is None
    assert any("label_scope_unread" in n for n in noted)


@pytest.mark.parametrize("partial", [True, False], ids=["labels_may_hide", "every_row"])
def test_an_org_list_row_shows_a_native_turn_s_error_and_failures_as_the_list_does(
    world: _World, fake: _Store, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """`knowledge.source.list_org` answers a row's error, failed items and lagging container
    as the namespace's list shows them. Fails when a caller whose labels may hide a document
    of the namespace is shown them for a native source, whose turn wrote them over every
    document, or its pass counts; or when one served every row is not."""

    async def every_sync_block(srcs: Any) -> set[str]:
        return {s.source_id for s in srcs}

    monkeypatch.setattr(app, "sync_blocks_shown", every_sync_block)
    _install(monkeypatch, partial=partial)
    src = fake.rows[(ORG, NS, NAME)]
    row = OrgSourceRow(
        namespace=NS,
        name=NAME,
        kind="gdrive",
        detail=f"could not convert {HIDDEN}",
        failed_counts=FailedCountsOut(item=2),
        lagging_container="Design",
    )
    kept = source_health._Kept(src, _detail(2, True), {"last_full_at": "t"}, row)
    [out] = asyncio.run(source_health._listed(ORG, [kept]))
    if partial:
        assert (out.detail, out.failed_counts, out.lagging_container) == ("", None, "")
        assert out.progress is not None and out.progress.documents_done is None
    else:
        assert out.detail == f"could not convert {HIDDEN}"
        assert out.failed_counts == FailedCountsOut(item=2)
        assert out.progress is not None and out.progress.documents_done == 2
    assert out.last_full_at == "t"
