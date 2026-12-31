"""The notes a read adds to its coverage block against the stores, one producer at a time
and all of them on one answer. A note names a source by its name, never an item it holds,
and a served hit only by the ref the answer gives it: a failed live recheck, an observed
source a person could present to and does not, and a source withheld past the deadline of
an acknowledgement it lacks."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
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

LEDGER, LEDGER_DOC = "ledger", "kb/quarry-ledger.md"


async def _withheld_source(org: str, namespace: str, text: str) -> None:
    """The native source LEDGER of `namespace`, read by every reader of it over an upstream
    that restricts items, due an acknowledgement it lacks by a deadline an hour from now,
    and its one document LEDGER_DOC of `text`, written by its sync."""
    from server.knowledge.domain import exposure
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
    from server.knowledge.store import sources
    from tests.integration._mirrored_copy import document

    now = datetime.now(UTC)
    src = KnowledgeSource(
        org=org,
        namespace=namespace,
        name=LEDGER,
        kind="gdrive",
        source_id=str(uuid.uuid4()),
        created_at=now.replace(microsecond=0) - timedelta(days=1),
        items=[{"type": "folder", "id": "folder-1"}],
        active=True,
    )
    due = (now + timedelta(hours=1)).isoformat(timespec="microseconds")
    await sources.insert_source(exposure.with_ack(src, due=due))
    await document(
        org,
        namespace,
        LEDGER_DOC,
        text,
        title="Quarry ledger",
        tags=(f"source:{LEDGER}",),
        actor=SYNC_WORKER_ACTOR,
    )


def _clock_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    """The clock the read gate judges a deadline by, two hours ahead, read on the next
    request."""
    from server.knowledge.app import copy_freshness

    later = datetime.now(UTC) + timedelta(hours=2)
    monkeypatch.setattr(copy_freshness, "utc_now", lambda: later)
    copy_freshness.reset()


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


async def test_a_source_withheld_past_its_acknowledgement_deadline_is_named_alone(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader's search of a collection holding a source past the deadline of
    an acknowledgement it lacks serves its document, does not name it in
    `coverage.source_withheld` by its name and collection, names its document, its text
    or a count of what it holds, or reports the coverage complete; or when the source is
    withheld or named before its deadline."""
    from tests.integration import _in_process

    set_query_tag("test.coverage_notes")
    org, ns = unique_org("coverage-withheld"), "team"
    word = f"quarrystone{uuid.uuid4().hex[:6]}"
    async with _in_process.served(monkeypatch) as http:
        await _withheld_source(org, ns, f"The {word} ledger of the east pit.")
        reader = Caller(http, org, ns, token(mint_test_token, org, ns))
        body = {"query": word, "search_mode": "lexical", "coverage": "full"}
        before = await reader.op("knowledge.search", **body)
        _clock_moved(monkeypatch)
        after = await reader.op("knowledge.search", **body)
    assert [hit["source_uri"] for hit in before["results"]] == [LEDGER_DOC], before
    assert not before["coverage"].get("source_withheld"), before["coverage"]
    coverage = after["coverage"]
    assert after["results"] == [], after
    assert coverage["source_withheld"] == [{"name": LEDGER, "namespace": ns}], coverage
    assert coverage["complete"] is False
    block = json.dumps(coverage)
    assert LEDGER_DOC not in block and word not in block, block


async def test_one_answer_holds_every_note_together(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one search by a person who reads a collection holding an observed source
    they could present to, a source past the deadline of an acknowledgement it lacks and
    a hit whose live recheck fails does not answer `connect_to_read`, `source_withheld`
    and `recheck_unavailable` together with `complete` false, when one note takes the
    place of another, or when a note names an item, its address or a count of what its
    source holds."""
    from server.knowledge.app import connections
    from tests.integration import _in_process, _observed_copy
    from tests.integration._delegation import add_grant, add_namespace
    from tests.integration._resources import mirrored_sources_on

    set_query_tag("test.coverage_notes")
    mirrored_sources_on(monkeypatch)
    tag = uuid.uuid4().hex[:6]
    org, ns, upstream = unique_org("coverage-together"), f"team-{tag}", Upstream()
    presenter, reader = f"ada@{tag}.example.com", f"bob@{tag}.example.com"
    serve(monkeypatch, upstream)
    async with _in_process.served(monkeypatch) as http:
        from server.core.ch import get_client

        await add_namespace(get_client(), org, ns, classification="standard")
        for person in (presenter, reader):
            await add_grant(get_client(), org, ns, person, "viewer")
        observed = await _observed_copy.install(
            org, ns, f"Minutes of the {tag} meeting.", [presenter]
        )
        await _observed_copy.present(observed, presenter)
        uris = [f"https://drive.example.com/file/{n}" for n in range(3)]
        copies = await install(org, ns, uris, upstream, owner=reader, mirror=observed.mirror)
        upstream.rate_limited.add(copies[1].uri)
        await _withheld_source(org, ns, f"{QUERY} in the quarry ledger")
        _clock_moved(monkeypatch)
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
        answer = await Caller(http, org, ns, session).op(
            "knowledge.search", query=QUERY, top_k=20, recheck_permissions=3, coverage="full"
        )
    coverage = answer["coverage"]
    (failed,) = [h for h in answer["results"] if h["source_uri"] == copies[1].public_uri]
    assert coverage["recheck_unavailable"] == [failed["ref"]], coverage
    assert coverage["connect_to_read"] == [
        {
            "name": _observed_copy.NAME,
            "namespace": ns,
            "link": connections.connect_url(_observed_copy.KIND),
        }
    ], coverage
    assert coverage["source_withheld"] == [{"name": LEDGER, "namespace": ns}], coverage
    assert coverage["complete"] is False
    assert LEDGER_DOC not in {h["source_uri"] for h in answer["results"]}
    block = json.dumps(coverage)
    for copy in copies:
        assert copy.public_uri not in block and copy.uri not in block, block
    for leaked in (LEDGER_DOC, observed.public_uri, observed.mirror, _observed_copy.TITLE):
        assert leaked not in block, block
