"""The unresolved-reference report of `knowledge.source.list`, over a fake check store with
the admin check, the reach checks and the check worker's cursor patched. A defect these
fail on: a report for a caller who is not a namespace admin, or a statement run for one;
an answer without `applied`, or a plain entry that gains an `unresolved` key; a holder
whose grant cannot be verified counted as readable, or left unnoted; a report on a
mirrored source; a source with no check rows left without its zeros; groups past the
bound not marked `truncated`; the samples setting not passed to the statement; holders
past the scan bound kept silently; `complete` read from anything but the worker's
finished first walk; a check time read from anything but the rotation's last lap, which
no reach changes; a cached report served to a caller with other reach, or a reach check
skipped on a cache hit; a cached report served with a `complete` or check time its counts
were read before; a list that reads no report priced as the `unresolved` shape; the
holder read run again within its minute, or shared across namespaces; lists that miss the
cache at once each running the read; a cache past its byte bound; a report or holder list
kept or served under a label scope that hides something of it, or the entries a scope hides
on a readable holder left out of the statement."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import authz
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.api.models_sources import KnowledgeSourceEntry, KnowledgeSourceListInput
from server.knowledge.app import link_checks, source_controls
from server.knowledge.app import sources as app
from server.knowledge.domain.link_checks import (
    CURSOR_NS,
    REPORT_GROUPS,
    STAMP,
    cursor_key,
    lapped_at,
    stamp,
    walked,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import link_checks as store
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape
from server.operations.base import Role
from server.settings import settings
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

ENG = "eng"
AT = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)


def _stamped(state: dict[str, Any]) -> dict[str, Any]:
    """`state` as the worker's cursor write stores it, with its digest."""
    return state | {STAMP: stamp(state)}


# A walk an older build ended: its cursor write kept no digest of the state.
OLDER_WALK = {
    "after": [7, "", "", "", 0, 0],
    "recheck": ["", "", "", "", 0, 0],
    "lap_at": int(AT.timestamp()),
}
WALKED = _stamped(OLDER_WALK)


class _Checks:
    """The report's statements and the worker's cursor, each call recorded."""

    def __init__(self) -> None:
        self.holders: list[str] = []
        self.rows: list[dict[str, Any]] = []
        self.holder_reads: list[tuple[str, str, int]] = []
        self.reports: list[dict[str, Any]] = []
        self.cursor: dict[str, Any] = dict(WALKED)
        self.cursor_reads: list[str] = []
        self.admin = True
        # namespace -> what `row_reach` answers for it; a namespace missing reads True
        self.reach: dict[str, bool | None] = {}
        self.reach_asked: list[str] = []
        # set: each report read waits for it, and sets `entered` first
        self.gate: asyncio.Event | None = None
        self.entered = asyncio.Event()

    async def holder_namespaces(
        self, org: str, namespace: str, *, n: int, after: str = ""
    ) -> list[str]:
        self.holder_reads.append((org, namespace, n))
        return sorted(h for h in self.holders if h > after)[:n]

    async def report(
        self,
        org: str,
        namespace: str,
        sources: list[str],
        readable: list[str],
        *,
        hidden: tuple[str, ...] = (),
        strict: bool = False,
        samples: int,
        groups: int,
    ) -> list[dict[str, Any]]:
        self.reports.append(
            {
                "org": org,
                "namespace": namespace,
                "sources": list(sources),
                "readable": list(readable),
                "hidden": list(hidden),
                "strict": strict,
                "samples": samples,
                "groups": groups,
            }
        )
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        return [r for r in self.rows if r["source_name"] in sources]


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> _Checks:
    c = _Checks()
    monkeypatch.setattr(store, "holder_namespaces", c.holder_namespaces)
    monkeypatch.setattr(store, "report", c.report)

    async def is_admin(org: str, namespace: str) -> bool:
        return c.admin

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        if role != Role.VIEWER:  # the list's own admin checks
            return c.admin
        c.reach_asked.append(namespace)
        return c.reach.get(namespace, True)

    class _Cursor:
        def __init__(self, name: str, empty: Any, *, namespace: str) -> None:
            assert namespace == CURSOR_NS
            self.name = name

        async def read(self) -> dict[str, Any]:
            c.cursor_reads.append(self.name)
            return dict(c.cursor)

    monkeypatch.setattr(source_controls, "is_admin", is_admin)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(link_checks, "Cursor", _Cursor)
    return c


def _source(name: str, access: str = "namespace") -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG, namespace=ENG, name=name, kind="linear", source_id=name, access=access
    )


def _row(source: str, container: str, **kw: Any) -> dict[str, Any]:
    """A row of `store.report`: one group, with its source's totals."""
    row: dict[str, Any] = {
        "source_name": source,
        "relation": "references",
        "scheme": "issue",
        "container": container,
        "links": 5,
        "unresolved": 5,
        "unresolvable": 0,
        "samples": [f"{container}/99"],
        "s_links": 5,
        "s_unresolved": 5,
        "s_unresolvable": 0,
        "s_groups": 1,
    }
    return row | kw


async def _fill(
    found: list[KnowledgeSource], namespace: str = ENG
) -> tuple[Any, list[KnowledgeSourceEntry]]:
    entries = [KnowledgeSourceEntry(name=s.name, kind=s.kind) for s in found]
    note = await link_checks.fill_unresolved(ORG, namespace, found, entries)
    return note, entries


def test_a_list_without_the_flag_answers_an_empty_applied_and_no_report(
    fake: _Store, checks: _Checks
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    out = listed.model_dump(mode="json")
    assert out["applied"] == []
    assert out["sources"] and all("unresolved" not in e for e in out["sources"])
    assert (checks.holder_reads, checks.reports, checks.cursor_reads) == ([], [], [])


def test_a_caller_who_is_no_namespace_admin_gets_no_report_and_applied_names_the_field(
    fake: _Store, checks: _Checks
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    checks.admin = False
    listed = asyncio.run(
        app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS, unresolved=True)
        )
    )
    out = listed.model_dump(mode="json")
    assert [(a["field"], a["requested"], a["served"], a["reason"]) for a in out["applied"]] == [
        ("unresolved", True, False, "admin_only")
    ]
    assert out["sources"] and all("unresolved" not in e for e in out["sources"])
    assert (checks.holder_reads, checks.reports, checks.cursor_reads) == ([], [], [])


def test_an_admin_list_gives_each_namespace_source_its_report(
    fake: _Store, checks: _Checks
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    checks.rows = [_row("design-decks", "issue://example/app")]
    listed = asyncio.run(
        app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS, unresolved=True)
        )
    )
    out = listed.model_dump(mode="json")
    assert out["applied"] == []
    [entry] = out["sources"]
    assert entry["unresolved"] == {
        "links": 5,
        "unresolved": 5,
        "unresolvable": 0,
        "groups": [
            {
                "relation": "references",
                "scheme": "issue",
                "container": "issue://example/app",
                "links": 5,
                "unresolved": 5,
                "unresolvable": 0,
                "samples": ["issue://example/app/99"],
            }
        ],
        "truncated": False,
        "checked_at": "2026-03-02T09:30:00Z",
        "complete": True,
    }


def test_complete_says_the_workers_first_walk_of_the_namespace_ended() -> None:
    assert not walked({})
    assert not walked({"backfill": {"to": 9, "key": ["", "", "", 0, 0]}})
    # the backfill starts before the tail's cursor is set, and ends by setting it
    assert not walked({"after": [0, "", "", "", 0, 0], "backfill": {"to": 9, "key": []}})
    assert walked(WALKED)
    # an older build wrote the cursor last: its rows are walked again before they count
    assert not walked(OLDER_WALK)
    assert not walked(WALKED | {"after": [9, "", "", "", 0, 0]})


def test_the_check_time_is_when_the_rotation_last_ended_a_lap() -> None:
    assert lapped_at({}) is None and lapped_at({"lap_at": 0}) is None
    assert lapped_at(WALKED) == AT


async def test_every_source_with_check_rows_carries_the_laps_time_whatever_the_reach(
    checks: _Checks,
) -> None:
    checks.holders = ["ops"]
    checks.rows = [_row("tracker_a", "issue://example/app"), _row("tracker_b", "kb://w")]
    found = [_source("tracker_a"), _source("tracker_b"), _source("wiki")]
    _, entries = await _fill(found)
    checks.reach = {"ops": False}  # an admin with less reach
    _, narrower = await _fill(found)
    times = [e.unresolved.checked_at for e in (*entries, *narrower) if e.unresolved]
    # a source with no checked link has none
    assert times == [AT, AT, None, AT, AT, None]
    checks.cursor = {"after": WALKED["after"]}  # no lap ended yet
    _, early = await _fill(found)
    assert [e.unresolved.checked_at for e in early if e.unresolved] == [None, None, None]


@pytest.mark.parametrize(
    ("cursor", "complete"),
    [
        ({}, False),
        ({"backfill": {"to": 9, "key": ["", "", "", 0, 0]}}, False),
        (OLDER_WALK, False),
        (WALKED, True),
    ],
)
async def test_every_report_of_one_answer_carries_the_cursors_complete(
    checks: _Checks, cursor: dict[str, Any], complete: bool
) -> None:
    checks.cursor = cursor
    checks.rows = [_row("tracker_a", "issue://example/app")]
    _, entries = await _fill([_source("tracker_a"), _source("tracker_b")])
    assert [e.unresolved.complete for e in entries if e.unresolved] == [complete, complete]
    assert checks.cursor_reads == [cursor_key(ORG, ENG)]


async def test_a_holder_whose_grant_cannot_be_verified_counts_as_unread(checks: _Checks) -> None:
    checks.holders = ["ops", "sales", "support"]
    checks.reach = {"ops": None, "sales": False}
    with degradations.scoped() as notes:
        await _fill([_source("tracker_a")])
    [asked] = checks.reports
    assert asked["readable"] == [ENG, "support"]
    assert sorted(checks.reach_asked) == [ENG, "ops", "sales", "support"]
    # one note, which names no namespace
    assert notes == ["identity: unresolved_reach_unverified"]


async def test_the_callers_own_namespace_is_judged_with_no_foreign_holder(
    checks: _Checks,
) -> None:
    await _fill([_source("tracker_a")])
    assert checks.reach_asked == [ENG] and checks.reports[0]["readable"] == [ENG]


async def test_a_mirrored_source_keeps_no_report(checks: _Checks) -> None:
    _, entries = await _fill([_source("tracker_a"), _source("drive", MIRRORED_ACCESS)])
    assert entries[0].unresolved is not None and entries[1].unresolved is None
    assert checks.reports[0]["sources"] == ["tracker_a"]
    assert "unresolved" not in entries[1].model_dump(mode="json")


async def test_only_a_list_that_reads_a_report_is_priced_as_the_unresolved_shape(
    checks: _Checks,
) -> None:
    checks.admin = False
    await _fill([_source("tracker_a")])
    checks.admin = True
    await _fill([_source("drive", MIRRORED_ACCESS)])
    assert current_budget_shape() == ""  # each is held to the plain list's budget
    await _fill([_source("tracker_a")])
    assert current_budget_shape() == "unresolved"


async def test_only_mirrored_sources_read_nothing(checks: _Checks) -> None:
    note, entries = await _fill([_source("drive", MIRRORED_ACCESS)])
    assert note is None and entries[0].unresolved is None
    assert (checks.holder_reads, checks.reports, checks.cursor_reads) == ([], [], [])


async def test_a_source_with_no_check_rows_reports_zeros_and_no_check_time(
    checks: _Checks,
) -> None:
    _, [entry] = await _fill([_source("tracker_a")])
    assert entry.unresolved is not None
    assert entry.unresolved.model_dump() == {
        "links": 0,
        "unresolved": 0,
        "unresolvable": 0,
        "groups": [],
        "truncated": False,
        "checked_at": None,
        "complete": True,
    }


async def test_groups_past_the_bound_mark_the_report_truncated(checks: _Checks) -> None:
    containers = [f"issue://example/app{n:02}" for n in range(REPORT_GROUPS)]
    totals = {"s_links": 255, "s_unresolved": 255, "s_groups": REPORT_GROUPS + 1}
    checks.rows = [_row("tracker_a", c, **totals) for c in containers]
    _, [entry] = await _fill([_source("tracker_a")])
    assert entry.unresolved is not None
    assert entry.unresolved.truncated and len(entry.unresolved.groups) == REPORT_GROUPS
    # the totals count the group left out too
    assert (entry.unresolved.links, entry.unresolved.unresolved) == (255, 255)
    assert checks.reports[0]["groups"] == REPORT_GROUPS
    checks.rows = [_row("tracker_b", "issue://example/app")]
    _, [whole] = await _fill([_source("tracker_b")])
    assert whole.unresolved is not None and not whole.unresolved.truncated


async def test_the_samples_setting_reaches_the_statement(
    checks: _Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_unresolved_samples_max", 3)
    await _fill([_source("tracker_a")])
    monkeypatch.setattr(settings, "knowledge_unresolved_samples_max", 0)
    await _fill([_source("tracker_a")])
    assert [r["samples"] for r in checks.reports] == [3, 0]


async def test_holders_past_the_scan_bound_are_dropped_with_a_warning(
    checks: _Checks, caplog: pytest.LogCaptureFixture
) -> None:
    checks.holders = [f"ns{n:04}" for n in range(store.HOLDER_SCAN_MAX + 5)]
    with caplog.at_level(logging.WARNING, logger=link_checks.log.name):
        await _fill([_source("tracker_a")])
    # The first page holds one more readable holder than the bound: no page follows it.
    assert checks.holder_reads == [(ORG, ENG, store.HOLDER_SCAN_MAX + 1)]
    judged = sorted(checks.reach_asked)
    assert judged == sorted([*checks.holders[: store.HOLDER_SCAN_MAX + 1], ENG])
    [report] = checks.reports
    assert report["readable"] == sorted([*checks.holders[: store.HOLDER_SCAN_MAX], ENG])
    assert any(
        "more than 1000 holder namespaces" in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


async def test_holders_the_caller_does_not_read_take_no_place_in_the_scan_bound(
    checks: _Checks,
) -> None:
    """A whole page of holders the caller does not read sorts before the one it reads,
    which the next page holds: the holders are read a page at a time until the bound holds
    readable ones or none are left, each page judged before the next is read, so the
    readable holder resolves its links."""
    hidden = [f"a{n:04}" for n in range(store.HOLDER_SCAN_MAX + 1)]
    checks.holders = [*hidden, "zz"]
    checks.reach = dict.fromkeys(hidden, False)
    await _fill([_source("tracker_a")])
    assert checks.holder_reads == [(ORG, ENG, store.HOLDER_SCAN_MAX + 1)] * 2
    # The first page, with the caller's own namespace, then the second.
    assert checks.reach_asked[-1] == "zz" and "zz" not in checks.reach_asked[:-1]
    assert sorted(checks.reach_asked) == sorted([ENG, *hidden, "zz"])
    [report] = checks.reports
    assert report["readable"] == [ENG, "zz"]


async def test_a_report_is_cached_per_readable_set_and_reach_is_judged_every_call(
    checks: _Checks,
) -> None:
    checks.holders = ["ops"]
    checks.rows = [_row("tracker_a", "issue://example/app")]
    first = (await _fill([_source("tracker_a")]))[1][0].unresolved
    again = (await _fill([_source("tracker_a")]))[1][0].unresolved
    assert len(checks.reports) == 1 and again == first
    assert checks.reach_asked == [ENG, "ops", ENG, "ops"]
    # a caller who does not read `ops` gets a report of its own, never the cached one
    checks.reach = {"ops": False}
    await _fill([_source("tracker_a")])
    assert [r["readable"] for r in checks.reports] == [[ENG, "ops"], [ENG]]
    # another set of sources is another report
    await _fill([_source("tracker_a"), _source("tracker_b")])
    assert len(checks.reports) == 3


async def test_a_report_cached_before_the_walk_or_a_lap_ended_is_read_again(
    checks: _Checks,
) -> None:
    checks.rows = [_row("tracker_a", "issue://example/app")]
    # the first walk runs, and the rotation has ended a lap: the first turn ends one over
    # the namespace's check rows before the walk writes any
    checks.cursor = WALKED | {"backfill": {"to": 9, "key": []}}
    walking = (await _fill([_source("tracker_a")]))[1][0].unresolved
    checks.cursor = dict(WALKED)
    done = (await _fill([_source("tracker_a")]))[1][0].unresolved
    later = AT + timedelta(minutes=20)
    checks.cursor = _stamped(WALKED | {"lap_at": int(later.timestamp())})
    lapped = (await _fill([_source("tracker_a")]))[1][0].unresolved
    # counts read while the walk ran are never served as complete, nor older ones with a
    # later lap's time
    assert len(checks.reports) == 3 and walking and done and lapped
    assert [(r.complete, r.checked_at) for r in (walking, done, lapped)] == [
        (False, AT),
        (True, AT),
        (True, later),
    ]
    assert checks.cursor_reads == [cursor_key(ORG, ENG)] * 3


async def test_the_holder_list_is_read_once_a_minute_per_namespace_for_every_caller(
    checks: _Checks,
) -> None:
    checks.holders = ["ops", "sales"]
    await _fill([_source("tracker_a")])
    checks.reach = {"sales": False}  # another admin, with other reach
    await _fill([_source("tracker_a")])
    assert checks.holder_reads == [(ORG, ENG, store.HOLDER_SCAN_MAX + 1)]
    assert checks.reach_asked == [ENG, "ops", "sales", ENG, "ops", "sales"]
    await _fill([_source("tracker_a")], namespace="research")
    assert [r[1] for r in checks.holder_reads] == [ENG, "research"]


async def test_lists_that_miss_the_cache_at_once_share_one_read(checks: _Checks) -> None:
    checks.holders = ["ops"]
    checks.rows = [_row("tracker_a", "issue://example/app")]
    checks.gate = asyncio.Event()
    lists = [asyncio.create_task(_fill([_source("tracker_a")])) for _ in range(3)]
    await checks.entered.wait()
    for _ in range(10):  # the other lists reach the read under way
        await asyncio.sleep(0)
    checks.gate.set()
    answers = [entries[0].unresolved for _, entries in await asyncio.gather(*lists)]
    assert len(checks.holder_reads) == 1 and len(checks.reports) == 1
    assert answers[0] is not None and answers.count(answers[0]) == 3
    assert sorted(checks.reach_asked) == [ENG] * 3 + ["ops"] * 3  # judged for each list


async def test_the_report_cache_drops_the_least_recent_past_its_byte_bound(
    checks: _Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks.holders = ["ops"]
    checks.rows = [_row("tracker_a", "issue://example/app")]
    await _fill([_source("tracker_a")])
    await _fill([_source("tracker_a")])
    assert len(checks.reports) == 1
    monkeypatch.setattr(link_checks._REPORTS, "maxweight", 1)
    checks.reach = {"ops": False}  # another readable set: a second entry, past the bound
    await _fill([_source("tracker_a")])
    checks.reach = {}
    await _fill([_source("tracker_a")])
    assert [r["readable"] for r in checks.reports] == [[ENG, "ops"], [ENG], [ENG, "ops"]]


LAPSED, OTHER = "x#1:everyone", "y#2:public"


def _scope(
    monkeypatch: pytest.MonkeyPatch, unheld: dict[str, tuple[str, ...]], *, unread: bool = False
) -> None:
    """A caller whose label scope does not hold `unheld`, by the namespace whose rows carry
    each entry, the removals unread when `unread`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        held = {t: e for t, e in unheld.items() if targets is None or t in targets}
        return LabelScope(targets=targets, unheld=held, summary_unread=unread)

    monkeypatch.setattr(label_scope, "_loader", load)


async def test_the_entries_hidden_on_readable_holders_reach_the_statement(
    checks: _Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`hidden` is the union of the unheld entries of the namespaces the caller reads, of
    those it does not read none; `strict` is whether the removals were read."""
    checks.holders = ["ops", "sales"]
    checks.reach = {"sales": False}
    _scope(monkeypatch, {"ops": (OTHER, LAPSED), "sales": ("z#3:public",)})
    await _fill([_source("tracker_a")])
    [asked] = checks.reports
    assert asked["readable"] == [ENG, "ops"]
    assert (asked["hidden"], asked["strict"]) == ([LAPSED, OTHER], False)
    _scope(monkeypatch, {}, unread=True)
    await _fill([_source("tracker_a")])
    assert (checks.reports[-1]["hidden"], checks.reports[-1]["strict"]) == ([], True)


@pytest.mark.parametrize(
    ("unheld", "unread"),
    [({ENG: (LAPSED,)}, False), ({}, True)],
    ids=["unheld_on_the_namespace", "removals_unread"],
)
async def test_a_scope_that_hides_check_rows_reads_and_keeps_neither_cache(
    checks: _Checks,
    monkeypatch: pytest.MonkeyPatch,
    unheld: dict[str, tuple[str, ...]],
    unread: bool,
) -> None:
    checks.holders = ["ops"]
    checks.rows = [_row("tracker_a", "issue://example/app")]
    _scope(monkeypatch, unheld, unread=unread)
    await _fill([_source("tracker_a")])
    monkeypatch.setattr(label_scope, "_loader", None)
    await _fill([_source("tracker_a")])  # nothing the hiding scope read was kept
    assert len(checks.holder_reads) == 2 and len(checks.reports) == 2
    _scope(monkeypatch, unheld, unread=unread)
    await _fill([_source("tracker_a")])  # nor is what the plain caller kept served
    await _fill([_source("tracker_a")])
    assert len(checks.holder_reads) == 4 and len(checks.reports) == 4


async def test_an_entry_hidden_on_a_holder_alone_reads_the_holders_but_no_cached_report(
    checks: _Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks.holders = ["ops"]
    checks.rows = [_row("tracker_a", "issue://example/app")]
    _scope(monkeypatch, {"ops": (LAPSED,)})
    await _fill([_source("tracker_a")])
    await _fill([_source("tracker_a")])
    assert len(checks.holder_reads) == 1 and len(checks.reports) == 2
    monkeypatch.setattr(label_scope, "_loader", None)
    await _fill([_source("tracker_a")])
    await _fill([_source("tracker_a")])
    assert len(checks.reports) == 3 and checks.reports[-1]["hidden"] == []
