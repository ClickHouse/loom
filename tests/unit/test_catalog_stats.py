"""`catalog_stats.refresh`: one generation of a source's catalogue rows, its items and
their states, its copies counted per item and access list, and its four clocks, with the
stores faked and the time passed in."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import catalog_stats
from server.knowledge.domain import modes
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.settings import settings

ORG, NS = "acme", "support"
MIRROR = "acl-" + "d" * 24
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
MEMBER_LIST = json.dumps({"users": ["m@example.com"]})
OTHER_LIST = json.dumps({"users": ["o@example.com"]})


def _source(**over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "chat",
        "kind": "slack",
        "source_id": "src-chat",
        "items": [
            {"type": "channel", "id": "C1", "name": "general"},
            {"type": "channel", "id": "C2", "name": "random"},
        ],
    }
    return KnowledgeSource(**(fields | over))


def _ts(at: datetime) -> str:
    return f"{int(at.timestamp())}.000100"


def _group(item: str, documents: int, access: str = "", *, days: int = 1) -> dict[str, Any]:
    return {
        "owner_tag": "",
        "actor": "",
        "item_key": item,
        "access_json": access,
        "documents": documents,
        "oldest_at": NOW - timedelta(days=days + 10),
        "newest_at": NOW - timedelta(days=days),
    }


@dataclass
class _Stores:
    detail: dict[str, Any] = field(default_factory=dict)
    newest: dict[str, tuple[datetime, str]] = field(default_factory=dict)
    groups: list[dict[str, Any]] = field(default_factory=list)
    listed_at: datetime | None = None
    written: list[dict[str, Any]] = field(default_factory=list)
    state_reads: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    count_reads: list[dict[str, Any]] = field(default_factory=list)
    lags: list[tuple[str, float]] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _Stores:
        async def newest_generations(org: str, namespace: str, source_id: str) -> Any:
            return dict(self.newest)

        async def read_states(org: str, namespace: str, sources: dict[str, str]) -> Any:
            self.state_reads.append((namespace, dict(sources)))
            name = next(iter(sources))
            return {name: {"detail": json.dumps(self.detail)}}

        async def count_rows(org: str, namespace: str, **kw: Any) -> Any:
            self.count_reads.append({"namespace": namespace, **kw})
            return list(self.groups)

        async def listings(org: str, keys: Any) -> Any:
            return [{"started_at": self.listed_at}] if self.listed_at else []

        async def write_stats(rows: Any) -> None:
            self.written.extend(dict(r) for r in rows)

        store = catalog_stats.catalog_store
        monkeypatch.setattr(store, "newest_generations", newest_generations)
        monkeypatch.setattr(store, "count_rows", count_rows)
        monkeypatch.setattr(store, "write_stats", write_stats)
        monkeypatch.setattr(catalog_stats.source_store, "read_states", read_states)
        monkeypatch.setattr(catalog_stats.access_store, "listings", listings)
        monkeypatch.setattr(
            catalog_stats, "record_source_clock_lag", lambda c, s: self.lags.append((c, s))
        )
        return self

    def rows(self, kind: str) -> list[dict[str, Any]]:
        return [r for r in self.written if r["kind"] == kind]

    def clocks(self) -> dict[str, Any]:
        [row] = self.rows("clocks")
        return json.loads(row["body"])


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> _Stores:
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    monkeypatch.setattr(settings, "knowledge_source_deletion_lag_max_seconds", 86_400)
    return _Stores().install(monkeypatch)


def _refresh(src: KnowledgeSource, **kw: Any) -> catalog_stats.RefreshResult:
    return asyncio.run(catalog_stats.refresh(src, now=NOW, **kw))


def test_a_channel_past_its_content_bound_reads_behind(stores: _Stores) -> None:
    stores.detail = {
        "slack_channels": {
            "C1": {
                "name": "general",
                "status": "ok",
                "since": _ts(NOW - timedelta(seconds=4 * 900)),
            },
            "C2": {
                "name": "random",
                "status": "not_in_channel",
                "since": _ts(NOW - timedelta(seconds=600)),
            },
        },
        "last_synced_at": NOW.isoformat(),
    }
    _refresh(_source())
    items = {r["item_key"]: r for r in stores.rows("item")}
    assert items["channel:C1"]["content_state"] == "behind"
    assert items["channel:C2"]["content_state"] == "current"
    assert items["channel:C2"]["follow_state"] == "not_in_channel"
    assert items["channel:C1"]["item_name"] == "general"
    assert {r["namespace"] for r in stores.written} == {NS}
    assert all(not r["item_private"] and r["listing_state"] == "" for r in items.values())


def test_counts_are_keyed_by_item_and_summed_for_a_namespace_source(stores: _Stores) -> None:
    stores.groups = [_group("channel:C1", 3), _group("channel:C1", 2, days=3), _group("", 1)]
    result = _refresh(_source())
    counts = {(r["item_key"], r["access_digest"]): r for r in stores.rows("count")}
    assert set(counts) == {("channel:C1", ""), ("", "")}
    assert counts[("channel:C1", "")]["documents"] == 5
    assert counts[("channel:C1", "")]["oldest_at"] == NOW - timedelta(days=13)
    assert counts[("channel:C1", "")]["newest_at"] == NOW - timedelta(days=1)
    assert result.counts == "read"
    [read] = stores.count_reads
    assert read["namespace"] == NS and read["tags"] == ["source:chat"]
    assert read["limit"] == catalog_stats.STATS_ROWS_MAX + 1


def test_a_mirrored_source_keeps_every_row_in_its_mirror_per_access_list(
    stores: _Stores,
) -> None:
    stores.groups = [
        _group("channel:P", 2, MEMBER_LIST),
        _group("channel:P", 4, OTHER_LIST),
    ]
    stores.listed_at = NOW - timedelta(minutes=5)
    src = _source(access=MIRRORED_ACCESS, mirror=MIRROR, items=[{"type": "channel", "id": "P"}])
    _refresh(src)
    assert {r["namespace"] for r in stores.written} == {MIRROR}
    assert {r["home_namespace"] for r in stores.written} == {NS}
    counts = stores.rows("count")
    assert sorted(r["documents"] for r in counts) == [2, 4]
    assert len({r["access_digest"] for r in counts}) == 2
    assert {r["access_json"] for r in counts} == {MEMBER_LIST, OTHER_LIST}
    [item] = stores.rows("item")
    assert item["item_private"] and item["listing_state"] == "fresh"
    # The mirror's own state row, under the source id.
    assert stores.state_reads == [(MIRROR, {"src-chat": "src-chat"})]
    assert stores.count_reads[0]["tags"] == ["source-id:src-chat"]


def test_an_unchanged_generation_writes_only_its_clocks_row(stores: _Stores) -> None:
    stores.groups = [_group("channel:C1", 3)]
    stores.detail = {"last_synced_at": (NOW - timedelta(hours=2)).isoformat()}
    _refresh(_source())
    item_digest = json.loads(stores.rows("item")[0]["body"])["digest"]
    count_digest = json.loads(stores.rows("count")[0]["body"])["digest"]
    an_hour_ago = NOW - timedelta(hours=1)
    stores.newest = {
        "item": (an_hour_ago, item_digest),
        "count": (an_hour_ago, count_digest),
        "clocks": (an_hour_ago, ""),
    }
    stores.written.clear()
    result = _refresh(_source())
    assert [r["kind"] for r in stores.written] == ["clocks"]
    assert result.counts == "kept" and stores.clocks()["counts"] == "kept"
    assert len(stores.count_reads) == 1  # no write since the count generation

    # Past STATS_REWRITE_S both generations are written again, unchanged.
    old = NOW - timedelta(seconds=catalog_stats.STATS_REWRITE_S)
    stores.newest = {"item": (old, item_digest), "count": (old, count_digest)}
    stores.written.clear()
    _refresh(_source())
    assert sorted(r["kind"] for r in stores.written) == ["clocks", "count", "item", "item"]


def test_a_source_with_too_many_groups_gets_no_count_rows(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_stats, "STATS_ROWS_MAX", 2)
    stores.groups = [_group(f"channel:C{i}", 1) for i in range(3)]
    result = _refresh(_source())
    assert stores.rows("count") == []
    assert result.counts == "too_many" and stores.clocks()["counts"] == "too_many"
    assert stores.count_reads[0]["limit"] == 3


def test_an_empty_generation_is_one_row_without_an_item_key(stores: _Stores) -> None:
    _refresh(_source(items=[]))
    assert [(r["kind"], r["item_key"]) for r in stores.written if r["kind"] != "clocks"] == [
        ("item", ""),
        ("count", ""),
    ]


def test_only_due_leaves_a_source_refreshed_within_the_cadence(stores: _Stores) -> None:
    stores.newest = {"clocks": (NOW - timedelta(seconds=60), "")}
    assert _refresh(_source(), only_due=True) == catalog_stats.RefreshResult()
    assert stores.written == []
    stores.newest = {"clocks": (NOW - timedelta(seconds=catalog_stats.REFRESH_AFTER_S), "")}
    assert _refresh(_source(), only_due=True).rows > 0


@pytest.mark.parametrize(
    ("over", "deletion", "permissions", "incident"),
    [
        ({}, "behind", "not_applicable", True),
        ({"access": MIRRORED_ACCESS, "mirror": MIRROR}, "withheld", "withheld", False),
        (
            {"credential_mode": "worker", "kind": "acme_tracker"},
            "withheld",
            "not_applicable",
            False,
        ),
    ],
)
def test_clocks_by_source_class_with_no_full_listing(
    stores: _Stores, over: dict[str, Any], deletion: str, permissions: str, incident: bool
) -> None:
    stores.detail = {"last_synced_at": NOW.isoformat()}
    _refresh(_source(**over))
    body = stores.clocks()
    assert body["clocks"]["deletion"]["state"] == deletion
    assert body["clocks"]["permissions"]["state"] == permissions
    assert body["clocks"]["discoverability"]["state"] == "not_applicable"
    assert body["deletion_incident"] is incident


def test_the_deletion_incident_starts_at_twice_its_bound(stores: _Stores) -> None:
    bound = 86_400
    for age, incident, state in [
        (bound - 1, False, "current"),
        (2 * bound - 1, False, "behind"),
        (2 * bound + 1, True, "behind"),
    ]:
        stores.detail = {"full_listed_at": (NOW - timedelta(seconds=age)).isoformat()}
        stores.written.clear()
        _refresh(_source())
        body = stores.clocks()
        assert body["clocks"]["deletion"]["bound_s"] == bound
        assert body["clocks"]["deletion"]["state"] == state
        assert body["deletion_incident"] is incident


def test_the_deletion_bound_clamps_to_the_setting(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_deletion_lag_max_seconds", 7200)
    assert catalog_stats.bounds_for(_source()).deletion_s == 7200
    monkeypatch.setattr(settings, "knowledge_source_worker_copy_withhold_seconds", 99_999)
    worker = _source(credential_mode="worker", kind="acme_tracker")
    assert catalog_stats.bounds_for(worker).deletion_s == 7200


def test_the_clocks_round_trip_and_each_lag_is_observed(stores: _Stores) -> None:
    stores.detail = {
        "last_synced_at": (NOW - timedelta(seconds=30)).isoformat(),
        "full_listed_at": (NOW - timedelta(seconds=90)).isoformat(),
    }
    _refresh(_source())
    [row] = stores.rows("clocks")
    clocks = catalog_stats.clocks_from_body(row["body"])
    assert clocks is not None
    assert clocks.content.state == "current" and clocks.deletion.state == "current"
    assert dict(stores.lags) == {"content": 30.0, "deletion": 90.0}
    assert catalog_stats.clocks_from_body("{}") is None
    assert catalog_stats.clocks_from_body('{"clocks": {"content": {}}}') is None


def test_the_listing_state_follows_the_permissions_clock() -> None:
    def clocks(at: datetime | None, state: modes.ClockState) -> modes.Clocks:
        c = modes.Clock(at, 3600, state)
        return modes.Clocks(c, c, c, c)

    assert catalog_stats.listing_state(clocks(NOW, "current"), mirrored=False) == ""
    assert catalog_stats.listing_state(clocks(NOW, "current"), mirrored=True) == "fresh"
    assert catalog_stats.listing_state(clocks(NOW, "withheld"), mirrored=True) == "stale"
    assert catalog_stats.listing_state(clocks(None, "withheld"), mirrored=True) == "unknown"


def test_nothing_is_written_until_the_fleet_runs_the_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []

    async def fleet_at(client: Any, migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(catalog_stats.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(catalog_stats.ch, "get_client", lambda: object())
    assert asyncio.run(catalog_stats.require_stats_fleet()) is False
    assert asked == [catalog_stats.catalog_store.STATS_MIGRATION]


def test_the_row_builder_holds_every_column_of_the_table() -> None:
    """Each generation's rows go through `stat_row`, which sets every column but the
    version, whose DEFAULT orders the versions of one key."""
    from server.knowledge.store.catalog import STAT_COLUMNS, stat_row
    from tests.unit.schema_ddl import column_names

    assert set(column_names("knowledge_source_stats")) == {*STAT_COLUMNS, "version"}
    row = stat_row(ORG, NS, "src", home_namespace=NS, source_name="s", kind="item", computed_at=NOW)
    assert tuple(row) == STAT_COLUMNS
    with pytest.raises(ValueError, match="not a stats column"):
        stat_row(
            ORG, NS, "src", home_namespace=NS, source_name="s", kind="item", computed_at=NOW, size=1
        )
