"""A `github` source's boards through the real operations in this process
(`_in_process.served`, a server that requires a token), over the GitHub API of the unit
tests' fake (`tests.unit.github_issues_fake`), written by sync turns and re-derivation
passes run here into the deployment's stores: a board rule proposes an open board of the
repository's owner, which inspect answers to the namespace's admin; the admin approves it
by sending the held repository item again with the board's number; the next turn lists
the board and writes a `member_of` link from its issue to the board, which `knowledge.get`
reads with the board's status and fields as attributes, the board a node of kind `board`.
A search's `linked_to` at the board's address, where no item is stored, lists the board's
items whose link's `status` is one named, under the search's other filters.
`test_cross_principal_leakage` reads such a source from another namespace.

The journey case is a namespace admin's setup of a source's linking and boards, each
request the one the dashboard sends at that step, in its order: a relation registered and
listed; a trust rule, then a field rule, the shipped closing-reference extractor and a
label map facet rule, each previewed by a dry run that writes nothing; the boards added
with the pull requests; the profile applied and its re-derivation followed on the source
list to its end; the extractor's links sampled and one labelled; and then every link and
facet the preview listed read on the change and its issue, at the authority the trust
rule and the extractor's audit give them.

A defect these fail on: a proposal inspect does not answer, an approval that drops the
held item's other fields or answers no `boards_added`, a listing whose links a read does
not serve or serves without the board's attributes, a search by the board's link that
keeps nothing or keeps an item of another column, a dry run that writes a link or a
facet, a re-derivation the source list never shows ending, a sample or label the audit
does not answer, and a link or facet written other than the preview listed it. Skips
without LOOM_CH_HOST."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from server.core.secrets_at_rest import seal
from server.knowledge.app import (
    item_derive,
    item_links_read,
    item_links_write,
    link_filters,
    links_expand,
)
from server.knowledge.app.source_sync import run_sync
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.github_boards import NODE_KIND, BoardId, board_address
from server.knowledge.domain.sources import KnowledgeSource
from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.integration._sources import put_source
from tests.unit.github_issues_fake import READ_ONLY, FakeGitHub, credential, pem

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

NAME = "repos"
REPO = "acme/widgets"
ITEM = {"type": "repository", "id": REPO, "owner": "acme", "name": "widgets", "pulls": False}
READS_BOARDS = {**READ_ONLY, "organization_projects": "read"}
ISSUE = github.address(REPO, 5)
BOARD = board_address(BoardId("acme", 7))
FIELDS = (("PVTSSF_status", "Status", "SINGLE_SELECT"), ("PVTF_points", "Points", "NUMBER"))
# The journey's change, which closes the issue in its text, and what its rules write.
CHANGE = github.pull_address(REPO, 9)
BRANCH = "entity:branch/acme/widgets:main"
CLOSING = "closing_references"
# The profile the journey previews, then applies: a trust rule over the repository's
# container, a field rule over the change's base branch under a relation the namespace
# registers, the shipped closing-reference extractor and a label map facet rule.
TRUST = {"id": "widgets", "container": "github://acme/widgets/"}
LINKS = [
    {
        "id": "base_branch",
        "field": "source_base_ref",
        "relation": "merges_into",
        "to": "entity",
        "entity_kind": "branch",
        "template": "acme/widgets:{value}",
    }
]
FACETS = [
    {
        "id": "review_state",
        "field": "review_state",
        "type": "keyword",
        "rule": {
            "kind": "label_map",
            "path": "source_change_state",
            "entries": [{"match": ["open"], "value": "in_review"}],
        },
    }
]
# The container a bare `#5` resolves in, the kind's own, stated in the profile: an
# audit finds a sample's match under the stored profile alone.
CONTAINER = (
    github.DEFAULT_PROFILE.container.model_dump() if github.DEFAULT_PROFILE.container else {}
)
PROFILE = {
    "trust": [TRUST],
    "links": LINKS,
    "extractors": [{"default": CLOSING}],
    "container": CONTAINER,
    "facets": FACETS,
}


@pytest.fixture(scope="module")
def github_app_key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(link_filters, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    yield


@pytest.fixture
def hub(github_app_key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """The repository with one issue, on an open board of its owner that a rule matches."""
    fake = FakeGitHub(github_app_key[1], permissions=dict(READS_BOARDS)).install(monkeypatch)
    fake.repo(REPO)
    fake.issue(REPO, 5, updated=10, title="The retry loop never ends", node_id="I_5")
    fake.board("acme", 7, title="Roadmap Q3", fields=FIELDS)
    fake.board_item(
        "acme", 7, repo=REPO, n=5, values={"PVTSSF_status": "In progress", "PVTF_points": 3}
    )
    return fake


def _seed(ch_client: Any, key: str, org: str, ns: str, **item: Any) -> None:
    """A source of the one repository REPO, its item with `item`, as an add stores it."""
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "source_id": str(uuid.uuid4()),
            "kind": "github",
            "config_json": "{}",
            "items_json": json.dumps([ITEM | item], sort_keys=True),
            "credential_enc": seal("knowledge_sources.credential", credential(key)),
            "created_by": "ana",
            "active": True,
        },
    )


async def _post(
    client: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60.0
    )


async def _ok(
    client: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]
) -> dict[str, Any]:
    r = await _post(client, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


def _member_edges(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in (answer.get("graph") or {}).get("edges", []) if e["relation"] == "member_of"]


def _asserted(answer: dict[str, Any], *asserters: str) -> set[tuple[str, str, str]]:
    """Each edge of a links read that one of `asserters` asserts: (from, to, authority)."""
    return {
        (e["from"], e["to"], e["authority"])
        for e in (answer.get("graph") or {}).get("edges", [])
        if set(e["asserters"]) & set(asserters)
    }


async def test_an_approved_board_links_its_items_with_the_boards_fields(
    ch_client: Any,
    github_app_key: tuple[str, Any],
    hub: FakeGitHub,
    gate_open: None,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rule's proposal is not answered by inspect, the approval does not
    keep the held item or answer the board added, or the next turn's link is not read
    with the board's status and field values."""
    org, ns = unique_org("github-boards"), f"gb-{uuid.uuid4().hex[:8]}"
    _seed(ch_client, github_app_key[0], org, ns)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    scope = {"org": org, "namespace": ns, "name": NAME}
    async with _in_process.served(monkeypatch) as client:
        await _ok(
            client,
            admin,
            "knowledge.source.update",
            {**scope, "kind_options": {"board_rules": ["Roadmap *"]}},
        )
        done = await run_sync(org=org, namespace=ns, only=NAME)
        assert done.failed == 0, done.errors
        shown = await _ok(client, admin, "knowledge.source.inspect", scope)
        assert [
            (p["owner"], p["number"], p["title"], p["rule"]) for p in shown["proposed_boards"]
        ] == [("acme", 7, "Roadmap Q3", "Roadmap *")]
        assert shown["boards"] == []

        approved = await _ok(
            client,
            admin,
            "knowledge.source.update",
            {**scope, "add_items": [{**ITEM, "boards": [7]}]},
        )
        assert approved["boards_added"] == ["acme/7"]
        [held] = approved["items"]
        assert (held["boards"], held.get("pulls")) == ([7], None)

        done = await run_sync(org=org, namespace=ns, only=NAME)
        assert done.failed == 0, done.errors
        shown = await _ok(client, admin, "knowledge.source.inspect", scope)
        [board] = shown["boards"]
        assert (board["board"], board["status"], board["title"]) == ("acme/7", "ok", "Roadmap Q3")
        assert board["counts"]["member"] == 1 and board["fields"] == {
            "PVTSSF_status": "Status",
            "PVTF_points": "Points",
        }
        assert shown["proposed_boards"] == []

        links = {"authority": "all", "relations": ["member_of"]}
        read = await _ok(
            client,
            viewer,
            "knowledge.get",
            {"org": org, "namespace": ns, "source_uri": ISSUE, "links": links},
        )
        [edge] = _member_edges(read)
        assert (edge["from"], edge["to"], edge["authority"]) == (ISSUE, BOARD, "strong")
        assert edge["attributes"] == {"status": "In progress", "field.PVTF_points": "3"}


# The board's other items beside the hub's issue 5: each issue's column and its state.
COLUMNS = {
    6: ("Blockers", "open"),
    7: ("Blockers", "closed"),
    8: ("Blockers", "open"),
    10: ("Done", "open"),
}


async def test_a_search_lists_the_open_items_in_one_column_of_a_board(
    ch_client: Any,
    github_app_key: tuple[str, Any],
    hub: FakeGitHub,
    gate_open: None,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `linked_to` at a board's address, where no item is stored, keeps
    nothing, when its `attributes` keep an item of another column or leave out one of a
    column a list names, or when the open-state tag does not narrow what it keeps."""
    for n, (column, state) in COLUMNS.items():
        hub.issue(REPO, n, updated=10 + n, title=f"Board item {n}", state=state, node_id=f"I_{n}")
        hub.board_item("acme", 7, repo=REPO, n=n, values={"PVTSSF_status": column})
    org, ns = unique_org("github-boards"), f"gb-{uuid.uuid4().hex[:8]}"
    _seed(ch_client, github_app_key[0], org, ns)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    scope = {"org": org, "namespace": ns, "name": NAME}
    async with _in_process.served(monkeypatch) as client:
        done = await run_sync(org=org, namespace=ns, only=NAME)
        assert done.failed == 0, done.errors
        add = {**scope, "add_items": [{**ITEM, "boards": [7]}]}
        assert (await _ok(client, admin, "knowledge.source.update", add))["boards_added"] == [
            "acme/7"
        ]
        done = await run_sync(org=org, namespace=ns, only=NAME)
        assert done.failed == 0, done.errors
        [board] = (await _ok(client, admin, "knowledge.source.inspect", scope))["boards"]
        assert (board["status"], board["counts"]["member"]) == ("ok", 1 + len(COLUMNS))

        async def listed(status: str | list[str], **filters: Any) -> list[str]:
            """The addresses an empty-query search lists of the board's items whose link
            holds `status`, under `filters`."""
            link = {"address": BOARD, "relations": ["member_of"], "attributes": {"status": status}}
            body = {"org": org, "namespace": ns, "query": "", "order": "recent", "top_k": 20}
            answer = await _ok(
                client, viewer, "knowledge.search", {**body, "linked_to": link, **filters}
            )
            return sorted(h["source_uri"] for h in answer["results"])

        open_blockers = await listed("Blockers", tags=["state:open"])
        assert open_blockers == sorted(github.address(REPO, n) for n in (6, 8))
        either = await listed(["Blockers", "In progress"])
        assert either == sorted(github.address(REPO, n) for n in (5, 6, 7, 8))


@pytest.fixture
def derives_ours(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The re-derivation pass reaches the sources of the orgs given alone, and no alias
    catch-up: the store holds every other test's sources."""

    def scope(org: str) -> None:
        every = item_derive.source_store.all_active_sources

        async def ours(**kw: Any) -> list[KnowledgeSource]:
            return [s for s in await every(**kw) if s.org == org]

        async def none() -> list[str]:
            return []

        monkeypatch.setattr(item_derive.source_store, "all_active_sources", ours)
        monkeypatch.setattr(item_derive.store, "directory_orgs", none)

    return scope


async def test_an_admin_configures_linking_and_boards_for_a_code_host_source_previewing_each_rule_before_it_is_written(
    ch_client: Any,
    github_app_key: tuple[str, Any],
    hub: FakeGitHub,
    gate_open: None,
    derives_ours: Any,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a step's answer is not what its dashboard surface shows: the relation
    not listed as registered, a dry run's preview without its rules or one that wrote a
    link or facet, the boards not added with the pull requests or their member link not
    read with the board's fields, an apply whose re-derivation the source list never
    shows ending, an audit that samples or labels nothing, or a link or facet read after
    the apply other than the preview listed it."""
    org, ns = unique_org("github-journey"), f"gj-{uuid.uuid4().hex[:8]}"
    hub.permissions = {**READS_BOARDS, "pull_requests": "read"}
    hub.issue(REPO, 9, updated=11, title="Retry with backoff", body="Fixes #5", pull_request=True)
    _seed(ch_client, github_app_key[0], org, ns, pulls=True)
    derives_ours(org)
    # A person: only a person samples and labels a source's links.
    admin = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["admin"],
        subject="ops@example.com",
        is_service_account=False,
    )
    scope = {"org": org, "namespace": ns}
    source = {**scope, "name": NAME}

    async def read(uri: str) -> dict[str, Any]:
        body = {**scope, "source_uri": uri, "links": {"authority": "all"}}
        return await _ok(client, admin, "knowledge.get", body)

    async with _in_process.served(monkeypatch) as client:
        done = await run_sync(org=org, namespace=ns, only=NAME)
        assert done.failed == 0, done.errors

        # 1. Ontology: the relation the field rule states, then the trust rule's preview.
        relation = {
            "kind": "relation_verb",
            "name": "merges_into",
            "description": "A change merges into a branch.",
            "inverse": "merged_from",
            "from_types": ["item"],
            "to_types": ["entity"],
        }
        await _ok(client, admin, "namespace.register_ontology", {**scope, **relation})
        listed = await _ok(
            client, admin, "namespace.list_ontology", {**scope, "kind": "relation_verb"}
        )
        [entry] = [e for e in listed["entries"] if e["name"] == "merges_into"]
        assert (entry["inverse"], entry["from_types"], entry["to_types"]) == (
            "merged_from",
            ["item"],
            ["entity"],
        )
        trusted = await _ok(
            client,
            admin,
            "knowledge.source.update",
            {**source, "profile": {"trust": [TRUST]}, "dry_run": True},
        )
        assert trusted["preview"]["rules"]["trust"]["added"] == ["widgets"]

        # 2. Linking: the field rule, the extractor and the facet rule, previewed; the
        # change holds none of what they would write.
        previewed = await _ok(
            client,
            admin,
            "knowledge.source.update",
            {**source, "profile": PROFILE, "dry_run": True},
        )
        rules = previewed["preview"]["rules"]
        assert (
            rules["links"]["added"],
            rules["extractors"]["added"],
            rules["facets"]["added"],
        ) == (["base_branch"], [CLOSING], ["review_state"])
        [change] = [i for i in previewed["preview"]["items"] if i["source_uri"] == CHANGE]
        added = {(a["from"], a["to"], a["asserter"]) for a in change["added"]}
        extractor = f"extractor:{NAME}/{CLOSING}@1"
        assert added == {
            (CHANGE, BRANCH, "field:source_base_ref"),
            (CHANGE, ISSUE, extractor),
        }
        assert {a["authority_rule"] for a in change["added"]} == {"widgets"}
        listed_at = {a["asserter"]: a["authority"] for a in change["added"]}
        assert [
            (f["field"], f["value"]) for f in change["facets"] if f["change"] != "unchanged"
        ] == [("review_state", "in_review")]
        assert change["facets"][0]["change"] == "added"
        before = await read(CHANGE)
        assert _asserted(before, "field:source_base_ref", extractor) == set()
        assert "review_state" not in (before.get("facets") or {})

        # 3. Boards: the held item again with the pull requests and the board.
        item = {**ITEM, "pulls": True, "boards": [7]}
        boarded = await _ok(
            client, admin, "knowledge.source.update", {**source, "add_items": [item]}
        )
        assert boarded["boards_added"] == ["acme/7"]
        done = await run_sync(org=org, namespace=ns, only=NAME)
        assert done.failed == 0, done.errors
        on_board = await read(ISSUE)
        [member] = _member_edges(on_board)
        assert (member["from"], member["to"], member["authority"]) == (ISSUE, BOARD, "strong")
        assert member["attributes"] == {"status": "In progress", "field.PVTF_points": "3"}
        [board] = [n for n in on_board["graph"]["nodes"] if n["address"] == BOARD]
        assert (board["kind"], board["state"]) == (NODE_KIND, "unresolved")

        # 4. Apply, then the re-derivation on the source list until it is current.
        applied = await _ok(
            client, admin, "knowledge.source.update", {**source, "profile": PROFILE}
        )
        assert applied["profile"]["changed"] is True
        polls: list[dict[str, Any]] = []
        for _ in range(10):
            [listed_source] = [
                e
                for e in (await _ok(client, admin, "knowledge.source.list", scope))["sources"]
                if e["name"] == NAME
            ]
            polls.append(listed_source)
            derivation = listed_source["derivation"]
            assert derivation["done"] <= derivation["total"], derivation
            assert {"documents_done", "documents_total_estimate", "rate_per_hour"} <= set(
                listed_source["progress"]
            )
            if derivation["state"] == "current" and len(polls) > 1:
                break
            await item_derive.run_pass(deadline_s=60)
        assert polls[-1]["derivation"]["state"] == "current", polls[-1]["derivation"]
        assert not polls[-1]["derivation"]["unprocessed"]

        # 5. The extractor's audit: a sample of its links, one labelled.
        audit = {**scope, "source": NAME, "extractor": CLOSING}
        drawn = await _ok(client, admin, "knowledge.links.audit", {**audit, "action": "sample"})
        [sample] = [x for x in drawn["samples"] if x["owner"]["address"] == CHANGE]
        assert (sample["from"]["address"], sample["to"]["address"]) == (CHANGE, ISSUE)
        labelled = await _ok(
            client,
            admin,
            "knowledge.links.audit",
            {**audit, "action": "label", "sample_id": sample["sample_id"], "label": "correct"},
        )
        assert (labelled["labels"], labelled["correct"]) == (1, 1)
        assert labelled["lower_bound"] is not None and labelled["upper_bound"] is not None

        # Outcome: what the preview listed, at the trust rule's authority, the
        # extractor's capped by what its audit serves.
        at = listed_at[extractor]
        served = at if at != "strong" or labelled["serving"] == "strong" else "lead"
        after, issue = await read(CHANGE), await read(ISSUE)
    field_at = listed_at["field:source_base_ref"]
    assert _asserted(after, "field:source_base_ref") == {(CHANGE, BRANCH, field_at)}
    assert _asserted(after, extractor) == {(CHANGE, ISSUE, served)}
    assert _asserted(issue, extractor) == {(CHANGE, ISSUE, served)}
    assert after["facets"]["review_state"] == ["in_review"]
