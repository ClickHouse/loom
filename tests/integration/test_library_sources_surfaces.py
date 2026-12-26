"""The Library's controls against a running server: each sends the body the dashboard
builds, and the answer is the one the same call gets elsewhere.

Explain access, in a source's details in Library → Sources, posts `{consumer, org,
namespace, item, principal}` (`explainAccess`, frontend/src/api/knowledgeSources.ts) and
shows only `reads` and `codes` of the answer. The item is `leak_probe`'s mirrored copy,
whose list names only `READER`.

Include derived, in a document's Links section, posts each body of
frontend/src/components/docs/linksRequests.fixture.json that asks for `derived`, over the
linked corpus and its derived rule `fix_lines` (tests/fixtures/linked_corpus.py), for a
reader of `eng` and for one of `eng` and `ops`: `loom_fetch` sent the same `links` answers
the same derived links and rule warnings, and to the reader without `ops` neither names
the item a path through `ops` passes. The same corpus runs an agent's question end to end
on the listing a coding agent opts into: a search finds the issue, a two-step links read
names the change that fixed it and that change's backport, and a derived links read names
the release line each of them carries.

A finding's Confirm in the document view's Links section posts `{consumer, org, namespace,
finding, from_address}` (`confirmFinding`, frontend/src/api/knowledge.ts) from the link and
the record node the section's read with leads lists, over the linked corpus of
`test_findings_links`.

Unresolved references, in a source's details in Library → Sources, posts `{consumer, org,
namespace, unresolved: true}` (`listKnowledgeSources`), and `loom knowledge source list
--unresolved` prints the same counts and every sample of that answer, over the linked
corpus after the link target check pass ran in this process.

The Unresolved references case skips without LOOM_BASE_URL or LOOM_CH_HOST; the others
skip on a server without sign-in and run in CI's auth-on step. The Confirm case seeds that
corpus through `space`, so it also skips without LOOM_CH_HOST and on a server of another
storage authority than this process."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli import app as cli_app
from server.knowledge.app import link_checks
from server.knowledge.domain.item_links import agent_asserter, person_asserter
from server.memory.domain.trust import actor_for
from server.transport import lean_results
from tests.fixtures import linked_corpus as corpus
from tests.integration._consolidation import process_stores
from tests.integration._eventually import eventually
from tests.integration._in_process import stores
from tests.integration._payloads import _post
from tests.integration._resources import auth_on, past_rate_limit, unique_org
from tests.integration.fixtures.access import READER, Principal, Probe
from tests.integration.test_access_explain import ADMIN, _body, _http, _mcp
from tests.integration.test_access_explain import probe as probe  # the fixture
from tests.integration.test_findings_links import ISSUE_2, Space, findings, node
from tests.integration.test_findings_links import space as space  # the fixture
from tests.integration.test_link_target_checks import _declare, _scoped
from tests.integration.test_link_target_checks import open_fleet as open_fleet  # the fixture
from tests.integration.test_unresolved_report import AN_HOUR_AGO_NS

# What the dashboard adds to every body it posts: the transport reads it, and no answer
# names it as ignored.
DASHBOARD = {"consumer": "loom-ui"}

# The Links section's request bodies, by name, as `linksBody` builds them.
LINKS_REQUESTS: dict[str, dict[str, Any]] = {
    entry["name"]: entry["body"]
    for entry in json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "frontend/src/components/docs/linksRequests.fixture.json"
        ).read_text()
    )
}
# What every links read of the section adds: the document's first line alone of text.
FIRST_LINE = {"lines": {"start": 1, "end": 1}}


def test_explain_access_answers_the_same_codes_to_the_dashboard_call_and_loom_op(
    probe: Probe,
) -> None:
    """Fails when the dashboard's body is not applied whole, when its answer and `loom_op`'s
    differ in `reads` or `codes`, when either names the item's title or text, or when a
    writer of the namespace is answered."""
    admin = probe.bearer(ADMIN)
    # A person of the namespace with a verified email whom the copy's list leaves out.
    probe.bearer(Principal("bob"))
    reads = {READER.email: True, "bob@example.com": False}
    for principal, expected in reads.items():
        body = _body(probe, probe.address, principal)
        dashboard = _http(probe.base, admin, {**DASHBOARD, **body})
        assert dashboard.status_code == 200, dashboard.text[:300]
        answer = dashboard.json()
        assert not answer.get("ignored_args"), answer
        assert answer["reads"] is expected and answer["codes"], (principal, answer)
        agent = _mcp(probe.base, admin, body)
        assert {"reads": agent["reads"], "codes": agent["codes"]} == {
            "reads": answer["reads"],
            "codes": answer["codes"],
        }, principal
        for trace in (probe.word, probe.title):
            assert trace not in dashboard.text + json.dumps(agent), (principal, trace)

    writer = probe.bearer(Principal("wes", ("writer",)))
    refused = _http(probe.base, writer, {**DASHBOARD, **_body(probe, probe.address, READER.email)})
    assert refused.status_code == 403, refused.text[:300]


# --- Include derived over the linked corpus -------------------------------------------


@dataclass(frozen=True, slots=True)
class Linked:
    """The linked corpus's org on the server under test, and a token for each reader:
    `reader` reads `eng`, `ops_reader` reads `eng` and `ops`."""

    base: str
    org: str
    tokens: dict[str, str]


async def _linked(
    base: str, mint_test_token: Callable[..., str], ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> Linked:
    """The linked corpus with `fix_lines`, registered as the corpus registers it, written in
    this process into the stores the server reads."""
    if not await auth_on(base):
        pytest.skip("the namespaces a token reads are checked only where sign-in is required")
    corpus.open_writers(monkeypatch)
    org = unique_org("links-section")
    async with process_stores(base):
        seeded = await corpus.seed(org, ch_client, version=time.time_ns())
        corpus.add_fix_lines(ch_client, seeded)
    reads = {"reader": [corpus.ENG], "ops_reader": [corpus.ENG, corpus.OPS]}
    tokens = {
        name: mint_test_token(org=org, namespaces=ns, roles=["viewer"], subject=name)
        for name, ns in reads.items()
    }
    return Linked(base, org, tokens)


async def _rpc(
    c: httpx.AsyncClient, token: str, toolset: str, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    """The result of one MCP call on the `toolset` listing."""
    call = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    r = await past_rate_limit(
        lambda: c.post("/mcp", params={"toolset": toolset}, json=call, headers=headers)
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
    return dict(r.json()["result"])


async def _tool(
    c: httpx.AsyncClient, token: str, toolset: str, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """The structured answer of the tool `name` called with `arguments`."""
    result = await _rpc(c, token, toolset, "tools/call", {"name": name, "arguments": arguments})
    assert result["isError"] is False, result
    return dict(result["structuredContent"])


async def _section_read(c: httpx.AsyncClient, token: str, body: dict[str, Any]) -> dict[str, Any]:
    """The answer to `knowledge.get` sent as the Links section sends it (`readLinks`,
    frontend/src/api/knowledge.ts): with the document's first line alone of text."""
    sent = {**DASHBOARD, **body, **FIRST_LINE}
    headers = {"Authorization": f"Bearer {token}"}
    r = await past_rate_limit(lambda: c.post("/v1/knowledge.get", json=sent, headers=headers))
    assert r.status_code == 200, r.text[:400]
    return dict(r.json())


def _derived(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """The graph's derived links, in a fixed order."""
    edges = [e for e in graph["edges"] if e.get("derived")]
    return sorted(edges, key=lambda e: (e["from"], e["to"], e["relation"]))


# The fields of a derived link the section's read and `loom_fetch` must answer alike.
SHOWN = ("from", "to", "relation", "authority", "hop", "via", "projected")


def _shown(graph: dict[str, Any]) -> tuple[list[tuple[Any, ...]], Any]:
    """The derived links of the lean `graph` and its rule warnings. The lean shape leaves
    out a graph's empty `edges`."""
    links = [tuple(e.get(field) for field in SHOWN) for e in _derived({"edges": [], **graph})]
    return links, graph.get("derived_warnings")


def _names_ops(graph: dict[str, Any]) -> bool:
    shown = json.dumps(graph)
    return corpus.OPS_TARGET in shown or f'"{corpus.OPS}"' in shown


async def test_links_section_derived_request_answers_the_edges_loom_fetch_answers(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the server leaves out a field of the section's body, when the section's
    read and `loom_fetch` sent the same `links` differ in a derived link or a rule warning,
    when a reader without `ops` is named the item of `ops` or a link through it, or when
    the rule answers either reader other than the corpus states."""
    linked = await _linked(control_plane_url, mint_test_token, ch_client, monkeypatch)
    issue = corpus.ISSUES[2]  # fixed in `eng`, and by the item of `ops` too
    ends: dict[tuple[str, str], set[str]] = {}
    async with httpx.AsyncClient(base_url=linked.base, timeout=60) as c:
        for name, body in LINKS_REQUESTS.items():
            if not body["links"].get("derived"):
                continue
            at = {"namespace": corpus.ENG, "source_uri": issue, **body}
            for reader, token in linked.tokens.items():
                dashboard = await _section_read(c, token, {"org": linked.org, **at})
                assert not dashboard.get("ignored_args"), (name, reader, dashboard["ignored_args"])
                graph = dashboard["graph"]
                assert graph["derived_warnings"] == [], (name, reader)
                agent = await _tool(c, token, "context", "loom_fetch", at)
                fetched = agent["graph"]
                # MCP answers the lean shape, which leaves out each empty list and object.
                lean = lean_results.mcp_op_result(
                    "knowledge.get", dashboard, at, None, toolset="context"
                )
                assert _shown(lean["graph"]) == _shown(fetched), (name, reader)
                if reader == "reader":
                    assert not _names_ops(graph) and not _names_ops(fetched), name
                ends[name, reader] = {e["to"] for e in _derived(graph)}
    # The corpus states its links as leads: a read of strong links alone derives none.
    assert ends["derived", "reader"] == ends["derived", "ops_reader"] == set()
    # With the leads, the reader of `ops` is answered the path through it as well.
    fix, carried = corpus.CHANGES[2], corpus.CHANGES[0]
    assert ends["derived_depth_2_leads", "reader"] == {fix}
    assert ends["derived_depth_2_leads", "ops_reader"] == {fix, corpus.OPS_TARGET, carried}


async def test_an_agent_on_the_coding_and_context_listing_finds_the_fix_and_its_release_lines(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent answers "which change fixed this issue, and on which release lines is the
    fix?" on the `coding+context` listing: it searches for the issue, reads two steps of
    its links and then its derived links. Fails when a step's tool is not listed, when the
    search misses the issue, when the links read misses the fix or its backport, when the
    derived links name another change or release line than the corpus states, or when a
    reader without `ops` is named the item of `ops` at any step."""
    linked = await _linked(control_plane_url, mint_test_token, ch_client, monkeypatch)
    issue = corpus.ISSUES[0]
    fix, backport = corpus.CHANGES[:2]
    listing = "coding+context"
    async with httpx.AsyncClient(base_url=linked.base, timeout=60) as c:
        for reader, token in linked.tokens.items():
            listed = await _rpc(c, token, listing, "tools/list", {})
            assert {"loom_search", "loom_fetch"} <= {t["name"] for t in listed["tools"]}

            # The agent searches for the issue by its address.
            async def found(token: str = token) -> bool:
                answer = await _tool(
                    c,
                    token,
                    listing,
                    "loom_search",
                    {"namespace": corpus.ENG, "query": issue, "contains": issue},
                )
                return any(h["source_uri"] == issue for h in answer["knowledge"]["results"])

            await eventually(found, max_wait=20, description=f"{issue} found by {reader}")
            at = {"namespace": corpus.ENG, "source_uri": issue}

            # Two steps of its links: the change that fixed it, and that change's backport.
            # The corpus states its links as leads.
            walked = await _tool(
                c,
                token,
                listing,
                "loom_fetch",
                {**at, "links": {"depth": 2, "authority": "all"}},
            )
            steps = {(e["relation"], e["from"], e["to"]) for e in walked["graph"]["edges"]}
            assert {(corpus.FIXED_BY, issue, fix), (corpus.BACKPORT, fix, backport)} <= steps

            # Its derived links: the release line each change carrying the fix is on.
            lines = await _tool(
                c,
                token,
                listing,
                "loom_fetch",
                {**at, "links": {"derived": True, "authority": "all"}},
            )
            graph = lines["graph"]
            # No rule answered fewer links: MCP leaves the empty list out.
            assert graph.get("derived_warnings", []) == []
            carried = {
                e["to"]: e["projected"]["target_branch"]
                for e in _derived(graph)
                if e["relation"] == corpus.FIX_LINES
            }
            assert carried == {change: [corpus.BRANCHES[change]] for change in (fix, backport)}

            # The issue links to the item of `ops` too, which only its reader is named.
            assert _names_ops(walked["graph"]) is (reader == "ops_reader")
            assert _names_ops(graph) is (reader == "ops_reader")


async def test_a_finding_confirmed_as_the_links_section_confirms_it_reads_decided(
    space: Space,
) -> None:
    """Fails when the section's read with leads does not list the agent's finding as a lead,
    when the body its Confirm posts is not applied whole, or when the section's reads then
    miss the link decided and strong. A read names the asserters at its authority: the
    default read names the person who confirmed, a read with leads the agent as well."""
    await space.write(ISSUE_2)
    agent = agent_asserter(actor_for(space.agent_subject, is_service_account=True))
    person = person_asserter(actor_for(space.admin_subject, is_service_account=False))

    async def links(request: str) -> dict[str, Any]:
        body = {**DASHBOARD, **LINKS_REQUESTS[request], **FIRST_LINE}
        read = await space.ok(space.admin, "knowledge.get", source_uri=ISSUE_2, **body)
        assert not read.get("ignored_args"), read
        return dict(read["graph"])

    assert findings(await links("default")) == []
    graph = await links("leads")
    [edge] = findings(graph)
    assert (edge["authority"], edge["asserters"]) == ("lead", [agent])
    # `findingOf`: the record is the end whose address has the record scheme, and its node
    # names the namespace the confirmation is sent to.
    end, item = (
        (edge["to"], edge["from"])
        if edge["to"].startswith("record:")
        else (edge["from"], edge["to"])
    )
    record = node(graph, end)
    assert record["kind"] == "record"

    confirmed = await space.call(
        space.admin,
        "knowledge.links.confirm",
        record["namespace"],
        **DASHBOARD,
        finding=end,
        from_address=item,
    )
    assert confirmed.status_code == 200, confirmed.text[:400]
    assert not confirmed.json().get("ignored_args"), confirmed.json()

    [decided] = findings(await links("default"))
    assert (decided["basis"], decided["authority"], decided["asserters"]) == (
        "decided",
        "strong",
        [person],
    )
    [decided] = findings(await links("leads"))
    assert (decided["basis"], decided["authority"]) == ("decided", "strong")
    assert sorted(decided["asserters"]) == sorted([agent, person])


@pytest.mark.usefixtures("ch_target_required", "open_fleet")
async def test_unresolved_report_reads_the_same_in_the_answer_and_the_cli(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when the dashboard's list read with `unresolved` is not applied, or when
    `loom knowledge source list --unresolved` prints counts other than that answer's or
    leaves out one of its samples."""
    base, org = control_plane_url, unique_org("unresolved-surfaces")
    _scoped(monkeypatch, org)
    admin = mint_test_token(org=org, namespaces=[corpus.ENG], roles=["admin"], subject="ada")
    async with stores():
        await corpus.seed(org, ch_client, version=time.time_ns() - AN_HOUR_AGO_NS)
        await _declare(org, ["legacy"])
        await link_checks.run_pass()

    body = {**DASHBOARD, "org": org, "namespace": corpus.ENG, "unresolved": True}
    listed = _post(base, admin, "knowledge.source.list", body)
    assert listed.status_code == 200, listed.text[:400]
    answer = listed.json()
    assert not answer.get("ignored_args") and answer["applied"] == [], answer
    report = {s["name"]: s.get("unresolved") for s in answer["sources"]}[corpus.TRACKER_B]
    assert (report["unresolved"], report["unresolvable"], report["complete"]) == (5, 30, True)
    samples = [sample for group in report["groups"] for sample in group["samples"]]
    assert samples, report

    argv = ["knowledge", "source", "list", "--namespace", corpus.ENG, "--org", org]
    assert cli_app.main([*argv, "--unresolved", "--server-url", base, "--token", admin]) == 0
    printed = capsys.readouterr().out.splitlines()
    head = f"{corpus.TRACKER_B}: 5 unresolved of {report['links']} links; 30 to schemes "
    assert any(line.startswith(head + "declared unresolvable, counted apart") for line in printed)
    assert set(samples) <= {line.strip() for line in printed if line.startswith("    ")}
