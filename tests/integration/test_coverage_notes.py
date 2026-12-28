"""The notes a read adds to its coverage block against the stores, one producer at a time.
A note names a source by its name, never an item it holds, and a served hit only by the
ref the answer gives it."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core.ch import set_query_tag
from tests.integration._recheck_upstream import (
    QUERY,
    Caller,
    Upstream,
    application,
    install,
    serve,
    token,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")


async def test_a_failed_recheck_names_its_hit_by_ref_alone(
    ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `coverage.recheck_unavailable` names a hit whose live recheck failed by
    anything but the ref the answer serves it under, names a hit whose recheck answered,
    or when the coverage block holds another item's address, upstream id or a count of
    the items rechecked beside `rechecked`."""
    set_query_tag("test.coverage_notes")
    org, ns, upstream = unique_org("coverage-recheck"), "team", Upstream()
    serve(monkeypatch, upstream)
    async with application(monkeypatch) as http:
        uris = [f"https://drive.example.com/file/{n}" for n in range(3)]
        copies = await install(org, ns, uris, upstream)
        upstream.rate_limited.add(copies[1].uri)
        caller = Caller(http, org, ns, token(mint_test_token, org, ns))
        answer = await caller.op(
            "knowledge.search", query=QUERY, top_k=20, recheck_permissions=3, coverage="full"
        )
    (failed,) = [h for h in answer["results"] if h["source_uri"] == copies[1].public_uri]
    coverage = answer["coverage"]
    assert coverage["recheck_unavailable"] == [failed["ref"]], coverage
    assert coverage["rechecked"] == 3
    block = json.dumps(coverage)
    for copy in copies:
        assert copy.public_uri not in block and copy.uri not in block, block
    assert not any(f"file-{n}" in block for n in range(3)), block
