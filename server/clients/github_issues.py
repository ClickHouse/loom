"""The issues and pull requests of a `github` knowledge source's repositories: an
installation's token and repositories, a repository's issue pages (its pull requests
among them), an issue's comments with the facts it states (its duplicate marks and the
pull requests that close it), an issue's field changes (its first and its latest timeline
events, with their count), a pull request's detail with the issues it closes and its
commits, whether a batch of issues still exists, one issue's own lookup, and the accounts
an organization's single sign-on ties to emails.

A source reads through a GitHub App installation. Its token is minted for the whole
installation, so the permissions it answers are every permission the installation holds:
one beyond read is refused, and so are one whose name has another shape and a missing
read of issues or metadata. Every request draws from the upstream budget of the scope its
caller's entry point opened before it is sent and reports its answer
(`server.clients.upstream_draw`). A rate limit is told apart from a refusal before
anything else, so an exhausted budget never reads as a repository the installation cannot
see. No redirect is followed, and a next link is used only on this host and on the path
it continues. A listing page that fails with a server error, an answer whose body is not
JSON or no answer may be asked again in smaller pages before the listing is stuck there
(`transient`, `server.clients.page_step`). Errors carry the status, never a response
body, and a permission refusal names a permission and its level only where each has its
checked shape.
"""

from __future__ import annotations

import asyncio
import functools
import json
import math
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Literal

import httpx

from server.clients import _vendor, github_feed, page_step, upstream_draw
from server.clients._http import get_client
from server.clients._vendor import (
    CredentialRefused,
    NotFound,
    Redirected,
    TooLarge,
    Unreachable,
    VendorError,
)
from server.clients.github import _headers, rate_limit_answer
from server.core import gcra, github_values
from server.core.capped_body import read_capped
from server.core.upstream_budget import Declared

API = github_feed.API
# The upstream a source of this kind reads, as an evidence pack's governance file names it.
ORIGIN = API
GRAPHQL = API + "/graphql"
PAGE_MAX_BYTES = 8 * 1024 * 1024  # not a setting: one page of 100 issues with their bodies
# not a setting: the sizes an issue or comment page is asked in, the API's ceiling first;
# each next one once a page passed PAGE_MAX_BYTES (`smaller_page`).
PAGE_SIZES = (100, 25, 5)
REPOSITORY_PAGE = 100  # not a setting: the API's page ceiling
MAX_COMMENT_PAGES = 50  # not a setting: past it the oldest comments are counted as cut
MAX_REPOSITORY_PAGES = 100  # not a setting: an installation's list past it reads incomplete
EXIST_BATCH = 100  # not a setting: the issues one existence query asks, the API's page ceiling
REQUEST_TIMEOUT_S = 15  # not a setting: per request, inside the turn's budget
DEFAULT_RETRY_AFTER_S = 60.0  # not a setting: a rate-limit answer that names no wait
REQUIRED = MappingProxyType({"issues": "read", "metadata": "read"})
# The paths a next link of an issue listing and of the installation's list may name.
_NEXT_PATH = re.compile(r"/(repos/[^/]+/[^/]+|repositories/\d+)/issues")
_REPOSITORIES_PATH = re.compile(r"/installation/repositories")
# Where GitHub sends an issue's lookup once the issue is another repository's, or its own
# repository was renamed: the repository by its id.
_MOVED_PATH = re.compile(r"/repositories/([1-9][0-9]*)/issues/[1-9][0-9]*")
_PERMISSION_WORD = re.compile(r"[a-z_]{1,64}")
# The shape of a level a refusal names: `write` and `admin` have it.
_LEVEL_WORD = re.compile(r"[a-z_]{1,16}")
# How a refusal names a permission whose key has any other shape: never echoed.
UNRECOGNISED_PERMISSION = "unrecognised_permission"
# How a refusal names, after its permission, a level of any other shape: never echoed.
UNRECOGNISED_LEVEL = "unrecognised_level"
# The answers a smaller page may get past: a server error or a gateway's.
_TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
# Every request this client sends, each the method class it draws its budget as.
METHOD_CLASSES = frozenset({"rest", "graphql", "token"})
# not a setting: the upstream's published 5,000 requests an hour per installation.
_DOCUMENTED: Mapping[str, Declared] = MappingProxyType(
    {"rest": Declared(5000 / 3600, burst=1), "graphql": Declared(5000 / 3600, burst=1)}
)
DUPLICATE_EVENTS = 20  # not a setting: an issue's latest duplicate marks and unmarks read
CLOSED_BY_MAX = 25  # not a setting: the pull requests read that close one issue
CLOSES_MAX = 50  # not a setting: the issues read that one pull request closes
COMMIT_PAGE = 100  # not a setting: the API's page ceiling
EVENT_PAGE = 100  # not a setting: the API's page ceiling
# Who wrote or did something: a login and, for a user or a bot, its numeric id.
_PERSON = "{ __typename login ... on User { databaseId } ... on Bot { databaseId } }"
_AUTHOR = f"author {_PERSON}"
_COMMENT_NODES = f"nodes {{ databaseId body url createdAt isMinimized {_AUTHOR} }}"
_REF = "number repository { nameWithOwner }"
# The fields of an issue or a pull request whose nodes name items of other repositories.
# GitHub answers such an item the installation may not read (a private repository it does
# not cover) null, with an error at its path, beside the rest of the answer
# (`_elsewhere`). An error at one of these fields itself, such as a permission the
# installation lacks, still fails the read.
_ELSEWHERE = frozenset(
    {"timelineItems", "closedByPullRequestsReferences", "closingIssuesReferences"}
)
_ELSEWHERE_ERRORS = frozenset({"FORBIDDEN", "NOT_FOUND"})
# An issue or a pull request a duplicate mark names, typed.
_ITEM_REF = f"__typename ... on Issue {{ {_REF} }} ... on PullRequest {{ {_REF} }}"
_DUPLICATE_EVENT = f"createdAt duplicate {{ {_ITEM_REF} }} canonical {{ {_ITEM_REF} }}"
# The fields of each timeline item type an issue's history read asks (`issue_events`).
_ACTOR = f"actor {_PERSON}"
_EVENT_FIELDS = {
    "ClosedEvent": "url stateReason",
    "ReopenedEvent": "",
    "AssignedEvent": "assignee { ... on Actor { login } }",
    "UnassignedEvent": "assignee { ... on Actor { login } }",
    "LabeledEvent": "label { name }",
    "UnlabeledEvent": "label { name }",
    "RenamedTitleEvent": "previousTitle currentTitle",
    "MilestonedEvent": "milestoneTitle",
    "DemilestonedEvent": "milestoneTitle",
}
_EVENT_NODES = (
    "nodes { __typename "
    + " ".join(f"... on {k} {{ id createdAt {_ACTOR} {v} }}" for k, v in _EVENT_FIELDS.items())
    + " }"
)
_EVENT_PAGE_INFO = "totalCount pageInfo { hasPreviousPage startCursor }"
# What an issue's first comment page asks of the issue beside its comments, each part
# only when its flag is set: its latest duplicate marks and unmarks, the first and the
# newest EVENT_PAGE of its timeline items of `$types` with their count (its field changes,
# `issue_events`), and the pull requests that close it, which only an installation that
# reads pull requests may ask, or the whole query fails. That list holds closed pull
# requests too, merged or not, so each states its state (`kinds.github.issue_facts` leaves
# out one closed unmerged).
_ISSUE_FACTS = f"""
      timelineItems(last: {DUPLICATE_EVENTS},
          itemTypes: [MARKED_AS_DUPLICATE_EVENT, UNMARKED_AS_DUPLICATE_EVENT])
          @include(if: $duplicates) {{
        nodes {{
          __typename
          ... on MarkedAsDuplicateEvent {{ {_DUPLICATE_EVENT} }}
          ... on UnmarkedAsDuplicateEvent {{ {_DUPLICATE_EVENT} }}
        }}
      }}
      eventsHead: timelineItems(first: 1, itemTypes: $types) @include(if: $events) {{
        {_EVENT_NODES}
      }}
      eventsTail: timelineItems(last: {EVENT_PAGE}, itemTypes: $types) @include(if: $events) {{
        {_EVENT_PAGE_INFO} {_EVENT_NODES}
      }}
      closedByPullRequestsReferences(first: {CLOSED_BY_MAX}, includeClosedPrs: true)
          @include(if: $pulls) {{
        nodes {{ state {_REF} }}
      }}"""
# The page of an issue's timeline items of `$types` before the cursor `$before`.
_EVENTS_QUERY = f"""
query IssueEvents($owner: String!, $name: String!, $number: Int!,
                  $types: [IssueTimelineItemsItemType!], $last: Int!, $before: String) {{
  repository(owner: $owner, name: $name) {{
    issue(number: $number) {{
      eventsTail: timelineItems(last: $last, before: $before, itemTypes: $types) {{
        {_EVENT_PAGE_INFO} {_EVENT_NODES}
      }}
    }}
  }}
}}
"""
# A page of an issue's or a pull request's comments, newest first, by the parent's field;
# an issue's with its facts when asked.
_COMMENTS_QUERIES: Mapping[str, str] = MappingProxyType(
    {
        parent: f"""
query($owner: String!, $name: String!, $number: Int!, $last: Int!, $before: String{flags}) {{
  repository(owner: $owner, name: $name) {{
    {parent}(number: $number) {{{facts}
      comments(last: $last, before: $before) {{
        totalCount
        pageInfo {{ hasPreviousPage startCursor }}
        {_COMMENT_NODES}
      }}
    }}
  }}
}}
"""
        for parent, flags, facts in (
            (
                "issue",
                ", $duplicates: Boolean = false, $pulls: Boolean = false"
                ", $events: Boolean = false, $types: [IssueTimelineItemsItemType!] = []",
                _ISSUE_FACTS,
            ),
            ("pullRequest", "", ""),
        )
    }
)
_REVIEWS = f"""reviews(last: $last) {{
        totalCount
        nodes {{ databaseId body url state submittedAt {_AUTHOR} }}
      }}"""
_COMMITS = f"""commits(last: {COMMIT_PAGE}, before: $before) {{
        totalCount
        pageInfo {{ hasPreviousPage startCursor }}
        nodes {{ commit {{ oid }} }}
      }}"""
# A pull request with its labels, the issues it closes, its latest reviews, its latest
# page of comments and its latest page of commits.
_PULL_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!, $last: Int!, $before: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      id number title body url state isDraft createdAt updatedAt mergedAt
      baseRefName headRefName headRefOid mergeCommit {{ oid }}
      {_AUTHOR}
      labels(first: 100) {{ nodes {{ name }} }}
      closingIssuesReferences(first: {CLOSES_MAX}) {{ nodes {{ {_REF} }} }}
      {_REVIEWS}
      comments(last: $last) {{
        totalCount
        pageInfo {{ hasPreviousPage startCursor }}
        {_COMMENT_NODES}
      }}
      {_COMMITS}
    }}
  }}
}}
"""
# An earlier page of a pull request's commits.
_COMMITS_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!, $before: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      {_COMMITS}
    }}
  }}
}}
"""
# A pull request's latest reviews alone.
_REVIEWS_QUERY = f"""
query($owner: String!, $name: String!, $number: Int!, $last: Int!) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      {_REVIEWS}
    }}
  }}
}}
"""


class RateLimited(_vendor.RateLimited):
    """A rate-limit answer, or a request the upstream budget refused: `retry_after_s` is
    how long until the next call may go out."""

    def __init__(self, message: str, *, retry_after_s: float) -> None:
        super().__init__(message, status=429)
        self.retry_after_s = retry_after_s


class NotJson(VendorError):
    """An answer of the status asked for whose body is not JSON, such as an error page a
    proxy or the host's front end serves under load: `status` is the answer's. A page
    step asks it again, as a server error (`transient`)."""


class PermissionRefused(CredentialRefused):
    """The installation holds a permission beyond read: `names`, each `<permission>:<level>`
    or UNRECOGNISED_PERMISSION, in lower-case letters, underscores and that one colon."""

    def __init__(self, names: tuple[str, ...]) -> None:
        super().__init__(f"github installation: beyond read: {', '.join(names)}")
        self.names = names


class MissingPermission(CredentialRefused):
    """The installation lacks a read the source needs: `names`, each `<permission>:read`."""

    def __init__(self, names: tuple[str, ...]) -> None:
        super().__init__(f"github installation: missing {', '.join(names)}")
        self.names = names


@dataclass(frozen=True, slots=True)
class Installation:
    token: str = field(repr=False)
    installation_id: int
    app_id: str
    permissions: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class InstalledRepo:
    repo_id: int
    full_name: str  # owner/name, lower-cased
    private: bool


@dataclass(frozen=True, slots=True)
class IssuePage:
    issues: list[dict[str, Any]]  # its issues, without its pull requests
    next_url: str  # '' on the last page
    # The latest `updated_at` the page listed, its pull requests' included; '' for none.
    newest: str = ""
    pulls: list[dict[str, Any]] = field(default_factory=list)  # its pull requests


@dataclass(frozen=True, slots=True)
class IssueLookup:
    """What one issue's own lookup answered: `present` (with its body), `gone` (deleted),
    `moved` (it is another repository's issue now) or `renamed` (its repository was)."""

    outcome: Literal["present", "gone", "moved", "renamed"]
    issue: Mapping[str, Any] | None = None  # the answer's body for `present`; None otherwise


def _retry_after(headers: httpx.Headers) -> float:
    """The wait a rate-limit answer names, rounded up to whole seconds, the form the
    budget is told it in (`_send`): its Retry-After (seconds, or an HTTP date still
    ahead as `gcra.parse_headers` reads it, against the answer's Date), else its reset
    time less now (1 s at least), else DEFAULT_RETRY_AFTER_S; never more than the longest
    pause (`gcra.MAX_PAUSE_S`). Seconds and a reset time count only as ASCII digits, which
    `float` reads at any length: `str.isdigit` alone passes digits that `float` refuses."""
    now = time.time()
    after = headers.get("retry-after", "")
    reset = headers.get("x-ratelimit-reset", "")
    if after.isascii() and after.isdigit():
        wait = float(after)
    elif dated := gcra.parse_headers(429, headers, now=now).retry_after_s:
        # A date that has passed reads as 0 there, and names no wait here.
        wait = dated
    elif reset.isascii() and reset.isdigit():
        wait = max(float(reset) - now, 1.0)
    else:
        wait = DEFAULT_RETRY_AFTER_S
    return float(math.ceil(min(wait, gcra.MAX_PAUSE_S)))


def _graphql_limited(status: int, body: bytes | None) -> bool:
    """A GraphQL answer whose errors hold a `RATE_LIMITED` one."""
    if status != 200 or not body:
        return False
    try:
        errors = json.loads(body).get("errors")
    except (ValueError, AttributeError):
        return False
    return isinstance(errors, list) and any(
        isinstance(e, dict) and e.get("type") == "RATE_LIMITED" for e in errors
    )


async def _send(
    method: str,
    url: str,
    token: str,
    method_class: str,
    what: str,
    *,
    params: Mapping[str, Any] | None = None,
    body: Mapping[str, Any] | None = None,
    ok: int = 200,
) -> tuple[Any, httpx.Headers]:
    """One request, drawn from the budget as `method_class`, and its JSON answer with the
    answer's headers."""
    documented = _DOCUMENTED.get(method_class)
    try:
        await upstream_draw.draw(method_class, documented=documented)
    except upstream_draw.BudgetDenied as e:
        raise RateLimited(f"{what}: rate_limited", retry_after_s=e.retry_after_s) from e
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT_S):
            async with get_client().stream(
                method,
                url,
                headers=_headers(token),
                params=dict(params) if params is not None else None,
                json=dict(body) if body is not None else None,
                follow_redirects=False,
            ) as resp:
                data = await read_capped(resp, PAGE_MAX_BYTES)
                status, headers = resp.status_code, resp.headers
    except (httpx.RequestError, TimeoutError) as e:
        raise Unreachable(f"{what}: {type(e).__name__}") from None
    limited = rate_limit_answer(status, headers, data or b"") or _graphql_limited(status, data)
    if limited:
        # The budget is told the caller's wait as the answer's Retry-After, whichever
        # header of the answer it came from.
        wait = _retry_after(headers)
        seen = httpx.Headers(headers)
        seen["retry-after"] = str(int(wait))
        await upstream_draw.observed(429, seen, method_class, documented=documented)
        raise RateLimited(f"{what}: rate_limited", retry_after_s=wait)
    await upstream_draw.observed(status, headers, method_class, documented=documented)
    if status == 401:
        raise CredentialRefused(f"{what}: http_401", status=401)
    if status == 404:
        raise NotFound(f"{what}: http_404", status=404)
    if 300 <= status < 400 and "location" in headers:
        location = str(httpx.URL(url).join(headers["location"]))
        raise Redirected(f"{what}: http_{status}", status=status, location=location)
    if status != ok:
        raise VendorError(f"{what}: http_{status}", status=status)
    if data is None:
        raise TooLarge(f"{what}: over {PAGE_MAX_BYTES} bytes")
    try:
        return json.loads(data), headers
    except ValueError:
        raise NotJson(f"{what}: body is not JSON", status=status) from None


def smaller_page(size: int) -> int:
    """The page size to ask after a page of `size` passed PAGE_MAX_BYTES; 0 after the
    smallest of PAGE_SIZES."""
    return next((n for n in PAGE_SIZES if n < size), 0)


def transient(e: BaseException) -> bool:
    """Whether a failed page may answer when asked again smaller: a server error (500, 502,
    503, 504), an answer whose body is not JSON (`NotJson`, an error page served under
    load) or no answer read at all (`Unreachable`: a transport error, a body cut short or
    the request's timeout). A refusal, a rate limit, a lookup's answer, a JSON answer of
    another shape and a page past PAGE_MAX_BYTES are not."""
    if isinstance(e, Unreachable | NotJson):
        return True
    return type(e) is VendorError and e.status in _TRANSIENT_STATUSES


def _inside(url: str, path: re.Pattern[str], what: str) -> str:
    """`url`, a next link; VendorError when it leaves this host or the path it continues."""
    parsed = httpx.URL(url)
    if (
        f"{parsed.scheme}://{parsed.host}" != API
        or parsed.port is not None
        or path.fullmatch(parsed.path) is None
    ):
        raise VendorError(f"{what}: next link outside the listing")
    return url


def _next_url(headers: httpx.Headers, path: re.Pattern[str], what: str) -> str:
    """The `Link` next URL of an answer, '' on the last page."""
    link = httpx.Response(200, headers={"link": headers.get("link", "")}).links.get("next")
    url = str((link or {}).get("url") or "")
    return _inside(url, path, what) if url else ""


# The digits of a page number or a page size: a longer run names neither.
_COUNT_DIGITS = 9


def _count(value: str | None) -> int:
    """A positive whole number of a query parameter; 0 for anything else, a run of more
    than `_COUNT_DIGITS` digits included: `int` refuses a long one."""
    if value and value.isascii() and value.isdigit() and len(value) <= _COUNT_DIGITS:
        return int(value)
    return 0


def _sized(url: str, size: int, path: re.Pattern[str], what: str) -> tuple[str, int]:
    """`url`, a next link inside the listing (`_inside`), asking `size` entries a page
    from where it starts, and how many entries of its answer come before that place. A
    link that pages by number starts after `(page - 1) * per_page` entries: it asks the
    page of `size` that holds the next one, whose entries before it are skipped. One that
    pages by cursor (no `page`) asks the same cursor. Only `per_page` and `page` change,
    and a link that pages by number whose `page` or `per_page` is no count (`_count`),
    one that names no size included, is asked as it is."""
    parsed = httpx.URL(_inside(url, path, what))
    params = parsed.params
    if "page" not in params:
        return str(parsed.copy_set_param("per_page", size)), 0
    page, per_page = _count(params.get("page")), _count(params.get("per_page"))
    if not page or not per_page or per_page == size:
        return url, 0
    start = (page - 1) * per_page
    resized = parsed.copy_merge_params({"per_page": size, "page": start // size + 1})
    return str(resized), start % size


async def installation(app: github_feed.Application) -> Installation:
    """A token for the whole installation, with the permissions it holds. PermissionRefused
    naming every permission beyond read (UNRECOGNISED_PERMISSION for a name of another
    shape, UNRECOGNISED_LEVEL for a level of another shape), MissingPermission naming each
    missing read of issues or metadata (both, when it states none), CredentialRefused when
    the key cannot sign or GitHub refuses it: a 401, a 404 (no such installation of the
    App, or the App was uninstalled) or a 403 that is no rate limit (a suspended
    installation)."""
    try:
        assertion = github_feed.app_assertion(app)
    except github_values.FeedInputError:
        raise CredentialRefused("github installation: the key cannot sign an assertion") from None
    try:
        data, _ = await _send(
            "POST",
            f"{API}/app/installations/{app.installation_id}/access_tokens",
            assertion,
            "token",
            "github installation",
            ok=201,
        )
    except VendorError as e:
        # `_send` tells a rate limit apart first: a 403 or a 404 left is the credential's.
        # Each refusal's text is written here, with nothing of the caught error's own.
        if e.status == 404:
            raise CredentialRefused("github installation: http_404", status=404) from None
        if e.status == 403:
            raise CredentialRefused("github installation: http_403", status=403) from None
        raise
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise VendorError("github installation: no token in the answer")
    stated = data.get("permissions")
    permissions = {str(k): str(v) for k, v in stated.items()} if isinstance(stated, dict) else {}
    beyond: set[str] = set()
    for k, v in permissions.items():
        if not _PERMISSION_WORD.fullmatch(k):
            # Refused whatever its level, since what it grants is unknown; never echoed.
            beyond.add(UNRECOGNISED_PERMISSION)
        elif v != "read":
            # The level is the answer's text: named only where it states a string in the
            # shape of one, since the text of any other value is a word it did not state.
            shaped = isinstance(stated[k], str) and _LEVEL_WORD.fullmatch(v)
            level = v if shaped else UNRECOGNISED_LEVEL
            beyond.add(f"{k}:{level}")
    if beyond:
        raise PermissionRefused(tuple(sorted(beyond)))
    missing = tuple(f"{k}:{v}" for k, v in REQUIRED.items() if permissions.get(k) != v)
    if missing:
        raise MissingPermission(missing)
    return Installation(token, app.installation_id, app.app_id, MappingProxyType(permissions))


def _installed(raw: Any) -> InstalledRepo | None:
    if not isinstance(raw, dict):
        return None
    repo_id, name, private = raw.get("id"), raw.get("full_name"), raw.get("private")
    if not isinstance(repo_id, int) or isinstance(repo_id, bool) or repo_id <= 0:
        return None
    if not isinstance(name, str) or not isinstance(private, bool):
        return None
    try:
        return InstalledRepo(repo_id, github_values.repository(name).lower(), private)
    except github_values.FeedInputError:
        return None


async def _repository_page(
    inst: Installation, url: str, size: int
) -> tuple[list[Any], int | None, str]:
    """One page of the installation's list, `size` repositories from where `url` starts:
    its entries, the total it states (None for none) and its next URL ('' on the last)."""
    what = "github repositories"
    url, skip = _sized(url, size, _REPOSITORIES_PATH, what)
    data, headers = await _send("GET", url, inst.token, "rest", what)
    if not isinstance(data, dict) or not isinstance(data.get("repositories"), list):
        raise VendorError(f"{what}: unexpected answer")
    total = data.get("total_count")
    entries = data["repositories"][skip:]
    return (
        entries,
        total if type(total) is int else None,
        _next_url(headers, _REPOSITORIES_PATH, what),
    )


async def installed_repositories(
    inst: Installation,
    wanted: Collection[str] | None = None,
    *,
    pages: int = MAX_REPOSITORY_PAGES,
    policy: page_step.StepPolicy = page_step.ONCE,
) -> tuple[list[InstalledRepo], bool]:
    """The repositories the installation can read, from at most `pages` of its pages, and
    whether that list is complete: every page answered. With `wanted` (lower-cased
    `owner/name`), it stops once it named each of them, or once more of its pages are left
    than names it has not reached, since a `repository` lookup of each of those costs fewer
    requests. A page that fails as `transient` says (a server error, a body that is not
    JSON or no answer) is asked again smaller as `policy` allows, and the pages after it
    keep that size. A rate limit and a refused token raise; any other failure, a page
    stuck included, ends the list incomplete."""
    found: list[InstalledRepo] = []
    missing = set(wanted) if wanted is not None else None
    url = f"{API}/installation/repositories?per_page={REPOSITORY_PAGE}"
    size, listed = REPOSITORY_PAGE, 0  # the page size asked, and the entries read so far
    for read in range(1, pages + 1):
        try:
            (entries, total, url), size = await page_step.fetch_stepping(
                functools.partial(_repository_page, inst, url),
                size=size,
                policy=policy,
                position=f"page {read}",
                transient=transient,
            )
        except (RateLimited, CredentialRefused):
            raise
        except (VendorError, page_step.PageStuck):
            return found, False
        page = [r for r in map(_installed, entries) if r is not None]
        found.extend(page)
        listed += len(entries)
        if not url:
            return found, True
        if missing is not None:
            missing.difference_update(r.full_name for r in page)
            left = math.ceil((total - listed) / size) if total is not None else 0
            if not missing or left > len(missing):
                return found, False
    return found, False


async def repository(inst: Installation, full_name: str) -> InstalledRepo:
    """One repository as the token sees it. NotFound when it cannot, Redirected when the
    repository moved."""
    path = github_values.repository(full_name)
    data, _ = await _send("GET", f"{API}/repos/{path}", inst.token, "rest", "github repository")
    found = _installed(data)
    if found is None:
        raise VendorError("github repository: unexpected answer")
    return found


async def issue_page(
    inst: Installation,
    full_name: str,
    *,
    since: str,
    url: str = "",
    newest_first: bool = False,
    per_page: int = PAGE_SIZES[0],
) -> IssuePage:
    """One page of the repository's issues, oldest change first (`newest_first`: the
    other way), `per_page` of them: from `since` (inclusive) when set, or from where
    `url`, a next URL this listing gave, starts (`_sized`). GitHub lists pull requests as
    issues: the page holds them apart."""
    what = "github issues"
    params: dict[str, Any] | None = None
    skip = 0
    if url:
        url, skip = _sized(url, per_page, _NEXT_PATH, what)
    else:
        url = f"{API}/repos/{github_values.repository(full_name)}/issues"
        direction = "desc" if newest_first else "asc"
        params = {"state": "all", "sort": "updated", "direction": direction, "per_page": per_page}
        if since:
            params["since"] = since
    data, headers = await _send("GET", url, inst.token, "rest", what, params=params)
    if not isinstance(data, list):
        raise VendorError(f"{what}: unexpected answer")
    entries = [e for e in data[skip:] if isinstance(e, dict)]
    listed = [
        e
        for e in entries
        if type(e.get("number")) is int and e["number"] > 0 and isinstance(e.get("updated_at"), str)
    ]
    newest = max((str(e.get("updated_at") or "") for e in entries), default="")
    return IssuePage(
        [e for e in listed if "pull_request" not in e],
        _next_url(headers, _NEXT_PATH, what),
        newest,
        [e for e in listed if "pull_request" in e],
    )


async def _comment_page(
    inst: Installation,
    owner: str,
    name: str,
    number: int,
    parent: Literal["issue", "pullRequest"],
    before: str | None,
    flags: Mapping[str, Any],
    size: int,
) -> dict[str, Any]:
    """`parent`'s node in one page of its comments: its `comments` object, the `size`
    before the cursor `before` or the last `size` for None, and the fields `flags` ask."""
    what = "github comments"
    variables = {
        "owner": owner,
        "name": name,
        "number": number,
        "last": size,
        "before": before,
        **flags,
    }
    data, _ = await _send(
        "POST",
        GRAPHQL,
        inst.token,
        "graphql",
        what,
        body={"query": _COMMENTS_QUERIES[parent], "variables": variables},
    )
    node = _graphql_field(data, what, parent)
    if not isinstance(node.get("comments"), dict):
        raise NotFound(f"{what}: not_found", status=404)
    return node


async def comments(
    inst: Installation,
    full_name: str,
    number: int,
    *,
    max_bytes: int,
    policy: page_step.StepPolicy = page_step.ONCE,
) -> tuple[list[dict[str, Any]], int]:
    """The issue's comments, oldest first, and how many it has (`issue_thread`)."""
    nodes, total, _ = await issue_thread(
        inst, full_name, number, max_bytes=max_bytes, policy=policy
    )
    return nodes, total


async def issue_thread(
    inst: Installation,
    full_name: str,
    number: int,
    *,
    max_bytes: int,
    policy: page_step.StepPolicy = page_step.ONCE,
    duplicates: bool = False,
    pulls: bool = False,
    event_types: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    """The issue's comments, oldest first, how many it has, and the facts of the issue its
    first page asked: with `duplicates` its latest duplicate marks and unmarks
    (`timelineItems`), with `event_types`, timeline item types, the first and the newest
    of those items with their count (`eventsHead`, `eventsTail`, which `issue_events`
    reads on from), with `pulls` the pull requests that close it
    (`closedByPullRequestsReferences`), which only an installation that reads pull
    requests may ask. The comments are read newest first, a page at a time, until the
    bodies read reach `max_bytes` or after MAX_COMMENT_PAGES pages, so the ones left out
    are the oldest; a page past PAGE_MAX_BYTES is asked again smaller, and TooLarge only
    past the smallest. A page that fails as `transient` says (a server error, a body that
    is not JSON or no answer) is asked again smaller, from the same cursor, as `policy`
    allows, and page_step.PageStuck once it still fails. The page after it is asked at
    the size before the failure again, and a page that answered only smaller is not
    counted against MAX_COMMENT_PAGES, so a failure never leaves out a comment a read
    without it reads."""
    flags: dict[str, Any] = {
        k: True for k, on in (("duplicates", duplicates), ("pulls", pulls)) if on
    }
    if event_types:
        flags |= {"events": True, "types": list(event_types)}
    pages, total, facts = await _comment_pages(
        inst,
        full_name,
        number,
        "issue",
        before=None,
        read_bytes=0,
        max_bytes=max_bytes,
        policy=policy,
        pages_left=MAX_COMMENT_PAGES,
        flags=flags,
    )
    ordered = [n for page in reversed(pages) for n in page]
    return ordered, max(total, len(ordered)), facts


async def issue_events(
    inst: Installation,
    full_name: str,
    number: int,
    facts: Mapping[str, Any],
    *,
    types: Sequence[str],
    keep: int,
) -> tuple[list[dict[str, Any]], int]:
    """The issue's timeline items of `types`, oldest first: its first and its latest
    `keep`, never the pages between, and how many it has. `facts` is what its first
    comment page answered asked with `event_types` (`issue_thread`): the first item and
    the newest EVENT_PAGE with the count; each later query asks the EVENT_PAGE before the
    earliest read, until `keep` are read or the first item meets them, so an issue with
    up to EVENT_PAGE + 1 items costs the comment page's query alone, and `keep` items
    ceil(keep / EVENT_PAGE) queries, the comment page's among them."""
    what = "github issue events"
    found = facts.get("eventsTail")
    if not isinstance(found, dict):
        raise VendorError(f"{what}: unexpected answer")
    head = _nodes(facts.get("eventsHead") or {})
    total = found["totalCount"] if isinstance(found.get("totalCount"), int) else 0
    tail = _nodes(found)
    before = _earlier(found)
    owner, name = github_values.repository(full_name).split("/")
    variables = {"owner": owner, "name": name, "number": number, "types": list(types)}
    # Once the first item and those read make up the count, no item lies between them.
    while before is not None and len(tail) < keep and len(head) + len(tail) < total:
        asked = {**variables, "last": min(EVENT_PAGE, keep - len(tail)), "before": before}
        data, _ = await _send(
            "POST",
            GRAPHQL,
            inst.token,
            "graphql",
            what,
            body={"query": _EVENTS_QUERY, "variables": asked},
        )
        found = _graphql_field(data, what, "issue").get("eventsTail")
        if not isinstance(found, dict):
            raise VendorError(f"{what}: unexpected answer")
        tail = _nodes(found) + tail
        before = _earlier(found)
    read = {n.get("id") for n in tail}
    nodes = [n for n in head if n.get("id") not in read] + tail
    return nodes, max(total, len(nodes))


async def _comment_pages(
    inst: Installation,
    full_name: str,
    number: int,
    parent: Literal["issue", "pullRequest"],
    *,
    before: str | None,
    read_bytes: int,
    max_bytes: int,
    policy: page_step.StepPolicy,
    pages_left: int,
    size: int = PAGE_SIZES[0],
    flags: Mapping[str, Any] | None = None,
) -> tuple[list[list[dict[str, Any]]], int, dict[str, Any]]:
    """The pages of `parent`'s comments before the cursor `before`, newest page first, how
    many it has, and the parent's other fields the first page asked under `flags`, read
    as `comments` reads them, `pages_left` of them at most; `read_bytes` is the bytes
    already read of it, and `size` the first page's size."""
    owner, name = github_values.repository(full_name).split("/")
    pages: list[list[dict[str, Any]]] = []
    facts: dict[str, Any] = {}
    total = 0
    whole = 0  # the pages that answered without a smaller try
    while whole < pages_left:
        asked = {} if pages else flags or {}
        try:
            node, answered = await page_step.fetch_stepping(
                functools.partial(_comment_page, inst, owner, name, number, parent, before, asked),
                size=size,
                policy=policy,
                position=f"comment page {len(pages) + 1}",
                transient=transient,
            )
        except TooLarge:
            if not (size := smaller_page(size)):
                raise
            continue
        if answered == size:
            whole += 1
        found = node["comments"]
        if not pages:
            facts = {k: v for k, v in node.items() if k != "comments"}
        nodes = _nodes(found)
        total = found["totalCount"] if isinstance(found.get("totalCount"), int) else len(nodes)
        pages.append(nodes)
        read_bytes += _body_bytes(nodes)
        before = _earlier(found)
        if read_bytes >= max_bytes or before is None:
            break
    return pages, total, facts


def _nodes(connection: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [n for n in connection.get("nodes") or () if isinstance(n, dict)]


def _body_bytes(nodes: Sequence[Mapping[str, Any]]) -> int:
    return sum(len(str(n.get("body") or "").encode()) for n in nodes)


def _earlier(connection: Mapping[str, Any]) -> str | None:
    """The cursor of a connection's earlier page; None when it has none."""
    info = connection.get("pageInfo")
    if not isinstance(info, dict) or not info.get("hasPreviousPage"):
        return None
    cursor = info.get("startCursor")
    return cursor if isinstance(cursor, str) and cursor else None


def _elsewhere(error: Any, key: str) -> bool:
    """A `FORBIDDEN` or `NOT_FOUND` error GitHub answers beside the rest of the item `key`
    at a node, or under one, of its fields that name other repositories' items
    (`_ELSEWHERE`): that value is null and left out, and the item's other fields stand."""
    if not isinstance(error, dict) or error.get("type") not in _ELSEWHERE_ERRORS:
        return False
    path = error.get("path")
    return (
        isinstance(path, list)
        and len(path) > 4
        and path[:2] == ["repository", key]
        and path[2] in _ELSEWHERE
        and path[3] == "nodes"
    )


def _graphql_field(data: Any, what: str, key: str) -> dict[str, Any]:
    """The repository's field `key` in a query's answer (`_answered_field`); VendorError
    for a null repository, which the installation no longer reads (or GitHub no longer
    holds): no answer about the field. An error under a field that names other
    repositories' items (`_elsewhere`) fails nothing: its value is null."""
    answered = data.get("data") if isinstance(data, dict) else None
    if isinstance(answered, dict) and "repository" in answered and answered["repository"] is None:
        raise VendorError(f"{what}: repository_unreadable")
    return _answered_field(data, what, ("repository", key), lambda e: _elsewhere(e, key))


def _answered_field(
    data: Any, what: str, path: tuple[str, str], ignored: Callable[[Any], bool]
) -> dict[str, Any]:
    """The field at `path`, (root, field), of a GraphQL query's answer: NotFound for a
    `NOT_FOUND` error or a null root or field, VendorError for any other error and for an
    answer of another shape. An error `ignored` holds for, at a value GitHub answers null
    beside the rest of the answer, fails nothing."""
    if not isinstance(data, dict):
        raise VendorError(f"{what}: unexpected answer")
    errors = data.get("errors")
    if isinstance(errors, list):
        errors = [e for e in errors if not ignored(e)]
    if isinstance(errors, list) and errors:
        if any(isinstance(e, dict) and e.get("type") == "NOT_FOUND" for e in errors):
            raise NotFound(f"{what}: not_found", status=404)
        raise VendorError(f"{what}: graphql_error")
    root, key = path
    try:
        found = data["data"][root][key]
    except (KeyError, TypeError):
        raise NotFound(f"{what}: not_found", status=404) from None
    if not isinstance(found, dict):
        raise NotFound(f"{what}: not_found", status=404)
    return found


async def _pull_page(
    query: str, inst: Installation, owner: str, name: str, number: int, size: int
) -> Any:
    """The answer of the pull request's `query`, its latest `size` reviews and comments."""
    variables = {"owner": owner, "name": name, "number": number, "last": size}
    data, _ = await _send(
        "POST",
        GRAPHQL,
        inst.token,
        "graphql",
        "github pull request",
        body={"query": query, "variables": variables},
    )
    return data


def _reviews_cut(pull: Mapping[str, Any]) -> bool:
    """Whether the pull request's answer holds fewer reviews than it has."""
    reviews = pull.get("reviews")
    if not isinstance(reviews, dict):
        return False
    total = reviews.get("totalCount")
    return isinstance(total, int) and total > len(_nodes(reviews))


async def pull_detail(
    inst: Installation,
    full_name: str,
    number: int,
    *,
    max_bytes: int,
    policy: page_step.StepPolicy = page_step.ONCE,
    commits_max: int = 0,
) -> dict[str, Any]:
    """The pull request's GraphQL node: its facts, labels, the issues it closes and latest
    reviews, its comments read as an issue's are (`comments`), every one read in
    `comments.nodes`, oldest first, with the reviews' bodies counted towards `max_bytes`,
    and its commits, the latest page and earlier ones while fewer than `commits_max` are
    read (`pull_commits`), every one read in `commits.nodes`, oldest first. NotFound for
    a number that is no pull request of the repository, VendorError for an answer with no
    number and for a repository GitHub answers null; a query past PAGE_MAX_BYTES is asked
    again for fewer reviews and comments, its older comment pages at that size, and
    TooLarge only past the smallest. The query and each older comment page that fail as
    `transient` says are asked again smaller as `policy` allows, as an issue's comment
    pages are, and page_step.PageStuck once they still fail. Reviews have no older
    page, so a query that answered only smaller and left some out has them asked again by
    themselves (`_more_reviews`)."""
    what = "github pull request"
    owner, name = github_values.repository(full_name).split("/")
    size = PAGE_SIZES[0]
    while True:
        try:
            data, answered = await page_step.fetch_stepping(
                functools.partial(_pull_page, _PULL_QUERY, inst, owner, name, number),
                size=size,
                policy=policy,
                position="pull request",
                transient=transient,
            )
            break
        except TooLarge:
            if not (size := smaller_page(size)):
                raise
    pull = _graphql_field(data, what, "pullRequest")
    if type(pull.get("number")) is not int:
        raise VendorError(f"{what}: unexpected answer")
    if answered < size and _reviews_cut(pull):
        reviews = await _more_reviews(
            inst, owner, name, number, size=size, answered=answered, policy=policy
        )
        if reviews is not None:
            pull["reviews"] = reviews
    pull = await pull_commits(inst, full_name, number, pull, commits_max=commits_max)
    found = pull.get("comments")
    if not isinstance(found, dict):
        return pull
    first = _nodes(found)
    reviews = pull.get("reviews")
    read_bytes = _body_bytes(first) + _body_bytes(
        _nodes(reviews) if isinstance(reviews, dict) else []
    )
    before = _earlier(found)
    pages: list[list[dict[str, Any]]] = []
    if before is not None and read_bytes < max_bytes:
        pages, _, _ = await _comment_pages(
            inst,
            full_name,
            number,
            "pullRequest",
            before=before,
            read_bytes=read_bytes,
            max_bytes=max_bytes,
            policy=policy,
            # A query that answered only smaller is not counted against the page bound.
            pages_left=MAX_COMMENT_PAGES - 1 if answered == size else MAX_COMMENT_PAGES,
            size=size,  # a larger page passed the byte bound
        )
    ordered = [n for page in reversed(pages) for n in page] + first
    return pull | {"comments": found | {"nodes": ordered}}


async def _more_reviews(
    inst: Installation,
    owner: str,
    name: str,
    number: int,
    *,
    size: int,
    answered: int,
    policy: page_step.StepPolicy,
) -> Any:
    """The pull request's latest reviews asked by themselves at `size`, the size its
    detail query asked before it answered only `answered` of them. A failure is asked
    again at that size and never smaller (`policy` floored there), so a copy never holds
    fewer reviews because a request failed; page_step.PageStuck once it still fails. An
    answer past PAGE_MAX_BYTES is asked again smaller while that still reads more than
    `answered`, as the detail query is; None after that, so the detail's own stand."""
    while size > answered:
        try:
            again, _ = await page_step.fetch_stepping(
                functools.partial(_pull_page, _REVIEWS_QUERY, inst, owner, name, number),
                size=size,
                policy=replace(policy, floor=size),
                position="pull request reviews",
                transient=transient,
            )
        except TooLarge:
            size = smaller_page(size)
            continue
        return _graphql_field(again, "github pull request", "pullRequest").get("reviews")
    return None


async def pull_commits(
    inst: Installation, full_name: str, number: int, pull: dict[str, Any], *, commits_max: int
) -> dict[str, Any]:
    """`pull`, the pull request's node a detail read (`pull_detail`), with the earlier
    pages of its commits read, newest first, while fewer than `commits_max` are read and
    an earlier page is left: every commit read in `commits.nodes`, oldest first. At most
    as many earlier pages as `commits_max` commits fill are asked, and none past a page
    with no commit, so an answer that keeps naming an earlier page ends."""
    found = pull.get("commits")
    if not isinstance(found, dict):
        return pull
    owner, name = github_values.repository(full_name).split("/")
    pages = [_nodes(found)]
    before = _earlier(found)
    pages_left = math.ceil(commits_max / COMMIT_PAGE)
    while before is not None and pages_left and sum(map(len, pages)) < commits_max:
        pages_left -= 1
        variables = {"owner": owner, "name": name, "number": number, "before": before}
        data, _ = await _send(
            "POST",
            GRAPHQL,
            inst.token,
            "graphql",
            "github pull request commits",
            body={"query": _COMMITS_QUERY, "variables": variables},
        )
        page = _graphql_field(data, "github pull request commits", "pullRequest").get("commits")
        if not isinstance(page, dict) or not (nodes := _nodes(page)):
            break
        pages.append(nodes)
        before = _earlier(page)
    if len(pages) == 1:
        return pull
    return pull | {"commits": found | {"nodes": [n for page in reversed(pages) for n in page]}}


@functools.cache
def _exist_query(n: int) -> str:
    """The existence query of `n` issues: an alias `i<k>` per issue, its number the typed
    variable `$n<k>`, so no value is ever written into the query's text."""
    numbers = "".join(f", $n{k}: Int!" for k in range(n))
    aliases = " ".join(f"i{k}: issue(number: $n{k}) {{ number }}" for k in range(n))
    return (
        f"query($owner: String!, $name: String!{numbers}) "
        f"{{ repository(owner: $owner, name: $name) {{ {aliases} }} }}"
    )


async def exist(inst: Installation, full_name: str, numbers: Sequence[int]) -> dict[int, bool]:
    """Whether each issue of `numbers` (one to EXIST_BATCH) still exists in the repository,
    in one query: False for one GitHub answers null or `NOT_FOUND` for. Any other error, a
    repository it does not resolve and an answer of another shape raise VendorError, so a
    batch reads whole or not at all."""
    what = "github issues exist"
    owner, name = github_values.repository(full_name).split("/")
    variables = {"owner": owner, "name": name, **{f"n{k}": n for k, n in enumerate(numbers)}}
    data, _ = await _send(
        "POST",
        GRAPHQL,
        inst.token,
        "graphql",
        what,
        body={"query": _exist_query(len(numbers)), "variables": variables},
    )
    errors = data.get("errors") if isinstance(data, dict) else None
    if errors is not None and (
        not isinstance(errors, list)
        or not all(isinstance(e, dict) and e.get("type") == "NOT_FOUND" for e in errors)
    ):
        raise VendorError(f"{what}: graphql_error")
    found = data.get("data") if isinstance(data, dict) else None
    repo = found.get("repository") if isinstance(found, dict) else None
    if not isinstance(repo, dict):
        # Not every issue's answer: a repository gone or out of reach decides none.
        raise VendorError(f"{what}: unexpected answer")
    return {n: isinstance(repo.get(f"i{k}"), dict) for k, n in enumerate(numbers)}


# not a setting: the identities one email's filter reads; a NameID names one identity
SSO_MATCHES = 5
_SSO_NODES = "nodes { samlIdentity { nameId emails { value } } user { login databaseId } }"


@functools.cache
def _sso_query(n: int) -> str:
    """The single sign-on query of `n` emails: an alias `e<k>` per email, which filters
    the organization's SAML identities by NameID as the typed variable `$e<k>`, so no
    value is ever written into the query's text."""
    emails = "".join(f", $e{k}: String!" for k in range(n))
    aliases = " ".join(
        f"e{k}: externalIdentities(userName: $e{k}, first: {SSO_MATCHES}) {{ {_SSO_NODES} }}"
        for k in range(n)
    )
    return (
        f"query($owner: String!{emails}) {{ repositoryOwner(login: $owner) {{ "
        f"... on Organization {{ samlIdentityProvider {{ {aliases} }} }} }} }}"
    )


def _names_email(identity: Any, email: str) -> bool:
    """Whether a SAML identity names `email` (lower-cased) as its NameID or one of its
    emails, compared case-insensitively."""
    if not isinstance(identity, dict):
        return False
    listed = identity.get("emails")
    named = [identity.get("nameId")]
    named += (
        [e.get("value") for e in listed if isinstance(e, dict)] if isinstance(listed, list) else []
    )
    return any(isinstance(n, str) and n.strip().lower() == email for n in named)


async def sso_members(
    inst: Installation, owner: str, emails: Sequence[str]
) -> list[tuple[int, str]]:
    """(GitHub's user id, login) of each account whose SAML identity at the organization
    `owner` names one of `emails` (lower-cased), each once, in one query. An owner that is
    a person, or an organization without SAML single sign-on, ties no account to an email:
    none. MissingPermission when the installation does not read the organization's
    members, which GitHub requires; any GraphQL error, and an answer of another shape,
    raise VendorError, so the lookup reads whole or not at all."""
    if inst.permissions.get("members") != "read":
        raise MissingPermission(("members:read",))
    what = "github sso identities"
    variables = {"owner": owner, **{f"e{k}": e for k, e in enumerate(emails)}}
    data, _ = await _send(
        "POST",
        GRAPHQL,
        inst.token,
        "graphql",
        what,
        body={"query": _sso_query(len(emails)), "variables": variables},
    )
    if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("data"), dict):
        raise VendorError(f"{what}: graphql_error")
    org = data["data"].get("repositoryOwner")
    provider = org.get("samlIdentityProvider") if isinstance(org, dict) else None
    if not isinstance(provider, dict):
        return []
    found: dict[int, str] = {}
    for k, email in enumerate(emails):
        connection = provider.get(f"e{k}")
        for node in _nodes(connection) if isinstance(connection, dict) else ():
            user = node.get("user")
            if not _names_email(node.get("samlIdentity"), email) or not isinstance(user, dict):
                continue
            user_id, login = user.get("databaseId"), user.get("login")
            if type(user_id) is int and user_id > 0 and isinstance(login, str) and login:
                found.setdefault(user_id, login)
    return sorted(found.items())


BOARD_LIST_PAGE = 100  # not a setting: the API's page ceiling
BOARD_ITEM_PAGE = 100  # not a setting: as BOARD_LIST_PAGE
BOARD_FIELDS = 50  # not a setting: the fields a board's answer names, its declared ones first
ITEM_VALUES = 30  # not a setting: the field values one board item's answer holds
BOARD_TITLE_CHARS = 256  # not a setting: a board's title as an answer keeps it
_FIELD_ID = "field { ... on ProjectV2FieldCommon { id } }"
# An owner's boards, a page at a time; the login is a typed variable.
_BOARD_LIST_QUERY = f"""
query($owner: String!, $after: String) {{
  repositoryOwner(login: $owner) {{
    ... on ProjectV2Owner {{
      projectsV2(first: {BOARD_LIST_PAGE}, after: $after) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ number title closed }}
      }}
    }}
  }}
}}
"""
# A page of one board's items with its title and fields; login and number are variables.
_BOARD_PAGE_QUERY = f"""
query($owner: String!, $number: Int!, $after: String) {{
  repositoryOwner(login: $owner) {{
    ... on ProjectV2Owner {{
      projectV2(number: $number) {{
        title
        fields(first: {BOARD_FIELDS}) {{
          nodes {{ ... on ProjectV2FieldCommon {{ id name dataType }} }}
        }}
        items(first: {BOARD_ITEM_PAGE}, after: $after) {{
          totalCount
          pageInfo {{ hasNextPage endCursor }}
          nodes {{
            type isArchived
            content {{
              ... on Issue {{ {_REF} }}
              ... on PullRequest {{ {_REF} }}
            }}
            fieldValues(first: {ITEM_VALUES}) {{
              nodes {{
                ... on ProjectV2ItemFieldSingleSelectValue {{ name {_FIELD_ID} }}
                ... on ProjectV2ItemFieldNumberValue {{ number {_FIELD_ID} }}
                ... on ProjectV2ItemFieldDateValue {{ date {_FIELD_ID} }}
                ... on ProjectV2ItemFieldIterationValue {{ title {_FIELD_ID} }}
              }}
            }}
          }}
        }}
      }}
    }}
  }}
}}
"""
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# A board item's type as GitHub answers it, as `BoardItem.kind` reads it; any other type
# (a redacted item) is `hidden`.
_ITEM_KINDS: Mapping[str, Literal["issue", "change", "draft"]] = MappingProxyType(
    {"ISSUE": "issue", "PULL_REQUEST": "change", "DRAFT_ISSUE": "draft"}
)
# The key of each field value type's own value in an answer.
_VALUE_KEYS = MappingProxyType(
    {"SINGLE_SELECT": "name", "NUMBER": "number", "DATE": "date", "ITERATION": "title"}
)


@dataclass(frozen=True, slots=True)
class BoardRef:
    number: int
    title: str
    closed: bool


@dataclass(frozen=True, slots=True)
class BoardListPage:
    boards: list[BoardRef]
    next_cursor: str  # '' on the last page


@dataclass(frozen=True, slots=True)
class BoardItem:
    """One board item: an issue, a change request, a draft, or one whose content the
    installation may not see (`hidden`: no repository or number is answered for it)."""

    kind: Literal["issue", "change", "draft", "hidden"]
    full_name: str  # `owner/name` lower-cased; '' for a draft or a hidden item
    number: int
    archived: bool
    # each value of a single select, number, date or iteration field by field id: (its
    # type, its text as a link carries it, `board_value`)
    values: Mapping[str, tuple[str, str]]


@dataclass(frozen=True, slots=True)
class BoardPage:
    title: str
    fields: dict[str, tuple[str, str]]  # field id -> (name, data type), in board order
    items: list[BoardItem]
    next_cursor: str  # '' on the last page
    total: int


def board_value(data_type: str, raw: Any) -> str:
    """A field value's text as a link carries it: a single select's option name and an
    iteration's title cut to BOARD_TITLE_CHARS with no space around them, as the link
    writer stores a keyword, a number as Python writes a float with no trailing `.0`, a
    date as `YYYY-MM-DD`; '' for a value of another type or shape."""
    if data_type in ("SINGLE_SELECT", "ITERATION"):
        return raw.strip()[:BOARD_TITLE_CHARS].rstrip() if isinstance(raw, str) else ""
    if data_type == "NUMBER":
        if isinstance(raw, bool) or not isinstance(raw, int | float) or not math.isfinite(raw):
            return ""
        return repr(float(raw)).removesuffix(".0")
    if data_type == "DATE" and isinstance(raw, str) and _DATE.fullmatch(raw[:10]):
        return raw[:10]
    return ""


def _hidden_content(error: Any) -> bool:
    """A `FORBIDDEN` or `NOT_FOUND` error GitHub answers beside a board page at one item's
    content, or under it, which the installation may not read (an item of a private
    repository it does not cover): that content is null, and the item reads `hidden`."""
    if not isinstance(error, dict) or error.get("type") not in _ELSEWHERE_ERRORS:
        return False
    path = error.get("path")
    return (
        isinstance(path, list)
        and len(path) > 5
        and path[:4] == ["repositoryOwner", "projectV2", "items", "nodes"]
        and path[5] == "content"
    )


def _owner_field(data: Any, what: str, key: str) -> dict[str, Any]:
    """The owner's field `key` in a board query's answer (`_answered_field`): NotFound for
    an owner GitHub answers null, as it answers one the installation may not see. An error
    at a board item's content (`_hidden_content`) fails nothing: that item is hidden."""
    return _answered_field(data, what, ("repositoryOwner", key), _hidden_content)


def _next_cursor(connection: Mapping[str, Any]) -> str:
    """The cursor of a connection's next page; '' on its last."""
    info = connection.get("pageInfo")
    if not isinstance(info, dict) or not info.get("hasNextPage"):
        return ""
    cursor = info.get("endCursor")
    return cursor if isinstance(cursor, str) else ""


async def board_list(inst: Installation, owner: str, *, after: str = "") -> BoardListPage:
    """A page of `owner`'s boards, open and closed, from the cursor `after`: each one's
    number, title (cut to BOARD_TITLE_CHARS) and whether it is closed. NotFound when the
    owner is absent or not visible to the installation; RateLimited and VendorError as a
    query's answer is classified (`_owner_field`)."""
    what = "github boards"
    variables = {"owner": owner, "after": after or None}
    data, _ = await _send(
        "POST",
        GRAPHQL,
        inst.token,
        "graphql",
        what,
        body={"query": _BOARD_LIST_QUERY, "variables": variables},
    )
    listed = _owner_field(data, what, "projectsV2")
    boards = [
        BoardRef(
            n["number"], str(n.get("title") or "")[:BOARD_TITLE_CHARS], n.get("closed") is True
        )
        for n in _nodes(listed)
        if type(n.get("number")) is int and n["number"] > 0
    ]
    return BoardListPage(boards, _next_cursor(listed))


def _board_item(node: Mapping[str, Any], fields: Mapping[str, tuple[str, str]]) -> BoardItem:
    """One item node of a board page as `BoardItem`: a redacted one, or one with no
    content or no repository and number answered, is `hidden`."""
    archived = node.get("isArchived") is True
    kind = _ITEM_KINDS.get(str(node.get("type") or ""))
    if kind == "draft":
        return BoardItem("draft", "", 0, archived, {})
    if kind is None or (found := _content_ref(node.get("content"))) is None:
        return BoardItem("hidden", "", 0, archived, {})
    values: dict[str, tuple[str, str]] = {}
    for value in _nodes(node.get("fieldValues") or {}):
        on = value.get("field")
        fid = on.get("id") if isinstance(on, dict) else None
        data_type = fields.get(fid, ("", ""))[1] if isinstance(fid, str) else ""
        key = _VALUE_KEYS.get(data_type)
        if key is not None and (text := board_value(data_type, value.get(key))):
            values[str(fid)] = (data_type, text)
    return BoardItem(kind, found[0], found[1], archived, values)


def _content_ref(content: Any) -> tuple[str, int] | None:
    """(`owner/name` lower-cased, number) of an issue's or a change request's content
    node, `{number, repository {nameWithOwner}}`; None without both."""
    if not isinstance(content, dict):
        return None
    repo, number = content.get("repository"), content.get("number")
    name = repo.get("nameWithOwner") if isinstance(repo, dict) else None
    if not isinstance(name, str) or type(number) is not int or number < 1:
        return None
    try:
        return github_values.repository(name).lower(), number
    except github_values.FeedInputError:
        return None


async def board_page(inst: Installation, owner: str, number: int, *, after: str = "") -> BoardPage:
    """A page of the board `owner/number`'s items from the cursor `after`, with its title,
    its fields (id -> (name, data type), in board order) and its item count. NotFound when
    the owner or the board is absent or not visible to the installation; RateLimited and
    VendorError as a query's answer is classified (`_owner_field`)."""
    what = "github board"
    variables = {"owner": owner, "number": number, "after": after or None}
    data, _ = await _send(
        "POST",
        GRAPHQL,
        inst.token,
        "graphql",
        what,
        body={"query": _BOARD_PAGE_QUERY, "variables": variables},
    )
    board = _owner_field(data, what, "projectV2")
    fields = {
        f["id"]: (str(f.get("name") or ""), str(f.get("dataType") or ""))
        for f in _nodes(board.get("fields") or {})
        if isinstance(f.get("id"), str) and f["id"]
    }
    items = board.get("items")
    if not isinstance(items, dict):
        raise VendorError(f"{what}: unexpected answer")
    total = items.get("totalCount")
    return BoardPage(
        title=str(board.get("title") or "")[:BOARD_TITLE_CHARS],
        fields=fields,
        items=[_board_item(n, fields) for n in _nodes(items)],
        next_cursor=_next_cursor(items),
        total=total if type(total) is int else 0,
    )


def _moved_to(location: str) -> int | None:
    """The id of the repository an issue's lookup was sent on to, on this host; None for
    any other address."""
    parsed = httpx.URL(location)
    found = _MOVED_PATH.fullmatch(parsed.path)
    if f"{parsed.scheme}://{parsed.host}" != API or parsed.port is not None or found is None:
        return None
    return int(found[1])


async def lookup(inst: Installation, full_name: str, number: int, *, repo_id: int) -> IssueLookup:
    """The issue's own lookup, its redirect never followed: `present` with the body for a
    200, `gone` for a 404 or 410, `moved` for a redirect to another repository's issue than
    `repo_id`'s (a transfer) and `renamed` for one to the same repository's (a rename,
    told apart by GitHub's id, never by the name). Any other answer raises as `_send`
    classifies it: RateLimited, CredentialRefused, Redirected (to any other address),
    VendorError with its status, or Unreachable."""
    what = "github issue"
    url = f"{API}/repos/{github_values.repository(full_name)}/issues/{number}"
    try:
        data, _ = await _send("GET", url, inst.token, "rest", what)
    except NotFound:
        return IssueLookup("gone")
    except Redirected as e:
        moved_to = _moved_to(e.location)
        if moved_to is None:
            raise
        return IssueLookup("renamed" if moved_to == repo_id else "moved")
    except VendorError as e:
        if e.status == 410:
            return IssueLookup("gone")
        raise
    if not isinstance(data, dict):
        raise VendorError(f"{what}: unexpected answer")
    return IssueLookup("present", data)


__all__ = [
    "API",
    "BOARD_FIELDS",
    "BOARD_ITEM_PAGE",
    "BOARD_LIST_PAGE",
    "BOARD_TITLE_CHARS",
    "CLOSED_BY_MAX",
    "CLOSES_MAX",
    "COMMIT_PAGE",
    "DEFAULT_RETRY_AFTER_S",
    "DUPLICATE_EVENTS",
    "EVENT_PAGE",
    "EXIST_BATCH",
    "GRAPHQL",
    "ITEM_VALUES",
    "MAX_COMMENT_PAGES",
    "METHOD_CLASSES",
    "ORIGIN",
    "PAGE_MAX_BYTES",
    "PAGE_SIZES",
    "REPOSITORY_PAGE",
    "REQUIRED",
    "SSO_MATCHES",
    "UNRECOGNISED_LEVEL",
    "UNRECOGNISED_PERMISSION",
    "BoardItem",
    "BoardListPage",
    "BoardPage",
    "BoardRef",
    "CredentialRefused",
    "Installation",
    "InstalledRepo",
    "IssueLookup",
    "IssuePage",
    "MissingPermission",
    "NotFound",
    "NotJson",
    "PermissionRefused",
    "RateLimited",
    "Redirected",
    "TooLarge",
    "Unreachable",
    "VendorError",
    "board_list",
    "board_page",
    "board_value",
    "comments",
    "exist",
    "installation",
    "installed_repositories",
    "issue_events",
    "issue_page",
    "issue_thread",
    "lookup",
    "pull_commits",
    "pull_detail",
    "repository",
    "smaller_page",
    "sso_members",
    "transient",
]
