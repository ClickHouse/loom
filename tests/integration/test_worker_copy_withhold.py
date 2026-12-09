"""The withhold bound of a source assigned to a worker subject, against ClickHouse and
the server: search and the list of documents leave out the copies of a source nobody
verified within the bound, delete nothing, and serve them again when the worker's next
turn ends without an error.

Each process of the server keeps a namespace's stamps for `STAMP_CACHE_SECONDS`, a test
back-dates a stamp behind their backs, and a worker's commit drops the stamp of the one
process that took it. So a case waits for the condition it expects, withheld or served
again, for at most that long (`within_cache_life`): no wait when no process holds a
stamp of the namespace yet.
"""

from __future__ import annotations

import os
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import overrides_adopted, within_cache_life
from tests.integration.test_knowledge_source_expiry import (
    _assign,
    _bound,
    _entry,
    _host,
    _imported,
    _left,
    _pass_over,
    connected,  # noqa: F401 — the fixture of a pass run in the test process
)
from tests.integration.test_source_worker_turn_ch import HOME, _assigned, _claimed, _post

TWO_DAYS = timedelta(days=2)
QUERY = "kiln firing log shelves before dusk"
# An exact key: a query of this one identifier runs the exact-key leg.
KEY = "kiln_log"


def _searched(base: str, token: str, org: str, **more: Any) -> set[tuple[str, str]]:
    """The (namespace, address) of every hit of a search of the org's home."""
    body = {"org": org, "namespace": HOME, "query": QUERY, "top_k": 20, **more}
    found = _post(base, token, "knowledge.search", body)
    assert found.status_code == 200, found.text[:300]
    # A search of one namespace leaves a hit's namespace empty.
    return {(hit["namespace"] or HOME, hit["source_uri"]) for hit in found.json()["results"]}


def _found(base: str, token: str, org: str, **more: Any) -> set[str]:
    return {uri for _namespace, uri in _searched(base, token, org, **more)}


def _listed(base: str, token: str, org: str) -> set[str]:
    listed = _post(base, token, "knowledge.list", {"org": org, "namespace": HOME, "limit": 100})
    assert listed.status_code == 200, listed.text[:300]
    return {row["source_uri"] for row in listed.json()["rows"]}


def _stored(ch_client: Any, org: str, prefix: str) -> tuple[int, int, int, Any]:
    """What the store holds under an address prefix of the org's home: live documents,
    chunks, the newest chunk version and the newest chunk write."""
    at = {"org": org, "ns": HOME, "prefix": prefix}
    where = (
        "org = {org:String} AND namespace = {ns:String} AND startsWith(source_uri, {prefix:String})"
    )
    (documents,) = ch_client.query(
        f"SELECT count() FROM loom.documents FINAL WHERE {where} AND superseded_at IS NULL",
        parameters=at,
    ).result_rows
    (chunks,) = ch_client.query(
        f"SELECT count(), max(doc_version), max(ingested_at) FROM loom.chunks WHERE {where}",
        parameters=at,
    ).result_rows
    return int(documents[0]), int(chunks[0]), int(chunks[1]), chunks[2]


def _keyed(ch_client: Any, org: str) -> None:
    """Give every chunk of the org's home the exact key `KEY`, as an extractor gives the
    block that defines it: a worker uploads text, and a text chunk has no key."""
    ch_client.command(
        "ALTER TABLE loom.chunks UPDATE keys = [{key:String}] WHERE org = {org:String}"
        " AND namespace = {ns:String} SETTINGS mutations_sync = 2",
        parameters={"org": org, "ns": HOME, "key": KEY},
    )


def _stale_and_fresh(
    base: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str, str]:
    """An org whose home holds one copy of a source nobody verified for two days and
    one of a source verified an hour ago, each with the key `KEY`, and of which the
    server has read no stamp: the org and the two copies' address prefixes, the
    withheld source's first."""
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, label)
    _assign(base, _host(mint_test_token, org), org, "fresh-notes")
    ids = _imported(base, worker, org, {"notes", "fresh-notes"})
    _keyed(ch_client, org)
    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    _left(ch_client, org, "fresh-notes", "ok", timedelta(hours=1))
    return org, f"source-doc:{ids['notes']}:", f"source-doc:{ids['fresh-notes']}:"


def _by_key(base: str, token: str, org: str) -> set[str]:
    """The addresses the exact-key leg found: the hits that say which key matched."""
    found = _post(
        base, token, "knowledge.search", {"org": org, "namespace": HOME, "query": KEY, "top_k": 20}
    )
    assert found.status_code == 200, found.text[:300]
    return {hit["source_uri"] for hit in found.json()["results"] if KEY in hit["keys_matched"]}


def _search_query(base: str, token: str, org: str) -> set[str]:
    """The addresses in the knowledge section of a `search.query`."""
    body = {"org": org, "namespace": HOME, "query": QUERY, "top_k": 20}
    found = _post(base, token, "search.query", body)
    assert found.status_code == 200, found.text[:300]
    return {hit["source_uri"] for hit in found.json()["knowledge"]["results"]}


def _stack(base: str, token: str, org: str) -> set[str]:
    """The addresses in the knowledge section of a `memory.stack`."""
    body = {"org": org, "namespace": HOME, "agent": "reader", "seed_query": QUERY}
    built = _post(
        base, token, "memory.stack", {**body, "include_knowledge": True, "knowledge_top_k": 20}
    )
    assert built.status_code == 200, built.text[:300]
    return {e["memory_key"] for e in built.json()["entries"] if e["section"] == "knowledge"}


# Each read that ranks chunks, by the leg it runs.
LEGS: dict[str, Any] = {
    "vector": lambda *at: _found(*at, search_mode="semantic"),
    "lexical": lambda *at: _found(*at, search_mode="lexical"),
    "keys": _by_key,
    "search.query": _search_query,
    "memory.stack": _stack,
}


async def _legs(ch_client: Any, org: str, *namespaces: str) -> dict[str, set[str]]:
    """The addresses each leg over `loom.chunks` returns for the org's home and
    `namespaces`, run in the test process: the vector leg asked with a stored chunk's
    own vector, the lexical leg and the exact-key leg."""
    from server.knowledge.app import search

    ((model, vector),) = ch_client.query(
        "SELECT embedding_model, embedding FROM loom.chunks WHERE org = {org:String}"
        " AND namespace = {ns:String} LIMIT 1",
        parameters={"org": org, "ns": HOME},
    ).result_rows
    q = search.HybridSearchQuery(
        org,
        (HOME, *namespaces),
        model,
        list(vector),
        20,
        keys=[KEY],
        tokens=["kiln", "firing"],
        idfs=[1.0, 1.0],
        avgdl=10.0,
    )
    return {
        "vector": {hit.source_uri for hit in await search.hybrid_search(q)},
        "lexical": {hit.source_uri for hit in await search.lexical_search(q)},
        "keys": {hit.source_uri for hit in await search.keys_search(q)},
    }


async def _listed_here(org: str, *namespaces: str) -> set[str]:
    """The addresses the list statement returns for the org's home and `namespaces`,
    run in the test process as `knowledge.list` runs it."""
    from server.knowledge.app import copy_freshness
    from server.knowledge.store import documents as documents_repo

    held = await copy_freshness.withheld(org, [HOME, *namespaces])
    rows = await documents_repo.list_with_chunk_counts(org, [HOME, *namespaces], exclude=held.sql)
    return {row["source_uri"] for row in rows}


def _reader(mint_test_token: Any, org: str, *namespaces: str) -> str:
    return str(
        mint_test_token(
            org=org, namespaces=list(namespaces) or [HOME], roles=["viewer"], subject="vera"
        )
    )


def _verified_again(base: str, worker: str, org: str) -> dict[str, Any]:
    """A turn of the org's one due source in which every document is unchanged: claimed
    and committed with nothing uploaded. The commit's answer."""
    turn = _claimed(base, worker, org)
    mine = {"org": org, "namespace": HOME, "name": turn["source"]["name"], "claim": turn["claim"]}
    done = _post(
        base,
        worker,
        "knowledge.source.worker.commit",
        {**mine, "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200, done.text[:300]
    return dict(done.json())


@pytest.mark.asyncio
async def test_copies_unverified_for_two_days_are_not_found_by_search_or_list(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy of a source not verified within the withhold bound is found by
    `knowledge.search` in any mode or listed by `knowledge.list`, or when withholding
    deletes a document or a chunk."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-two-days"
    )
    reader = _reader(mint_test_token, org)
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    prefix = f"source-doc:{source_id}:"
    before = _stored(ch_client, org, prefix)
    assert before[0] == 1 and before[1] >= 1

    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    assert await within_cache_life(lambda: not _found(control_plane_url, reader, org))
    for more in (
        {"search_mode": "semantic"},
        {"search_mode": "lexical"},
        {"search_mode": "lexical", "order": "recent"},
        {"namespace_scope": "this"},
    ):
        assert not _found(control_plane_url, reader, org, **more), more
    assert not _listed(control_plane_url, reader, org)
    assert _stored(ch_client, org, prefix) == before


@pytest.mark.asyncio
async def test_the_worker_verifies_and_they_are_found_again_with_no_embedder_call(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the copies of a withheld source are not served by search and the list
    within the cache's life after its worker's turn ends without an error, or when
    serving them again uploads, chunks or embeds anything: the source's chunk rows have
    not moved."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-verify"
    )
    reader = _reader(mint_test_token, org)
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    prefix = f"source-doc:{source_id}:"
    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    assert await within_cache_life(lambda: not _found(control_plane_url, reader, org))
    before = _stored(ch_client, org, prefix)

    answer = _verified_again(control_plane_url, worker, org)
    assert answer["status"] == "ok" and answer["retired"] == 0

    def served() -> bool:
        found = _found(control_plane_url, reader, org)
        return (
            len(found) == 1
            and all(uri.startswith(prefix) for uri in found)
            and _listed(control_plane_url, reader, org) == found
        )

    assert await within_cache_life(served)
    assert _stored(ch_client, org, prefix) == before


@pytest.mark.asyncio
async def test_copies_unverified_for_eight_days_are_deleted(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
) -> None:
    """Fails when the withhold bound keeps the retirement pass from deleting the copies
    of a source nobody verified within the copy age bound."""
    from server.knowledge.app import source_retirements as cleanup

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-eight-days"
    )
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    prefix = f"source-doc:{source_id}:"
    _left(ch_client, org, "notes", "ok", _bound() + timedelta(days=1))
    with _pass_over(_entry(org, "notes", source_id)):
        await cleanup.run_once()
    assert _stored(ch_client, org, prefix)[0] == 0
    assert not _found(control_plane_url, _reader(mint_test_token, org), org)


@pytest.mark.asyncio
async def test_a_fresh_source_and_a_persons_document_elsewhere_are_still_served(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a withheld source takes with it the copies of a source verified an
    hour ago, or a document at an ordinary address, in the same namespace."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-beside"
    )
    _assign(control_plane_url, _host(mint_test_token, org), org, "fresh-notes")
    ids = _imported(control_plane_url, worker, org, {"notes", "fresh-notes"})
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    own = {"source_uri": "ledgers/kiln.md", "content": "My own kiln firing log: shelves at dusk."}
    added = _post(
        control_plane_url, writer, "knowledge.add", {"org": org, "namespace": HOME, **own}
    )
    assert added.status_code == 200, added.text[:300]
    reader = _reader(mint_test_token, org)

    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    _left(ch_client, org, "fresh-notes", "ok", timedelta(hours=1))
    stale, fresh = f"source-doc:{ids['notes']}:", f"source-doc:{ids['fresh-notes']}:"

    def served() -> bool:
        return not any(uri.startswith(stale) for uri in _found(control_plane_url, reader, org))

    assert await within_cache_life(served)
    for read in (_found, _listed):
        uris = read(control_plane_url, reader, org)
        assert "ledgers/kiln.md" in uris and len(uris) == 2, uris
        assert any(uri.startswith(fresh) for uri in uris), uris


@pytest.mark.asyncio
async def test_a_members_document_under_a_withheld_prefix_is_withheld_with_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a document a member stored under a withheld source's address prefix is
    served while the source is withheld or deleted by it, when it is not served again
    once the worker verifies, or when the document at the same address in another
    namespace, searched in the same request, is ever left out."""
    from server.knowledge.domain.assigned_source import assigned_uri

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-member"
    )
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    inside = assigned_uri(source_id, "members-own")
    writer = mint_test_token(org=org, namespaces=[HOME, "annex"], roles=["writer"], subject="wes")
    for namespace in (HOME, "annex"):
        body = {"source_uri": inside, "content": "My own kiln firing log: shelves at dusk."}
        added = _post(
            control_plane_url, writer, "knowledge.add", {"org": org, "namespace": namespace, **body}
        )
        assert added.status_code == 200, added.text[:300]
    reader = _reader(mint_test_token, org, HOME, "annex")
    both = {"namespaces": [HOME, "annex"]}

    _left(ch_client, org, "notes", "ok", TWO_DAYS)

    def only_the_annex() -> bool:
        return _searched(control_plane_url, reader, org, **both) == {("annex", inside)}

    assert await within_cache_life(only_the_annex)
    assert inside not in _listed(control_plane_url, reader, org)
    assert _stored(ch_client, org, f"source-doc:{source_id}:")[0] == 2

    _verified_again(control_plane_url, worker, org)

    def served_again() -> bool:
        again = _searched(control_plane_url, reader, org, **both)
        return (
            {(HOME, inside), ("annex", inside)} <= again
            and len(again) == 3
            and inside in _listed(control_plane_url, reader, org)
        )

    assert await within_cache_life(served_again)


@pytest.mark.parametrize("leg", sorted(LEGS))
def test_every_leg_that_ranks_chunks_leaves_withheld_copies_out(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, leg: str
) -> None:
    """Fails when the vector leg, the lexical leg, the exact-key leg, the knowledge leg
    of `search.query` or the knowledge leg of `memory.stack` returns a copy of a source
    not verified within the withhold bound. Each returns the copy of a source verified
    an hour ago in the same namespace, so the leg ran and ranks a copy of that form."""
    org, stale, fresh = _stale_and_fresh(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-legs"
    )
    uris = LEGS[leg](control_plane_url, _reader(mint_test_token, org), org)
    assert any(uri.startswith(fresh) for uri in uris), uris
    assert not any(uri.startswith(stale) for uri in uris), uris


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["auth_off", "reserved_namespace", "answer_token"])
async def test_auth_off_a_reserved_namespace_and_an_answer_token_that_does_not_mirror_are_withheld_too(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
) -> None:
    """Fails when a withheld copy is served to a caller for whom no mirror plan is made:
    with authentication off, for a request that also names a reserved namespace, or
    for an answer token that does not mirror. The first two run the legs and the list
    statement in the test process; the token's request goes to the server. Each serves
    the copy of a source verified an hour ago."""
    from server.auth.jwt import mint_token
    from server.knowledge.app import copy_freshness
    from server.settings import settings

    org, stale, fresh = _stale_and_fresh(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-callers"
    )
    if caller == "answer_token":
        answer = mint_token(
            "vera",
            org,
            [HOME],
            ["viewer"],
            ttl_seconds=600,
            is_service_account=False,
            session_id=str(uuid.uuid4()),
            consumer="loom-assistant",
            jti="assistant-answer-" + str(uuid.uuid4()),
            session_protection=False,
            answer_mirrors=False,
        )
        reads = {
            "search": _found(control_plane_url, answer, org),
            "list": _listed(control_plane_url, answer, org),
        }
    else:
        if caller == "auth_off":
            monkeypatch.setattr(settings, "auth_required", False)
            assert not settings.auth_actually_required()
        beside = ("acl-" + "0" * 24,) if caller == "reserved_namespace" else ()
        copy_freshness.reset()
        try:
            reads = await _legs(ch_client, org, *beside)
            reads["list"] = await _listed_here(org, *beside)
        finally:
            copy_freshness.reset()
    for read, uris in reads.items():
        assert any(uri.startswith(fresh) for uri in uris), (read, uris)
        assert not any(uri.startswith(stale) for uri in uris), (read, uris)


def test_the_list_under_the_postgres_authority_leaves_them_out(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when `knowledge.list` of a server of the Postgres authority lists a copy of
    a source not verified within the withhold bound, or leaves out the copy of a source
    verified an hour ago. The list statement is the ClickHouse one under both
    authorities; the Postgres authority then keeps the rows its heads serve."""
    health = httpx.get(f"{control_plane_url}/v1/health", timeout=30).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    org, stale, fresh = _stale_and_fresh(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-postgres"
    )
    uris = _listed(control_plane_url, _reader(mint_test_token, org), org)
    assert any(uri.startswith(fresh) for uri in uris), uris
    assert not any(uri.startswith(stale) for uri in uris), uris


def test_the_statement_and_the_read_of_one_document_agree_on_every_address(ch_client: Any) -> None:
    """Fails when the WHERE term a statement takes and `Withheld.hides`, which a read of
    one document asks, disagree on an address: ClickHouse evaluates the term over the
    addresses the unit table lists."""
    from server.knowledge.app.copy_freshness import Withheld
    from server.knowledge.domain.assigned_source import assigned_uri

    one = "11111111-1111-4111-8111-111111111111"
    two = "22222222-2222-4222-8222-222222222222"
    rows = [
        ("docs", assigned_uri(one, "page")),
        ("docs", f"source-doc:{one}:a-members-own"),
        ("wiki", assigned_uri(one, "page")),
        ("docs", assigned_uri(two, "page")),
        ("down", assigned_uri(two, "page")),
        ("down", "source-doc:short"),
        ("down", "ledgers/ballast.md"),
        ("docs", "ledgers/ballast.md"),
        ("docs", f"notes/source-doc:{one}:page"),
        ("docs", f"source-doc:{one[:20]}"),
        ("docs", ""),
        ("wiki", f"source-doc:00002999{two[8:]}:page"),
    ]
    for held in (
        Withheld(frozenset({("docs", one)}), frozenset({"down"})),
        Withheld(pairs=frozenset({("docs", one), ("wiki", two)})),
        Withheld(unread=frozenset({"down", "wiki"})),
        # More pairs than one parameter carries: the term binds them in several.
        Withheld(
            pairs=frozenset({("docs", one)} | {("wiki", f"{n:08d}{two[8:]}") for n in range(3000)})
        ),
    ):
        params: dict[str, Any] = {"rows": rows}
        served = ch_client.query(
            "SELECT namespace, source_uri FROM (SELECT arrayJoin({rows:Array(Tuple(String, String))}) "
            f"AS row, row.1 AS namespace, row.2 AS source_uri) WHERE {held.sql(params)}",
            parameters=params,
        ).result_rows
        assert {tuple(row) for row in served} == {row for row in rows if not held.hides(*row)}


@pytest.mark.asyncio
async def test_stamps_that_cannot_be_read_withhold_every_assigned_copy(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request whose stamps cannot be read finds or lists a copy address, a
    fresh source's included, leaves out a document at an ordinary address, is not noted
    `copy_stamps_unread`, or keeps the failure so that the next request does not read
    again. The legs and the list statement run in the test process, where the registry
    read fails."""
    from server.knowledge.app import copy_freshness
    from server.knowledge.domain.assigned_source import assigned_uri
    from server.observability import degradations

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-unread"
    )
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    own = {"source_uri": "ledgers/kiln.md", "content": "My own kiln firing log: shelves at dusk."}
    added = _post(
        control_plane_url, writer, "knowledge.add", {"org": org, "namespace": HOME, **own}
    )
    assert added.status_code == 200, added.text[:300]
    _keyed(ch_client, org)
    reads = ("vector", "lexical", "keys", "list")

    async def read() -> dict[str, set[str]]:
        return {**await _legs(ch_client, org), "list": await _listed_here(org)}

    async def refused(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("registry down")

    own_only = {"ledgers/kiln.md"}
    copy_freshness.reset()
    degradations.begin()
    with monkeypatch.context() as patched:
        patched.setattr(copy_freshness.store, "assigned_in", refused)
        assert await read() == dict.fromkeys(reads, own_only)
        assert degradations.current() == ["knowledge: copy_stamps_unread"]
    # The failure was not kept: the next request reads the stamps and serves the copy.
    degradations.begin()
    served = own_only | {assigned_uri(source_id, "page-1")}
    assert await read() == dict.fromkeys(reads, served)
    assert degradations.current() == []
    copy_freshness.reset()


@pytest.mark.asyncio
async def test_the_smaller_of_the_two_bounds_applies(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a withhold bound set above the copy age bound withholds a copy that
    is inside the copy age bound: the copy age bound is then the one that applies."""
    name = "knowledge_source_worker_copy_withhold_seconds"
    key = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-smaller"
    )
    reader = _reader(mint_test_token, org)
    _imported(control_plane_url, worker, org, {"notes"})
    above = int(_bound().total_seconds()) * 2
    async with httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=30) as admin:
        try:
            made = await admin.post("/v1/admin/settings.set", json={"name": name, "value": above})
            assert made.status_code == 200, made.text[:300]
            await overrides_adopted()
            _left(ch_client, org, "notes", "ok", TWO_DAYS)
            # The stamp the server reads now, or the newer one it kept: both are served.
            assert len(_found(control_plane_url, reader, org)) == 1
        finally:
            cleared = await admin.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            assert cleared.status_code == 200, cleared.text[:300]
            await overrides_adopted()
    # Under the default bound again the same copy is withheld, with no new stamp.
    assert await within_cache_life(lambda: not _found(control_plane_url, reader, org))
