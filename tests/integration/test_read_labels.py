# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Each document hit and `knowledge.get` answer names the audience its namespace declares
(`audience_label`) and carries its information-flow label in `_meta.ifc`, over HTTP and
MCP, against a live server that requires a bearer
(docs/architecture/security.md#result-labels).

The audience org is `_audience_world`'s: everyone reads P (`internal`), and K and S are
read by the members their grants name (`members`). The labelled org (`labelled_namespaces`)
is seeded before any read of it: a restricted namespace, a collection granted to the
public, and a namespace holding a document that stores no class. An end user's own
collection reads `personal`, and a thread a monitoring app started reads `machine_authored`
where the reply serves the app's turn. The fail-closed case runs the real router in this
process (`tests/integration/_archived.py`), its classification read made to fail.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests import end_user_issuer
from tests.integration import _in_process, _mirrored_copy
from tests.integration._archived import post, served, token  # noqa: F401 — fixture reuse
from tests.integration._audience_world import World, audience_world, person_token
from tests.integration._eventually import acl_change_adopted
from tests.integration._resources import (
    auth_on_sync,
    grant_rows,
    public_grants_on,
    register_rows,
    unique_org,
)

# The label fields a found item carries, `_meta` holding the other three.
LABEL_FIELDS = ("source_class", "audience_label", "machine_authored", "_meta")


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    """A server that admits a call without a bearer answers every caller alike, so the
    file skips there (the numbered integration parts run with auth off)."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("the server admits a call without a bearer: run with LOOM_AUTH_REQUIRED=true")


@pytest.fixture
def world(control_plane_url: str, mint_test_token: Any, ch_client: Any) -> World:
    return audience_world(control_plane_url, mint_test_token, ch_client)


def _labelled(item: dict[str, Any], label: str) -> None:
    """`item` names `label`, and its `_meta.ifc` repeats its three label fields."""
    assert item["audience_label"] == label, item
    assert item["_meta"] == {
        "ifc": {
            "source_class": item["source_class"] or "unknown",
            "audience_label": label,
            "machine_authored": item["machine_authored"],
        }
    }, item


def _hit(hits: list[dict[str, Any]], word: str) -> dict[str, Any]:
    found = [h for h in hits if word in h.get("content", "")]
    assert found, f"no hit holds {word}: {json.dumps(hits)[:400]}"
    return found[0]


def _ok(base: str, bearer: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


def _mcp(base: str, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The result of a `tools/call` of `tool`."""
    call = {"name": tool, "arguments": arguments}
    with httpx.Client(base_url=base, timeout=60.0) as c:
        r = c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r.status_code == 200, r.text[:400]
    result: dict[str, Any] = r.json()["result"]
    assert result.get("isError") is not True, result
    return result


def test_a_hit_and_a_fetch_name_their_namespaces_label(world: World) -> None:
    """P, which everyone reads, is `internal`; K, granted to a group, and S, granted to no
    one, are `members`; on `knowledge.search`, on the `knowledge` section of
    `search.query` and on `knowledge.get`, each with its `_meta.ifc`."""
    for ns, label in ((world.p, "internal"), (world.k, "members"), (world.s, "members")):
        word = world.words[ns]
        searched = world.ok("knowledge.search", {"namespace": ns, "query": word, "top_k": 5})
        hit = _hit(searched["results"], word)
        assert hit["namespace"] == ns and hit["machine_authored"] is False
        _labelled(hit, label)
        unified = world.ok("search.query", {"namespace": ns, "query": word, "min_similarity": 0})
        _labelled(_hit(unified["knowledge"]["results"], word), label)
        got = world.ok("knowledge.get", {"namespace": ns, "source_uri": f"doc/{world.tag}"})
        assert got["found"] is True
        _labelled(got, label)


def test_a_label_is_the_namespaces_whoever_reads_it(
    world: World, control_plane_url: str, mint_test_token: Any
) -> None:
    """The person who made P, a service account that reads P alone, and the person
    reading for everyone or under a token bound to everyone: P's hit carries one label,
    `_meta` included."""
    word = world.words[world.p]
    body = {"namespace": world.p, "query": word, "top_k": 5}
    reader = mint_test_token(
        org=world.org, namespaces=[world.p], roles=["viewer"], subject="sa:label-reader"
    )
    bound = person_token(mint_test_token, world.org, aud_principal="everyone")
    seen = [
        world.ok("knowledge.search", body),
        world.ok("knowledge.search", body, token=reader),
        world.ok("knowledge.search", body, audience="everyone"),
        world.ok("knowledge.search", body, token=bound),
    ]
    labels = [{k: _hit(s["results"], word)[k] for k in LABEL_FIELDS} for s in seen]
    assert labels[0]["audience_label"] == "internal"
    assert all(label == labels[0] for label in labels), labels


def test_mcp_results_carry_each_items_label_outside_the_models_text(
    world: World, control_plane_url: str, mint_test_token: Any
) -> None:
    """`loom_search` and `loom_op` on `knowledge.search` and `knowledge.get` set the tool
    result's `_meta.ifc`; no item's `_meta` reaches `structuredContent` or the text, and a
    `members` label is left unsaid there."""
    reader = mint_test_token(
        org=world.org, namespaces=[world.p], roles=["viewer"], subject="sa:label-mcp"
    )
    word = world.words[world.p]
    searched = _mcp(control_plane_url, reader, "loom_search", {"query": word})
    assert searched["_meta"]["ifc"]["audience_labels"] == ["internal"]
    assert any(i["namespace"] == world.p for i in searched["_meta"]["ifc"]["items"])
    structured = searched["structuredContent"]
    assert '"_meta"' not in json.dumps(structured)
    assert all('"_meta"' not in block.get("text", "") for block in searched["content"])
    for ns, label in ((world.p, "internal"), (world.s, "members")):
        at = {"org": world.org, "namespace": ns}
        # A search reads the person's other collections too unless it names this one alone.
        alone = {**at, "query": world.words[ns], "namespace_scope": "this"}
        found = _mcp(
            control_plane_url,
            world.token,
            "loom_op",
            {"op": "knowledge.search", "arguments": alone},
        )
        ifc = found["_meta"]["ifc"]
        assert ifc["audience_labels"] == [label] and ifc["unlabelled"] == 0
        assert [i["namespace"] for i in ifc["items"]] == [ns] * len(ifc["items"])
        hits = found["structuredContent"]["results"]
        assert all("_meta" not in h for h in hits)
        if label == "members":
            assert all("audience_label" not in h for h in hits)
        got = _mcp(
            control_plane_url,
            world.token,
            "loom_op",
            {"op": "knowledge.get", "arguments": {**at, "source_uri": f"doc/{world.tag}"}},
        )
        assert got["_meta"]["ifc"]["items"][0]["audience_label"] == label
        assert "_meta" not in got["structuredContent"]


@dataclass
class Labelled:
    """The labelled org: `vault` restricted, `handbook` a collection granted to the public,
    and `team` holding `old_uri`, which stores no class, beside `doc_uri`."""

    base: str
    org: str
    token: str
    vault: str
    handbook: str
    team: str
    words: dict[str, str]
    doc_uri: str = "notes/plan.md"
    old_uri: str = "notes/old.md"

    def ok(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        return _ok(self.base, self.token, op, {"org": self.org, **body})


def _grant(org: str, ns: str, subject: str, role: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "subject": subject,
        "role": role,
        "granted_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
        "granted_by": "ops",
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }


async def _seed_restricted(org: str, vault: str, owner: str) -> None:
    """`vault` registered restricted with `owner` its admin, before any read of `org`."""
    from server.core.ch import get_client

    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = {
        "org": org,
        "namespace": vault,
        "owner_email": owner,
        "description": "restricted plans",
        "active": True,
        "visibility": "private",
        "classification": "restricted",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(get_client(), [row])
    await grant_rows(get_client(), [_grant(org, vault, owner, "admin")])


async def _open_to_the_public(org: str, collection: str) -> None:
    """A grant of `collection` to the public principal, in an org whose public grants are
    on, seeded in the store since the fixture's writer token cannot grant `public`, and the
    org's grants watermark moved so every server process reads it."""
    from server.core import grant_cache
    from server.core.ch import get_client

    await public_grants_on(get_client(), org)
    await grant_rows(get_client(), [_grant(org, collection, "public", "viewer")])
    await grant_cache.changed(org)


@pytest.fixture(scope="module")
def labelled_namespaces(control_plane_url: str) -> Labelled:
    with httpx.Client(base_url=control_plane_url, timeout=10) as c:
        health = c.get("/v1/health").json()
    from server.core import pg

    if (health.get("storage_authority") == "postgres") != pg.enabled():
        pytest.skip("the pytest process and the server differ in LOOM_STORAGE_AUTHORITY")
    org, tag, owner = unique_org("read-labels"), uuid.uuid4().hex[:6], "ana"
    vault, handbook, team = f"vault-{tag}", f"col-handbook-{tag}", f"team-{tag}"
    _in_process.run(lambda: _seed_restricted(org, vault, owner))
    # A session of the person, whose claim names each namespace: a restricted one admits
    # only a claim that names it beside a grant. Minted directly, as `mint_test_token`
    # does: a module-scoped fixture cannot ask for that function-scoped one.
    from server.auth.jwt import mint_token

    token = mint_token(
        owner,
        org,
        [vault, handbook, team],
        ["writer"],
        is_service_account=False,
        session_id=uuid.uuid4().hex,
        ttl_seconds=1800,
    )
    world = Labelled(control_plane_url, org, token, vault, handbook, team, words={})
    world.ok("collection.create", {"namespace": world.handbook})
    acl_change_adopted()
    _in_process.run(lambda: _open_to_the_public(org, world.handbook))
    acl_change_adopted()
    for ns in (world.vault, world.handbook, world.team):
        word = f"zqlabel{uuid.uuid4().hex[:10]}"
        world.words[ns] = word
        body = {"namespace": ns, "source_uri": world.doc_uri, "content": f"{word} rota plan"}
        world.ok("knowledge.upsert", body)
    old = "The rota before the new plan."
    _in_process.run(
        lambda: _mirrored_copy.document(org, team, world.old_uri, old, title="Old", source_class="")
    )
    return world


def test_a_restricted_namespace_and_a_public_collection_name_their_labels(
    labelled_namespaces: Labelled,
) -> None:
    w = labelled_namespaces
    for ns, label in (
        (w.vault, f"restricted:{w.vault}"),
        (w.handbook, "public"),
        (w.team, "members"),
    ):
        word = w.words[ns]
        searched = w.ok("knowledge.search", {"namespace": ns, "query": word, "top_k": 5})
        _labelled(_hit(searched["results"], word), label)
        got = w.ok("knowledge.get", {"namespace": ns, "source_uri": w.doc_uri})
        assert got["found"] is True and got["source_class"]
        _labelled(got, label)


def test_a_document_that_stores_no_class_reads_imported(
    labelled_namespaces: Labelled,
) -> None:
    """The answer names the class the document's text is read by, `imported`, and so
    does its label, never `asserted`."""
    w = labelled_namespaces
    got = w.ok("knowledge.get", {"namespace": w.team, "source_uri": w.old_uri})
    assert got["found"] is True and got["source_class"] == "imported"
    assert got["_meta"]["ifc"]["source_class"] == "imported"
    _labelled(got, "members")


def test_a_fetch_that_finds_nothing_carries_no_label(labelled_namespaces: Labelled) -> None:
    """Its `source_class` is null, as every field of a missing document is."""
    w = labelled_namespaces
    got = w.ok("knowledge.get", {"namespace": w.team, "source_uri": "notes/none.md"})
    assert got["found"] is False and got.get("source_class") is None
    assert not set(LABEL_FIELDS[1:]) & got.keys(), got


def test_an_end_users_own_collection_reads_personal(control_plane_url: str) -> None:
    """A document an end user wrote to `@me` is labelled `personal` on its hit and its
    fetch, `_meta` included."""
    if not end_user_issuer.configured():
        pytest.skip("no test end-user issuer: run `python -m tests.end_user_issuer <dir>`")
    org = unique_org("read-labels-own")
    bearer = end_user_issuer.mint(org, "u-labels")
    word = f"zqlabel{uuid.uuid4().hex[:10]}"
    at = {"org": org, "namespace": "@me"}
    # An app's write for its end user declares where the content came from: outside Loom.
    body = {**at, "source_uri": "notes/own.md", "content": f"{word} rota plan", "labels": []}
    _ok(control_plane_url, bearer, "knowledge.upsert", body)
    searched = _ok(control_plane_url, bearer, "knowledge.search", {**at, "query": word})
    _labelled(_hit(searched["results"], word), "personal")
    got = _ok(control_plane_url, bearer, "knowledge.get", {**at, "source_uri": "notes/own.md"})
    assert got["found"] is True
    _labelled(got, "personal")


async def test_a_chat_passage_a_program_wrote_is_machine_authored(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A thread a monitoring app started and a person answered: its hit cites the app's
    turn and is `machine_authored` on `knowledge.search` and on the `knowledge` section of
    `search.query`, and a fetch with its turns is too. A fetch of one turn alone by
    `chars`, the app's or the person's, reads no turn's author (`chars` takes no
    `include_turns`) and answers `false`: not known, whatever the range holds."""
    from tests.integration.test_discussion_turns import _write_alert

    org, ns = unique_org("read-labels-bot"), f"rl-{uuid.uuid4().hex[:8]}"
    async with _in_process.stores():
        uri = await _write_alert(org, ns)
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    at = {"org": org, "namespace": ns}
    query = {**at, "query": "disk usage looking into it"}
    searched = _ok(control_plane_url, viewer, "knowledge.search", query)
    sections = {**query, "sections": ["knowledge"], "min_similarity": 0}
    unified = _ok(control_plane_url, viewer, "search.query", sections)["knowledge"]
    for hits in (searched["results"], unified["results"]):
        (hit,) = [h for h in hits if h["source_uri"] == uri]
        assert hit["machine_authored"] is True, hit
        assert hit["_meta"]["ifc"]["machine_authored"] is True
    fetch = {**at, "source_uri": uri, "include_turns": True}
    whole = _ok(control_plane_url, viewer, "knowledge.get", fetch)
    assert whole["machine_authored"] is True and whole["_meta"]["ifc"]["machine_authored"] is True
    turns = whole["discussion"]["turns"]
    assert [t["author_kind"] for t in turns] == ["bot", "person"], turns
    for turn in turns:
        chars = {"start": turn["char_start"], "end": turn["char_end"]}
        alone = {**at, "source_uri": uri, "chars": chars}
        got = _ok(control_plane_url, viewer, "knowledge.get", alone)
        assert got["machine_authored"] is False, (turn["author_kind"], got.get("range"))
        assert got["_meta"]["ifc"]["machine_authored"] is False


async def test_a_label_lookup_that_fails_labels_every_item_unknown(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the classification unreadable the reads are served: each hit and the fetch
    read `unknown`, never `members` or a wider label, in their fields and `_meta`, and
    `degraded` names `audience_label: labels_unknown`."""
    from server.auth import audience_label
    from server.auth.directory import ClassificationUnavailable

    org, ns = unique_org("read-labels-down"), f"team-{uuid.uuid4().hex[:6]}"
    word = f"zqlabel{uuid.uuid4().hex[:10]}"
    text = f"{word} rota plan"
    await _mirrored_copy.document(org, ns, "notes/plan.md", text, title="Plan")

    def unreadable() -> Any:
        raise ClassificationUnavailable("the restricted set is not read")

    monkeypatch.setattr(audience_label, "directory", unreadable)
    reader = token(mint_test_token, org, [ns], "viewer")
    at = {"org": org, "namespace": ns}
    searched = await post(served, reader, "knowledge.search", {**at, "query": word})
    got = await post(served, reader, "knowledge.get", {**at, "source_uri": "notes/plan.md"})
    answers = [searched.json(), got.json()]
    assert [searched.status_code, got.status_code] == [200, 200], answers
    hit, fetched = _hit(answers[0]["results"], word), answers[1]
    assert fetched["found"] is True
    for item in (hit, fetched):
        assert item["audience_label"] == "unknown", item
        assert item["_meta"]["ifc"]["audience_label"] == "unknown"
    for answer in answers:
        noted = [d.split(" (")[0] for d in answer.get("degraded", [])]
        assert "audience_label: labels_unknown" in noted, answer.get("degraded")
