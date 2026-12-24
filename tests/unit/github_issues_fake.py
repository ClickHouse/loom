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
(`pulls[(full_name, number)]`), its reviews (`reviews`) and its latest comments, and its
comment pages are read as an issue's are; any other number answers `NOT_FOUND`.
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
class FakeGitHub:
    public_key: Any
    # A level is any JSON value: an answer may state one that is no string.
    permissions: dict[str, Any] = field(default_factory=lambda: dict(READ_ONLY))
    repos: dict[str, Repo] = field(default_factory=dict)
    issues: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    comments: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)
    pulls: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    reviews: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)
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
                "author": {
                    "__typename": "Bot" if bot else "User",
                    "login": login,
                    "databaseId": user_id,
                },
            }
        )
        for entry in self.issues.get(full_name, []):
            if entry["number"] == number:
                entry["comments"] = len(said)

    def queue(self, path: str, response: httpx.Response) -> None:
        self.answers.setdefault(path, []).append(response)

    # -- what was asked --------------------------------------------------------------------

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def graphql_numbers(self) -> list[int]:
        """The issue number of each comment query, in order."""
        asked = [
            json.loads(r.content)["variables"] for r in self.requests if r.url.path == "/graphql"
        ]
        return [v["number"] for v in asked if "number" in v]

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
        state = "MERGED" if facts["mergedAt"] else entry["state"].upper()
        node = {
            **facts,
            "number": number,
            "title": entry["title"],
            "body": entry["body"],
            "url": entry["html_url"],
            "state": state,
            "createdAt": entry["created_at"],
            "updatedAt": entry["updated_at"],
            "author": {
                "__typename": user["type"],
                "login": user["login"],
                "databaseId": user["id"],
            },
            "labels": {"nodes": entry["labels"]},
            "reviews": {"totalCount": len(reviews), "nodes": reviews[-last:]},
            "comments": {
                "totalCount": len(said),
                "pageInfo": {"hasPreviousPage": start > 0, "startCursor": str(start)},
                "nodes": said[start:],
            },
        }
        return httpx.Response(200, json={"data": {"repository": {"pullRequest": node}}})

    def _graphql(self, body: dict[str, Any]) -> httpx.Response:
        v = body["variables"]
        if "number" not in v:
            return self._exist(v)
        parent = "pullRequest" if "pullRequest(number" in body["query"] else "issue"
        if parent == "pullRequest" and "before" not in v:
            return self._pull(v)
        name = f"{v['owner']}/{v['name']}"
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
        return httpx.Response(200, json={"data": {"repository": {parent: {"comments": comments}}}})
