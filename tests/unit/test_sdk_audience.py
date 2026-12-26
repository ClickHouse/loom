"""The SDK's audience helpers: a scope that names who will read every answer and requires
its echo, a bot's membership check kept for the exact member set, the choice of audience,
the note that tells the asker when sources were left out, and `within` and `postable`,
which keep only what an audience may see: `public` everywhere, `internal` inside the org,
a group or person label only for that audience, and nothing else, a missing label
included."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import (
    WITHHELD_FOR_AUDIENCE,
    Agent,
    AuthInsufficient,
    Datapack,
    NotAppliedError,
    Postable,
    SyncAgent,
    asker_note,
    choose_audience,
    postable,
    within,
)
from loom.audience import MAX_MEMBERSHIP_CACHE_S, MembershipCheck
from loom.knowledge import _hit
from loom.memory import MemorySearchResult, _parse_search_hit

GROUP = "group:eng"


@pytest.mark.parametrize(
    ("members_ok", "public", "open_principal", "chosen"),
    [
        # A public conversation reads as the open principal, with no check.
        (None, True, "everyone", "everyone"),
        (True, True, "everyone", "everyone"),
        # A private one under the group only when everyone in it is a member.
        (True, False, "everyone", GROUP),
        (False, False, "everyone", "everyone"),
        # A failed check is no admission.
        (None, False, "everyone", "everyone"),
        # No open principal: the asker alone.
        (False, False, None, None),
        (None, True, None, None),
    ],
)
def test_choose_audience(
    members_ok: bool | None, public: bool, open_principal: str | None, chosen: str | None
) -> None:
    assert (
        choose_audience(
            group=GROUP,
            members_ok=members_ok,
            open_principal=open_principal,
            conversation_public=public,
        )
        == chosen
    )


def test_the_note_is_the_one_sentence_a_chat_app_shows() -> None:
    assert WITHHELD_FOR_AUDIENCE == (
        "Some sources you can read were left out because not everyone here can read them. "
        "Ask me in a direct message to include them."
    )


@pytest.mark.parametrize(
    ("coverage", "noted"),
    [
        ({"withheld": {"audience": 3}}, True),
        ({"withheld": {"label": 1, "audience": 0}}, True),
        ({"withheld": {"audience": True}}, False),
        (
            {
                "withheld": {},
                "legs": [{"leg": "knowledge", "state": "skipped", "reason": "audience"}],
            },
            True,
        ),
        ({"legs": [{"leg": "memory", "state": "partial", "reason": "audience"}]}, True),
        ({"withheld": {"stale_copy": 2}, "legs": [{"leg": "memory", "state": "searched"}]}, False),
        ({"legs": [{"leg": "live", "state": "skipped", "reason": "not_connected"}]}, False),
        (None, False),
    ],
)
def test_asker_note(coverage: dict[str, Any] | None, noted: bool) -> None:
    reply = {"results": [], "coverage": coverage}
    assert asker_note(reply) == (WITHHELD_FOR_AUDIENCE if noted else None)


def _server(monkeypatch: pytest.MonkeyPatch, answer: Any, status: int = 200) -> list[httpx.Request]:
    """Every request an Agent built after this sends, each answered with `answer`, or
    `answer(request)` when it is callable."""
    seen: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        body = answer(req) if callable(answer) else answer
        return body if isinstance(body, httpx.Response) else httpx.Response(status, json=body)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    return seen


def _agent(**options: Any) -> Agent:
    return Agent("acme", "docs", "bot", base_url="http://loom.test", api_key="k", **options)


def _echo(req: httpx.Request) -> dict[str, Any]:
    return {"results": [], "audience": req.headers.get("X-Loom-Audience")}


async def test_a_scope_names_the_audience_on_every_call_and_requires_its_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _server(monkeypatch, _echo)
    async with _agent(audience="everyone") as a:
        async with a.with_audience(GROUP):
            await a.call("memory.search", query="q")
            await a.call("context.pack", query="q")
            with a.with_audience("public"):  # the innermost wins
                await a.call("memory.search", query="q")
            # A call that names the header itself keeps its own.
            await a.transport.post_with_meta(
                "/v1/memory.search", {"query": "q"}, extra_headers={"x-loom-audience": "user:ada"}
            )
        await a.call("memory.search", query="q")
    sent = [r.headers.get("X-Loom-Audience") for r in seen]
    assert sent == [GROUP, GROUP, "public", "user:ada", "everyone"]

    _server(monkeypatch, {"results": []})
    async with _agent() as a, a.with_audience(GROUP):
        with pytest.raises(NotAppliedError) as raised:
            await a.call("context.pack", query="q")
    assert raised.value.fields == ("audience",)


def _echo_header(req: httpx.Request) -> httpx.Response:
    audience = req.headers.get("X-Loom-Audience")
    return httpx.Response(200, headers={"X-Loom-Audience": audience} if audience else {})


async def test_a_scope_reaches_the_download_and_stays_in_its_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _server(monkeypatch, _echo_header)
    async with _agent() as a:

        async def other() -> None:
            await asyncio.sleep(0)
            await a.transport.request("GET", "/v1/knowledge.download")

        async with a.with_audience(GROUP):
            await a.transport.request("GET", "/v1/knowledge.download")
            # A route outside the op endpoint that answers no content takes none.
            await a.transport.request("GET", "/v1/health")
            outside = asyncio.get_running_loop().create_task(other())
        await outside  # created inside, so it holds a copy of the scope
        await asyncio.create_task(other())  # created after the block: none
    assert [r.headers.get("X-Loom-Audience") for r in seen] == [GROUP, None, GROUP, None]


# A pack's bytes as far as the SDK reads them: a local entry's header, then the 22-byte
# end-of-central-directory record a whole pack ends in.
PACK = b"PK\x03\x04" + b"\x00" * 100 + b"PK\x05\x06" + b"\x00" * 18
PLAN = {"key_id": "ak-1", "stream": {"path": "/v1/compliance/pack", "body": {"org": "acme"}}}


def _refused(reason: str) -> httpx.Response:
    detail = {"code": "AUTH_INSUFFICIENT", "message": "refused", "reason": reason}
    return httpx.Response(403, json={"detail": detail})


def _streamed_routes(req: httpx.Request) -> httpx.Response:
    """The two streamed routes as a server a release behind answers them: the evidence
    pack takes no audience and refuses one 403 `audience_unsupported`; the assistant's
    chat reads it and refuses it 403 `assistant_audience_unsupported`."""
    audience = (req.headers.get("X-Loom-Audience") or "").strip()
    if req.url.path == "/v1/compliance/pack":
        if audience:
            return _refused("audience_unsupported")
        return httpx.Response(200, content=PACK, headers={"content-type": "application/zip"})
    return _refused("assistant_audience_unsupported") if audience else httpx.Response(404)


@pytest.mark.parametrize("scoped", [False, True])
async def test_a_stream_carries_the_audience_only_to_a_route_that_takes_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scoped: bool
) -> None:
    """Fails when a client with an audience, its own or a `with_audience` block's, sends it
    with the evidence pack's stream, which refuses the header (`loom compliance export`
    under `LOOM_AUDIENCE` stopped there), or leaves it off the assistant's chat, which
    would then answer for the caller alone."""
    seen = _server(monkeypatch, _streamed_routes)
    async with _agent(audience="" if scoped else GROUP) as a:
        with a.with_audience(GROUP) if scoped else contextlib.nullcontext():
            out = await a.compliance.export(tmp_path / "pack.zip", plan=PLAN)
            with pytest.raises(AuthInsufficient) as refused:
                await a.assistant.ask("When are deploys frozen?")
    assert (out["bytes"], (tmp_path / "pack.zip").read_bytes()) == (len(PACK), PACK)
    assert refused.value.detail["reason"] == "assistant_audience_unsupported"
    sent = [(r.url.path, r.headers.get("X-Loom-Audience")) for r in seen]
    assert sent == [("/v1/compliance/pack", None), ("/v1/assistant/chat/completions", GROUP)]


async def test_a_callers_own_audience_header_goes_with_no_stream_but_the_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an audience header the caller passes itself, in any letter case, goes
    with the evidence pack's stream, which refuses it, or is left off the assistant's
    chat."""
    seen = _server(monkeypatch, _streamed_routes)
    async with _agent(audience="") as a:
        async with a.transport.stream(
            "/v1/compliance/pack",
            json={"org": "acme"},
            headers={"x-loom-audience": GROUP},
            accept="application/zip",
        ) as resp:
            assert await resp.aread() == PACK
        with pytest.raises(AuthInsufficient):
            await a.assistant.ask(
                "When are deploys frozen?", extra_headers={"X-LOOM-AUDIENCE": GROUP}
            )
    sent = [(r.url.path, r.headers.get("X-Loom-Audience")) for r in seen]
    assert sent == [("/v1/compliance/pack", None), ("/v1/assistant/chat/completions", GROUP)]


async def test_one_scope_entered_by_concurrent_tasks_ends_in_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The task that entered first leaves first, while the other is still inside: each
    block ends in its own task, which keeps the audience until its own block ends."""
    seen = _server(monkeypatch, _echo)
    async with _agent() as a:
        scope = a.with_audience(GROUP)
        both_in, first_out = asyncio.Barrier(2), asyncio.Event()

        async def first() -> None:
            async with scope:
                await both_in.wait()
            await a.call("memory.search", query="q")
            first_out.set()

        async def second() -> None:
            async with scope:
                await both_in.wait()
                await first_out.wait()
                await a.call("memory.search", query="q")
            await a.call("memory.search", query="q")

        await asyncio.gather(first(), second())
        with pytest.raises(RuntimeError, match="outside the task"):
            scope.__exit__(None, None, None)
    assert [r.headers.get("X-Loom-Audience") for r in seen] == [None, GROUP, None]


def test_a_blank_unprintable_or_missing_audience_is_refused() -> None:
    a = _agent()
    # None is what `choose_audience` answers when the asker is answered alone.
    for bad in ("", "  ", "group:a\nX: y", None):
        with pytest.raises(ValueError, match="with_audience"):
            a.with_audience(bad)  # type: ignore[arg-type]


async def test_check_members_is_kept_for_the_exact_member_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def answer(req: httpx.Request) -> dict[str, Any]:
        persons = json.loads(req.content)["persons"]
        return {"all_members": "eve@example.com" not in persons, "unresolved": 0}

    seen = _server(monkeypatch, answer)
    async with _agent() as a:
        persons = ["ada@example.com", "eve@example.com"]
        assert await a.audience.check_members(GROUP, persons) is False
        assert await a.audience.check_members(GROUP, list(reversed(persons))) is False
        assert len(seen) == 1  # the same set, within the cache time
        assert await a.audience.check_members(GROUP, ["ada@example.com"]) is True
        assert await a.audience.check_members("group:ops", ["ada@example.com"]) is True
    assert len(seen) == 3
    body = json.loads(seen[0].content)
    assert seen[0].url.path == "/v1/identity.members_in"
    assert (body["org"], body["group"], body["persons"]) == ("acme", GROUP, persons)


async def test_a_refused_check_raises_and_is_never_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = {
        "code": "AUTH_INSUFFICIENT",
        "message": "this caller may not check membership of that group",
        "reason": "group_not_registered",
    }
    seen = _server(monkeypatch, refusal, status=403)
    async with _agent() as a:
        for _ in range(2):
            with pytest.raises(AuthInsufficient):
                await a.audience.check_members(GROUP, ["ada@example.com"])
    assert len(seen) == 2


async def test_no_cache_asks_every_time(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _server(monkeypatch, {"all_members": True, "unresolved": 0})
    async with _agent(membership_cache_s=0) as a:
        for _ in range(2):
            assert await a.audience.check_members(GROUP, ["ada@example.com"]) is True
    assert len(seen) == 2


def test_the_cache_time_is_bounded_and_forwarded() -> None:
    for bad in (-1, MAX_MEMBERSHIP_CACHE_S + 1):
        with pytest.raises(ValueError, match="membership_cache_s"):
            _agent(membership_cache_s=bad)
    assert _agent(membership_cache_s=30).audience.membership_cache_s == 30
    pack = Datapack("acme", "docs", base_url="http://loom.test", api_key="k", membership_cache_s=5)
    assert pack.agent("bot").audience.membership_cache_s == 5
    with pytest.raises(TypeError, match="persons"):
        asyncio.run(MembershipCheck(_agent()).check_members(GROUP, "ada@example.com"))  # type: ignore[arg-type]


def test_the_blocking_agent_scopes_and_checks_too(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _server(
        monkeypatch,
        lambda req: (
            {"all_members": True, "unresolved": 0}
            if req.url.path == "/v1/identity.members_in"
            else _echo(req)
        ),
    )
    with SyncAgent("acme", "docs", "bot", base_url="http://loom.test", api_key="k") as sa:
        assert sa.audience.check_members(GROUP, ["ada@example.com"]) is True
        with sa.with_audience(GROUP):
            sa.call("memory.search", query="q")
        sa.call("memory.search", query="q")
        assert sa.coverage.asker_note({"coverage": {"withheld": {"audience": 1}}})
    assert [r.headers.get("X-Loom-Audience") for r in seen[1:]] == [GROUP, None]


@pytest.mark.parametrize(
    ("conversation", "chosen"),
    [
        (["ada@example.com", "bob@example.com"], GROUP),
        (["ada@example.com", "eve@example.com"], "everyone"),
        # A refused check admits nothing: the open principal.
        (["refused@example.com"], "everyone"),
    ],
)
async def test_the_guide_flow_answers_under_the_group_only_when_everyone_is_in(
    monkeypatch: pytest.MonkeyPatch, conversation: list[str], chosen: str
) -> None:
    """The flow docs/guides/audience-scoped-retrieval.md shows under "Choosing an
    audience", as it is written there: the bot checks, the audience is chosen, the reader's
    pack is kept to it, and the asker is told what was left out."""
    from loom import LoomError

    def answer(req: httpx.Request) -> Any:
        if req.url.path == "/v1/identity.members_in":
            persons = json.loads(req.content)["persons"]
            if "refused@example.com" in persons:
                refusal = {"code": "AUTH_INSUFFICIENT", "reason": "group_not_registered"}
                return httpx.Response(403, json=refusal)
            return {"all_members": "eve@example.com" not in persons, "unresolved": 0}
        return {**_echo(req), "coverage": {"withheld": {"audience": 2}}}

    seen = _server(monkeypatch, answer)
    async with _agent() as bot, _agent() as reader:
        try:
            members_ok = await bot.audience.check_members(GROUP, conversation)
        except LoomError:
            members_ok = None  # a failed check admits nothing
        audience = choose_audience(
            group=GROUP, members_ok=members_ok, open_principal="everyone", conversation_public=False
        )
        assert audience is not None
        async with reader.with_audience(audience):
            reply = await reader.call("context.pack", query="when does the launch move?")
        note = reader.coverage.asker_note(reply)
    assert (audience, note) == (chosen, WITHHELD_FOR_AUDIENCE)
    assert seen[-1].headers["X-Loom-Audience"] == chosen


WITHIN = [
    ("public", "public", True),
    ("public", "group:eng", True),
    ("internal", "everyone", True),
    ("internal", "group:eng", True),
    ("internal", "user:p@example.com", True),
    ("internal", "public", False),
    ("group:eng", "group:eng", True),
    (" Group:Eng ", "group:eng", True),
    ("group:eng", " GROUP:ENG ", True),
    ("group:eng", "group:ops", False),
    ("group:eng", "everyone", False),
    ("user:p@example.com", "User:P@Example.com", True),
    ("user:p@example.com", "user:p", False),
    ("members", "group:eng", False),
    ("personal", "user:p", False),
    ("restricted:vault", "group:eng", False),
    ("item_access", "everyone", False),
    ("labelled", "group:eng", False),
    ("unknown", "public", False),
    ("", "everyone", False),
    (None, "everyone", False),
]


@pytest.mark.parametrize(("label", "audience", "expected"), WITHIN)
def test_within(label: str | None, audience: str, expected: bool) -> None:
    assert within(label, audience) is expected


@pytest.mark.parametrize("audience", ["", "  ", "group:", "user:", "team", "self"])
def test_an_audience_of_no_known_form_is_refused(audience: str) -> None:
    with pytest.raises(ValueError, match="audience"):
        within("public", audience)
    with pytest.raises(ValueError, match="audience"):
        postable([], audience)


def _search_answer() -> dict[str, Any]:
    """A `search.query` answer over MCP: the knowledge section states its shared label
    once, a `members` memory hit names none, and the live section serves an operation's
    row beside its hits."""
    return {
        "memory": {
            "results": [
                {"memory_key": "a", "audience_label": "group:eng"},
                {"memory_key": "b"},
            ],
            "private_results": [{"memory_key": "n", "audience_label": "personal"}],
        },
        "knowledge": {"audience_label": "internal", "results": [{"ref": "d1"}, {"ref": "d2"}]},
        "conversations": {"results": [{"ref": "s#1", "audience_label": "public"}]},
        "profile": {"results": [{"label": "role", "audience_label": "personal"}]},
        "tracker": {
            "results": [{"number": 1, "audience_label": "group:eng"}],
            "nearest": [{"number": 2, "audience_label": "group:ops"}],
        },
        "catalog": {
            "results": [
                {"ref": "card:wiki", "audience_label": "group:eng"},
                {"ref": "card:wiki/search", "type": "operation", "audience_label": "item_access"},
            ]
        },
        "live": {
            "results": [{"id": "x", "audience_label": "personal"}],
            "op_results": [{"op": "team/wiki/search", "id": "r1"}],
        },
        "coverage": {"complete": True, "legs": []},
    }


def test_a_search_answer_splits_every_hit_of_every_section() -> None:
    """Fails when a hit of any section or list is in neither part: the caller's private
    notes, a catalogue card, a live hit or an operation's row would read as postable by
    their absence from `refused`."""
    answer = _search_answer()
    split = postable(answer, "Group:Eng")
    assert isinstance(split, Postable)
    m, k, c, p, t, cards, live = (
        answer[s]
        for s in ("memory", "knowledge", "conversations", "profile", "tracker", "catalog", "live")
    )
    assert split.kept == [
        m["results"][0],
        *k["results"],
        *c["results"],
        t["results"][0],
        cards["results"][0],
    ]
    assert split.refused == [
        m["results"][1],
        *m["private_results"],
        *p["results"],
        t["nearest"][0],
        cards["results"][1],
        *live["results"],
        *live["op_results"],
    ]
    assert postable(answer, "everyone").kept == [*k["results"], *c["results"]]


def test_a_row_of_a_live_sources_operation_never_reads_its_sections_label() -> None:
    row = {"op": "team/wiki/search", "id": "r1"}
    section = {"audience_label": "public", "results": [{"id": "x"}], "op_results": [row]}
    split = postable({"live": section}, "public")
    assert split.kept == section["results"] and split.refused == [row]


def test_a_knowledge_search_answer_splits_its_documents_and_its_live_hits() -> None:
    """The answer's label is its documents'; its live hits read their own."""
    live = [{"id": "x", "audience_label": "personal"}, {"id": "y"}]
    answer = {
        "audience_label": "internal",
        "results": [{"ref": "d1"}, {"ref": "d2"}],
        "live": {"results": live, "sources": []},
    }
    split = postable(answer, "everyone")
    assert split.kept == answer["results"] and split.refused == live


def test_an_answer_in_table_form_is_refused_whole() -> None:
    """Fails when an answer asked with `format: "table"`, whose hits are rows, splits into
    two empty lists: nothing refused would read as nothing to refuse."""
    table = {"columns": ["ref"], "rows": [["d1"]], "constants": {}}
    for answer in ({"knowledge": table, "memory": {"results": []}}, table):
        with pytest.raises(ValueError, match="table"):
            postable(answer, "everyone")


def test_a_list_of_hits_or_items_splits_by_each_label() -> None:
    items = [
        {"ref": "d1", "audience_label": "user:p@example.com"},
        {"ref": "d2", "audience_label": "internal"},
        {"ref": "d3", "audience_label": "public"},
        {"ref": "d4", "audience_label": "members"},
        {"ref": "d5"},
    ]
    split = postable(items, "User:P@Example.com")
    assert split.kept == items[:3] and split.refused == items[3:]
    assert postable(items, "user:p").kept == items[1:3]


def test_an_answer_read_under_a_person_audience_is_postable_to_it_whole() -> None:
    answer = {
        "results": [
            {"memory_key": "a", "audience_label": "user:p@example.com"},
            {"memory_key": "b", "audience_label": "internal"},
        ],
        "taken_up_results": [{"memory_key": "c", "audience_label": "public"}],
    }
    assert postable(answer, "User:P@Example.com").refused == []


def test_an_answer_from_a_server_that_labels_no_memory_hit_refuses_each() -> None:
    hits = [{"memory_key": "a", "content_excerpt": "x"}, {"memory_key": "b"}]
    answer = {"memory": {"results": hits}, "knowledge": {"results": []}}
    split = postable(answer, "everyone")
    assert split.kept == [] and split.refused == hits


def test_a_memory_search_result_of_the_sdk_splits_every_hit_it_holds() -> None:
    base = {"memory_type": "semantic", "content_excerpt": "x", "distance": 0.1, "similarity": 0.9}
    shown = _parse_search_hit({**base, "memory_key": "a", "audience_label": "group:eng"})
    older = _parse_search_hit({**base, "memory_key": "b"})
    taken = _parse_search_hit({**base, "memory_key": "c", "audience_label": "public"})
    note = _parse_search_hit({**base, "memory_key": "n", "audience_label": "personal"})
    assert (shown.audience_label, older.audience_label) == ("group:eng", "unknown")
    result = MemorySearchResult([shown, older], taken_up_results=(taken,), private_results=(note,))
    split = postable(result, "group:eng")
    assert split.kept == [shown, taken] and split.refused == [older, note]


def test_knowledge_search_hits_of_the_sdk_split_by_their_labels() -> None:
    base = {"chunk_idx": 0, "content": "x", "tags": [], "distance": 0.1, "similarity": 0.9}
    shown = _hit({**base, "source_uri": "a", "audience_label": "internal"})
    older = _hit({**base, "source_uri": "b"})
    written = _hit(
        {**base, "source_uri": "c", "audience_label": "members", "machine_authored": True}
    )
    assert (shown.audience_label, older.audience_label, written.machine_authored) == (
        "internal",
        "unknown",
        True,
    )
    split = postable([shown, older, written], "group:eng")
    assert split.kept == [shown] and split.refused == [older, written]
