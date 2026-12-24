"""A bot's write derived from a restricted read, over HTTP: it is stored in the target's
derived shadow with its label, served under the target's name only to a reader of every
namespace it came from, read back by a follow-up call that names the target, and named
`<target>~derived` by no answer of HTTP or MCP. A later write that read or cites it
carries its label on; a citation spelled with the shadow's name is refused; another org
with the same names reads none of it (docs/architecture/labels.md).

Skips without LOOM_BASE_URL and LOOM_CH_HOST. The ClickHouse reads of where a row is
stored skip under the Postgres authority, whose heads live in Postgres.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

SHADOW = "~derived"
VALUE = "The r1 incident review names three follow-ups for the platform team."


@dataclass
class World:
    """One org with a restricted namespace `r1` (and `r2`), a target `c` and a second
    target `d`, each name tagged so runs never share them."""

    base: str
    org: str
    r1: str
    r2: str
    c: str
    d: str
    mint: Any

    def token(self, *namespaces: str, role: str = "writer", subject: str = "") -> str:
        name = subject or f"sa:label-{uuid.uuid4().hex[:6]}"
        return str(self.mint(org=self.org, namespaces=list(namespaces), roles=[role], subject=name))

    def post(self, token: str, op: str, body: dict[str, Any], run: str = "") -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        with httpx.Client(base_url=self.base, timeout=60.0) as c:
            r = c.post(f"/v1/{op}", json={"org": self.org, **body}, headers=headers)
        # No answer that serves names a shadow; a refusal may quote the reserved form.
        if r.status_code < 300:
            assert SHADOW not in r.text, f"{op} named a shadow: {r.text[:400]}"
        return r

    def ok(self, token: str, op: str, body: dict[str, Any], run: str = "") -> dict[str, Any]:
        r = self.post(token, op, body, run)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def mcp(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """The result of a `tools/call` of `loom_op` for `op`."""
        call = {"name": "loom_op", "arguments": {"op": op, "arguments": {"org": self.org, **body}}}
        with httpx.Client(base_url=self.base, timeout=60.0) as c:
            r = c.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
                headers={"Authorization": f"Bearer {token}"},
            )
        assert r.status_code == 200, r.text[:400]
        result: dict[str, Any] = r.json()["result"]
        assert result.get("isError") is not True, result
        assert SHADOW not in json.dumps(result), f"{op} over MCP named a shadow"
        return result

    def begin(self, token: str, agent: str) -> str:
        run = f"run-{uuid.uuid4().hex[:10]}"
        self.ok(
            token,
            "run.begin",
            {"namespace": self.c, "agent": agent, "run_id": run, "goal": "summarise"},
        )
        return run

    def set(self, token: str, ns: str, key: str, run: str = "", **extra: Any) -> dict[str, Any]:
        body = {"namespace": ns, "agent": "x", "memory_key": key, "value": VALUE, **extra}
        return self.ok(token, "memory.set", body, run)

    def get(self, token: str, ns: str, key: str, run: str = "") -> dict[str, Any]:
        return self.ok(token, "memory.get", {"namespace": ns, "agent": "x", "memory_key": key}, run)

    def listed(self, token: str, ns: str) -> dict[str, dict[str, Any]]:
        out = self.ok(token, "memory.list", {"namespace": ns, "agent": "x"})
        return {str(e["memory_key"]): e for e in out.get("entries", [])}


@pytest.fixture
def world(control_plane_url: str, mint_test_token: Any) -> World:
    tag = uuid.uuid4().hex[:6]
    return World(
        control_plane_url,
        unique_org("label-shadow"),
        f"r1-{tag}",
        f"r2-{tag}",
        f"c-{tag}",
        f"d-{tag}",
        mint_test_token,
    )


def _postgres(base: str) -> bool:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.get("/health").json().get("storage_authority") == "postgres"


def _stored(ch_client: Any, org: str, ns: str, key: str) -> list[tuple[Any, ...]]:
    """The live row of `key` in `ns`: its value, label set id and entries."""
    return list(
        ch_client.query(
            "SELECT value, label_set_id, input_namespaces FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND memory_key = {key:String} AND tombstoned_at IS NULL",
            parameters={"org": org, "ns": ns, "key": key},
        ).result_rows
    )


def _summary(w: World) -> tuple[str, str]:
    """Bot x reads `r1` under a run and writes `summary` into `c` under it: the row is
    stored apart, labelled `[r1]`. Returns the bot's token and the run."""
    x = w.token(w.r1, w.c, w.d, subject=f"sa:x-{uuid.uuid4().hex[:6]}")
    w.set(x, w.r1, "incident")
    run = w.begin(x, "x")
    assert w.get(x, w.r1, "incident", run)["found"] is True
    out = w.set(x, w.c, "summary", run)
    assert (out["label_checked"], out["input_namespaces"]) == (True, [w.r1]), out
    return x, run


@pytest.mark.slow
def test_a_write_from_a_restricted_read_is_served_only_to_readers_of_both(
    world: World, ch_client: Any
) -> None:
    w = world
    x, run = _summary(w)
    if not _postgres(w.base):
        [(value, set_id, entries)] = _stored(ch_client, w.org, f"{w.c}{SHADOW}", "summary")
        assert (value, set_id != 0, list(entries)) == (VALUE, True, [f"{w.r1}#0"])
        assert _stored(ch_client, w.org, w.c, "summary") == []

    both = w.token(w.c, w.r1, role="viewer")
    entry = w.listed(both, w.c)["summary"]
    assert entry["namespace"] == w.c
    # A follow-up call naming the namespace the list answered reads the same row.
    got = w.get(both, entry["namespace"], "summary")
    assert (got["found"], got["namespace"], got["value"]) == (True, w.c, VALUE)

    def searched() -> bool:
        out = w.ok(both, "memory.search", {"namespace": w.c, "query": "incident review follow-ups"})
        hits = [h for h in out.get("results", []) if h.get("memory_key") == "summary"]
        return bool(hits) and all(h.get("namespace") == w.c for h in hits)

    wait_until(searched, max_wait=60.0, description="the labelled row searchable under c")

    only_c = w.token(w.c, role="viewer")
    assert "summary" not in w.listed(only_c, w.c)
    assert w.get(only_c, w.c, "summary")["found"] is False
    out = w.ok(only_c, "memory.search", {"namespace": w.c, "query": "incident review follow-ups"})
    assert all(h.get("memory_key") != "summary" for h in out.get("results", []))
    assert "label" not in json.dumps((out.get("coverage") or {}).get("withheld") or {})

    # The same write citing the run from a fresh run carries the same label.
    fresh = w.begin(x, "x")
    out = w.set(x, w.c, "cited", fresh, derived_from_run=run)
    assert (out["label_checked"], out["input_namespaces"]) == (True, [w.r1])
    # A write into r1 itself is stored there, unlabelled.
    out = w.set(x, w.r1, "own", run)
    assert out["input_namespaces"] == []
    if not _postgres(w.base):
        [(_, set_id, _)] = _stored(ch_client, w.org, w.r1, "own")
        assert set_id == 0


@pytest.mark.slow
def test_a_read_or_citation_of_a_labelled_row_carries_its_label(world: World) -> None:
    w = world
    _summary(w)
    y = w.token(w.c, w.r1, w.d, subject=f"sa:y-{uuid.uuid4().hex[:6]}")
    run = w.begin(y, "x")
    assert w.get(y, w.c, "summary", run)["found"] is True
    assert set(w.set(y, w.c, "again", run)["input_namespaces"]) == {w.r1}
    assert set(w.set(y, w.d, "onward", run)["input_namespaces"]) == {w.c, w.r1}

    # A citation of the row by the name it was served under carries the same label.
    fresh = w.begin(y, "x")
    cited = w.set(y, w.d, "cited", fresh, derived_from=[f"memory:{w.c}/summary"])
    assert set(cited["input_namespaces"]) == {w.c, w.r1}
    refused = w.post(
        y,
        "memory.set",
        {
            "namespace": w.d,
            "agent": "x",
            "memory_key": "refused",
            "value": VALUE,
            "derived_from": [f"memory:{w.c}{SHADOW}/summary"],
        },
        fresh,
    )
    assert refused.status_code == 422 and "label_shadow" in refused.text, refused.text[:300]
    assert w.get(y, w.d, "refused")["found"] is False


@pytest.mark.slow
def test_a_row_of_two_restricted_namespaces_needs_both(world: World) -> None:
    w = world
    x = w.token(w.r1, w.r2, w.c)
    w.set(x, w.r1, "one")
    w.set(x, w.r2, "two")
    run = w.begin(x, "x")
    w.get(x, w.r1, "one", run)
    w.get(x, w.r2, "two", run)
    assert set(w.set(x, w.c, "joined", run)["input_namespaces"]) == {w.r1, w.r2}
    assert "joined" in w.listed(w.token(w.c, w.r1, w.r2, role="viewer"), w.c)
    assert "joined" not in w.listed(w.token(w.c, w.r1, role="viewer"), w.c)
    outline = w.ok(w.token(w.c, w.r1, w.r2, role="viewer"), "memory.outline", {"namespace": w.c})
    assert SHADOW not in json.dumps(outline)


@pytest.mark.slow
def test_no_answer_names_a_shadow(world: World) -> None:
    """The reads of each family serve the labelled rows under the target's name, over HTTP
    and over MCP: the memory reads (keyed, bulk, listed, searched, dated), `loom.search`,
    a context pack, and the knowledge reads of a labelled document, which a keyed
    `knowledge.get` of the target answers as missing; an admin's snapshot and export of the
    target name no shadow either. The answer is rewritten once at the transport for every
    op (`label_scope.present_answer`), so one op of each family stands for its family."""
    w = world
    x, run = _summary(w)
    out = w.ok(
        x,
        "knowledge.upsert",
        {"namespace": w.c, "source_uri": "notes/review.md", "title": "Review", "content": VALUE},
        run,
    )
    assert out.get("input_namespaces") == [w.r1], out
    both = w.token(w.c, w.r1, role="viewer")
    at = {"namespace": w.c, "agent": "x"}
    reads = {
        "memory.list": at,
        "memory.get": {**at, "memory_key": "summary"},
        "memory.bulk_get": {**at, "memory_keys": ["summary"]},
        "memory.history": {**at, "memory_key": "summary"},
        "memory.timeline": {**at, "top_k": 10},
        "memory.search": {**at, "query": "incident review"},
        "search.query": {"namespace": w.c, "query": "incident review follow-ups"},
        "context.pack": {**at, "query": "incident review follow-ups"},
        "knowledge.list": {"namespace": w.c},
        "knowledge.get": {"namespace": w.c, "source_uri": "notes/review.md"},
        "knowledge.search": {"namespace": w.c, "query": "incident review follow-ups"},
    }
    for op, body in reads.items():
        w.ok(both, op, body)
        w.mcp(both, op, body)
    # The bulk read answers the key with the row the keyed read serves.
    bulk = w.ok(both, "memory.bulk_get", reads["memory.bulk_get"])["results"]["summary"]
    assert (bulk["value"], bulk["namespace"]) == (VALUE, w.c), bulk
    admin = w.token(w.c, w.r1, role="admin")
    w.ok(admin, "namespace.snapshot", {"namespace": w.c})
    export = {"scope_type": "namespace", "scope_value": w.c, "requester": "label-test"}
    w.ok(admin, "erasure.export", export)
    listed = w.ok(both, "knowledge.list", {"namespace": w.c})
    docs = [d for d in listed.get("rows", []) if d.get("source_uri") == "notes/review.md"]
    assert [d.get("namespace") for d in docs] == [w.c], listed
    # A keyed get reads the target's own document alone: the labelled one is served by
    # search and list.
    got = w.ok(both, "knowledge.get", {"namespace": w.c, "source_uri": "notes/review.md"})
    assert got.get("found") is False, got

    def searched() -> bool:
        out = w.ok(both, "knowledge.search", reads["knowledge.search"])
        hits = [h for h in out.get("results", []) if h.get("source_uri") == "notes/review.md"]
        return bool(hits) and all(h.get("namespace") in ("", w.c) for h in hits)

    wait_until(searched, max_wait=60.0, description="the labelled document searchable under c")


@pytest.mark.slow
def test_another_org_reads_none_of_an_orgs_shadow(
    world: World, control_plane_url: str, mint_test_token: Any
) -> None:
    w = world
    _summary(w)
    other = World(
        control_plane_url, unique_org("label-other"), w.r1, w.r2, w.c, w.d, mint_test_token
    )
    reader = other.token(w.c, w.r1, role="viewer")
    assert "summary" not in other.listed(reader, w.c)
    assert other.get(reader, w.c, "summary")["found"] is False
    named = other.post(
        reader, "memory.get", {"namespace": f"{w.c}{SHADOW}", "memory_key": "summary"}
    )
    assert named.status_code >= 400 and VALUE not in named.text, named.text[:300]
