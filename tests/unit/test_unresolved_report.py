"""The unresolved-reference report of `knowledge.source.list`, over a fake check store with
the admin check, the reach checks and the check worker's cursor patched. A defect these
fail on: a report for a caller who is not a namespace admin, or a statement run for one;
an answer without `applied`, or a plain entry that gains an `unresolved` key; a holder
whose grant cannot be verified counted as readable; a report on a mirrored source; a
source with no check rows left without its zeros; groups past the bound not marked
`truncated`; the samples setting not passed to the statement; holders past the scan bound
kept silently; `complete` read from anything but the worker's finished first walk; a
cached report served to a caller with other reach, or a reach check skipped on a cache
hit; the holder read run again within its minute, or shared across namespaces."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import authz
from server.knowledge.api.models_sources import KnowledgeSourceEntry, KnowledgeSourceListInput
from server.knowledge.app import link_checks, source_controls
from server.knowledge.app import sources as app
from server.knowledge.domain.link_checks import CURSOR_NS, REPORT_GROUPS, cursor_key, walked
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import link_checks as store
from server.operations.base import Role
from server.settings import settings
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

ENG = "eng"
AT = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
WALKED = {"after": [7, "", "", "", 0, 0], "recheck": ["", "", "", "", 0, 0]}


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

    async def holder_namespaces(self, org: str, namespace: str, *, n: int) -> list[str]:
        self.holder_reads.append((org, namespace, n))
        return list(self.holders[:n])

    async def report(
        self,
        org: str,
        namespace: str,
        sources: list[str],
        readable: list[str],
        *,
        samples: int,
        groups: int,
    ) -> list[dict[str, Any]]:
        self.reports.append(
            {
                "org": org,
                "namespace": namespace,
                "sources": list(sources),
                "readable": list(readable),
                "samples": samples,
                "groups": groups,
            }
        )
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
        "checked_at": AT.replace(tzinfo=None),
        "s_links": 5,
        "s_unresolved": 5,
        "s_unresolvable": 0,
        "s_groups": 1,
        "s_checked_at": AT.replace(tzinfo=None),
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
    assert [(a["field"], a["requested"], a["served"], a["setting"]) for a in out["applied"]] == [
        ("unresolved", True, False, None)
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


@pytest.mark.parametrize(
    ("cursor", "complete"),
    [({}, False), ({"backfill": {"to": 9, "key": ["", "", "", 0, 0]}}, False), (WALKED, True)],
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
    await _fill([_source("tracker_a")])
    [asked] = checks.reports
    assert asked["readable"] == [ENG, "support"]
    assert sorted(checks.reach_asked) == [ENG, "ops", "sales", "support"]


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


async def test_only_mirrored_sources_read_nothing(checks: _Checks) -> None:
    note, entries = await _fill([_source("drive", MIRRORED_ACCESS)])
    assert note is None and entries[0].unresolved is None
    assert (checks.holder_reads, checks.reports, checks.cursor_reads) == ([], [], [])


async def test_a_source_with_no_check_rows_reports_zeros_and_no_check_time(
    checks: _Checks,
) -> None:
    checks.cursor = {}
    _, [entry] = await _fill([_source("tracker_a")])
    assert entry.unresolved is not None
    assert entry.unresolved.model_dump() == {
        "links": 0,
        "unresolved": 0,
        "unresolvable": 0,
        "groups": [],
        "truncated": False,
        "checked_at": None,
        "complete": False,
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
    assert checks.holder_reads == [(ORG, ENG, store.HOLDER_SCAN_MAX + 1)]
    judged = sorted(checks.reach_asked)
    assert judged == sorted([*checks.holders[: store.HOLDER_SCAN_MAX], ENG])
    assert any(
        "more than 1000 holder namespaces" in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


async def test_a_report_is_cached_per_readable_set_and_reach_is_judged_every_call(
    checks: _Checks,
) -> None:
    checks.holders = ["ops"]
    checks.rows = [_row("tracker_a", "issue://example/app")]
    first = (await _fill([_source("tracker_a")]))[1][0].unresolved
    again = (await _fill([_source("tracker_a")]))[1][0].unresolved
    assert len(checks.reports) == 1 and first == again
    assert checks.reach_asked == [ENG, "ops", ENG, "ops"]
    # a caller who does not read `ops` gets a report of its own, never the cached one
    checks.reach = {"ops": False}
    await _fill([_source("tracker_a")])
    assert [r["readable"] for r in checks.reports] == [[ENG, "ops"], [ENG]]
    # another set of sources is another report
    await _fill([_source("tracker_a"), _source("tracker_b")])
    assert len(checks.reports) == 3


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
