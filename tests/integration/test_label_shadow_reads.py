"""A bot's write derived from a restricted read, over HTTP: it is stored in the target's
derived shadow with its label, served under the target's name only to a reader of every
namespace it came from, read back by a follow-up call that names the target, named
`<target>~derived` by no answer of HTTP or MCP, and its document's hits carry the audience
label `labelled` (docs/architecture/security.md#result-labels). A later write that read,
searched or cites it carries its label on; a citation spelled with the shadow's name is
refused; a parked page withholds it from a reader who does not hold one of the namespaces
it came from, whether that reader lost one or sent another's handle; another org with the
same names reads none of it; a key the target holds locked takes no labelled write;
`memory.copy_to` and `memory.cross_promote` refuse to copy it into another namespace, whose
reads check no label; and `memory.promote` refuses to copy it to the shared layer, which
carries no label (docs/architecture/labels.md).

Skips without LOOM_BASE_URL and LOOM_CH_HOST. The ClickHouse reads of where a row is
stored skip under the Postgres authority, whose heads live in Postgres. The search and
parked page cases skip on a server that does not check bearers, where a run records none
of its reads.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import auth_on_sync, unique_org

SHADOW = "~derived"
VALUE = "The r1 incident review names three follow-ups for the platform team."
OWN_VALUE = "The platform team tracks each incident review follow-up on one board."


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


def _summary(w: World, value: str = VALUE) -> tuple[str, str]:
    """Bot x reads `r1` under a run and writes `summary` (`value`) into `c` under it: the
    row is stored apart, labelled `[r1]`. Returns the bot's token and the run."""
    x = w.token(w.r1, w.c, w.d, subject=f"sa:x-{uuid.uuid4().hex[:6]}")
    w.set(x, w.r1, "incident")
    run = w.begin(x, "x")
    assert w.get(x, w.r1, "incident", run)["found"] is True
    out = w.set(x, w.c, "summary", run, value=value)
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


def _recorded(w: World) -> None:
    """A run records what it read only on a server that checks bearers
    (`run_reads.recorded_writer`); CI names these cases in its auth-on steps."""
    if not auth_on_sync(w.base):
        pytest.skip("a run records what it read only where the server checks bearers")


# A ticket number the labelled row holds: memory.ask's identifier lookup reads the row
# for it, and its ranked search can serve the row too.
TICKET = "117831"
_ASKED = {"query": TICKET, "llm_cache": False}


@pytest.mark.slow
@pytest.mark.parametrize("op", ["memory.search", "memory.search_trace", "memory.ask"])
def test_a_search_that_serves_a_labelled_row_labels_its_runs_next_write(
    world: World, op: str
) -> None:
    """A bot's search of the target serves the row stored in its shadow, and the run it
    searched under records the row's label: the run's next write, into another namespace,
    is labelled with the namespace the row came from. memory.ask is asked for a ticket
    number the row holds, which its identifier lookup reads and its ranked search can
    serve too: the run records the row's label whichever of them serves it."""
    w = world
    _recorded(w)
    x, _ = _summary(w, f"{VALUE} It is tracked as ticket {TICKET}.")
    run = w.begin(x, "x")
    asked = _ASKED if op == "memory.ask" else {"query": "incident review follow-ups"}

    def served() -> bool:
        out = w.ok(x, op, {"namespace": w.c, **asked}, run)
        return any(h.get("memory_key") == "summary" for h in out.get("results", []))

    wait_until(served, max_wait=60.0, description=f"{op} serves the labelled row")
    out = w.set(x, w.d, "after-search", run, value="The platform team owns the follow-ups.")
    assert w.r1 in out["input_namespaces"], out


# A memory search whose first page holds the target's own rows and whose tail holds the
# labelled one, which says more than the question.
PAGED = "incident review follow-ups"


@pytest.mark.slow
def test_a_parked_memory_page_serves_a_labelled_row_only_to_a_reader_of_its_label(
    world: World,
) -> None:
    """A reader of `c` and `r1` pages a search of `c` whose tail holds the row labelled
    `[r1]`. A reader of `c` alone who sends the page's handle is served the rest of the
    tail and none of that row; the reader of both is served it, and the run it read the
    page under records its label."""
    w = world
    _recorded(w)
    _summary(w)
    plain = w.token(w.c)
    for name in ("alpha", "bravo", "charlie"):
        w.set(plain, w.c, f"plain-{name}", value=f"{PAGED}: {name}")
    reader = w.token(w.c, w.r1, w.d, subject=f"sa:a-{uuid.uuid4().hex[:6]}")
    other = w.token(w.c, role="viewer")
    body: dict[str, Any] = {"namespace": w.c, "query": PAGED, "min_similarity": 0}

    def keys(out: dict[str, Any]) -> list[str]:
        return [str(h.get("memory_key")) for h in out.get("results", [])]

    plains = {f"plain-{name}" for name in ("alpha", "bravo", "charlie")}

    def ranked() -> list[str] | None:
        order = keys(w.ok(reader, "memory.search", {**body, "top_k": 20}))
        return order if {"summary", *plains} <= set(order) else None

    order = wait_until(ranked, max_wait=60.0, description="every row is searchable")
    assert order is not None and order.index("summary") >= 2, order
    first = w.ok(reader, "memory.search", {**body, "top_k": 2, "paging": True})
    assert "summary" not in keys(first) and first.get("next_page"), first
    page = {**body, "top_k": 20, "page": first["next_page"]}

    def read(token: str, run: str = "") -> dict[str, Any] | None:
        # The tail is parked by an insert a read just after it may not find yet.
        out = w.ok(token, "memory.search", page, run)
        return None if out.get("abstain_code") == "page_expired" else out

    withheld = wait_until(lambda: read(other), max_wait=30.0, description="the page is parked")
    assert withheld is not None and "summary" not in keys(withheld), withheld
    # The plain rows the first page left out are in the tail, which the reader of c alone
    # is served.
    rest = plains - set(keys(first))
    assert rest and rest <= set(keys(withheld)), (keys(first), withheld)
    run = w.begin(reader, "x")
    served = read(reader, run)
    assert served is not None and "summary" in keys(served), served
    out = w.set(reader, w.d, "after-page", run, value="The platform team owns the follow-ups.")
    assert w.r1 in out["input_namespaces"], out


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
def test_a_labelled_row_is_not_promoted_to_the_shared_layer(world: World) -> None:
    """The shared layer carries no label, so a promoted copy would serve the row to every
    reader of the target: the promotion answers the copy paths' code and the shared layer
    holds no copy."""
    w = world
    _summary(w)
    admin = w.token(w.c, w.r1, role="admin")
    refused = w.post(
        admin, "memory.promote", {"namespace": w.c, "agent": "x", "memory_key": "summary"}
    )
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["code"] == "LABELLED_COPY_REFUSED"
    shared = w.ok(
        w.token(w.c, role="viewer"),
        "memory.search",
        {"namespace": w.c, "query": "incident review follow-ups", "scope": "shared"},
    )
    assert all(h.get("memory_key") != "summary" for h in shared.get("results", []))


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
def test_a_locked_key_of_the_target_takes_no_labelled_write(world: World, ch_client: Any) -> None:
    """A reader of both namespaces would be served the labelled row in place of the
    target's locked one: the write is refused as the same write unlabelled is, and nothing
    is stored apart."""
    w = world
    x = w.token(w.r1, w.c, subject=f"sa:x-{uuid.uuid4().hex[:6]}")
    w.set(x, w.r1, "incident")
    w.set(x, w.c, "held")
    lock = {"namespace": w.c, "agent": "x", "memory_key": "held", "reason": "kept as written"}
    assert w.ok(x, "memory.lock", lock)["locked"] is True
    run = w.begin(x, "x")
    assert w.get(x, w.r1, "incident", run)["found"] is True
    changed = {"namespace": w.c, "agent": "x", "memory_key": "held", "value": "A new summary."}
    refused = w.post(x, "memory.set", changed, run)
    assert refused.status_code == 423, refused.text[:300]
    assert refused.json()["detail"]["code"] == "LOCKED"
    # The same run's write to a key the target does not hold is stored apart.
    fresh = w.set(x, w.c, "fresh", run, value="The r1 review moved the release to Thursday.")
    assert fresh["input_namespaces"] == [w.r1], fresh
    both = w.token(w.c, w.r1, role="viewer")
    got = w.get(both, w.c, "held")
    assert (got["found"], got["value"]) == (True, VALUE)
    if not _postgres(w.base):
        assert _stored(ch_client, w.org, f"{w.c}{SHADOW}", "held") == []


@pytest.mark.slow
def test_a_labelled_row_is_not_copied_into_another_namespace(world: World) -> None:
    """A copy lands in the destination itself, whose reads check no label, so it would be
    served to every reader there: `memory.copy_to` and `memory.cross_promote` refuse the
    labelled row with their own code, and a reader of the destination alone finds no copy.
    The same calls copy an unlabelled row of the same namespace."""
    w = world
    x, _ = _summary(w)
    both = w.token(w.c, w.r1, role="viewer")
    memory_id = w.get(both, w.c, "summary")["memory_id"]
    admin = w.token(w.r1, w.c, w.d, role="admin")
    copies = {
        "memory.copy_to": (x, {"memory_key": "summary"}),
        "memory.cross_promote": (admin, {"from_memory_id": memory_id}),
    }
    for op, (token, source) in copies.items():
        body = {"from_org": w.org, "from_namespace": w.c, "to_namespace": w.d, **source}
        refused = w.post(token, op, body)
        assert refused.status_code == 422, f"{op}: {refused.text[:300]}"
        assert refused.json()["detail"]["code"] == "LABELLED_COPY_REFUSED", op
        assert SHADOW not in refused.text, op
    only_d = w.token(w.d, role="viewer")
    for agent in ("-", "x"):
        got = w.ok(
            only_d, "memory.get", {"namespace": w.d, "agent": agent, "memory_key": "summary"}
        )
        assert got["found"] is False, got
    # The same tokens copy an unlabelled row of c, so the refusals above are the label's.
    w.set(w.token(w.c), w.c, "plain", value=OWN_VALUE)
    plain_id = w.get(both, w.c, "plain")["memory_id"]
    copied = {
        "memory.copy_to": (x, {"memory_key": "plain"}),
        "memory.cross_promote": (
            admin,
            {"from_memory_id": plain_id, "target_key": "plain_promoted"},
        ),
    }
    for op, (token, source) in copied.items():
        w.ok(token, op, {"from_org": w.org, "from_namespace": w.c, "to_namespace": w.d, **source})
    for key in ("plain", "plain_promoted"):
        got = w.ok(only_d, "memory.get", {"namespace": w.d, "agent": "-", "memory_key": key})
        assert got["found"] is True, (key, got)


QUERY = "harbor ledger"
_FILLER = "lantern quartz meadow copper violet summit ember canyon willow " * 6


def _document(words: int, extra: str = "") -> str:
    """A document that a search for QUERY ranks above every one with fewer `words`."""
    return f"Harbor ledger {words:02d}. {'harbor ledger ' * words}{_FILLER}{extra}"


def _knowledge_uris(answer: dict[str, Any]) -> list[str]:
    return [h["source_uri"] for h in (answer.get("knowledge") or {}).get("results") or []]


@pytest.mark.slow
def test_a_parked_page_withholds_a_labelled_ref_its_reader_lost(world: World) -> None:
    """A reader of `c` and `r1` who reads `r2` through a grant gets the documents labelled
    `{r1, r2}` from a paged `search.query`: one on its first page, the other among the refs
    the cut parked. Once the grant is revoked and the grant poll has passed, the next page
    withholds the parked labelled ref as `changed_since_page`, with none of its text, and
    serves the other refs in order."""
    w = world
    x = w.token(w.r1, w.r2, w.c)
    w.set(x, w.r1, "one")
    w.set(x, w.r2, "two")
    run = w.begin(x, "x")
    w.get(x, w.r1, "one", run)
    w.get(x, w.r2, "two", run)
    first, last = "notes/first.md", "notes/last.md"
    for uri, content in ((first, _document(12)), (last, _document(1, "tideline " * 30))):
        out = w.ok(
            x, "knowledge.upsert", {"namespace": w.c, "source_uri": uri, "content": content}, run
        )
        assert set(out.get("input_namespaces") or ()) == {w.r1, w.r2}, out
    plain = w.token(w.c)
    for i, words in enumerate(range(10, 6, -1)):
        doc = {"namespace": w.c, "source_uri": f"notes/plain-{i}.md", "content": _document(words)}
        assert not w.ok(plain, "knowledge.upsert", doc).get("input_namespaces")

    subject = f"reader-{uuid.uuid4().hex[:6]}"
    reader = w.token(w.c, w.r1, role="viewer", subject=subject)
    admin = w.token(w.r2, role="admin", subject=f"owner-{uuid.uuid4().hex[:6]}")
    grant = {"namespace": w.r2, "subject": subject}
    w.ok(admin, "grants.create", {**grant, "role": "viewer"})

    def reads_r2(status: int) -> bool:
        asked = {"namespace": w.r2, "query": QUERY}
        return w.post(reader, "knowledge.search", asked).status_code == status

    # A grant reaches each process at its next read of the grants.
    wait_until(lambda: reads_r2(200), max_wait=30.0, description="the grant is read")
    # Ranked by the query's words alone, every hit served whatever its similarity.
    body: dict[str, Any] = {
        "namespace": w.c,
        "query": QUERY,
        "top_k": 20,
        "namespace_scope": "this",
        "sections": ["knowledge"],
        "search_mode": "lexical",
        "min_similarity": 0,
    }
    answers: list[list[str]] = []

    def whole() -> dict[str, Any] | None:
        # The answer once it holds every document and two in a row agree.
        out = w.ok(reader, "search.query", body)
        answers.append(_knowledge_uris(out))
        settled = len(answers) > 1 and answers[-2] == answers[-1]
        return out if settled and len(answers[-1]) == 6 else None

    full = wait_until(whole, max_wait=60.0, description="every document is searchable")
    assert full is not None
    order = _knowledge_uris(full)
    assert order.index(first) < order.index(last), order
    shown = order.index(first) + 1
    head = {
        **full,
        "knowledge": {**full["knowledge"], "results": full["knowledge"]["results"][:shown]},
    }
    budget = len(json.dumps(head, separators=(",", ":"), ensure_ascii=False)) + 600
    cut = w.ok(reader, "search.query", {**body, "reply_chars": budget})
    kept = _knowledge_uris(cut)
    assert kept == order[: len(kept)] and first in kept and last not in kept, (kept, order)

    w.ok(admin, "grants.revoke", grant)
    wait_until(lambda: reads_r2(403), max_wait=30.0, description="the revoke is read")
    arguments = {**cut["cut"]["next"]["arguments"], "reply_chars": 200_000}

    def page() -> dict[str, Any] | None:
        # A cut parks its list by an unwaited insert: a read ahead of its flush finds none.
        out = w.ok(reader, "search.query", arguments)
        return None if out.get("abstain_code") == "page_expired" else out

    rest = wait_until(page, max_wait=30.0, description="the parked page is readable")
    assert rest is not None
    assert "cut" not in rest, rest["cut"]
    assert _knowledge_uris(rest) == [uri for uri in order[len(kept) :] if uri != last]
    withheld = (rest.get("coverage") or {}).get("withheld") or {}
    assert withheld.get("changed_since_page") == 1, rest.get("coverage")
    assert "tideline" not in json.dumps(rest)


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
def test_a_labelled_document_is_labelled_where_it_is_stored(world: World) -> None:
    """A labelled document served under its target reads `labelled`, not the target's
    label: on `knowledge.search`, on the `knowledge` section of `search.query` and in the
    MCP result's `_meta.ifc`, whose items name the target. The target's own document reads
    the target's label (`members`). No body names the shadow (`World.post`, `World.mcp`)."""
    w = world
    x, run = _summary(w)
    labelled = {"namespace": w.c, "source_uri": "notes/review.md", "title": "Review"}
    w.ok(x, "knowledge.upsert", {**labelled, "content": VALUE}, run)
    own = {"namespace": w.c, "source_uri": "notes/own.md", "title": "Board"}
    w.ok(w.token(w.c), "knowledge.upsert", {**own, "content": OWN_VALUE})
    both = w.token(w.c, w.r1, role="viewer")
    query = {"namespace": w.c, "query": "incident review follow-ups platform team"}

    def hits() -> dict[str, dict[str, Any]]:
        out = w.ok(both, "knowledge.search", {**query, "top_k": 20})
        return {h["source_uri"]: h for h in out.get("results", [])}

    def both_found() -> bool:
        return {"notes/review.md", "notes/own.md"} <= hits().keys()

    wait_until(both_found, max_wait=60.0, description="both documents searchable under c")
    found = hits()
    shadow, plain = found["notes/review.md"], found["notes/own.md"]
    assert (shadow["namespace"], shadow["audience_label"]) == (w.c, "labelled"), shadow
    assert shadow["_meta"]["ifc"]["audience_label"] == "labelled"
    assert (plain["namespace"], plain["audience_label"]) == (w.c, "members"), plain
    unified = w.ok(both, "search.query", {**query, "min_similarity": 0})["knowledge"]["results"]
    served = {h["source_uri"]: h["audience_label"] for h in unified}
    assert served.get("notes/review.md") == "labelled", served
    result = w.mcp(both, "knowledge.search", {**query, "top_k": 20})
    ifc = result["_meta"]["ifc"]
    assert {i["namespace"] for i in ifc["items"]} == {w.c}
    assert {"labelled", "members"} <= set(ifc["audience_labels"])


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
