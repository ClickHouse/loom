"""Minimal client for a project tracker's documents, teams, issues and comments, projects,
project updates and customer requests, read over its GraphQL API with an API key. Every
request draws from the upstream budget of the scope its entry point opened
(`server.clients.upstream_draw`) and reports its answer; a refused draw is `RateLimited`.
The operator's tracker feed, which holds no source credential and paces its own pages,
sends through `graphql_undrawn`.

The key goes in the `Authorization` header as it is (the tracker's API keys take
no `Bearer` prefix). The host is a constant here, and every id travels as a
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
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx

from server.clients import upstream_draw
from server.clients._checked_access import CheckedAccess, Credential
from server.clients._http import get_client
from server.core.capped_body import read_capped
from server.settings import settings

_GRAPHQL_URL = "https://api.linear.app/graphql"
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
# A bound on one listing page's answer (50 nodes of ids, titles, stamps and links).
_PAGE_MAX_BYTES = 4 * 1024 * 1024  # not a setting: far above any real page
# The tracker's ids are UUIDs.
_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_KEY_RE = re.compile(r"[\x21-\x7e]{8,512}")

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

_ISSUE_COMMENTS = """
query IssueComments($id: String!, $first: Int!, $after: String) {
  issue(id: $id) {
    comments(first: $first, after: $after, includeArchived: true) {
      nodes {
        id body url createdAt updatedAt archivedAt user { id displayName app } botActor { name }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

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

_ISSUE_STATE = """
query IssueState($id: String!) {
  issue(id: $id) { id trashed archivedAt team { id visibility } }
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


def valid_id(value: str) -> bool:
    """Whether `value` is an id the tracker hands out (a lower-case UUID)."""
    return bool(_ID_RE.fullmatch(value))


def valid_key(api_key: Credential) -> bool:
    """Whether `api_key` can be an API key: printable ASCII with no space, so it
    travels in a header unchanged."""
    if isinstance(api_key, CheckedAccess):
        return api_key.kind == "linear"
    return bool(_KEY_RE.fullmatch(api_key))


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
    checked = api_key if isinstance(api_key, CheckedAccess) else None
    strict = strict or checked is not None
    if isinstance(api_key, str):
        api_key = api_key.strip()  # a pasted key often ends in a newline
    if not valid_key(api_key):
        raise CredentialRefused(what, "not_an_api_key")
    try:
        async with asyncio.timeout_at(checked.deadline if checked is not None else None):
            authorization = (
                await api_key.authorization(_GRAPHQL_URL)
                if isinstance(api_key, CheckedAccess)
                else api_key
            )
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
    _raise_for(resp.status_code, body, what)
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
        for member in members:
            email = member.get("email")
            if member.get("active") is True and isinstance(email, str) and email.strip():
                emails.add(email.strip().lower())
    return tuple(sorted(emails))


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
    what = f"document {document_id}"
    data = await graphql(
        api_key, _DOCUMENT, {"id": _checked(document_id)}, what, max_bytes=max_bytes
    )
    doc = data.get("document")
    if not isinstance(doc, dict):
        # Not the tracker's not-found error: no evidence the document is gone.
        raise LinearError(what, "no_document")
    return doc


async def document_state(
    api_key: Credential, document_id: str, *, max_bytes: int = _PAGE_MAX_BYTES
) -> dict[str, Any]:
    """A document's `trashed`, `archivedAt`, `project`, `updatedAt` and `url`, without
    its content; NotFound when the key cannot see it."""
    what = f"document {document_id}"
    data = await graphql(
        api_key,
        _DOCUMENT_STATE,
        {"id": _checked(document_id)},
        what,
        max_bytes=max_bytes,
    )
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


async def issue_comments(
    api_key: Credential, issue_id: str, *, limit: int = MAX_ISSUE_COMMENTS
) -> list[dict[str, Any]]:
    """Every comment of an issue, archived ones too; TooLarge past `limit`, NotFound when
    the key cannot see the issue."""
    what = f"issue {issue_id}"

    async def read(after: str) -> tuple[list[dict[str, Any]], str]:
        data = await graphql(
            api_key,
            _ISSUE_COMMENTS,
            {"id": _checked(issue_id), "first": PAGE_SIZE, "after": after or None},
            what,
            max_bytes=_PAGE_MAX_BYTES,
        )
        issue = data.get("issue")
        if not isinstance(issue, dict):
            raise LinearError(what, "no_issue")
        return _connection(issue, "comments", what, after)

    return await _every_page(read, what, limit=limit)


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
    """An issue's `trashed`, `archivedAt` and team (its id and visibility); NotFound when
    the key cannot see it."""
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
    "ID_PAGE_SIZE",
    "MAX_ISSUE_COMMENTS",
    "PAGE_PACE_S",
    "PAGE_SIZE",
    "CredentialRefused",
    "LinearError",
    "NotFound",
    "RateLimited",
    "TooLarge",
    "comment_page",
    "document",
    "document_state",
    "documents_page",
    "graphql",
    "graphql_undrawn",
    "issue_comments",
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
    "teams",
    "teams_by_key",
    "valid_id",
    "valid_key",
]
