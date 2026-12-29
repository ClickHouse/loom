"""A GitHub API held in process memory, for unit tests of `server.clients.github_issues`
and the `github` source: `FakeGitHub(...).install(monkeypatch)` answers every request the
client sends through an `httpx.MockTransport` and records each one. Every repository,
issue and comment is made up here; none is a recording of real content.

An installation token is minted for an assertion the App's key signed (checked with its
public key) and states `permissions`. `repos` are the repositories by `owner/name`: their
id, whether they are private and whether the installation lists them; the installation's
list is paged `repo_page_size` (or the request's smaller `per_page`) at a time, and a
repository it does not list is looked up only when it is public. `issues[full_name]` are a
repository's issues, pull requests among them as the API lists them, sorted by `updated_at`
when asked and paged `page_size` (or the request's smaller `per_page`) at a time, with next
links that carry an offset into that order as a cursor, or a page number (`numbered`), as
GitHub's do. `comments[(full_name, number)]` are an issue's comments, oldest first, read
newest first a page at a time by the GraphQL query. The existence query answers each issue
of `issues` that is no pull request and `NOT_FOUND` for any other number, and an issue's own
lookup answers its body or 404. A pull request's detail query answers its facts
(`pulls[(full_name, number)]`), its reviews (`reviews`), the issues it closes (`closing`),
its latest comments and its latest page of commits (`commits`, oldest first), and its
comment and commit pages are read as an issue's comments are; any other number answers
`NOT_FOUND`. An issue's first comment page answers its duplicate marks and unmarks
(`timeline`) and the pull requests that close it (`closed_by`) when its query asks them,
and refuses the whole query for the latter without the `pull_requests` permission, as
GitHub does. An item those facts name in a private repository the installation does not
list is answered null, with a `FORBIDDEN` error at its path beside the rest of the
answer, as GitHub answers an installation token. `events[(full_name, number)]` are an
issue's field-change timeline items, oldest first, each as a query answers it: an issue's
first comment page answers the first item of the types it asks (`eventsHead`) and the
newest page of them with their count (`eventsTail`) when asked, and the history query the
items before its cursor, an offset into those of its types.
`boards[(owner, number)]` are an owner's
boards: `board_list` pages the owner's boards `board_page_size` at a time, and a board's
query pages its items as many at a time, an offset into them its cursor; an item of a
private repository the installation does not list is answered with null content and a
`FORBIDDEN` error at its path, an owner with no board and no repository, and a board it
does not hold, answer null with `NOT_FOUND`, and a board read without
`organization_projects` read is refused `FORBIDDEN`, as GitHub does.
`queue(path, response)` answers the next request to `path` with `response` instead.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from server.clients import github_issues

TOKEN = "ghs_unit-test-installation-token"
READ_ONLY = {"issues": "read", "metadata": "read"}
APP_ID = "Iv23liUnitTest"
INSTALLATION = 7
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
# Levels an answer may state in another shape than a level's, by test id. Each holds
# `marker`, the word a test looks for in what a probe or a turn keeps of the refusal.
MARKED_LEVELS: dict[str, Any] = {
    "upper_case_and_space": "Write marker",
    "markup": "<b>marker</b>",
    "line_break": "marker\nwrite",
    "eighteen_letters": "marker" * 3,
    "list": ["marker"],
    "object": {"marker": 7},
}


def pem() -> tuple[str, Any]:
    """A new App key: its PEM text and its public key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    text = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return text, key.public_key()


def at(minutes: int) -> str:
    """A GitHub time `minutes` after the fake's epoch."""
    return (EPOCH + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def credential(key: str, *, app_id: str = APP_ID, installation: int = INSTALLATION) -> str:
    """A source's stored credential for the App whose key is `key`."""
    return json.dumps({"app_id": app_id, "installation_id": installation, "private_key": key})


@dataclass
class Repo:
    repo_id: int
    private: bool = False
    installed: bool = True


@dataclass
class Board:
    """One board: its title, whether it is closed, its fields (`id`, `name`, `dataType`)
    and its item nodes as the board query answers them."""

    title: str
    closed: bool = False
    fields: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class FakeGitHub:
    public_key: Any
    # A level is any JSON value: an answer may state one that is no string.
    permissions: dict[str, Any] = field(default_factory=lambda: dict(READ_ONLY))
    repos: dict[str, Repo] = field(default_factory=dict)
    issues: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    comments: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)
    pulls: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    reviews: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)
    commits: dict[tuple[str, int], list[str]] = field(default_factory=dict)
    closing: dict[tuple[str, int], list[tuple[str, int]]] = field(default_factory=dict)
    timeline: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)
    events: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)
    closed_by: dict[tuple[str, int], list[tuple[str, int]]] = field(default_factory=dict)
    boards: dict[tuple[str, int], Board] = field(default_factory=dict)
    board_page_size: int = 100
    page_size: int = 100
    repo_page_size: int = 100
    # An issue listing's next links carry a page number, as GitHub's do, not a cursor.
    numbered: bool = False
    requests: list[httpx.Request] = field(default_factory=list)
    answers: dict[str, list[httpx.Response]] = field(default_factory=dict)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
        # Looked up at each request, so a test may wrap `answer`.
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: self.answer(r)))
        monkeypatch.setattr(github_issues, "get_client", lambda: client)
        return self

    # -- the data --------------------------------------------------------------------------

    def repo(self, full_name: str, *, private: bool = False, installed: bool = True) -> None:
        self.repos[full_name] = Repo(1000 + len(self.repos), private, installed)
        self.issues.setdefault(full_name, [])

    def issue(
        self,
        full_name: str,
        number: int,
        *,
        updated: int,
        title: str = "",
        created: int = 0,
        login: str = "ana",
        user_id: int = 501,
        labels: tuple[str, ...] = (),
        state: str = "open",
        state_reason: str | None = None,
        body: str = "",
        pull_request: bool = False,
        bot: bool = False,
        node_id: str = "",
        draft: bool = False,
        merged: int | None = None,
        base: str = "main",
        head: str = "",
    ) -> dict[str, Any]:
        """An issue (or pull request), replacing one of the same number; `node_id` is its
        REST entry's, and a pull request's own node id, draft flag, merge time (minutes,
        None while unmerged) and branches are what its detail query answers."""
        found = [i for i in self.issues.setdefault(full_name, []) if i["number"] != number]
        entry: dict[str, Any] = {
            "number": number,
            "title": title or f"Issue {number}",
            "html_url": f"https://github.com/{full_name}/issues/{number}",
            "state": state,
            "state_reason": state_reason,
            "labels": [{"name": name} for name in labels],
            "user": {"login": login, "id": user_id, "type": "Bot" if bot else "User"},
            "body": body or f"The body of issue {number}.",
            "created_at": at(created),
            "updated_at": at(updated),
            "comments": len(self.comments.get((full_name, number), [])),
        }
        if node_id:
            entry["node_id"] = node_id
        if pull_request:
            entry["pull_request"] = {"url": "https://api.github.com/pulls/1"}
            entry["html_url"] = f"https://github.com/{full_name}/pull/{number}"
            self.pulls[(full_name, number)] = {
                "id": f"PR_{full_name.replace('/', '_')}_{number}",
                "isDraft": draft,
                "mergedAt": at(merged) if merged is not None else None,
                "baseRefName": base,
                "headRefName": head or f"change-{number}",
                "mergeCommit": {"oid": f"{number:040x}"} if merged is not None else None,
            }
        self.issues[full_name] = [*found, entry]
        return entry

    def review(
        self,
        full_name: str,
        number: int,
        *,
        state: str,
        body: str = "",
        login: str = "cy",
        user_id: int = 503,
        minute: int = 0,
    ) -> None:
        """A review of a pull request, after its others."""
        said = self.reviews.setdefault((full_name, number), [])
        said.append(
            {
                "databaseId": 7000 + len(said),
                "body": body,
                "url": f"https://github.com/{full_name}/pull/{number}#pullrequestreview-{len(said)}",
                "state": state,
                "submittedAt": None if state == "PENDING" else at(minute),
                "author": {"__typename": "User", "login": login, "databaseId": user_id},
            }
        )

    def comment(
        self,
        full_name: str,
        number: int,
        *,
        body: str,
        login: str = "ben",
        user_id: int = 502,
        minute: int = 0,
        minimized: bool = False,
        bot: bool = False,
    ) -> None:
        """A comment on an issue, after its others; the issue's count follows."""
        said = self.comments.setdefault((full_name, number), [])
        said.append(
            {
                "databaseId": 9000 + len(said),
                "body": body,
                "url": f"https://github.com/{full_name}/issues/{number}#issuecomment-{len(said)}",
                "createdAt": at(minute),
                "isMinimized": minimized,
                "author": _person(login, user_id, bot=bot),
            }
        )
        for entry in self.issues.get(full_name, []):
            if entry["number"] == number:
                entry["comments"] = len(said)

    def duplicate(
        self,
        full_name: str,
        number: int,
        of: tuple[str, int],
        *,
        minute: int,
        unmarked: bool = False,
        pull: bool = False,
    ) -> None:
        """A mark (or unmark) of the issue as a duplicate of the issue (`pull`: the pull
        request) `of`, at `minute`."""
        ref = {"number": number, "repository": {"nameWithOwner": full_name}}
        kept = {"__typename": "PullRequest" if pull else "Issue", "number": of[1]}
        self.timeline.setdefault((full_name, number), []).append(
            {
                "__typename": "UnmarkedAsDuplicateEvent" if unmarked else "MarkedAsDuplicateEvent",
                "createdAt": at(minute),
                "duplicate": {"__typename": "Issue", **ref},
                "canonical": {**kept, "repository": {"nameWithOwner": of[0]}},
            }
        )

    def board(
        self,
        owner: str,
        number: int,
        *,
        title: str,
        closed: bool = False,
        fields: tuple[tuple[str, str, str], ...] = (),
    ) -> Board:
        """A board of `owner`, its fields each (id, name, data type), with no item yet."""
        found = Board(title, closed, [{"id": i, "name": n, "dataType": t} for i, n, t in fields])
        self.boards[(owner, number)] = found
        return found

    def board_item(
        self,
        owner: str,
        number: int,
        *,
        kind: str = "ISSUE",
        repo: str = "",
        n: int = 0,
        archived: bool = False,
        values: dict[str, Any] | None = None,
    ) -> None:
        """An item of the board, after its others: an issue or pull request `n` of `repo`,
        a draft (DRAFT_ISSUE) or one the installation may not see (REDACTED), with a value
        for each field id of `values`, answered as the query's fragment of its type."""
        board = self.boards[(owner, number)]
        types = {f["id"]: f["dataType"] for f in board.fields}
        keys = {"SINGLE_SELECT": "name", "NUMBER": "number", "DATE": "date", "ITERATION": "title"}
        nodes = []
        for fid, value in (values or {}).items():
            key = keys.get(types[fid])
            # A value of a type the query asks no fragment for answers an empty object.
            nodes.append({key: value, "field": {"id": fid}} if key else {})
        content: dict[str, Any] | None = None
        if kind in ("ISSUE", "PULL_REQUEST"):
            content = {"number": n, "repository": {"nameWithOwner": repo}}
        elif kind == "DRAFT_ISSUE":
            content = {}
        board.items.append(
            {
                "type": kind,
                "isArchived": archived,
                "content": content,
                "fieldValues": {"nodes": nodes},
            }
        )

    def event(
        self,
        full_name: str,
        number: int,
        kind: str,
        *,
        at_minute: int,
        login: str = "ana",
        user_id: int = 501,
        bot: bool = False,
        **values: Any,
    ) -> dict[str, Any]:
        """One timeline item of the issue, of `kind` (its `__typename`), by `login`, with
        the fields of its type in `values`; appended after the issue's earlier ones."""
        items = self.events.setdefault((full_name, number), [])
        node: dict[str, Any] = {
            "__typename": kind,
            "id": f"E_{full_name.replace('/', '_')}_{number}_{len(items)}",
            "createdAt": at(at_minute),
            "actor": _person(login, user_id, bot=bot),
            **values,
        }
        items.append(node)
        return node

    def event_queries(self) -> list[dict[str, Any]]:
        """The variables of each query that read an issue's field changes, a comment
        page's that asked them among them, in order."""
        asked = [json.loads(r.content) for r in self.requests if r.url.path == "/graphql"]
        return [b["variables"] for b in asked if b["variables"].get("types")]

    def board_queries(self) -> list[dict[str, Any]]:
        """The variables of each board query, a list's or a board's, in order."""
        asked = [json.loads(r.content) for r in self.requests if r.url.path == "/graphql"]
        return [b["variables"] for b in asked if "repositoryOwner(" in b["query"]]

    def queue(self, path: str, response: httpx.Response) -> None:
        self.answers.setdefault(path, []).append(response)

    # -- what was asked --------------------------------------------------------------------

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def graphql_numbers(self) -> list[int]:
        """The issue number of each comment query, in order."""
        asked = [json.loads(r.content) for r in self.requests if r.url.path == "/graphql"]
        return [
            b["variables"]["number"]
            for b in asked
            if "number" in b["variables"] and "IssueEvents" not in b["query"]
        ]

    def pull_numbers(self) -> list[int]:
        """The number of each pull request's detail query, in order."""
        asked = [json.loads(r.content) for r in self.requests if r.url.path == "/graphql"]
        return [
            b["variables"]["number"]
            for b in asked
            if "pullRequest(number" in b["query"] and "before" not in b["variables"]
        ]

    def exist_batches(self) -> list[list[int]]:
        """The issue numbers of each existence query, in order."""
        asked = [
            json.loads(r.content)["variables"] for r in self.requests if r.url.path == "/graphql"
        ]
        return [[v[f"n{k}"] for k in range(len(v) - 2)] for v in asked if "number" not in v]

    def lookups(self) -> list[str]:
        """The path of each issue's own lookup, in order."""
        return [p for p in self.paths() if p.count("/") == 5 and "/issues/" in p]

    # -- the API ---------------------------------------------------------------------------

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if self.answers.get(path):
            return self.answers[path].pop(0)
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
        if request.method == "POST" and path.startswith("/app/installations/"):
            return self._mint(bearer, path)
        if bearer != TOKEN:
            return httpx.Response(401, json={"message": "Bad credentials"})
        if path == "/installation/repositories":
            return self._installed(request.url.params)
        if path == "/graphql":
            return self._graphql(json.loads(request.content))
        # Names compare in any case, as GitHub's do.
        parts = path.lower().strip("/").split("/")
        if parts[0] == "repos" and len(parts) == 3:
            return self._lookup(f"{parts[1]}/{parts[2]}")
        if parts[0] == "repos" and len(parts) == 4 and parts[3] == "issues":
            return self._issues(f"{parts[1]}/{parts[2]}", request.url.params)
        if parts[0] == "repos" and len(parts) == 5 and parts[3] == "issues":
            return self._one_issue(f"{parts[1]}/{parts[2]}", int(parts[4]))
        if parts[0] == "repositories" and len(parts) == 3 and parts[2] == "issues":
            name = next((n for n, r in self.repos.items() if str(r.repo_id) == parts[1]), "")
            return self._issues(name, request.url.params)
        return httpx.Response(404, json={"message": "Not Found"})

    def _mint(self, bearer: str, path: str) -> httpx.Response:
        try:
            claims = jwt.decode(bearer, self.public_key, algorithms=["RS256"])
        except jwt.PyJWTError:
            return httpx.Response(401, json={"message": "A JSON web token could not be decoded"})
        if (
            claims.get("iss") != APP_ID
            or path != f"/app/installations/{INSTALLATION}/access_tokens"
        ):
            return httpx.Response(404, json={"message": "Not Found"})
        body = {"token": TOKEN, "expires_at": "2099-01-01T00:00:00Z"}
        return httpx.Response(201, json={**body, "permissions": self.permissions})

    def _installed(self, params: httpx.QueryParams) -> httpx.Response:
        listed = [(n, r) for n, r in sorted(self.repos.items()) if r.installed]
        page = int(params.get("page", "1"))
        per_page = int(params.get("per_page", "100"))
        size = min(self.repo_page_size, per_page)
        start = (page - 1) * size
        shown = listed[start : start + size]
        headers = {}
        if start + size < len(listed):
            url = (
                "https://api.github.com/installation/repositories"
                f"?per_page={per_page}&page={page + 1}"
            )
            headers["link"] = f'<{url}>; rel="next"'
        repositories = [self._repo_json(n, r) for n, r in shown]
        return httpx.Response(
            200, json={"total_count": len(listed), "repositories": repositories}, headers=headers
        )

    @staticmethod
    def _repo_json(name: str, r: Repo) -> dict[str, Any]:
        return {"id": r.repo_id, "full_name": name, "private": r.private}

    def _lookup(self, name: str) -> httpx.Response:
        found = self.repos.get(name)
        if found is None or (found.private and not found.installed):
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=self._repo_json(name, found))

    def _issues(self, name: str, params: httpx.QueryParams) -> httpx.Response:
        if name not in self.repos or (self.repos[name].private and not self.repos[name].installed):
            return httpx.Response(404, json={"message": "Not Found"})
        since = params.get("since", "")
        newest_first = params.get("direction") == "desc"
        listed = sorted(
            (i for i in self.issues.get(name, []) if not since or i["updated_at"] >= since[:19]),
            key=lambda i: (i["updated_at"], i["number"]),
            reverse=newest_first,
        )
        per_page = int(params.get("per_page", "100"))
        size = min(self.page_size, per_page)
        number = int(params.get("page", "1"))
        start = (number - 1) * size if self.numbered else int(params.get("after", "0") or 0)
        page = listed[start : start + size]
        headers = {}
        if start + size < len(listed):
            after = {"page": str(number + 1)} if self.numbered else {"after": str(start + size)}
            query = httpx.QueryParams(
                {
                    "state": "all",
                    "sort": "updated",
                    "direction": params.get("direction", "asc"),
                    "per_page": str(per_page),
                    **({"since": since} if since else {}),
                    **after,
                }
            )
            url = f"https://api.github.com/repositories/{self.repos[name].repo_id}/issues?{query}"
            headers["link"] = f'<{url}>; rel="next"'
        return httpx.Response(200, json=page, headers=headers)

    def _listed(self, name: str, number: int) -> dict[str, Any] | None:
        """The issue `number` of the repository, None for none or a pull request."""
        return next(
            (
                i
                for i in self.issues.get(name, [])
                if i["number"] == number and "pull_request" not in i
            ),
            None,
        )

    def _one_issue(self, name: str, number: int) -> httpx.Response:
        found = self._listed(name, number) if name in self.repos else None
        if found is None:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=found)

    def _board_answer(self, query: str, v: dict[str, Any]) -> httpx.Response:
        owner = v["owner"].lower()
        known = any(o == owner for o, _ in self.boards) or any(
            n.split("/")[0] == owner for n in self.repos
        )
        if not known:
            error = {"type": "NOT_FOUND", "message": "Could not resolve to an owner."}
            return httpx.Response(200, json={"data": {"repositoryOwner": None}, "errors": [error]})
        start = int(v.get("after") or 0)
        size = self.board_page_size
        if "projectsV2(" in query:
            listed = sorted((k[1], b) for k, b in self.boards.items() if k[0] == owner)
            page = listed[start : start + size]
            connection = {
                "pageInfo": {
                    "hasNextPage": start + size < len(listed),
                    "endCursor": str(start + size),
                },
                "nodes": [{"number": n, "title": b.title, "closed": b.closed} for n, b in page],
            }
            return httpx.Response(
                200, json={"data": {"repositoryOwner": {"projectsV2": connection}}}
            )
        if self.permissions.get("organization_projects") not in ("read", "write"):
            error = {"type": "FORBIDDEN", "message": "Resource not accessible by integration"}
            answer = {"repositoryOwner": {"projectV2": None}}
            return httpx.Response(200, json={"data": answer, "errors": [error]})
        board = self.boards.get((owner, v["number"]))
        if board is None:
            error = {"type": "NOT_FOUND", "message": "Could not resolve to a ProjectV2."}
            answer = {"repositoryOwner": {"projectV2": None}}
            return httpx.Response(200, json={"data": answer, "errors": [error]})
        nodes, errors = [], []
        for i, node in enumerate(board.items[start : start + size]):
            content = node["content"] or {}
            if self._hidden(content.get("repository", {}).get("nameWithOwner", "")):
                node = {**node, "content": None}
                path = ["repositoryOwner", "projectV2", "items", "nodes", i, "content"]
                errors.append(_forbidden(path))
            nodes.append(node)
        items = {
            "totalCount": len(board.items),
            "pageInfo": {
                "hasNextPage": start + size < len(board.items),
                "endCursor": str(start + size),
            },
            "nodes": nodes,
        }
        found = {"title": board.title, "fields": {"nodes": board.fields}, "items": items}
        body: dict[str, Any] = {"data": {"repositoryOwner": {"projectV2": found}}}
        if errors:
            body["errors"] = errors
        return httpx.Response(200, json=body)

    def _exist(self, v: dict[str, Any]) -> httpx.Response:
        name = f"{v['owner']}/{v['name']}"
        if name not in self.repos:
            error = {"type": "NOT_FOUND", "path": ["repository"]}
            return httpx.Response(200, json={"data": {"repository": None}, "errors": [error]})
        aliases: dict[str, Any] = {}
        errors = []
        for k in range(len(v) - 2):
            number = v[f"n{k}"]
            if self._listed(name, number) is None:
                aliases[f"i{k}"] = None
                errors.append({"type": "NOT_FOUND", "path": ["repository", f"i{k}"]})
            else:
                aliases[f"i{k}"] = {"number": number}
        answer: dict[str, Any] = {"data": {"repository": aliases}}
        if errors:
            answer["errors"] = errors
        return httpx.Response(200, json=answer)

    def _hidden(self, full_name: str) -> bool:
        """Whether an item of the repository is one the installation may not read: a
        private repository it does not list."""
        repo = self.repos.get(full_name)
        return repo is not None and repo.private and not repo.installed

    def _pull_state(self, name: str, number: int) -> str:
        """A pull request's state as its GraphQL node states it: `MERGED` once merged,
        else its entry's, upper-cased; `OPEN` for one the fake does not hold."""
        facts = self.pulls.get((name, number))
        entry = next((i for i in self.issues.get(name, []) if i["number"] == number), None)
        if facts is None or entry is None:
            return "OPEN"
        return "MERGED" if facts["mergedAt"] else entry["state"].upper()

    def _refs(
        self,
        refs: list[tuple[str, int]],
        path: list[Any],
        errors: list[dict[str, Any]],
        *,
        pulls: bool = False,
    ) -> list[dict[str, Any] | None]:
        """The nodes of a connection of references at `path`, with `pulls` each pull
        request's state: one the installation may not read null, with its error."""
        nodes: list[dict[str, Any] | None] = []
        for i, (name, n) in enumerate(refs):
            if self._hidden(name):
                nodes.append(None)
                errors.append(_forbidden([*path, "nodes", i]))
            else:
                state = {"state": self._pull_state(name, n)} if pulls else {}
                nodes.append({**state, "number": n, "repository": {"nameWithOwner": name}})
        return nodes

    def _timeline(
        self, name: str, number: int, errors: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """An issue's latest duplicate marks and unmarks: an item one names that the
        installation may not read null, with its error."""
        path = ["repository", "issue", "timelineItems", "nodes"]
        out = []
        for i, event in enumerate(self.timeline.get((name, number), [])[-20:]):
            for end in ("duplicate", "canonical"):
                if self._hidden(event[end]["repository"]["nameWithOwner"]):
                    event = {**event, end: None}
                    errors.append(_forbidden([*path, i, end]))
            out.append(event)
        return out

    def _pull(self, v: dict[str, Any]) -> httpx.Response:
        """A pull request's detail query: its facts, labels, reviews and latest comments."""
        name, number = f"{v['owner']}/{v['name']}", v["number"]
        facts = self.pulls.get((name, number))
        entry = next((i for i in self.issues.get(name, []) if i["number"] == number), None)
        if facts is None or entry is None:
            error = {"type": "NOT_FOUND", "message": "Could not resolve to a PullRequest."}
            return httpx.Response(
                200, json={"data": {"repository": {"pullRequest": None}}, "errors": [error]}
            )
        said = self.comments.get((name, number), [])
        reviews = self.reviews.get((name, number), [])
        last = int(v["last"])
        start = max(0, len(said) - last)
        user = entry["user"]
        state = self._pull_state(name, number)
        oids = self.commits.get((name, number), [])
        closes = self.closing.get((name, number), [])
        errors: list[dict[str, Any]] = []
        closing_path = ["repository", "pullRequest", "closingIssuesReferences"]
        node = {
            **facts,
            "number": number,
            "title": entry["title"],
            "body": entry["body"],
            "url": entry["html_url"],
            "state": state,
            "createdAt": entry["created_at"],
            "updatedAt": entry["updated_at"],
            "author": _person(user["login"], user["id"], bot=user["type"] == "Bot"),
            "labels": {"nodes": entry["labels"]},
            "reviews": {"totalCount": len(reviews), "nodes": reviews[-last:]},
            "comments": {
                "totalCount": len(said),
                "pageInfo": {"hasPreviousPage": start > 0, "startCursor": str(start)},
                "nodes": said[start:],
            },
            "headRefOid": oids[-1] if oids else None,
            "closingIssuesReferences": {"nodes": self._refs(closes, closing_path, errors)},
            "commits": _commit_page(oids, None),
        }
        return _answer({"pullRequest": node}, errors)

    def _issue_facts(
        self, name: str, v: dict[str, Any], errors: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """What an issue's first comment page answers beside its comments, as its flags
        ask."""
        number, facts = v["number"], {}
        if v.get("duplicates"):
            facts["timelineItems"] = {"nodes": self._timeline(name, number, errors)}
        if v.get("events"):
            items = self._event_items(name, number, v["types"])
            facts["eventsHead"] = {"nodes": items[:1]}
            facts["eventsTail"] = self._event_page(items, github_issues.EVENT_PAGE, None)
        if v.get("pulls"):
            closing = self.closed_by.get((name, number), [])
            path = ["repository", "issue", "closedByPullRequestsReferences"]
            facts["closedByPullRequestsReferences"] = {
                "nodes": self._refs(closing, path, errors, pulls=True)
            }
        return facts

    def _event_items(self, name: str, number: int, types: list[str]) -> list[dict[str, Any]]:
        return [e for e in self.events.get((name, number), []) if _item_type(e) in set(types)]

    def _event_page(self, items: list[dict[str, Any]], last: int, before: Any) -> dict[str, Any]:
        """The `last` items before the cursor `before`, with the count of every one."""
        end = int(before) if before else len(items)
        start = max(0, end - last)
        return {
            "totalCount": len(items),
            "pageInfo": {"hasPreviousPage": start > 0, "startCursor": str(start)},
            "nodes": items[start:end],
        }

    def _events(self, v: dict[str, Any]) -> httpx.Response:
        """The history query: the issue's `last` items of `types` before `before`."""
        name, number = f"{v['owner']}/{v['name']}", v["number"]
        if not any(i["number"] == number for i in self.issues.get(name, [])):
            error = {"type": "NOT_FOUND", "message": "Could not resolve to an Issue."}
            return httpx.Response(
                200, json={"data": {"repository": {"issue": None}}, "errors": [error]}
            )
        items = self._event_items(name, number, v["types"])
        page = self._event_page(items, int(v["last"]), v.get("before"))
        return _answer({"issue": {"eventsTail": page}}, [])

    def _graphql(self, body: dict[str, Any]) -> httpx.Response:
        v = body["variables"]
        if "repositoryOwner(" in body["query"]:
            return self._board_answer(body["query"], v)
        if "IssueEvents" in body["query"]:
            return self._events(v)
        if "number" not in v:
            return self._exist(v)
        parent = "pullRequest" if "pullRequest(number" in body["query"] else "issue"
        if parent == "pullRequest" and "before" not in v:
            return self._pull(v)
        name = f"{v['owner']}/{v['name']}"
        if parent == "pullRequest" and "comments(" not in body["query"]:
            page = _commit_page(self.commits.get((name, v["number"]), []), v["before"])
            return httpx.Response(
                200, json={"data": {"repository": {"pullRequest": {"commits": page}}}}
            )
        if v.get("pulls") and self.permissions.get("pull_requests") not in ("read", "write"):
            error = {"type": "FORBIDDEN", "message": "Resource not accessible by integration"}
            return httpx.Response(
                200, json={"data": {"repository": {parent: None}}, "errors": [error]}
            )
        said = self.comments.get((name, v["number"]))
        listed = any(i["number"] == v["number"] for i in self.issues.get(name, []))
        if said is None and not listed:
            error = {"type": "NOT_FOUND", "message": "Could not resolve to an Issue."}
            return httpx.Response(
                200, json={"data": {"repository": {parent: None}}, "errors": [error]}
            )
        said = said or []
        end = int(v["before"]) if v.get("before") else len(said)
        start = max(0, end - int(v["last"]))
        comments = {
            "totalCount": len(said),
            "pageInfo": {"hasPreviousPage": start > 0, "startCursor": str(start)},
            "nodes": said[start:end],
        }
        errors: list[dict[str, Any]] = []
        first = parent == "issue" and not v.get("before")
        facts = self._issue_facts(name, v, errors) if first else {}
        return _answer({parent: {**facts, "comments": comments}}, errors)


def _person(login: str, user_id: int, *, bot: bool) -> dict[str, Any]:
    """A GraphQL author or actor: a bot's login without the `[bot]` its REST login ends
    with, as GitHub answers it."""
    return {
        "__typename": "Bot" if bot else "User",
        "login": login.removesuffix("[bot]") if bot else login,
        "databaseId": user_id,
    }


def _item_type(node: dict[str, Any]) -> str:
    """A timeline item's type as a query's `itemTypes` names it: `CLOSED_EVENT`."""
    name = str(node["__typename"])
    return "".join(f"_{c}" if c.isupper() and i else c for i, c in enumerate(name)).upper()


def _forbidden(path: list[Any]) -> dict[str, Any]:
    """GitHub's error for an item an installation token may not read, at `path`."""
    return {"type": "FORBIDDEN", "path": path, "message": "Resource not accessible by integration"}


def _answer(repository: dict[str, Any], errors: list[dict[str, Any]]) -> httpx.Response:
    """A query's answer of `repository`, with `errors` beside it when any."""
    body: dict[str, Any] = {"data": {"repository": repository}}
    if errors:
        body["errors"] = errors
    return httpx.Response(200, json=body)


def _commit_page(oids: list[str], before: str | None) -> dict[str, Any]:
    """The page of a pull request's commits before the cursor `before`, oldest first."""
    end = int(before) if before else len(oids)
    start = max(0, end - github_issues.COMMIT_PAGE)
    return {
        "totalCount": len(oids),
        "pageInfo": {"hasPreviousPage": start > 0, "startCursor": str(start)},
        "nodes": [{"commit": {"oid": oid}} for oid in oids[start:end]],
    }
