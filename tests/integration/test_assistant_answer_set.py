"""An assistant answer's namespace set on both surfaces, against a live server with auth
on and the assistant on its offline provider.

A request naming more namespaces than an answer reads, the home namespace included, is
refused whole, 422 `namespaces_over_limit`, before any answer opens or spends: its
ledger row names no run and books no cost. An answer echoes the namespaces it read, home
first, how many named ones it left out and the audience it was read for, on
`assistant.ask`, the chat route's whole response and its streamed `loom.citations`
event, and neither surface names `namespaces` or the audience as ignored. A collection
the asker reads only through a grant to everyone joins the set as one the asker made
does.

The test asks questions, so it runs only where `LOOM_TEST_ASSISTANT_OFFLINE=1` states
that the server's assistant answers with its offline provider
(`LOOM_ASSISTANT_PROVIDER=fake`), as `test_assistant_history.py` runs.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import auth_on_sync, past_rate_limit_sync, unique_org

OFFLINE_SWITCH = "LOOM_TEST_ASSISTANT_OFFLINE"
ROUTE = "/v1/assistant/chat/completions"
QUESTION = "What changed in the renewal plan this week?"
# The most namespaces an answer reads by default, the home namespace included.
LIMIT = 16


@pytest.fixture(autouse=True)
def _offline_assistant(control_plane_url: str) -> None:
    if os.environ.get(OFFLINE_SWITCH) != "1":
        pytest.skip(
            f"asks the assistant a question: set {OFFLINE_SWITCH}=1 for a server whose "
            "assistant answers with its offline provider (LOOM_ASSISTANT_PROVIDER=fake)"
        )
    if not auth_on_sync(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")


def _session(mint: Callable[..., str], org: str, subject: str, role: str) -> str:
    """A signed-in session of the person `subject`, long enough for an answer."""
    return mint(
        org=org,
        namespaces=["*"],
        roles=[role],
        subject=subject,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
        ttl_seconds=1800,
    )


def _op(base: str, token: str, body: dict[str, Any], request_id: str = "") -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    if request_id:
        headers["X-Request-Id"] = request_id
    return past_rate_limit_sync(
        lambda: httpx.post(f"{base}/v1/assistant.ask", json=body, headers=headers, timeout=120.0)
    )


def _chat(
    base: str, token: str, home: str, loom: dict[str, Any], *, stream: bool, request_id: str = ""
) -> httpx.Response:
    body = {"messages": [{"role": "user", "content": QUESTION}], "stream": stream, "loom": loom}
    headers = {"Authorization": f"Bearer {token}", "X-Loom-Namespace": home}
    if request_id:
        headers["X-Request-Id"] = request_id
    return past_rate_limit_sync(
        lambda: httpx.post(f"{base}{ROUTE}", json=body, headers=headers, timeout=120.0)
    )


def _ok(base: str, token: str, path: str, body: dict[str, Any], expected: int = 200) -> None:
    r = httpx.post(
        f"{base}{path}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30.0
    )
    assert r.status_code == expected, f"{path}: {r.status_code} {r.text[:300]}"


def _checked(stream: httpx.Response) -> dict[str, Any]:
    """The `loom.citations` event of a streamed answer that ended."""
    assert stream.status_code == 200, stream.text[:400]
    lines = [line[5:].strip() for line in stream.text.splitlines() if line.startswith("data:")]
    assert lines and lines[-1] == "[DONE]", f"the stream did not end: {lines[-3:]}"
    [event] = [e for e in map(json.loads, lines[:-1]) if e.get("object") == "loom.citations"]
    return dict(event)


def test_more_names_than_an_answer_reads_are_refused_on_both_surfaces_before_any_spend(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, tag = unique_org("answer-limit"), uuid.uuid4().hex[:6]
    home = f"notes-{tag}"
    token = mint_test_token(
        org=org, namespaces=[home], roles=["viewer"], subject="reader", ttl_seconds=1800
    )
    named = [f"other-{i}-{tag}" for i in range(LIMIT)]
    sent = {"op": uuid.uuid4().hex, "route": uuid.uuid4().hex}
    op = _op(
        control_plane_url,
        token,
        {"org": org, "namespace": home, "question": QUESTION, "namespaces": named},
        sent["op"],
    )
    route = _chat(
        control_plane_url,
        token,
        home,
        {"namespaces": named},
        stream=False,
        request_id=sent["route"],
    )
    for surface, r in (("op", op), ("route", route)):
        assert r.status_code == 422, f"{surface}: {r.text[:400]}"
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "namespaces_over_limit")
        assert (detail["count"], detail["limit"]) == (LIMIT + 1, LIMIT), detail

    def rows() -> list[tuple[Any, ...]] | None:
        found = ch_client.query(
            "SELECT error_code, run_id, toFloat64(upstream_cost_usd) FROM loom.agent_events"
            " WHERE org = {org:String} AND operation = 'assistant.ask'"
            " AND request_id IN {ids:Array(String)}",
            parameters={"org": org, "ids": list(sent.values())},
        ).result_rows
        return [tuple(r) for r in found] if len(found) == len(sent) else None

    # Each refusal leaves its row, as a refused op does: no run opened and nothing spent.
    assert wait_until(rows, max_wait=30, description="the refusals' ledger rows") == [
        ("VALIDATION_FAILED", "", 0.0)
    ] * len(sent)


def test_an_answer_echoes_what_it_read_on_both_surfaces(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """The asker made two collections, its home and `docs`, and shared both with a group;
    a name that does not exist is left out and counted. An answer for the group reads
    both too, and echoes the group."""
    org, tag = unique_org("answer-echo"), uuid.uuid4().hex[:6]
    home, docs, absent = f"col-home-{tag}", f"col-docs-{tag}", f"col-none-{tag}"
    group = f"g{tag}"
    token = _session(mint_test_token, org, f"reader-{tag}", "writer")
    idp = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject="answer-idp")

    members = {"externalId": group, "members": [{"value": "bob"}]}
    _ok(control_plane_url, idp, "/scim/v2/Groups", members, 201)
    for namespace in (home, docs):
        _ok(control_plane_url, token, "/v1/collection.create", {"org": org, "namespace": namespace})
        share = {"org": org, "namespace": namespace, "subject": f"group:{group}"}
        _ok(control_plane_url, token, "/v1/grants.create", {**share, "role": "viewer"})
    acl_change_adopted()
    named = [docs, absent]
    for audience in (None, f"group:{group}"):
        extra = {"audience": audience} if audience else {}
        op = _op(
            control_plane_url,
            token,
            {"org": org, "namespace": home, "question": QUESTION, "namespaces": named, **extra},
        )
        assert op.status_code == 200, op.text[:400]
        loom = {"namespaces": named, **extra}
        whole = _chat(control_plane_url, token, home, loom, stream=False)
        assert whole.status_code == 200, whole.text[:400]
        streamed = _checked(_chat(control_plane_url, token, home, loom, stream=True))
        for surface, body in (("op", op.json()), ("whole", whole.json()), ("stream", streamed)):
            echo = (body.get("namespaces_read"), body.get("namespaces_unread_count"))
            assert echo == ([home, docs], 1), f"{surface}: {body}"
            assert body.get("audience") == audience, f"{surface}: {body}"
            ignored = set(body.get("ignored_args") or [])
            assert not ignored & {"namespaces", "audience", "loom.namespaces", "loom.audience"}
            assert absent not in json.dumps(body), f"{surface} names the name it left out"


def test_a_collection_shared_with_everyone_joins_the_answer(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Another person made `shared` and granted it to everyone in the org. The asker holds
    no grant of their own on it and reads it through that grant, which the answer's token
    carries as far as the asker reads, so the collection joins the set on both surfaces."""
    org, tag = unique_org("answer-shared"), uuid.uuid4().hex[:6]
    home, shared = f"col-home-{tag}", f"col-shared-{tag}"
    owner = _session(mint_test_token, org, f"owner-{tag}", "writer")
    asker = _session(mint_test_token, org, f"reader-{tag}", "writer")
    _ok(control_plane_url, asker, "/v1/collection.create", {"org": org, "namespace": home})
    _ok(control_plane_url, owner, "/v1/collection.create", {"org": org, "namespace": shared})
    everyone = {"org": org, "namespace": shared, "subject": "everyone", "role": "viewer"}
    _ok(control_plane_url, owner, "/v1/grants.create", everyone)
    acl_change_adopted()
    asked = {"org": org, "namespace": home, "question": QUESTION, "namespaces": [shared]}
    op = _op(control_plane_url, asker, asked)
    assert op.status_code == 200, op.text[:400]
    streamed = _checked(
        _chat(control_plane_url, asker, home, {"namespaces": [shared]}, stream=True)
    )
    for surface, body in (("op", op.json()), ("stream", streamed)):
        echo = (body.get("namespaces_read"), body.get("namespaces_unread_count"))
        assert echo == ([home, shared], 0), f"{surface}: {body}"
