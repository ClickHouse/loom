"""The read surface over a fixed synthetic corpus, on every change: `knowledge.search` and
`search.query` keep every expected identifier hit, return no decoy (a text that holds the
identifier only inside a longer one), keep their filters, show a duplicate once with its
copy in `alternates`, and never return another organization's document.

The corpus and the cases are `bench/fixtures/read_surface_regression.jsonl`. The
identifier cases are scored by the one identifier rule the parity replay also gates on
(`loom.parity.identifiers`), with decoys gated, and any verdict but `pass` fails. Every
regression of a run is listed in one failure, each line naming the case, its class and the
address. The literal filters do not depend on the embedder, so the test runs under any."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom.parity.identifiers import IdentifierCase, identifier_case, identifier_verdict

from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "bench" / "fixtures" / "read_surface_regression.jsonl"
NS = "regress"
TOP_K = 10


@dataclass(frozen=True, slots=True)
class Hit:
    source_uri: str
    text: str
    # The addresses of the copies folded into the hit.
    alternates: tuple[str, ...]


def _fixture() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The fixture's documents and cases, in file order."""
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines if line.strip()]
    return (
        [r for r in records if r["kind"] == "document"],
        [r for r in records if r["kind"] == "case"],
    )


def _hits(op: str, answer: Mapping[str, Any]) -> list[Hit]:
    """The hits of an answer in rank order, with their text and their copies' addresses:
    `knowledge.search`'s `results`, or the knowledge section's of `search.query`. The one
    place that reads a hit's shape."""
    results = answer["results"] if op == "knowledge.search" else answer["knowledge"]["results"]
    return [
        Hit(
            str(h["source_uri"]),
            str(h["content"]),
            tuple(str(a["source_uri"]) for a in h.get("alternates") or ()),
        )
        for h in results
    ]


def _line(case: Mapping[str, Any], what: str) -> str:
    return f"{case['id']} [{case['class']}]: {what}"


def _expected(
    entries: Sequence[str | Sequence[str]], uri_of: Mapping[str, str], shown: set[str]
) -> list[str]:
    """The address of each `expect_all` entry, in order. An entry of alternatives (copies of
    one text) stands for the copy the answer shows, else for its first."""
    out = []
    for entry in entries:
        uris = [uri_of[doc] for doc in ([entry] if isinstance(entry, str) else entry)]
        out.append(next((u for u in uris if u in shown), uris[0]))
    return out


def _identifier_lines(case: Mapping[str, Any], scored: IdentifierCase) -> list[str]:
    lines = [
        _line(case, f"lost the expected hit {uri} (expected rank {rank})")
        for rank, uri in scored.misses
    ]
    lines += [
        _line(
            case,
            f"decoy {uri} {f'at rank {rank}' if rank else 'in alternates'} holds "
            f"{case['identifier']} only inside a longer identifier",
        )
        for rank, uri, _ in scored.decoys
    ]
    return lines


def _check(
    case: Mapping[str, Any],
    hits: Sequence[Hit],
    uri_of: Mapping[str, str],
    text_of: Mapping[str, str],
) -> tuple[IdentifierCase | None, list[str]]:
    """A case's identifier outcome, for an identifier case, and the failure lines of its
    other expectations."""
    shown = {h.source_uri for h in hits}
    lines = [
        _line(case, f"returned {uri}, a document of another organization")
        for uri in (uri_of[doc] for doc in case.get("forbid", ()))
        if uri in shown or any(uri in h.alternates for h in hits)
    ]
    expected = _expected(case.get("expect_all", ()), uri_of, shown)
    scored = None
    if case["class"] == "identifier":
        # An alternate carries no text: the decoy test reads the fixture's text at its address.
        scored = identifier_case(
            case["id"],
            (case["identifier"],),
            expected,
            [(h.source_uri, h.text) for h in hits],
            cited=[(uri, text_of.get(uri, "")) for h in hits for uri in h.alternates],
        )
    else:
        lines += [
            _line(case, f"lost the expected hit {uri}") for uri in expected if uri not in shown
        ]
    if "expect_only" in case:
        allowed = {uri_of[doc] for doc in case["expect_only"]}
        lines += [
            _line(case, f"{h.source_uri} at rank {rank} is outside {sorted(allowed)}")
            for rank, h in enumerate(hits, 1)
            if h.source_uri not in allowed
        ]
    if "duplicates" in case:
        copies = [uri_of[doc] for doc in case["duplicates"]]
        served = [h for h in hits if h.source_uri in copies]
        if len(served) != 1:
            lines.append(_line(case, f"{len(served)} of the copies {copies} are hits, not one"))
        else:
            lines += [
                _line(case, f"{uri} is not in the alternates of {served[0].source_uri}")
                for uri in copies
                if uri != served[0].source_uri and uri not in served[0].alternates
            ]
    return scored, lines


@pytest.mark.asyncio
async def test_the_read_surface_keeps_identifier_hits_and_drops_decoys(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a search loses an expected identifier hit, serves a decoy as a hit or in
    `alternates`, serves a document outside its filter, serves two copies of one text as
    two hits, or serves a document of another organization."""
    documents, cases = _fixture()
    orgs = {"main": unique_org("rsreg"), "other": unique_org("rsreg-other")}
    uri_of = {d["id"]: d["source_uri"] for d in documents}
    text_of = {d["source_uri"]: d["content"] for d in documents if d["org"] == "main"}
    viewers = {
        name: mint_test_token(org=org, namespaces=[NS], roles=["viewer"], subject="reader")
        for name, org in orgs.items()
    }

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:

        async def call(op: str, org: str, token: str, body: Mapping[str, Any]) -> httpx.Response:
            sent = {"org": org, "namespace": NS, **body}
            auth = {"Authorization": f"Bearer {token}"}
            return await past_rate_limit(lambda: c.post(f"/v1/{op}", json=sent, headers=auth))

        for name, org in orgs.items():
            writer = mint_test_token(org=org, namespaces=[NS], roles=["writer"], subject="writer")
            entries = [
                {k: d[k] for k in ("source_uri", "title", "content", "tags")}
                for d in documents
                if d["org"] == name
            ]
            r = await call("knowledge.bulk_add", org, writer, {"entries": entries, "replace": True})
            assert r.status_code == 200, r.text[:300]

        async def search(op: str, org: str, args: Mapping[str, Any]) -> list[Hit] | str:
            """The hits of `org`'s viewer, or what the server answered instead."""
            body = {"top_k": TOP_K, "namespace_scope": "this", **args}
            r = await call(op, orgs[org], viewers[org], body)
            if r.status_code != 200:
                return f"answered {r.status_code}: {r.text[:200]}"
            return _hits(op, r.json())

        # Visibility only, never the cases' expectations: each organization's own viewer
        # finds every one of its documents at its address, so no check below runs while a
        # document is still on its way to the index, and none passes for want of the other
        # organization's document.
        unseen = {d["source_uri"]: d for d in documents}

        async def visible() -> bool:
            for uri, doc in list(unseen.items()):
                args = {"query": doc["title"], "uri_prefix": [uri]}
                got = await search("knowledge.search", doc["org"], args)
                if not isinstance(got, str) and any(h.source_uri == uri for h in got):
                    del unseen[uri]
            return not unseen

        with contextlib.suppress(AssertionError):
            await eventually(visible, max_wait=60, description="the corpus to be searchable")

        failures = [
            f"{doc['id']}: {uri} is not searchable by its own organization's viewer"
            for uri, doc in unseen.items()
        ]
        cells: dict[str, list[IdentifierCase]] = {}
        identifier_lines: list[str] = []
        for case in cases:
            got = await search(case["op"], "main", case["args"])
            if isinstance(got, str):
                failures.append(_line(case, got))
                continue
            scored, lines = _check(case, got, uri_of, text_of)
            failures += lines
            if scored is not None:
                cells.setdefault(case["class"], []).append(scored)
                identifier_lines += _identifier_lines(case, scored)

    verdict = identifier_verdict(cells, gate_decoys=True)
    if verdict.verdict != "pass":
        cell_lines = [f"{c.cell}: {c.verdict}, recall {c.recall}" for c in verdict.cells]
        failures.append(
            f"identifier verdict {verdict.verdict} ({'; '.join(cell_lines) or 'no case measured'}"
            f", {verdict.decoys} decoys)"
        )
        failures += identifier_lines
    assert not failures, "\n".join(failures)
