"""The model client's request hook holds a restricted scope's call to a plain-HTTP or
keyless endpoint before any byte leaves: the transport never sees it, the error names
the endpoint's setting (its host only to a platform admin) and the allowance, and the
hold is logged once a minute per host and scope."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import httpx
import pytest

from server.auth import directory as directory_mod
from server.clients import _http
from server.core.errors import CLASS_BY_CODE, ModelCallRefused, ModelEndpointInsecure
from server.llm import customer
from server.llm import endpoint_posture as ep
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.principals import acting_as, principal
from tests.unit.test_endpoint_posture import ORG, _Directory

ROOT = "http://emb.internal:8080/v1"
URL = ROOT + "/embeddings"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[httpx.Request]]:
    """What reached the wire; `secret` is restricted in ORG, and embedding_base_url is ROOT."""
    kept = directory_mod._directory
    directory_mod.use_directory(_Directory(frozenset({"secret"})))  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "embedding_base_url", ROOT)
    seen: list[httpx.Request] = []
    yield seen
    directory_mod.use_directory(kept)


def _client(seen: list[httpx.Request]) -> httpx.AsyncClient:
    def wire(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    return _http._build(
        transport=httpx.MockTransport(wire), event_hooks={"request": [_http._on_request]}
    )


async def _post(seen: list[httpx.Request], url: str = URL, **kwargs) -> httpx.Response:
    async with _client(seen) as client:
        return await client.post(url, json={"input": ["restricted text"]}, **kwargs)


async def test_a_held_call_sends_nothing(sent) -> None:
    with customer.for_org(ORG, namespace="secret"), pytest.raises(ModelEndpointInsecure) as e:
        await _post(sent)
    assert sent == []
    assert isinstance(e.value, ModelCallRefused)  # a job holds the group, no attempt spent
    assert (e.value.code, e.value.status_code, e.value.hold_s) == (
        "MODEL_ENDPOINT_INSECURE",
        503,
        ep.HOLD_S,
    )
    assert CLASS_BY_CODE["MODEL_ENDPOINT_INSECURE"] == ("configuration", False)
    assert ep.observed() == {"emb.internal": "plain_http"}


async def test_an_unrestricted_call_goes(sent) -> None:
    with customer.for_org(ORG, namespace="open"):
        await _post(sent)
    assert len(sent) == 1


async def test_a_system_call_is_judged_by_the_org_it_runs_for(sent) -> None:
    # A corpus calibration embeds a namespace's text under `system` inside its org's call.
    with customer.for_org(ORG, namespace="secret"), customer.system():
        with pytest.raises(ModelEndpointInsecure):
            await _post(sent)
    with customer.system():  # the deployment's own call names no org
        await _post(sent)
    assert len(sent) == 1


@pytest.mark.parametrize(
    ("headers", "goes"),
    [
        ({"Authorization": "Bearer k"}, True),
        ({"x-api-key": "k"}, True),
        ({"x-goog-api-key": "k"}, True),
        ({"Authorization": "Bearer "}, False),  # a scheme with no credential is no key
        ({}, False),
    ],
)
async def test_a_key_header_makes_an_https_call_keyed(sent, headers, goes: bool) -> None:
    url = "https://emb.internal/v1/embeddings"
    with customer.for_org(ORG, namespace="secret"):
        if goes:
            await _post(sent, url, headers=headers)
        else:
            with pytest.raises(ModelEndpointInsecure, match="was called with no key"):
                await _post(sent, url, headers=headers)
    assert len(sent) == int(goes)
    assert ep.observed()["emb.internal"] == ("ok" if goes else "keyless")


async def test_a_request_marked_no_content_goes(sent) -> None:
    with customer.for_org(ORG, namespace="secret"):
        await _post(sent, extensions={"loom_posture": "no_content"})
    assert len(sent) == 1


async def test_the_refusal_names_the_setting_and_the_host_only_to_a_platform_admin(sent) -> None:
    with customer.for_org(ORG, namespace="secret"):
        with acting_as(principal("writer", namespaces=("secret",))):
            with pytest.raises(ModelEndpointInsecure) as member:
                await _post(sent)
        with acting_as(principal("platform_admin")):
            with pytest.raises(ModelEndpointInsecure) as admin:
                await _post(sent)
    for e in (member.value, admin.value):
        text = str(e)
        assert "embedding_base_url" in text and "model_endpoint_insecure_allowed" in text
        assert "is plain HTTP" in text and "/v1" not in text
    assert "emb.internal" not in str(member.value)
    assert "(emb.internal)" in str(admin.value)


async def test_an_endpoint_no_setting_names_is_a_model_endpoint(sent) -> None:
    with customer.for_org(ORG, namespace="secret"), pytest.raises(ModelEndpointInsecure) as e:
        await _post(sent, "http://other.internal/v1/rerank")
    assert str(e.value).startswith("A model endpoint is plain HTTP")


async def test_an_allowed_host_takes_the_call(sent, monkeypatch) -> None:
    monkeypatch.setattr(
        settings, "model_endpoint_insecure_allowed", '{"emb.internal": "lab model server"}'
    )
    with customer.for_org(ORG, namespace="secret"):
        await _post(sent)
    assert len(sent) == 1


async def test_a_hold_is_logged_once_a_minute_per_host_and_scope(sent, monkeypatch, caplog) -> None:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(ep.time, "monotonic", clock.monotonic)

    async def held(namespace: str = "secret") -> None:
        with customer.for_org(ORG, namespace=namespace), pytest.raises(ModelEndpointInsecure):
            await _post(sent)

    with caplog.at_level(logging.WARNING, logger=ep.__name__):
        await held()
        await held()
        await held(ep.naming.new_mirror_name())  # another scope
        clock.advance(59)
        await held()
        clock.advance(1)
        await held()
    lines = [r.getMessage() for r in caplog.records if r.name == ep.__name__]
    assert len(lines) == 3
    assert all("emb.internal" in line and "/v1" not in line for line in lines)
    assert "restricted text" not in caplog.text


@pytest.fixture
def reranker(sent, monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """A keyless operator reranker at a plain-HTTP host, on the model client."""
    monkeypatch.setattr(_http, "get_model_client", lambda: _client(sent))
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"lab": "http://rerank.example/v1"}')
    return sent


def _hit(namespace: str, *, stored_in: str = "") -> object:
    from server.knowledge.api.models_knowledge import _SearchHit

    hit = _SearchHit(
        source_uri=f"doc://{namespace}",
        chunk_idx=0,
        content=f"text of {namespace}",
        tags=[],
        distance=0.2,
        similarity=0.8,
        namespace=namespace,
    )
    if stored_in:
        hit._stored_at = (stored_in, hit.source_uri)
    return hit


async def test_a_knowledge_rerank_is_judged_by_the_namespace_storing_each_hit(reranker) -> None:
    """The mirror leg's hits are served under the home namespace and stored in the
    mirror: the call carries the mirror's text, so it is held and the fused order kept."""
    from server.knowledge.app.knowledge_search import _rerank

    mirrored = [_hit("open"), _hit("open", stored_in=ep.naming.new_mirror_name())]
    with customer.for_org(ORG, namespace="open"):
        assert await _rerank("lab", "q", mirrored, 2) == (mirrored, False)
        assert reranker == []
        await _rerank("lab", "q", [_hit("open"), _hit("open")], 2)
    assert len(reranker) == 1  # only the request's own namespace's text went


async def test_a_memory_rerank_over_another_namespaces_hits_is_held(reranker) -> None:
    from server.memory.app.rerank import RerankCandidate, rerank

    candidates = [
        RerankCandidate(f"k{i}", ns, f"text of {ns}", "fact", 0.5)
        for i, ns in enumerate(("open", "secret"))
    ]
    with customer.for_org(ORG, namespace="open"), ep.carrying(c.namespace for c in candidates):
        assert await rerank(
            endpoint="lab", prompt_template="", query="q", candidates=candidates
        ) == (candidates)
    assert reranker == []


async def test_a_held_tracker_rerank_leaves_the_answer_as_it_was(sent) -> None:
    """The duplicate check's rerank is judged by its candidates' namespaces, and a hold
    keeps the answer without picks instead of failing the request."""
    from server.tracker.app import dup_rerank

    carried: list[frozenset[str]] = []

    class _Held:
        async def complete(self, *args: object, **kwargs: object) -> object:
            carried.append(ep._carried.get())
            raise ModelEndpointInsecure("held", hold_s=ep.HOLD_S)

    candidates = [{"number": 1, "title": "t", "body": "b", "namespace": "secret"}]
    with customer.for_org(ORG, namespace="open"):
        out = await dup_rerank.rerank(_Held(), "draft", "body", candidates, body_chars=100)
    assert (out.ran, out.picks, out.error != "") == (False, [], True)
    assert carried == [frozenset({"secret"})]
