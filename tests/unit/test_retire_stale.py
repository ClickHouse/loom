"""The `retire_stale` policy and the request flag `exclude_stale`: memory.search (its first
page, tiers, later pages and the hits beside its results), memory.for_file and context.pack
leave out a memory whose linked code changed, and count it in `stale_dropped`."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.domain.index.repos import RegistryUnread
from server.core.errors import ValidationError
from server.memory.api.models_context import ContextPackInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import code_link_reads, context_pack, search_pages, stack
from server.memory.app import for_file as mff
from server.memory.app.search import assemble, guidance, output, past_time, pg_validation, tiers
from server.memory.app.search import taken_up as taken_up_reads
from server.memory.domain import code_change
from server.memory.domain.search_types import PageFilters
from server.observability import degradations
from server.settings import settings
from tests.unit import test_file_rules_shared as files
from tests.unit.test_memory_code_links import _hit, _link, _row, _search
from tests.unit.test_memory_code_links import served as served  # the fixture
from tests.unit.test_stack_stale_dropped import _Mirror
from tests.unit.test_stack_stale_dropped import _row as _stack_row

STALE = ("changed", "unresolved", "missing")


def _memory(served: Any, key: str, *states: str, **head: Any) -> None:
    """A served memory stored under `key`, with a link in each of `states`."""
    row = _row(head.pop("mid", key), memory_key=key, **head)
    served.heads.append(row)
    served.links[row["mid"]] = [_link(row["mid"], state) for state in states]


def _asks(served: Any, how: str, namespace: str = "agent-a") -> bool:
    """`exclude_stale` of a request that withholds stale memories by its own flag over a
    namespace that only flags them, or by the namespace's policy."""
    served.policy[namespace] = "flag" if how == "flag" else "retire_stale"
    return how == "flag"


by_flag_or_policy = pytest.mark.parametrize("how", ["flag", "policy"])


def test_one_stale_link_is_enough_under_retire_stale() -> None:
    def hidden(*states: str, complete: bool = True, held: bool = False) -> bool:
        return code_change.hidden(states, complete, "retire_stale", held)

    assert code_change.policy_of("retire_stale") == "retire_stale"
    assert all(hidden(state) and hidden("fresh", state, complete=False) for state in STALE)
    assert not any(hidden(state, held=True) for state in STALE)
    assert not hidden("fresh", "moved", "pending") and not hidden()
    # the other policies keep the rule they had
    assert not code_change.hidden(["changed"], True, "retire_removed", False)
    assert not code_change.hidden(["missing"], True, "flag", False)


# --- memory.search --------------------------------------------------------------------


@pytest.mark.asyncio
@by_flag_or_policy
async def test_a_search_leaves_out_each_stale_memory_and_keeps_the_held(served, how) -> None:
    for key in (*STALE, "fresh", "moved", "pending"):
        _memory(served, key, key)
    _memory(served, "partly", "fresh", "changed")
    _memory(served, "pinned", "changed", pinned=1)
    _memory(served, "locked", "missing", lock_mode="read_only")
    _memory(served, "verified", "changed", verified_by="human:ann", verified_sha256="s")
    hits = [_hit(h["memory_key"]) for h in served.heads]
    withheld = await code_link_reads.annotate_hits(_search(exclude_stale=_asks(served, how)), hits)
    kept = ["fresh", "moved", "pending", "pinned", "locked", "verified"]
    assert [h.memory_key for h in hits] == kept
    assert [h.memory_key for h in withheld or []] == [*STALE, "partly"]


@pytest.mark.asyncio
async def test_a_verified_memory_comes_back_until_its_code_changes_again(served) -> None:
    """`memory.verify` by an agent is no hold: it clears the marks made until then."""
    verified = datetime(2026, 5, 2, 12, 0)
    for key, day in (("cleared", 1), ("again", 3)):
        by = {"verified_by": "process:ci", "verified_sha256": "s", "verified_at": verified}
        _memory(served, key, "changed", **by)
        for link in served.links[key]:
            link |= {"changed_at": datetime(2026, 5, day), "checked_at": datetime(2026, 5, 4)}
    hits = [_hit("cleared"), _hit("again")]
    await code_link_reads.annotate_hits(_search(exclude_stale=True), hits)
    assert [(h.memory_key, h.code_state) for h in hits] == [("cleared", "fresh")]


@pytest.mark.asyncio
async def test_what_cannot_be_judged_is_served(served, monkeypatch) -> None:
    """A repository the caller may not read, links switched off and a failed read each
    leave the memory in the answer, and only the failed read is noted."""
    _memory(served, "m", "changed")
    asked = _search(exclude_stale=True)

    async def keeps() -> bool:
        annotated = [_hit("m")]
        await code_link_reads.annotate_hits(asked, annotated)
        beside = await code_link_reads.stale_hits(asked, [_hit("m")], exclude_stale=True)
        return len(annotated) == 1 and beside == [False]

    async def none_readable(org, nss):
        return set()

    async def down(org, idents):
        raise RuntimeError("link store down")

    def unread():
        raise RegistryUnread("the registry is not read yet")

    degradations.begin()
    assert not await keeps()
    with monkeypatch.context() as m:
        m.setattr(code_link_reads, "readable_namespaces", none_readable)
        assert await keeps()
    with monkeypatch.context() as m:
        m.setattr(settings, "memory_code_links_enabled", False)
        assert await keeps()
    assert degradations.current() == []
    with monkeypatch.context() as m:
        m.setattr(code_link_reads.code, "code_namespaces", unread)
        names = await code_link_reads.withholding_namespaces(
            "o", ["agent-a"], exclude_stale=True, op="context.pack"
        )
        assert names == frozenset()
    (note,) = degradations.current()
    assert note.startswith("context.pack: code_links_unread")
    monkeypatch.setattr(code_link_reads.store, "live_links", down)
    assert await keeps()
    assert any("code_links_unread" in note for note in degradations.current())


def _ctx(input: MemorySearchInput, hits: list[Any]) -> Any:
    return SimpleNamespace(
        input=input, all_hits=hits, actual_work={}, stale_dropped=0, stale_versions={}
    )


@pytest.fixture
def only_code_trims(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every trim of the search pool but the one on code state does nothing."""

    async def same(hits, *_):
        return hits

    async def nothing(*_, **__):
        return 0

    monkeypatch.setattr(assemble, "hide_pool_duplicates", nothing)
    monkeypatch.setattr(assemble, "drop_stated", nothing)
    monkeypatch.setattr(assemble, "annotate_pool_superseded", nothing)
    monkeypatch.setattr(assemble, "place_replaced", lambda *_: None)
    monkeypatch.setattr(assemble, "_enforce_hard_tag_filter", same)
    monkeypatch.setattr(assemble, "_enforce_agent_scope", lambda hits, *_: hits)


@pytest.mark.asyncio
@by_flag_or_policy
async def test_the_pool_counts_each_withheld_memory_once(served, only_code_trims, how) -> None:
    """The pool is trimmed before the window is cut, so the next candidates fill it. A
    memory the pool left out is not counted again by a later trim or a tier."""
    for key in ("old", "older"):
        _memory(served, key, "changed")
    for key in ("a", "b"):
        _memory(served, key, "fresh")
    asked = _search(exclude_stale=_asks(served, how))
    ctx = _ctx(asked, [_hit(k, version=3) for k in ("old", "a", "older", "b")])
    ctx.namespaces = ["agent-a"]
    await assemble._trim_pool(ctx, [])
    assert [h.memory_key for h in ctx.all_hits] == ["a", "b"]
    assert ctx.stale_dropped == 2 and "code_removed_dropped" not in ctx.actual_work
    ctx.all_hits = [_hit("old", version=3)]
    await assemble._trim_pool(ctx, [])
    assert ctx.all_hits == [] and ctx.stale_dropped == 2


@pytest.mark.asyncio
async def test_the_default_policy_keeps_its_own_count(served, only_code_trims) -> None:
    _memory(served, "gone", "missing")
    _memory(served, "edited", "changed")
    ctx = _ctx(_search(), [_hit("gone"), _hit("edited")])
    ctx.namespaces = ["agent-a"]
    await assemble._trim_pool(ctx, [])
    assert [h.memory_key for h in ctx.all_hits] == ["edited"]
    assert ctx.actual_work == {"code_removed_dropped": 1} and ctx.stale_dropped == 0


@pytest.mark.asyncio
async def test_a_tier_leaves_out_a_stale_memory(served, monkeypatch) -> None:
    _memory(served, "edited", "changed")
    _memory(served, "a", "fresh")

    async def rows(*_, **__):
        who = {"agent": "a", "user_id": "-", "session_id": "-", "version": 2, "value": "v"}
        return [SimpleNamespace(memory_key=k, namespace="agent-a", **who) for k in ("edited", "a")]

    monkeypatch.setattr("server.memory.store.list_by_namespace", rows)
    asked = _search(exclude_stale=True, recent_first=2)
    counted: dict[Any, int] = {}
    hits, stale = await tiers._prepend_recent([], asked, counted, work={})
    assert [h.memory_key for h in hits] == ["a"] and stale == 1
    _, again = await tiers._prepend_recent([], asked, counted, work={})
    assert again == 0


def _page(keys: list[str], **kw: Any) -> dict[str, Any]:
    content = search_pages.encode_page(
        query="q",
        top_k=2,
        candidates_total=len(keys),
        tail=[_hit(k, version=5, namespace="agent-a") for k in keys],
        namespaces_searched=["agent-a"],
        namespaces_skipped=[],
        **kw,
    )
    return dict(json.loads(content))


@pytest.fixture
def parked_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def heads(keys):
        return {key: {"version": 5, "status": "active"} for key in keys}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "judged_heads", heads)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["flag", "policy", "parked"])
async def test_a_later_page_leaves_out_what_changed_since_and_fills_its_place(
    served, parked_heads, how
) -> None:
    """The page holds the flag of the search that parked it, and a call may send it too."""
    for key in ("edited", "gone"):
        _memory(served, key, "changed")
    for key in ("a", "b", "c"):
        _memory(served, key, "fresh")
    served.policy["agent-a"] = "retire_stale" if how == "policy" else "flag"
    page = _page(["edited", "a", "gone", "b", "c"], exclude_stale=how == "parked")
    asked = _search(top_k=2, exclude_stale=how == "flag")
    hits, nxt, dropped = await output._parked_slice(asked, page, 0, {"agent-a"})
    assert [h.memory_key for h in hits] == ["a", "b"] and (nxt, dropped) == (4, 2)


@pytest.mark.asyncio
async def test_a_page_of_the_previous_build_reads_as_one_without_the_flag(
    served, parked_heads
) -> None:
    _memory(served, "edited", "changed")
    page = _page(["edited"])
    assert "exclude_stale" not in page and not PageFilters.from_payload(page).exclude_stale
    hits, _, dropped = await output._parked_slice(_search(top_k=2), page, 0, {"agent-a"})
    assert [h.memory_key for h in hits] == ["edited"] and dropped == 0
    assert PageFilters.from_payload(_page([], exclude_stale=True)).exclude_stale


@pytest.mark.asyncio
@by_flag_or_policy
async def test_the_hits_of_other_namespaces_are_judged_by_their_own_policy(
    served, monkeypatch, how
) -> None:
    """A taken-up hit or a private note runs no pool trim: it is judged beside its row."""
    _memory(served, "edited", "changed", namespace="team")
    _memory(served, "a", "fresh", namespace="team")
    _memory(served, "elsewhere", "changed", namespace="other")

    async def rows(input, hits, types=None, answer=None):
        return {i: {} for i in range(len(hits))}

    monkeypatch.setattr(taken_up_reads, "current_rows", rows)
    asked = _search(exclude_stale=_asks(served, how, "team"))
    hits = [_hit("edited", namespace="team"), _hit("a", namespace="team")]
    assert await taken_up_reads.fresh_rows(asked, hits) == ({1: {}}, 1)
    other = [_hit("elsewhere", namespace="other")]
    kept, withheld = await taken_up_reads.fresh_rows(asked, other)
    assert withheld == (how == "flag") and len(kept) == (how == "policy")


def test_a_search_at_another_time_refuses_the_flag() -> None:
    at = datetime.fromisoformat("2026-05-01T00:00:00+00:00")
    with pytest.raises(ValidationError, match="exclude_stale"):
        past_time.asked("memory.search", _search(known_as_of=at, exclude_stale=True))
    assert past_time.asked("memory.search", _search(known_as_of=at)) is not None


# --- memory.for_file ------------------------------------------------------------------

_WHO = {"agent": "claude-code", "version": 1, "content_sha256": "h"}


def _file_memory(served: Any, key: str, state: str, ns: str = "session", **row: Any) -> Any:
    """A row memory.for_file reads for the file, and the memory it is with its link."""
    _memory(served, key, state, mid=f"id-{key}", namespace=ns, agent="claude-code")
    return files._row(key, f"text of {key}", **(_WHO | row))


def _listing(monkeypatch: pytest.MonkeyPatch, ch: Any, lane: str) -> None:
    """The listing reads `ch`; on the Postgres lane every row is at its head."""

    async def heads(keys, *, requested):
        head = {"version": 1, "content_sha256": "h", "status": "active"}
        return {k: head | {"memory_id": f"id-{k[-1]}"} for k in keys}

    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(mff.pg, "enabled", lambda: lane == "postgres")
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["clickhouse", "postgres"])
@by_flag_or_policy
async def test_for_file_fills_the_places_of_the_stale_rows(served, monkeypatch, how, lane) -> None:
    """Three rows are asked for and the best three are stale, by links to another file:
    the read goes deeper, serves the next three and counts what it left out."""

    class Limited(files._NsCH):
        async def query_all(self, sql, params=None):
            return (await super().query_all(sql, params))[: (params or {})["lim"]]

    rows = [_file_memory(served, f"old{i}", s, confidence=0.9) for i, s in enumerate(STALE)]
    rows += [_file_memory(served, f"new{i}", "fresh", confidence=0.5) for i in range(4)]
    _listing(monkeypatch, Limited({"session": rows}), lane)
    asked = _asks(served, how, "session")
    out = await mff.handle_memory_for_file(files._request(top_k=3, exclude_stale=asked))
    assert [h.memory_key for h in out.hits] == ["new0", "new1", "new2"]
    assert out.stale_dropped == 3 and "text of old" not in out.rendered


@pytest.mark.asyncio
async def test_for_file_serves_them_without_the_flag_and_to_other_readers(
    served, monkeypatch
) -> None:
    """The default policy serves a flagged row, and the listing a code answer prints
    leaves none out, whatever the policy."""
    _listing(
        monkeypatch,
        files._NsCH({"session": [_file_memory(served, "old", "changed")]}),
        "clickhouse",
    )
    out = await mff.handle_memory_for_file(files._request(top_k=3))
    assert [h.memory_key for h in out.hits] == ["old"] and out.stale_dropped == 0
    served.policy["session"] = "retire_stale"
    listed, _ = await mff.listing_rows(files._request(top_k=3))
    assert [row["memory_key"] for row in listed] == ["old"]


@pytest.mark.asyncio
@by_flag_or_policy
async def test_for_file_judges_every_namespace_it_reads(served, monkeypatch, how) -> None:
    """The team, the caller's other namespaces and the taken-up ones, two rows of each
    namespace past the stale one."""
    by_ns = {
        ns: [
            _file_memory(served, f"{ns}-old", "changed", ns, actor=files._ME),
            _file_memory(served, f"{ns}-new", "fresh", ns, actor=files._ME),
        ]
        for ns in ("session", "team", "records", "taken")
    }
    for ns in by_ns:
        asked = _asks(served, how, ns)
    ch = files._TakenCH(by_ns)
    _listing(monkeypatch, ch, "clickhouse")
    monkeypatch.setattr("server.auth.authz.row_in_scope", files._allow({"team"}))
    files._fan_out(monkeypatch, "all_mine", ["records"])
    files._take_up(monkeypatch, ["taken"])
    out = await mff.handle_memory_for_file(
        files._request(extra_namespaces=["team"], include_taken_up=True, exclude_stale=asked)
    )
    assert sorted(h.memory_key for h in out.hits) == sorted(f"{ns}-new" for ns in by_ns)
    assert out.stale_dropped == 4


# --- context.pack ---------------------------------------------------------------------


@pytest.mark.asyncio
@by_flag_or_policy
async def test_a_packs_stack_leaves_out_a_stale_memory_and_memory_stack_does_not(
    served, monkeypatch, how
) -> None:
    for key, state in (("old", "changed"), ("new", "fresh"), ("pin", "changed")):
        _memory(served, key, state, mid=f"id-{key}", namespace="n", pinned=int(key == "pin"))

    async def guidance_of(org, rows):
        return [None] * len(rows), [None] * len(rows), [None] * len(rows), [None] * len(rows)

    monkeypatch.setattr(stack, "recall_guidance_with_events", guidance_of)
    mirror = _Mirror([_stack_row("pin", pinned=1)], [_stack_row("old"), _stack_row("new")])
    excluded = _asks(served, how, "n")

    async def filled(exclude_stale: bool | None) -> tuple[list[str], int]:
        asked = stack.MemoryStackInput(org="o", namespace="n", agent="a", recent_limit=1)
        asked._exclude_stale = exclude_stale
        fill = stack._StackFill(budget=1000)
        await stack._stack_pinned(mirror, asked, fill)
        await stack._stack_recent(mirror, asked, fill)
        return [e.memory_key for e in fill.entries], fill.stale_dropped

    assert await filled(excluded) == (["pin", "new"], 1)
    keys, dropped = await filled(None)
    assert "old" in keys and dropped == 0


@pytest.mark.asyncio
async def test_a_stack_counts_the_procedures_its_match_left_out(monkeypatch) -> None:
    from server.memory.api.models_procedure import ProcedureMatchOutput

    async def match(input):
        out = ProcedureMatchOutput(matches=[])
        out._stale_dropped = 2
        return out

    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", match)
    asked = stack.MemoryStackInput(org="o", namespace="n", agent="a", seed_query="count buckets")
    fill = stack._StackFill(budget=1000, stale_dropped=1)
    await stack._stack_procedures(asked, fill)
    assert fill.stale_dropped == 3


async def _startup(monkeypatch: pytest.MonkeyPatch, served: Any, **fields: Any) -> Any:
    """A startup pack with no query over the served heads, newest first, and the most rows
    its listing asked for."""
    rows = [
        SimpleNamespace(
            **h,
            confidence=1.0,
            valid_at=datetime(2026, 1, 1),
            created_at=datetime(2026, 1, 9),
            updated_at=datetime(2026, 2, 3),
        )
        for h in served.heads
    ]

    async def listing(ident, *, pinned_only=False, limit=0, **_):
        return [r for r in rows if r.pinned or not pinned_only][:limit]

    class NoClickHouse:
        def __getattr__(self, name):
            async def refuse(*a, **k):
                raise RuntimeError("no ClickHouse in a unit test")

            return refuse

    monkeypatch.setattr("server.memory.store.list_by_namespace", listing)
    monkeypatch.setattr("server.core.ch._ch", NoClickHouse())
    return await context_pack.handle_context_pack(
        ContextPackInput(
            org="o",
            namespace="agent-a",
            agent="a",
            mode="startup",
            only_sections=["memories"],
            **fields,
        )
    )


@pytest.mark.asyncio
@by_flag_or_policy
async def test_a_startup_pack_lists_past_the_stale_memories(served, monkeypatch, how) -> None:
    """The five newest are stale and two places are asked for: the listing of four would
    have shown none."""
    for i in range(5):
        _memory(served, f"old{i}", "changed")
    for key in ("a", "b", "c"):
        _memory(served, key, "fresh")
    out = await _startup(monkeypatch, served, top_k=2, exclude_stale=_asks(served, how))
    lines = out.sections["memories"].splitlines()
    assert [ln.split()[1] for ln in lines] == ["[memory:agent-a/a", "[memory:agent-a/b"]
    assert out.stale_dropped == 5


@pytest.mark.asyncio
async def test_a_pack_sends_the_flag_to_its_searches_and_sums_what_they_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: dict[str, Any] = {}

    async def search(input):
        sent["memories"] = input.exclude_stale
        return output.MemorySearchOutput(results=[], embedding_model="m", stale_dropped=2)

    async def match(input):
        from server.memory.api.models_procedure import ProcedureMatchOutput

        sent["procedures"] = input._exclude_stale
        out = ProcedureMatchOutput(matches=[])
        out._stale_dropped = 1
        return out

    async def checked_stack(input, plan):
        sent["stack"] = input._exclude_stale
        fill = stack._StackFill(budget=1000, stale_dropped=4)
        return stack.CheckedStack(fill, None, False)

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", search)
    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", match)
    monkeypatch.setattr(stack, "run_checked_stack", checked_stack)
    out = await context_pack.handle_context_pack(
        ContextPackInput(
            org="o",
            namespace="n",
            agent="a",
            query="how are the buckets counted",
            only_sections=["memories", "procedures", "memory_stack"],
            exclude_stale=True,
        )
    )
    assert sent == {"memories": True, "procedures": True, "stack": True}
    assert out.stale_dropped == 7


@pytest.mark.asyncio
@by_flag_or_policy
async def test_a_packs_private_notes_leave_out_a_stale_one_uncounted(
    served, monkeypatch, how
) -> None:
    for key, state in (("old", "changed"), ("new", "fresh")):
        _memory(served, key, state, namespace="home")
    rows = [SimpleNamespace(**h) for h in served.heads]

    async def held(org, namespace):
        return SimpleNamespace(home="home", team="agent-a")

    async def listing(ident, *, pinned_only=False, **_):
        return [] if pinned_only else rows

    async def listed(org, kept, namespace=""):
        return kept

    monkeypatch.setattr(context_pack.private_notes, "held", held)
    monkeypatch.setattr("server.memory.store.list_by_namespace", listing)
    monkeypatch.setattr(context_pack, "_listed_guidance", listed)
    asked = ContextPackInput(
        org="o",
        namespace="agent-a",
        agent="a",
        mode="startup",
        exclude_stale=_asks(served, how, "home"),
    )
    read = await context_pack._listed_private_notes(asked)
    assert read is not None and [r.memory_key for r in read[1]] == ["new"]


def test_a_version_counts_once_whichever_check_left_it_out() -> None:
    counted: dict[Any, int] = {}
    hits = [_hit("a", version=3), _hit("a", version=3), _hit("b", version=1)]
    assert pg_validation.count_dropped(hits, "agent-a", counted) == 2
    assert pg_validation.count_dropped([_hit("a", version=4)], "agent-a", counted) == 1
