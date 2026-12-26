"""A source assigned with `identity_stream` over HTTP: its worker is offered an identity
turn before its document turn, sends the source's users and groups with
`knowledge.source.worker.put_identities`, and the source's sync answer shows the
identity clock; nobody but the source's worker subject holding the identity claim is
answered by the op.

On a mirrored source, against a server that requires sign-in, the stored memberships
admit a group's members to a copy whose list names the group, and nobody once they are
past the source's bound; a reader the source's over-cap row names, or every reader while
it names every reader, is admitted only by an entry that names them; and only a verified
address becomes a user's contact. These cases run the membership statements, the over-cap count and the
group read on a real ClickHouse."""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.memory.domain.entity_kinds import EntitySpec, MatchKeySpec
from tests.integration._resources import auth_on_sync, unique_org
from tests.integration.fixtures.access import READER, Principal, Probe, access, leak_probe
from tests.integration.test_source_worker_turn_ch import (
    HOME,
    POLL,
    _assigned,
    _post,
    _shown,
)

CLAIM = "knowledge.source.worker.claim"
PUT_IDENTITIES = "knowledge.source.worker.put_identities"
COMMIT = "knowledge.source.worker.commit"
KINDS = {"kinds": ["documents", "identities"], "budget_want_rps": 1}
ENG, OPS = "eng@example.com", "ops@example.com"
# The namespace's person kind, as its ontology holds it: a user's verified address is its
# one contact match key.
PERSON = EntitySpec(
    key_pattern="[a-z0-9]{1,32}",
    names=["name"],
    match_keys=[MatchKeySpec(name="email", contact=True)],
    person=True,
)


def _identity_turn(base: str, worker: str, org: str) -> dict[str, Any]:
    answer = _post(base, worker, CLAIM, {"org": org, **POLL, **KINDS})
    assert answer.status_code == 200, answer.text[:300]
    turn = dict(answer.json())
    assert (turn["status"], turn["turn_kind"]) == ("claimed", "identities"), answer.text[:300]
    assert turn["claim"].startswith("i1.") and turn["source"]["items"] == []
    return turn


def test_an_identity_turn_comes_first_and_moves_the_sources_identity_clock(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a claim that asks for identity turns is not offered one first, when the
    identity claim is taken at a document turn's op, when a whole identity turn does not
    record its users as the namespace's person kind, or when it does not move the clock
    its source's sync answer shows."""
    org, worker = _assigned(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        "identity-turn",
        identity_stream=True,
    )
    _register_person(ch_client, org)
    turn = _identity_turn(control_plane_url, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    lost = _post(control_plane_url, worker, COMMIT, {**mine, "seq": 1, "done": True})
    assert lost.status_code == 409 and lost.json()["detail"]["code"] == "CLAIM_LOST"
    users = [
        {"id": "u1", "name": "Ana", "email": "ana@example.com", "email_verified": True},
        {"id": "u2", "name": "Cy", "email": "cy@example.com"},
    ]
    groups = [{"id": "eng@example.com", "members": ["ana@example.com"]}]
    ended = _post(
        control_plane_url,
        worker,
        PUT_IDENTITIES,
        {**mine, "seq": 1, "users": users, "groups": groups, "done": True, "complete": True},
    )
    assert ended.status_code == 200, ended.text[:300]
    page = ended.json()
    assert (page["users_status"], page["users_written"], page["users_unverified"]) == (
        "ok",
        2,
        1,
    ), page
    # A namespace source's copies read no access list: its groups are not stored.
    assert page["groups_skipped"] == 1, page
    clock = _shown(control_plane_url, worker, org)["identities"]
    assert clock["status"] == "ok" and clock["read_at"], clock
    assert (clock["users"], clock["groups"]) == (2, 1)
    # The turn ended: the source's document turn is offered next.
    documents = _post(control_plane_url, worker, CLAIM, {"org": org, **POLL, **KINDS})
    assert documents.json()["turn_kind"] == "documents", documents.text[:300]


def test_knowledge_source_worker_put_identities_out_of_reach_answers_as_missing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a caller outside the namespace is not refused by its role, or when a
    writer of the namespace who is not the source's worker subject is answered otherwise
    than for a source that does not exist, or is shown anything of the source."""
    org, worker = _assigned(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        "identity-reach",
        identity_stream=True,
    )
    turn = _identity_turn(control_plane_url, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"], "seq": 1}
    private = (turn["claim"], turn["source"]["source_id"])
    for token in (
        mint_test_token(org=org, namespaces=["elsewhere"], roles=["writer"], subject="wes"),
        mint_test_token(org=unique_org("other"), namespaces=[HOME], roles=["writer"]),
    ):
        refused = _post(control_plane_url, token, PUT_IDENTITIES, mine)
        assert refused.status_code == 403, refused.text[:300]
        assert not any(s in refused.text for s in private), refused.text[:300]

    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    theirs = _post(control_plane_url, writer, PUT_IDENTITIES, mine)
    missing = _post(control_plane_url, worker, PUT_IDENTITIES, {**mine, "name": "absent"})
    assert theirs.status_code == missing.status_code == 409, (theirs.text, missing.text)
    assert theirs.json()["detail"]["code"] == missing.json()["detail"]["code"] == "CLAIM_LOST"
    assert not any(s in theirs.text for s in private), theirs.text[:300]
    # The worker's own page is answered.
    assert _post(control_plane_url, worker, PUT_IDENTITIES, mine).status_code == 200


# -- a mirrored source, read as signed-in people ----------------------------------------


def _signed_in(base: str) -> None:
    if not auth_on_sync(base):
        pytest.skip("who reads a mirrored copy is checked only where sign-in is required")


def _group_probe(base: str, mint: Any, ch_client: Any, worker_source_org: Any) -> Probe:
    """A mirrored source streaming identities, whose worker uploaded one document listed
    only to the group `ENG`, with its document turn still open."""
    return leak_probe(
        base, mint, ch_client, worker_source_org, listed=access(groups=[ENG]), identity_stream=True
    )


def _identity_claim(probe: Probe, *, listed: int = 1) -> dict[str, Any]:
    """The probe's document turn ended with a complete listing, then the identity turn
    its worker is offered next: the body every page of that turn starts from."""
    probe.worker.commit({"listed": listed})
    turn = _identity_turn(probe.base, probe.worker.token, probe.org)
    return {"org": probe.org, "namespace": HOME, "name": probe.source, "claim": turn["claim"]}


def _page(probe: Probe, turn: dict[str, Any], **page: Any) -> dict[str, Any]:
    answer = _post(probe.base, probe.worker.token, PUT_IDENTITIES, {**turn, "seq": 1, **page})
    assert answer.status_code == 200, answer.text[:300]
    return dict(answer.json())


def _mcp_page(probe: Probe, turn: dict[str, Any], **page: Any) -> dict[str, Any]:
    """`_page` through MCP's `loom_op`, with the worker subject's token."""
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "loom_op",
            "arguments": {"op": PUT_IDENTITIES, "arguments": {**turn, "seq": 1, **page}},
        },
    }
    answered = httpx.post(
        f"{probe.base}/mcp?toolset=all",
        json=call,
        headers={"Authorization": f"Bearer {probe.worker.token}", "Accept": "application/json"},
        timeout=60,
    )
    assert answered.status_code == 200 and "error" not in answered.json(), answered.text[:400]
    result = answered.json()["result"]
    assert result["isError"] is False, result
    return dict(result["structuredContent"])


def _search(probe: Probe, principal: Principal, word: str) -> dict[str, Any]:
    found = probe.read(
        principal, "knowledge.search", {"query": f"{word} beacon reef", "coverage": "full"}
    )
    assert found.status_code == 200, found.text[:300]
    return dict(found.json())


def _finds(probe: Probe, principal: Principal, word: str = "") -> bool:
    word = word or probe.word
    return word in json.dumps(_search(probe, principal, word)["results"])


def _register_person(ch_client: Any, org: str) -> None:
    ch_client.insert(
        "loom.namespace_ontology",
        [[org, HOME, "entity_type", "person", "accepted", PERSON.model_dump_json()]],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )


def _rewrite(
    ch_client: Any,
    org: str,
    group: str,
    *,
    members: list[str] | None = None,
    read_at: datetime | None = None,
) -> None:
    """The org's membership row of `group` written again at a newer version, with
    `members` and `read_at` in place of its own when given."""
    (row,) = ch_client.query(
        "SELECT namespace, source_id, `group`, name, members, read_at, version "
        "FROM loom.knowledge_group_members FINAL WHERE org = {org:String} "
        "AND `group` = {group:String} AND NOT deleted",
        parameters={"org": org, "group": group},
    ).named_results()
    columns = ["org", "namespace", "source_id", "group", "name", "members", "read_at"]
    ch_client.insert(
        "loom.knowledge_group_members",
        [
            [
                org,
                row["namespace"],
                row["source_id"],
                group,
                row["name"],
                row["members"] if members is None else members,
                row["read_at"] if read_at is None else read_at,
                False,
                row["version"] + 1,
            ]
        ],
        column_names=[*columns, "deleted", "version"],
    )


def _age(ch_client: Any, org: str, group: str) -> None:
    """The org's membership row of `group` read again, a month ago: past any source's
    bound."""
    _rewrite(ch_client, org, group, read_at=datetime.now(UTC) - timedelta(days=30))


def test_a_streamed_group_admits_its_members_within_the_bound_and_nobody_past_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy listed to a group the identity stream stored is not read by its
    member or is read by anyone else, when it is still read once the membership is past
    the source's bound (or is not counted withheld for its member then), or when a user
    the upstream did not verify gets a contact match value."""
    _signed_in(control_plane_url)
    probe = _group_probe(control_plane_url, mint_test_token, ch_client, worker_source_org)
    _register_person(ch_client, probe.org)
    turn = _identity_claim(probe)
    users = [
        {"id": "ana", "name": "Ana", "email": READER.email, "email_verified": True},
        {"id": "cy", "name": "Cy", "email": "cy@example.com"},
    ]
    page = _page(
        probe,
        turn,
        users=users,
        groups=[{"id": ENG, "members": [READER.email]}],
        done=True,
        complete=True,
    )
    assert (page["users_status"], page["users_written"], page["users_unverified"]) == (
        "ok",
        2,
        1,
    ), page
    assert (page["groups_written"], page["groups_skipped"]) == (1, 0), page
    assert _finds(probe, READER)
    assert not _finds(probe, Principal("ben"))

    records = {
        row["key"]: row
        for row in ch_client.query(
            "SELECT key, match_keys, person_keys FROM loom.entity_records FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'person'",
            parameters={"org": probe.org, "ns": HOME},
        ).named_results()
    }
    assert set(records) == {"ana", "cy"}
    assert records["ana"]["match_keys"] and records["ana"]["person_keys"]
    assert not records["cy"]["match_keys"] and not records["cy"]["person_keys"]
    clock = _shown(probe.base, probe.worker.token, probe.org)["identities"]
    assert (clock["status"], clock["users_status"]) == ("ok", "ok") and clock["read_at"]

    _age(ch_client, probe.org, ENG)
    held = _search(probe, READER, probe.word)
    assert probe.word not in json.dumps(held["results"])
    assert held["coverage"]["withheld"] == {"acl_stale": 1}, held["coverage"]


def test_a_reader_the_over_cap_row_names_is_admitted_only_by_an_entry_that_names_them(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a group entry admits a reader the source's over-cap row names, or any
    reader while the row names every reader (`*`), or when either keeps the reader from a
    copy whose list names their address; and when `put_identities` is not served through
    MCP's `loom_op`. The count that writes the row is the store's (`over_cap_members`,
    `tests/integration/test_source_access_store.py`): the cap is a deployment-wide
    setting, which a case run beside others does not change."""
    _signed_in(control_plane_url)
    probe = _group_probe(control_plane_url, mint_test_token, ch_client, worker_source_org)
    word = f"reef{secrets.token_hex(5)}"
    named = probe.worker.put(
        f"named-{word}", f"The {word} beacon marks the reef.", access=access(READER.email)
    )
    assert named["status"] == "stored", named
    turn = _identity_claim(probe, listed=2)
    member = [READER.email]
    page = _mcp_page(
        probe,
        turn,
        groups=[{"id": ENG, "members": member}, {"id": OPS, "members": member}],
        done=True,
        complete=True,
    )
    assert page["groups_written"] == 2, page
    assert _finds(probe, READER)
    for over in (member, ["*"]):
        _rewrite(ch_client, probe.org, "", members=over)
        assert not _finds(probe, READER), over
        assert _finds(probe, READER, word), over
