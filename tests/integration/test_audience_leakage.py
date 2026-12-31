"""Nothing the audience may not read leaks into a read made for it, against a live server
that requires a bearer.

The org is `_audience_world`'s: the caller `ana` reads the collections K, S, P and J, and
the group `g` reads K and P. Every content read in the registry, sent for `group:g`,
answers nothing of S or J; a `memory.search` page parked for the caller alone serves the
audience nothing of S or J; a namespace the audience does not read answers as one that does
not exist, on the op endpoint and the download; a token of another org learns nothing of
the org's groups and people; a route that cannot keep its answer to an audience refuses a
token bound to one and the `X-Loom-Audience` header, and MCP refuses the header; a mirrored
copy the caller reads reaches no other person's audience, not even as a count; and the
copy's catalogue card is in no answer for `public`.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._audience_world import (
    PHRASE,
    USER_ID,
    World,
    audience_world,
    fresh_audience_world,
    person_token,
    without_request_id,
)
from tests.integration._eventually import wait_until
from tests.integration._payloads import _Seed, _synth_payload
from tests.integration._resources import auth_on_sync, unique_org
from tests.integration.fixtures.access import (
    READER,
    Principal,
    Probe,
    _unsent,
    leak_probe,
    probe_reads,
)


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    """A server that admits a call without a bearer answers every caller alike, so the
    file skips there (the numbered integration parts run with auth off)."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("the server admits a call without a bearer: run with LOOM_AUTH_REQUIRED=true")


@pytest.fixture
def world(control_plane_url: str, mint_test_token: Any, ch_client: Any) -> World:
    return audience_world(control_plane_url, mint_test_token, ch_client)


def _group(world: World) -> str:
    return f"group:{world.group}"


def _seed(world: World) -> _Seed:
    """The walk's references: S's rows, and the words of S and J as its canaries."""
    seed = _Seed(world.org, world.s, world.k)
    seed.nonces = [world.words[world.s], world.words[world.j]]
    seed.keys = [f"note-{world.tag}", f"mine-{world.tag}"]
    seed.memory_ids = [world.memory_ids[world.s], str(uuid.uuid4())]
    seed.value_text = PHRASE
    seed.entity = "canary"
    return seed


def _content_reads() -> list[Any]:
    from server.operations.content import returns_content
    from server.operations.registry import ALL_OPERATIONS

    return [op for op in ALL_OPERATIONS if returns_content(op) and op.read_only]


# The reads the walk must reach: an empty walk would pass.
_CORE = {"knowledge.search", "knowledge.get", "memory.search", "memory.get_by_id", "memory.list"}


def test_no_content_read_for_a_group_returns_what_the_group_does_not_read(
    world: World,
) -> None:
    """Every content read in the registry, against S and against K, sent for `group:g`:
    no answer holds a word of S or J, and none fails on the server."""
    seed = _seed(world)
    leaks: dict[str, list[str]] = {}
    failed: dict[str, int] = {}
    answered: set[str] = set()
    for op in _content_reads():
        for namespace in (world.s, world.k):
            payload = _synth_payload(op.input_model, seed=seed, namespace=namespace)
            if payload is None:
                continue
            r = world.post(op.name, payload, audience=_group(world))
            label = f"{op.name}@{'S' if namespace == world.s else 'K'}"
            if r.status_code >= 500 and r.status_code != 503:
                failed[label] = r.status_code
            if r.status_code < 500 and r.status_code != 422:
                answered.add(op.name)
            if found := seed.leaked(r.text):
                leaks[label] = found
    assert not leaks, f"words the audience does not read: {leaks}"
    assert not failed, f"server failures: {failed}"
    assert _CORE <= answered, f"core reads not reached: {sorted(_CORE - answered)}"


@pytest.mark.parametrize(
    ("op", "extra"),
    [
        ("knowledge.search", {"namespace_scope": "all_mine"}),
        ("memory.search", {"agent": "a", "namespace_scope": "all_mine"}),
        ("search.query", {}),
    ],
)
def test_a_search_with_the_withheld_words_finds_nothing(
    world: World, op: str, extra: dict[str, Any]
) -> None:
    seed = _seed(world)
    for query in (world.words[world.s], world.words[world.j], PHRASE):
        body = {"namespace": world.k, "query": query, **extra}
        r = world.post(op, body, audience=_group(world))
        assert r.status_code == 200, r.text[:300]
        assert not seed.leaked(r.text), (op, query, seed.leaked(r.text))


def _parked_page(world: World, namespace: str, **extra: Any) -> tuple[dict[str, Any], str]:
    """Three more memories of `namespace` holding a fresh word (for `extra`'s user, when it
    names one), and the arguments of the page a `memory.search` of them cut with no
    audience parks, once the caller reads that page holding the word: the page and the
    word."""
    word = f"zqaud{uuid.uuid4().hex[:10]}"
    for i in range(3):
        world.ok(
            "memory.set",
            {
                "namespace": namespace,
                "agent": "a",
                "memory_key": f"page-{word}-{i}",
                "value": f"{word} {PHRASE} {i}",
                **extra,
            },
        )
    body = {
        "namespace": namespace,
        "agent": "a",
        "query": PHRASE,
        "search_mode": "lexical",
        "namespace_scope": "this",
        "top_k": 20,
        **extra,
    }

    def searchable() -> bool:
        found = world.post("memory.search", body)
        hits = found.json().get("results", []) if found.status_code == 200 else []
        return sum(word in hit["memory_key"] for hit in hits) == 3

    wait_until(searchable, max_wait=30, description="the memories are searchable")
    least = world.post("memory.search", {**body, "reply_chars": 1})
    assert least.status_code == 422, least.text[:300]
    budget = int(least.json()["detail"]["min_reply_chars"])
    cut = world.ok("memory.search", {**body, "reply_chars": budget})
    # The rest of the parked list in one page.
    page = {**cut["cut"]["next"]["arguments"], "reply_chars": 200_000}

    def parked() -> bool:
        served = world.post("memory.search", page)
        return served.status_code == 200 and word in served.text

    wait_until(parked, max_wait=30, description="the caller reads the parked page")
    return page, word


def test_a_memory_search_page_parked_for_the_caller_serves_an_audience_nothing_it_may_not_read(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
) -> None:
    """A `memory.search` cut with no audience parks the hits it left out, and the caller
    reads them on its page (the positive control). Read for `group:g`, a page of S answers
    as a page in a namespace that does not exist, and a page of one user's rows of K serves
    none of them."""
    # The extra rows match the assistant's question. Its count needs S's original pair.
    world = fresh_audience_world(control_plane_url, mint_test_token, ch_client)
    group = _group(world)
    page, word = _parked_page(world, world.s)
    held = world.post("memory.search", page, audience=group)
    unknown = {**page, "page": "page/0123456789abcdef0123@1"}
    missing = world.post("memory.search", unknown, audience=group)
    assert held.status_code == 403, held.text[:300]
    assert word not in held.text and world.words[world.s] not in held.text
    assert without_request_id(held) == without_request_id(missing)

    page, word = _parked_page(world, world.k, user_id=USER_ID)
    shared = {k: v for k, v in page.items() if k != "user_id"}
    narrowed = world.post("memory.search", shared, audience=group)
    assert narrowed.status_code < 500, narrowed.text[:300]
    assert word not in narrowed.text and world.user_word not in narrowed.text


def test_a_token_of_another_org_learns_nothing_of_its_groups_or_people(
    world: World, mint_test_token: Any
) -> None:
    """The org gate's refusal, the same whether the group or person exists there."""
    outsider = person_token(mint_test_token, unique_org("audience-out"), subject="carl")
    body = {"namespace": world.k, "query": PHRASE}
    answers = [
        without_request_id(world.post("knowledge.search", body, audience=name, token=outsider))
        for name in (_group(world), "group:nobody", "user:ana", "user:nobody")
    ]
    assert answers[0]["detail"]["code"] == "AUTH_INSUFFICIENT", answers[0]
    assert all(answer == answers[0] for answer in answers), answers


def test_a_group_of_another_org_is_no_group_of_this_one(world: World, mint_test_token: Any) -> None:
    other = unique_org("audience-other")
    idp = mint_test_token(org=other, namespaces=["*"], roles=["org_admin"], subject="other-idp")
    elsewhere = f"x{world.tag}"
    world.scim_group(elsewhere, "carl", idp=idp)
    body = {"namespace": world.k, "query": PHRASE}
    theirs = world.post("knowledge.search", body, audience=f"group:{elsewhere}")
    unknown = world.post("knowledge.search", body, audience="group:nobody")
    assert theirs.status_code == 422, theirs.text[:300]
    assert without_request_id(theirs) == without_request_id(unknown)


def _download(world: World, namespace: str, **headers: str) -> httpx.Response:
    return httpx.get(
        f"{world.base}/v1/knowledge.download",
        params={"org": world.org, "namespace": namespace, "source_uri": f"doc/{world.tag}"},
        headers={"Authorization": f"Bearer {world.token}", **headers},
        timeout=60,
    )


def test_a_namespace_the_audience_does_not_read_answers_as_one_that_does_not_exist(
    world: World,
) -> None:
    """On the op endpoint and the download, S under the audience answers as a collection
    that does not exist, but for its name."""
    absent = f"col-none-{world.tag}"
    uri = {"source_uri": f"doc/{world.tag}"}
    held = world.post("knowledge.get", {"namespace": world.s, **uri}, audience=_group(world))
    missing = world.post("knowledge.get", {"namespace": absent, **uri}, audience=_group(world))
    assert held.status_code == missing.status_code == 403, held.text[:300]
    as_missing = json.loads(json.dumps(without_request_id(missing)).replace(absent, world.s))
    assert without_request_id(held) == as_missing
    header = {"X-Loom-Audience": _group(world)}
    held, missing = _download(world, world.s, **header), _download(world, absent, **header)
    assert held.status_code == missing.status_code == 403, held.text[:300]
    assert held.json() == json.loads(missing.text.replace(absent, world.s))
    assert world.words[world.s] not in held.text


def test_the_download_is_served_for_the_audience_and_echoes_it(
    world: World, mint_test_token: Any
) -> None:
    served = _download(world, world.k, **{"X-Loom-Audience": _group(world).upper()})
    assert served.status_code == 200, served.text[:300]
    assert world.words[world.k] in served.text
    assert served.headers["X-Loom-Audience"] == _group(world)
    alone = _download(world, world.s)
    assert alone.status_code == 200 and "X-Loom-Audience" not in alone.headers
    bound = person_token(mint_test_token, world.org, aud_principal=_group(world))
    as_bound = {"Authorization": f"Bearer {bound}"}
    assert _download(world, world.k, **as_bound).headers.get("X-Loom-Audience") == _group(world)
    assert _download(world, world.s, **as_bound).status_code == 403


def test_a_route_that_cannot_keep_its_answer_refuses_a_bound_token_and_the_header(
    world: World, mint_test_token: Any
) -> None:
    bound = person_token(mint_test_token, world.org, aud_principal=_group(world))
    headers = {"Authorization": f"Bearer {bound}"}
    sent = {"Authorization": f"Bearer {world.token}", "X-Loom-Audience": _group(world)}
    for each in (headers, sent):
        refused = httpx.get(f"{world.base}/v1/me/service_accounts", headers=each, timeout=30)
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"]["reason"] == "audience_unsupported"
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    mcp = httpx.post(f"{world.base}/mcp", json=listing, headers=sent, timeout=30)
    assert mcp.status_code == 403, mcp.text[:300]
    assert mcp.json()["error"]["data"]["reason"] == "audience_unsupported"
    who = httpx.get(f"{world.base}/v1/whoami", headers=headers, timeout=30)
    assert who.status_code == 200 and who.json()["audience"] == _group(world), who.text[:300]
    plain = {"Authorization": f"Bearer {world.token}", "X-Loom-Audience": "Everyone"}
    asked = httpx.get(f"{world.base}/v1/whoami", headers=plain, timeout=30)
    assert asked.json()["audience"] == "everyone"


# ── a mirrored copy ───────────────────────────────────────────────────────

# A person of the namespace whom the copy's access list leaves out.
OTHER = Principal("bo")


@pytest.fixture
def probe(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> Probe:
    if not auth_on_sync(control_plane_url):
        pytest.skip("who reads a mirrored copy is checked only where sign-in is required")
    return leak_probe(control_plane_url, mint_test_token, ch_client, worker_source_org)


def test_a_mirrored_copy_never_reaches_another_persons_audience(probe: Probe) -> None:
    """The reader the copy's list names reads it for itself, and nothing of it for a
    person of the namespace the list leaves out: no content read and no download names
    its word, title or addresses but as an echo of what the call sent."""
    from server.operations.content import returns_content
    from server.operations.registry import OPERATIONS_BY_NAME

    probe.bearer(OTHER)
    audience = f"user:{OTHER.name}"
    hidden = (probe.word, probe.title, probe.address, probe.copy_uri)
    for op, body in probe_reads(probe):
        spec = OPERATIONS_BY_NAME.get(op)
        if spec is None or not returns_content(spec):
            continue
        sent = {**body, "audience": audience}
        seen = probe.read(READER, op, sent)
        assert seen.status_code != 500, (op, seen.text[:300])
        leaked = [s for s in hidden if s in _unsent(seen, sent.values())]
        assert not leaked, (op, leaked, seen.text[:400])

    def download(uri: str, **headers: str) -> httpx.Response:
        return httpx.get(
            f"{probe.base}/v1/knowledge.download",
            params={"org": probe.org, "namespace": probe.namespace, "source_uri": uri},
            headers={"Authorization": f"Bearer {probe.bearer(READER)}", **headers},
            timeout=60,
        )

    uris = (probe.address, probe.copy_uri)
    served = [uri for uri in uris if probe.word in download(uri).text]
    assert served, "the reader downloads the copy for itself: the case would be vacuous"
    for uri in uris:
        narrowed = download(uri, **{"X-Loom-Audience": audience})
        assert probe.word not in narrowed.text, uri
        if uri in served:
            assert narrowed.status_code == 404, narrowed.text[:300]


def test_a_mirrored_card_is_absent_for_the_public(probe: Probe) -> None:
    """The reader the copy's list names fetches the mirrored source's catalogue card for
    itself; for `public` the card is in no `knowledge.catalog` answer, and a fetch of its
    `catalog://` address answers as one of a card that does not exist."""
    from server.knowledge.domain.catalog_card import card_uri

    address = card_uri(probe.namespace, probe.source)
    absent = card_uri(probe.namespace, f"none-{probe.word}")

    def fetch(uri: str, **audience: str) -> httpx.Response:
        return probe.read(READER, "knowledge.get", {"source_uri": uri, **audience})

    own = fetch(address)
    assert own.status_code == 200 and own.json()["found"] is True, own.text[:300]
    held, missing = fetch(address, audience="public"), fetch(absent, audience="public")
    assert held.status_code == missing.status_code, held.text[:300]
    as_missing = json.loads(json.dumps(without_request_id(missing)).replace(absent, address))
    assert without_request_id(held) == as_missing
    listed = probe.read(READER, "knowledge.catalog", {"audience": "public"})
    assert listed.status_code < 500, listed.text[:300]
    hidden = (probe.word, probe.title, probe.address, probe.copy_uri, address)
    assert not [s for s in hidden if s in listed.text], listed.text[:400]


def test_a_mirrored_copy_is_not_counted_for_another_persons_audience(probe: Probe) -> None:
    """The reader's search for that person holds no count of the copy: its `withheld` is
    the one of the same search in the control org, whose mirror holds nothing, and has no
    `audience` count. A read for an audience reads no mirrored copy and no count covers
    them, so in both orgs, each with the source registered, the documents leg is partly
    searched for the audience and the answer is not complete."""
    audience = f"user:{OTHER.name}"
    body = {"query": f"{probe.word} beacon reef harbour", "coverage": "full", "audience": audience}
    withheld = []
    for org in (probe.org, probe.control):
        probe.bearer(OTHER, org)
        answer = probe.read(READER, "knowledge.search", body, org=org)
        assert answer.status_code == 200, answer.text[:300]
        assert probe.word not in answer.text
        coverage = answer.json()["coverage"]
        withheld.append(coverage.get("withheld", {}))
        documents = [leg for leg in coverage["legs"] if leg["leg"] == "knowledge"]
        legs = [(leg["state"], leg.get("reason")) for leg in documents]
        assert legs == [("partial", "audience")], (org, coverage["legs"])
        assert coverage["complete"] is False, coverage
    assert withheld[0] == withheld[1] and "audience" not in withheld[0], withheld
