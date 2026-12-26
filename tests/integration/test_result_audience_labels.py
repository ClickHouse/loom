"""Each search hit names who may read it (`audience_label`), against a live server that
requires a bearer, so a bot can keep a reply to what its audience may see.

The org is `_audience_world`'s: the caller `ana` reads the collections K, S, P and J; the
group `g` reads K, everyone reads P, the group `h` reads J, and no one but ana reads S.
The person `bob` reads K and J by grants of his own, and P. K holds a memory of one user
too. Read for an audience, a hit of a collection the grants decide reads as that
audience, as the request spelled it; read for the caller alone it keeps its collection's
label. A hit's label depends on the hit alone, never on what else its caller reads, and
another org's collection of K's name keeps its own label.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from loom import postable

from tests.integration._audience_world import (
    OTHER,
    PHRASE,
    READER,
    World,
    audience_world,
    person_token,
)
from tests.integration._resources import past_rate_limit_sync, unique_org

# The lists of a section, or of an answer, that hold hits.
_HIT_LISTS = ("results", "taken_up_results", "private_results", "closest", "nearest")
# The fields that name a hit, the first one it holds.
_REF_FIELDS = ("ref", "memory_key", "url", "source_uri")
# The caller CI's integration servers trust to act for a person (LOOM_TRUSTED_CALLERS).
_TRUSTED = "gateway"


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    r = httpx.get(f"{control_plane_url}/v1/me/service_accounts", timeout=10.0)
    assert r.status_code == 401, (
        f"a call without a bearer got {r.status_code}: run this file against a server "
        "with LOOM_AUTH_REQUIRED=true"
    )


@pytest.fixture
def world(control_plane_url: str, mint_test_token: Any, ch_client: Any) -> World:
    return audience_world(control_plane_url, mint_test_token, ch_client)


def _hits(answer: dict[str, Any]) -> list[tuple[dict[str, Any], str | None]]:
    """Each hit of a `search.query` answer's sections, with its label or its section's."""
    found: list[tuple[dict[str, Any], str | None]] = []
    for section in answer.values():
        if not isinstance(section, dict):
            continue
        for key in _HIT_LISTS:
            for hit in section.get(key) or []:
                if isinstance(hit, dict):
                    found.append((hit, hit.get("audience_label") or section.get("audience_label")))
    return found


def _labels_by_hit(answer: dict[str, Any]) -> dict[str, str | None]:
    """The label of each hit of a `search.query` answer that names itself, by section and
    name."""
    found: dict[str, str | None] = {}
    for name, section in answer.items():
        if not isinstance(section, dict):
            continue
        for key in _HIT_LISTS:
            for hit in section.get(key) or []:
                if not isinstance(hit, dict):
                    continue
                if ref := next((hit[f] for f in _REF_FIELDS if hit.get(f)), ""):
                    label = hit.get("audience_label") or section.get("audience_label")
                    found[f"{name}:{ref}"] = label
    return found


def _of(world: World, namespace: str, hit: dict[str, Any]) -> bool:
    """Whether `hit` holds the word of `namespace`'s document or shared memory."""
    return world.words[namespace] in json.dumps(hit, default=str)


def _same(a: list[Any], b: list[Any]) -> bool:
    return sorted(json.dumps(h, sort_keys=True) for h in a) == sorted(
        json.dumps(h, sort_keys=True) for h in b
    )


def test_a_read_for_a_group_labels_each_hit_with_the_group_or_a_wider_audience(
    world: World,
) -> None:
    group = f"group:{world.group}"
    answer = world.ok("search.query", {"namespace": world.k, "query": PHRASE}, audience=group)
    hits = _hits(answer)
    assert any(_of(world, world.k, h) for h, _ in hits), json.dumps(answer)[:400]
    assert {label for _, label in hits} <= {group, "internal", "public"}
    for hit, label in hits:
        if _of(world, world.k, hit):
            assert label == group, hit
        if _of(world, world.p, hit):
            assert label == "internal", hit
    assert postable(answer, group).refused == []
    assert postable(answer, group.upper()).refused == []
    in_group = [h for h, label in hits if label == group]
    assert in_group, "the control"
    assert _same(postable(answer, "everyone").refused, in_group)


def test_a_read_for_the_caller_alone_keeps_each_collections_label(world: World) -> None:
    group = f"group:{world.group}"
    alone = world.ok("search.query", {"namespace": world.k, "query": PHRASE})
    of_k = [(h, label) for h, label in _hits(alone) if _of(world, world.k, h)]
    assert of_k, json.dumps(alone)[:400]
    assert {label for _, label in of_k} == {"members"}
    assert not postable([h for h, _ in of_k], group).kept

    body = {"namespace": world.k, "agent": "a", "user_id": f"{READER}-user", "query": PHRASE}
    mine = world.ok("memory.search", body)
    labels = {h["memory_key"]: h.get("audience_label") for h in mine["results"]}
    assert labels.get(f"mine-{world.tag}") == "personal", labels
    assert set(labels.values()) <= {"members", "personal"}
    assert postable(mine, group).kept == []


def test_a_read_for_the_person_by_address_labels_hits_with_the_address_sent(
    world: World,
) -> None:
    sent = f"User:{READER.upper()}@Example.com"
    answer = world.ok("search.query", {"namespace": world.k, "query": PHRASE}, audience=sent)
    echo = sent.lower()
    hits = _hits(answer)
    assert any(_of(world, world.s, h) for h, _ in hits), json.dumps(answer)[:400]
    labels = {label for _, label in hits}
    assert labels <= {echo, "internal", "public", "personal"}
    assert f"user:{READER}" not in labels, "the login handle is never a label"
    refused = postable(answer, sent).refused
    assert all(label == "personal" for h, label in hits if h in refused)


def test_a_bot_reading_for_the_person_before_she_consents_labels_hits_with_the_address_sent(
    world: World, mint_test_token: Any
) -> None:
    """A bot registered to read as people with their consent reads for ana's address with
    its own token, before she consents, which narrows the read to what both read without
    her own rows: every hit reads the address as the request spelled it, `internal` or
    `public`, never her login handle or `personal`, and the bot may post each of them to
    her."""
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    operator = mint_test_token(
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="operator@example.com",
        is_service_account=False,
    )
    body = {
        "name": bot,
        "org": world.org,
        "namespace_roles": [f"{world.k}=viewer", f"{world.p}=viewer"],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": ["https://bot.example.com/back"],
    }
    made = past_rate_limit_sync(
        lambda: httpx.post(
            f"{world.base}/v1/admin/bots.create",
            json=body,
            headers={"Authorization": f"Bearer {operator}"},
            timeout=30,
        )
    )
    assert made.status_code == 200, made.text[:400]
    # A collection is read only through grants.
    world.ok("grants.create", {"namespace": world.k, "subject": f"sa:{bot}", "role": "viewer"})
    token = mint_test_token(
        org=world.org, namespaces=[world.k, world.p], roles=["viewer"], subject=f"sa:{bot}"
    )
    sent = f"User:{READER.upper()}@Example.com"
    r = world.post(
        "search.query", {"namespace": world.k, "query": PHRASE}, audience=sent, token=token
    )
    assert r.status_code == 200, r.text[:400]
    answer = r.json()
    echo = sent.lower()
    assert answer["audience"] == echo
    assert answer["coverage"]["delegation"] == "absent", answer["coverage"]
    hits = _hits(answer)
    assert any(_of(world, world.k, h) for h, _ in hits), json.dumps(answer)[:400]
    assert world.user_word not in r.text, "a narrowed read serves no row of one user"
    labels = {label for _, label in hits}
    assert labels <= {echo, "internal", "public"}, labels
    assert all(label == echo for h, label in hits if _of(world, world.k, h))
    assert postable(answer, sent).refused == []


def test_a_bot_acting_for_the_person_labels_hits_with_the_address_sent(
    world: World, mint_test_token: Any
) -> None:
    """A trusted caller acting for ana by attribution, reading for her address, is narrowed
    to what she reads without her own rows: every hit reads the address as the request
    spelled it, `internal` or `public`, never her login handle or `personal`, and the bot
    may post each of them to her."""
    bot = mint_test_token(org=world.org, namespaces=["*"], roles=["viewer"], subject=_TRUSTED)
    headers = {"Authorization": f"Bearer {bot}", "X-Loom-On-Behalf-Of": READER}
    who = httpx.get(f"{world.base}/v1/whoami", headers=headers, timeout=30)
    if who.json().get("effective_subject") != READER:
        pytest.skip(f"the server under test does not trust `{_TRUSTED}` (LOOM_TRUSTED_CALLERS)")
    sent = f"User:{READER.upper()}@Example.com"
    body = {"org": world.org, "namespace": world.k, "query": PHRASE, "audience": sent}
    r = past_rate_limit_sync(
        lambda: httpx.post(f"{world.base}/v1/search.query", json=body, headers=headers, timeout=60)
    )
    assert r.status_code == 200, r.text[:400]
    answer = r.json()
    echo = sent.lower()
    assert answer["audience"] == echo
    hits = _hits(answer)
    assert any(_of(world, world.k, h) for h, _ in hits), json.dumps(answer)[:400]
    assert world.user_word not in r.text, "a narrowed read serves no row of one user"
    labels = {label for _, label in hits}
    assert labels <= {echo, "internal", "public"}, labels
    assert all(label == echo for h, label in hits if _of(world, world.k, h))
    assert postable(answer, sent).refused == []


def test_a_hits_label_depends_on_the_hit_and_never_on_its_caller(
    world: World, mint_test_token: Any
) -> None:
    """ana reads S besides what bob reads: each hit both are served carries one label in
    both answers, with no audience and for the group, and bob's answer holds nothing of
    S, nor a label that names it."""
    bob = person_token(mint_test_token, world.org, OTHER)
    body = {"namespace": world.k, "query": PHRASE}
    for audience in (None, f"group:{world.group}"):
        ours = world.ok("search.query", body, audience=audience)
        theirs = world.ok("search.query", body, audience=audience, token=bob)
        mine, his = _labels_by_hit(ours), _labels_by_hit(theirs)
        both = mine.keys() & his.keys()
        assert both, (audience, json.dumps(theirs)[:400])
        assert {k: mine[k] for k in both} == {k: his[k] for k in both}, audience
        assert world.words[world.s] not in json.dumps(theirs)
        assert not any(world.s in str(label) for label in his.values())


def test_a_read_for_a_group_never_labels_a_hit_with_a_collection_the_group_cannot_read(
    world: World,
) -> None:
    group = f"group:{world.group}"
    answer = world.ok("search.query", {"namespace": world.k, "query": PHRASE}, audience=group)
    text = json.dumps(answer, default=str)
    for unread in (world.s, world.j):
        assert world.words[unread] not in text
        assert not any(unread in str(label) for _, label in _hits(answer))


def test_a_collection_of_the_same_name_in_another_org_reads_that_orgs_label(
    world: World, mint_test_token: Any
) -> None:
    """The label lookup is keyed by org: K's name, granted to everyone in another org,
    reads `internal` for that org's caller and `members` here, and neither answer holds
    the other's hits."""
    org = unique_org("audience-twin")
    twin = World(
        base=world.base,
        org=org,
        tag=world.tag,
        token=person_token(mint_test_token, org),
        idp="",
        k=world.k,
        s="",
        p="",
        j="",
        group="",
        other_group="",
        m="",
        n="",
    )
    word = f"zqaud{uuid.uuid4().hex[:10]}"
    text = f"{word} {PHRASE}"
    twin.ok("collection.create", {"namespace": world.k})
    twin.ok("grants.create", {"namespace": world.k, "subject": "everyone", "role": "viewer"})
    twin.ok("knowledge.upsert", {"namespace": world.k, "source_uri": "doc/twin", "content": text})
    twin.ok(
        "memory.set",
        {
            "namespace": world.k,
            "agent": "a",
            "memory_key": f"twin-{world.tag}",
            "value": text,
            "wait_for_verdict": True,
        },
    )
    body = {"namespace": world.k, "query": PHRASE}
    theirs, ours = twin.ok("search.query", body), world.ok("search.query", body)
    of_twin = {label for h, label in _hits(theirs) if word in json.dumps(h, default=str)}
    of_k = {label for h, label in _hits(ours) if _of(world, world.k, h)}
    assert of_twin == {"internal"}, json.dumps(theirs)[:400]
    assert of_k == {"members"}, json.dumps(ours)[:400]
    assert word not in json.dumps(ours) and world.words[world.k] not in json.dumps(theirs)


def test_loom_search_for_a_group_states_the_labels_its_meta_lists(
    world: World, mint_test_token: Any
) -> None:
    group = f"group:{world.group}"
    bound = person_token(mint_test_token, world.org, aud_principal=group)
    call = {"name": "loom_search", "arguments": {"query": PHRASE, "namespace": world.k}}
    r = past_rate_limit_sync(
        lambda: httpx.post(
            f"{world.base}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={
                "Authorization": f"Bearer {bound}",
                "Mcp-Session-Id": uuid.uuid4().hex,
                "Accept": "application/json, text/event-stream",
            },
            timeout=60,
        )
    )
    assert r.status_code == 200, r.text[:400]
    result = r.json()["result"]
    assert result.get("isError") is not True, json.dumps(result)[:400]
    served = result["structuredContent"]
    shown = {label for _, label in _hits(served)}
    assert shown and shown <= {group, "internal", "public"}, shown
    ifc = result["_meta"]["ifc"]
    assert set(ifc["audience_labels"]) == shown
    assert ifc["unlabelled"] == 0
    assert postable(ifc["items"], group).refused == []
    assert postable(served, group).refused == []
