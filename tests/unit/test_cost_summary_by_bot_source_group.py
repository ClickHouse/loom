"""cost.summary groups the ledger by `bot`, by `source` (the registered source a row's
`args['source_id']` names, with its name) and by `idp_group` (each identity-provider group
the caller is in now). A call counts in each of its caller's groups, so those rows
overlap and the totals count it once; under the Postgres authority the groups are the
head's. The statements run on clickhouse-local against the production table definitions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth.context import OrgScopeFilter
from server.core import pg, pg_groups
from server.core.errors import OverloadedError, ScopeTooLargeError
from server.insights.api.models_cost import CostSummaryInput, CostSummaryOutput
from server.insights.app import cost as h
from server.insights.store import cost as cost_store
from server.knowledge.app import source_names
from server.settings import settings
from tests.fixtures.ledger_rows import event_row, insert_sql
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

NOW = datetime.now(UTC)
TODAY = NOW.date()
ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"
# The head's groups as `pg_groups.memberships` returns them, in Postgres's spacing.
HEAD_MEMBERSHIPS = (
    f'{{"member" : "{ALICE}", "group_id" : "eng"}}\n{{"member" : "{CAROL}", "group_id" : "sre"}}'
)
DOCS_ID = "5f0c1d2e-0000-4000-8000-000000000001"
OTHER_ID = "5f0c1d2e-0000-4000-8000-000000000002"

sql_test = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _group(group_id: str, members: list[str], **kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "group_id": group_id,
        "members": members,
        "deleted": False,
        "version": 1,
        **kw,
    }


def _setup() -> list[str]:
    """Alice (in eng and ops) and Bob (in eng) ask through a bot, Carol (in no live group)
    asks directly, and a source's sync turn and a call that proved another source run with
    no caller."""
    rows = [
        event_row(ts=NOW, subject=ALICE, bot="triage-bot", upstream_cost_usd=0.25),
        event_row(ts=NOW, subject=BOB, bot="triage-bot", upstream_cost_usd=0.125),
        event_row(ts=NOW, subject=CAROL, upstream_cost_usd=0.0625),
        event_row(
            ts=NOW,
            operation="worker.knowledge_source_sync.turn",
            kind="worker",
            request_id="st_" + "a" * 32,
            args={"source_id": DOCS_ID},
            upstream_cost_usd=0.5,
        ),
        event_row(
            ts=NOW,
            operation="knowledge.source_worker.turn",
            args={"source_id": OTHER_ID},
        ),
    ]
    groups = [
        _group("eng", [ALICE, BOB]),
        _group("ops", [ALICE]),
        # A deleted group, and Carol's group in another org, count for nobody here.
        _group("old", [CAROL], deleted=True, version=2),
        _group("other", [CAROL], org="globex"),
    ]
    return [
        ddl("agent_events"),
        ddl("agent_events_private"),
        ddl("principal_groups"),
        *(insert_sql("loom.agent_events", [r]) for r in rows),
        *(insert_sql("loom.principal_groups", [g]) for g in groups),
    ]


def _summary(
    monkeypatch: pytest.MonkeyPatch, group_by: list[str], ch: Any = None
) -> CostSummaryOutput:
    monkeypatch.setattr(h, "get_client", lambda: ch or LocalCH(*_setup()))
    inp = CostSummaryInput(
        org="acme", namespace="team-a", from_date=TODAY, to_date=TODAY, group_by=group_by
    )
    return asyncio.run(h.handle_cost_summary(inp))


@pytest.fixture
def named(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str], str | None]]:
    """The source registry: one source by name; it does not hold the other id."""
    asked: list[tuple[str, list[str], str | None]] = []

    async def names_of(
        org: str, ids: list[str], *, namespace: str | None, scope: OrgScopeFilter | None
    ) -> dict[str, str]:
        asked.append((org, sorted(ids), namespace))
        return {DOCS_ID: "design-docs"}

    monkeypatch.setattr(source_names, "names_of", names_of)
    return asked


@sql_test
def test_by_bot_each_bot_books_its_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _summary(monkeypatch, ["bot"])
    by_bot = {r.bot: (r.ops, r.cost_usd) for r in out.rows}
    assert by_bot == {"triage-bot": (2, 0.375), "": (3, 0.5625)}
    assert (out.total_ops, out.total_cost_usd) == (5, 0.9375)


@sql_test
def test_by_source_a_row_names_its_source_and_an_unknown_one_reads_empty(
    monkeypatch: pytest.MonkeyPatch, named: list[tuple[str, list[str], str | None]]
) -> None:
    out = _summary(monkeypatch, ["source"])
    by_source = {r.source: (r.ops, r.cost_usd, r.source_name) for r in out.rows}
    assert by_source == {
        DOCS_ID: (1, 0.5, "design-docs"),
        OTHER_ID: (1, 0.0, ""),
        "": (3, 0.4375, ""),
    }
    assert named == [("acme", sorted(["", DOCS_ID, OTHER_ID]), "team-a")]
    assert (out.total_ops, out.total_cost_usd) == (5, 0.9375)


@sql_test
def test_by_group_a_call_counts_in_each_group_and_once_in_the_totals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _summary(monkeypatch, ["idp_group"])
    by_group = {r.idp_group: (r.ops, r.cost_usd) for r in out.rows}
    assert by_group == {
        "group:eng": (2, 0.375),
        "group:ops": (1, 0.25),
        # No group: Carol, the sync turn and the call with no caller.
        "": (3, 0.5625),
    }
    assert sum(r.ops for r in out.rows) == 6
    assert (out.total_ops, out.total_cost_usd) == (5, 0.9375)


@sql_test
def test_by_group_under_postgres_the_groups_are_the_heads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The head holds the groups and the ClickHouse rows stopped at its copy: Bob left eng
    and Carol joined sre after it, in the head alone."""

    async def memberships(org: str, *, at_most: int | None) -> str:
        assert org == "acme"
        return HEAD_MEMBERSHIPS

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_groups, "memberships", memberships)
    out = _summary(monkeypatch, ["idp_group"], KeptCH(tmp_path, *_setup()))
    by_group = {r.idp_group: (r.ops, r.cost_usd) for r in out.rows}
    assert by_group == {
        "group:eng": (1, 0.25),
        "group:sre": (1, 0.0625),
        # Bob, the sync turn and the call with no caller.
        "": (3, 0.625),
    }
    assert (out.total_ops, out.total_cost_usd) == (5, 0.9375)


@sql_test
def test_by_group_and_model_under_postgres_the_groups_are_the_heads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The scan by model joins the head's memberships as the plain scan does."""

    async def memberships(org: str, *, at_most: int | None) -> str:
        return HEAD_MEMBERSHIPS

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_groups, "memberships", memberships)
    out = _summary(monkeypatch, ["idp_group", "model"], KeptCH(tmp_path, *_setup()))
    ops: dict[str, int] = {}
    for r in out.rows:
        ops[r.idp_group] = ops.get(r.idp_group, 0) + r.ops
    assert ops == {"group:eng": 1, "group:sre": 1, "": 3}
    assert (out.total_ops, out.total_cost_usd) == (5, 0.9375)


class _Head:
    """The head's member rows, (group id, member, group deleted), on one pooled connection
    that answers the count and each page of `pg_groups.memberships` as their statements do:
    the rows counted up to the limit; the next rows past the key in key order, the live
    groups' as text a line."""

    def __init__(self, *rows: tuple[str, str, bool]) -> None:
        self.rows = sorted(rows)
        self.pages = 0

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[_Head]:
        yield self

    @asynccontextmanager
    async def transaction(self, **options: Any) -> AsyncIterator[None]:
        yield

    async def fetchval(self, sql: str, org: str, limit: int) -> int:
        return min(len(self.rows), limit)

    async def fetchrow(
        self, sql: str, org: str, group_id: str, member: str, limit: int
    ) -> dict[str, Any]:
        self.pages += 1
        page = [r for r in self.rows if r[:2] > (group_id, member)][:limit]
        body = "\n".join(
            f'{{"member" : "{m}", "group_id" : "{g}"}}' for g, m, deleted in page if not deleted
        )
        return {"n": len(page) or None, "last": list(page[-1][:2]) if page else None, "body": body}


@sql_test
@pytest.mark.parametrize(("page", "pages"), [(1, 4), (2, 2), (100, 1)])
def test_by_group_under_postgres_memberships_read_in_pages_give_the_one_page_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, page: int, pages: int
) -> None:
    """Bob is in a deleted group alone, so he counts in none."""
    head = _Head(("eng", ALICE, False), ("old", BOB, True), ("sre", CAROL, False))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "connection", head.connection)
    monkeypatch.setattr(pg_groups, "_MEMBERSHIPS_PAGE", page)
    out = _summary(monkeypatch, ["idp_group"], KeptCH(tmp_path, *_setup()))
    assert head.pages == pages
    assert {r.idp_group: (r.ops, r.cost_usd) for r in out.rows} == {
        "group:eng": (1, 0.25),
        "group:sre": (1, 0.0625),
        "": (3, 0.625),
    }
    assert (out.total_ops, out.total_cost_usd) == (5, 0.9375)


class _NoClickHouse:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"ClickHouse {name} called")


@sql_test
def test_by_group_under_postgres_an_org_past_the_member_ceiling_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Refused on the count, before any page or ClickHouse statement; a deleted group's
    rows count. At 0 the ceiling is off. ClickHouse-only joins its own table and is not
    bounded."""
    head = _Head(("eng", ALICE, False), ("old", BOB, True), ("sre", CAROL, False))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "connection", head.connection)
    monkeypatch.setattr(pg_groups, "_MEMBERSHIPS_PAGE", 1)
    monkeypatch.setattr(settings, "cost_group_members_ceiling_rows", 2)
    with pytest.raises(ScopeTooLargeError) as refused:
        _summary(monkeypatch, ["idp_group"], _NoClickHouse())
    assert refused.value.extra == {"field": "group_by", "ceiling": 2}
    assert head.pages == 0

    monkeypatch.setattr(settings, "cost_group_members_ceiling_rows", 0)
    out = _summary(monkeypatch, ["idp_group"], KeptCH(tmp_path, *_setup()))
    assert {r.idp_group: r.ops for r in out.rows} == {"group:eng": 1, "group:sre": 1, "": 3}
    assert head.pages == 4

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "cost_group_members_ceiling_rows", 1)
    out = _summary(monkeypatch, ["idp_group"])
    assert {r.idp_group: r.ops for r in out.rows} == {"group:eng": 2, "group:ops": 1, "": 3}


def test_by_group_under_postgres_a_read_past_the_process_limit_waits_then_answers_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At a limit of 1, a read that starts while another holds the slot waits for what is
    left of the op's budget: it reads once the first is done, or answers 503 OVERLOADED
    without reading. A failed read gives its slot back. ClickHouse-only joins its own table
    and takes no slot."""
    reading, release = asyncio.Event(), asyncio.Event()
    read: list[str] = []

    async def memberships(org: str, *, at_most: int | None) -> str:
        read.append(org)
        if org == "slow":
            reading.set()
            await release.wait()
        if org == "broken":
            raise ConnectionError("the head went away")
        return HEAD_MEMBERSHIPS

    budgets: list[str] = []
    left_s = 0.05

    def time_left_s(op: str) -> float:
        budgets.append(op)
        return left_s

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_groups, "memberships", memberships)
    monkeypatch.setattr(cost_store, "request_time_left_s", time_left_s)
    monkeypatch.setattr(settings, "cost_group_reads_max_concurrent", 1)

    async def run() -> None:
        nonlocal left_s
        first = asyncio.create_task(cost_store.scan_table("slow", ["idp_group"]))
        await reading.wait()
        with pytest.raises(OverloadedError) as busy:
            await cost_store.scan_table("acme", ["idp_group"])
        assert busy.value.extra == {"retry_after_s": 2, "reason": "group_reads_busy"}
        assert read == ["slow"]

        monkeypatch.setattr(pg, "enabled", lambda: False)
        assert await cost_store.scan_table("acme", ["idp_group"]) is None
        monkeypatch.setattr(pg, "enabled", lambda: True)

        left_s = 30.0
        waiting = asyncio.create_task(cost_store.scan_table("acme", ["idp_group"]))
        await asyncio.sleep(0.01)
        assert read == ["slow"] and not waiting.done()
        release.set()
        for done in await asyncio.gather(first, waiting):
            assert done is not None and done.files[0].data == HEAD_MEMBERSHIPS.encode()
        assert read == ["slow", "acme"]

        with pytest.raises(ConnectionError):
            await cost_store.scan_table("broken", ["idp_group"])
        # A free slot is taken at once, even with the budget spent.
        left_s = 0.0
        assert await cost_store.scan_table("acme", ["idp_group"]) is not None

    asyncio.run(run())
    assert budgets == ["cost.summary"] * 5


@sql_test
def test_by_group_under_postgres_an_org_with_no_live_group_reads_one_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def memberships(org: str, *, at_most: int | None) -> str:
        return ""

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_groups, "memberships", memberships)
    out = _summary(monkeypatch, ["idp_group"], KeptCH(tmp_path, *_setup()))
    assert {r.idp_group: (r.ops, r.cost_usd) for r in out.rows} == {"": (5, 0.9375)}
    assert (out.total_ops, out.total_cost_usd) == (5, 0.9375)


@sql_test
def test_by_group_and_day_the_totals_still_count_each_call_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _summary(monkeypatch, ["day", "idp_group"])
    assert {(r.day, r.idp_group) for r in out.rows} == {
        (TODAY, "group:eng"),
        (TODAY, "group:ops"),
        (TODAY, ""),
    }
    assert (out.total_ops, out.total_cost_usd) == (5, 0.9375)


def test_only_the_group_grouping_reads_the_group_membership() -> None:
    assert "principal_groups" in cost_store.scan_source(["day", "idp_group"])
    for dims in (["bot"], ["source"], ["day", "model"], []):
        assert "principal_groups" not in cost_store.scan_source(dims)
    assert cost_store.select_dims(["day", "source", "idp_group", "bot"]) == (
        "toDate(ts) AS day, args['source_id'] AS source, g.idp_group AS idp_group, bot"
    )


def test_source_names_keep_the_sources_the_summary_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [(DOCS_ID, "team-a", "design-docs"), (OTHER_ID, "team-b", "elsewhere")]
    asked: list[list[str]] = []

    async def names_by_id(org: str, ids: list[str]) -> list[tuple[str, str, str]]:
        asked.append(ids)
        return found

    async def admitted(scope: OrgScopeFilter, namespaces: list[str]) -> list[str]:
        return [ns for ns in namespaces if ns == "team-b"]

    monkeypatch.setattr(source_names.store, "names_by_id", names_by_id)
    monkeypatch.setattr(source_names, "admitted", admitted)
    one = asyncio.run(
        source_names.names_of(
            "acme", [DOCS_ID, "", OTHER_ID, DOCS_ID], namespace="team-a", scope=None
        )
    )
    assert one == {DOCS_ID: "design-docs"}
    assert asked == [sorted([DOCS_ID, OTHER_ID])]
    scope = OrgScopeFilter(accessible=True, where="", params={})
    org_wide = asyncio.run(source_names.names_of("acme", [DOCS_ID], namespace=None, scope=scope))
    assert org_wide == {OTHER_ID: "elsewhere"}
