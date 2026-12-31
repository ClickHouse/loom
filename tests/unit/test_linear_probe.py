"""The tracker-documents probe over a mock transport: the request it sends, what it
counts and samples, and how each failure is told apart. No error carries the
tracker's response body."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from server.clients import linear
from server.core.errors import BadConfigError
from server.knowledge.app import source_probes
from server.knowledge.domain.sources import items_from_config, parse_config

pytestmark = pytest.mark.usefixtures("draw_scope")

PROJECT = "0b6d7a52-1c1e-4c2b-9a4e-5d0f3b1e2a01"
OTHER = "7e3f9c10-8a2b-4d5e-b6f7-0123456789ab"
CONFIG = {"project_ids": [PROJECT, OTHER]}
KEY = "lin_api_unit-test-key"
SECRET_TEXT = "Roadmap for the private launch"
DOC_A, DOC_B, DOC_C = (f"5c1d2e3f-4a5b-4c6d-8e7f-00000000000{n}" for n in (1, 2, 3))


def _install(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(_record))
    monkeypatch.setattr(linear, "get_client", lambda: client)
    return seen


def _page(nodes: list[dict[str, Any]], more: bool = False) -> httpx.Response:
    info = {"hasNextPage": more, "endCursor": "c1" if more else None}
    project = {"id": PROJECT, "documents": {"nodes": nodes, "pageInfo": info}}
    return httpx.Response(200, json={"data": {"project": project}})


def _tracker(request: httpx.Request) -> httpx.Response:
    project = json.loads(request.content)["variables"]["id"]
    if project == PROJECT:
        return _page(
            [
                {"id": DOC_A, "title": "Older", "updatedAt": "2026-01-01T00:00:00.000Z"},
                {"id": DOC_B, "title": "Newer", "updatedAt": "2026-02-01T00:00:00.000Z"},
                # Not an id the tracker hands out: never counted, sampled or fetched.
                {"id": "a", "title": "Not a tracker id", "updatedAt": "2026-03-01T00:00:00.000Z"},
            ]
        )
    return _page([{"id": DOC_C, "title": "Other", "updatedAt": "2026-01-15T00:00:00.000Z"}], True)


def _probe() -> source_probes.Probe:
    return asyncio.run(
        source_probes.probe("linear", CONFIG, KEY + "\n", items=items_from_config("linear", CONFIG))
    )


def test_the_probe_reads_one_page_of_each_project(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install(monkeypatch, _tracker)
    found = _probe()
    assert found.documents == 3 and found.more
    assert found.sample == ["Newer", "Other", "Older"]
    assert {str(r.url) for r in seen} == {"https://api.linear.app/graphql"}
    # The key as it is (trimmed), no bearer prefix; ids only as variables.
    assert {r.headers["authorization"] for r in seen} == {KEY}
    bodies = [json.loads(r.content) for r in seen]
    assert sorted(b["variables"]["id"] for b in bodies) == sorted(CONFIG["project_ids"])
    assert all(PROJECT not in b["query"] for b in bodies)


def _error(status: int, message: str, **extensions: Any) -> httpx.Response:
    errors = [{"message": message, "extensions": extensions}]
    return httpx.Response(status, json={"errors": errors, "data": None})


@pytest.mark.parametrize(
    "answer, raised, text",
    [
        (
            _error(400, "Entity not found", type="invalid input"),
            source_probes.SourceUnreachable,
            "not_found; the key's account must see the project",
        ),
        (
            _error(400, SECRET_TEXT, type="authentication error"),
            source_probes.CredentialRefused,
            "credential_refused",
        ),
        (_error(401, SECRET_TEXT), source_probes.CredentialRefused, "credential_refused"),
        (
            _error(400, SECRET_TEXT, code="RATELIMITED"),
            source_probes.SourceUnreachable,
            "rate_limited",
        ),
        (_error(200, SECRET_TEXT, type="forbidden"), source_probes.SourceUnreachable, "forbidden"),
        (httpx.Response(503, text=SECRET_TEXT), source_probes.SourceUnreachable, "http_503"),
        (httpx.Response(200, text=SECRET_TEXT), source_probes.SourceUnreachable, "no_data"),
        (
            httpx.Response(200, json={"data": {"project": None}}),
            source_probes.SourceUnreachable,
            "no_project",
        ),
    ],
)
def test_failures_are_told_apart_and_carry_no_body(
    monkeypatch: pytest.MonkeyPatch, answer: httpx.Response, raised: type, text: str
) -> None:
    _install(monkeypatch, lambda request: answer)
    with pytest.raises(raised) as e:
        _probe()
    assert text in str(e.value) and SECRET_TEXT not in str(e.value)


def test_a_key_that_cannot_be_a_header_is_refused_without_a_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _install(monkeypatch, _tracker)
    with pytest.raises(source_probes.CredentialRefused):
        asyncio.run(
            source_probes.probe(
                "linear", CONFIG, "two words", items=items_from_config("linear", CONFIG)
            )
        )
    assert seen == []


APP = '{"client_id": "app-client-id", "client_secret": "app-client-secret"}'


def _app(scope: str) -> Any:
    """The tracker, behind a token endpoint that grants `scope`."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            token = {"access_token": "app-token", "expires_in": 2_591_999, "scope": scope}
            return httpx.Response(200, json=token)
        return _tracker(request)

    return handler


def _probe_app() -> source_probes.Probe:
    items = items_from_config("linear", CONFIG)
    return asyncio.run(source_probes.probe("linear", CONFIG, APP, items=items))


def test_the_probe_mints_an_app_s_token_once_for_every_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _install(monkeypatch, _app("read"))
    assert _probe_app().documents == 3
    minted = [r for r in seen if r.url.path == "/oauth/token"]
    read = [r for r in seen if r.url.path == "/graphql"]
    # The projects' pages are read at once, and join one mint.
    assert len(minted) == 1 and len(read) == 2
    assert {r.headers["authorization"] for r in read} == {"Bearer app-token"}


def test_the_probe_refuses_an_app_s_token_that_grants_more_than_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _install(monkeypatch, _app("read write"))
    with pytest.raises(source_probes.CredentialRefused) as e:
        _probe_app()
    assert "not_read_only" in str(e.value) and "app-client-secret" not in str(e.value)
    assert [r.url.path for r in seen] == ["/oauth/token"]


def test_a_document_id_that_is_not_the_tracker_s_is_never_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _install(monkeypatch, _tracker)
    with pytest.raises(ValueError):
        asyncio.run(linear.document(KEY, "1 OR 1", max_bytes=10))
    assert seen == []


def test_a_rate_limited_error_is_typed_whatever_its_status() -> None:
    for status in (200, 400):
        with pytest.raises(linear.RateLimited):
            linear._raise_for(status, {"errors": [{"extensions": {"type": "ratelimited"}}]}, "x")


def test_a_config_names_projects_by_id() -> None:
    upper = OTHER.upper()
    assert parse_config("linear", {"project_ids": [PROJECT, upper, f" {PROJECT} "]}) == {
        "project_ids": [PROJECT, OTHER]
    }


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"project_ids": []},
        {"project_ids": PROJECT},
        {"project_ids": ["ENG-12"]},
        {"project_ids": [[PROJECT]]},
        {"project_ids": [PROJECT], "host": "h"},
        {"project_ids": [f"00000000-0000-4000-8000-{n:012d}" for n in range(21)]},
    ],
)
def test_a_config_the_kind_cannot_use_is_refused(config: dict[str, Any]) -> None:
    with pytest.raises(BadConfigError):
        parse_config("linear", config)
