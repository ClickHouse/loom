"""`search.query` over a named set of namespaces: every section reads the names the
caller may read, the memory section in the request's order and no further than a close
match; the others, unreadable or unknown alike, are only counted in
`namespaces_unread_count`, and two requests that differ only in those names answer
alike, neither naming one in its answer. Each name is checked as a read of its own: the
grant lookup of that check is the one statement of a search that names an unread name
(`system.query_log`).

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


def _seed(url: str, mint: Any, org: str, ns: str, key: str, value: str) -> None:
    """Memory `key` of `ns`, written by a token minted for that namespace: a bot whose run
    read one namespace cannot declare its write to the next as content from outside Loom."""
    writer = mint(org=org, namespaces=[ns], roles=["writer"], subject=f"named-writer-{ns}")
    row = {"org": org, "namespace": ns, "agent": "a", "memory_key": key, "value": value}
    # `labels: []`: the writer read nothing, so its text is from outside Loom.
    _post(url, writer, "memory.set", {**row, "labels": []})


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
    # `tier` is a time too: `cold` once a statement of the leg took long enough.
    timed = ("ms", "tier")
    legs = [{k: v for k, v in leg.items() if k not in timed} for leg in out["coverage"]["legs"]]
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
    unknown name is named in the answer or in the text of a statement the search ran
    other than its read check's grant lookup, or when the answer tells the two apart."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org, tag = unique_org("named-set"), uuid.uuid4().hex[:6]
    kb, shared, restricted, other = (f"{n}-{tag}" for n in ("kb", "shared", "restricted", "other"))
    reader = mint_test_token(
        org=org, namespaces=[kb, shared], roles=["viewer"], subject="named-reader"
    )
    for ns in (kb, shared, restricted, other):
        value = f"The retry budget in {ns} is four attempts"
        _seed(control_plane_url, mint_test_token, org, ns, f"policy-{ns}", value)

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

    def memory_of(out: dict[str, Any]) -> set[str]:
        """The namespaces of the answer's memory hits."""
        return {h.get("namespace") or kb for h in out["memory"]["results"]}

    unknown, missing = f"no-such-{tag}", f"missing-{tag}"
    unread = (restricted, unknown, other, missing)
    # The memory section reads the names in the request's order, and a close match in the
    # first ends it before the second: each readable name leads a search, which serves
    # that name's row.
    orders = ((kb, shared), (shared, kb))
    for first, second in orders:
        names = [first, second, restricted, unknown]
        wait_until(
            lambda names=names, first=first: first in memory_of(search(names)[0]),
            max_wait=30.0,
            description=f"the row of {first}",
        )
    requests: list[str] = []
    for first, second in orders:
        out, asked = search([first, second, restricted, unknown])
        assert first in memory_of(out), out["memory"]
        assert memory_of(out) <= {kb, shared}, out["memory"]
        assert out["namespaces_unread_count"] == 2
        again, asked_again = search([first, second, other, missing])
        assert _answered(again) == _answered(out)
        assert [name for name in unread if name in str(out) or name in str(again)] == []
        requests += [asked, asked_again]
    ran = statements_by_call(ch_client, "search.query", requests)
    assert all(ran.values()), "each search runs statements under its request's tag"
    # Each name is checked as a read of its own, and that check's grant lookup names it:
    # a statement that names a namespace the search leaves unread reads the grants alone.
    named = [
        statement
        for statements in ran.values()
        for statement in statements
        if any(name in statement.query for name in unread)
    ]
    assert [s.query for s in named if s.tables != {"loom.namespace_grants"}] == []


async def test_a_named_set_leaves_out_the_addressed_namespace_unless_listed(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the addressed namespace joins a named set that leaves it out."""
    org, tag = unique_org("named-home"), uuid.uuid4().hex[:6]
    home, kb = f"home-{tag}", f"kb-{tag}"
    token = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="named-home")
    for ns in (home, kb):
        value = f"The deploy freeze in {ns} starts on Friday"
        _seed(control_plane_url, mint_test_token, org, ns, f"note-{ns}", value)

    def kb_found() -> dict[str, Any] | None:
        body = {"org": org, "namespace": home, "query": "deploy freeze", "namespaces": [kb]}
        out = dict(_post(control_plane_url, token, "search.query", body).json())
        return out if out["memory"]["results"] else None

    out = wait_until(kb_found, max_wait=30.0, description="the listed namespace's row")
    assert {h["memory_key"] for h in out["memory"]["results"]} == {f"note-{kb}"}
    assert out["namespaces_unread_count"] == 0
