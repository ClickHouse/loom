"""Content reads under an audience, against a live server that requires a bearer.

A read names who will read its answer (`audience`: the field, the `X-Loom-Audience`
header or a token's `aud_principal` claim), and the server serves only what both the
caller and that audience may read, echoes the audience, records it on the ledger and
the read receipts, and answers a namespace the audience does not read as one the caller
cannot read. The org is `_audience_world`'s: the caller `ana` reads the collections K,
S, P and J and the memory namespaces M and N; the group `g` reads K, everyone reads P,
the group `h` reads J, `bob` reads K, J and M by grants of his own, and no one but ana
reads S and N.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._audience_world import (
    OTHER,
    PHRASE,
    READER,
    World,
    audience_world,
    person_token,
    without_request_id,
)
from tests.integration._eventually import wait_until
from tests.integration._resources import auth_on_sync


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    """A server that admits a call without a bearer answers every caller alike, so the
    file skips there (the numbered integration parts run with auth off)."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("the server admits a call without a bearer: run with LOOM_AUTH_REQUIRED=true")


@pytest.fixture
def world(control_plane_url: str, mint_test_token: Any, ch_client: Any) -> World:
    return audience_world(control_plane_url, mint_test_token, ch_client)


def _search(world: World, **kw: Any) -> httpx.Response:
    body = {
        "namespace": world.k,
        "namespace_scope": "all_mine",
        "query": PHRASE,
        "top_k": 50,
        "coverage": "full",
    }
    return world.post("knowledge.search", body, **kw)


def _served(world: World, answer: httpx.Response) -> set[str]:
    """The collections whose word the answer holds."""
    assert answer.status_code == 200, answer.text[:400]
    return {ns for ns, word in world.words.items() if word in answer.text}


def test_a_group_audience_is_served_what_both_the_caller_and_the_group_read(
    world: World,
) -> None:
    """The group reads K, and P through everyone; S it does not read, and of the two
    groups only `h` holds a grant on J, though every member of `g` is in `h`. The search's
    leg stays searched and counts the documents of S and J it withheld, so the answer is
    not complete; its summary states no such count, and its coverage names no collection
    the audience does not read."""
    alone = _search(world)
    assert _served(world, alone) == {world.k, world.s, world.p, world.j}, "the control"
    assert "audience" not in alone.json()

    answer = _search(world, audience=f"group:{world.group}")
    assert _served(world, answer) == {world.k, world.p}
    out = answer.json()
    assert out["audience"] == f"group:{world.group}"
    coverage = out["coverage"]
    assert coverage["complete"] is False
    assert coverage["withheld"].get("audience") == 2, coverage
    assert not any(leg.get("reason") == "audience" for leg in coverage["legs"]), coverage["legs"]
    assert "not readable by the audience" not in coverage["summary"]
    named = json.dumps(coverage)
    assert world.s not in named and world.j not in named


def test_a_caller_counts_nothing_it_cannot_read(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """bob reads K, P and J and not S. For `group:g` his search counts J's document
    alone, in this org and in the same org without S, so the count tells him nothing of
    S; ana's counts S's document too."""
    counted: dict[tuple[str, bool], int] = {}
    for with_s in (True, False):
        world = audience_world(control_plane_url, mint_test_token, ch_client, with_s=with_s)
        bob = person_token(mint_test_token, world.org, subject=OTHER)
        assert _served(world, _search(world, token=bob)) == {world.k, world.p, world.j}
        for caller, token in ((READER, None), (OTHER, bob)):
            answer = _search(world, audience=f"group:{world.group}", token=token)
            assert _served(world, answer) == {world.k, world.p}
            withheld = answer.json()["coverage"].get("withheld", {})
            counted[caller, with_s] = withheld.get("audience", 0)
    assert counted[OTHER, True] == counted[OTHER, False] == 1, counted
    assert (counted[READER, True], counted[READER, False]) == (2, 1), "the control"


def test_a_memory_search_for_an_audience_serves_a_full_page_and_counts_what_it_cut(
    world: World,
) -> None:
    """ana searches her memory namespaces for `user:bob`, who reads M and not N. The page
    is M's three memories, and the count holds N's memory, the nearest of all, which the
    answer neither serves nor names."""
    body = {
        "namespace": world.m,
        "namespace_scope": "all_mine",
        "agent": "a",
        "query": PHRASE,
        "top_k": len(world.m_words),
        "coverage": "full",
    }
    answer = world.post("memory.search", body, audience=f"user:{OTHER}")
    assert answer.status_code == 200, answer.text[:400]
    out = answer.json()
    assert out["audience"] == f"user:{OTHER}"
    assert len(out["results"]) == len(world.m_words), out["results"]
    assert all(word in answer.text for word in world.m_words), answer.text[:400]
    assert world.n_key not in answer.text
    coverage = out["coverage"]
    assert coverage["withheld"].get("audience") == 1, coverage
    assert coverage["complete"] is False
    memory = [leg for leg in coverage["legs"] if leg["leg"] == "memory"]
    assert [(leg["state"], leg.get("reason")) for leg in memory] == [("searched", None)], memory
    assert world.n not in json.dumps(coverage)


def test_a_memory_of_one_user_keeps_the_memory_leg_partial_for_an_audience(
    world: World,
) -> None:
    """K holds a memory of one user, which a read for an audience never serves and no
    count covers: ana's search of K and her memory namespaces for `user:bob`, who reads
    K, serves none of it, and its memory leg reads partly searched for the audience."""
    body = {
        "namespace": world.k,
        "namespace_scope": "all_mine",
        "agent": "a",
        "query": PHRASE,
        "coverage": "full",
    }
    answer = world.post("memory.search", body, audience=f"user:{OTHER}")
    assert answer.status_code == 200, answer.text[:400]
    assert world.user_word not in answer.text
    coverage = answer.json()["coverage"]
    memory = [leg for leg in coverage["legs"] if leg["leg"] == "memory"]
    assert [(leg["state"], leg.get("reason")) for leg in memory] == [("partial", "audience")]
    assert coverage["complete"] is False


def test_the_reading_person_as_the_audience_narrows_nothing(world: World) -> None:
    for spelling in (f"user:{READER}", f"User:{READER.upper()}@Example.com"):
        answer = _search(world, audience=spelling)
        assert _served(world, answer) == {world.k, world.s, world.p, world.j}
        assert answer.json()["audience"] == spelling.lower(), "the spelling sent, lower-cased"


def test_the_header_and_a_bound_token_name_the_audience_as_the_field_does(
    world: World, mint_test_token: Any
) -> None:
    group = f"group:{world.group}"
    by_header = _search(world, header=group.upper())
    assert _served(world, by_header) == {world.k, world.p}
    assert by_header.json()["audience"] == group

    conflict = _search(world, audience=group, header="everyone")
    assert conflict.status_code == 400, conflict.text[:300]
    assert conflict.json()["detail"]["reason"] == "audience_conflict"

    bound = person_token(mint_test_token, world.org, aud_principal=group)
    answer = _search(world, token=bound)
    assert _served(world, answer) == {world.k, world.p}
    assert answer.json()["audience"] == group
    other = _search(world, token=bound, audience="everyone")
    assert other.status_code == 403, other.text[:300]
    assert other.json()["detail"]["reason"] == "audience_bound"


def test_an_audience_that_names_no_group_or_person_of_the_org_is_refused(
    world: World,
) -> None:
    """Before any read, in the words of an absent group or person, whatever the name."""
    for name, other in (("group:nobody", "group:absent"), ("user:nobody", "user:x@example.com")):
        first, second = _search(world, audience=name), _search(world, audience=other)
        assert first.status_code == 422, first.text[:300]
        assert first.json()["detail"]["reason"] == "audience_unresolved"
        assert without_request_id(first) == without_request_id(second)


def test_a_row_the_audience_does_not_read_answers_as_a_missing_one(world: World) -> None:
    group = f"group:{world.group}"
    held = world.post("memory.get_by_id", {"memory_id": world.memory_ids[world.s]}, audience=group)
    missing = world.post("memory.get_by_id", {"memory_id": str(uuid.uuid4())}, audience=group)
    assert held.status_code == missing.status_code, (held.text[:300], missing.text[:300])
    assert world.words[world.s] not in held.text
    body = {k: v for k, v in without_request_id(held).items() if k != "memory_id"}
    assert body == {k: v for k, v in without_request_id(missing).items() if k != "memory_id"}
    readable = world.post(
        "memory.get_by_id", {"memory_id": world.memory_ids[world.k]}, audience=group
    )
    assert world.words[world.k] in readable.text, "the control"


def test_the_rows_of_one_user_never_reach_an_audience(world: World) -> None:
    group = f"group:{world.group}"
    body = {"namespace": world.k, "agent": "a"}
    listed = world.post("memory.list", body, audience=group)
    assert listed.status_code == 200, listed.text[:300]
    assert world.words[world.k] in listed.text and world.user_word not in listed.text
    named = world.post("memory.list", {**body, "user_id": f"{READER}-user"}, audience=group)
    assert named.status_code == 403, named.text[:300]
    assert named.json()["detail"]["reason"] == "audience_user_rows"
    mine = world.post("memory.list", {**body, "user_id": f"{READER}-user"})
    assert world.user_word in mine.text, "the control"


def test_a_recall_for_an_audience_holds_no_turn_of_a_session_only_its_writers_read(
    world: World,
) -> None:
    """M does not record conversations, so bob, who reads M, reads there only the sessions
    he wrote. ana keeps a turn of a session of her own in M, stored for no one user, and
    her recall finds it. Read for `user:bob`, the same recall holds no turn and counts
    none."""
    word = f"zqaud{uuid.uuid4().hex[:10]}"
    session = f"standup-{word}"
    # The turn holds no word of `PHRASE`, so a fact extracted from it ranks below M's
    # memories in the searches the other cases make.
    said = {"role": "user", "content": f"The standup {word} moved to Tuesday"}
    kept = {"namespace": world.m, "agent": "a", "session_id": session, "messages": [said]}
    world.ok("memory.set_from_messages", kept)
    asked = {"namespace": world.m, "agent": "*", "query": word}

    def recalled() -> list[str]:
        return [turn["session_id"] for turn in world.ok("memory.recall", asked)["turns"]]

    wait_until(lambda: recalled() == [session], description="ana recalls her own turn")
    answer = world.ok("memory.recall", asked, audience=f"user:{OTHER}")
    assert answer["audience"] == f"user:{OTHER}"
    assert (answer["turns"], answer["total_matched"]) == ([], 0)


@pytest.mark.parametrize(
    ("op", "extra"),
    [
        ("knowledge.search", {}),
        ("search.query", {"query": PHRASE}),
        ("knowledge.get", {}),
        ("memory.search", {"agent": "a", "query": PHRASE}),
    ],
)
def test_the_answer_the_ledger_and_the_receipts_record_the_audience(
    world: World, ch_client: Any, op: str, extra: dict[str, Any]
) -> None:
    """Each read of K for the group echoes the audience; its ledger row names it, and so
    does every receipt of the items its answer carried."""
    group = f"group:{world.group}"
    if op == "knowledge.search":
        answer = _search(world, audience=group)
    else:
        body = {"namespace": world.k, **extra}
        if op == "knowledge.get":
            body["source_uri"] = f"doc/{world.tag}"
        answer = world.post(op, body, audience=group)
    assert world.words[world.k] in answer.text, answer.text[:400]
    assert answer.json()["audience"] == group
    request_id = answer.headers["X-Request-Id"]

    def named(table: str) -> list[Any]:
        return [
            row[0]
            for row in ch_client.query(
                f"SELECT audience FROM {table}"
                " WHERE org = {org:String} AND request_id = {rid:String}",
                parameters={"org": world.org, "rid": request_id},
            ).result_rows
        ]

    def receipted() -> bool:
        receipts = named("loom.read_receipts")
        return bool(receipts) and all(list(r) == [group] for r in receipts)

    wait_until(
        lambda: group in named("loom.agent_events"),
        description=f"the ledger row of {op} names its audience",
    )
    wait_until(receipted, description=f"the receipts of {op} name its audience")


def test_the_assistant_reads_only_what_its_audience_reads(world: World) -> None:
    answer = world.post(
        "assistant.ask",
        {"namespace": world.k, "question": PHRASE, "namespaces": [world.s]},
        audience=f"group:{world.group}",
    )
    detail = answer.json().get("detail") or {}
    if detail.get("reason") == "not_configured":
        pytest.skip("the assistant is off on this server")
    assert answer.status_code == 200, answer.text[:300]
    body = answer.json()
    # ana reads S and the group does not: S is left out and counted, never named.
    assert body["namespaces_read"] == [world.k]
    assert body["namespaces_unread_count"] == 1
    assert body["audience"] == f"group:{world.group}"


def test_the_capabilities_report_the_audience(world: World) -> None:
    caps = world.ok("ops.capabilities", {})
    assert caps["audience"] == "enforced"
    assert caps["assistant_audience"] == "enforced"
