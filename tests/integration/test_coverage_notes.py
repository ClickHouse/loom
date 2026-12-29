"""The notes a read adds to its coverage block against the stores, one producer at a time.
A note names a source by its name, never an item it holds, and a served hit only by the
ref the answer gives it: a failed live recheck, and an observed source a person could
present to and does not."""

from __future__ import annotations

import json
import uuid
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


async def test_a_person_who_could_present_is_told_to_connect_by_the_source_alone(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `coverage.connect_to_read` does not name an observed source of the
    collection, by its name, collection and connect link, to a person who reads the
    collection and does not present to it; when it names an item of the source, its
    address, title or mirror, or counts its items; or when a service token is told to
    connect."""
    from server.knowledge.app import connections
    from tests.integration import _in_process, _observed_copy
    from tests.integration._delegation import add_grant, add_namespace
    from tests.integration._resources import mirrored_sources_on

    set_query_tag("test.coverage_notes")
    mirrored_sources_on(monkeypatch)
    tag = uuid.uuid4().hex[:6]
    org, ns, word = unique_org("coverage-connect"), f"team-{tag}", f"harbourboard{tag}"
    presenter, reader = f"ada@{tag}.example.com", f"bob@{tag}.example.com"
    async with _in_process.served(monkeypatch) as http:
        from server.core.ch import get_client

        await add_namespace(get_client(), org, ns, classification="standard")
        for person in (presenter, reader):
            await add_grant(get_client(), org, ns, person, "viewer")
        copy = await _observed_copy.install(org, ns, f"Minutes of the {word} meeting.", [presenter])
        await _observed_copy.present(copy, presenter)
        session = str(
            mint_test_token(
                org=org,
                namespaces=[ns],
                roles=["viewer"],
                subject=reader,
                is_service_account=False,
                session_id=f"s-{tag}",
                first_party=True,
            )
        )
        service = str(mint_test_token(org=org, namespaces=[ns], roles=["viewer"]))
        told = await Caller(http, org, ns, session).op(
            "knowledge.search", query=word, search_mode="lexical", coverage="full"
        )
        untold = await Caller(http, org, ns, service).op(
            "knowledge.search", query=word, search_mode="lexical", coverage="full"
        )
    coverage = told["coverage"]
    assert told["results"] == [], told
    assert coverage["connect_to_read"] == [
        {
            "name": _observed_copy.NAME,
            "namespace": ns,
            "link": connections.connect_url(_observed_copy.KIND),
        }
    ], coverage
    block = json.dumps(coverage)
    for leaked in (word, copy.public_uri, copy.mirror, _observed_copy.TITLE):
        assert leaked not in block, block
    assert not untold["coverage"].get("connect_to_read"), untold["coverage"]
