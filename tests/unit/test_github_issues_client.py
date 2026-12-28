"""`server.clients.github_issues`: the installation-wide token and its read-only rule, the
installation's repositories, a repository's issue pages and an issue's comments; each
request drawn from the upstream budget before it is sent and observed after, a rate limit
told apart from a refusal, and no redirect or foreign next link followed. Every request
goes through `tests.unit.github_issues_fake.FakeGitHub`, inside the unit suite's draw
scope (`draw_scope`)."""

from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from email.utils import formatdate
from typing import Any

import httpx
import pytest

from server.clients import github_feed, github_issues, page_step, upstream_draw
from server.core import gcra, upstream_budget
from server.core.upstream_budget import BudgetKey
from tests.unit.clock_fake import ManualClock
from tests.unit.github_issues_fake import APP_ID, INSTALLATION, TOKEN, FakeGitHub, at, pem
from tests.unit.upstream_budget_fake import FakeBudgets

REPO = "acme/api"
KEY = BudgetKey("acme", "source:test", "test", "rest")

pytestmark = pytest.mark.usefixtures("draw_scope")


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def fake(key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    found = FakeGitHub(key[1]).install(monkeypatch)
    found.repo(REPO)
    return found


@pytest.fixture
def app(key: tuple[str, Any]) -> github_feed.Application:
    return github_feed.Application(APP_ID, INSTALLATION, key[0])


def _inst() -> github_issues.Installation:
    return github_issues.Installation(TOKEN, INSTALLATION, APP_ID, READ)


READ = {"issues": "read", "metadata": "read"}


async def test_the_token_is_minted_for_the_whole_installation_with_its_permissions(
    fake: FakeGitHub, app: github_feed.Application
) -> None:
    inst = await github_issues.installation(app)
    assert inst.token == TOKEN and dict(inst.permissions) == READ
    [request] = fake.requests
    assert request.url.host == "api.github.com"
    assert request.url.path == f"/app/installations/{INSTALLATION}/access_tokens"
    # No body: a token asked for some repositories would hide the others' permissions.
    assert request.content == b""
    assert TOKEN not in repr(inst)


async def test_every_permission_beyond_read_is_refused_by_name(
    fake: FakeGitHub, app: github_feed.Application
) -> None:
    fake.permissions = {**READ, "issues": "write", "contents": "write", "pull_requests": "read"}
    with pytest.raises(github_issues.PermissionRefused) as refused:
        await github_issues.installation(app)
    assert refused.value.names == ("contents:write", "issues:write")


@pytest.mark.parametrize("level", ["write", "read"])
async def test_a_permission_of_another_shape_is_refused_and_never_named(
    fake: FakeGitHub, app: github_feed.Application, level: str
) -> None:
    fake.permissions = {**READ, "Deploy-Keys2": level, "<b>": level}
    with pytest.raises(github_issues.PermissionRefused) as refused:
        await github_issues.installation(app)
    assert refused.value.names == (github_issues.UNRECOGNISED_PERMISSION,)
    assert "Deploy" not in str(refused.value) and "<b>" not in str(refused.value)


@pytest.mark.parametrize("level", ["write", "admin", "w" * 16])
async def test_a_level_with_the_shape_of_one_is_named(
    fake: FakeGitHub, app: github_feed.Application, level: str
) -> None:
    fake.permissions = {**READ, "contents": level}
    with pytest.raises(github_issues.PermissionRefused) as refused:
        await github_issues.installation(app)
    assert refused.value.names == (f"contents:{level}",)
    assert str(refused.value) == f"github installation: beyond read: contents:{level}"


# Levels an answer may state that have no shape of one, a JSON value that is no string
# among them.
OTHER_LEVELS: dict[str, Any] = {
    "upper_case": "Write",
    "space": "read write",
    "punctuation": "write!",
    "colon": "wr:ite",
    "markup": "<b>write</b>",
    "digit": "write2",
    "control_character": "write\x00",
    "line_break_at_the_end": "write\n",
    "line_break_inside": "write\r\nadmin",
    "letter_outside_ascii": "wr\u0131te",
    "seventeen_letters": "w" * 17,
    "forty_letters": "w" * 40,
    "empty": "",
    "number": 7,
    "true": True,
    "list": ["write"],
    "object": {"write": "admin"},
    "none": None,
}


@pytest.mark.parametrize("level", list(OTHER_LEVELS.values()), ids=list(OTHER_LEVELS))
async def test_a_level_of_another_shape_is_refused_and_never_named(
    fake: FakeGitHub, app: github_feed.Application, level: Any
) -> None:
    """Fails when a refusal holds any of a level the answer states in another shape."""
    fake.permissions = {**READ, "contents": level}
    with pytest.raises(github_issues.PermissionRefused) as refused:
        await github_issues.installation(app)
    assert refused.value.names == (f"contents:{github_issues.UNRECOGNISED_LEVEL}",)
    assert str(refused.value) == "github installation: beyond read: contents:unrecognised_level"


@pytest.mark.parametrize("level", ["NaN", "Infinity", "1e999"])
async def test_a_level_stated_as_a_bare_nan_or_infinity_is_refused_and_never_named(
    fake: FakeGitHub, app: github_feed.Application, level: str
) -> None:
    """Fails when a refusal names `nan` or `inf`, the text of a value that is no string."""
    # The answer's bytes, queued: the writer `FakeGitHub` answers through states none of
    # these, and the client's reader takes each as a number, one past a double's range
    # (`1e999`) as infinity.
    stated = f'{{"issues": "read", "metadata": "read", "contents": {level}}}'
    body = f'{{"token": "{TOKEN}", "permissions": {stated}}}'
    assert isinstance(json.loads(body)["permissions"]["contents"], float)
    path = f"/app/installations/{INSTALLATION}/access_tokens"
    fake.queue(path, httpx.Response(201, content=body.encode()))
    with pytest.raises(github_issues.PermissionRefused) as refused:
        await github_issues.installation(app)
    assert refused.value.names == (f"contents:{github_issues.UNRECOGNISED_LEVEL}",)
    assert str(refused.value) == "github installation: beyond read: contents:unrecognised_level"


async def test_a_refusal_s_names_hold_lower_case_letters_underscores_and_one_colon(
    fake: FakeGitHub, app: github_feed.Application
) -> None:
    others = {f"perm_{name}": level for name, level in OTHER_LEVELS.items()}
    fake.permissions = {**READ, **others, "contents": "admin", "Deploy-Keys2": "wr ite"}
    with pytest.raises(github_issues.PermissionRefused) as refused:
        await github_issues.installation(app)
    names = refused.value.names
    assert len(names) == len(others) + 2 and "contents:admin" in names
    # Every name but the fixed word of a permission of another shape is `<name>:<level>`.
    unpaired = [n for n in names if not re.fullmatch(r"[a-z_]+:[a-z_]+", n)]
    assert unpaired == [github_issues.UNRECOGNISED_PERMISSION]


@pytest.mark.parametrize(
    ("permissions", "missing"),
    [
        ({"metadata": "read"}, ("issues:read",)),
        ({"issues": "read"}, ("metadata:read",)),
        ({}, ("issues:read", "metadata:read")),
    ],
)
async def test_a_missing_read_of_issues_or_metadata_is_refused(
    fake: FakeGitHub,
    app: github_feed.Application,
    permissions: dict[str, str],
    missing: tuple[str, ...],
) -> None:
    fake.permissions = permissions
    with pytest.raises(github_issues.MissingPermission) as refused:
        await github_issues.installation(app)
    assert refused.value.names == missing


async def test_a_key_that_cannot_sign_or_that_github_refuses_is_a_refused_credential(
    fake: FakeGitHub, key: tuple[str, Any]
) -> None:
    with pytest.raises(github_issues.CredentialRefused) as refused:
        await github_issues.installation(github_feed.Application(APP_ID, INSTALLATION, "x"))
    assert "x" not in str(refused.value).split(": ", 1)[1]
    assert fake.requests == []
    other, _ = pem()
    with pytest.raises(github_issues.CredentialRefused):
        await github_issues.installation(github_feed.Application(APP_ID, INSTALLATION, other))


async def test_an_installation_github_does_not_know_or_suspended_is_a_refused_credential(
    fake: FakeGitHub, key: tuple[str, Any], app: github_feed.Application
) -> None:
    # A wrong installation id, or an App uninstalled since: GitHub answers 404.
    gone = github_feed.Application(APP_ID, INSTALLATION + 1, key[0])
    with pytest.raises(github_issues.CredentialRefused) as refused:
        await github_issues.installation(gone)
    assert refused.value.status == 404
    path = f"/app/installations/{INSTALLATION}/access_tokens"
    fake.queue(path, httpx.Response(403, json={"message": "This installation has been suspended"}))
    with pytest.raises(github_issues.CredentialRefused) as refused:
        await github_issues.installation(app)
    assert refused.value.status == 403
    # A 403 that is a rate limit stays one.
    fake.queue(path, httpx.Response(403, headers={"x-ratelimit-remaining": "0"}))
    with pytest.raises(github_issues.RateLimited):
        await github_issues.installation(app)


@pytest.mark.parametrize("status", [403, 404])
async def test_a_refused_installation_s_text_is_its_status_and_none_of_the_error_s(
    app: github_feed.Application, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Fails when the refusal keeps the text of the error it replaces."""

    async def refused_in_words(*_: Any, **__: Any) -> Any:
        error = github_issues.NotFound if status == 404 else github_issues.VendorError
        raise error(f"github installation: http_{status}: the answer's words", status=status)

    monkeypatch.setattr(github_issues, "_send", refused_in_words)
    with pytest.raises(github_issues.CredentialRefused) as refused:
        await github_issues.installation(app)
    assert str(refused.value) == f"github installation: http_{status}"
    assert refused.value.status == status


async def test_the_installation_s_repositories_are_read_page_by_page(fake: FakeGitHub) -> None:
    fake.repo_page_size = 2
    for n in range(4):
        fake.repo(f"acme/r{n}", private=n == 1)
    fake.repo("acme/elsewhere", installed=False)
    found, complete = await github_issues.installed_repositories(_inst())
    assert complete
    assert [(r.full_name, r.private) for r in found] == [
        ("acme/api", False),
        ("acme/r0", False),
        ("acme/r1", True),
        ("acme/r2", False),
        ("acme/r3", False),
    ]
    assert len(fake.requests) == 3


async def test_the_installation_s_list_stops_where_a_lookup_of_each_one_missing_costs_less(
    fake: FakeGitHub,
) -> None:
    for n in range(249):
        fake.repo(f"acme/r{n:03d}")  # with acme/api, three pages of 100

    async def listed(*wanted: str) -> tuple[list[str], bool, int]:
        fake.requests.clear()
        found, complete = await github_issues.installed_repositories(_inst(), wanted)
        return [r.full_name for r in found], complete, len(fake.requests)

    # Named on the first page: no other is asked.
    names, complete, asked = await listed("acme/r000")
    assert (len(names), complete, asked) == (100, False, 1)
    # Two pages left and one repository missing: one lookup costs less than the pages.
    assert (await listed("acme/r150"))[1:] == (False, 1)
    # Three missing: every page is read, and the list is complete.
    names, complete, asked = await listed("acme/r150", "acme/r220", "acme/elsewhere")
    assert (len(names), complete, asked) == (250, True, 3)
    found, complete = await github_issues.installed_repositories(_inst())
    assert len(found) == 250 and complete


async def test_a_failed_page_leaves_the_list_incomplete_and_a_rate_limit_raises(
    fake: FakeGitHub,
) -> None:
    fake.repo_page_size = 1
    fake.repo("acme/web")
    fake.queue(
        "/installation/repositories",
        httpx.Response(
            200,
            json=_one("acme/api"),
            headers={
                "link": '<https://api.github.com/installation/repositories?page=2>; rel="next"'
            },
        ),
    )
    fake.queue("/installation/repositories", httpx.Response(502))
    found, complete = await github_issues.installed_repositories(_inst())
    assert [r.full_name for r in found] == ["acme/api"] and not complete
    fake.queue("/installation/repositories", _limited())
    with pytest.raises(github_issues.RateLimited):
        await github_issues.installed_repositories(_inst())


def _one(name: str) -> dict[str, Any]:
    return {"repositories": [{"id": 1, "full_name": name, "private": False}]}


def _limited(**headers: str) -> httpx.Response:
    reset = str(int(time.time()) + 120)
    return httpx.Response(
        403,
        json={"message": "API rate limit exceeded"},
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset, **headers},
    )


async def test_a_listing_drops_pull_requests_and_follows_cursor_next_links(
    fake: FakeGitHub,
) -> None:
    for n in range(1, 1051):
        fake.issue(REPO, n, updated=n)
    fake.issue(REPO, 1051, updated=1051, pull_request=True)
    listed: list[int] = []
    url, pages = "", 0
    while True:
        page = await github_issues.issue_page(_inst(), REPO, since="", url=url)
        listed += [i["number"] for i in page.issues]
        pages += 1
        if not page.next_url:
            break
        url = page.next_url
    assert listed == list(range(1, 1051)) and pages == 11
    # The last page's pull request is not listed, but its change time is the page's latest.
    assert page.newest == at(1051)
    first = fake.requests[0].url.params
    assert (first["state"], first["sort"], first["direction"], first["per_page"]) == (
        "all",
        "updated",
        "asc",
        "100",
    )
    assert "since" not in first
    # The next links name the repository by its id and carry an opaque cursor.
    assert fake.requests[1].url.path == "/repositories/1000/issues"


async def test_a_listing_from_a_stamp_asks_since_it(fake: FakeGitHub) -> None:
    fake.issue(REPO, 1, updated=1)
    fake.issue(REPO, 2, updated=5)
    page = await github_issues.issue_page(_inst(), REPO, since="2026-01-01T00:05:00.000Z")
    assert [i["number"] for i in page.issues] == [2]
    assert fake.requests[0].url.params["since"] == "2026-01-01T00:05:00.000Z"


@pytest.mark.parametrize(
    "url",
    [
        "https://api.example.com/repos/acme/api/issues?page=2",
        "http://api.github.com/repos/acme/api/issues?page=2",
        "https://api.github.com:8443/repos/acme/api/issues?page=2",
        "https://api.github.com/repos/acme/api/pulls?page=2",
        "https://api.github.com/user/repos?page=2",
    ],
)
async def test_a_next_link_outside_the_listing_is_refused_and_never_sent(
    fake: FakeGitHub, url: str
) -> None:
    fake.queue(
        f"/repos/{REPO}/issues",
        httpx.Response(200, json=[], headers={"link": f'<{url}>; rel="next"'}),
    )
    with pytest.raises(github_issues.VendorError, match="next link outside the listing"):
        await github_issues.issue_page(_inst(), REPO, since="")
    with pytest.raises(github_issues.VendorError, match="next link outside the listing"):
        await github_issues.issue_page(_inst(), REPO, since="", url=url)
    assert len(fake.requests) == 1


async def test_a_redirect_is_never_followed_and_carries_its_address(fake: FakeGitHub) -> None:
    fake.queue(
        f"/repos/{REPO}",
        httpx.Response(301, headers={"location": "/repositories/42"}),
    )
    with pytest.raises(github_issues.Redirected) as moved:
        await github_issues.repository(_inst(), REPO)
    assert moved.value.location == "https://api.github.com/repositories/42"
    assert "repositories/42" not in str(moved.value)
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, github_issues.CredentialRefused),
        (404, github_issues.NotFound),
        (410, github_issues.VendorError),
        (403, github_issues.VendorError),
        (500, github_issues.VendorError),
    ],
)
async def test_each_refusal_is_its_error_with_the_status_only(
    fake: FakeGitHub, status: int, error: type[Exception]
) -> None:
    fake.queue(f"/repos/{REPO}/issues", httpx.Response(status, json={"message": "secret body"}))
    with pytest.raises(error) as refused:
        await github_issues.issue_page(_inst(), REPO, since="")
    assert not isinstance(refused.value, github_issues.RateLimited)
    assert str(refused.value) == f"github issues: http_{status}"
    assert refused.value.status == status  # type: ignore[attr-defined]


async def test_a_private_repository_outside_the_installation_is_not_found(
    fake: FakeGitHub,
) -> None:
    fake.repo("acme/secret", private=True, installed=False)
    fake.repo("acme/open", installed=False)
    with pytest.raises(github_issues.NotFound):
        await github_issues.repository(_inst(), "acme/secret")
    found = await github_issues.repository(_inst(), "Acme/Open")
    assert (found.full_name, found.private) == ("acme/open", False)


async def test_comments_are_read_newest_first_until_the_byte_bound(fake: FakeGitHub) -> None:
    fake.issue(REPO, 1, updated=1)
    for n in range(250):
        fake.comment(REPO, 1, body=f"{n:03d}" + "x" * 97, minute=n)
    nodes, total = await github_issues.comments(_inst(), REPO, 1, max_bytes=1_000_000)
    assert total == 250 and [n["body"][:3] for n in nodes] == [f"{n:03d}" for n in range(250)]
    assert fake.graphql_numbers() == [1, 1, 1]
    fake.requests.clear()
    # Each page holds 10,000 bytes of bodies: the bound is reached after the second.
    nodes, total = await github_issues.comments(_inst(), REPO, 1, max_bytes=15_000)
    assert total == 250 and len(nodes) == 200
    assert nodes[0]["body"][:3] == "050" and nodes[-1]["body"][:3] == "249"
    assert len(fake.requests) == 2
    first = fake.requests[0]
    assert first.method == "POST" and first.url.path == "/graphql"


async def test_a_comment_page_past_the_byte_bound_is_asked_again_smaller(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.issue(REPO, 1, updated=1)
    for n in range(30):
        fake.comment(REPO, 1, body=f"{n:03d}" + "x" * 997, minute=n)
    # 30 comments and 25 pass the bound, 5 do not.
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 20_000)
    nodes, total = await github_issues.comments(_inst(), REPO, 1, max_bytes=1_000_000)
    assert total == 30 and [n["body"][:3] for n in nodes] == [f"{n:03d}" for n in range(30)]
    sizes = [json.loads(r.content)["variables"]["last"] for r in fake.requests]
    assert sizes == [100, 25, 5, 5, 5, 5, 5, 5]
    # Past the smallest page the comments are too large.
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 2_000)
    with pytest.raises(github_issues.TooLarge):
        await github_issues.comments(_inst(), REPO, 1, max_bytes=1_000_000)
    assert [github_issues.smaller_page(n) for n in github_issues.PAGE_SIZES] == [25, 5, 0]


async def test_a_comment_query_error_is_a_vendor_error_or_a_rate_limit(fake: FakeGitHub) -> None:
    fake.queue("/graphql", httpx.Response(200, json={"errors": [{"type": "INTERNAL"}]}))
    with pytest.raises(github_issues.VendorError, match="graphql_error"):
        await github_issues.comments(_inst(), REPO, 1, max_bytes=100)
    fake.queue("/graphql", httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]}))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.comments(_inst(), REPO, 1, max_bytes=100)
    assert limited.value.retry_after_s == github_issues.DEFAULT_RETRY_AFTER_S
    with pytest.raises(github_issues.NotFound):
        await github_issues.comments(_inst(), REPO, 99, max_bytes=100)


# -- a page that fails, asked again smaller ---------------------------------------------------

STEP = page_step.StepPolicy(floor=1, retries=6)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    found = ManualClock()
    monkeypatch.setattr(page_step, "_sleep", found.async_sleep)
    return found


@pytest.mark.parametrize(
    ("error", "transient"),
    [
        (github_issues.VendorError("x", status=500), True),
        (github_issues.VendorError("x", status=502), True),
        (github_issues.VendorError("x", status=503), True),
        (github_issues.VendorError("x", status=504), True),
        (github_issues.Unreachable("x"), True),
        (github_issues.VendorError("x", status=501), False),
        (github_issues.VendorError("x", status=422), False),
        (github_issues.VendorError("x", status=410), False),
        (github_issues.NotJson("x: body is not JSON", status=200), True),
        (github_issues.VendorError("x: unexpected answer"), False),
        (github_issues.VendorError("x", status=200), False),
        (github_issues.CredentialRefused("x", status=401), False),
        (github_issues.NotFound("x", status=404), False),
        (github_issues.RateLimited("x", retry_after_s=1), False),
        (github_issues.TooLarge("x"), False),
        (TimeoutError(), False),
    ],
)
def test_only_a_server_error_a_body_not_json_or_no_answer_is_worth_a_smaller_page(
    error: BaseException, transient: bool
) -> None:
    assert github_issues.transient(error) is transient


async def test_a_body_cut_short_is_no_answer_and_worth_a_smaller_page(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    served = fake.answer

    def cut(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/issues"):
            raise httpx.RemoteProtocolError("peer closed connection")
        return served(request)

    monkeypatch.setattr(fake, "answer", cut)
    with pytest.raises(github_issues.Unreachable) as failed:
        await github_issues.issue_page(_inst(), REPO, since="")
    assert github_issues.transient(failed.value)


def _entries(first: int, n: int) -> list[dict[str, Any]]:
    return [{"number": k, "updated_at": at(k)} for k in range(first, first + n)]


async def test_a_page_number_link_asked_smaller_starts_where_it_did(fake: FakeGitHub) -> None:
    query = "state=all&sort=updated&direction=asc&per_page=100&since=2026-01-01T00%3A00%3A00Z"
    url = f"https://api.github.com/repositories/1000/issues?{query}&page=3"
    # Two pages of 100 were read: the page of 12 holding the 201st entry is the 17th, which
    # starts at the 193rd, so its first 8 were read already.
    fake.queue("/repositories/1000/issues", httpx.Response(200, json=_entries(193, 12)))
    page = await github_issues.issue_page(_inst(), REPO, since="", url=url, per_page=12)
    assert [i["number"] for i in page.issues] == [201, 202, 203, 204]
    [request] = fake.requests
    assert (request.url.scheme, request.url.host, request.url.path) == (
        "https",
        "api.github.com",
        "/repositories/1000/issues",
    )
    params = dict(request.url.params)
    assert params == {
        "state": "all",
        "sort": "updated",
        "direction": "asc",
        "since": "2026-01-01T00:00:00Z",
        "per_page": "12",
        "page": "17",
    }


async def test_a_page_number_link_asked_at_its_own_size_is_sent_as_it_is(
    fake: FakeGitHub,
) -> None:
    fake.issue(REPO, 1, updated=1)
    for url, size in (
        ("https://api.github.com/repositories/1000/issues?per_page=100&page=3", 100),
        # One that names no size is never asked at another.
        ("https://api.github.com/repositories/1000/issues?page=3", 50),
    ):
        fake.requests.clear()
        await github_issues.issue_page(_inst(), REPO, since="", url=url, per_page=size)
        assert str(fake.requests[0].url) == url


@pytest.mark.parametrize(
    ("page", "per_page"),
    [
        ("\u00b2", "100"),
        ("\u0663", "100"),
        ("9" * 10, "100"),
        ("9" * 5000, "100"),
        ("-1", "100"),
        ("1_0", "100"),
        ("", "100"),
        ("3", "\u00b2"),
        ("3", "\u0663"),
        ("3", "9" * 10),
        ("3", "-1"),
        ("3", "1_0"),
    ],
    ids=[
        "superscript",
        "arabic-indic",
        "ten",
        "5000",
        "minus",
        "underscore",
        "empty",
        "size-superscript",
        "size-arabic-indic",
        "size-ten",
        "size-minus",
        "size-underscore",
    ],
)
async def test_a_page_number_link_whose_page_or_size_is_no_count_is_sent_as_it_is(
    fake: FakeGitHub, page: str, per_page: str
) -> None:
    """Fails when a next link's `page` or `per_page` is converted at any length, from a
    minus sign or an underscore, or from digits outside ASCII, which `int` refuses or
    reads as a number the link does not write: the client raises, or asks another page
    than the link names. A link whose `page` is blank is a page-number link too, sent
    at its own size."""
    # An answer of its own: the listing stand-in converts the page it is asked.
    fake.queue("/repositories/1000/issues", httpx.Response(200, json=_entries(1, 1)))
    url = f"https://api.github.com/repositories/1000/issues?per_page={per_page}&page={page}"
    await github_issues.issue_page(_inst(), REPO, since="", url=url, per_page=12)
    [request] = fake.requests
    assert request.url.params.multi_items() == [("per_page", per_page), ("page", page)]


def test_a_count_is_ascii_digits_of_at_most_nine() -> None:
    """Fails when a `page` or `per_page` reads as a number from a sign, a space or an
    underscore, each of which `int` reads through, from no text, from digits outside
    ASCII (one `int` refuses, one it reads) or from more than nine digits, or when nine
    digits read as none."""
    refused = ("\u00b2", "\u0663", "9" * 10, "9" * 5000, "-1", "+1", " 1", "1 ", "1_0", "", None)
    assert [int(value) for value in ("+1", " 1", "1 ", "1_0")] == [1, 1, 1, 10]
    assert [github_issues._count(value) for value in refused] == [0] * len(refused)
    assert github_issues._count("999999999") == 999_999_999


async def test_a_cursor_link_asked_smaller_sends_the_same_cursor(fake: FakeGitHub) -> None:
    for n in range(1, 1051):
        fake.issue(REPO, n, updated=n)
    url = (
        "https://api.github.com/repositories/1000/issues"
        "?state=all&sort=updated&direction=asc&per_page=100&after=700"
    )
    page = await github_issues.issue_page(_inst(), REPO, since="", url=url, per_page=50)
    assert [i["number"] for i in page.issues] == list(range(701, 751))
    [request] = fake.requests
    assert request.url.host == "api.github.com"
    assert request.url.path == "/repositories/1000/issues"
    assert (request.url.params["after"], request.url.params["per_page"]) == ("700", "50")
    assert "per_page=50" in page.next_url and "after=750" in page.next_url


async def test_a_failing_page_of_the_installation_s_list_is_asked_again_smaller(
    fake: FakeGitHub, clock: ManualClock
) -> None:
    for n in range(249):
        fake.repo(f"acme/r{n:03d}")  # with acme/api, three pages of 100
    served, failed = fake.answer, []

    def second_page_fails_once(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2" and not failed:
            failed.append(request)
            fake.requests.append(request)
            return httpx.Response(502)
        return served(request)

    fake.answer = second_page_fails_once  # type: ignore[method-assign]
    found, complete = await github_issues.installed_repositories(_inst(), policy=STEP)
    assert complete and len({r.full_name for r in found}) == len(found) == 250
    asked = [(r.url.params.get("per_page"), r.url.params.get("page")) for r in fake.requests]
    # The page of 50 holding the 101st starts there; the pages after it keep that size.
    assert asked == [("100", None), ("100", "2"), ("50", "3"), ("50", "4"), ("50", "5")]
    assert clock.sleeps == [1]


async def test_a_page_of_the_installation_s_list_that_keeps_failing_ends_it_incomplete(
    fake: FakeGitHub, clock: ManualClock
) -> None:
    for n in range(249):
        fake.repo(f"acme/r{n:03d}")
    served = fake.answer

    def second_page_fails(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page"):
            fake.requests.append(request)
            return httpx.Response(503)
        return served(request)

    fake.answer = second_page_fails  # type: ignore[method-assign]
    found, complete = await github_issues.installed_repositories(_inst(), policy=STEP)
    assert len(found) == 100 and not complete
    assert len(fake.requests) == 1 + 7 and clock.sleeps == [1, 2, 4, 8, 16, 16]


async def test_a_failing_comment_page_is_asked_again_smaller_from_its_cursor(
    fake: FakeGitHub, clock: ManualClock
) -> None:
    fake.issue(REPO, 1, updated=1)
    for n in range(120):
        fake.comment(REPO, 1, body=f"{n:03d}", minute=n)
    fake.queue("/graphql", httpx.Response(502))
    nodes, total = await github_issues.comments(_inst(), REPO, 1, max_bytes=10**6, policy=STEP)
    assert total == 120 and [n["body"] for n in nodes] == [f"{n:03d}" for n in range(120)]
    asked = [json.loads(r.content)["variables"] for r in fake.requests]
    # The page after the one that answered at 50 is asked at the full size again.
    assert [(v["last"], v["before"]) for v in asked] == [(100, None), (50, None), (100, "70")]


async def test_a_comment_page_that_answered_smaller_does_not_count_against_the_page_bound(
    fake: FakeGitHub, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_issues, "MAX_COMMENT_PAGES", 2)
    fake.issue(REPO, 1, updated=1)
    for n in range(250):
        fake.comment(REPO, 1, body=f"{n:03d}", minute=n)
    # Without a failure the bound reads the newest 200.
    nodes, total = await github_issues.comments(_inst(), REPO, 1, max_bytes=10**6, policy=STEP)
    assert (len(nodes), total) == (200, 250)
    # The newest page answers only at 3 and does not count: two full pages follow, so the
    # read holds the 200 a read without the failure holds, and three more.
    fake.requests.clear()
    for _ in range(5):
        fake.queue("/graphql", httpx.Response(502))
    nodes, total = await github_issues.comments(_inst(), REPO, 1, max_bytes=10**6, policy=STEP)
    assert [n["body"] for n in nodes] == [f"{n:03d}" for n in range(47, 250)] and total == 250
    asked = [json.loads(r.content)["variables"] for r in fake.requests]
    assert [v["last"] for v in asked] == [100, 50, 25, 12, 6, 3, 100, 100]


async def test_a_comment_page_that_keeps_failing_is_stuck(
    fake: FakeGitHub, clock: ManualClock
) -> None:
    fake.issue(REPO, 1, updated=1)
    fake.comment(REPO, 1, body="Seen again.")
    for _ in range(3):
        fake.queue("/graphql", httpx.Response(504))
    with pytest.raises(page_step.PageStuck) as stuck:
        await github_issues.comments(
            _inst(), REPO, 1, max_bytes=100, policy=page_step.StepPolicy(1, 2)
        )
    assert (stuck.value.position, stuck.value.size, stuck.value.tries) == ("comment page 1", 25, 3)
    assert stuck.value.status == 504
    # By default a failing page is stuck at once.
    fake.queue("/graphql", httpx.Response(502))
    with pytest.raises(page_step.PageStuck):
        await github_issues.comments(_inst(), REPO, 1, max_bytes=100)


def _html() -> httpx.Response:
    """A 200 whose body is an HTML error page, as a front end serves one under load."""
    return httpx.Response(200, text="<html>busy</html>", headers={"content-type": "text/html"})


async def test_a_page_answered_200_with_a_body_not_json_is_asked_again_smaller(
    fake: FakeGitHub, clock: ManualClock
) -> None:
    """Fails when an answer of 200 whose body is not JSON fails its page at once: the
    comment page, a GraphQL query, is asked again after one pause and read."""
    fake.issue(REPO, 1, updated=1)
    for n in range(3):
        fake.comment(REPO, 1, body=f"{n:03d}", minute=n)
    fake.queue("/graphql", _html())
    nodes, total = await github_issues.comments(_inst(), REPO, 1, max_bytes=10**6, policy=STEP)
    assert total == 3 and [n["body"] for n in nodes] == ["000", "001", "002"]
    asked = [json.loads(r.content)["variables"]["last"] for r in fake.requests]
    assert asked == [100, 50] and clock.sleeps == [1]


async def test_a_page_answered_200_with_a_body_not_json_every_time_is_stuck(
    fake: FakeGitHub, clock: ManualClock
) -> None:
    fake.issue(REPO, 1, updated=1)
    fake.comment(REPO, 1, body="Seen again.")
    for _ in range(3):
        fake.queue("/graphql", _html())
    with pytest.raises(page_step.PageStuck) as stuck:
        await github_issues.comments(
            _inst(), REPO, 1, max_bytes=100, policy=page_step.StepPolicy(1, 2)
        )
    assert (stuck.value.position, stuck.value.size, stuck.value.tries) == ("comment page 1", 25, 3)
    # The last answer's status, named as an answer that could not be read.
    assert stuck.value.status == 200 and str(stuck.value).endswith("(bad_answer)")
    assert len(fake.requests) == 3 and clock.sleeps == [1, 2]


async def test_a_single_request_answered_200_with_a_body_not_json_fails_at_once(
    fake: FakeGitHub,
) -> None:
    """Outside a page step, the request fails at once with the answer's status."""
    fake.queue(f"/repos/{REPO}", _html())
    with pytest.raises(github_issues.NotJson) as failed:
        await github_issues.repository(_inst(), REPO)
    assert failed.value.status == 200 and str(failed.value) == "github repository: body is not JSON"
    assert len(fake.requests) == 1


# -- whether issues still exist, and one issue's own lookup -----------------------------------


async def test_an_exist_query_sends_each_number_as_a_typed_variable(fake: FakeGitHub) -> None:
    for n in (57, 68):
        fake.issue(REPO, n, updated=1)
    fake.issue(REPO, 79, updated=1, pull_request=True)
    found = await github_issues.exist(_inst(), REPO, [57, 68, 79, 95])
    assert found == {57: True, 68: True, 79: False, 95: False}
    [request] = fake.requests
    body = json.loads(request.content)
    # The aliases are built from the batch's index alone (0 to 3): no digit of the input
    # is in the query's text.
    assert not any(d in body["query"] for d in "56789")
    assert "$n0: Int!" in body["query"] and "i3: issue(number: $n3)" in body["query"]
    numbers = {"n0": 57, "n1": 68, "n2": 79, "n3": 95}
    assert body["variables"] == {"owner": "acme", "name": "api", **numbers}


async def test_an_exist_query_reads_whole_or_raises(fake: FakeGitHub) -> None:
    errors = [{"type": "NOT_FOUND", "path": ["repository", "i0"]}, {"type": "INTERNAL"}]
    answer = {"data": {"repository": {"i0": None, "i1": {"number": 2}}}, "errors": errors}
    fake.queue("/graphql", httpx.Response(200, json=answer))
    with pytest.raises(github_issues.VendorError, match="graphql_error"):
        await github_issues.exist(_inst(), REPO, [1, 2])
    # A repository it does not resolve decides none of its issues.
    with pytest.raises(github_issues.VendorError, match="unexpected answer"):
        await github_issues.exist(_inst(), "acme/gone", [1])
    fake.queue("/graphql", httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]}))
    with pytest.raises(github_issues.RateLimited):
        await github_issues.exist(_inst(), REPO, [1])
    fake.queue("/graphql", httpx.Response(502))
    with pytest.raises(github_issues.VendorError) as failed:
        await github_issues.exist(_inst(), REPO, [1])
    assert failed.value.status == 502


def _moved(repo_id: int) -> httpx.Response:
    location = f"https://api.github.com/repositories/{repo_id}/issues/12"
    return httpx.Response(301, headers={"location": location})


async def test_an_issue_s_lookup_tells_present_gone_moved_and_renamed_apart(
    fake: FakeGitHub,
) -> None:
    entry = fake.issue(REPO, 5, updated=3, title="Join order")
    repo_id = fake.repos[REPO].repo_id
    found = await github_issues.lookup(_inst(), REPO, 5, repo_id=repo_id)
    assert found.outcome == "present" and found.issue == entry
    assert (await github_issues.lookup(_inst(), REPO, 6, repo_id=repo_id)).outcome == "gone"
    path = f"/repos/{REPO}/issues/5"
    fake.queue(path, httpx.Response(410, json={"message": "This issue was deleted"}))
    assert (await github_issues.lookup(_inst(), REPO, 5, repo_id=repo_id)).outcome == "gone"
    # Transferred: the redirect names another repository's id. Renamed: its own.
    fake.queue(path, _moved(repo_id + 1))
    moved = await github_issues.lookup(_inst(), REPO, 5, repo_id=repo_id)
    assert (moved.outcome, moved.issue) == ("moved", None)
    fake.queue(path, _moved(repo_id))
    assert (await github_issues.lookup(_inst(), REPO, 5, repo_id=repo_id)).outcome == "renamed"
    # Never followed: one request each.
    assert fake.paths().count(path) == 4


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(301, headers={"location": "https://api.github.com/repos/acme/web/issues/5"}),
        httpx.Response(
            301, headers={"location": "https://evil.example.com/repositories/9/issues/1"}
        ),
        httpx.Response(
            301, headers={"location": "https://api.github.com:8443/repositories/9/issues/1"}
        ),
        httpx.Response(500),
        httpx.Response(403, json={"message": "Forbidden"}),
        httpx.Response(200, json=["not", "an", "issue"]),
    ],
)
async def test_any_other_answer_to_an_issue_s_lookup_raises(
    fake: FakeGitHub, answer: httpx.Response
) -> None:
    fake.issue(REPO, 5, updated=3)
    fake.queue(f"/repos/{REPO}/issues/5", answer)
    with pytest.raises(github_issues.VendorError) as failed:
        await github_issues.lookup(_inst(), REPO, 5, repo_id=fake.repos[REPO].repo_id)
    assert not isinstance(failed.value, github_issues.NotFound)


async def test_a_lookup_s_rate_limit_and_refused_token_raise_as_such(fake: FakeGitHub) -> None:
    path = f"/repos/{REPO}/issues/5"
    fake.queue(path, httpx.Response(429, headers={"retry-after": "30"}))
    with pytest.raises(github_issues.RateLimited):
        await github_issues.lookup(_inst(), REPO, 5, repo_id=1000)
    fake.queue(path, httpx.Response(401, json={"message": "Bad credentials"}))
    with pytest.raises(github_issues.CredentialRefused):
        await github_issues.lookup(_inst(), REPO, 5, repo_id=1000)


# -- the upstream budget ---------------------------------------------------------------------

Events = list[tuple[Any, ...]]


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> Events:
    """Each draw (its method class), each report (whether it was a throttle, and its wait)
    and each send, in order."""
    seen: Events = []
    acquire, report = upstream_budget.acquire, upstream_budget.report

    async def drawn(key, n, cls, *, principal, declared=None, within_s=None):  # type: ignore[no-untyped-def]
        seen.append(("draw", key.method_class))
        return await acquire(key, n, cls, principal=principal, declared=declared)

    async def reported(key, obs, *, declared=None):  # type: ignore[no-untyped-def]
        seen.append(("report", obs.throttled, obs.retry_after_s))
        await report(key, obs, declared=declared)

    monkeypatch.setattr(upstream_budget, "acquire", drawn)
    monkeypatch.setattr(upstream_budget, "report", reported)
    return seen


@pytest.fixture
def sent(fake: FakeGitHub, events: Events) -> FakeGitHub:
    real = fake.answer

    def answer(request: httpx.Request) -> httpx.Response:
        events.append(("send", request.url.path))
        return real(request)

    fake.answer = answer  # type: ignore[method-assign]
    return fake


async def test_every_request_draws_its_class_before_it_is_sent(
    sent: FakeGitHub, events: Events, app: github_feed.Application
) -> None:
    sent.issue(REPO, 1, updated=1)
    sent.comment(REPO, 1, body="one")
    inst = await github_issues.installation(app)
    await github_issues.installed_repositories(inst)
    await github_issues.issue_page(inst, REPO, since="")
    await github_issues.comments(inst, REPO, 1, max_bytes=100)
    # A draw the budget refused is drawn again once its wait is over: once here.
    drawn_then_sent = [
        e for i, e in enumerate(events) if e[0] == "send" or (e[0] == "draw" and e != events[i - 1])
    ]
    assert drawn_then_sent == [
        ("draw", "token"),
        ("send", f"/app/installations/{INSTALLATION}/access_tokens"),
        ("draw", "rest"),
        ("send", "/installation/repositories"),
        ("draw", "rest"),
        ("send", f"/repos/{REPO}/issues"),
        ("draw", "graphql"),
        ("send", "/graphql"),
    ]
    assert github_issues.METHOD_CLASSES == {"token", "rest", "graphql"}


async def test_a_rate_limit_naming_only_its_reset_is_observed_as_a_429_with_its_wait(
    fake: FakeGitHub, events: Events, upstream_budgets: FakeBudgets
) -> None:
    fake.queue(f"/repos/{REPO}/issues", _limited())
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.issue_page(_inst(), REPO, since="")
    # A primary limit is a rate limit, never a refusal of the repository.
    assert 110 <= limited.value.retry_after_s <= 120
    [report] = [e for e in events if e[0] == "report"]
    assert report[1] is True and 110 <= report[2] <= 120
    assert upstream_budgets.paused(KEY) is not None


async def test_a_retry_after_the_client_cannot_read_still_pauses_the_budget(
    fake: FakeGitHub, events: Events, upstream_budgets: FakeBudgets
) -> None:
    """Fails when a rate limit whose Retry-After is no number of seconds is observed with
    that header: the budget then learns no pause while the caller is told to wait."""
    fake.queue(f"/repos/{REPO}/issues", _answer(429, {"retry-after": "\u00b2"}))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.issue_page(_inst(), REPO, since="")
    assert limited.value.retry_after_s == github_issues.DEFAULT_RETRY_AFTER_S
    # The budget is told the caller's wait, and pauses that long on its store's clock.
    [report] = [e for e in events if e[0] == "report"]
    assert report[1:] == (True, github_issues.DEFAULT_RETRY_AFTER_S)
    assert upstream_budgets.paused(KEY) == pytest.approx(github_issues.DEFAULT_RETRY_AFTER_S)


# The time the client's clock is stopped at (`wall`), in epoch seconds.
WALL = 1_800_000_000


@pytest.fixture
def wall(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock the client reads a reset time and a dated Retry-After against, stopped."""
    found = ManualClock(t=float(WALL))
    monkeypatch.setattr(github_issues, "time", found)
    return found


@pytest.mark.parametrize("dated", [True, False], ids=["from its Date", "from the clock"])
async def test_a_retry_after_that_is_a_date_is_the_wait_the_caller_and_the_budget_are_told(
    fake: FakeGitHub, events: Events, upstream_budgets: FakeBudgets, wall: ManualClock, dated: bool
) -> None:
    """Fails when a rate limit whose Retry-After is an HTTP date pauses the budget for
    another wait than the caller is told, or either for the default in place of the
    time to that date."""
    headers = {"retry-after": formatdate(WALL + 1800, usegmt=True)}
    if dated:
        # An answer's own Date is what its Retry-After counts from, not the clock.
        headers["date"] = formatdate(WALL, usegmt=True)
        wall.advance(600)
    fake.queue(f"/repos/{REPO}/issues", httpx.Response(429, headers=headers))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.issue_page(_inst(), REPO, since="")
    assert limited.value.retry_after_s == 1800
    [report] = [e for e in events if e[0] == "report"]
    assert report[1:] == (True, 1800.0)
    assert upstream_budgets.paused(KEY) == pytest.approx(1800)


async def test_a_wait_is_whole_seconds_for_the_caller_and_the_budget(
    fake: FakeGitHub, events: Events, wall: ManualClock
) -> None:
    """Fails when the wait is not rounded up: cut or rounded to the nearest second, a
    reset 119.25 s ahead is a wait of 119 s, which ends before the reset."""
    wall.advance(0.75)
    headers = {"x-ratelimit-reset": str(WALL + 120)}
    fake.queue(f"/repos/{REPO}/issues", httpx.Response(429, headers=headers))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.issue_page(_inst(), REPO, since="")
    assert limited.value.retry_after_s == 120
    [report] = [e for e in events if e[0] == "report"]
    assert report[1:] == (True, 120.0)


async def test_a_retry_after_date_that_has_passed_leaves_the_wait_to_the_reset(
    fake: FakeGitHub, wall: ManualClock
) -> None:
    """Fails when a Retry-After date behind the clock is read as a wait of 0 s, ahead of
    the reset time the same answer names."""
    headers = {
        "retry-after": formatdate(WALL - 60, usegmt=True),
        "x-ratelimit-reset": str(WALL + 120),
    }
    fake.queue("/graphql", httpx.Response(429, headers=headers))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.comments(_inst(), REPO, 1, max_bytes=100)
    assert limited.value.retry_after_s == 120


async def test_a_retry_after_names_the_wait(fake: FakeGitHub) -> None:
    fake.queue("/graphql", httpx.Response(403, headers={"retry-after": "30"}))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.comments(_inst(), REPO, 1, max_bytes=100)
    assert limited.value.retry_after_s == 30


def _answer(status: int, headers: dict[str, str]) -> httpx.Response:
    """An answer whose header values travel as UTF-8 bytes: `httpx.Response` takes a `str`
    value in ASCII only."""
    return httpx.Response(status, headers=[(k.encode(), v.encode()) for k, v in headers.items()])


# Digits `str.isdigit` passes outside ASCII: a superscript two, which `float` refuses, and
# an Arabic-Indic three, which it reads as 3.
OTHER_DIGITS = {"superscript": "\u00b2", "arabic-indic": "\u0663"}


@pytest.mark.parametrize("digit", OTHER_DIGITS.values(), ids=OTHER_DIGITS)
async def test_a_retry_after_in_digits_outside_ascii_leaves_the_wait_to_the_reset(
    fake: FakeGitHub, wall: ManualClock, digit: str
) -> None:
    assert digit.isdigit() and not digit.isascii()
    reset = str(WALL + 120)
    fake.queue("/graphql", _answer(429, {"retry-after": digit, "x-ratelimit-reset": reset}))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.comments(_inst(), REPO, 1, max_bytes=100)
    assert limited.value.retry_after_s == 120


@pytest.mark.parametrize("digit", OTHER_DIGITS.values(), ids=OTHER_DIGITS)
@pytest.mark.parametrize("header", ["retry-after", "x-ratelimit-reset"])
async def test_a_wait_in_digits_outside_ascii_reads_as_no_wait_named(
    fake: FakeGitHub, header: str, digit: str
) -> None:
    fake.queue("/graphql", _answer(429, {header: digit}))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.comments(_inst(), REPO, 1, max_bytes=100)
    assert limited.value.retry_after_s == github_issues.DEFAULT_RETRY_AFTER_S


# A wait of thousands of years, then counts of digits past what a float and an int hold.
LONG_WAITS = {"years": "99999999999", "400 digits": "9" * 400, "5000 digits": "9" * 5000}


@pytest.mark.parametrize("digits", LONG_WAITS.values(), ids=LONG_WAITS)
@pytest.mark.parametrize("header", ["retry-after", "x-ratelimit-reset"])
async def test_a_wait_past_the_longest_pause_is_the_longest_pause(
    fake: FakeGitHub, header: str, digits: str
) -> None:
    fake.queue("/graphql", httpx.Response(429, headers={header: digits}))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.comments(_inst(), REPO, 1, max_bytes=100)
    assert limited.value.retry_after_s == gcra.MAX_PAUSE_S


async def test_a_secondary_limit_named_in_its_message_alone_is_a_rate_limit(
    fake: FakeGitHub,
) -> None:
    said = {"message": "You have exceeded a secondary rate limit. Please wait a few minutes."}
    fake.queue(f"/repos/{REPO}/issues", httpx.Response(403, json=said))
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.issue_page(_inst(), REPO, since="")
    assert limited.value.retry_after_s == github_issues.DEFAULT_RETRY_AFTER_S
    # A 403 that names no limit is a refusal.
    refusal = {"message": "Resource not accessible by integration"}
    fake.queue(f"/repos/{REPO}/issues", httpx.Response(403, json=refusal))
    with pytest.raises(github_issues.VendorError) as refused:
        await github_issues.issue_page(_inst(), REPO, since="")
    assert not isinstance(refused.value, github_issues.RateLimited)
    assert refused.value.status == 403


async def test_a_budget_refusal_is_a_rate_limit_and_sends_nothing(
    fake: FakeGitHub, draw_scope: upstream_draw.DrawScope, upstream_budgets: FakeBudgets
) -> None:
    draw_scope.max_wait_s = 1.0
    upstream_budgets.rows[KEY] = replace(gcra.EMPTY, paused_until=upstream_budgets.now + 120)
    with pytest.raises(github_issues.RateLimited) as limited:
        await github_issues.issue_page(_inst(), REPO, since="")
    assert limited.value.retry_after_s == pytest.approx(120, abs=1)
    assert isinstance(limited.value.__cause__, upstream_draw.BudgetDenied)
    assert fake.requests == []


async def test_a_budget_store_that_does_not_answer_sends_nothing(
    fake: FakeGitHub, upstream_budgets: FakeBudgets
) -> None:
    upstream_budgets.down = True
    with pytest.raises(upstream_budget.Unavailable):
        await github_issues.issue_page(_inst(), REPO, since="")
    assert fake.requests == []
