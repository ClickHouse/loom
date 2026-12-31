"""memory.search page handles: the ranked tail, parked once."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app import search_pages as sp
from server.memory.app.search import guidance
from server.memory.domain.search_types import PageFilters
from server.memory.store.rows import IdentityKey
from tests.unit._memory_search_pkg import patch_handler_name
from tests.unit._search_pages_fakes import (
    BlobClient,
    PageStore,
    callers_namespaces,
    cut_answer,
    search_hit,
)


@pytest.fixture(autouse=True)
def _current_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def heads(keys: list[IdentityKey]) -> dict[IdentityKey, dict[str, Any]]:
        return {key: {"version": 7, "status": "active"} for key in keys}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "judged_heads", heads)


def _encode(top_k: int, candidates_total: int, tail: list[_MemorySearchHit], **lists: Any) -> str:
    lists = {"namespaces_searched": ["n"], "namespaces_skipped": [], **lists}
    return sp.encode_page(
        query="q", top_k=top_k, candidates_total=candidates_total, tail=tail, **lists
    )


def test_split_tail_counts_distinct_keys_and_ranks_the_remainder() -> None:
    pool = [
        search_hit("a", 0.9),
        search_hit("b", 0.8),
        search_hit("a", 0.7),
        search_hit("c", 0.6),
        search_hit("d", 0.95),
    ]
    final = [search_hit("d", 0.95), search_hit("a", 0.9)]
    total, tail = sp.split_tail(pool, final)
    assert total == 4  # a, b, c, d — the duplicate a is one memory
    assert [h.memory_key for h in tail] == ["b", "c"]  # best rank first, served keys gone


def test_split_tail_keeps_the_rows_one_key_holds_in_other_sessions() -> None:
    pool = [search_hit("a", 0.9, session="s1"), search_hit("a", 0.8, session="s2")]
    total, tail = sp.split_tail(pool, [search_hit("a", 0.9, session="s1")])
    assert total == 2 and [h.session_id for h in tail] == ["s2"]


def test_split_tail_counts_a_served_hit_the_pool_never_held() -> None:
    # A recency prepend or an anchor hit can reach the block from outside the pool.
    total, tail = sp.split_tail(
        [search_hit("a", 0.9)], [search_hit("a", 0.9), search_hit("z", 0.1)]
    )
    assert total == 2 and tail == []


def test_encode_page_and_handles_round_trip() -> None:
    content = _encode(2, 7, [search_hit("b", 0.8), search_hit("c", 0.6)])
    payload = json.loads(content)
    assert payload["v"] == sp.PAGE_VERSION and payload["candidates_total"] == 7
    assert [h["memory_key"] for h in payload["hits"]] == ["b", "c"]
    key = sp.page_blob_key(content)
    assert key.startswith("page/") and len(key) == len("page/") + 20
    assert sp.parse_handle(sp.make_handle(key, 4)) == (key, 4)
    assert sp.parse_handle("blob/abc") is None
    assert sp.parse_handle("page/@3") is None
    assert sp.parse_handle("page/abc@x") is None
    assert sp.parse_handle("") is None


@pytest.mark.parametrize("offset", ["\u00b2", "\u0663"])
def test_a_handle_whose_offset_is_not_ascii_digits_names_no_page(offset: str) -> None:
    """Fails when the offset is read with `str.isdigit` alone, which passes digits `int`
    refuses and digits `make_handle` never writes: the handle would raise out of the read,
    or name a page, where any other malformed handle names none."""
    assert sp.parse_handle(f"page/abc@{offset}") is None


@pytest.mark.asyncio
async def test_store_page_writes_a_namespace_scoped_json_blob_with_a_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.ch_writes import unawaited_insert_settings
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_batched_insert_wait_max_ms", 750)
    ch = BlobClient()
    content = _encode(2, 3, [search_hit("b", 0.8)])
    key = await sp.store_page(
        ch,
        org="o",
        namespace="n",
        agent="*",
        user_id="-",
        session_id="-",
        run_id="-",
        content=content,
        ttl_s=60,
    )
    table, rows = ch.inserts[0]
    row = rows[0]
    assert table == "loom.context_blobs" and row["blob_key"] == key
    assert (
        row["content_type"] == "application/json" and row["org"] == "o" and row["namespace"] == "n"
    )
    assert (row["expires_at"] - row["created_at"]).total_seconds() == 60
    # The next read may arrive before the buffer flushes.
    assert ch.settings == unawaited_insert_settings()
    assert ch.settings["async_insert"] == 1 and ch.settings["wait_for_async_insert"] == 0
    assert ch.settings["async_insert_busy_timeout_max_ms"] == 750
    # Content-addressed: the same tail parks under the same key.
    assert (
        await sp.store_page(
            ch,
            org="o",
            namespace="n",
            agent="*",
            user_id="-",
            session_id="-",
            run_id="-",
            content=content,
        )
        == key
    )


def test_a_page_is_kept_under_the_identity_its_call_names() -> None:
    """Fails when a parked page is kept under an identity other than the call's own, or
    with no '-' (an agent '*') for a field the call does not name, which the erasure of a
    namespace or a user would then miss."""
    from server.knowledge.api.models_conversations import ConversationSearchInput
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput

    turns = ConversationSearchInput(
        org="acme", namespace="team", query="q", agent="bot", user_id="u1", run_id="r1"
    )
    assert sp.page_owner(turns) == {
        "org": "acme",
        "namespace": "team",
        "agent": "bot",
        "user_id": "u1",
        "session_id": "-",
        "run_id": "r1",
    }
    docs = KnowledgeSearchInput(org="acme", namespace="team", query="q")
    owner = sp.page_owner(docs)
    assert (owner["agent"], owner["user_id"], owner["session_id"], owner["run_id"]) == (
        "*",
        "-",
        "-",
        "-",
    )


@pytest.mark.asyncio
async def test_a_page_is_kept_for_the_page_ttl_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page parked with no `ttl_s` is kept for `search_page_ttl_s`, read on the call."""
    from server.settings import settings

    monkeypatch.setattr(settings, "search_page_ttl_s", 90)
    ch = BlobClient()
    await sp.store_page(
        ch,
        org="o",
        namespace="n",
        agent="*",
        user_id="-",
        session_id="-",
        run_id="-",
        content=_encode(1, 2, [search_hit("b", 0.8)]),
    )
    row = ch.inserts[0][1][0]
    assert (row["expires_at"] - row["created_at"]).total_seconds() == 90
    assert row["summary"] == "memory.search ranked tail"


@pytest.mark.asyncio
@pytest.mark.parametrize("appears_after", [0.2, 1.2, None])
async def test_an_immediate_continuation_waits_briefly_for_its_insert(
    monkeypatch: pytest.MonkeyPatch, appears_after: float | None
) -> None:
    content = _encode(1, 2, [search_hit("b", 0.8)])
    key = sp.page_blob_key(content)
    ch = BlobClient()
    delays: list[float] = []

    async def flush(seconds: float) -> None:
        delays.append(seconds)
        if appears_after is not None and sum(delays) >= appears_after:
            ch.blob = content

    monkeypatch.setattr("asyncio.sleep", flush)
    handle = sp.make_handle(key, 0)
    page = await sp.read_parked(ch, "o", "n", handle)
    assert (page is not None) is (appears_after is not None)
    assert len(delays) >= 2 and 0 < sum(delays) <= 1.5
    assert len(ch.queries) == len(delays) + 1
    assert all(params == {"org": "o", "ns": "n", "key": key} for _, params in ch.queries)


@pytest.mark.asyncio
async def test_a_page_already_present_or_invalid_does_not_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unexpected(seconds: float) -> None:
        pytest.fail("only a missing row can still be in the insert buffer")

    monkeypatch.setattr("asyncio.sleep", unexpected)
    for content in (_encode(1, 2, [search_hit("b", 0.8)]), "bad", '{"v":99}'):
        key = sp.page_blob_key(content)
        ch = BlobClient(content)
        assert await sp.read_parked(ch, "o", "n", "invalid") is None
        await sp.read_parked(ch, "o", "n", sp.make_handle(key, 0))
        assert len(ch.queries) == 1


@pytest.mark.asyncio
async def test_load_page_reads_by_namespace_and_rejects_foreign_shapes() -> None:
    good = _encode(1, 2, [search_hit("b", 0.8)])
    ch = BlobClient(good)
    payload = await sp.load_page(
        ch, org="o", namespace="n", blob_key="page/x", version=sp.PAGE_VERSION, op="memory.search"
    )
    assert payload and payload["candidates_total"] == 2
    sql, params = ch.queries[0]
    assert "expires_at > now()" in sql and params == {"org": "o", "ns": "n", "key": "page/x"}
    assert (
        await sp.load_page(
            BlobClient(None),
            org="o",
            namespace="n",
            blob_key="page/x",
            version=sp.PAGE_VERSION,
            op="memory.search",
        )
        is None
    )
    assert (
        await sp.load_page(
            BlobClient("not json"),
            org="o",
            namespace="n",
            blob_key="page/x",
            version=sp.PAGE_VERSION,
            op="memory.search",
        )
        is None
    )
    assert (
        await sp.load_page(
            BlobClient(json.dumps({"v": 99})),
            org="o",
            namespace="n",
            blob_key="page/x",
            version=sp.PAGE_VERSION,
            op="memory.search",
        )
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [False, True])
@pytest.mark.parametrize(
    "lost",
    ["none", "gone", "wrong_operation", "other_reference", "old_scope", "wrong_position", "later"],
)
async def test_a_history_reference_requires_the_original_ranking(
    monkeypatch: pytest.MonkeyPatch, lost: str, reply: bool
) -> None:
    ch = PageStore()
    monkeypatch.setattr(sp, "_PAGE_RETRY_DELAYS", ())
    root = json.loads(_encode(1, 2, [search_hit("old", 0.1)], first_page=[search_hit("now", 0.9)]))
    if reply:
        root = {
            "v": sp.PAGE_VERSION_REFS,
            "op": "search.query",
            "history": [],
            "refs": [{"section": "memory"}, {"section": "memory"}],
        }
    else:
        root["answer_positions"] = [0]
    if lost == "wrong_operation":
        root["op"] = "memory.ask"
    elif lost == "other_reference":
        root["history_base"] = sp.page_blob_key("another page")
    elif lost == "old_scope":
        del root["history" if reply else "first_page_scope"]
    base = sp.page_blob_key(json.dumps(root))
    if lost != "gone":
        ch.by_key[base] = json.dumps(root)
    ref = json.dumps(
        {
            "v": root["v"],
            **({"op": "search.query"} if reply else {}),
            "history_base": base,
            "history_omitted": [False] if lost == "wrong_position" else [int(lost == "later")],
        }
    )
    key = sp.page_blob_key(ref)
    ch.by_key[key] = ref
    found = await sp.read_page(
        ch, "o", "n", sp.make_handle(key, int(reply)), version=None, op="search.query"
    )
    if lost == "none":
        assert found and found[2]["history_omitted"] == [0]
        field = "refs" if reply else "hits"
        assert found[2][field] == root[field]
        assert [p for _, p in ch.queries] == [
            {"org": "o", "ns": "n", "key": ref_key} for ref_key in (key, base)
        ]
    else:
        assert found is None


def test_only_an_earlier_answer_or_link_keeps_its_revision_without_its_text() -> None:
    first = cut_answer("other", "current", "middle", "old").results
    first[1].content_excerpt = "A private explanation."
    first[1]._guidance_content_sha256 = "a" * 64
    first[2].superseded_by = "current"
    first[3].superseded_by = "middle"
    raw = _encode(3, 4, first[3:], first_page=first[:3], extra={"answer_positions": [1]})
    other, current, middle = json.loads(raw)["first_page_scope"]
    assert "row_version" not in other
    assert current["row_version"] == middle["row_version"] == 7
    assert current["guidance_content_sha256"] == "a" * 64
    assert middle["superseded_by"] == "current"
    assert "A private explanation." not in raw
    assert all("content_excerpt" not in row for row in (other, current, middle))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["shown", "skipped", "future", "unlinked", "strong", "invalid"])
@pytest.mark.parametrize("reply", [True, False])
async def test_only_a_shown_weak_link_can_become_an_answer(case: str, reply: bool) -> None:
    ch = PageStore()
    rows = cut_answer("latest", "middle", "old").results
    if case != "unlinked":
        rows[1].superseded_by = "latest"
    rows[1].below_threshold = case != "strong"
    rows[2].superseded_by = "middle"
    raw = _encode(1, 3, rows[1:], first_page=rows[:1], extra={"answer_positions": [0]})
    offset = 0 if case == "future" else 1
    if reply:
        raw = json.dumps(
            {
                "v": sp.PAGE_VERSION_REFS,
                "op": "search.query",
                "history": [],
                "refs": [{"section": "memory", "row": sp.parked_row(h)} for h in rows],
            }
        )
        offset += 1
    base = sp.page_blob_key(raw)
    ch.by_key[base] = raw
    ref = json.dumps(
        {
            "v": sp.PAGE_VERSION_REFS if reply else sp.PAGE_VERSION,
            **({"op": "search.query"} if reply else {}),
            "history_base": base,
            "history_omitted": [1] if case == "skipped" else [],
            "history_warned": [True] if case == "invalid" else [1],
        }
    )
    key = sp.page_blob_key(ref)
    ch.by_key[key] = ref
    found = await sp.read_page(
        ch, "o", "n", sp.make_handle(key, offset), version=None, op="search.query"
    )
    if case == "shown":
        assert found
        assert found[2]["history_warned"] == [1]
        if not reply:
            assert found[2]["answer_positions"] == [0, 1]
            assert found[2]["hits"][0]["kept_warning"] is True
        assert ch.by_key[base] == raw
    else:
        assert found is None


@pytest.mark.asyncio
async def test_two_skipped_answers_still_refer_directly_to_the_original_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_search import MemorySearchInput

    ch = PageStore()
    monkeypatch.setattr(sp, "get_client", lambda: ch)
    request = MemorySearchInput(org="o", namespace="n", agent="*", query="current")
    out = cut_answer("latest", "middle", "old")
    original = _encode(
        1, 3, out.results[1:], first_page=out.results[:1], extra={"answer_positions": [0]}
    )
    base = sp.page_blob_key(original)
    ch.by_key[base] = original
    out._history_base = base
    key = base
    for position in (0, 1):
        args = {"page": sp.make_handle(key, position)}
        section = {"cut": {"next": {"arguments": args}}}
        out._page_positions = {position: out.results[position]}
        await sp.keep_visible_history(request, "n", out, section, [])
        found = await sp.read_parked(ch, "o", "n", args["page"])
        assert found
        key, offset, payload = found
        assert offset == position
        assert json.loads(ch.by_key[key]) == {
            "v": sp.PAGE_VERSION,
            "history_base": base,
            "history_omitted": list(range(position + 1)),
        }
        out._history_base = payload["history_base"]
        out._history_omitted = frozenset(payload["history_omitted"])
    assert len(ch.queries) == 4


@pytest.mark.asyncio
async def test_previous_build_cannot_load_a_parked_governed_definition(monkeypatch) -> None:
    hit = search_hit("definition/mrr", 0.9).model_copy(update={"governed": True})
    content = _encode(1, 2, [hit])
    current = await sp.load_page(
        BlobClient(content),
        org="o",
        namespace="n",
        blob_key="page/x",
        version=sp.PAGE_VERSION,
        op="memory.search",
    )
    assert current and current["hits"][0]["governed"] is True

    # The previous reader has the same loader and accepts only its format version.
    monkeypatch.setattr(sp, "PAGE_VERSION", 1)
    assert (
        await sp.load_page(
            BlobClient(content),
            org="o",
            namespace="n",
            blob_key="page/x",
            version=sp.PAGE_VERSION,
            op="memory.search",
        )
        is None
    )


@pytest.mark.asyncio
async def test_previous_page_format_expires_through_the_search_handler(monkeypatch) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    legacy = json.loads(_encode(1, 2, [search_hit("b", 0.8, ns="n")]))
    legacy["v"] = 1
    legacy["hits"][0].pop("governed", None)
    content = json.dumps(legacy)
    callers_namespaces(monkeypatch, ["n"])
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    result = await h.handle_memory_search(
        MemorySearchInput(
            org="o",
            namespace="n",
            agent="*",
            query="q",
            top_k=1,
            page=sp.make_handle(sp.page_blob_key(content), 0),
        )
    )
    assert result.results == [] and result.abstain and result.abstain_code == "page_expired"


@pytest.mark.asyncio
async def test_serve_parked_page_slices_and_hands_back_the_next_handle(monkeypatch) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    tail = [
        search_hit("b", 0.8, ns="n"),
        search_hit("c", 0.6, ns="n"),
        search_hit("d", 0.5, ns="n"),
    ]
    callers_namespaces(monkeypatch, ["work", "home"])
    content = _encode(2, 5, tail, namespaces_searched=["n", "work"], namespaces_skipped=["home"])
    key = sp.page_blob_key(content)
    ch = BlobClient(content)
    patch_handler_name(monkeypatch, "get_client", lambda: ch)

    inp = MemorySearchInput(
        org="o", namespace="n", agent="*", query="q", top_k=2, page=sp.make_handle(key, 0)
    )
    out = await h.handle_memory_search(inp)
    assert [r.memory_key for r in out.results] == ["b", "c"]
    assert out.candidates_total == 5 and out.page_offset == 0
    assert out.next_page == sp.make_handle(key, 2) and out.abstain is False
    # Every page says what the first call read and what the cap left out.
    assert out.namespaces_searched == ["n", "work"] and out.namespaces_skipped == ["home"]
    # The blob reader does no new retrieval. Guidance reads the exact authorized heads.
    assert len(ch.queries) == 1 and ch.inserts == []

    out2 = await h.handle_memory_search(inp.model_copy(update={"page": out.next_page}))
    assert (
        [r.memory_key for r in out2.results] == ["d"]
        and out2.next_page == ""
        and out2.page_offset == 2
    )
    assert out2.namespaces_skipped == ["home"]

    # Unknown / expired handle: an empty, clearly labelled page — not a 500.
    gone = await h.handle_memory_search(
        inp.model_copy(update={"page": "page/deadbeefdeadbeefdead@0"})
    )
    ch.blob = None
    gone = await h.handle_memory_search(
        inp.model_copy(update={"page": "page/deadbeefdeadbeefdead@0"})
    )
    assert gone.results == [] and gone.abstain and gone.abstain_code == "page_expired"
    bad = await h.handle_memory_search(inp.model_copy(update={"page": "nonsense"}))
    assert bad.abstain_code == "page_expired"


@pytest.mark.asyncio
async def test_a_page_shapes_its_rows_by_the_tags_parked_with_them(monkeypatch) -> None:
    """A parked row keeps the tags its leg read: the page that serves it applies `bodies`
    and `short_summaries` as the first page did, and serves its rows in their parked rank
    order, `kinds_first` or not."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    summary, lesson, plain = (
        search_hit("pr/1", 0.8, ns="n"),
        search_hit("fp", 0.6, ns="n"),
        search_hit("x", 0.5, ns="n"),
    )
    summary.content_excerpt = "PR#1: " + "changes " * 100
    summary._row_tags, lesson._row_tags = ("kind:summary",), ("kind:false_positive",)
    plain.content_excerpt, plain._row_tags = "words " * 100, ()
    content = _encode(3, 3, [summary, lesson, plain])
    assert sp.unparked(json.loads(content)["hits"][0])._row_tags == ("kind:summary",)
    ch = BlobClient(content)
    patch_handler_name(monkeypatch, "get_client", lambda: ch)
    handle = sp.make_handle(sp.page_blob_key(content), 0)
    base = {"org": "o", "namespace": "n", "agent": "*", "query": "q", "top_k": 3, "page": handle}

    out = await h.handle_memory_search(
        MemorySearchInput(
            **base, bodies="full", short_summaries=True, kinds_first=["false_positive"]
        )
    )
    assert [r.memory_key for r in out.results] == ["pr/1", "fp", "x"]
    assert out.results[0].body_truncated is True and len(out.results[0].content_excerpt) <= 200
    assert out.results[2].content_excerpt == plain.content_excerpt  # `full` keeps it whole
    excerpt = await h.handle_memory_search(MemorySearchInput(**base, bodies="excerpt"))
    assert [len(r.content_excerpt) <= 200 for r in excerpt.results] == [True, True, True]


def test_the_previous_build_reads_a_row_parked_with_its_tags() -> None:
    """The previous build pops the extras it knows and validates the rest, `row_tags`
    among them: the hit model ignores a field it does not declare."""
    hit = search_hit("pr/1", 0.8, ns="n")
    hit._row_tags = ("kind:summary",)
    row = json.loads(_encode(1, 1, [hit]))["hits"][0]
    assert row["row_tags"] == ["kind:summary"]
    for known in ("row_identity", "row_chunk", "row_version", "chunk_typed"):
        row.pop(known, None)
    assert _MemorySearchHit.model_validate(row).memory_key == "pr/1"


async def _serve_page(monkeypatch: pytest.MonkeyPatch, content: str, **fields: Any) -> Any:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    handle = sp.make_handle(sp.page_blob_key(content), 0)
    base = {"org": "o", "namespace": "n", "agent": "*", "query": "q", "page": handle}
    return await h.handle_memory_search(MemorySearchInput(**base, **fields))


@pytest.mark.asyncio
async def test_a_row_parked_without_its_tags_keeps_its_stored_excerpt(monkeypatch) -> None:
    """The previous build parks no tags: a constraint it parked cannot be told from any
    other row, so `excerpt` leaves the stored excerpt as it is. A chunk or a digest, which
    no leg stamps tags on, is clipped as on the first page, and `none` blanks every row."""
    constraint, plain = search_hit("c", 0.8, ns="n"), search_hit("x", 0.5, ns="n")
    chunk, digest = search_hit("chunk:s1:0", 0.4, ns="n"), search_hit("digest/1", 0.3, ns="n")
    chunk.source, digest.source = "chunk", "summary"
    rows = [constraint, plain, chunk, digest]
    for row in rows:
        row.content_excerpt = "never " * 100
    constraint._row_tags, plain._row_tags = ("constraint",), ()
    page = json.loads(_encode(4, 4, rows))
    page["hits"][0].pop("row_tags")
    content = json.dumps(page)
    out = await _serve_page(monkeypatch, content, top_k=4, bodies="excerpt")
    kept = [r.content_excerpt == "never " * 100 for r in out.results]
    assert kept == [True, False, False, False]
    blank = await _serve_page(monkeypatch, content, top_k=4, bodies="none")
    assert [r.content_excerpt for r in blank.results] == ["", "", "", ""]


@pytest.mark.parametrize("chars", [None, 40])
@pytest.mark.asyncio
async def test_a_decision_or_constraint_parked_with_its_tags_is_served_whole(
    monkeypatch, chars
) -> None:
    """Under `excerpt` a page serves a decision and a constraint parked with their tags as
    stored, as the first page does, and clips a plain row parked with its tags."""
    decision, constraint = search_hit("d", 0.8, ns="n"), search_hit("c", 0.7, ns="n")
    plain = search_hit("x", 0.5, ns="n")
    rows = [decision, constraint, plain]
    for row in rows:
        row.content_excerpt = "never " * 100
    decision._row_tags, constraint._row_tags, plain._row_tags = ("decision",), ("constraint",), ()
    out = await _serve_page(
        monkeypatch, _encode(3, 3, rows), top_k=3, bodies="excerpt", snippet_chars=chars
    )
    assert [r.memory_key for r in out.results] == ["d", "c", "x"]
    assert [r.content_excerpt == "never " * 100 for r in out.results] == [True, True, False]


@pytest.mark.asyncio
async def test_a_parked_page_drops_hits_the_caller_can_no_longer_read(monkeypatch) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    tail = [
        search_hit("b", 0.8, ns="n"),
        search_hit("c", 0.7, ns="team"),
        search_hit("d", 0.6, ns="home"),
    ]
    content = _encode(
        3,
        6,
        tail,
        first_page=[
            search_hit("first", 1, ns="n"),
            search_hit("revoked", 1, ns="team"),
            search_hit("home", 1, ns="home"),
        ],
        namespaces_searched=["n", "team", "home"],
        namespaces_skipped=["team", "far"],
    )
    key = sp.page_blob_key(content)
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    reads = callers_namespaces(monkeypatch, ["n", "home"])
    page = MemorySearchInput(
        org="o", namespace="n", agent="*", query="q", top_k=3, page=sp.make_handle(key, 0)
    )
    out = await h.handle_memory_search(page)
    assert [(r.memory_key, r.namespace) for r in out.results] == [("b", "n"), ("d", "home")]
    assert out.candidates_total == 4
    assert out.namespaces_searched == ["n", "home"]
    assert out.namespaces_skipped == [], "neither a lost namespace nor one never readable"
    assert reads == ["o"], "one read of the caller's namespaces per page, however many"


@pytest.mark.asyncio
async def test_a_page_reads_on_past_withheld_hits(monkeypatch) -> None:
    """A page whose rows all came from a namespace the caller lost is not the
    end of the list: the page slices on until it has readable hits."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    tail = [
        search_hit("a", 0.9, ns="team"),
        search_hit("b", 0.8, ns="team"),
        search_hit("c", 0.7, ns="n"),
    ]
    tail += [search_hit("d", 0.6, ns="n")]
    content = _encode(2, 4, tail)
    key = sp.page_blob_key(content)
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    callers_namespaces(monkeypatch, ["n"])
    page = MemorySearchInput(
        org="o", namespace="n", agent="*", query="q", top_k=1, page=sp.make_handle(key, 0)
    )
    out = await h.handle_memory_search(page)
    assert [r.memory_key for r in out.results] == ["c"] and not out.abstain
    assert out.next_page == sp.make_handle(key, 3)
    last = await h.handle_memory_search(page.model_copy(update={"page": out.next_page}))
    assert [r.memory_key for r in last.results] == ["d"] and last.next_page == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(("held", "served", "total"), [((), ["c"], 2), ((7,), ["b", "c"], 5)])
async def test_a_row_the_readers_label_leaves_out_is_withheld_not_stale(
    monkeypatch, held, served, total
) -> None:
    """A parked page is served to whoever sends its handle: a row of a derived shadow whose
    label set its reader does not hold, on the first page or in the tail, is left out of
    `candidates_total` as a row of a namespace it lost is, and the page reads on past it
    without counting it in `stale_dropped`."""
    from server.core import label_scope
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    def labelled(key: str, rank: float) -> _MemorySearchHit:
        hit = search_hit(key, rank, ns="n")
        hit._row_namespace = "n~derived"
        return hit

    async def heads(keys: list[IdentityKey]) -> dict[IdentityKey, dict[str, Any]]:
        label = {"label_set_id": 7}
        return {k: {"version": 7, "status": "active", **label} for k in keys}

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(sorted(targets)), shadows={"n~derived": held})

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "judged_heads", heads)
    monkeypatch.setattr(label_scope, "scope", scope)
    tail = [labelled("b", 0.8), search_hit("c", 0.7, ns="n"), labelled("d", 0.6)]
    first = [labelled("first", 1), search_hit("plain", 1, ns="n")]
    content = _encode(2, 5, tail, first_page=first)
    key = sp.page_blob_key(content)
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    callers_namespaces(monkeypatch, ["n"])
    page = MemorySearchInput(
        org="o", namespace="n", agent="*", query="q", top_k=2, page=sp.make_handle(key, 0)
    )
    out = await h.handle_memory_search(page)
    assert [r.memory_key for r in out.results] == served
    assert (out.candidates_total, out.stale_dropped) == (total, 0)


@pytest.mark.asyncio
async def test_the_label_test_reads_the_stored_rows_and_builds_only_the_served_hits(
    monkeypatch,
) -> None:
    """A page tests every row it stores against its reader's label condition, so it reads
    the label columns off the stored rows (`search_pages.label_row`) and builds a hit only
    for the rows its window reads: one here, of a tail of five and a first page of one."""
    from server.core import label_scope
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    def labelled(key: str, rank: float) -> _MemorySearchHit:
        hit = search_hit(key, rank, ns="n")
        hit._row_namespace = "n~derived"
        hit._row_label = (7, (), ())
        hit.source = "observation"
        return hit

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(sorted(targets)), shadows={"n~derived": ()})

    built: list[str] = []
    real = sp.unparked

    def counted(row: dict[str, Any]) -> _MemorySearchHit | None:
        built.append(str(row["memory_key"]))
        return real(row)

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(sp, "unparked", counted)
    tail = [search_hit("c", 0.7, ns="n"), labelled("d", 0.6), labelled("e", 0.5)]
    tail += [search_hit("f", 0.4, ns="n"), search_hit("g", 0.3, ns="n")]
    content = _encode(1, 6, tail, first_page=[labelled("first", 1)])
    key = sp.page_blob_key(content)
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    callers_namespaces(monkeypatch, ["n"])
    page = MemorySearchInput(
        org="o", namespace="n", agent="*", query="q", top_k=1, page=sp.make_handle(key, 0)
    )
    out = await h.handle_memory_search(page)
    assert [r.memory_key for r in out.results] == ["c"]
    assert out.candidates_total == 3  # the three labelled rows are withheld
    assert built == ["c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["observation", "record"])
async def test_a_parked_row_with_no_receipt_item_goes_to_the_runs_record(
    monkeypatch, source
) -> None:
    """A parked page runs no leg, and its receipt names no row of an observation or a
    record hit: the page notes the label set of such a row of a derived shadow it serves,
    beside a target fact the receipt names, so the run's next write takes the label."""
    from server.core import label_scope, request_work
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    quoted = search_hit("quoted", 0.8, ns="n")
    quoted.source = source
    quoted._row_namespace = "n~derived"
    quoted._row_label = (7, ("finance#0:default_label",), ())

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=tuple(sorted(targets)), shadows={"n~derived": (7,)})

    monkeypatch.setattr(label_scope, "scope", scope)
    content = _encode(2, 3, [search_hit("fact", 0.9, ns="n"), quoted])
    key = sp.page_blob_key(content)
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    callers_namespaces(monkeypatch, ["n"])
    page = MemorySearchInput(
        org="o", namespace="n", agent="*", query="q", top_k=2, page=sp.make_handle(key, 0)
    )
    with request_work.collect_served() as served:
        out = await h.handle_memory_search(page)
    assert [(r.memory_key, r.source) for r in out.results] == [
        ("fact", "fact"),
        ("quoted", source),
    ]
    assert served.label_sets == {("n~derived", 7)}
    assert served.removals == {"finance#0"}


@pytest.mark.asyncio
async def test_a_page_of_the_addressed_namespace_alone_reads_no_fan_out(monkeypatch) -> None:
    """A `this` search's page names only the namespace the transport just
    authorized: serving it reads no grants, so a failing lookup cannot fail it."""
    import server.auth.fanout as fanout
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    content = _encode(1, 2, [search_hit("b", 0.8, ns="n"), search_hit("c", 0.7, ns="n")])
    key = sp.page_blob_key(content)
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))

    async def _down(org: str, *_: object) -> fanout.Fanout:
        raise AssertionError("no fan-out read for an addressed-only page")

    monkeypatch.setattr(fanout, "resolve_fanout", _down)
    page = MemorySearchInput(
        org="o", namespace="n", agent="*", query="q", top_k=2, page=sp.make_handle(key, 0)
    )
    out = await h.handle_memory_search(page)
    assert [r.memory_key for r in out.results] == ["b", "c"]


@pytest.mark.asyncio
async def test_a_page_whose_fan_out_cannot_be_read_serves_the_addressed_namespace(
    monkeypatch,
) -> None:
    """Fails closed: this page serves the addressed namespace's hits only, and
    later pages carry on past the withheld ones."""
    import server.auth.fanout as fanout
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    content = _encode(1, 2, [search_hit("b", 0.8, ns="n"), search_hit("c", 0.7, ns="team")])
    key = sp.page_blob_key(content)
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))

    async def _down(org: str, *_: object) -> fanout.Fanout:
        raise RuntimeError("grants unreadable")

    monkeypatch.setattr(fanout, "resolve_fanout", _down)
    page = MemorySearchInput(
        org="o", namespace="n", agent="*", query="q", top_k=2, page=sp.make_handle(key, 0)
    )
    out = await h.handle_memory_search(page)
    assert [r.memory_key for r in out.results] == ["b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_user", ["user", "other", None])
async def test_narrowed_continuation_keeps_chunks_only_under_the_original_scope(
    monkeypatch, stored_user
):
    from server.identity.domain.read_scope import READ_SCOPE_KEY, ReadFilters
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h
    from server.memory.app.search import output

    chunk = search_hit("chunk", 0.9, ns="n")
    chunk.source = "chunk"
    chunk._row_identity = None
    fact = search_hit("fact", 0.8, ns="n")
    unbound_fact = search_hit("unbound", 0.7, ns="n")
    unbound_fact._row_identity = None
    scope = ReadFilters("own_user", "user", None)
    monkeypatch.setattr(output, "request_scope", lambda: scope)
    monkeypatch.setattr(guidance, "request_scope", lambda: scope)
    if stored_user is not None:
        monkeypatch.setattr(sp, "request_scope", lambda: ReadFilters("own_user", stored_user, None))
    payload = json.loads(_encode(3, 3, [chunk, fact, unbound_fact]))
    if stored_user is None:
        payload.pop(READ_SCOPE_KEY)
    content = json.dumps(payload)
    callers_namespaces(monkeypatch, ["n"])
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    result = await h.handle_memory_search(
        MemorySearchInput(
            org="o",
            namespace="n",
            query="q",
            top_k=3,
            page=sp.make_handle(sp.page_blob_key(content), 0),
        )
    )

    expected = ["chunk", "fact"] if stored_user == "user" else ["fact"]
    assert [hit.memory_key for hit in result.results] == expected
    assert result.candidates_total == len(expected)


async def test_a_page_of_a_degraded_search_names_the_rankings_notes(monkeypatch) -> None:
    """The parked tail is what the first call's fallbacks left: each page, served in its own
    request, names them; a search that noted nothing parks no key."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h
    from server.observability import degradations

    assert "degraded" not in json.loads(_encode(1, 2, [search_hit("b", 0.8, ns="n")]))
    note = "memory.search: lexical_leg_dropped (DatabaseError)"
    content = _encode(1, 2, [search_hit("b", 0.8, ns="n")], degraded=[note])
    callers_namespaces(monkeypatch, ["n"])
    patch_handler_name(monkeypatch, "get_client", lambda: BlobClient(content))
    degradations.begin()  # another request
    out = await h.handle_memory_search(
        MemorySearchInput(
            org="o",
            namespace="n",
            agent="*",
            query="q",
            top_k=1,
            page=sp.make_handle(sp.page_blob_key(content), 0),
        )
    )
    assert [r.memory_key for r in out.results] == ["b"]
    assert out.degraded == [note]


def test_a_page_without_the_filter_has_no_reviewed_only_key() -> None:
    """A page of a search that did not filter stays byte-equal: the key is written only
    under `reviewed_only`, where every later page reads it."""
    tail = [search_hit("b", 0.8, ns="n")]
    plain = json.loads(_encode(1, 2, tail))
    assert "reviewed_only" not in plain and plain["v"] == sp.PAGE_VERSION
    filtered = json.loads(_encode(1, 2, tail, reviewed_only=True))
    assert filtered["reviewed_only"] is True and filtered["v"] == sp.PAGE_VERSION
    # The stamp of the check is not parked: a later page checks each row again.
    tail[0]._reviewed = True
    assert "_reviewed" not in json.dumps(json.loads(_encode(1, 2, tail, reviewed_only=True)))
    assert sp.unparked(filtered["hits"][0])._reviewed is False


def test_stage_not_parked() -> None:
    hit = search_hit("k", 0.9)
    hit.said_by, hit.stage = "assistant", "undecided"
    parked = sp.parked_row(hit)
    assert "said_by" not in parked and "stage" not in parked
    # a page reads them again from the tags and heads, as the first page did
    back = sp.unparked(parked)
    assert back is not None and (back.said_by, back.stage) == ("", "")


# ------------------------------------------------------------------ the reply budget's parker


async def _park(monkeypatch, out: Any, kept: int, **fields: Any) -> tuple[Any, PageStore]:
    from server.memory.api.models_search import MemorySearchInput
    from server.transport.reply_budget import PARKERS

    store = PageStore()
    monkeypatch.setattr(sp, "get_client", lambda: store)
    patch_handler_name(monkeypatch, "get_client", lambda: store)
    call = {"org": "o", "namespace": "n", "agent": "*", "query": "q", **fields}
    park = PARKERS["memory.search"](out, None, MemorySearchInput(**call))
    dropped = [hit.model_dump() for hit in out.results[kept:]]
    return await park(dropped, kept), store


@pytest.mark.asyncio
async def test_a_budget_cut_parks_the_dropped_hits_with_what_a_page_checks(monkeypatch) -> None:
    out = cut_answer("a", "b", "c", "d")
    call, store = await _park(monkeypatch, out, 1, top_k=4, reply_chars=900)
    assert call.op == "memory.search" and call.arguments["page"].endswith("@0")
    assert {k: call.arguments[k] for k in ("query", "top_k", "reply_chars")} == {
        "query": "q",
        "top_k": 4,
        "reply_chars": 900,
    }
    page = json.loads(store.inserts[0][1][0]["content"])
    assert page["v"] == sp.PAGE_VERSION and page["top_k"] == 4
    assert [hit["memory_key"] for hit in page["hits"]] == ["b", "c", "d"]
    assert {(tuple(hit["row_identity"]), hit["row_version"]) for hit in page["hits"]} == {
        (("writer", "user", "-"), 7)
    }
    assert page["first_page_scope"] == [
        {
            "namespace": "n",
            "row_identity": ["writer", "user", "-"],
            "source": out.results[0].source,
            "memory_key": "a",
        }
    ]
    assert "reviewed_only" not in page and page["tag_filter"] is None
    assert page["reply_cut"] is True


@pytest.mark.asyncio
async def test_a_parked_next_sends_a_null_the_call_sent(monkeypatch) -> None:
    """The parker's `next` repeats the call as `read_envelope.offset_next` does: what the
    call set, a null included, and no field it left unset."""
    call, _ = await _park(monkeypatch, cut_answer("a", "b"), 1, top_k=2, memory_type=None)
    assert "memory_type" in call.arguments and call.arguments["memory_type"] is None
    assert "explain" not in call.arguments


@pytest.mark.asyncio
async def test_the_parked_hits_are_served_through_the_cut_next(monkeypatch) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    callers_namespaces(monkeypatch, ["n"])
    call, store = await _park(monkeypatch, cut_answer("a", "b", "c", "d"), 2, top_k=4)
    out = await h.handle_memory_search(MemorySearchInput(**call.arguments))
    assert [hit.memory_key for hit in out.results] == ["c", "d"]
    assert out.next_page == "" and out._page_filters == PageFilters(False, None, None, None, ())
    assert out._reply_cut is True, "the first call recorded these hits as served"
    assert len(store.inserts) == 1, "a page runs no search and parks nothing of its own"


@pytest.mark.asyncio
async def test_a_parked_hit_the_caller_can_no_longer_read_is_withheld(monkeypatch) -> None:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    out = cut_answer("a", "b", "c")
    out.results[2].namespace = "team"
    call, _ = await _park(monkeypatch, out, 1, top_k=3)
    callers_namespaces(monkeypatch, ["n"])
    page = await h.handle_memory_search(MemorySearchInput(**call.arguments))
    assert [hit.memory_key for hit in page.results] == ["b"]
    assert page.candidates_total == 2


@pytest.mark.asyncio
async def test_a_parked_hit_rewritten_since_the_cut_is_dropped_as_stale(monkeypatch) -> None:
    """A page serves each parked hit at the version the cut parked: a row written again
    since is left out and counted in `stale_dropped`, and the page reads on past it."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h

    call, _ = await _park(monkeypatch, cut_answer("a", "b", "c", "d"), 1, top_k=4)

    async def heads(keys: list[IdentityKey]) -> dict[IdentityKey, dict[str, Any]]:
        return {key: {"version": 8 if key[5] == "c" else 7, "status": "active"} for key in keys}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "judged_heads", heads)
    callers_namespaces(monkeypatch, ["n"])
    page = await h.handle_memory_search(MemorySearchInput(**call.arguments))
    assert [hit.memory_key for hit in page.results] == ["b", "d"]
    assert page.stale_dropped == 1


@pytest.mark.asyncio
async def test_every_page_of_a_reviewed_only_chain_checks_the_reviews_now(monkeypatch) -> None:
    """A cut of a reviewed-only search parks the filter with its hits, and a page cut again
    parks it again from the page, whatever its call sends: each page checks its rows'
    reviews when it is read, so a row whose review is gone since the cut is dropped as
    stale."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search as h
    from server.memory.app.search import review_filter
    from server.transport.reply_budget import PARKERS

    reviewed = {"a", "b", "c", "d"}

    async def review(hits: list[Any], input: Any, work: dict[str, Any]) -> list[Any]:
        for hit in hits:
            hit._reviewed = hit.memory_key in reviewed
        return [hit for hit in hits if hit._reviewed]

    monkeypatch.setattr(review_filter, "enforce_reviewed_only", review)
    callers_namespaces(monkeypatch, ["n"])
    first, store = await _park(
        monkeypatch, cut_answer("a", "b", "c", "d"), 1, top_k=4, reviewed_only=True
    )
    # A call that reads the page without the filter: the page's own decides.
    call = MemorySearchInput(**{k: v for k, v in first.arguments.items() if k != "reviewed_only"})
    second = await h.handle_memory_search(call)
    assert [hit.memory_key for hit in second.results] == ["b", "c", "d"]
    # The transport cuts the page after its first hit: the rest is parked under its filters.
    park = PARKERS["memory.search"](second, None, call)
    third_call = await park([hit.model_dump() for hit in second.results[1:]], 1)
    assert third_call is not None and "reviewed_only" not in third_call.arguments
    assert json.loads(store.inserts[-1][1][0]["content"])["reviewed_only"] is True
    reviewed.discard("d")
    third = await h.handle_memory_search(MemorySearchInput(**third_call.arguments))
    assert [hit.memory_key for hit in third.results] == ["c"]
    assert third.stale_dropped == 1


@pytest.mark.asyncio
async def test_a_cut_with_no_top_k_parks_the_default(monkeypatch) -> None:
    from server.memory.api.models_search import MemorySearchInput

    call, store = await _park(monkeypatch, cut_answer("a", "b"), 1)
    page = json.loads(store.inserts[0][1][0]["content"])
    assert page["top_k"] == MemorySearchInput.model_fields["top_k"].default
    assert "top_k" not in call.arguments


@pytest.mark.asyncio
async def test_a_page_cut_again_parks_under_the_page_filters(monkeypatch) -> None:
    """The call a `next` makes need not send the filters: a page's own decide, so every
    page of a reviewed-only search checks its rows' reviews again."""
    out = cut_answer("a", "b", "c")
    window = ["2026-01-01T00:00:00", None]
    out._page_filters = PageFilters(
        True, window, [["kind:adr"], "exact_any", []], "account", ("noise",)
    )
    _, store = await _park(monkeypatch, out, 1, top_k=3, page="page/0123456789abcdef0123@0")
    page = json.loads(store.inserts[0][1][0]["content"])
    assert page["reviewed_only"] is True and page["date_window"] == window
    assert page["tag_filter"] == [["kind:adr"], "exact_any", []]
    assert page["entity_type"] == "account"
    assert page["demote_tags"] == ["noise"]


@pytest.mark.asyncio
async def test_a_searched_answer_parks_under_its_own_filters_and_notes(monkeypatch) -> None:
    from server.observability import degradations

    degradations.begin()
    degradations.partial("memory.search", "lexical_leg_dropped", "timeout")
    _, store = await _park(
        monkeypatch, cut_answer("a", "b"), 1, reviewed_only=True, since="2026-01-01T00:00:00Z"
    )
    page = json.loads(store.inserts[0][1][0]["content"])
    assert page["reviewed_only"] is True and page["date_window"][0].startswith("2026-01-01")
    assert any("lexical_leg_dropped" in note for note in page["degraded"])


@pytest.mark.asyncio
async def test_a_page_that_cannot_be_stored_raises_to_the_fit(monkeypatch) -> None:
    """A failed store raises out of the parker: the fit, which owns a page handle's
    failure, cuts the reply with no `next` and names it in the reply's `degraded` alone,
    so a later parker of the same reply stores no note of it (`test_reply_budget.py`)."""

    async def refused(*_: Any, **__: Any) -> str:
        raise RuntimeError("insert refused")

    monkeypatch.setattr(sp, "store_page", refused)
    with pytest.raises(RuntimeError, match="insert refused"):
        await _park(monkeypatch, cut_answer("a", "b"), 1)


@pytest.mark.asyncio
async def test_the_parker_names_no_page_when_it_cannot_serve_one(monkeypatch) -> None:
    out = cut_answer("a", "b", "c")
    nothing, store = await _park(monkeypatch, out, 3)
    assert nothing is None, "nothing dropped: the answer's own next_page names the rest"
    past, _ = await _park(monkeypatch, out, 1, known_as_of="2026-01-01T00:00:00Z")
    assert past is None, "a page read today cannot serve an answer at another time"
    assert store.inserts == []


def test_the_reply_keeps_every_hit_in_order_over_http_and_mcp() -> None:
    """The parker reads the answer's hits by the kept count: both transports' replies hold
    them all, in the answer's order."""
    from server.transport.lean_results import mcp_op_result

    out = cut_answer("a", "b", "c")
    body = out.model_dump(mode="json")
    lean = mcp_op_result("memory.search", body, {"query": "q"}, None)
    for reply in (body, lean):
        assert [hit["memory_key"] for hit in reply["results"]] == ["a", "b", "c"]
