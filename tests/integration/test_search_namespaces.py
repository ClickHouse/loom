"""`search.query` over a named set of namespaces: every section reads the names the
caller may read; the others, unreadable or unknown alike, are only counted in
`namespaces_unread_count`, and two requests that differ only in those names answer
alike, neither naming one in its answer nor in a content query (`system.query_log`).
The memory section reads every readable name, where the fan-out of a scoped token that
names none ends its vector search of the question at a tier and says so on its leg.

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


def _seed(url: str, mint_test_token: Any, org: str, ns: str, key: str, value: str) -> None:
    """Write each sample under its own identity. A write records a read, after
    which a bot cannot declare an external source in a different namespace."""
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject=f"seed-{ns}")
    _post(
        url,
        writer,
        "memory.set",
        {
            "org": org,
            "namespace": ns,
            "agent": "a",
            "memory_key": key,
            "value": value,
            "labels": [],
        },
    )


@pytest.mark.parametrize("explain", [False, True])
async def test_a_named_set_reads_the_readable_names_and_counts_the_rest(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, explain: bool
) -> None:
    """Fails when a section reads a name the caller cannot read, when an unreadable or
    unknown name appears in the answer or in a query beyond the access check,
    or when the answer tells the two apart."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org, tag = unique_org("named-set"), uuid.uuid4().hex[:6]
    kb, shared, restricted, other = (f"{n}-{tag}" for n in ("kb", "shared", "restricted", "other"))
    reader = mint_test_token(
        org=org, namespaces=[kb, shared], roles=["viewer"], subject="named-reader"
    )
    for ns in (kb, shared, restricted, other):
        _seed(
            control_plane_url,
            mint_test_token,
            org,
            ns,
            f"policy-{ns}",
            f"The retry budget in {ns} is four attempts",
        )

    def search(names: list[str]) -> tuple[dict[str, Any], str]:
        """The answer, and the request id its statements are tagged with."""
        body = {
            "org": org,
            "namespace": kb,
            "query": "retry budget attempts",
            "namespaces": names,
            "coverage": "full",
            "explain": explain,
        }
        r = _post(control_plane_url, reader, "search.query", body)
        return dict(r.json()), r.headers["X-Request-Id"]

    def both_found() -> tuple[dict[str, Any], str] | None:
        out, request_id = search([kb, shared, restricted, f"no-such-{tag}"])
        found = {h.get("namespace") or kb for h in out["memory"]["results"]}
        if found == {kb, shared}:
            return out, request_id
        # A leading answer from home can hold back the other readable hit.
        # The explanation must show both rows.
        if (
            not explain
            and found == {kb}
            and _memory_leg(out).get("held_back")
            == {
                "count": 1,
                "reason": "home_fact_leads",
            }
        ):
            return out, request_id
        return None

    out, first = wait_until(both_found, max_wait=30.0, description="both readable rows")
    assert out["namespaces_unread_count"] == 2
    again, second = search([kb, shared, other, f"missing-{tag}"])
    assert _answered(again) == _answered(out)
    unread = (restricted, f"no-such-{tag}", other, f"missing-{tag}")
    assert [name for name in unread if name in str(out) or name in str(again)] == []
    ran = statements_by_call(ch_client, "search.query", [first, second])
    for statements in ran.values():
        # A caller can gain access through a grant. Only the lookup of the
        # caller's role can name a namespace the search must leave out.
        texts = [
            s.query
            for s in statements
            if not (s.kind == "Select" and s.tables == {"loom.namespace_grants"})
        ]
        assert texts, "each search runs statements beyond its grant checks"
        assert [name for name in unread if any(name in text for text in texts)] == []


async def test_a_named_set_leaves_out_the_addressed_namespace_unless_listed(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the addressed namespace joins a named set that leaves it out."""
    org, tag = unique_org("named-home"), uuid.uuid4().hex[:6]
    home, kb = f"home-{tag}", f"kb-{tag}"
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="named-home")
    for ns in (home, kb):
        _seed(
            control_plane_url,
            mint_test_token,
            org,
            ns,
            f"note-{ns}",
            f"The deploy freeze in {ns} starts on Friday",
        )

    def kb_found() -> dict[str, Any] | None:
        body = {"org": org, "namespace": home, "query": "deploy freeze", "namespaces": [kb]}
        out = dict(_post(control_plane_url, token, "search.query", body).json())
        return out if out["memory"]["results"] else None

    out = wait_until(kb_found, max_wait=30.0, description="the listed namespace's row")
    assert {h["memory_key"] for h in out["memory"]["results"]} == {f"note-{kb}"}
    assert out["namespaces_unread_count"] == 0


def _scoped_token(org: str, *namespaces: str) -> str:
    """A scoped token that reads `namespaces` as a viewer: their order is its priority."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject="tier-reader",
        org=org,
        namespaces=list(namespaces),
        roles=[],
        ns_roles=dict.fromkeys(namespaces, "viewer"),
        ttl_seconds=600,
    )


def _memory_leg(out: dict[str, Any]) -> dict[str, Any]:
    return next(leg for leg in out["coverage"]["legs"] if leg["leg"] == "memory")


async def test_a_scoped_tokens_search_names_the_namespaces_its_vector_search_ended_before(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the memory leg of a scoped token's search reads `searched` although the
    vector search of the question ended at the token's first namespace, or names no
    namespace it ended before; and when the same token's search that names both
    namespaces ends before the second, or reports a tier stop."""
    org, tag = unique_org("token-tier"), uuid.uuid4().hex[:6]
    first, later = f"first-{tag}", f"later-{tag}"
    for ns in (first, later):
        # Each namespace's own sentence. One text in both would be served once.
        _seed(
            control_plane_url,
            mint_test_token,
            org,
            ns,
            f"note-{ns}",
            f"The cache warm-up in {ns} takes nine minutes",
        )
    token = _scoped_token(org, first, later)
    # The question is the first row's own text, so that row's match is past the stop.
    asked = {
        "org": org,
        "namespace": first,
        "query": f"The cache warm-up in {first} takes nine minutes",
        "coverage": "full",
    }
    fan_out = {**asked, "namespace_scope": "all_mine"}

    def ended_at_the_first() -> dict[str, Any] | None:
        out = dict(_post(control_plane_url, token, "search.query", fan_out).json())
        return out if _memory_leg(out)["state"] == "partial" else None

    out = wait_until(ended_at_the_first, max_wait=30.0, description="the first row's match")
    leg = _memory_leg(out)
    assert (leg["state"], leg["reason"], leg["namespaces"]) == ("partial", "tier_stop", [later])
    assert out["coverage"]["complete"] is False
    assert out["memory"]["namespaces_searched"] == [first, later]
    assert f"note-{first}" in {h["memory_key"] for h in out["memory"]["results"]}

    found = dict(_post(control_plane_url, token, "memory.search", fan_out).json())
    leg = _memory_leg(found)
    assert (leg["state"], leg["reason"], leg["namespaces"]) == ("partial", "tier_stop", [later])
    assert found["coverage"]["complete"] is False

    def both_read() -> dict[str, Any] | None:
        # `explain` serves every hit, the ones a leading answer holds back too.
        body = {**asked, "namespaces": [first, later], "explain": True}
        out = dict(_post(control_plane_url, token, "search.query", body).json())
        served = {h["memory_key"] for h in out["memory"]["results"]}
        return out if {f"note-{first}", f"note-{later}"} <= served else None

    named = wait_until(both_read, max_wait=30.0, description="the row of each name")
    leg = _memory_leg(named)
    assert (leg["state"], leg.get("reason")) == ("searched", None)
    assert named["namespaces_unread_count"] == 0
