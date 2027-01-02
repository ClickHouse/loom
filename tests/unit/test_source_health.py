"""`knowledge.source.list_org` over fakes of its reads: pages bound to (op, org, rows) and
to the filters when one is set, each row's state, last sync and bound as
`sync_health.health_rows` judges them, its success age and probe, the rate as `rate_view`
shows it to a namespace's admins alone, the error a namespace's readers are shown, a page's
state, budget and admin reads run at once and a read that fails the call stops the others,
a budget read that fails reads null, noted when a row would have shown a rate, a live read
that fails reads empty with a note, and a live page keeps the legs of the registrations
that stand in the active namespaces. A duplicates page lists each registration of an
upstream tenant another one also reads, in the active namespaces of the scope, naming the
others the scope admits and counting the rest. A state filter reads at most `SCAN_PAGES` pages of
sources, and the first synced page's totals read the page's scope, null with a note when
that read fails. A row answers the full-listing times, listing progress and last good
passes the same source's `knowledge.source.list` entry answers, from one
`source_passes.coverage` read per namespace of the rows a page keeps. The Postgres page and
totals bind their key and the scope; the ClickHouse statements are pinned in
`test_knowledge_sources_ch_path`. CH-free."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, get_args

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import authz, context
from server.auth.context import OrgScopeFilter
from server.auth.jwt import AuthInfo
from server.core import instances, label_scope, request_work
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.label_scope import LabelScope
from server.core.paths import REPO_ROOT
from server.core.read_envelope import Envelope, NextCall, SourceState
from server.knowledge.api.models_source_health import (
    OrgLiveRow,
    OrgSourceRow,
    OrgSourceTotals,
    SourceListOrgInput,
    SourceListOrgOutput,
)
from server.knowledge.api.models_sources import (
    DependencyHoldOut,
    FailedCountsOut,
    KnowledgeSourceDisabled,
    ProbeOut,
)
from server.knowledge.app import (
    connected_accounts,
    mirrors,
    source_health,
    source_passes,
    sources,
    sync_health,
)
from server.knowledge.app.sync_health import RateState
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.source_contract import content_bound_s
from server.knowledge.domain.source_probe_state import REASONS
from server.knowledge.domain.sources import (
    DISABLED_ACTION,
    MIRRORED_ACCESS,
    PASSED_STATUSES,
    KnowledgeSource,
    wire_kind,
)
from server.knowledge.store import connected_accounts as account_store
from server.knowledge.store import source_passes as passes_store
from server.knowledge.store import sources as store
from server.live.app import broker, registrations
from server.live.app.broker import LiveLegState
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

ORG = "acme"
NOW = datetime.now(UTC).replace(microsecond=0)
_SCOPE = OrgScopeFilter(accessible=True, where=" AND namespace != 'hidden'", params={})


def _source(namespace: str, name: str, **over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": namespace,
        "name": name,
        "kind": "gdrive",
        "source_id": f"{namespace}/{name}",
    }
    return KnowledgeSource(**{**fields, **over})


def _state(status: str, synced: datetime, error: str = "") -> dict[str, str]:
    detail = {"status": status, "last_synced_at": synced.isoformat(), "error": error}
    return {"state_value": "", "detail": json.dumps(detail)}


class World:
    """The handler's reads, recorded."""

    def __init__(self) -> None:
        self.sources: list[KnowledgeSource] = []
        self.states: dict[tuple[str, str], dict[str, str]] = {}
        self.rates: dict[str, RateState] | Exception = {}
        self.admins: set[str] = set()
        self.legs: list[LiveLegState] | Exception = []
        # The source ids of registrations removed since their legs ran.
        self.removed: set[str] = set()
        self.inactive: set[str] = set()
        self.auth: AuthInfo | None = None
        self.calls: dict[str, int] = {"states": 0, "rates": 0}
        # Each registry page read: (after, kinds), and the scope each totals read took.
        self.pages: list[tuple[tuple[str, str], tuple[str, ...] | None]] = []
        self.totals: list[Any] = []
        # The sources whose budgets were read.
        self.rated: list[str] = []
        self.checking = 0
        self.overlapped = False
        # The reads of a synced page under way at once, at their most.
        self.reading: set[str] = set()
        self.most: set[str] = set()
        # The pass records: the newest good passes, the documents each (source id,
        # namespace) wrote in the last hour, and each read of the good passes as
        # (namespaces, source ids).
        self.good: list[dict[str, Any]] = []
        self.written: dict[tuple[str, str], int] = {}
        self.pass_reads: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    async def _read(self, name: str) -> None:
        self.reading.add(name)
        await asyncio.sleep(0)
        if len(self.reading) > len(self.most):
            self.most = set(self.reading)
        await asyncio.sleep(0)
        self.reading.discard(name)

    async def page(
        self,
        org: str,
        scope: Any,
        after: tuple[str, str],
        *,
        limit: int,
        kinds: list[str] | None = None,
    ) -> list[KnowledgeSource]:
        assert (org, scope) == (ORG, _SCOPE)
        self.pages.append((after, tuple(kinds) if kinds is not None else None))
        ordered = sorted(self.sources, key=lambda s: (s.namespace, s.name))
        kept = [s for s in ordered if kinds is None or wire_kind(s) in kinds]
        return [s for s in kept if (s.namespace, s.name) > after][:limit]

    async def org_totals(self, org: str, scope: Any) -> store.OrgTotals:
        assert org == ORG
        self.totals.append(scope)
        return store.OrgTotals(len(self.sources), 1)

    async def states_of(
        self, org: str, sources: dict[tuple[str, str], str]
    ) -> dict[tuple[str, str], dict[str, str]]:
        self.calls["states"] += 1
        await self._read("states")
        return {k: v for k, v in self.states.items() if k in sources}

    async def rate_states(self, org: str, sources: Any) -> dict[str, RateState]:
        self.calls["rates"] += 1
        self.rated += [s.source_id for s in sources]
        await self._read("rates")
        if isinstance(self.rates, Exception):
            raise self.rates
        return {s.source_id: self.rates[s.source_id] for s in sources if s.source_id in self.rates}

    async def row_in_scope(
        self, org: str, namespace: str, role: Role, *, hides_answer: bool = True
    ) -> bool:
        assert role == Role.ADMIN and not hides_answer
        await self._read(f"admin:{namespace}")
        self.checking += 1
        await asyncio.sleep(0)
        self.overlapped |= self.checking > 1
        await asyncio.sleep(0)
        self.checking -= 1
        return namespace in self.admins

    async def leg_states(self, org: str, namespaces: Any) -> list[LiveLegState]:
        assert (org, namespaces) == (ORG, None)
        if isinstance(self.legs, Exception):
            raise self.legs
        return self.legs

    async def registered(self, org: str, namespaces: list[str]) -> list[SimpleNamespace]:
        assert org == ORG and not isinstance(self.legs, Exception)
        return [
            SimpleNamespace(source_id=leg.source_id)
            for leg in self.legs
            if leg.namespace in namespaces and leg.source_id not in self.removed
        ]

    async def admitted(self, scope: Any, names: Any) -> list[str]:
        return sorted(n for n in set(names) if n != "hidden")

    async def inactive_namespaces(self, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        return {(org, ns) for org, ns in pairs if org == ORG and ns in self.inactive}

    async def org_scope(self, org: str) -> OrgScopeFilter:
        return _SCOPE

    async def last_good(
        self, org: str, namespaces: Any, source_ids: Any, since: datetime
    ) -> list[dict[str, Any]]:
        assert org == ORG
        self.pass_reads.append((tuple(namespaces), tuple(source_ids)))
        return [
            r for r in self.good if r["namespace"] in namespaces and r["source_id"] in source_ids
        ]

    async def written_since(
        self, org: str, namespaces: Any, source_ids: Any, since: datetime
    ) -> dict[tuple[str, str], int]:
        assert org == ORG
        return {k: n for k, n in self.written.items() if k[1] in namespaces and k[0] in source_ids}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    monkeypatch.setattr(store, "org_sources_page", w.page)
    monkeypatch.setattr(store, "org_sources_totals", w.org_totals)
    monkeypatch.setattr(store, "read_states_of", w.states_of)
    monkeypatch.setattr(sync_health, "rate_states", w.rate_states)
    monkeypatch.setattr(authz, "row_in_scope", w.row_in_scope)
    monkeypatch.setattr(context, "resolve_org_scope", w.org_scope)
    monkeypatch.setattr(context, "current_auth", lambda: w.auth)
    monkeypatch.setattr(sources, "current_auth", lambda: w.auth)
    monkeypatch.setattr(context, "admitted", w.admitted)
    monkeypatch.setattr(store, "inactive_namespaces", w.inactive_namespaces)
    monkeypatch.setattr(broker, "leg_states", w.leg_states)
    monkeypatch.setattr(registrations, "rows", w.registered)
    monkeypatch.setattr(passes_store, "last_good", w.last_good)
    monkeypatch.setattr(passes_store, "written_since", w.written_since)

    async def every_replica_records(migration: int) -> bool:
        return True

    monkeypatch.setattr(instances, "fleet_at_cached", every_replica_records)
    # The handler's clock is the one the rows are written against: a pause two minutes
    # ahead stays ahead however long after import the test runs.
    monkeypatch.setattr(source_health, "utc_now", lambda: NOW)
    degradations.begin()
    return w


async def _list(**body: Any) -> SourceListOrgOutput:
    return await source_health.handle_knowledge_source_list_org(SourceListOrgInput(org=ORG, **body))


def _leg(namespace: str, name: str, **over: Any) -> LiveLegState:
    fields: dict[str, Any] = {
        "namespace": namespace,
        "source_id": f"src_{namespace}_{name}",
        "source_name": name,
        "engine": "clickhouse",
        "breaker": "closed",
        "opened_at": None,
        "outcomes_24h": {"searched": 3},
        "in_flight": None,
        "org_cap": 8,
    }
    return LiveLegState(**{**fields, **over})


async def test_pages_follow_their_cursor_to_the_last(world: World) -> None:
    world.sources = [_source(ns, n) for ns, n in [("b", "x"), ("a", "y"), ("a", "x"), ("c", "z")]]
    world.sources.append(_source("b", "a"))
    seen: list[tuple[str, str]] = []
    out = await _list(page_size=2)
    pages = 1
    while True:
        seen += [(r.namespace, r.name) for r in out.sources]
        if out.next is None:
            break
        assert isinstance(out.next, NextCall) and out.next.op == "knowledge.source.list_org"
        assert out.next.arguments == {
            "org": ORG,
            "rows": "synced",
            "page_size": 2,
            "cursor": out.next.arguments["cursor"],
        }
        out = await _list(**{k: v for k, v in out.next.arguments.items() if k != "org"})
        pages += 1
    assert pages == 3
    assert seen == [("a", "x"), ("a", "y"), ("b", "a"), ("b", "x"), ("c", "z")]


async def test_a_cursor_reads_back_only_for_its_org_and_rows(world: World) -> None:
    world.sources = [_source("a", "x"), _source("a", "y")]
    world.legs = [_leg("a", "x"), _leg("a", "y")]
    synced = await _list(page_size=1)
    live = await _list(rows="live", page_size=1)
    assert synced.next is not None and live.next is not None
    with pytest.raises(ValidationError):
        await _list(rows="synced", cursor=live.next.arguments["cursor"])
    with pytest.raises(ValidationError):
        await source_health.handle_knowledge_source_list_org(
            SourceListOrgInput(org="other", cursor=synced.next.arguments["cursor"])
        )


def test_a_page_holds_at_most_200_rows() -> None:
    assert SourceListOrgInput(org=ORG, page_size=200).page_size == 200
    with pytest.raises(PydanticValidationError):
        SourceListOrgInput(org=ORG, page_size=201)


async def test_row_health_is_health_rows_and_its_rate_is_rate_view(world: World) -> None:
    recent, old = NOW - timedelta(minutes=10), NOW - timedelta(hours=6)
    world.sources = [
        _source("a", "current"),
        _source("a", "behind"),
        _source("a", "failing"),
        _source("a", "paused"),
        _source("a", "worker", credential_mode="worker", worker_subject="sa:bot"),
        _source("b", "mirrored", access=MIRRORED_ACCESS),
    ]
    world.states = {
        ("a", "current"): _state("ok", recent),
        ("a", "behind"): _state("ok", old),
        ("a", "failing"): _state("failed", recent, "token expired"),
        ("a", "paused"): _state("rate_limited", recent),
        ("a", "worker"): _state("ok", recent),
        ("b", "mirrored"): _state("failed", recent, "the mirror's item 7 is gone"),
    }
    pause = RateState(1.0, None, 1.0, NOW + timedelta(seconds=120), 2)
    world.rates = {"a/paused": pause, "a/current": RateState(2.0, 0.5, 0.5, None, 0)}
    world.admins = {"a"}
    out = await _list()
    expected = sync_health.health_rows(
        world.sources, world.states, {"a/paused": pause.paused_until}, NOW
    )
    rows = {r.name: r for r in out.sources}
    for s in world.sources:
        row, h = rows[s.name], expected[s.source_id]
        assert (row.state, row.last_synced_at, row.lag_bound_s) == (
            h.state,
            h.last_synced_at,
            h.lag_bound_s,
        ), s.name
    assert rows["paused"].state == "paused" and rows["behind"].state == "behind"
    assert rows["paused"].rate == sync_health.rate_view(pause, now=NOW)
    assert rows["paused"].rate is not None and rows["paused"].rate.paused_until
    assert rows["current"].rate is not None and rows["current"].rate.learned_rps == 0.5
    assert rows["behind"].rate is not None and rows["behind"].rate.state == "unknown"
    assert rows["failing"].detail == "token expired"
    assert rows["mirrored"].detail == ""
    assert rows["worker"].kind == "mcp"
    assert [r.can_retry for r in out.sources] == [True] * 5 + [False]
    assert world.calls == {"states": 1, "rates": 1}


async def test_a_row_carries_its_failed_items_by_class_as_its_readers_see_them(
    world: World,
) -> None:
    counts = {"item": 1, "dependency": 2, "queued": 3}
    # counted from the waits when read: one given up for the item, two for a dependency
    waits = {
        "i1": ["r", 3, "write_refused:invalid"],
        "d1": ["r", 3, "unreachable"],
        "d2": ["r", 3, "http_503"],
        **{f"q{n}": ["r", 1, "unreachable"] for n in range(3)},
    }
    recent = NOW - timedelta(minutes=10)
    world.sources = [
        _source("a", "counted"),
        _source("a", "unread"),
        _source("b", "mirrored", access=MIRRORED_ACCESS),
    ]
    for name in ("counted", "mirrored"):
        state = _state("ok", recent)
        state["detail"] = json.dumps({**json.loads(state["detail"]), "file_waits": waits})
        world.states[("b" if name == "mirrored" else "a", name)] = state
    world.states[("a", "unread")] = _state("ok", recent)
    rows = {r.name: r for r in (await _list()).sources}
    assert rows["counted"].failed_counts == FailedCountsOut(**counts)
    assert rows["unread"].failed_counts is None, "before a turn that read its waits"
    assert rows["mirrored"].failed_counts is None


def _with(state: dict[str, str], **extra: Any) -> dict[str, str]:
    return {**state, "detail": json.dumps({**json.loads(state["detail"]), **extra})}


async def test_a_row_carries_its_probe_and_its_success_age(world: World) -> None:
    """Fails when a row's age runs from its last turn rather than its last ok one, when a
    source that never succeeded reads no age or 0, when a malformed probe fails the page or
    shows, or a probe shows on a row whose details its readers are not shown."""
    at = (NOW - timedelta(minutes=30)).isoformat()
    probe = {"status": "failed", "at": at, "failures": 3, "reason": "credential_refused"}
    created = NOW - timedelta(days=2)
    world.sources = [
        _source("a", name, created_at=created)
        for name in ("ok", "failing", "never", "later", "broken", "new")
    ]
    world.sources += [
        _source("a", "worker", credential_mode="worker", worker_subject="sa:bot"),
        _source("b", "mirrored", access=MIRRORED_ACCESS, created_at=created),
    ]
    recent = NOW - timedelta(minutes=5)
    failed = _state("failed", recent, "http_403")
    world.states = {
        ("a", "ok"): _state("ok", NOW - timedelta(minutes=10)),
        ("a", "failing"): _with(
            failed, last_ok_at=(NOW - timedelta(hours=2)).isoformat(), probe=probe
        ),
        ("a", "never"): failed,
        ("a", "later"): _with(failed, probe={**probe, "reason": "r" * 40}),
        ("a", "broken"): _with(failed, probe={**probe, "status": "exploded"}),
        ("a", "worker"): _with(
            _state("ok", recent), verified_at=(NOW - timedelta(minutes=20)).isoformat()
        ),
        ("b", "mirrored"): _with(failed, probe=probe),
    }
    rows = {r.name: r for r in (await _list()).sources}
    assert {n: r.last_success_age_s for n, r in rows.items()} == {
        "ok": 600,
        "failing": 7200,
        "never": 2 * 86_400,
        "later": 2 * 86_400,
        "broken": 2 * 86_400,
        "new": 2 * 86_400,
        "worker": 1200,
        "mirrored": 2 * 86_400,
    }
    assert rows["failing"].probe == ProbeOut(
        status="failed", at=at, failures=3, reason="credential_refused"
    )
    assert rows["later"].probe == ProbeOut(status="failed", at=at, failures=3, reason="")
    assert [rows[n].probe for n in ("ok", "never", "broken", "new", "worker", "mirrored")] == [
        None
    ] * 6
    assert world.calls == {"states": 1, "rates": 1}


async def test_a_row_names_its_container_behind_longest_as_the_list_does(world: World) -> None:
    """Fails when a source whose turns end ok while one channel is past its bound names no
    channel on its row, when one within its bound names one, or when a source whose
    containers its namespace's readers are not shown (a connected or a mirrored one) names
    any."""
    bound = content_bound_s(
        settings.knowledge_source_sync_interval_seconds,
        settings.knowledge_source_age_objective_factor,
    )
    recent = (NOW - timedelta(minutes=5)).isoformat()
    late = (NOW - timedelta(seconds=bound + 60)).isoformat()
    lagging = {
        "C1": {"name": "general", "health": "ok", "synced_through": recent},
        "C2": {"name": "design", "health": "failing", "synced_through": late},
        # Archived long ago: a stopped channel never holds its source back.
        "C3": {"name": "random", "health": "stopped", "synced_through": "2026-01-01T00:00:00Z"},
    }
    world.sources = [
        _source("a", "chat", kind="slack"),
        _source("a", "quiet", kind="slack"),
        _source("a", "connected", kind="linear", credential_mode="connected"),
        _source("b", "mirrored", kind="slack", access=MIRRORED_ACCESS),
    ]
    synced = _state("ok", NOW - timedelta(minutes=5))
    world.states = {
        ("a", "chat"): _with(synced, containers=lagging),
        ("a", "quiet"): _with(synced, containers={"C1": lagging["C1"], "C3": lagging["C3"]}),
        ("a", "connected"): _with(synced, containers=lagging),
        ("b", "mirrored"): _with(synced, containers=lagging),
    }
    rows = {r.name: r for r in (await _list()).sources}
    assert (rows["chat"].state, rows["chat"].lagging_container) == ("behind", "design")
    assert (rows["quiet"].state, rows["quiet"].lagging_container) == ("current", "")
    assert [rows[n].lagging_container for n in ("connected", "mirrored")] == ["", ""]


def test_the_row_states_its_freshness_once_and_the_answer_pages_by_next() -> None:
    """Fails when the row grows a second word or bound for what `state` and `lag_bound_s`
    already say, or the answer a second way on beside `next`."""
    assert "health" not in OrgSourceRow.model_fields
    assert [f for f in OrgSourceRow.model_fields if "bound" in f] == ["lag_bound_s"]
    assert "next_cursor" not in SourceListOrgOutput.model_fields


def _filtered(world: World, matching: set[str], count: int) -> None:
    """`count` sources of namespace a, r01 up, those named in `matching` failing."""
    world.sources = [_source("a", f"r{i:02}") for i in range(1, count + 1)]
    recent = NOW - timedelta(minutes=10)
    world.states = {
        ("a", s.name): _state("failed" if s.name in matching else "ok", recent)
        for s in world.sources
    }


async def test_a_state_filter_pages_matching_rows_and_reads_at_most_scan_pages(
    world: World,
) -> None:
    """Fails when a filtered page holds a row of another state, reads more than
    `SCAN_PAGES` pages of sources, or ends the walk at a short or empty page that has more
    to read after it."""
    _filtered(world, {"r01", "r02", "r05", "r12"}, 12)
    pages: list[list[str]] = []
    reads: list[int] = []
    out = await _list(page_size=2, states=["not_syncing"])
    while True:
        pages.append([r.name for r in out.sources])
        reads.append(len(world.pages))
        world.pages.clear()
        assert all(r.state == "not_syncing" for r in out.sources)
        if out.next is None:
            break
        assert out.next.arguments["states"] == ["not_syncing"]
        out = await _list(**{k: v for k, v in out.next.arguments.items() if k != "org"})
    assert pages == [["r01", "r02"], ["r05"], [], ["r12"]]
    assert reads == [1, source_health.SCAN_PAGES, source_health.SCAN_PAGES, 1]
    assert source_health.SCAN_PAGES == 2


async def test_a_page_filled_mid_batch_reads_on_from_its_last_row(world: World) -> None:
    """Fails when the rows after the one that filled a page are skipped."""
    _filtered(world, {"r01", "r03", "r04"}, 4)
    first = await _list(page_size=2, states=["not_syncing"])
    assert [r.name for r in first.sources] == ["r01", "r03"]
    assert first.next is not None
    second = await _list(**{k: v for k, v in first.next.arguments.items() if k != "org"})
    assert [r.name for r in second.sources] == ["r04"] and second.next is None


async def test_a_kinds_filter_reaches_the_registry_read(world: World) -> None:
    world.sources = [
        _source("a", "drive"),
        _source("a", "chat", kind="slack"),
        _source("a", "worker", credential_mode="worker", worker_subject="sa:bot"),
    ]
    out = await _list(kinds=["slack", "mcp"])
    assert [(r.name, r.kind) for r in out.sources] == [("chat", "slack"), ("worker", "mcp")]
    assert world.pages == [(("", ""), ("slack", "mcp"))]


@pytest.mark.parametrize(
    ("issued", "sent"),
    [
        ({"states": ["behind"]}, {"states": ["not_syncing"]}),
        ({"states": ["behind"]}, {}),
        ({}, {"states": ["behind"]}),
        ({"kinds": ["gdrive"]}, {"kinds": ["slack"]}),
        ({"kinds": ["gdrive"]}, {"kinds": ["gdrive"], "states": ["behind"]}),
    ],
)
async def test_a_cursor_reads_back_only_under_its_filters(
    world: World, issued: dict[str, Any], sent: dict[str, Any]
) -> None:
    world.sources = [_source("a", n) for n in ("x", "y", "z")]
    world.states = {("a", n): _state("ok", NOW - timedelta(hours=6)) for n in ("x", "y", "z")}
    first = await _list(page_size=1, **issued)
    assert first.next is not None
    cursor = first.next.arguments["cursor"]
    with pytest.raises(ValidationError):
        await _list(page_size=1, cursor=cursor, **sent)
    # The same filters, in another order or repeated, read it back.
    again = {k: list(reversed(v)) * 2 for k, v in issued.items()}
    assert (await _list(page_size=1, cursor=cursor, **again)).sources


async def test_an_unfiltered_cursor_binds_what_a_build_without_filters_binds(
    world: World,
) -> None:
    """Fails when a cursor an earlier build issued stops reading back during a rollout."""
    world.sources = [_source("a", n) for n in ("x", "y")]
    earlier = encode_bound_key((source_health._OP, ORG, "synced"), json.dumps(["a", "x"]))
    out = await _list(cursor=earlier)
    assert [r.name for r in out.sources] == ["y"]
    first = await _list(page_size=1)
    assert first.next is not None
    assert decode_bound_key(first.next.arguments["cursor"], (source_health._OP, ORG, "synced"))


async def test_the_first_synced_page_answers_the_totals_of_its_scope(world: World) -> None:
    """Fails when a later page or the live table reads the totals again, the totals read
    another scope than the page's, or the filters narrow them."""
    world.sources = [_source("a", n) for n in ("x", "y", "z")]
    first = await _list(page_size=1, kinds=["slack"])
    assert first.totals == OrgSourceTotals(sources=3, failing=1)
    assert world.totals == [_SCOPE]
    first = await _list(page_size=1)
    assert first.next is not None
    later = await _list(page_size=1, cursor=first.next.arguments["cursor"])
    live = await _list(rows="live")
    assert (later.totals, live.totals) == (None, None)
    assert world.totals == [_SCOPE, _SCOPE]


async def test_unread_totals_read_null_with_a_note(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed totals read fails the first page, whose rows need nothing from it."""
    world.sources = [_source("a", "x")]

    async def fails(org: str, scope: Any) -> store.OrgTotals:
        raise TimeoutError("totals")

    monkeypatch.setattr(store, "org_sources_totals", fails)
    out = await _list()
    assert ([r.name for r in out.sources], out.totals) == (["x"], None)
    assert degradations.current() == ["knowledge.source.list_org: totals_unread (TimeoutError)"]


@pytest.mark.parametrize(
    "body",
    [
        {"kinds": [f"k{i}" for i in range(17)]},
        {"kinds": ["k" * 65]},
        {"kinds": [""]},
        {"kinds": []},
        {"states": ["stale"]},
        {"states": []},
        {"page_size": 201},
        {"rows": "live", "states": ["behind"]},
        {"rows": "live", "kinds": ["gdrive"]},
        {"rows": "duplicates", "states": ["behind"]},
        {"rows": "duplicates", "kinds": ["notion"]},
    ],
)
def test_filters_outside_their_bounds_are_refused(body: dict[str, Any]) -> None:
    with pytest.raises(PydanticValidationError):
        SourceListOrgInput(org=ORG, **body)


def test_filters_inside_their_bounds_are_taken() -> None:
    every = list(get_args(SourceState))
    taken = SourceListOrgInput(
        org=ORG, states=every, kinds=[f"k{i}" for i in range(15)] + ["k" * 64]
    )
    assert taken.states == every and len(taken.kinds or ()) == 16


async def test_a_row_names_its_status_the_admin_action_and_the_dependency_held(
    world: World,
) -> None:
    """Fails when a row cannot say that the upstream turned its API off and what an admin
    does, which dependency holds the source, or reads anything more to say it."""
    recent = NOW - timedelta(minutes=10)
    off = {"reason": "accessnotconfigured", "action": DISABLED_ACTION, "at": "t"}
    hold = {"dependency": "embedder", "since": "s", "until": "u", "backoff_s": 30.0}
    world.sources = [_source("a", "off"), _source("a", "held"), _source("a", "new")]
    for name, extra in (("off", {"disabled": off}), ("held", {"dependency_hold": hold})):
        status = "upstream_disabled" if name == "off" else "dependency_hold"
        state = _state(status, recent, "e")
        state["detail"] = json.dumps({**json.loads(state["detail"]), **extra})
        world.states[("a", name)] = state
    rows = {r.name: r for r in (await _list()).sources}
    assert (rows["off"].state, rows["off"].status) == ("not_syncing", "upstream_disabled")
    assert rows["off"].disabled == KnowledgeSourceDisabled(**off)
    assert rows["held"].status == "dependency_hold" and rows["held"].disabled is None
    assert rows["held"].dependency_hold == DependencyHoldOut(**hold)
    assert (rows["new"].status, rows["new"].disabled, rows["new"].dependency_hold) == (
        "",
        None,
        None,
    )
    assert world.calls == {"states": 1, "rates": 1}


async def test_a_connected_source_shows_no_rate_and_its_budget_is_not_read(
    world: World,
) -> None:
    world.sources = [
        _source("a", "mine", credential_mode="connected", owner_subject="u"),
        _source("a", "shared"),
    ]
    world.rates = {"a/mine": RateState(1.0, None, 1.0, NOW + timedelta(seconds=60), 1)}
    world.admins = {"a"}
    mine, shared = (await _list()).sources
    assert mine.rate is None and mine.state != "paused"
    assert shared.rate is not None
    assert world.rated == ["a/shared"]


async def test_a_row_the_caller_does_not_administer_shows_no_budget(world: World) -> None:
    """A budget shows to the namespace's admins alone: a row the caller cannot retry reads
    no rate, and its state leaves the budget's pause out, as coverage and the card do."""
    world.sources = [_source("a", "x"), _source("b", "x")]
    world.states = {(ns, "x"): _state("ok", NOW - timedelta(minutes=10)) for ns in ("a", "b")}
    pause = RateState(1.0, None, 1.0, NOW + timedelta(seconds=120), 2)
    world.rates = {"a/x": pause, "b/x": pause}
    world.admins = {"a"}
    administered, viewed = (await _list()).sources
    assert (administered.can_retry, administered.state) == (True, "paused")
    assert administered.rate == sync_health.rate_view(pause, now=NOW)
    assert (viewed.can_retry, viewed.state, viewed.rate) == (False, "current", None)


async def test_an_unread_budget_reads_null_with_a_note(world: World) -> None:
    world.sources = [_source("a", "x")]
    world.states = {("a", "x"): _state("rate_limited", NOW)}
    world.rates = TimeoutError("budget store")
    world.admins = {"a"}
    out = await _list()
    assert [(r.rate, r.state) for r in out.sources] == [(None, "current")]
    assert degradations.current() == ["knowledge.source.list_org: rate_unread (TimeoutError)"]


async def test_an_unread_budget_no_row_would_show_is_not_noted(world: World) -> None:
    """The budgets are read beside the admin checks: a page of namespaces the caller does
    not administer shows no rate, so a failed budget read leaves no note."""
    world.sources = [_source("a", "x")]
    world.states = {("a", "x"): _state("ok", NOW)}
    world.rates = TimeoutError("budget store")
    out = await _list()
    assert [(r.rate, r.can_retry) for r in out.sources] == [(None, False)]
    assert world.calls["rates"] == 1
    assert degradations.current() == []


async def test_live_rows_map_leg_states_without_in_flight(world: World) -> None:
    opened = NOW - timedelta(minutes=5)
    world.legs = [
        _leg(
            "a",
            "events",
            breaker="open",
            opened_at=opened,
            outcomes_24h={"searched": 3, "unavailable:breaker_open": 1},
        ),
        _leg("hidden", "secret"),
    ]
    out = await _list(rows="live")
    assert out.live == [
        OrgLiveRow(
            namespace="a",
            name="events",
            engine="clickhouse",
            breaker="open",
            opened_at=opened,
            outcomes_24h={"searched": 3, "unavailable:breaker_open": 1},
            org_cap=8,
        )
    ]
    assert "in_flight" not in out.live[0].model_dump()
    assert out.sources == [] and out.next is None


async def test_a_live_row_of_an_inactive_namespace_is_left_out(world: World) -> None:
    world.legs = [_leg("a", "events"), _leg("retired", "events"), _leg("z", "orders")]
    world.inactive = {"retired"}
    out = await _list(rows="live")
    assert [(r.namespace, r.name) for r in out.live] == [("a", "events"), ("z", "orders")]


async def test_a_name_added_again_shows_the_registration_that_stands(world: World) -> None:
    """A source removed and added again under its name keeps its old id's leg state: its row
    shows the new registration's breaker and outcomes alone, as the namespace's own list
    does; a source removed for good shows no row, and a page that ends on it skips nothing."""
    opened = NOW - timedelta(minutes=5)
    world.legs = [
        _leg(
            "a",
            "events",
            source_id="src_old",
            breaker="open",
            opened_at=opened,
            outcomes_24h={"unavailable:upstream_error": 3},
        ),
        _leg("a", "events", source_id="src_new", outcomes_24h={"searched": 2}),
        _leg("a", "gone", source_id="src_gone"),
        _leg("a", "orders"),
    ]
    world.removed = {"src_old", "src_gone"}
    first = await _list(rows="live", page_size=1)
    assert first.live == [
        OrgLiveRow(
            namespace="a",
            name="events",
            engine="clickhouse",
            breaker="closed",
            opened_at=None,
            outcomes_24h={"searched": 2},
            org_cap=8,
        )
    ]
    assert first.next is not None
    second = await _list(rows="live", page_size=1, cursor=first.next.arguments["cursor"])
    assert [r.name for r in second.live] == ["orders"] and second.next is None


async def test_an_unread_live_table_reads_empty_with_a_note(world: World) -> None:
    world.legs = TimeoutError("audit")
    out = await _list(rows="live")
    assert (out.live, out.next) == ([], None)
    assert degradations.current() == ["knowledge.source.list_org: live_unread (TimeoutError)"]


async def test_an_unread_registration_list_reads_the_live_table_empty_with_a_note(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.legs = [_leg("a", "events")]

    async def fails(org: str, namespaces: list[str]) -> list[Any]:
        raise TimeoutError("registrations")

    monkeypatch.setattr(registrations, "rows", fails)
    out = await _list(rows="live")
    assert (out.live, out.next) == ([], None)
    assert degradations.current() == ["knowledge.source.list_org: live_unread (TimeoutError)"]


async def test_a_page_reads_its_states_budgets_and_admin_checks_at_once(world: World) -> None:
    world.sources = [_source(ns, "x") for ns in ("a", "b", "c")]
    world.admins = {"b"}
    out = await _list()
    assert [r.can_retry for r in out.sources] == [False, True, False]
    assert world.overlapped
    assert world.most == {"states", "rates", "admin:a", "admin:b", "admin:c"}


async def test_a_failed_state_read_stops_the_page_s_other_reads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [_source(ns, "x") for ns in ("a", "b")]
    stopped: list[str] = []

    async def hangs(name: str) -> bool:
        try:
            return await asyncio.Event().wait()
        finally:
            stopped.append(name)

    async def fails(org: str, sources: Any) -> Any:
        await asyncio.sleep(0)
        raise TimeoutError("states")

    monkeypatch.setattr(store, "read_states_of", fails)
    monkeypatch.setattr(sync_health, "rate_states", lambda org, sources: hangs("rates"))
    monkeypatch.setattr(authz, "row_in_scope", lambda org, ns, *a, **k: hangs(f"admin:{ns}"))
    with pytest.raises(TimeoutError):
        await _list()
    # Stopped before the call failed, not left running past its answer.
    assert sorted(stopped) == ["admin:a", "admin:b", "rates"]


async def test_a_failed_scope_check_stops_the_live_page_s_directory_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.legs = [_leg("a", "warehouse")]
    stopped: list[str] = []

    async def fails(scope: Any, names: Any) -> list[str]:
        await asyncio.sleep(0)
        raise TimeoutError("scope")

    async def hangs(pairs: Any) -> set[tuple[str, str]]:
        try:
            await asyncio.Event().wait()
            return set()
        finally:
            stopped.append("inactive")

    monkeypatch.setattr(context, "admitted", fails)
    monkeypatch.setattr(store, "inactive_namespaces", hangs)
    with pytest.raises(TimeoutError):
        await _list(rows="live")
    assert stopped == ["inactive"]


async def test_the_answer_is_an_envelope_with_no_unread_count(world: World) -> None:
    out = await _list()
    assert isinstance(out, Envelope) and out.namespaces_unread_count is None
    assert out.coverage is None and out.cut is None


@pytest.mark.parametrize("rows", ["synced", "live"])
async def test_each_page_names_the_sync_turns_a_pod_runs_at_once(
    world: World, monkeypatch: pytest.MonkeyPatch, rows: str
) -> None:
    # The value in force on the answering replica, a runtime override included.
    monkeypatch.setattr(settings, "knowledge_source_sync_concurrency", 8)
    assert (await _list(rows=rows)).sync_concurrency == 8


async def test_only_an_org_reach_lists_the_org(world: World) -> None:
    world.sources = [_source("a", "x")]
    scoped = AuthInfo(
        subject="ana",
        org=ORG,
        namespaces=("a",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
        ns_roles=(("a", "admin"),),
    )
    world.auth = scoped
    with pytest.raises(AuthInsufficientError):
        await _list()
    world.auth = AuthInfo(
        subject="ops",
        org=ORG,
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )
    assert authz.org_reach(world.auth, ORG)
    assert [r.name for r in (await _list()).sources] == ["x"]


async def test_no_scope_reads_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def closed(org: str) -> OrgScopeFilter:
        return OrgScopeFilter(accessible=False, where="", params={})

    monkeypatch.setattr(context, "resolve_org_scope", closed)
    world.sources = [_source("a", "x")]
    assert (await _list()).sources == []
    assert world.calls == {"states": 0, "rates": 0}


async def test_the_postgres_page_binds_its_key_and_the_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import pg_sources

    monkeypatch.setattr(store.pg, "enabled", lambda: True)
    seen: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        seen.append((sql, args))
        return []

    monkeypatch.setattr(pg_sources.pg, "fetch", fetch)
    scope = OrgScopeFilter(
        accessible=True,
        where=" AND namespace IN {ns_list:Array(String)}",
        params={"ns_list": ["a", "b"]},
    )
    assert await store.org_sources_page(ORG, scope, ("a", "x"), limit=3) == []
    [(sql, args)] = seen
    assert "WHERE org = $1 AND active AND" in sql and "NOT n.active" in sql
    assert "(namespace, name) > ($2, $3) AND namespace = ANY($4::text[])" in sql
    assert sql.endswith("ORDER BY namespace, name LIMIT $5")
    assert args == (ORG, "a", "x", ["a", "b"], 3)


async def test_the_postgres_page_binds_its_kinds_after_the_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import pg_sources

    monkeypatch.setattr(store.pg, "enabled", lambda: True)
    seen: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        seen.append((sql, args))
        return []

    monkeypatch.setattr(pg_sources.pg, "fetch", fetch)
    scope = OrgScopeFilter(
        accessible=True,
        where=" AND namespace IN {ns_list:Array(String)}",
        params={"ns_list": ["a"]},
    )
    assert await store.org_sources_page(ORG, scope, ("", ""), limit=3, kinds=["mcp"]) == []
    [(sql, args)] = seen
    assert "AND namespace = ANY($4::text[]) AND CASE WHEN" in sql
    assert (
        "THEN 'mcp' ELSE (CASE WHEN source_kind = '' THEN kind ELSE source_kind END) END "
        "= ANY($5::text[])"
    ) in sql
    assert sql.endswith("ORDER BY namespace, name LIMIT $6")
    assert args == (ORG, "", "", ["a"], ["mcp"], 3)


async def test_the_postgres_totals_scope_the_registry_and_read_the_sync_heads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the scope's terms leave the registry's subquery, where `namespace` would
    name two columns, or the totals read the heads before their copy is done."""
    from server.core import pg_cursors
    from server.knowledge.store import pg_sources

    monkeypatch.setattr(store.pg, "enabled", lambda: True)
    copies: list[str] = []

    async def done(copy: str) -> None:
        copies.append(copy)

    seen: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(sql: str, *args: Any) -> dict[str, int]:
        seen.append((sql, args))
        return {"sources": 4, "failing": 2}

    monkeypatch.setattr(pg_cursors, "require_done", done)
    monkeypatch.setattr(pg_sources.pg, "fetchrow", fetchrow)
    scope = OrgScopeFilter(
        accessible=True,
        where=" AND namespace IN {ns_list:Array(String)}",
        params={"ns_list": ["a", "b"]},
    )
    assert await store.org_sources_totals(ORG, scope) == store.OrgTotals(4, 2)
    [(sql, args)] = seen
    inner = sql[sql.index("FROM (") : sql.index(") s LEFT JOIN")]
    assert "NOT n.active) AND namespace = ANY($4::text[])" in inner
    assert "c.status <> ALL($3::text[])" in sql and "c.consumer = $2" in sql
    assert args == (ORG, store.SYNC_STATE_CONSUMER, list(store.PASSED_STATUSES), ["a", "b"])
    assert copies == [store.SYNC_STATE_COPY]


def test_the_namespace_tab_counts_failing_sources_by_the_passed_statuses() -> None:
    """Fails when the dashboard's copy of the passing statuses, which a namespace admin's
    totals line counts failing sources by, drifts from the set the org-wide totals read."""
    tab = REPO_ROOT / "frontend/src/views/admin/HealthSources.tsx"
    found = re.search(r"const PASSED_STATUSES = new Set\(\[(.*?)\]\)", tab.read_text(), re.S)
    assert found is not None, f"PASSED_STATUSES is no longer a Set literal in {tab.name}"
    assert sorted(re.findall(r'"([^"]*)"', found.group(1))) == sorted(PASSED_STATUSES)


_WORDS = REPO_ROOT / "frontend/src/lib/sourceHealthWords.ts"


def test_the_state_filter_offers_the_states_the_op_takes() -> None:
    """Fails when the dashboard's State filter offers a state `states` refuses, or leaves
    out one it takes."""
    found = re.search(r"const SOURCE_STATES = \[(.*?)\] as const", _WORDS.read_text(), re.S)
    assert found is not None, f"SOURCE_STATES is no longer an array literal in {_WORDS.name}"
    assert re.findall(r'"([^"]*)"', found.group(1)) == list(get_args(SourceState))


def test_the_dashboard_words_every_probe_reason_its_status_does_not() -> None:
    """Fails when a probe records a reason the Probe cell has no words for, so it reads a
    failure without its cause: every code but a passing probe's, a timeout's and a kind's
    with no probe, which their status already words."""
    found = re.search(r"PROBE_REASON_WORDS[^=]*= \{(.*?)\};", _WORDS.read_text(), re.S)
    assert found is not None, f"PROBE_REASON_WORDS is no longer an object literal in {_WORDS.name}"
    worded = re.findall(r"^\s*(\w+):", found.group(1), re.M)
    assert sorted(worded) == sorted(REASONS - {"", "timeout", "kind_unsupported"})


# When a source's first and its last complete listing ended, and when its current one began.
FIRST, LAST = (NOW - timedelta(days=d) for d in (30, 2))
STARTED = (NOW - timedelta(hours=1)).isoformat()
# A mirror's name: the records counting a mirrored source's copies live under it.
MIRROR = "acl-" + "0f" * 12
_ORG_ADMIN = AuthInfo(
    subject="ops", org=ORG, namespaces=("*",), roles=(Role.ORG_ADMIN,), is_service_account=False
)
_PLATFORM_ADMIN = AuthInfo(
    subject="root",
    org=ORG,
    namespaces=("*",),
    roles=(Role.PLATFORM_ADMIN,),
    is_service_account=False,
)


def _listing(documents: int, estimate: int | None) -> dict[str, Any]:
    """A sync state's current listing, begun an hour ago and still running."""
    progress = passes.ListingProgress(STARTED, "", None, documents, estimate)
    return {passes.LISTING: progress.stored()}


def _completed(state: dict[str, str]) -> dict[str, str]:
    return _with(state, first_full_at=FIRST.isoformat(), last_full_at=LAST.isoformat())


def _good_row(source_id: str, namespace: str) -> dict[str, Any]:
    """A pass that ended ok ten minutes ago, as the pass records answer it."""
    return {
        "source_id": source_id,
        "namespace": namespace,
        "engine": "native",
        "last_ended_at": NOW - timedelta(minutes=10),
        "pass_id": f"pass-{namespace}",
        "started_at": NOW - timedelta(minutes=20),
        "trigger": "schedule",
        "full": True,
        "listed": 9,
        "written": 4,
        "unchanged": 5,
        "retired": 0,
        "failed": 0,
        "withheld": 0,
    }


async def test_a_page_reads_its_pass_records_once_per_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page reads its rows' pass records row by row rather than once for each
    of its namespaces, or under another op's name."""
    world.sources = [_source("a", n) for n in ("x", "y", "z")] + [_source("b", "x")]
    calls: list[tuple[str, list[str], str]] = []
    covered = source_passes.coverage

    async def coverage(org: str, namespace: str, srcs: Any, details: Any, **kw: Any) -> Any:
        calls.append((namespace, [s.name for s in srcs], kw["op"]))
        return await covered(org, namespace, srcs, details, **kw)

    monkeypatch.setattr(source_passes, "coverage", coverage)
    out = await _list()
    op = "knowledge.source.list_org"
    assert sorted(calls) == [("a", ["x", "y", "z"], op), ("b", ["x"], op)]
    assert sorted(world.pass_reads) == [(("a",), ("a/x", "a/y", "a/z")), (("b",), ("b/x",))]
    assert [r.progress is not None for r in out.sources] == [True] * 4


def _connected_owner(monkeypatch: pytest.MonkeyPatch, subject: str) -> None:
    """A caller whose own sign-in is `subject`'s, in a request that may read a mirror, with
    every connected account of the org in standing."""

    async def own_subject(auth: Any) -> tuple[str, str]:
        return ORG, subject

    async def get(org: str, owner: str, kind: str) -> Any:
        return SimpleNamespace(org=org, subject=owner, kind=kind)

    async def standing(src: KnowledgeSource, account: Any) -> KnowledgeSource:
        return src

    monkeypatch.setattr(request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(connected_accounts, "own_subject", own_subject)
    monkeypatch.setattr(account_store, "get", get)
    monkeypatch.setattr(connected_accounts, "_source_standing", standing)


async def test_a_row_answers_the_listings_its_namespace_list_answers(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source every reader sees loses its listing, rate, last good pass or
    full-listing times, a connected source the caller does not own shows its listing,
    its times or a pass, which knowledge.source.list shows only its owner, or its owner
    is not shown its times and last good pass."""
    world.sources = [
        _source("a", "docs"),
        _source("a", "private", credential_mode="connected", owner_subject="pat"),
    ]
    recent = NOW - timedelta(minutes=10)
    for name in ("docs", "private"):
        world.states[("a", name)] = _with(_completed(_state("ok", recent)), **_listing(40, 120))
    world.good = [_good_row("a/docs", "a"), _good_row("a/private", "a")]
    world.written = {("a/docs", "a"): 12, ("a/private", "a"): 7}
    _connected_owner(monkeypatch, "sam")
    rows = {r.name: r for r in (await _list()).sources}
    docs = rows["docs"]
    assert docs.progress is not None
    assert (docs.progress.scope, docs.progress.engine) == ("all", "native")
    assert (docs.progress.documents_done, docs.progress.documents_total_estimate) == (40, 120)
    assert (docs.progress.rate_per_hour, docs.progress.listing_started_at) == (12, STARTED)
    assert docs.progress.listing_ended_at == "" and docs.progress.pages_listed is None
    assert (docs.first_full_at, docs.last_full_at) == (FIRST.isoformat(), LAST.isoformat())
    [good] = docs.last_good_pass
    assert (good.pass_id, good.written, good.ended_at) == (
        "pass-a",
        4,
        (NOW - timedelta(minutes=10)).isoformat(),
    )
    private = rows["private"]
    assert private.progress is not None
    assert (private.progress.scope, private.progress.documents_done) == ("admitted", None)
    assert private.progress.rate_per_hour is None
    assert (private.first_full_at, private.last_full_at, private.last_good_pass) == ("", "", [])
    # Only the source whose sync block the caller is shown has its passes read.
    assert world.pass_reads == [(("a",), ("a/docs",))]

    # The owner is shown its times and its last good pass, whose counts describe copies
    # only some readers of the namespace may read.
    _connected_owner(monkeypatch, "pat")
    world.pass_reads.clear()
    private = {r.name: r for r in (await _list()).sources}["private"]
    assert private.progress is not None
    assert (private.progress.scope, private.progress.documents_done) == ("admitted", None)
    assert (private.first_full_at, private.last_full_at) == (FIRST.isoformat(), LAST.isoformat())
    [good] = private.last_good_pass
    assert (good.pass_id, good.listed, good.written) == ("pass-a", 0, 0)
    assert world.pass_reads == [(("a",), ("a/docs", "a/private"))]


async def test_an_assigned_source_shows_its_listings_and_a_worker_registration_none(
    world: World,
) -> None:
    """Fails when a source assigned to a worker subject, whose sync block
    knowledge.source.list shows though its details are hidden, loses its full-listing times
    or last good pass, or a source worker's registration, whose sync block it hides, shows
    either."""
    world.auth = _ORG_ADMIN
    world.sources = [
        _source("a", "assigned", credential_mode="worker", worker_subject="sa:bot"),
        _source("a", "registered", kind="mcp", credential_mode="worker"),
    ]
    for name in ("assigned", "registered"):
        world.states[("a", name)] = _completed(_state("ok", NOW - timedelta(minutes=10)))
    world.good = [_good_row("a/assigned", "a"), _good_row("a/registered", "a")]
    rows = {r.name: r for r in (await _list()).sources}
    assigned = rows["assigned"]
    assert (assigned.first_full_at, assigned.last_full_at) == (FIRST.isoformat(), LAST.isoformat())
    [good] = assigned.last_good_pass
    assert (good.pass_id, good.written) == ("pass-a", 4)
    registered = rows["registered"]
    assert (registered.first_full_at, registered.last_full_at) == ("", "")
    assert registered.last_good_pass == []
    assert world.pass_reads == [(("a",), ("a/assigned",))]


@pytest.mark.parametrize("hidden", [False, True], ids=["no_removal", "removal_unheld"])
async def test_an_assigned_source_s_listings_follow_the_caller_s_labels(
    world: World, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """Fails when a caller whose labels may hide a document of the namespace is answered,
    of a source assigned with namespace access, whose copies carry their uploads' labels,
    its listing figures, its rate, its last good pass's counts, which count every copy, or
    when its last full listing completed, which the age pass clears only where the source
    holds a copy, as knowledge.source.list withholds them; or a caller they hide none of is
    not. A mirrored assignment's last full listing goes to no caller."""
    world.sources = [
        _source("a", "assigned", credential_mode="worker", worker_subject="sa:bot"),
        _source(
            "a",
            "mirrored",
            credential_mode="worker",
            worker_subject="sa:bot",
            access=MIRRORED_ACCESS,
        ),
    ]
    world.states[("a", "mirrored")] = _completed(_state("ok", NOW - timedelta(minutes=10)))
    recent = NOW - timedelta(minutes=10)
    world.states[("a", "assigned")] = _with(_completed(_state("ok", recent)), **_listing(40, 120))
    world.good = [_good_row("a/assigned", "a")]
    world.written = {("a/assigned", "a"): 12}
    unheld = {"a": ("ops#1:everyone",)} if hidden else {}

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld=unheld)

    monkeypatch.setattr(label_scope, "_loader", load)
    rows = {r.name: r for r in (await _list()).sources}
    row = rows["assigned"]
    assert row.progress is not None
    [good] = row.last_good_pass
    progress = (row.progress.scope, row.progress.documents_done, row.progress.rate_per_hour)
    assert (progress, good.written) == (
        (("admitted", None, None), 0) if hidden else (("all", 40, 12), 4)
    )
    assert (row.first_full_at, row.last_full_at) == (
        FIRST.isoformat(),
        "" if hidden else LAST.isoformat(),
    )
    assert (rows["mirrored"].first_full_at, rows["mirrored"].last_full_at) == (
        FIRST.isoformat(),
        "",
    )


def _blocks_checked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names of the sources whose sync block a page checks, in order."""
    checked: list[str] = []
    shown = sources.sync_blocks_shown

    async def sync_blocks_shown(srcs: Any) -> set[str]:
        srcs = list(srcs)
        checked.extend(s.name for s in srcs)
        return await shown(srcs)

    monkeypatch.setattr(sources, "sync_blocks_shown", sync_blocks_shown)
    return checked


async def test_a_state_filter_reads_listings_only_for_the_rows_it_keeps(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page filtered by state checks the sync block or reads the pass records
    of a row its state drops."""
    _filtered(world, {"r01", "r03"}, 4)
    checked = _blocks_checked(monkeypatch)
    out = await _list(page_size=4, states=["not_syncing"])
    assert [r.name for r in out.sources] == ["r01", "r03"] and out.next is None
    assert checked == ["r01", "r03"]
    assert world.pass_reads == [(("a",), ("a/r01", "a/r03"))]


async def test_a_state_filter_reads_listings_only_for_the_rows_its_page_has_room_for(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page filtered by state checks the sync block or reads the pass records
    of a row past its size, which the next page reads again, or reads a namespace's pass
    records once for each page of sources it scanned."""
    _filtered(world, {"r01", "r03", "r04"}, 4)
    checked = _blocks_checked(monkeypatch)
    out = await _list(page_size=2, states=["not_syncing"])
    assert [r.name for r in out.sources] == ["r01", "r03"] and out.next is not None
    assert checked == ["r01", "r03"]
    assert world.pass_reads == [(("a",), ("a/r01", "a/r03"))]
    checked.clear()
    world.pass_reads.clear()
    out = await _list(**{k: v for k, v in out.next.arguments.items() if k != "org"})
    assert [r.name for r in out.sources] == ["r04"] and out.next is None
    assert checked == ["r04"]
    assert world.pass_reads == [(("a",), ("a/r04",))]


async def test_a_mirrored_source_shows_its_counts_to_no_caller(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org admin who administers a mirrored source's namespace, or a caller
    with auth off, is shown its listing or the counts of its last good pass, or loses its
    full-listing times, or when the mirror is read for them; or when a platform admin lists
    the org's sources at all."""
    world.sources = [_source("b", "mirrored", access=MIRRORED_ACCESS)]
    world.admins = {"b"}
    world.states[("b", "mirrored")] = _completed(_state("ok", NOW - timedelta(minutes=10)))
    world.good = [_good_row("b/mirrored", "b"), _good_row("b/mirrored", MIRROR)]
    world.written = {("b/mirrored", MIRROR): 30}
    mirror_reads: list[tuple[str, dict[str, str]]] = []

    async def live_mirror(org: str, namespace: str) -> str:
        return MIRROR

    async def read_states(org: str, namespace: str, ids: dict[str, str]) -> dict[str, Any]:
        mirror_reads.append((namespace, ids))
        return {"b/mirrored": {"detail": json.dumps(_listing(40, None))}}

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(source_passes.source_store, "read_states", read_states)

    for caller in (_ORG_ADMIN, None):
        world.auth = caller
        [row] = (await _list()).sources
        assert row.can_retry and row.progress is not None
        assert (row.progress.scope, row.progress.documents_done) == ("admitted", None)
        assert row.progress.rate_per_hour is None
        [good] = row.last_good_pass
        assert (good.pass_id, good.listed, good.written, good.unchanged) == ("pass-b", 0, 0, 0)
        assert (row.first_full_at, row.last_full_at) == (FIRST.isoformat(), LAST.isoformat())
    assert mirror_reads == []

    world.auth = _PLATFORM_ADMIN
    with pytest.raises(AuthInsufficientError):
        await _list()


async def test_unread_pass_records_leave_the_rate_and_passes_out_with_a_note(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when pass records that cannot be read fail the page or take the listing the
    sync state holds with them, or go unnoted."""
    world.sources = [_source("a", "docs")]
    world.states[("a", "docs")] = _with(_state("ok", NOW), **_listing(40, 120))
    world.good = [_good_row("a/docs", "a")]

    async def fails(*args: Any) -> Any:
        raise TimeoutError("passes")

    monkeypatch.setattr(passes_store, "last_good", fails)
    out = await _list()
    [row] = out.sources
    assert row.progress is not None
    assert (row.progress.documents_done, row.progress.rate_per_hour) == (40, None)
    assert row.last_good_pass == []
    assert degradations.current() == ["knowledge.source.list_org: passes_unread (TimeoutError)"]


def _registration(namespace: str, name: str, tenant: str = "notion:ws1", **over: Any) -> Any:
    """A page store registration holding its own credential, read collection-wide."""
    return _source(namespace, name, kind="notion", tenant_key=tenant, **over)


@pytest.fixture
def registered(world: World, monkeypatch: pytest.MonkeyPatch) -> list[KnowledgeSource]:
    """The org's sources holding their own credential, which the duplicates read lists."""
    regs: list[KnowledgeSource] = []

    async def shared_sources_of(org: str, kinds: Any) -> list[KnowledgeSource]:
        assert org == ORG
        return [r for r in regs if r.kind in kinds]

    monkeypatch.setattr(store, "shared_sources_of", shared_sources_of)
    return regs


async def test_duplicates_list_the_registrations_a_tenant_has_more_than_one_of(
    world: World, registered: list[KnowledgeSource]
) -> None:
    """Fails when a tenant one registration reads is listed, or a registration with no
    tenant known, one that reads with a person's credential, or a chat source of a team
    another one reads (each reads the channels it names); when a row of a namespace the
    scope leaves out or of an inactive namespace is listed; when a row names or counts a
    registration out of scope; or when its kept reason is lost."""
    registered += [
        _registration("a", "wiki"),
        _registration("b", "wiki", duplicate_reason="the team's own path"),
        _registration("hidden", "wiki"),
        _registration("gone", "wiki"),
        _registration("c", "alone", tenant="notion:ws2"),
        _registration("d", "unknown", tenant=""),
        _registration("e", "own", credential_mode="connected"),
        _source("f", "chat", kind="slack", tenant_key="slack:T1"),
        _source("g", "chat", kind="slack", tenant_key="slack:T1"),
    ]
    world.inactive = {"gone"}
    out = await _list(rows="duplicates")
    assert [(r.namespace, r.name) for r in out.duplicates] == [("a", "wiki"), ("b", "wiki")]
    first, second = out.duplicates
    assert [(o.namespace, o.name) for o in first.others] == [("b", "wiki")]
    assert (first.kind, first.tenant, first.access) == ("notion", "notion:ws1", "namespace")
    assert (first.duplicate_reason, second.duplicate_reason) == ("", "the team's own path")
    assert (out.sources, out.live, out.next) == ([], [], None)
    assert "hidden" not in first.model_dump()


async def test_a_duplicate_is_listed_only_through_registrations_the_scope_shows(
    world: World, registered: list[KnowledgeSource]
) -> None:
    """Fails when a registration is listed as a duplicate because of another registration
    of its tenant in a namespace the scope leaves out or an inactive namespace, or when a
    page's rows or cursor move with such registrations."""
    registered += [
        _registration("a", "wiki"),
        _registration("hidden", "wiki"),
        _registration("gone", "wiki"),
        _registration("b", "board", tenant="notion:ws2"),
        _registration("c", "board", tenant="notion:ws2"),
    ]
    world.inactive = {"gone"}
    shown = await _list(rows="duplicates", page_size=1)
    del registered[1:3]
    alone = await _list(rows="duplicates", page_size=1)
    assert [(r.namespace, r.name) for r in shown.duplicates] == [("b", "board")]
    assert shown.model_dump() == alone.model_dump()


async def test_duplicate_pages_follow_their_cursor(
    world: World, registered: list[KnowledgeSource]
) -> None:
    """Fails when a duplicates page holds more than its size, skips or repeats a row
    across pages, or reads back a cursor of another rows value."""
    registered += [_registration(ns, "wiki") for ns in ("a", "b", "c")]
    first = await _list(rows="duplicates", page_size=2)
    assert [r.namespace for r in first.duplicates] == ["a", "b"] and first.next is not None
    second = await _list(rows="duplicates", page_size=2, cursor=first.next.arguments["cursor"])
    assert [r.namespace for r in second.duplicates] == ["c"] and second.next is None
    with pytest.raises(ValidationError):
        await _list(rows="live", cursor=first.next.arguments["cursor"])
