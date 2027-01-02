"""What the source reads show of a shared source's turns and of its mining follows the
caller's labels.

A shared source's document (a source with a shared connection whose copies live in the
namespace, `domain.served`) can carry a removal entry: a labelled write over its address
stores the entry, and the sync's later writes keep the row's label
(`documents.STICKY_COLUMNS`). Once the entry's rule lapses, a reader who does not hold it is
not served the document. A turn records its counts once, over every document it reads (the
sync block's counts, held and failed files, block issues and error, the listing progress,
the pass records' counts and write rate, the extractor counters, the re-derivation lap, a
team's documents, a channel's oldest message and the copies past the API window, and the
listing a retirement decision recorded), and the mining worker keeps its counts once, over
every document it mines (pending, mined, failed, queued, the day's spend and whether it
still backfills). None of them can be counted again for one caller, so
`knowledge.source.list` and `knowledge.source.inspect` show them only to a caller whose
scope keeps every row of the namespace and of its shadow (`source_passes.counts_decided`),
decided before any of them is read, and say they were not made (`counts_withheld`);
`knowledge.catalog`, `knowledge.source.list_org`, `knowledge.source.sync_now`'s `requeued`
and an update's channels decide the same. Such a caller still reads when the source was
asked for and synced, its status and what holds it.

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
from server.core.errors import LoomServerError
from server.core.label_scope import LabelScope
from server.knowledge.api.models_source_health import OrgSourceRow
from server.knowledge.api.models_sources import (
    FailedCountsOut,
    KnowledgeSourceChannel,
    KnowledgeSourceEntry,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceSync,
    KnowledgeSourceSyncNowInput,
    KnowledgeSourceUpdateInput,
    PreviewBackfill,
    ProfilePreview,
)
from server.knowledge.app import (
    decision_mining,
    item_derive,
    legal_holds,
    mining_view,
    served_counts,
    source_health,
    source_items_view,
    source_passes,
    source_profile,
    tracker_sources,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import failures, mining, reference_rules
from server.knowledge.domain import item_derive as derive_domain
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import notion as notion_kind
from server.knowledge.domain.kinds.linear import TEAM_OK, TEAMS_STATE
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import decision_mining as mining_store
from server.knowledge.store import document_removals as removals_store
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
# A file given up for good on an upstream outage, which a retry of `dependency` tries again.
GIVEN_UP = ["r", failures.GIVE_UP_PASSES, "http_503"]


def _detail(n: int, hidden: bool) -> dict[str, Any]:
    """The sync state a shared source's turn leaves that read `n` documents, HIDDEN among
    them where `hidden`: its counts, a held file, a block issue and a file given up at
    HIDDEN's address, an error that names it, the listing's progress, its extractor
    counters and the mining counts an older process kept in the sync state. Its status is
    the same in both worlds, as every reader of the namespace is shown it."""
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
        "file_waits": {u: GIVEN_UP for u in held},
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
    """A shared Drive source that mines, with what its last turn, its re-derivation lap,
    its retirement decisions and the mining worker recorded over every stored document,
    HIDDEN's included in the world with it: its sync state, its pass records and write
    rate, the lap's counts, the last listing's size, the mining counts, the day's spend and
    the backfill. Every live replica records passes and mines; inspect's documents hide
    none."""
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

    async def lap(org: str, found: Any, stored: Any, **_: Any) -> dict[str, Any]:
        state = derive_domain.DeriveState(done=w.n, total=w.n, unprocessed={"stale": w.n})
        return {s.name: (s.namespace, state) for s in found}

    async def retired(*_: Any, **__: Any) -> list[removals_store.RetirementTally]:
        w.made.append("retirements")
        return [removals_store.RetirementTally("listing", "absent", w.n, AT)]

    async def last_listing(*_: Any, **__: Any) -> removals_store.ListingRecord:
        w.made.append("retirements")
        return removals_store.ListingRecord(AT, "p1", w.n, f"digest-{w.n}", "profile", w.n)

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
    monkeypatch.setattr(item_derive, "current_states", lap)
    monkeypatch.setattr(removals_store, "retirement_summary", retired)
    monkeypatch.setattr(removals_store, "last_listing", last_listing)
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


def _asked_whole(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The namespaces a read asks `served_counts.counts_whole` of, each answered False."""
    asked: list[str] = []

    async def counts_whole(org: str, namespace: str, *, op: str) -> bool:
        asked.append(namespace)
        return False

    monkeypatch.setattr(served_counts, "counts_whole", counts_whole)
    return asked


def test_a_hidden_document_changes_nothing_a_shared_turn_or_mining_counted(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when list or inspect answers a caller whose labels hide a document of the
    namespace anything of a shared source's turn or mining that tells the world with that
    document from the one without it: a turn count, a held or failed file or a block issue
    at its address, the error that names it, the listing's progress, a last good pass's
    counts, the write rate, an extractor counter, the re-derivation lap's counts, the last
    listing's size and digest, a retirement count, a mining count, the day's spend or the
    backfill flag. Fails too when either read reads the mining counts, spend, discovery
    state or retirements for such a caller, or does not say the counts were not made."""
    _install(monkeypatch, partial=True)
    seen = []
    for hidden in (False, True):
        world.enter(hidden)
        seen.append(_read())
    assert _differs(seen[0], seen[1]) == []
    assert not {"mining_counts", "mining_spend", "mining_discovery", "retirements"} & set(
        world.made
    )
    for entry in (seen[1]["list"], seen[1]["inspect"]):
        assert entry["counts_withheld"] is True
        sync = entry["sync"]
        # When it was asked for and synced is still answered.
        assert (sync["requested_at"], sync["last_full_at"]) == (
            "2026-03-01T11:00:00+00:00",
            "2026-03-01T12:00:00+00:00",
        )
        assert (sync["documents_seen"], sync["checks_held"], sync["error"]) == (0, [], "")
        assert (sync["extracted"], sync["pending_extract"], sync["failed_counts"]) == (0, 0, None)
        progress = entry["progress"]
        assert (progress["scope"], progress["documents_done"]) == ("admitted", None)
        assert [p["listed"] for p in entry["last_good_pass"]] == [0]
        assert (entry["mining"]["pending"], entry["mining"]["spent_today_usd"]) == (0, 0.0)
        assert (entry["derivation"]["done"], entry["derivation"]["total"]) == (0, 0)
    assert [(e["matched"], e["linked"]) for e in seen[1]["list"]["extractors"]] == [(0, 0)]
    assert seen[1]["inspect"].get("retirements") is None


def test_a_shared_turn_and_mining_counts_go_to_a_caller_served_every_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose labels hide no row of the namespace, the hidden document's
    included, is not shown what the turn, the lap, the retirements and the mining counted,
    or is told they were withheld."""
    _install(monkeypatch, partial=False)
    world.enter(True)
    got = _read()
    for entry in (got["list"], got["inspect"]):
        assert "counts_withheld" not in entry
        sync = entry["sync"]
        assert (sync["documents_seen"], sync["changed"], sync["checks_held_total"]) == (2, 2, 2)
        assert sync["error"] == f"could not convert {HIDDEN}"
        assert sync["failed_counts"]["dependency"] == 2
        assert (sync["pending_extract"], sync["extracted"], sync["mining_queued"]) == (3, 2, 2)
        assert (entry["progress"]["documents_done"], entry["progress"]["rate_per_hour"]) == (2, 2)
        assert [p["listed"] for p in entry["last_good_pass"]] == [2]
        mined = entry["mining"]
        assert (mined["pending"], mined["spent_today_usd"], mined["discovering"]) == (1, 1.0, True)
        assert (entry["derivation"]["done"], entry["derivation"]["total"]) == (2, 2)
    assert [(e["matched"], e["linked"]) for e in got["list"]["extractors"]] == [(2, 2)]
    retirements = got["inspect"]["retirements"]
    assert retirements["last_listing"]["listing_count"] == 2
    assert [c["count"] for c in retirements["counts"]] == [2]
    assert {"mining_counts", "mining_spend", "mining_discovery", "retirements"} <= set(world.made)


def test_an_unread_scope_withholds_a_shared_turn_s_counts_and_is_noted(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a list whose label scope cannot be read shows a shared source's turn or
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
def test_a_retry_answers_what_it_requeued_only_where_the_caller_reads_every_row(
    world: _World, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """`requeued` counts the files the turns gave up, a hidden one's included. Fails when a
    caller whose labels may hide a document of the namespace is answered a count that tells
    the two worlds apart, or one served every row is not answered it; the request is
    recorded either way."""
    _install(monkeypatch, partial=partial)
    answers = []
    for hidden in (False, True):
        world.enter(hidden)
        out = asyncio.run(
            app.handle_knowledge_source_sync_now(
                KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name=NAME, retry=["dependency"])
            )
        )
        answers.append(out.requeued)
        assert json.loads(world.fake.states[NAME]["detail"])["retry_classes"] == ["dependency"]
    assert answers == ([None, None] if partial else [{"dependency": 1}, {"dependency": 2}])


@pytest.mark.parametrize("partial", [True, False], ids=["labels_may_hide", "every_row"])
def test_the_catalogue_decides_a_shared_source_s_counts_by_the_caller_s_scope(
    world: _World, fake: _Store, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """The catalogue and the org's source list decide once for a namespace and read its
    sources' progress and passes under that decision (`source_passes.counts_decided`,
    `source_passes.coverage`). Fails when a caller whose labels may hide a document of the
    namespace is shown a shared source's listing, pass counts or rate, or the catalogue's
    count of every document in their place, or has the store figures kept; or when one
    served every row is not shown them."""
    _install(monkeypatch, partial=partial)
    world.enter(True)
    src = fake.rows[(ORG, NS, NAME)]
    work = request_work.RequestWork()

    async def read() -> Any:
        with request_work.bind(work):
            counted = await source_passes.counts_decided(ORG, NS, [src], op="knowledge.catalog")
            return await source_passes.coverage(
                ORG,
                NS,
                [src],
                {NAME: _detail(2, True)},
                op="knowledge.catalog",
                sync_block_shown={NAME},
                counted=counted,
                admitted={NAME: 2},
            )

    covered = asyncio.run(read())[NAME]
    progress, [good] = covered.progress, covered.last_good_pass
    assert (progress.scope, progress.documents_done, progress.rate_per_hour) == (
        ("admitted", None, None) if partial else ("all", 2, 2)
    )
    assert good.listed == (0 if partial else 2)
    assert work.store_parts_withheld == partial


def test_the_catalogue_withholds_a_shared_source_s_counts_where_the_scope_is_unread(
    world: _World, fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the catalogue's coverage shows a shared source's counts where the
    caller's label scope cannot be read, or fails the read instead of withholding them and
    naming the unread scope."""
    _scope_down(monkeypatch)
    src = fake.rows[(ORG, NS, NAME)]

    async def read() -> tuple[Any, list[str]]:
        degradations.begin()
        counted = await source_passes.counts_decided(ORG, NS, [src], op="knowledge.catalog")
        covered = await source_passes.coverage(
            ORG,
            NS,
            [src],
            {NAME: _detail(2, True)},
            op="knowledge.catalog",
            sync_block_shown=(),
            counted=counted,
        )
        return covered, list(degradations.current())

    covered, noted = asyncio.run(read())
    assert covered[NAME].progress.documents_done is None
    assert any("label_scope_unread" in n for n in noted)


def _org_row(src: KnowledgeSource) -> source_health._Kept:
    """`src`'s row of `knowledge.source.list_org`, with what its last turn recorded."""
    row = OrgSourceRow(
        namespace=src.namespace,
        name=src.name,
        kind=src.kind,
        detail=f"could not convert {HIDDEN}",
        failed_counts=FailedCountsOut(item=2),
        lagging_container="Design",
    )
    return source_health._Kept(src, _detail(2, True), {"last_full_at": "t"}, row)


@pytest.mark.parametrize("partial", [True, False], ids=["labels_may_hide", "every_row"])
def test_an_org_list_row_shows_a_shared_turn_s_error_and_failures_as_the_list_does(
    world: _World, fake: _Store, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """`knowledge.source.list_org` answers a row's error, failed items and lagging container
    as the namespace's list shows them. Fails when a caller whose labels may hide a document
    of the namespace is shown them for a shared source, whose turn wrote them over every
    document, or its pass counts; or when one served every row is not."""

    async def every_sync_block(srcs: Any) -> set[str]:
        return {s.source_id for s in srcs}

    monkeypatch.setattr(app, "sync_blocks_shown", every_sync_block)
    _install(monkeypatch, partial=partial)
    [out] = asyncio.run(source_health._listed(ORG, [_org_row(fake.rows[(ORG, NS, NAME)])]))
    if partial:
        assert (out.detail, out.failed_counts, out.lagging_container) == ("", None, "")
        assert out.progress is not None and out.progress.documents_done is None
    else:
        assert out.detail == f"could not convert {HIDDEN}"
        assert out.failed_counts == FailedCountsOut(item=2)
        assert out.progress is not None and out.progress.documents_done == 2
    assert out.last_full_at == "t"


def test_an_org_list_reads_no_label_scope_for_a_namespace_with_no_shared_source(
    world: _World, fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `knowledge.source.list_org` asks the label scope of a namespace whose
    sources are all mirrored, whose figures no decision of it withholds, or cuts such a
    row's error; or does not ask it of a namespace with a shared source."""

    async def every_sync_block(srcs: Any) -> set[str]:
        return {s.source_id for s in srcs}

    monkeypatch.setattr(app, "sync_blocks_shown", every_sync_block)
    asked = _asked_whole(monkeypatch)
    shared = fake.rows[(ORG, NS, NAME)]
    mirrored = dataclasses.replace(
        shared, namespace="other", access=domain.MIRRORED_ACCESS, source_id="id-mirrored"
    )
    [out] = asyncio.run(source_health._listed(ORG, [_org_row(mirrored)]))
    assert asked == [] and out.detail == f"could not convert {HIDDEN}"
    asyncio.run(source_health._listed(ORG, [_org_row(mirrored), _org_row(shared)]))
    assert asked == [NS]


def _team_state(n: int) -> dict[str, str]:
    """A shared tracker source's sync state: its one team's issues as its turn counted
    them, HIDDEN's among them where `n` is 2."""
    team = {"key": "OPS", "name": "Operations", "status": TEAM_OK, "documents": str(n)}
    return {"detail": json.dumps({TEAMS_STATE: {"t-ops": team}})}


@pytest.mark.parametrize("counted", [False, True], ids=["labels_may_hide", "every_row"])
def test_a_shared_tracker_source_s_team_counts_follow_the_read_s_decision(
    counted: bool,
) -> None:
    """A shared tracker source's team counts are its turn's, over every issue. Fails when
    a read that does not count over every document tells the two worlds apart by a team's
    `documents`, or one that does is not shown them."""
    src = KnowledgeSource(ORG, NS, "tracker", "linear", "id-t", items=[{"type": "workspace"}])
    seen = source_items_view.Seen(frozenset(), "knowledge.source.list", counted=counted)
    teams = [
        asyncio.run(tracker_sources.listed(src, _team_state(n), seen))["teams"] for n in (1, 2)
    ]
    assert [[t.documents for t in shown] for shown in teams] == (
        [[1], [2]] if counted else [[None], [None]]
    )
    assert [t.name for t in teams[1]] == ["Operations"]


def _channel(n: int) -> KnowledgeSourceChannel:
    """A channel of a shared chat source as its last walk left it: the oldest message it
    saw and the copies past Slack's window, HIDDEN's among them where `n` is 2."""
    return KnowledgeSourceChannel(
        id="C1", name="design", oldest_seen=f"2026-02-0{3 - n}", beyond_api_window=n
    )


def _seen(src: KnowledgeSource, n: int, *, counted: bool) -> source_items_view.Seen:
    """A read's view with the catalogue's count of `src`'s channel: every copy of a shared
    source, HIDDEN's among them where `n` is 2."""
    counts = {src.source_id: {source_items_view.CHANNEL_ITEM + "C1": n}}
    return source_items_view.Seen(
        frozenset(), "knowledge.source.list", counts=counts, counted=counted
    )


@pytest.mark.parametrize("counted", [False, True], ids=["labels_may_hide", "every_row"])
def test_a_shared_chat_source_s_channel_figures_follow_the_read_s_decision(counted: bool) -> None:
    """A walk of a shared chat source counts every message it saw, and the catalogue every
    copy of a channel. Fails when a read that does not count over every document tells the
    two worlds apart by a channel's oldest message, its copies past the window or its
    copies, or one that does is not shown them; a mirrored source's channels are judged by
    their own copies either way."""
    shared = KnowledgeSource(ORG, NS, "chat", "slack", "id-c", items=[{"type": "channel"}])
    shown = [
        source_items_view.apply_channels(
            [_channel(n)], _seen(shared, n, counted=counted).view(shared, [_channel(n)])
        )[0]
        for n in (1, 2)
    ]
    figures = [(c.name, c.oldest_seen, c.beyond_api_window, c.documents) for c in shown]
    assert figures == (
        [("design", "2026-02-02", 1, 1), ("design", "2026-02-01", 2, 2)]
        if counted
        else [("design", "", 0, None), ("design", "", 0, None)]
    )
    mirrored = dataclasses.replace(shared, access=domain.MIRRORED_ACCESS)
    view = _seen(mirrored, 2, counted=counted).view(mirrored, [_channel(2)])
    assert (view.walked, view.documents) == (True, {"C1": 2})


@pytest.mark.parametrize("partial", [True, False], ids=["labels_may_hide", "every_row"])
def test_an_update_answers_a_shared_chat_source_s_walk_figures_as_list_decides(
    monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """An update answers the admin who sent it the source's channels. Fails when an admin
    whose labels may hide a document of the namespace is shown what a shared source's walk
    counted, or keeps the store figures; or one served every row is not shown them."""
    _install(monkeypatch, partial=partial)

    async def no_counts(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(source_items_view, "_counts", no_counts)
    shared = KnowledgeSource(ORG, NS, "chat", "slack", "id-c", items=[{"type": "channel"}])
    work = request_work.RequestWork()

    async def update() -> source_items_view.ItemsView:
        with request_work.bind(work):
            return await source_items_view.update_view(shared, [_channel(2)])

    view = asyncio.run(update())
    [c] = source_items_view.apply_channels([_channel(2)], view)
    assert (c.oldest_seen, c.beyond_api_window) == (("", 0) if partial else ("2026-02-01", 2))
    assert work.store_parts_withheld == partial


@pytest.mark.parametrize("partial", [True, False], ids=["labels_may_hide", "every_row"])
def test_a_profile_preview_counts_a_shared_source_s_backfill_only_where_every_row_is_served(
    monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """A profile change's preview in an update counts the copies its backfill would
    re-derive: every copy, a hidden one's included, as inspect's lap counts do. Fails when
    a caller whose labels may hide a document of the namespace is answered a count that
    tells the world with the hidden copy from the one without it, or keeps the store
    figures; or one served every row is not answered it."""
    _install(monkeypatch, partial=partial)
    shared = KnowledgeSource(ORG, NS, NAME, "gdrive", "id-d")
    copies = iter((2, 3))  # the world without the hidden copy, then the one with it

    async def live_count(org: str, namespace: str, tag: str) -> int:
        return next(copies)

    monkeypatch.setattr(source_profile.item_derive_store, "live_count", live_count)
    work = request_work.RequestWork()

    async def previews() -> list[Any]:
        with request_work.bind(work):
            return [
                await source_profile._backfill(shared, NS, {"links": "a"}, {"links": "b"})
                for _ in (1, 2)
            ]

    answers = [(b.items, b.classes, b.items_withheld) for b in asyncio.run(previews())]
    assert answers == (
        [(0, ["links"], True)] * 2 if partial else [(2, ["links"], False), (3, ["links"], False)]
    )
    assert work.store_parts_withheld == partial


@pytest.mark.parametrize("withheld", [True, False], ids=["withheld", "counted"])
def test_a_profile_preview_s_answer_marks_a_withheld_backfill_count(
    monkeypatch: pytest.MonkeyPatch, withheld: bool
) -> None:
    """Fails when an update's profile preview whose backfill count was withheld does not
    say so (`counts_withheld`), so a client reads its 0 as a count, or one whose backfill
    was counted says so."""
    shared = KnowledgeSource(ORG, NS, NAME, "gdrive", "id-d")
    backfill = (
        PreviewBackfill.withheld(["links"])
        if withheld
        else PreviewBackfill(items=3, classes=["links"])
    )

    async def preview(src: KnowledgeSource, sent: Any) -> ProfilePreview:
        return ProfilePreview(sampled=0, backfill=backfill)

    async def no_hidden_fields(*_: Any) -> None:
        return None

    monkeypatch.setattr(source_profile, "preview", preview)
    monkeypatch.setattr(app.field_masking, "refuse_hidden", no_hidden_fields)
    sent = profiles.SourceProfile()
    body = KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name=NAME, dry_run=True)
    out = asyncio.run(app._set_profile(shared, body, sent))
    assert out.preview is not None and out.preview.backfill is not None
    assert (out.counts_withheld, out.preview.backfill.items) == (
        (True, 0) if withheld else (False, 3)
    )


# A page store source with a declared rate, whose smallest unshare bound its rate budget
# sets for the pages it stores: 100,000 of them hold no bound below 5,340 s.
WIKI = KnowledgeSource(
    ORG, NS, "wiki", "notion", "id-n", rate_budget={"declared_rps": 3.0, "burst": 1}
)


@pytest.mark.parametrize("partial", [True, False], ids=["labels_may_hide", "every_row"])
def test_an_unshare_bound_is_judged_by_the_pages_only_for_a_caller_served_every_row(
    monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """The smallest unshare bound a source holds at its rate counts every page it stores, a
    hidden one's included; the sync turns' floor counts none. Fails when a caller whose
    labels may hide a document of the namespace is answered a bound above the floor
    differently in the world with a hidden page than in the one without it, is refused it,
    is not refused a bound below the floor with the floor named, has the pages counted, or
    the request keeps its store figures; or when a caller served every row is not refused
    the bound the pages cannot hold, with the pages named."""
    _install(monkeypatch, partial=partial)
    worlds = (100_000, 100_001)  # the world without the hidden page, then with it
    counted: list[int] = []

    async def count_items(org: str, namespace: str, *_: Any) -> int:
        counted.append(worlds[len(counted) % 2])
        return counted[-1]

    async def sync_detail(src: KnowledgeSource) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(app.store, "count_items", count_items)
    monkeypatch.setattr(app, "sync_detail", sync_detail)
    work = request_work.RequestWork()
    floor = notion_kind.unshare_turn_floor_s()

    async def answers(bound_s: int) -> list[dict[str, Any] | None]:
        out: list[dict[str, Any] | None] = []
        with request_work.bind(work):
            for _ in worlds:
                try:
                    await app._require_unshare_settable(WIKI, bound_s)
                    out.append(None)
                except LoomServerError as e:
                    out.append(e.to_detail())
        return out

    above = asyncio.run(answers(floor + 60))  # below what the rate holds for 100,000 pages
    if partial:
        below = asyncio.run(answers(floor - 60))
        assert above == [None, None]
        assert below[0] == below[1]
        assert below[0] is not None
        assert (below[0]["reason"], below[0]["binds"], below[0]["smallest_s"]) == (
            "cadence_unmeetable",
            "turns",
            floor,
        )
        assert counted == []
    else:
        first, second = above
        assert first is not None and second is not None
        assert "100,000 pages" in first["message"] and "100,001 pages" in second["message"]
        assert first["binds"] == "rate" and first["smallest_s"] >= 5_340
    assert work.store_parts_withheld == partial


def _entry(src: KnowledgeSource, sync: KnowledgeSourceSync | None = None) -> KnowledgeSourceEntry:
    """A listed entry of `src` that mines, with `sync` as its block, by default one with
    the mining counts an older process kept."""
    sync = sync or KnowledgeSourceSync(pending_extract=5, extracted=4)
    return KnowledgeSourceEntry.model_construct(
        name=src.name, mine_decisions=True, sync=sync, channels=[], notice="", mining=None
    )


@pytest.mark.parametrize("counted", [False, True], ids=["labels_may_hide", "every_row"])
def test_a_mirrored_source_s_mining_is_read_for_no_caller(
    monkeypatch: pytest.MonkeyPatch, counted: bool
) -> None:
    """A source whose copies live in a mirror has each copy read by the people its own
    list admits, and the mining worker counts them once, over every copy: a read shows no
    caller its mining counts, as it shows none its turn counts, whether or not it withholds
    a shared source's beside it. Fails when the mirrored source's mining counts, spend or
    discovery are read or shown, or the shared source's are read for a caller whose labels
    may hide a document, or not read for one whose labels hide none."""
    shared = KnowledgeSource(ORG, NS, "chat", "slack", "id-shared", mine_decisions=True)
    mirrored = KnowledgeSource(
        ORG, NS, "private", "slack", "id-mirrored", access=domain.MIRRORED_ACCESS
    )
    raw = json.dumps({"mine_decisions": True})
    asked: dict[str, list[Any]] = {"counts": [], "spend": [], "discovery": []}

    async def at(migration: int) -> bool:
        return True

    async def kept(org: str, srcs: Any) -> dict[str, mining_store.Counts]:
        asked["counts"].append([s.source_id for s in srcs])
        return {s.source_id: mining_store.Counts(pending=3, mined=2) for s in srcs}

    async def spend(org: str, srcs: Any, day: Any, **_: Any) -> dict[str, float]:
        asked["spend"].append([sid for _, sid in srcs])
        return {sid: 1.5 for _, sid in srcs}

    async def backfilling(org: str, ids: Any) -> set[str]:
        asked["discovery"].append(list(ids))
        return set(ids)

    monkeypatch.setattr(instances, "fleet_at_cached", at)
    monkeypatch.setattr(decision_mining, "kept_counts", kept)
    monkeypatch.setattr(mining_view.mining_spend, "for_day", spend)
    monkeypatch.setattr(decision_mining, "backfilling", backfilling)
    found = [shared, mirrored]
    # A mirrored source's block, as the namespace's readers are shown it, holds no count.
    entries = [_entry(shared), _entry(mirrored, KnowledgeSourceSync())]
    shown = {s.name for s in found}

    # As a list and an inspect derive it (`handle_knowledge_source_list`).
    uncounted = app._mining_uncounted(found, app._uncounted(found, counted))

    async def read() -> None:
        counts = await app._fill_mining(
            ORG, found, entries, shown, op="knowledge.source.list", uncounted=uncounted
        )
        await app._fill_mining_views(
            ORG,
            found,
            entries,
            {"private": raw},
            shown,
            counts,
            None,
            windows={},
            uncounted=uncounted,
            op="knowledge.source.list",
        )

    asyncio.run(read())
    read_ids = [["id-shared"]] if counted else []
    assert asked == {"counts": read_ids, "spend": read_ids, "discovery": read_ids}
    private, chat = entries[1], entries[0]
    assert private.mining is not None and chat.mining is not None
    assert (private.sync.pending_extract, private.sync.extracted) == (0, 0)
    assert (private.mining.mine_decisions, private.mining.pending) == (True, 0)
    assert (private.mining.spent_today_usd, private.mining.discovering) == (0.0, False)
    shared_shown = (chat.mining.pending, chat.mining.spent_today_usd, chat.mining.discovering)
    assert shared_shown == ((3, 1.5, True) if counted else (0, 0.0, False))
    if counted:
        assert (chat.sync.pending_extract, chat.sync.extracted) == (3, 2)
