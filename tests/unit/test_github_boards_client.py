"""`server.clients.github_issues` for boards: an owner's board list and a board's item pages
follow their cursors to the end, an item the installation may not see reads `hidden`, the
error GitHub answers beside one failing nothing else, and a draft `draft`, a field value is
read by its field's id as the text a link carries, and a text field's value is never read.
An owner or board GitHub answers null for is NotFound, another error a VendorError and a
rate limit a RateLimited. The owner and the number are variables of the request, never
text of its query, and each request draws the `graphql` class from the budget, on the one
credential key of its scope that the installation token and a pull request's detail draw
on too. Every request goes through `tests.unit.github_issues_fake`, inside the unit
suite's draw scope; every board is made up here."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from server.clients import github_feed, github_issues, upstream_draw
from server.core.upstream_budget import BudgetKey
from tests.unit.github_issues_fake import APP_ID, INSTALLATION, TOKEN, FakeGitHub, pem
from tests.unit.upstream_budget_fake import FakeBudgets

REPO = "acme/widgets"
READS = {"issues": "read", "metadata": "read", "organization_projects": "read"}
FIELDS = (
    ("PVTSSF_status", "Status", "SINGLE_SELECT"),
    ("PVTF_points", "Points", "NUMBER"),
    ("PVTF_due", "Due", "DATE"),
    ("PVTIF_sprint", "Sprint", "ITERATION"),
    ("PVTF_notes", "Notes", "TEXT"),
)

pytestmark = pytest.mark.usefixtures("draw_scope")


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def fake(key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    found = FakeGitHub(key[1], permissions=dict(READS)).install(monkeypatch)
    found.repo(REPO)
    return found


def _inst() -> github_issues.Installation:
    return github_issues.Installation(TOKEN, INSTALLATION, APP_ID, READS)


async def test_a_board_list_follows_its_cursor_and_reads_each_title(fake: FakeGitHub) -> None:
    fake.board_page_size = 2
    for n, title in ((1, "Roadmap 2027"), (2, "Triage"), (7, "Roadmap 2028")):
        fake.board("acme", n, title=title, closed=n == 2)
    first = await github_issues.board_list(_inst(), "acme")
    second = await github_issues.board_list(_inst(), "acme", after=first.next_cursor)
    assert [(b.number, b.title, b.closed) for b in first.boards] == [
        (1, "Roadmap 2027", False),
        (2, "Triage", True),
    ]
    assert [b.number for b in second.boards] == [7] and second.next_cursor == ""
    assert [q["after"] for q in fake.board_queries()] == [None, first.next_cursor]


async def test_a_board_page_reads_every_item_and_each_carried_value(fake: FakeGitHub) -> None:
    fake.board_page_size = 2
    fake.board("acme", 7, title="Roadmap", fields=FIELDS)
    fake.board_item(
        "acme",
        7,
        repo="Acme/Widgets",
        n=3,
        values={
            "PVTSSF_status": "In progress",
            "PVTF_points": 3.0,
            "PVTF_due": "2027-03-01",
            "PVTIF_sprint": "Sprint 4",
            "PVTF_notes": "free text",
        },
    )
    fake.board_item("acme", 7, kind="PULL_REQUEST", repo=REPO, n=4, archived=True)
    fake.board_item("acme", 7, kind="REDACTED")
    fake.board_item("acme", 7, kind="DRAFT_ISSUE")
    items: list[github_issues.BoardItem] = []
    after = ""
    while True:
        page = await github_issues.board_page(_inst(), "acme", 7, after=after)
        items += page.items
        if not (after := page.next_cursor):
            break
    assert (page.title, page.total) == ("Roadmap", 4)
    assert page.fields["PVTF_notes"] == ("Notes", "TEXT")
    assert [(i.kind, i.full_name, i.number, i.archived) for i in items] == [
        ("issue", REPO, 3, False),
        ("change", REPO, 4, True),
        ("hidden", "", 0, False),
        ("draft", "", 0, False),
    ]
    assert items[0].values == {
        "PVTSSF_status": ("SINGLE_SELECT", "In progress"),
        "PVTF_points": ("NUMBER", "3"),
        "PVTF_due": ("DATE", "2027-03-01"),
        "PVTIF_sprint": ("ITERATION", "Sprint 4"),
    }
    assert len(fake.board_queries()) == 2


async def test_an_item_of_a_private_repository_it_does_not_cover_reads_hidden(
    fake: FakeGitHub,
) -> None:
    """GitHub answers such an item's content null, with a FORBIDDEN error at its path
    beside the rest of the page: the page parses, and the item reads hidden."""
    status = {"name": "Todo", "field": {"id": "PVTSSF_status"}}

    def node(content: dict[str, Any] | None) -> dict[str, Any]:
        return {
            "type": "ISSUE",
            "isArchived": False,
            "content": content,
            "fieldValues": {"nodes": [status]},
        }

    board = {
        "title": "Roadmap",
        "fields": {
            "nodes": [{"id": "PVTSSF_status", "name": "Status", "dataType": "SINGLE_SELECT"}]
        },
        "items": {
            "totalCount": 2,
            "pageInfo": {"hasNextPage": False, "endCursor": "2"},
            "nodes": [node(None), node({"number": 3, "repository": {"nameWithOwner": REPO}})],
        },
    }
    error = {
        "type": "FORBIDDEN",
        "path": ["repositoryOwner", "projectV2", "items", "nodes", 0, "content"],
        "message": "Resource not accessible by integration",
    }
    answer = {"data": {"repositoryOwner": {"projectV2": board}}, "errors": [error]}
    fake.queue("/graphql", httpx.Response(200, json=answer))
    page = await github_issues.board_page(_inst(), "acme", 7)
    assert [(i.kind, i.full_name, i.number, i.values) for i in page.items] == [
        ("hidden", "", 0, {}),
        ("issue", REPO, 3, {"PVTSSF_status": ("SINGLE_SELECT", "Todo")}),
    ]
    assert (page.title, page.total, page.next_cursor) == ("Roadmap", 2, "")


@pytest.mark.parametrize(
    ("data_type", "raw", "text"),
    [
        ("NUMBER", 2.5, "2.5"),
        ("NUMBER", 7, "7"),
        ("NUMBER", True, ""),
        ("DATE", "2027-03-01T00:00:00Z", "2027-03-01"),
        ("DATE", "soon", ""),
        ("SINGLE_SELECT", " Done ", "Done"),
        ("SINGLE_SELECT", "x" * 300, "x" * 256),
        # A cut that lands on a space keeps none: the link writer stores keywords stripped.
        ("ITERATION", "x" * 255 + " yz", "x" * 255),
        ("TEXT", "free text", ""),
    ],
)
def test_a_value_is_carried_as_its_canonical_text(data_type: str, raw: Any, text: str) -> None:
    assert github_issues.board_value(data_type, raw) == text


async def test_owner_and_number_are_variables_and_each_call_draws_graphql(
    fake: FakeGitHub, upstream_budgets: FakeBudgets
) -> None:
    fake.board("acme", 7, title="Roadmap")
    await github_issues.board_list(_inst(), "acme")
    await github_issues.board_page(_inst(), "acme", 7)
    for request in fake.requests:
        body = json.loads(request.content)
        assert body["variables"]["owner"] == "acme"
        assert "acme" not in body["query"] and "7)" not in body["query"]
    assert {key.method_class for key, *_ in upstream_budgets.log} == {"graphql"}


async def test_every_call_of_one_scope_draws_on_its_one_credential_key(
    fake: FakeGitHub, upstream_budgets: FakeBudgets, key: tuple[str, Any]
) -> None:
    fake.board("acme", 7, title="Roadmap")
    fake.issue(REPO, 12, updated=1, pull_request=True)
    app = github_feed.Application(APP_ID, INSTALLATION, key[0])
    with upstream_draw.scope(
        "acme", "sync", credential_id="cred-1", upstream="github", principal="sync"
    ):
        inst = await github_issues.installation(app)
        await github_issues.pull_detail(inst, REPO, 12, max_bytes=1_000_000)
        await github_issues.board_list(inst, "acme")
        await github_issues.board_page(inst, "acme", 7)
    keys = {k for k, *_ in upstream_budgets.log}
    assert {k.method_class for k in keys} == {"token", "graphql"}
    assert {k.credential_id for k in keys} == {"cred-1"}
    # The detail and both board reads share one GraphQL budget.
    assert {k for k in keys if k.method_class == "graphql"} == {
        BudgetKey("acme", "cred-1", "github", "graphql")
    }


async def test_an_owner_or_board_it_cannot_see_is_not_found(fake: FakeGitHub) -> None:
    with pytest.raises(github_issues.NotFound):
        await github_issues.board_list(_inst(), "nobody")
    with pytest.raises(github_issues.NotFound):
        await github_issues.board_page(_inst(), "acme", 9)


async def test_another_error_is_a_vendor_error_and_a_rate_limit_is_its_own(
    fake: FakeGitHub,
) -> None:
    fake.permissions = {"issues": "read", "metadata": "read"}
    fake.board("acme", 7, title="Roadmap")
    with pytest.raises(github_issues.VendorError) as failed:
        await github_issues.board_page(_inst(), "acme", 7)
    assert not isinstance(failed.value, github_issues.NotFound)
    limited = {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "slow down"}]}
    fake.queue("/graphql", httpx.Response(200, json=limited))
    with pytest.raises(github_issues.RateLimited):
        await github_issues.board_list(_inst(), "acme")


async def test_a_board_call_outside_a_draw_scope_sends_nothing(fake: FakeGitHub) -> None:
    fake.board("acme", 7, title="Roadmap")
    token = upstream_draw._SCOPE.set(None)  # the fixture's scope, left for this call
    try:
        with pytest.raises(RuntimeError):
            await github_issues.board_page(_inst(), "acme", 7)
    finally:
        upstream_draw._SCOPE.reset(token)
    assert fake.requests == []
