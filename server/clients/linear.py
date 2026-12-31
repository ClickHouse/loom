"""Minimal client for a project tracker's documents, teams, issues and comments, projects,
project updates, customer requests and the accounts that hold an email, read over its
GraphQL API with an API key or an app's client credentials. Every request draws from the
upstream budget of the scope its entry point opened (`server.clients.upstream_draw`) and
reports its answer; a refused draw is `RateLimited`. The operator's tracker feed, which
holds no source credential and paces its own pages, sends through `graphql_undrawn`.

An API key goes in the `Authorization` header as it is (the tracker's API keys take no
`Bearer` prefix). A credential that is a JSON object holds an app's `client_id` and
`client_secret` (`client_credentials`): a request sends `Bearer` and a token minted for
them with the `read` scope alone (`app_token`), which this process keeps in memory until
a day before it expires, keyed by the org of the request's scope and a digest of the
credentials, and never stores. The host is a constant here, and every id travels as a
GraphQL variable, never inside the query text.

Errors carry the HTTP status and the error's type, never the response body, which
can name documents or the tracker's own hosts. The API reports most failures as
GraphQL errors, often with HTTP 200 or 400, so each error's `extensions.code` and
`extensions.type` are read as well as the status: a rate limit raises `RateLimited`
(a 429, or any error typed `ratelimited`), a refused key `CredentialRefused`, the
tracker's own not-found error `NotFound` (an answer that merely lacks the object is
a `LinearError`, never evidence of absence), an answer over the caller's size bound
`TooLarge`, and any other failure `LinearError`. An answer with any GraphQL error
raises, so a listing is never taken from a partial answer. Nothing here retries: the
sync worker's next pass is the retry. The errors are this client's own, not those of
`server.clients._vendor`: they carry the GraphQL error's type, which says more than
the status.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from server.clients import _vendor, upstream_draw
from server.clients._checked_access import CheckedAccess, Credential
from server.clients._http import get_client
from server.core.capped_body import read_capped
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.settings import settings

_GRAPHQL_URL = "https://api.linear.app/graphql"
# The upstream a source of this kind reads, as an evidence pack's governance file names it.
ORIGIN = _GRAPHQL_URL
# Nodes per page (documents, projects by short id, or the feed's issues and comments): the
# API's own default page size.
PAGE_SIZE = 50  # not a setting: the API's page size, the same on every deployment
# Seconds between listing pages, so a long list stays under the API's hourly
# request limit per key.
PAGE_PACE_S = 0.5  # not a setting: the API's limit, the same on every deployment
pause = asyncio.sleep  # the pause between pages; a test replaces it here alone
# Nodes per page of an id listing, which carries ids and times alone.
ID_PAGE_SIZE = 250  # not a setting: the API's page-size ceiling
# Comments of one issue read at most: past them the issue is not written, never in part.
MAX_ISSUE_COMMENTS = 2000  # not a setting: far above any issue's discussion
# The history nodes of one issue read from its newest: twice the ceiling of the events an
# issue's document keeps, 40 pages after the first. Past it the oldest page is read
# instead of the rest.
HISTORY_NODES_MAX = 10_000  # not a setting: as above
# A bound on one listing page's answer (50 nodes of ids, titles, stamps and links).
_PAGE_MAX_BYTES = 4 * 1024 * 1024  # not a setting: far above any real page
# The tracker's ids are UUIDs.
_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_KEY_RE = re.compile(r"[\x21-\x7e]{8,512}")
# An app's client id or secret, and a minted token: printable ASCII with no space, as a
# header carries it.
_CLIENT_RE = re.compile(r"[\x21-\x7e]{1,256}")
_TOKEN_RE = re.compile(r"[\x21-\x7e]{1,8192}")
# The token endpoint, which the connected-account flow (`connected_oauth`) shares.
TOKEN_URL = "https://api.linear.app/oauth/token"
_TOKEN_SCOPE = "read"  # not a setting: a source only reads, so no token may hold more
# A minted token is minted again this long before it expires, or at half the life of a
# token that lives under twice this.
_RENEW_LEAD_S = 86_400  # not a setting: a day's margin, the same on every deployment
# How long a token is kept whose answer states no lifetime: it is minted again hourly.
_UNSTATED_TTL_S = 3_600  # not a setting: short, so a token is rarely kept past an unstated end
# A token is kept this long at least, so a short-lived one is not minted at every request.
_MIN_TTL_S = 60  # not a setting: a floor, the same on every deployment

_PROJECT_DOCUMENTS = """
query ProjectDocuments($id: String!, $first: Int!, $after: String) {
  project(id: $id) {
    id
    documents(first: $first, after: $after) {
      nodes { id title updatedAt url createdAt creator { displayName } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# Projects by the short id their links carry, a page of them at a time.
_PROJECTS_BY_SLUG = """
query ProjectsBySlug($slugs: [String!]!, $first: Int!) {
  projects(filter: { slugId: { in: $slugs } }, first: $first) {
    nodes { id slugId }
  }
}
"""

_DOCUMENT = """
query Document($id: String!) {
  document(id: $id) { id content updatedAt url }
}
"""

_SEARCH_DOCUMENTS = """
query SearchDocuments($term: String!, $first: Int!, $projects: [ID!]!) {
  searchDocuments(term: $term, first: $first, includeArchived: false,
                  includeComments: false, filter: {project: {id: {in: $projects}}}) {
    nodes { id title url trashed archivedAt project { id } }
  }
}
"""

_DOCUMENT_STATE = """
query DocumentState($id: String!) {
  document(id: $id) { id trashed archivedAt project { id } updatedAt url }
}
"""

# A document's state, with its project's id and first 50 teams, archived ones too as a turn
# lists teams: the teams through which a team or workspace source reaches the document.
_DOCUMENT_REACH = """
query DocumentReach($id: String!) {
  document(id: $id) {
    id trashed archivedAt updatedAt url
    project {
      id
      teams(first: 50, includeArchived: true) {
        nodes { id visibility }
        pageInfo { hasNextPage }
      }
    }
  }
}
"""

_PROJECT_TEAMS = """
query ProjectTeams($id: String!, $first: Int!, $after: String) {
  project(id: $id) {
    teams(first: $first, after: $after) {
      nodes { id }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

_TEAM_MEMBERS = """
query TeamMembers($id: String!, $first: Int!, $after: String) {
  team(id: $id) {
    members(first: $first, after: $after, includeDisabled: true) {
      nodes { id email active }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# The accounts, disabled ones too, that `filter` names by email.
_USERS_BY_EMAIL = """
query UsersByEmail($filter: UserFilter!, $first: Int!) {
  users(first: $first, includeDisabled: true, filter: $filter) {
    nodes { id email displayName }
    pageInfo { hasNextPage }
  }
}
"""
USERS_MATCHED = 100  # not a setting: the accounts one lookup by email reads

# Teams, the `filter` naming their ids (none: every team the key sees), archived ones too.
_TEAMS = """
query Teams($filter: TeamFilter, $first: Int!, $after: String) {
  teams(first: $first, after: $after, includeArchived: true, filter: $filter) {
    nodes { id key name visibility archivedAt }
    pageInfo { hasNextPage endCursor }
  }
}
"""

# Teams by key, archived ones too, as `_TEAMS` reads them by id.
_TEAMS_BY_KEY = """
query TeamsByKey($keys: [String!]!, $first: Int!) {
  teams(first: $first, includeArchived: true, filter: { key: { in: $keys } }) {
    nodes { id key name visibility }
  }
}
"""

_ISSUE_FIELDS = """
      id identifier title description priorityLabel url createdAt updatedAt archivedAt trashed
      team { id key name visibility } state { name type } project { id name }
      creator { id displayName app } botActor { name } assignee { displayName }
      labels(first: 20) { nodes { name } }
"""

# Issues newest change first, the `filter` naming their teams, the time after which they
# changed, or their ids.
_ISSUE_STREAM = (
    """
query IssueStream($filter: IssueFilter!, $first: Int!, $after: String) {
  issues(first: $first, after: $after, includeArchived: true, orderBy: updatedAt,
         filter: $filter) {
    nodes {"""
    + _ISSUE_FIELDS
    + """    }
    pageInfo { hasNextPage endCursor }
  }
}
"""
)

_COMMENT_STREAM = """
query CommentStream($filter: CommentFilter!, $first: Int!, $after: String) {
  comments(first: $first, after: $after, includeArchived: true, orderBy: updatedAt,
           filter: $filter) {
    nodes { id updatedAt issue { id team { id } } }
    pageInfo { hasNextPage endCursor }
  }
}
"""

# The comments `filter` names by id, each with its issue's, archived ones left out: how
# many comments each issue holds, for the reconcile that finds a comment deleted upstream.
_COMMENT_IDS = """
query CommentIds($filter: CommentFilter!, $first: Int!, $after: String) {
  comments(first: $first, after: $after, includeArchived: false, filter: $filter) {
    nodes { id issue { id } }
    pageInfo { hasNextPage endCursor }
  }
}
"""

# What a history node changed: each pair is null on both sides for a field it left as is.
_HISTORY_NODES = """
      nodes {
        id createdAt actor { id displayName app } botActor { name }
        fromState { name } toState { name } fromAssignee { displayName } toAssignee { displayName }
        fromPriority toPriority fromTitle toTitle fromProject { name } toProject { name }
        fromCycle { number name } toCycle { number name }
        addedLabels { name } removedLabels { name }
      }
      pageInfo { hasNextPage endCursor }
"""

# A page of an issue's comments; the first page, with `$history`, also its history's
# newest page of as many nodes, so an issue whose comments and changes fit one page costs
# one query (`issue_history` reads on from it).
_ISSUE_COMMENTS = (
    """
query IssueComments($id: String!, $first: Int!, $after: String, $history: Boolean = false) {
  issue(id: $id) {
    comments(first: $first, after: $after, includeArchived: true) {
      nodes {
        id body url createdAt updatedAt archivedAt user { id displayName app } botActor { name }
      }
      pageInfo { hasNextPage endCursor }
    }
    history(first: $first, orderBy: createdAt) @include(if: $history) {"""
    + _HISTORY_NODES
    + """    }
  }
}
"""
)

# An issue's history, newest first, as the tracker lists every connection.
_ISSUE_HISTORY = (
    """
query IssueHistory($id: String!, $first: Int!, $after: String) {
  issue(id: $id) {
    history(first: $first, after: $after, orderBy: createdAt) {"""
    + _HISTORY_NODES
    + """    }
  }
}
"""
)

# The oldest page of an issue's history: its last nodes, newest first.
_ISSUE_HISTORY_OLDEST = (
    """
query IssueHistoryOldest($id: String!, $last: Int!) {
  issue(id: $id) {
    history(last: $last, orderBy: createdAt) {"""
    + _HISTORY_NODES
    + """    }
  }
}
"""
)

_ISSUE_IDS = """
query IssueIds($team: ID!, $first: Int!, $after: String) {
  issues(first: $first, after: $after, includeArchived: true,
         filter: { team: { id: { eq: $team } } }) {
    nodes { id updatedAt trashed archivedAt }
    pageInfo { hasNextPage endCursor }
  }
}
"""

# Issues newest change first, as `_ISSUE_STREAM` reads them, with their team alone: whether
# an issue moved into a private team.
_ISSUE_TEAMS = """
query IssueTeams($filter: IssueFilter!, $first: Int!, $after: String) {
  issues(first: $first, after: $after, includeArchived: true, orderBy: updatedAt,
         filter: $filter) {
    nodes { id updatedAt team { id visibility } }
    pageInfo { hasNextPage endCursor }
  }
}
"""

# An issue's state, with its newest comment's change time alone: newest change first, as
# the streams read them.
_ISSUE_STATE = """
query IssueState($id: String!) {
  issue(id: $id) {
    id trashed archivedAt updatedAt url team { id visibility }
    comments(first: 1, orderBy: updatedAt, includeArchived: true) { nodes { updatedAt } }
  }
}
"""

# Each data set besides issues: its connection, the fields its stream reads, and those
# that say whether a node is archived or in the trash, which its id listing reads too (a
# project update and a customer request have no trash).
_SET_FIELDS = {
    "projects": (
        "projects",
        "ProjectFilter",
        "id name description content url createdAt updatedAt "
        "status { name } lead { displayName } targetDate "
        "projectMilestones(first: 20) { nodes { name } }",
        "archivedAt trashed",
    ),
    "project_updates": (
        "projectUpdates",
        "ProjectUpdateFilter",
        "id body health url createdAt updatedAt project { id name } user { displayName app }",
        "archivedAt",
    ),
    "documents": (
        "documents",
        "DocumentFilter",
        "id title updatedAt createdAt url creator { displayName } project { id name }",
        "archivedAt trashed",
    ),
    "customer_requests": (
        "customerNeeds",
        "CustomerNeedFilter",
        "id body url createdAt updatedAt customer { name } "
        "issue { identifier team { id } } project { name }",
        "archivedAt",
    ),
}


def _set_queries(data_set: str) -> tuple[str, str]:
    """A data set's stream and id listing queries, the scope in `filter`."""
    root, filter_type, fields, states = _SET_FIELDS[data_set]

    def query(name: str, order: str, read: str) -> str:
        return (
            f"query {name}($filter: {filter_type}!, $first: Int!, $after: String) {{\n"
            f"  {root}(first: $first, after: $after, includeArchived: true{order}, "
            f"filter: $filter) {{\n    nodes {{ {read} {states} }}\n"
            "    pageInfo { hasNextPage endCursor }\n  }\n}\n"
        )

    return query("SetStream", ", orderBy: updatedAt", fields), query("SetIds", "", "id updatedAt")


_SET_QUERIES = {data_set: _set_queries(data_set) for data_set in _SET_FIELDS}


class LinearError(RuntimeError):
    """`reason` is a short label for what failed (`http_500`, `not_found`,
    `graphql_internal_error`); `status` is the HTTP status the tracker answered, 0
    when it gave none (a network error, a bound passed here); `kind` is the first
    `extensions.type` or `extensions.code` among the errors, lower-cased with `_` as
    a space, '' when there was none."""

    def __init__(self, what: str, reason: str, *, status: int = 0, kind: str = "") -> None:
        super().__init__(f"{what}: {reason}")
        self.reason = reason
        self.status = status
        self.kind = kind

    @property
    def refused(self) -> bool:
        """The tracker refused this request, as opposed to failing to answer: by
        the GraphQL error's type when it gave one (it answers most errors with a
        400, its internal errors too), else by a 4xx status."""
        return self.kind in _REFUSED_KINDS if self.kind else 400 <= self.status < 500

    @property
    def failure_dependency(self) -> str | None:
        """`upstream` when the tracker did not answer (`unreachable`, or a 5xx it did not
        type as a refusal), so a background pass holds rather than charge the item; None
        for an answer about the request, or one that could not be used (no project, a
        malformed page)."""
        unanswered = self.reason == "unreachable" or self.status >= 500
        return "upstream" if unanswered and not self.refused else None


class RateLimited(LinearError):
    pass


class CredentialRefused(LinearError):
    failure_dependency = None  # a refused key, sent or not: never an outage


class NotFound(LinearError):
    pass


class TooLarge(LinearError):
    failure_dependency = None  # the item's own size, with or without a status


# GraphQL error types that say the request itself was refused.
_REFUSED_KINDS = {"forbidden", "invalid input", "feature not accessible", "user error"}


@dataclass(frozen=True, slots=True)
class AppClient:
    """An app's client credentials, which mint its token."""

    client_id: str
    secret: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AppToken:
    """A token minted for an app's client credentials, held in this process alone; `key`
    is its entry in the cache of minted tokens."""

    value: str = field(repr=False)
    key: str


# Minted tokens by org and a digest of the app's credentials, each kept until a day
# before it expires (`_ttl`).
_app_tokens: TtlCache[str, AppToken] = TtlCache(
    _UNSTATED_TTL_S, name="linear.app_tokens", maxsize=10_000
)
# The mint running for each cache key, which concurrent requests join.
_mints: SingleFlight[str, AppToken] = SingleFlight()


def valid_id(value: str) -> bool:
    """Whether `value` is an id the tracker hands out (a lower-case UUID)."""
    return bool(_ID_RE.fullmatch(value))


def valid_key(api_key: Credential) -> bool:
    """Whether `api_key` can be an API key: printable ASCII with no space, so it
    travels in a header unchanged."""
    if isinstance(api_key, CheckedAccess):
        return api_key.kind == "linear"
    return bool(_KEY_RE.fullmatch(api_key))


def client_credentials(credential: str) -> AppClient | None:
    """The app client credentials `credential` holds: a JSON object of exactly
    `client_id` and `client_secret`, each 1 to 256 printable ASCII characters with no space
    and the id with no colon, which Basic authentication splits at. None for anything
    else, which is then an API key."""
    try:
        raw = json.loads(credential)
    except (ValueError, RecursionError):
        return None
    if not isinstance(raw, dict) or raw.keys() != {"client_id", "client_secret"}:
        return None
    client_id, secret = raw["client_id"], raw["client_secret"]
    if not (isinstance(client_id, str) and isinstance(secret, str)):
        return None
    if not (_CLIENT_RE.fullmatch(client_id) and _CLIENT_RE.fullmatch(secret)) or ":" in client_id:
        return None
    return AppClient(client_id, secret)


async def app_token(org: str, app: AppClient) -> AppToken:
    """`app`'s read-only token for `org`: the one this process holds, else one minted now,
    joining a mint under way for them. The key holds the org, so two orgs that hold one
    app never share its token, and a digest of the credentials, so a rotated secret mints
    anew."""
    digest = hashlib.sha256(f"{app.client_id}\0{app.secret}".encode()).hexdigest()
    key = f"{org}:{digest}"
    if (token := _app_tokens.get(key)) is not None:
        return token
    return await _mints.run(key, lambda: _mint(key, app))


async def _mint(key: str, app: AppClient) -> AppToken:
    """A token for `app` with the client-credentials grant, kept for `_ttl` of its stated
    life. The granted scope is checked at every mint, since an app's scopes can widen
    after its source was added: anything but `read` alone is refused. The token endpoint
    draws nothing from the upstream budget, and no redirect is followed."""
    what = "app token"
    started = time.monotonic()
    try:
        answer = await _vendor.exchange_token(
            get_client(),
            TOKEN_URL,
            what,
            data={"grant_type": "client_credentials", "scope": _TOKEN_SCOPE},
            auth=httpx.BasicAuth(app.client_id, app.secret),
            follow_redirects=False,
        )
    except _vendor.CredentialRefused as e:
        raise CredentialRefused(what, "token_refused", status=e.status) from e
    except _vendor.RateLimited as e:
        raise RateLimited(what, "rate_limited", status=e.status, kind="ratelimited") from e
    except _vendor.Unreachable as e:
        raise LinearError(what, "unreachable") from e
    except _vendor.VendorError as e:
        raise LinearError(
            what, f"http_{e.status}" if e.status else "no_token", status=e.status
        ) from e
    if _vendor.granted_scopes(answer.get("scope")) != frozenset({_TOKEN_SCOPE}):
        raise CredentialRefused(what, "not_read_only")
    if not _TOKEN_RE.fullmatch(answer["access_token"]):
        raise LinearError(what, "not_a_token")
    token = AppToken(answer["access_token"], key)
    lifetime = answer.get("expires_in")
    stated = isinstance(lifetime, int) and not isinstance(lifetime, bool) and lifetime > 0
    _app_tokens.put(key, token, ttl_s=_ttl(lifetime if stated else None), started=started)
    return token


def _ttl(expires_in: int | None) -> int:
    """Seconds to keep a minted token: an hour when the answer states no lifetime; else
    the lifetime less a day, or less half of it when it is under two days, and never
    under a minute."""
    if expires_in is None:
        return _UNSTATED_TTL_S
    return max(_MIN_TTL_S, expires_in - min(_RENEW_LEAD_S, expires_in // 2))


def _error_kinds(errors: list[Any]) -> list[str]:
    """Each GraphQL error's `extensions.type` and `extensions.code`, lower-cased with
    `_` read as a space (`RATELIMITED`, `AUTHENTICATION_ERROR`), in order."""
    kinds = []
    for error in errors:
        ext = error.get("extensions") if isinstance(error, dict) else None
        ext = ext if isinstance(ext, dict) else {}
        for key in ("type", "code"):
            if value := ext.get(key):
                kinds.append(str(value).lower().replace("_", " "))
    return kinds


def _not_found(errors: list[Any]) -> bool:
    """The tracker answers an id the key cannot see with `Entity not found`."""
    return any(
        isinstance(e, dict) and str(e.get("message") or "").lower().startswith("entity not found")
        for e in errors
    )


def _errors(body: Any) -> list[Any]:
    errors = body.get("errors") if isinstance(body, dict) else None
    return errors if isinstance(errors, list) else []


def _raise_for(status: int, body: Any, what: str) -> None:
    errors = _errors(body)
    kinds = _error_kinds(errors)
    kind = kinds[0] if kinds else ""
    if status == 429 or "ratelimited" in kinds:
        raise RateLimited(what, "rate_limited", status=status, kind="ratelimited")
    if status == 401 or "authentication error" in kinds:
        raise CredentialRefused(what, "credential_refused", status=status, kind=kind)
    if _not_found(errors):
        raise NotFound(what, "not_found", status=status, kind=kind)
    if kind:
        # The error's own type says more than the status, which is often a 400.
        raise LinearError(what, f"graphql_{kind.replace(' ', '_')}", status=status, kind=kind)
    if status >= 400:
        raise LinearError(what, f"http_{status}", status=status)
    if errors:
        raise LinearError(what, "graphql_error", status=status)


async def graphql(
    api_key: Credential,
    query: str,
    variables: dict[str, Any],
    what: str,
    *,
    max_bytes: int,
    strict: bool = False,
) -> dict[str, Any]:
    """The `data` of one GraphQL request, drawn from the scope's upstream budget, its
    answer read up to `max_bytes`; an answer that is no success is an error. `strict`
    follows no redirect, as a checked credential does."""
    try:
        await upstream_draw.draw()
    except upstream_draw.BudgetDenied as e:
        raise RateLimited(what, "rate_limited", status=429, kind="ratelimited") from e
    return await _send_graphql(
        api_key, query, variables, what, max_bytes=max_bytes, strict=strict, drawn=True
    )


async def graphql_undrawn(
    api_key: Credential,
    query: str,
    variables: dict[str, Any],
    what: str,
    *,
    max_bytes: int,
    strict: bool = False,
) -> dict[str, Any]:
    """`graphql` with no draw and no report, for a caller that holds no source credential
    and paces itself: the operator's tracker feed alone."""
    return await _send_graphql(
        api_key, query, variables, what, max_bytes=max_bytes, strict=strict, drawn=False
    )


async def _authorization(credential: str, what: str, *, drawn: bool) -> tuple[str, AppToken | None]:
    """The `Authorization` header a stored credential sends, and the minted token it holds:
    an API key as it is; for app client credentials `Bearer` and their token for the org
    of the scope the request draws in. A JSON object is never sent as a key, and a request
    that draws nothing (the operator's feed) mints nothing."""
    key = credential.strip()  # a pasted key often ends in a newline
    if not key.startswith("{"):
        if not valid_key(key):
            raise CredentialRefused(what, "not_an_api_key")
        return key, None
    if (app := client_credentials(key)) is None:
        raise CredentialRefused(what, "not_client_credentials")
    if not drawn:
        raise CredentialRefused(what, "app_credentials_need_a_source")
    scope = upstream_draw.current()
    assert scope is not None  # `graphql` drew in it
    token = await app_token(scope.org, app)
    return f"Bearer {token.value}", token


async def _send_graphql(
    api_key: Credential,
    query: str,
    variables: dict[str, Any],
    what: str,
    *,
    max_bytes: int,
    strict: bool,
    drawn: bool,
) -> dict[str, Any]:
    checked: CheckedAccess | None = None
    minted: AppToken | None = None
    if isinstance(api_key, CheckedAccess):
        if not valid_key(api_key):
            raise CredentialRefused(what, "not_an_api_key")
        checked, authorization = api_key, ""  # read from the checkout inside its deadline
    else:
        authorization, minted = await _authorization(api_key, what, drawn=drawn)
    strict = strict or checked is not None
    try:
        async with asyncio.timeout_at(checked.deadline if checked is not None else None):
            if checked is not None:
                authorization = await checked.authorization(_GRAPHQL_URL)
            async with get_client().stream(
                "POST",
                _GRAPHQL_URL,
                headers={"Authorization": authorization, "Content-Type": "application/json"},
                json={"query": query, "variables": variables},
                follow_redirects=False if strict else httpx.USE_CLIENT_DEFAULT,
            ) as resp:
                raw = await read_capped(resp, max_bytes)
            if checked is not None:
                await checked.check()
    except httpx.RequestError as e:
        raise LinearError(what, "unreachable") from e
    try:
        body = json.loads(raw) if raw is not None else None
    except ValueError:
        body = None
    if drawn:
        # The API answers a rate limit as a GraphQL error, often with a 200 or a 400:
        # the budget learns it as a 429.
        limited = resp.status_code == 429 or "ratelimited" in _error_kinds(_errors(body))
        await upstream_draw.observed(429 if limited else resp.status_code, resp.headers)
    if raw is None:
        raise TooLarge(what, "too_large")
    if resp.status_code < 400 and not resp.is_success:
        # A redirect is not the tracker's answer: its body names no error class.
        raise LinearError(what, f"http_{resp.status_code}", status=resp.status_code)
    try:
        _raise_for(resp.status_code, body, what)
    except CredentialRefused:
        # A refused token (revoked, or its app's secret rotated) is dropped, so the next
        # request mints another; a rotated secret refuses that mint in turn.
        if minted is not None and _app_tokens.get(minted.key) is minted:
            _app_tokens.pop(minted.key)
        raise
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise LinearError(what, "no_data", status=resp.status_code)
    return data


async def documents_page(
    api_key: Credential, project_id: str, *, after: str = ""
) -> tuple[list[dict[str, Any]], str]:
    """One page of a project's documents (id, title, updatedAt, url) and the cursor
    of the next page, '' after the last. NotFound when the tracker says the key
    cannot see the project."""
    what = f"project {project_id}"
    variables: dict[str, Any] = {"id": project_id, "first": PAGE_SIZE}
    if after:
        variables["after"] = after
    data = await graphql(api_key, _PROJECT_DOCUMENTS, variables, what, max_bytes=_PAGE_MAX_BYTES)
    project = data.get("project")
    if not isinstance(project, dict):
        # Not the tracker's not-found error: no evidence the project is gone.
        raise LinearError(what, "no_project")
    return _connection(project, "documents", what, after)


async def _acl_nodes(
    api_key: Credential,
    query: str,
    root: str,
    field: str,
    ident: str,
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Read a complete bounded ACL connection; no partial page grants a reader."""
    cursor = ""
    seen: set[str] = set()
    found: list[dict[str, Any]] = []
    while True:
        data = await graphql(
            api_key,
            query,
            {"id": ident, "first": PAGE_SIZE, "after": cursor or None},
            "permissions",
            max_bytes=_PAGE_MAX_BYTES,
        )
        parent = data.get(root)
        connection = parent.get(field) if isinstance(parent, dict) else None
        nodes = connection.get("nodes") if isinstance(connection, dict) else None
        info = connection.get("pageInfo") if isinstance(connection, dict) else None
        if (
            not isinstance(nodes, list)
            or any(
                not isinstance(node, dict) or not valid_id(str(node.get("id"))) for node in nodes
            )
            or not isinstance(info, dict)
            or not isinstance(info.get("hasNextPage"), bool)
        ):
            raise LinearError("permissions", "invalid_connection")
        if len(found) + len(nodes) > limit or len(seen) >= limit:
            raise TooLarge("permissions", "too_many_entries")
        found.extend(nodes)
        if not info["hasNextPage"]:
            return found
        next_cursor = info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen:
            raise LinearError("permissions", "invalid_cursor")
        seen.add(next_cursor)
        cursor = next_cursor
        await pause(PAGE_PACE_S)


def _active_emails(members: list[dict[str, Any]]) -> set[str]:
    """The emails of the explicitly active `members` with one, stripped and lower-cased."""
    emails = (m.get("email") for m in members if m.get("active") is True)
    return {e.strip().lower() for e in emails if isinstance(e, str) and e.strip()}


async def project_member_emails(api_key: Credential, project_id: str) -> tuple[str, ...]:
    """Only explicitly active members of the project's visible teams may match an ACL."""
    maximum = settings.knowledge_source_acl_max_entries
    teams = await _acl_nodes(api_key, _PROJECT_TEAMS, "project", "teams", project_id, limit=maximum)
    remaining = maximum - len(teams)
    emails: set[str] = set()
    for team in teams:
        members = await _acl_nodes(
            api_key, _TEAM_MEMBERS, "team", "members", team["id"], limit=remaining
        )
        remaining -= len(members)
        emails |= _active_emails(members)
    return tuple(sorted(emails))


async def team_member_emails(api_key: Credential, team_id: str) -> tuple[str, ...]:
    """The emails of a team's explicitly active members, sorted, every page read: a read
    cut short raises, and so does one past `knowledge_source_acl_max_entries` members
    (TooLarge), so no partial list grants a reader."""
    members = await _acl_nodes(
        api_key,
        _TEAM_MEMBERS,
        "team",
        "members",
        _checked(team_id),
        limit=settings.knowledge_source_acl_max_entries,
    )
    return tuple(sorted(_active_emails(members)))


async def organization_id(api_key: Credential) -> str:
    """The credential's organization, for binding incoming notifications."""
    data = await graphql(
        api_key, "query { organization { id } }", {}, "push identity", max_bytes=4096
    )
    org = data.get("organization")
    value = org.get("id") if isinstance(org, dict) else None
    if not isinstance(value, str) or not value:
        raise LinearError("push identity", "no_organization")
    return value


async def users_by_email(api_key: Credential, emails: Sequence[str]) -> list[tuple[str, str]]:
    """(id, display name) of each account, a disabled one too, whose email is one of
    `emails` (compared case-insensitively), in one request. More than USERS_MATCHED such
    accounts raise TooLarge, so the lookup reads whole or not at all."""
    what = "users by email"
    variables = {
        "filter": {"or": [{"email": {"eqIgnoreCase": e}} for e in emails]},
        "first": USERS_MATCHED,
    }
    data = await graphql(api_key, _USERS_BY_EMAIL, variables, what, max_bytes=_PAGE_MAX_BYTES)
    users = data.get("users")
    nodes = users.get("nodes") if isinstance(users, dict) else None
    info = users.get("pageInfo") if isinstance(users, dict) else None
    if not isinstance(nodes, list) or not isinstance(info, dict):
        raise LinearError(what, "invalid_connection")
    if info.get("hasNextPage"):
        raise TooLarge(what, "too_many_accounts")
    wanted = {e.lower() for e in emails}
    return [
        (str(n["id"]), str(n.get("displayName") or ""))
        for n in nodes
        if isinstance(n, dict)
        and valid_id(str(n.get("id") or ""))
        and str(n.get("email") or "").lower() in wanted
    ]


async def project_documents(api_key: Credential, project_id: str) -> list[dict[str, Any]]:
    """Every document of a project, every page read and paced; a failure on any page
    raises."""
    return await _every_page(
        lambda after: documents_page(api_key, project_id, after=after), f"project {project_id}"
    )


async def project_ids(api_key: Credential, slug_ids: list[str]) -> dict[str, str]:
    """{short id: project UUID} of the projects the key sees among `slug_ids`, the
    short ids a project's link carries; one the tracker does not answer for is
    left out. One page answers them: the ops bound a call well under it."""
    if len(slug_ids) > PAGE_SIZE:
        raise ValueError(f"at most {PAGE_SIZE} short ids in one lookup")
    data = await graphql(
        api_key,
        _PROJECTS_BY_SLUG,
        {"slugs": slug_ids, "first": PAGE_SIZE},
        "projects",
        max_bytes=_PAGE_MAX_BYTES,
    )
    projects = data.get("projects")
    nodes = projects.get("nodes") if isinstance(projects, dict) else None
    if not isinstance(nodes, list):
        # An answer without the list says nothing about which projects exist.
        raise LinearError("projects", "no_projects")
    found: dict[str, str] = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        slug, project_id = str(node.get("slugId") or ""), str(node.get("id") or "")
        if slug in slug_ids and valid_id(project_id):
            found[slug] = project_id
    return found


def _checked(node_id: str) -> str:
    if not valid_id(node_id):
        raise ValueError("not a tracker id")
    return node_id


async def document(api_key: Credential, document_id: str, *, max_bytes: int) -> dict[str, Any]:
    """One document's Markdown `content`, `updatedAt` and `url`, its answer read up to
    `max_bytes`; NotFound when the tracker says the key cannot see it."""
    return await _document_node(api_key, document_id, _DOCUMENT, max_bytes)


async def document_state(
    api_key: Credential, document_id: str, *, max_bytes: int = _PAGE_MAX_BYTES
) -> dict[str, Any]:
    """A document's `trashed`, `archivedAt`, `project`, `updatedAt` and `url`, without
    its content; NotFound when the key cannot see it."""
    return await _document_node(api_key, document_id, _DOCUMENT_STATE, max_bytes)


async def document_reach(api_key: Credential, document_id: str) -> dict[str, Any]:
    """A document's `trashed`, `archivedAt`, `updatedAt` and `url`, without its content,
    and its project's id and first 50 teams (each team's id and visibility, and whether
    more follow); NotFound when the key cannot see it."""
    return await _document_node(api_key, document_id, _DOCUMENT_REACH, _PAGE_MAX_BYTES)


async def _document_node(
    api_key: Credential, document_id: str, query: str, max_bytes: int
) -> dict[str, Any]:
    """The `document` node `query` reads for `document_id`, its answer read up to
    `max_bytes`."""
    what = f"document {document_id}"
    data = await graphql(api_key, query, {"id": _checked(document_id)}, what, max_bytes=max_bytes)
    doc = data.get("document")
    if not isinstance(doc, dict):
        # Not the tracker's not-found error: no evidence the document is gone.
        raise LinearError(what, "no_document")
    return doc


def _connection(
    data: dict[str, Any], root: str, what: str, after: str
) -> tuple[list[dict[str, Any]], str]:
    """One page of the connection at `data[root]` and the cursor of the next page, '' after
    the last. An answer without the connection, its page info or a new cursor for a next
    page raises: such a listing can never be read whole."""
    connection = data.get(root)
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    info = connection.get("pageInfo") if isinstance(connection, dict) else None
    if not isinstance(nodes, list) or not isinstance(info, dict):
        raise LinearError(what, "invalid_connection")
    found = [n for n in nodes if isinstance(n, dict) and valid_id(str(n.get("id") or ""))]
    if not info.get("hasNextPage"):
        return found, ""
    cursor = info.get("endCursor")
    if not isinstance(cursor, str) or not cursor or cursor == after:
        raise LinearError(what, "no_cursor")
    return found, cursor


async def _page(
    api_key: Credential,
    query: str,
    root: str,
    variables: dict[str, Any],
    what: str,
    after: str,
    *,
    first: int = PAGE_SIZE,
) -> tuple[list[dict[str, Any]], str]:
    data = await graphql(
        api_key,
        query,
        {**variables, "first": first, "after": after or None},
        what,
        max_bytes=_PAGE_MAX_BYTES,
    )
    return _connection(data, root, what, after)


async def _every_page(
    read: Callable[[str], Awaitable[tuple[list[dict[str, Any]], str]]],
    what: str,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Every node of a paged listing, `read(after)` answering one page, the pages
    `PAGE_PACE_S` apart; a cursor seen before raises, and so does a listing past `limit`
    nodes (TooLarge)."""
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    cursor = ""
    while True:
        nodes, cursor = await read(cursor)
        found.extend(nodes)
        if limit is not None and len(found) > limit:
            raise TooLarge(what, "too_large")
        if not cursor:
            return found
        if cursor in seen:
            raise LinearError(what, "repeated_cursor")
        seen.add(cursor)
        await pause(PAGE_PACE_S)


async def teams(api_key: Credential, ids: Sequence[str] | None) -> list[dict[str, Any]]:
    """The teams of `ids`, archived ones too, or every team the key sees for None; a team
    the key cannot see is left out."""
    variables: dict[str, Any] = {"filter": {"id": {"in": list(ids)}} if ids is not None else None}
    return await _every_page(
        lambda after: _page(api_key, _TEAMS, "teams", variables, "teams", after), "teams"
    )


async def teams_by_key(api_key: Credential, keys: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    """{key: the teams the key sees under it, archived ones too} for each of `keys` (at most
    PAGE_SIZE); a key no team holds is left out."""
    if len(keys) > PAGE_SIZE:
        raise ValueError(f"at most {PAGE_SIZE} team keys in one lookup")
    data = await graphql(
        api_key,
        _TEAMS_BY_KEY,
        {"keys": list(keys), "first": PAGE_SIZE},
        "teams",
        max_bytes=_PAGE_MAX_BYTES,
    )
    found = data.get("teams")
    nodes = found.get("nodes") if isinstance(found, dict) else None
    if not isinstance(nodes, list):
        raise LinearError("teams", "no_teams")
    by_key: dict[str, list[dict[str, Any]]] = {}
    for node in nodes:
        if isinstance(node, dict) and valid_id(str(node.get("id") or "")):
            by_key.setdefault(str(node.get("key") or ""), []).append(node)
    return by_key


async def issue_page(
    api_key: Credential, filter: dict[str, Any], after: str = ""
) -> tuple[list[dict[str, Any]], str]:
    """One page of the issues `filter` names, newest change first, and the next cursor."""
    return await _page(api_key, _ISSUE_STREAM, "issues", {"filter": filter}, "issues", after)


async def comment_page(
    api_key: Credential, filter: dict[str, Any], after: str = ""
) -> tuple[list[dict[str, Any]], str]:
    """One page of the comments `filter` names (each with its issue and team), newest
    change first, and the next cursor."""
    return await _page(api_key, _COMMENT_STREAM, "comments", {"filter": filter}, "comments", after)


async def comment_id_page(
    api_key: Credential, filter: dict[str, Any], after: str = ""
) -> tuple[list[dict[str, Any]], str]:
    """One page of the ids of the comments `filter` names, archived ones left out, each
    with its issue's id, and the next cursor."""
    return await _page(
        api_key,
        _COMMENT_IDS,
        "comments",
        {"filter": filter},
        "comment ids",
        after,
        first=ID_PAGE_SIZE,
    )


async def issue_comments(
    api_key: Credential, issue_id: str, *, limit: int = MAX_ISSUE_COMMENTS, history: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Every comment of an issue, archived ones too, and with `history` the issue as the
    first page answered it, whose `history` holds its newest PAGE_SIZE history nodes
    (`issue_history` reads on from it); {} without. TooLarge past `limit`, NotFound when
    the key cannot see the issue."""
    what = f"issue {issue_id}"
    first: dict[str, Any] = {}

    async def read(after: str) -> tuple[list[dict[str, Any]], str]:
        variables = {"id": _checked(issue_id), "first": PAGE_SIZE, "after": after or None}
        asked = history and not after
        data = await graphql(
            api_key,
            _ISSUE_COMMENTS,
            {**variables, "history": True} if asked else variables,
            what,
            max_bytes=_PAGE_MAX_BYTES,
        )
        issue = data.get("issue")
        if not isinstance(issue, dict):
            raise LinearError(what, "no_issue")
        if asked:
            first.update(issue)
        return _connection(issue, "comments", what, after)

    return await _every_page(read, what, limit=limit), first


async def issue_history(
    api_key: Credential, issue_id: str, first: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """An issue's history nodes from its newest: the page `first` holds (`issue_comments`
    with `history`), then ID_PAGE_SIZE a page, the pages `PAGE_PACE_S` apart, the last one
    cut so that no more than HISTORY_NODES_MAX are read; and, when more are left past
    that, its oldest page, so the first change is read without the pages between; []
    otherwise. NotFound when the key cannot see the issue."""
    what = f"issue {issue_id} history"

    async def read(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        data = await graphql(
            api_key, query, {"id": _checked(issue_id), **variables}, what, max_bytes=_PAGE_MAX_BYTES
        )
        issue = data.get("issue")
        if not isinstance(issue, dict):
            raise LinearError(what, "no_issue")
        return issue

    newest, cursor = _connection(first, "history", what, "")
    seen: set[str] = set()
    while cursor and len(newest) < HISTORY_NODES_MAX:
        if cursor in seen:
            raise LinearError(what, "repeated_cursor")
        seen.add(cursor)
        await pause(PAGE_PACE_S)
        size = min(ID_PAGE_SIZE, HISTORY_NODES_MAX - len(newest))
        issue = await read(_ISSUE_HISTORY, {"first": size, "after": cursor})
        nodes, cursor = _connection(issue, "history", what, cursor)
        newest.extend(nodes)
    if not cursor:
        return newest, []
    await pause(PAGE_PACE_S)
    oldest, _ = _connection(
        await read(_ISSUE_HISTORY_OLDEST, {"last": ID_PAGE_SIZE}), "history", what, ""
    )
    return newest, oldest


async def issue_lookup(api_key: Credential, filter: dict[str, Any]) -> list[dict[str, Any]]:
    """Every issue `filter` names, read to its last page: a lookup by id, whose answer is
    whole or raises."""
    return await _every_page(lambda after: issue_page(api_key, filter, after), "issues")


async def issue_team_page(
    api_key: Credential, filter: dict[str, Any], after: str = ""
) -> tuple[list[dict[str, Any]], str]:
    """One page of the issues `filter` names, newest change first, each with its id, its
    `updatedAt` and its team's id and visibility alone, and the next cursor."""
    return await _page(
        api_key,
        _ISSUE_TEAMS,
        "issues",
        {"filter": filter},
        "issue teams",
        after,
        first=ID_PAGE_SIZE,
    )


async def issue_id_page(
    api_key: Credential, team_id: str, after: str = "", *, first: int = ID_PAGE_SIZE
) -> tuple[list[dict[str, Any]], str]:
    """One page of a team's issue ids (`first` of them), each with its `updatedAt`,
    `trashed` and `archivedAt`, archived ones too, and the next cursor."""
    return await _page(
        api_key,
        _ISSUE_IDS,
        "issues",
        {"team": _checked(team_id)},
        "issue ids",
        after,
        first=first,
    )


async def issue_state(api_key: Credential, issue_id: str) -> dict[str, Any]:
    """An issue's `trashed`, `archivedAt`, `updatedAt`, `url`, team (its id and visibility)
    and `comments`, its newest comment's `updatedAt` alone, an archived one too; NotFound
    when the key cannot see it."""
    what = f"issue {issue_id}"
    data = await graphql(
        api_key, _ISSUE_STATE, {"id": _checked(issue_id)}, what, max_bytes=_PAGE_MAX_BYTES
    )
    issue = data.get("issue")
    if not isinstance(issue, dict):
        raise LinearError(what, "no_issue")
    return issue


async def set_page(
    api_key: Credential, data_set: str, filter: dict[str, Any], after: str = ""
) -> tuple[list[dict[str, Any]], str]:
    """One page of a data set's nodes (projects, project updates, documents or customer
    requests) that `filter` names, newest change first, and the next cursor."""
    root = _SET_FIELDS[data_set][0]
    return await _page(
        api_key, _SET_QUERIES[data_set][0], root, {"filter": filter}, data_set, after
    )


async def set_lookup(
    api_key: Credential, data_set: str, filter: dict[str, Any]
) -> list[dict[str, Any]]:
    """Every node of a data set that `filter` names, read to its last page, as
    `issue_lookup` reads issues."""
    return await _every_page(lambda after: set_page(api_key, data_set, filter, after), data_set)


async def set_id_page(
    api_key: Credential, data_set: str, filter: dict[str, Any], after: str = ""
) -> tuple[list[dict[str, Any]], str]:
    """One page of a data set's ids that `filter` names, each with its `updatedAt`,
    `archivedAt` and, for a set with a trash, `trashed`, archived ones too, and the next
    cursor."""
    root = _SET_FIELDS[data_set][0]
    return await _page(
        api_key,
        _SET_QUERIES[data_set][1],
        root,
        {"filter": filter},
        data_set,
        after,
        first=ID_PAGE_SIZE,
    )


async def set_id_lookup(
    api_key: Credential, data_set: str, filter: dict[str, Any]
) -> list[dict[str, Any]]:
    """Every node of a data set that `filter` names, as `set_id_page` reads them (no
    content), read to its last page: whether a node is still reached, or in the trash."""
    return await _every_page(lambda after: set_id_page(api_key, data_set, filter, after), data_set)


async def search_documents(
    api_key: Credential, term: str, project_ids: list[str], *, first: int, max_bytes: int
) -> list[Any]:
    """Up to `first` documents in the given projects that match `term`, as raw nodes."""
    data = await graphql(
        api_key,
        _SEARCH_DOCUMENTS,
        {"term": term, "first": first, "projects": project_ids},
        "document search",
        max_bytes=max_bytes,
    )
    page = data.get("searchDocuments")
    nodes = page.get("nodes") if isinstance(page, dict) else None
    if not isinstance(nodes, list):
        raise LinearError("document search", "malformed_page")
    return nodes


__all__ = [
    "HISTORY_NODES_MAX",
    "ID_PAGE_SIZE",
    "MAX_ISSUE_COMMENTS",
    "ORIGIN",
    "PAGE_PACE_S",
    "PAGE_SIZE",
    "TOKEN_URL",
    "USERS_MATCHED",
    "AppClient",
    "AppToken",
    "CredentialRefused",
    "LinearError",
    "NotFound",
    "RateLimited",
    "TooLarge",
    "app_token",
    "client_credentials",
    "comment_id_page",
    "comment_page",
    "document",
    "document_reach",
    "document_state",
    "documents_page",
    "graphql",
    "graphql_undrawn",
    "issue_comments",
    "issue_history",
    "issue_id_page",
    "issue_lookup",
    "issue_page",
    "issue_state",
    "issue_team_page",
    "pause",
    "project_documents",
    "project_ids",
    "search_documents",
    "set_id_lookup",
    "set_id_page",
    "set_lookup",
    "set_page",
    "team_member_emails",
    "teams",
    "teams_by_key",
    "users_by_email",
    "valid_id",
    "valid_key",
]
