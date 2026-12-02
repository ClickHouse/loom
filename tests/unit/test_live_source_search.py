"""Live search owns private work until cancellation or final publication."""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest

from server.auth.session_protection import protected_for, request_declaration
from server.core import request_tail, request_work
from server.core.diagnostics import codes_only
from server.knowledge.app import live_search
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.memory.api.models_loom_search import SearchInput
from tests.unit.principals import acting_as, principal


@asynccontextmanager
async def _request(auth, *, bag=True, tail=True, protected=True):
    async with AsyncExitStack() as stack:
        stack.enter_context(request_work.http_owner({}))
        headers = [(b"x-loom-session-protection", b"v1")] if protected else []
        stack.enter_context(request_declaration({"headers": headers}))
        stack.enter_context(acting_as(auth))
        work = request_work.RequestWork()
        if bag:
            stack.enter_context(request_work.bind(work))
        if tail:
            await stack.enter_async_context(request_tail.streaming_scope())
        yield work


@pytest.fixture
def native(monkeypatch, request):
    from server.knowledge.store import mirror_latch
    from server.settings import settings

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    auth = principal("viewer", org="org", namespaces=("allowed",), service_account=False)
    kind = getattr(request, "param", "gdrive")
    source = SimpleNamespace(
        namespace="allowed",
        name="personal",
        source_id="original-source",
        active=True,
        credential_mode="connected",
        owner_subject="canonical@example.test",
        access=MIRRORED_ACCESS,
        kind=kind,
        items=[{"type": "project", "id": "22345678-1234-1234-1234-123456789abc"}],
    )
    state = SimpleNamespace(
        auth=auth,
        source=source,
        sources=[source],
        registrations={(source.namespace, source.name, source.source_id): source},
        hits={},
        events=[],
        resolutions=[],
        authorities=[],
        access=object(),
        deadline=None,
        revoked=False,
        revocation_seen=False,
        block=False,
        started=asyncio.Event(),
        closed=asyncio.Event(),
    )
    hit = live_search.live_provider_search.LiveProviderHit(
        "private-id",
        "Private title",
        {
            "gdrive": "https://drive.google.com/file/d/private-id",
            "notion": "https://notion.so/private-id",
            "linear": "https://linear.app/document/private-id",
        }[kind],
        kind,
        "private excerpt",
    )

    state.hits[source.source_id] = [hit]

    def private(stage):
        state.events.append(stage)
        assert request_work.mirror_marked()
        assert request_work.http_mirror_marked()
        if stage in ("subject", "sources", "latch", "resolve", "provider"):
            assert request_tail.required_active()
        assert protected_for(auth)
        assert codes_only()

    async def own_subject(actual):
        private("subject")
        assert actual is auth
        return "org", "canonical@example.test"

    async def connected_sources(org, subject):
        private("sources")
        assert (org, subject) == ("org", "canonical@example.test")
        return state.sources

    async def ensure():
        private("latch")

    class Authority:
        def __init__(self, selected):
            self.source = selected

        async def run(self, callback):
            private("authority")
            if state.revoked:
                state.revocation_seen = True
                raise RuntimeError("authority revoked")
            return await callback(state.access)

    async def resolve(org, namespace, name, *, deadline, expected_source_id):
        private("resolve")
        assert org == "org"
        matched = state.registrations[namespace, name, expected_source_id]
        state.resolutions.append((namespace, name, expected_source_id, deadline))
        state.deadline = deadline
        authority = Authority(matched)
        state.authorities.append(authority)
        return authority

    async def search(selected, access, query, *, top_k, deadline):
        private("provider")
        assert selected is source and access is state.access
        assert query == "question" and top_k == 2
        assert deadline == state.deadline
        state.started.set()
        try:
            if state.block:
                await asyncio.Event().wait()
            return [hit]
        finally:
            state.closed.set()

    async def revalidate(selected, access, actual_hit, *, deadline):
        private("membership")
        assert (
            selected is state.registrations[selected.namespace, selected.name, selected.source_id]
        )
        assert access is state.access
        assert any(actual_hit is hit for hit in state.hits[selected.source_id])
        assert deadline > state.deadline
        return True

    monkeypatch.setattr(live_search.connected_accounts, "own_subject", own_subject)
    monkeypatch.setattr(live_search.source_store, "connected_sources", connected_sources)
    monkeypatch.setattr(live_search.connected_accounts, "resolve", resolve)
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    monkeypatch.setattr(live_search.live_provider_search, "search", search)
    monkeypatch.setattr(live_search.live_provider_search, "revalidate", revalidate)
    return state


@pytest.mark.parametrize("missing", ["bag", "tail", "protection"])
async def test_live_search_requires_real_request_privacy_ownership(native, missing):
    async with _request(
        native.auth, bag=missing != "bag", tail=missing != "tail", protected=missing != "protection"
    ):
        assert await live_search.search("org", ["allowed"], "question", top_k=2) is None
    assert native.events == []
    assert not native.started.is_set()


@pytest.mark.parametrize("native", ["gdrive", "notion", "linear"], indirect=True)
async def test_live_search_keeps_only_asker_connected_authorized_sources_and_original_authority(
    native,
):
    base = vars(native.source)
    native.sources = [
        SimpleNamespace(**{**base, **change})
        for change in (
            {"namespace": "foreign"},
            {"credential_mode": "shared"},
            {"owner_subject": "other@example.test"},
            {"active": False},
            {"access": "shared"},
            {"kind": "recording"},
        )
    ] + [native.source]
    async with _request(native.auth):
        result = await live_search.search("org", ["allowed"], "question", top_k=2)
        assert result is not None
        assert len(native.resolutions) == len(result.contributions) == 1
        assert result.contributions[0].authority is native.authorities[0]
        assert all(hit.provider == native.source.kind for hit in result.hits)
        assert result.deadline > native.deadline
        assert await live_search.publish(result) is result
        assert result.fresh()
        assert native.events[:4] == ["subject", "sources", "latch", "resolve"]
        assert native.events.count("provider") == native.events.count("membership") == 1


@pytest.mark.parametrize(
    "project",
    [
        pytest.param({"type": "project", "slug_id": "123456789abc"}, id="slug-only"),
        pytest.param({"type": "project", "id": "invalid"}, id="invalid-id"),
    ],
)
async def test_linear_source_without_a_project_id_does_not_take_a_search_slot(
    native, monkeypatch, project
):
    monkeypatch.setattr(live_search.settings, "knowledge_live_search_max_sources", 1)
    ineligible = SimpleNamespace(
        **{
            **vars(native.source),
            "kind": "linear",
            "name": "ineligible",
            "source_id": "ineligible-source",
            "items": [project],
        }
    )
    native.sources = [ineligible, native.source]
    async with _request(native.auth):
        result = await live_search.search("org", ["allowed"], "question", top_k=2)
    assert result is not None and [hit.provider for hit in result.hits] == ["gdrive"]
    assert [resolved[2] for resolved in native.resolutions] == [native.source.source_id]


async def test_live_search_expiry_joins_the_started_native_call(native, monkeypatch):
    native.block = True
    monkeypatch.setattr(live_search.settings, "knowledge_live_search_timeout_s", 0.4)
    async with _request(native.auth) as bag:
        task = asyncio.create_task(live_search.search("org", ["allowed"], "question", top_k=2))
        await asyncio.wait_for(native.started.wait(), 1)
        assert await task is None
        assert task.done()
        assert native.started.is_set() and native.closed.is_set()
        assert bag.mirror_marked


async def test_final_response_publication_refuses_revoked_live_authority(native):
    sent = []

    async def app(scope, receive, send):
        result = await live_search.search("org", ["allowed"], "question", top_k=2)
        assert result is not None
        assert await live_search.publish(result) is result
        native.revoked = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"private bytes"})

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async with _request(native.auth, tail=False):
        with pytest.raises(request_tail.RequiredTailError):
            await request_tail.RequestTailMiddleware(app)({"type": "http"}, receive, send)
    assert native.events.count("authority") == 3
    assert native.revocation_seen
    assert sent == []


def _indexed():
    return {
        "memory": {"results": [], "term_leg": "empty", "abstain": True},
        "knowledge": {"results": []},
        "profile": {"results": []},
        "conversations": {"results": []},
    }


@pytest.fixture
def indexed(monkeypatch):
    from server.auth import fanout
    from server.memory.app.loom_search import handler
    from server.observability import capture_consent
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_gaps_enabled", False)

    async def namespaces(*args):
        return ["allowed"], []

    async def nothing(*args, **kwargs):
        return None

    async def sections(**kwargs):
        return deepcopy(_indexed())

    monkeypatch.setattr(fanout, "namespaces_to_search", namespaces)
    monkeypatch.setattr(handler, "repo_namespace_in_scope", nothing)
    monkeypatch.setattr(handler, "prepare_tracker_search", nothing)
    monkeypatch.setattr(capture_consent, "narrow_to", nothing)
    monkeypatch.setattr(handler, "search_sections", sections)
    return handler


async def test_delivered_live_answer_prevents_an_otherwise_recorded_gap(
    native, indexed, monkeypatch
):
    from server.knowledge.app import gaps
    from server.settings import settings

    misses = []
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(gaps, "reads_whole_namespace", lambda: True)
    monkeypatch.setattr(gaps, "record_miss", lambda **kwargs: misses.append(kwargs))
    request = SearchInput(org="org", namespace="allowed", query="question", top_k=2, live=True)
    indexed._record_gap_miss(request, _indexed(), "")
    assert len(misses) == 1
    async with _request(native.auth):
        output = await indexed.handle_search(request)
    assert output.live is not None and output.live.results[0].id == "private-id"
    assert output.memory == _indexed()["memory"]
    assert len(misses) == 1


async def test_live_mcp_output_protects_the_sdk_before_automatic_capture(
    native, indexed, tmp_path, monkeypatch
):
    import httpx
    from loom.session_protection import AutomaticCaptureSuppressed, SessionProtection
    from loom.transport import Transport

    from server.memory.app.served_reads import search_query_keys
    from server.transport.mcp_outcome import _search_answer

    request = SearchInput(org="org", namespace="allowed", query="question", top_k=2, live=True)
    call = SimpleNamespace(
        arguments={"query": "question", "top_k": 2}, rl_ns="allowed", mcp_session_id=""
    )
    family = SessionProtection.create(base=tmp_path / "protection")
    assert not family.protected
    async with _request(native.auth):
        output = await indexed.handle_search(request)
        answer = _search_answer(call, output)
    assert output.live is not None
    assert search_query_keys(request, output) == []
    assert json.loads(answer["content"][0]["text"]) == {"mirrored": True}
    assert answer["mirrored"] is answer["structuredContent"]["mirrored"] is True
    assert answer["structuredContent"]["live"] == output.model_dump()["live"]
    rendered = answer["content"][1]["text"]
    for field in ("title", "url", "content"):
        assert getattr(output.live.results[0], field) in rendered

    envelope = {"jsonrpc": "2.0", "id": 1, "result": answer}
    dispatched = []

    def respond(actual):
        dispatched.append(actual.url.path)
        return httpx.Response(200, json=envelope if actual.url.path == "/mcp" else {"ok": True})

    # Environment proxy mounts must not bypass the mock transport.
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    transport = Transport("http://inert.invalid", session_protection=family)
    transport._client._transport = httpx.MockTransport(respond)
    try:
        with family.automatic():
            observed = await transport.post("/mcp", {"method": "tools/call"})
            assert observed == envelope
            assert family.protected
            with pytest.raises(AutomaticCaptureSuppressed):
                await transport.post("/v1/memory.set", {"value": "automatic"})
        assert dispatched == ["/mcp"]
        assert await transport.post("/v1/memory.set", {"value": "explicit"}) == {"ok": True}
        assert dispatched == ["/mcp", "/v1/memory.set"]
        assert SessionProtection.open(family.pointer()).protected
        directory = family.base / family.id
        assert sorted(path.name for path in directory.iterdir()) == ["root.json", "state"]
        assert json.loads((directory / "root.json").read_bytes()) == {"id": family.id, "version": 1}
        assert (directory / "state").read_bytes() == b"0\n1\n"
    finally:
        await transport.close()


@pytest.mark.parametrize("outcome", ["indexed_failure", "caller_cancel"])
async def test_handler_cancels_and_joins_started_live_work(native, indexed, monkeypatch, outcome):
    native.block = True

    async def sections(**kwargs):
        await native.started.wait()
        if outcome == "indexed_failure":
            raise ValueError("indexed failed")
        await asyncio.Event().wait()

    monkeypatch.setattr(indexed, "search_sections", sections)
    request = SearchInput(org="org", namespace="allowed", query="question", top_k=2, live=True)
    async with _request(native.auth):
        task = asyncio.create_task(indexed.handle_search(request))
        await asyncio.wait_for(native.started.wait(), 1)
        if outcome == "caller_cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(ValueError, match="indexed failed"):
                await task
        assert task.done() and native.closed.is_set()


@pytest.mark.parametrize(
    "options", [{}, {"live": True, "tags": ["tag"]}, {"live": True, "page": "page"}]
)
async def test_default_filtered_and_page_calls_do_not_start_live_work(native, indexed, options):
    request = SearchInput(org="org", namespace="allowed", query="question", top_k=2, **options)
    async with _request(native.auth):
        output = await indexed.handle_search(request)
    assert output.live is None
    assert native.events == []
    assert not native.started.is_set()


@pytest.mark.parametrize("second_times_out", [False, True])
async def test_live_search_rebalances_quota_and_publishes_earlier_hits(
    native, indexed, monkeypatch, second_times_out
):
    source_two = SimpleNamespace(
        **{
            **vars(native.source),
            "name": "workspace",
            "source_id": "second-source",
            "kind": "notion",
        }
    )
    native.sources.append(source_two)
    native.registrations[source_two.namespace, source_two.name, source_two.source_id] = source_two
    native.hits[source_two.source_id] = [
        live_search.live_provider_search.LiveProviderHit(
            f"hit-2-{i}", f"Second {i}", f"https://notion.so/{i}", "notion", "second"
        )
        for i in range(3)
    ]
    seen_top_k = []
    second_started = asyncio.Event()
    second_closed = asyncio.Event()

    async def two_source_search(source, access, query, *, top_k, deadline):
        assert access is native.access and query == "question"
        assert deadline == native.deadline
        seen_top_k.append((source.source_id, top_k))
        if source is source_two:
            second_started.set()
            try:
                if second_times_out:
                    await asyncio.Event().wait()
            finally:
                second_closed.set()
        return native.hits[source.source_id]

    if second_times_out:
        monkeypatch.setattr(live_search.settings, "knowledge_live_search_timeout_s", 0.5)
        revalidate = live_search.live_provider_search.revalidate

        async def delayed_revalidate(source, access, hit, *, deadline):
            assert second_closed.is_set()
            await asyncio.sleep(0.04)
            return await revalidate(source, access, hit, deadline=deadline)

        monkeypatch.setattr(live_search.live_provider_search, "revalidate", delayed_revalidate)

    monkeypatch.setattr(live_search.live_provider_search, "search", two_source_search)
    request = SearchInput(org="org", namespace="allowed", query="question", top_k=4, live=True)
    async with _request(native.auth):
        output = await indexed.handle_search(request)

    assert second_started.is_set() and second_closed.is_set()
    assert seen_top_k == [("original-source", 2), ("second-source", 3)]
    assert output.live is not None
    expected = (
        ["private-id"] if second_times_out else ["private-id", "hit-2-0", "hit-2-1", "hit-2-2"]
    )
    assert [hit.id for hit in output.live.results] == expected
