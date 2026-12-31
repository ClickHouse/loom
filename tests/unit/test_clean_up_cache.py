"""How `memory.clean_up` keeps its groups (`server.memory.app.clean_up`): each on its own,
one read at a time, so a group that is slow or fails holds back none of the others; and
what a page of one serves a reader the report was not read for."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_clean_up import MemoryCleanUpInput
from server.memory.app import clean_up
from server.memory.domain.clean_up import GROUPS, Group, ReportRow
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.memory_rows import memory_head


def _row(group: Group) -> ReportRow:
    return ReportRow(
        memory_key=group,
        memory_id="6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11",
        agent="bot",
        user_id="-",
        session_id="-",
        sha="",
        written_on="2026-01-01",
    )


class _Store:
    """The statements: the groups read in order, and what each does instead of answering."""

    def __init__(self) -> None:
        self.read: list[Group] = []
        self.fails: set[Group] = set()
        self.held: dict[Group, asyncio.Event] = {}

    async def group_rows(self, org: str, namespace: str, group: Group, **_: Any) -> Any:
        self.read.append(group)
        if group in self.held:
            await self.held[group].wait()
        if group in self.fails:
            raise TimeoutError("the statement stopped at its limit")
        return [_row(group)], 1

    async def kept_since(self, org: str, **_: Any) -> Any:
        return naive_utc_now() - timedelta(days=120)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    made = _Store()
    monkeypatch.setattr(clean_up.store, "group_rows", made.group_rows)
    monkeypatch.setattr(clean_up.store, "kept_since", made.kept_since)
    clean_up._kept.clear()
    return made


@pytest.mark.asyncio
async def test_a_group_that_failed_is_named_and_read_again_before_the_others(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock(1000.0)
    monkeypatch.setattr("server.core.ttl_cache.time.monotonic", clock.monotonic)
    store.fails = {"unused"}

    first = await clean_up.report("o", "n", GROUPS)
    assert first.unread == ("unused",)
    assert first.totals == {"misleading": 1, "unused": 0, "not_served": 1}

    store.fails.clear()
    clock.advance(clean_up.KEEP_FAILED_S - 1)
    assert (await clean_up.report("o", "n", GROUPS)).unread == ("unused",)
    clock.advance(2)
    assert (await clean_up.report("o", "n", GROUPS)).unread == ()
    assert store.read == ["misleading", "unused", "not_served", "unused"]

    clock.advance(clean_up.KEEP_S)
    await clean_up.report("o", "n", ("misleading",))
    assert store.read[4:] == ["misleading"]


@pytest.mark.asyncio
async def test_a_slow_group_is_read_once_and_holds_back_no_other(store: _Store) -> None:
    store.held["not_served"] = asyncio.Event()
    slow = [asyncio.create_task(clean_up.report("o", "n", ("not_served",))) for _ in range(3)]
    async with asyncio.timeout(5):
        others = await clean_up.report("o", "n", ("misleading", "unused"))
    assert (others.totals, others.unread) == ({"misleading": 1, "unused": 1}, ())

    store.held["not_served"].set()
    assert [r.totals for r in await asyncio.gather(*slow)] == [{"not_served": 1}] * 3
    assert store.read.count("not_served") == 1


@pytest.mark.asyncio
async def test_a_group_is_read_as_the_org_s_own_and_not_the_caller_s(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every reader of the namespace shares a group's read, so its statements carry their
    own tag, the org's quota key and the org's tenant key, and the caller keeps its own.
    Fails when the read counts under the `-` tenant key: the reads of every org's groups
    would then share the slots the tenant reserve leaves one key."""
    from server.core import ch, tenant_pool

    seen: list[tuple[str, str, str]] = []
    group_rows = store.group_rows

    async def noted(org: str, namespace: str, group: Group, **kw: Any) -> Any:
        seen.append((ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()))
        return await group_rows(org, namespace, group, **kw)

    monkeypatch.setattr(clean_up.store, "group_rows", noted)

    async def call() -> tuple[str, str, str]:
        ch.set_query_tag("memory.clean_up req-1")
        ch.set_quota_key("o:alice")
        await clean_up.report("o", "n", ("misleading",))
        return ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()

    assert await asyncio.create_task(call()) == ("memory.clean_up req-1", "o:alice", "-")
    assert seen == [("memory.clean_up", "o:", "o")]


@pytest.mark.asyncio
async def test_no_receipts_judge_no_read(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    found = await clean_up.report("o", "n", GROUPS)
    assert found.receipts_since == ""
    assert store.read == ["misleading"]


def test_a_rows_source_ref_is_content() -> None:
    """A row's `source_ref` is the `source_trace` its writer sent, so `memory.clean_up` is
    a content read: it takes the audience and `include_per_item`, echoes the audience,
    and serves that text alone as content. Fails when the field is classed by its name as
    an id: the writer's text is then served to an audience that may not read it."""
    from server.core.per_item_scope import FIELD
    from server.memory.api.models_clean_up import MemoryCleanUpInput, MemoryCleanUpOutput
    from server.operations.content import census_class, content_fields
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["memory.clean_up"]
    assert op.returns_content and census_class(op) is not None
    assert content_fields(MemoryCleanUpOutput) == ["rows[].source_ref"]
    assert {"audience", FIELD} <= set(MemoryCleanUpInput.model_fields)
    assert "audience" in MemoryCleanUpOutput.model_fields


@pytest.mark.asyncio
async def test_a_page_under_a_narrowing_audience_lists_and_counts_only_rows_it_may_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report, read for every reader of the namespace, holds three memories: one of no
    one user, one of no one user whose head has since taken a removal entry, and one of a
    user. Under an audience, which reads the rows of no one user, the page lists the first
    alone and the group counts it alone: a head that carries a removal entry is not
    `cleanable`, whatever entries the request holds. Fails when a page serves such a head,
    with the text its writer sent, or when the total counts it or another user's memory."""
    entry = "finance#0:default_label"
    heads = {
        key: memory_head(
            org="o",
            namespace="n",
            memory_key=key,
            user_id=user,
            memory_id=f"6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b1{i}",
            source_trace=f"notes/{key}.md",
            reach_removed=removed,
        )
        for i, (key, user, removed) in enumerate(
            (("shared", "-", []), ("hidden", "-", [entry]), ("alices", "alice", []))
        )
    }
    rows = [
        ReportRow(
            memory_key=h.memory_key,
            memory_id=str(h.memory_id),
            agent=h.agent,
            user_id=h.user_id,
            session_id=h.session_id,
            sha=h.content_sha256,
            written_on="2026-01-01",
            misled=3,
        )
        for h in heads.values()
    ]

    async def group_rows(org: str, namespace: str, group: Group, **_: Any) -> Any:
        return rows, len(rows)

    async def by_keys(keys: Any, **_: Any) -> Any:
        return {k: heads[k[5]] for k in keys}

    async def no_window(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(clean_up.store, "group_rows", group_rows)
    monkeypatch.setattr(clean_up, "memory_rows_by_identity_keys", by_keys)
    monkeypatch.setattr(clean_up.past_time, "window_days", no_window)
    monkeypatch.setattr(
        clean_up, "request_scope", lambda: ReadFilters("own_user", user_id="-", session_id=None)
    )
    clean_up._kept.clear()

    out = await clean_up.handle_memory_clean_up(
        MemoryCleanUpInput(org="o", namespace="n", group="misleading")
    )
    assert [(r.memory_key, r.source_ref) for r in out.rows] == [("shared", "notes/shared.md")]
    assert [(g.group, g.total) for g in out.groups] == [("misleading", 1)]
    assert out.next_cursor is None
    clean_up._kept.clear()


@pytest.mark.asyncio
async def test_a_copied_memorys_row_names_its_class_and_its_source_ref_is_fenced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each row names the copied class of its memory's head: `imported` and `external` as
    stored, `imported` for a head that names no class, "" for one written in Loom. Over
    MCP the fence then wraps a copied row's `source_ref` exactly as written, a link kept as
    it is in `source_trace`, and leaves the others' as they are. Fails when a row names no
    class, so a copied memory's trace reaches a model unfenced, when a head that names no
    class is read as written in Loom, or when the fence rewrites a link the trace holds."""
    from server.memory.domain.prompt_fence import fence_untrusted

    classes = {"imported": "imported", "external": "external", "unnamed": "", "own": "asserted"}
    traces = {"imported": "[notes](https://example.com/notes/imported.md)"}
    heads = {
        key: memory_head(
            org="o",
            namespace="n",
            memory_key=key,
            memory_id=f"6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b1{i}",
            source_trace=traces.get(key, f"notes/{key}.md"),
            source_class=stored,
        )
        for i, (key, stored) in enumerate(classes.items())
    }
    rows = [
        ReportRow(
            memory_key=h.memory_key,
            memory_id=str(h.memory_id),
            agent=h.agent,
            user_id=h.user_id,
            session_id=h.session_id,
            sha=h.content_sha256,
            written_on="2026-01-01",
            misled=3,
        )
        for h in heads.values()
    ]

    async def group_rows(org: str, namespace: str, group: Group, **_: Any) -> Any:
        return rows, len(rows)

    async def by_keys(keys: Any, **_: Any) -> Any:
        return {k: heads[k[5]] for k in keys}

    async def no_window(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(clean_up.store, "group_rows", group_rows)
    monkeypatch.setattr(clean_up, "memory_rows_by_identity_keys", by_keys)
    monkeypatch.setattr(clean_up.past_time, "window_days", no_window)
    monkeypatch.setattr(clean_up, "request_scope", lambda: ReadFilters("namespace", None, None))
    clean_up._kept.clear()

    out = await clean_up.handle_memory_clean_up(
        MemoryCleanUpInput(org="o", namespace="n", group="misleading")
    )
    assert {r.memory_key: r.source_class for r in out.rows} == {
        "imported": "imported",
        "external": "external",
        "unnamed": "imported",
        "own": "",
    }
    fenced, count = fence_untrusted(out.model_dump(mode="json"), "0a1b2c3d")
    served = {r["memory_key"]: r["source_ref"] for r in fenced["rows"]}
    assert count == 3
    for key in ("imported", "external", "unnamed"):
        written = traces.get(key, f"notes/{key}.md")
        assert served[key] == f"<<data source_ref 0a1b2c3d>>\n{written}\n<</data 0a1b2c3d>>"
    assert served["own"] == "notes/own.md"
    clean_up._kept.clear()
