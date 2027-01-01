"""Each read parity vector's call, against a running server, gets the same answer over
HTTP, the Python SDK, `loom call` and MCP, or the same refusal (`tests/read_parity.py`).

A module fixture writes the rows the requests name into a fresh org: the memory
`parity-note` and the document `parity/runbook.md`, and for `knowledge.query` the
dataset `parity/orders.csv`; the `knowledge.get` case writes a Slack thread with its
turns. Every leg reads with a viewer token of that one namespace, and the vector's org
is replaced by the fixture's, and the id in the `memory.get_by_id` request by the seeded
memory's. MCP answers in its own shape, so its leg is compared with the HTTP answer
after the server's MCP shaping; an op MCP keeps off answers `OP_NOT_ON_MCP` there
instead. An answer past the MCP reply ceiling is read page by page through its
`cut.next`.

The live vectors read an org of their own, whose namespace holds the parity source of
`fixtures_live` over a database of the test's ClickHouse, registered on the server under
test: the source's cards run writes documents to its namespace after the approval, which
the other vectors would read. The server must list that ClickHouse's host in
LOOM_LIVE_PRIVATE_HOSTS, as CI's integration job does. The seed fixes the `live.query`
answer, so the HTTP leg must answer it as the vector holds it, which every SDK's round
trip of the vector returns.

`test_links_depth2_parity` reads a document's links two steps out, as the dashboard's
Links section sends it, over HTTP, MCP and the Python SDK, and compares each graph with
the answer the section's own test mocks (`LINKS_ANSWER`).

Skips without LOOM_BASE_URL (tests/integration/conftest.py); the `knowledge.query`,
`knowledge.get` and live cases also without LOOM_CH_HOST, since they write in this process
or create ClickHouse users there.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio
from loom import Agent, cli
from loom.errors import LoomError

from server.core.datetimes import naive_utc_now_ms
from server.knowledge.domain import slack
from server.knowledge.domain.item_links import Authority, Basis, ItemRef, LinkAssertion, Writer
from server.knowledge.store.item_links import link_row
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.transport import lean_results, mcp_outcome
from server.transport.next_render import Listing, continuation_places, render_nexts
from tests.integration import _speakers, fixtures_live
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._links import insert_links
from tests.integration._live_targets import LiveTargets
from tests.integration._resources import (
    ch_client_from_env,
    ch_target,
    past_rate_limit_sync,
    unique_org,
)
from tests.read_parity import IDENTITY, ROOT, normalized, vectors

VECTORS = vectors()
# The vectors whose answer the seed fixes, but for their volatile fields.
FIXED = frozenset({"live.query"})
NAMESPACE, AGENT = IDENTITY["namespace"], IDENTITY["agent"]
NOTE = "Deploys to the staging cluster run every Tuesday and Thursday."
RUNBOOK = f"# Release runbook\n\n{NOTE}\nRoll back with the previous image tag.\n"
ORDERS_URI = "parity/orders.csv"
ORDERS = b"team,amount\nplatform,120.50\nsearch,0.25\nplatform,4.75\n"
CHAT_TEAM, CHAT_CHANNEL, CHAT_MEMBER = "T0123ABCD", "C0123ABCD", "U0123ABCD"
CHAT_TS = "1796306640.000000"
_MCP_PROTOCOL = "2025-06-18"
_CLI_CODE = re.compile(r"\[([A-Z_]+)\]")

# The links world: an issue two changes fix, the first carried to older releases by two
# backports in the reader's namespace and by one in a namespace it does not read. Each
# address maps to its namespace, its title, and the relation it asserts and to what.
PUB, RESTRICTED = "pub", "restricted"
ISSUE, ISSUE_TITLE = "issues/101.md", "Checkout times out on large carts"
FIX = "changes/7.md"
LINKED = {
    FIX: (PUB, "Batch cart price lookups", "fixes", ISSUE),
    "changes/12.md": (PUB, "Raise the checkout timeout", "fixes", ISSUE),
    "changes/8.md": (PUB, "Batch cart price lookups for release 2.3", "backport_of", FIX),
    "changes/9.md": (PUB, "Batch cart price lookups for release 2.2", "backport_of", FIX),
    "changes/10.md": (RESTRICTED, "Batch cart price lookups for the internal build", "backport_of", FIX),
}  # fmt: skip
HIDDEN = "changes/10.md"
# The `links` the Links section sends at two steps, and the answer its test mocks for it.
DEPTH_2 = {"depth": 2}
LINKS_ANSWER = ROOT / "frontend" / "src" / "components" / "docs" / "linksDepth2.fixture.json"

# A leg's outcome: ("answer", the answer) or ("refusal", the error code).
Outcome = tuple[str, Any]


def _mcp_op_shape(op: str) -> Callable[[dict[str, Any], dict[str, Any]], Any]:
    """The shape MCP gives the answer of an op whose tool answers through `mcp_op_result`."""
    output = OPERATIONS_BY_NAME[op].output_model

    def shape(answer: dict[str, Any], arguments: dict[str, Any]) -> Any:
        leaned = lean_results.mcp_op_result(op, answer, arguments, None, toolset="all")
        return lean_results.keep_coverage(output, answer, leaned)

    return shape


# The ops whose tool shapes the answer another way: `loom_search` reads the caller's home
# namespace, which for a token of one namespace is that one, and drops it from each hit.
_MCP_SHAPE: dict[str, Callable[[dict[str, Any], dict[str, Any]], Any]] = {
    "search.query": lambda answer, args: lean_results.lean_search_result(answer, args, NAMESPACE),
}
# The ops whose answer is past the MCP reply ceiling, by the list a cut shortens: each page
# names the next in `cut.next`, and the pages together list what HTTP answers.
_MCP_PAGED = {"ops.capabilities": "ops"}


@dataclass(frozen=True)
class Parity:
    base: str
    org: str
    writer: str = field(repr=False)
    viewer: str = field(repr=False)
    # The tools an MCP connection of the viewer lists under the `all` toolset.
    tools: frozenset[str] = field(repr=False)
    # The id the server gave `parity-note`; '' in the live vectors' org, which holds none.
    note_id: str = ""


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return past_rate_limit_sync(
        lambda: httpx.post(
            f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
        )
    )


def _mcp(
    base: str, token: str, method: str, params: dict[str, Any], session: str = ""
) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        **({"Mcp-Session-Id": session} if session else {}),
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = past_rate_limit_sync(
        lambda: httpx.post(f"{base}/mcp?toolset=all", json=body, headers=headers, timeout=60)
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
    return r


def _session(base: str, token: str) -> str:
    """A new MCP session whose client name is the requests' agent, so the connection
    calls as that agent."""
    hello = {"protocolVersion": _MCP_PROTOCOL, "capabilities": {}, "clientInfo": {"name": AGENT}}
    return _mcp(base, token, "initialize", hello).headers["Mcp-Session-Id"]


def _token(org: str, role: str) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject=f"parity-{role}",
        org=org,
        namespaces=[NAMESPACE],
        roles=[role],
        ttl_seconds=900,
        is_service_account=role != "viewer",  # `governance.labelled_list` answers a person
    )


def _parity(base: str, org: str, writer: str) -> Parity:
    """The legs' identity in `org`: a viewer token, and the tools its MCP connection lists."""
    viewer = _token(org, "viewer")
    session = _session(base, viewer)
    listed = _mcp(base, viewer, "tools/list", {}, session).json()["result"]["tools"]
    return Parity(base, org, writer, viewer, frozenset(t["name"] for t in listed))


@pytest.fixture(scope="module")
def parity(control_plane_url: str) -> Parity:
    return _seed_parity(control_plane_url)


def _seed_parity(control_plane_url: str) -> Parity:
    # Keep the search corpus fixed across workers that cache its BM25 statistics.
    # The dataset and thread each add documents to a separate org.
    org = unique_org("read-parity")
    writer = _token(org, "writer")
    scope = {"org": org, "namespace": NAMESPACE}
    seed: list[tuple[str, dict[str, Any]]] = [
        ("memory.set", {**scope, "agent": AGENT, "memory_key": "parity-note", "value": {"text": NOTE}, "wait_for_verdict": True}),  # each leg searches it
        ("knowledge.add", {**scope, "source_uri": "parity/runbook.md", "title": "Release runbook", "content": RUNBOOK, "tags": ["parity"]}),
    ]  # fmt: skip
    answers = {}
    for op, body in seed:
        r = _post(control_plane_url, writer, op, body)
        assert r.status_code == 200, f"{op}: {r.text[:300]}"
        answers[op] = r.json()
    note_id = answers["memory.set"]["memory_id"]
    return replace(_parity(control_plane_url, org, writer), note_id=note_id)


@pytest_asyncio.fixture(scope="module")
async def live(control_plane_url: str) -> AsyncIterator[Parity]:
    """The org the live vectors read: the parity source registered in its namespace by a
    namespace admin, over a database and user of the test's ClickHouse that are dropped
    when the module ends. A process of the server keeps the registration as it last read
    it for `_HEAD_TTL_S`, so one that answered the add or the spec could still answer the
    source unapproved: the fixture waits that out."""
    from server.auth.jwt import mint_token
    from server.live.app.registrations import _HEAD_TTL_S

    with closing(ch_client_from_env()) as ch:
        targets = LiveTargets(ch)
        try:
            org = unique_org("read-parity-live")
            admin = fixtures_live.admin_token(mint_token, org)
            async with httpx.AsyncClient(base_url=control_plane_url) as client:
                await fixtures_live.registered(
                    client,
                    admin,
                    org,
                    NAMESPACE,
                    name=fixtures_live.NAME,
                    spec="spec_parity.json",
                    targets=targets,
                )
            await asyncio.sleep(_HEAD_TTL_S)
            yield _parity(control_plane_url, org, admin)
        finally:
            targets.drop()


async def _run_ingest(org: str, ingestion_id: str) -> None:
    """Run the ingest job in this process: the server under test runs no workers."""
    from server.core.ch import get_client
    from server.knowledge.app import ingest_run
    from server.knowledge.store import ingestions

    ch = get_client()
    await ch.connect()
    try:
        row = await ingestions.get_ingestion(org, NAMESPACE, ingestion_id)
        assert row is not None and await ingest_run.take_and_run(row) is not None
    finally:
        await ch.disconnect()


@pytest.fixture(scope="module")
def dataset(control_plane_url: str) -> Parity:
    """`ORDERS` published as the dataset `knowledge.query` reads, as
    test_knowledge_query_live publishes one: it needs an extractor that reads CSV and the
    store the server writes to, where this process runs the job."""
    from server.knowledge.app.extractors import available_formats

    ch_target()
    if "csv" not in asyncio.run(available_formats()):
        pytest.skip("no configured document extractor declares csv")
    parity = _seed_parity(control_plane_url)
    scope = {"org": parity.org, "namespace": NAMESPACE}
    upload = {**scope, "filename": "orders.csv", "sha256": hashlib.sha256(ORDERS).hexdigest()}
    up = past_rate_limit_sync(
        lambda: httpx.post(
            f"{parity.base}/v1/knowledge.upload",
            params=upload,
            content=ORDERS,
            headers={"Authorization": f"Bearer {parity.writer}"},
            timeout=60,
        )
    )
    assert up.status_code == 201, up.text
    ingest = {**scope, "upload_id": up.json()["upload_id"], "source_uri": ORDERS_URI}
    job = _post(parity.base, parity.writer, "knowledge.ingest", ingest)
    assert job.status_code == 200, job.text
    asyncio.run(_run_ingest(parity.org, job.json()["ingestion_id"]))
    return parity


@pytest.fixture
def chat_thread(control_plane_url: str) -> Parity:
    """The Slack thread the `knowledge.get` vector reads with its turns: an app's alert
    carried by an attachment, then a person's reply. No op writes a turn map, so this
    process writes the thread as the Slack sync does."""
    ch_target()
    parity = _seed_parity(control_plane_url)
    alert = {
        "ts": CHAT_TS,
        "thread_ts": CHAT_TS,
        "subtype": "bot_message",
        "bot_id": "B0123ALRT",
        "bot_profile": {"name": "Monitor"},
        "text": "",
        "attachments": [
            {"title": "Disk usage high", "fields": [{"title": "Host", "value": "db-1"}]}
        ],
    }
    reply = {"ts": "1796306940.000000", "thread_ts": CHAT_TS, "user": CHAT_MEMBER, "text": "on it"}
    uri = run(
        lambda: _speakers.rendered_thread(
            _speakers.source(parity.org, NAMESPACE, "chat", "slack"),
            [alert, reply],
            {CHAT_MEMBER: slack.Person(CHAT_MEMBER, "Ana Lima")},
            team=CHAT_TEAM,
            channel=CHAT_CHANNEL,
            channel_name="ops",
        )
    )
    assert uri == VECTORS["knowledge.get"]["request"]["source_uri"]
    return parity


def _http(p: Parity, op: str, body: dict[str, Any]) -> tuple[int, Any]:
    r = _post(p.base, p.viewer, op, body)
    return r.status_code, r.json()


def _sdk(p: Parity, op: str, body: dict[str, Any]) -> Outcome:
    async def call() -> Outcome:
        async with Agent(
            org=p.org, namespace=NAMESPACE, agent=AGENT, api_key=p.viewer, base_url=p.base
        ) as agent:
            try:
                return "answer", await agent.call(op, body)
            except LoomError as e:
                return "refusal", e.code

    return asyncio.run(call())


def _cli(p: Parity, op: str, body: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> Outcome:
    capsys.readouterr()
    code = cli.main(["call", op, "--data", json.dumps(body), "--server", p.base])
    out, err = capsys.readouterr()
    if code == 0:
        return "answer", json.loads(out)
    assert code == 1, err
    named = _CLI_CODE.search(err)
    assert named is not None, err
    return "refusal", named.group(1)


def _mcp_call(p: Parity, op: str, body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The arguments MCP was sent and its `tools/call` result: through the op's own tool
    when the listing has it, else through `loom_op`. The body keeps its org: MCP fills a
    missing org from the connection, which for a code op is the code plane's."""
    tool = OPERATIONS_BY_NAME[op].mcp_tool_name
    args = dict(body)
    if tool == "loom_search":
        args.pop("namespace")
    params = (
        {"name": tool, "arguments": args}
        if tool in p.tools
        else {"name": "loom_op", "arguments": {"op": op, "arguments": args}}
    )
    session = _session(p.base, p.viewer)
    result = _mcp(p.base, p.viewer, "tools/call", params, session).json()["result"]
    return args, result


def _mcp_pages(p: Parity, first: dict[str, Any], key: str) -> dict[str, Any]:
    """The last page of an answer the MCP reply ceiling cut, read by following each page's
    `cut.next`, holding the items at `key` of every page."""
    assert first.get("cut", {}).get("reason") == "transport_ceiling", first.get("cut")
    page, items = first, list(first[key])
    while "cut" in page:
        call = page["cut"]["next"]
        # Through `loom_op` when the listing does not carry the op's own tool.
        sent = call["arguments"]["arguments"] if call["tool"] == "loom_op" else call["arguments"]
        assert page["next_cursor"] == sent["cursor"], page["cut"]
        session = _session(p.base, p.viewer)
        params = {"name": call["tool"], "arguments": call["arguments"]}
        result = _mcp(p.base, p.viewer, "tools/call", params, session).json()["result"]
        assert result["isError"] is False, result
        page = result["structuredContent"]
        items += page[key]
    return {**page, key: items}


def _case(stem: str, vector: dict[str, Any]) -> Any:
    """The vector as a case. A live vector's source reads as a ClickHouse user of its own,
    which Lite does not have, so the case skips there."""
    marks = []
    if vector["op"].startswith("live."):
        reason = "creates ClickHouse users; chDB runs every statement as its one user"
        marks.append(pytest.mark.lite_differs(reason))
    return pytest.param(vector, id=stem, marks=marks)


@pytest.mark.parametrize("vector", [_case(stem, v) for stem, v in VECTORS.items()])
def test_every_leg_gives_the_same_answer(
    vector: dict[str, Any],
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    op, asked = vector["op"], vector["request"]
    fixture = {"knowledge.query": "dataset", "knowledge.get": "chat_thread"}.get(op, "parity")
    parity: Parity = request.getfixturevalue("live" if op.startswith("live.") else fixture)
    body = {**asked, "org": parity.org} if "org" in asked else dict(asked)
    if op == "memory.get_by_id":
        body["memory_id"] = parity.note_id
    if op in {"knowledge.search", "memory.search"}:
        # An MCP connection is served the rows an item admits; a client that names no
        # build asks for them.
        body["include_per_item"] = True
    volatile = vector.get("volatile", [])
    monkeypatch.setenv("LOOM_API_KEY", parity.viewer)

    if op == "context.pack":
        # A cold health audit can finish after the other sections of the first pack.
        status, health = _http(parity, op, {**body, "only_sections": ["namespace_health"]})
        assert status == 200, health
    if op == "knowledge.catalog":
        # The first read starts the count of the pushed sets and answers without it.
        wait_until(
            lambda: _http(parity, op, body)[1]["coverage"]["complete"],
            max_wait=30.0,
            description="the pushed sets counted",
        )
    status, answered = _http(parity, op, body)
    http: Outcome
    if "refusal" in vector:
        refusal = vector["refusal"]
        http = ("refusal", answered["detail"]["code"])
        assert (status, http[1]) == (refusal["status"], refusal["code"]), answered
    else:
        assert status == 200, answered
        OPERATIONS_BY_NAME[op].output_model.model_validate(answered)
        if op == "memory.get_by_id":
            assert answered["found"], answered
        if op in FIXED:
            assert normalized(answered, volatile) == normalized(vector["answer"], volatile)
        http = ("answer", answered)
    legs = {"http": http, "sdk": _sdk(parity, op, body), "cli": _cli(parity, op, body, capsys)}
    seen = {name: (kind, normalized(value, volatile)) for name, (kind, value) in legs.items()}
    assert seen == dict.fromkeys(legs, seen["http"])

    args, result = _mcp_call(parity, op, body)
    shown = result["structuredContent"]
    if op in _MCP_HIDDEN_OPS:
        assert result["isError"] is True and shown["code"] == "OP_NOT_ON_MCP", result
    elif "refusal" in vector:
        assert result["isError"] is True and shown["code"] == http[1], result
    else:
        assert result["isError"] is False, result
        if op in _MCP_PAGED:
            shown = _mcp_pages(parity, shown, _MCP_PAGED[op])
        shaped = _MCP_SHAPE.get(op, _mcp_op_shape(op))(answered, args)
        # Each continuation as the `all` listing calls it.
        listing = Listing(transport="mcp", tools=parity.tools, writes=True)
        shaped = render_nexts(shaped, continuation_places(op), lambda: listing)
        # MCP sends an integer a JavaScript client would round, such as a version, as text.
        shaped = mcp_outcome._coerce_bigints(shaped)
        assert normalized(shown, volatile) == normalized(shaped, volatile)


@pytest.fixture
def linked(control_plane_url: str, ch_client: Any, mint_test_token: Any) -> Parity:
    """The links world in a fresh org, read by a viewer of `pub` alone. The documents are
    added over HTTP; each link is its own document's strong assertion, written through
    the store's row builder, since no op writes a link of these relations."""
    org = unique_org("links-parity")

    def token(role: str, namespaces: list[str]) -> str:
        return mint_test_token(
            subject=f"links-{role}", org=org, namespaces=namespaces, roles=[role], ttl_seconds=900
        )

    writer = token("writer", [PUB, RESTRICTED])
    docs = {ISSUE: (PUB, ISSUE_TITLE), **{uri: (ns, t) for uri, (ns, t, _, _) in LINKED.items()}}
    for uri, (ns, title) in docs.items():
        body = {"org": org, "namespace": ns, "source_uri": uri, "title": title, "content": title}
        r = _post(control_plane_url, writer, "knowledge.add", body)
        assert r.status_code == 200, f"{uri}: {r.text[:300]}"
    by = Writer(actor="human:links-writer", source_class="derived")
    # A minute ago: a read serves the links asserted by the time it starts.
    at = naive_utc_now_ms() - timedelta(minutes=1)
    rows = [
        link_row(
            ItemRef(org, ns, uri, 1),
            LinkAssertion(relation, uri, to, Basis.DECLARED, Authority.STRONG, f"field:{relation}"),
            by,
            asserted_at=at,
            version=1,
        )
        for uri, (ns, _, relation, to) in LINKED.items()
    ]
    insert_links(ch_client, rows)
    viewer = token("viewer", [PUB])
    session = _session(control_plane_url, viewer)
    listed = _mcp(control_plane_url, viewer, "tools/list", {}, session).json()["result"]["tools"]
    return Parity(control_plane_url, org, writer, viewer, frozenset(t["name"] for t in listed))


def test_links_depth2_parity(linked: Parity, mint_test_token: Any) -> None:
    """The issue's links two steps out are the same nodes and edges over HTTP, through the
    Python SDK and, after the server's MCP shaping, over MCP; they are the nodes and edges
    the dashboard's Links section test mocks. The backport in `restricted` is in none of
    them and in no count, and a caller of another org gets the org gate's 403 for the
    issue as for a document that does not exist, naming nothing."""
    body = {"org": linked.org, "namespace": PUB, "source_uri": ISSUE, "links": DEPTH_2}
    status, answered = _http(linked, "knowledge.get", body)
    assert status == 200, answered
    graph = answered["graph"]

    async def sdk() -> dict[str, Any] | None:
        async with Agent(
            org=linked.org, namespace=PUB, agent=AGENT, api_key=linked.viewer, base_url=linked.base
        ) as agent:
            return await agent.knowledge.get(ISSUE, links=DEPTH_2)

    by_sdk = asyncio.run(sdk())
    assert by_sdk is not None
    assert normalized(by_sdk["graph"]) == normalized(graph)

    args, result = _mcp_call(linked, "knowledge.get", body)
    assert result["isError"] is False, result
    by_mcp = result["structuredContent"]
    shaped = _mcp_op_shape("knowledge.get")(answered, args)
    assert normalized(by_mcp["graph"]) == normalized(shaped["graph"])

    # Nodes and edges come in the order of the org's address keys: they compare sorted.
    def ordered(items: list[dict[str, Any]], *key: str) -> list[dict[str, Any]]:
        return sorted(items, key=lambda x: tuple(x[k] for k in key))

    recorded = json.loads(LINKS_ANSWER.read_text(encoding="utf-8"))["graph"]
    assert ordered(graph["nodes"], "address") == ordered(recorded["nodes"], "address")
    assert ordered(graph["edges"], "from", "to") == ordered(recorded["edges"], "from", "to")

    for answer in (answered, by_sdk, by_mcp):
        assert HIDDEN not in json.dumps(answer)
    # The fix's links the reader reads: the issue and two backports, never the third.
    assert next(n for n in graph["nodes"] if n["address"] == FIX)["degree"] == 3

    other = mint_test_token(
        subject="links-other", org=f"{linked.org}-other", roles=["admin", "writer"], ttl_seconds=900
    )
    refused = [
        _post(linked.base, other, "knowledge.get", {**body, "source_uri": uri})
        for uri in (ISSUE, "issues/missing.md")
    ]
    assert [r.status_code for r in refused] == [403, 403], refused[0].text[:300]
    details = [{k: v for k, v in r.json()["detail"].items() if k != "request_id"} for r in refused]
    assert details[0]["code"] == "AUTH_INSUFFICIENT" and details[0] == details[1], details
    assert "changes/" not in refused[0].text and ISSUE_TITLE not in refused[0].text
