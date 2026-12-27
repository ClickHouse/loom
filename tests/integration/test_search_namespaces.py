"""`search.query` over a named set of namespaces: every section reads the names the
caller may read; the others, unreadable or unknown alike, are only counted in
`namespaces_unread_count`, and two requests that differ only in those names answer
alike, neither naming one in its answer or in a statement it ran (`system.query_log`).

Telling an unreadable name from a readable one needs a server that checks bearers
(`LOOM_AUTH_REQUIRED=true`); with auth off every name is readable and the cases that
need a refusal skip.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._op_timing import statements_by_call
from tests.integration._resources import auth_on, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60.0
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return r


def _answered(out: dict[str, Any]) -> dict[str, Any]:
    """What two answers that read the same namespaces must share: each section's hits in
    order, the coverage legs without the time each took, and the unread count. A
    section's own counters and timings, and what the first search left for the second to
    read, may differ."""
    hits = {
        name: [(h.get("namespace"), h.get("ref") or h.get("memory_key")) for h in section]
        for name in ("memory", "knowledge", "profile", "conversations")
        if (section := (out.get(name) or {}).get("results"))
    }
    legs = [{k: v for k, v in leg.items() if k != "ms"} for leg in out["coverage"]["legs"]]
    return {
        "hits": hits,
        "legs": legs,
        "complete": out["coverage"].get("complete"),
        "unread": out.get("namespaces_unread_count"),
    }


async def test_a_named_set_reads_the_readable_names_and_counts_the_rest(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when a section reads a name the caller cannot read, when an unreadable or
    unknown name is named in the answer or in the text of a statement the search ran,
    or when the answer tells the two apart."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org, tag = unique_org("named-set"), uuid.uuid4().hex[:6]
    kb, shared, restricted, other = (f"{n}-{tag}" for n in ("kb", "shared", "restricted", "other"))
    writer = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="named-writer")
    reader = mint_test_token(
        org=org, namespaces=[kb, shared], roles=["viewer"], subject="named-reader"
    )
    for ns in (kb, shared, restricted, other):
        _post(
            control_plane_url,
            writer,
            "memory.set",
            {
                "org": org,
                "namespace": ns,
                "agent": "a",
                "memory_key": f"policy-{ns}",
                "value": f"The retry budget in {ns} is four attempts",
            },
        )

    def search(names: list[str]) -> tuple[dict[str, Any], str]:
        """The answer, and the request id its statements are tagged with."""
        body = {
            "org": org,
            "namespace": kb,
            "query": "retry budget attempts",
            "namespaces": names,
            "coverage": "full",
        }
        r = _post(control_plane_url, reader, "search.query", body)
        return dict(r.json()), r.headers["X-Request-Id"]

    def both_found() -> tuple[dict[str, Any], str] | None:
        out, request_id = search([kb, shared, restricted, f"no-such-{tag}"])
        found = {h.get("namespace") or kb for h in out["memory"]["results"]}
        return (out, request_id) if found == {kb, shared} else None

    out, first = wait_until(both_found, max_wait=30.0, description="both readable rows")
    assert out["namespaces_unread_count"] == 2
    again, second = search([kb, shared, other, f"missing-{tag}"])
    assert _answered(again) == _answered(out)
    unread = (restricted, f"no-such-{tag}", other, f"missing-{tag}")
    assert [name for name in unread if name in str(out) or name in str(again)] == []
    ran = statements_by_call(ch_client, "search.query", [first, second])
    assert all(ran.values()), "each search runs statements under its request's tag"
    texts = [statement.query for statements in ran.values() for statement in statements]
    assert [name for name in unread if any(name in text for text in texts)] == []


async def test_a_named_set_leaves_out_the_addressed_namespace_unless_listed(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the addressed namespace joins a named set that leaves it out."""
    org, tag = unique_org("named-home"), uuid.uuid4().hex[:6]
    home, kb = f"home-{tag}", f"kb-{tag}"
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="named-home")
    for ns in (home, kb):
        body = {
            "org": org,
            "namespace": ns,
            "agent": "a",
            "memory_key": f"note-{ns}",
            "value": f"The deploy freeze in {ns} starts on Friday",
        }
        _post(control_plane_url, token, "memory.set", body)

    def kb_found() -> dict[str, Any] | None:
        body = {"org": org, "namespace": home, "query": "deploy freeze", "namespaces": [kb]}
        out = dict(_post(control_plane_url, token, "search.query", body).json())
        return out if out["memory"]["results"] else None

    out = wait_until(kb_found, max_wait=30.0, description="the listed namespace's row")
    assert {h["memory_key"] for h in out["memory"]["results"]} == {f"note-{kb}"}
    assert out["namespaces_unread_count"] == 0


async def test_a_named_set_names_the_namespaces_its_vector_search_ended_before(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the memory leg of a named search reads `searched` although the vector
    search of the question ended at its first name, or names no namespace it ended
    before."""
    org, tag = unique_org("named-tier"), uuid.uuid4().hex[:6]
    first, later = f"first-{tag}", f"later-{tag}"
    token = mint_test_token(org=org, namespaces=["*"], roles=["viewer"], subject="named-tier")
    # The question is the row's own text, so the first name's best match is past the stop.
    question = "The cache warm-up takes nine minutes"
    for ns in (first, later):
        body = {
            "org": org,
            "namespace": ns,
            "agent": "a",
            "memory_key": f"note-{ns}",
            "value": question,
            # A seed from outside Loom: with auth on, a bot's write declares where its
            # content comes from.
            "labels": [],
        }
        # Each row under a token of its own: a write is a read of its namespace, and
        # `labels: []` after a read of another namespace is refused.
        seeder = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject=f"seed-{ns}")
        _post(control_plane_url, seeder, "memory.set", body)

    def memory_leg(out: dict[str, Any]) -> dict[str, Any]:
        return next(leg for leg in out["coverage"]["legs"] if leg["leg"] == "memory")

    def ended_at_the_first() -> dict[str, Any] | None:
        body = {
            "org": org,
            "namespace": first,
            "query": question,
            "namespaces": [first, later],
            "coverage": "full",
        }
        out = dict(_post(control_plane_url, token, "search.query", body).json())
        return out if memory_leg(out)["state"] == "partial" else None

    out = wait_until(ended_at_the_first, max_wait=30.0, description="the first name's match")
    leg = memory_leg(out)
    assert (leg["state"], leg["reason"], leg["namespaces"]) == ("partial", "tier_stop", [later])
    assert out["coverage"]["complete"] is False
    assert out["memory"]["namespaces_searched"] == [first, later]
    assert f"note-{first}" in {h["memory_key"] for h in out["memory"]["results"]}
    assert out["namespaces_unread_count"] == 0
