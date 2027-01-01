"""A project tracker's GraphQL API for the tests of the team and workspace turn and of a
fresh read of its copies: teams, issues with their comments and their history, and the
other data sets,
answered from memory through a mock transport, and its token endpoint, which mints an
app's read-only tokens. Every team, issue, comment, node and token is made up by the test
that adds it."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest

from server.clients import linear

ORG_ID = "9a8b7c6d-0000-4000-8000-000000000000"
_OP = re.compile(r"query\s+(\w+)")
# The connection each data set's queries read.
_ROOTS = {
    "projects": "projects",
    "projectUpdates": "project_updates",
    "documents": "documents",
    "customerNeeds": "customer_requests",
}


def at(minute: int) -> str:
    """A stamp `minute` minutes into the first day of 2026, as the tracker writes them."""
    return f"2026-01-01T{minute // 60:02d}:{minute % 60:02d}:00.000Z"


def uid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _not_found() -> httpx.Response:
    error = {"message": "Entity not found", "extensions": {"type": "invalid input"}}
    return httpx.Response(400, json={"errors": [error], "data": None})


class FakeTracker:
    """The tracker as the API answers it, as many nodes to a page as a request asks."""

    def __init__(self) -> None:
        self.teams: dict[str, dict[str, Any]] = {}
        self.issues: dict[str, dict[str, Any]] = {}
        self.comments: dict[str, list[dict[str, Any]]] = {}  # issue id -> its comments
        # issue id -> its history nodes, oldest first; the API lists them newest first.
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.members: dict[str, list[dict[str, Any]]] = {}  # team id -> its members
        self.sets: dict[str, dict[str, dict[str, Any]]] = {d: {} for d in _ROOTS.values()}
        self.requests: list[dict[str, Any]] = []
        # Answers that override the fake's, by operation name: a response or a callable,
        # which may hand the request on to `default`.
        self.answers: dict[str, Any] = {}
        # Nodes to a page, whatever a request asks; None: as many as it asks.
        self.page_size: int | None = None
        self.mints = 0  # the token requests answered
        self.mint_status = 200  # what the token endpoint answers; past 200 it refuses

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeTracker:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.answer))
        monkeypatch.setattr(linear, "get_client", lambda: client)
        return self

    # What a test adds.
    def team(self, n: int, key: str, *, visibility: str = "public", archived: bool = False) -> str:
        team_id = uid(9000 + n)
        self.teams[team_id] = {
            "id": team_id,
            "key": key,
            "name": f"Team {key}",
            "visibility": visibility,
            "archivedAt": at(1) if archived else None,
        }
        return team_id

    def issue(self, n: int, team_id: str, *, updated: int, **kw: Any) -> str:
        issue_id = uid(n)
        team = self.teams[team_id]
        self.issues[issue_id] = {
            "id": issue_id,
            "identifier": f"{team['key']}-{n}",
            "title": kw.pop("title", f"Issue {n}"),
            "description": kw.pop("description", f"What issue {n} is about."),
            "priorityLabel": "High",
            "url": f"https://tracker.example.com/acme/issue/{team['key']}-{n}",
            "createdAt": at(0),
            "updatedAt": at(updated),
            "archivedAt": None,
            "trashed": False,
            "team": {k: team[k] for k in ("id", "key", "name", "visibility")},
            "state": {"name": "In Progress", "type": "started"},
            "project": None,
            "creator": {"id": uid(500 + n), "displayName": f"Person {n}", "app": False},
            "botActor": None,
            "assignee": None,
            "labels": {"nodes": [{"name": "bug"}]},
            **kw,
        }
        self.comments.setdefault(issue_id, [])
        return issue_id

    def comment(self, issue_n: int, n: int, *, updated: int, body: str = "") -> None:
        self.comments[uid(issue_n)].append(
            {
                "id": uid(7000 + n),
                "body": body or f"Comment {n}.",
                "url": f"https://tracker.example.com/acme/comment/{n}",
                "createdAt": at(updated),
                "updatedAt": at(updated),
                "archivedAt": None,
                "user": {"id": uid(600 + n), "displayName": f"Commenter {n}", "app": False},
                "botActor": None,
            }
        )

    def change(self, issue_n: int, *, minute: int, by: int = 1, **changed: Any) -> None:
        """One history node of the issue, by `Person <by>`, after its earlier ones; each
        field it changed in `changed` as the API names it (`fromState`, `toAssignee`)."""
        nodes = self.history.setdefault(uid(issue_n), [])
        nodes.append(
            {
                "id": uid(8_000_000 + issue_n * 1000 + len(nodes)),
                "createdAt": at(minute),
                "actor": {"id": uid(500 + by), "displayName": f"Person {by}", "app": False},
                "botActor": None,
                **changed,
            }
        )

    def member(self, team_id: str, n: int, *, active: bool = True) -> str:
        """A member of the team, `person<n>@example.com`; answers the email."""
        email = f"person{n}@example.com"
        entry = {"id": uid(3000 + n), "email": email, "active": active}
        self.members.setdefault(team_id, []).append(entry)
        return email

    def node(self, data_set: str, n: int, *, updated: int, **kw: Any) -> str:
        """A node of `data_set`; `teams`, when given, names the teams that reach it (a
        data set's scope filter), every team when not."""
        node_id = uid(8000 + n)
        self.sets[data_set][node_id] = {
            "id": node_id,
            "name": f"Node {n}",
            "title": f"Node {n}",
            "body": f"What node {n} says.",
            "url": f"https://tracker.example.com/acme/{data_set}/{n}",
            "createdAt": at(0),
            "updatedAt": at(updated),
            "archivedAt": None,
            **kw,
        }
        return node_id

    def ops(self, name: str) -> list[dict[str, Any]]:
        return [r["variables"] for r in self.requests if r["op"] == name]

    # The API.
    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            self.mints += 1
            if self.mint_status != 200:
                return httpx.Response(self.mint_status, json={"error": "invalid_client"})
            token = {"access_token": f"app-token-{self.mints}", "expires_in": 2_591_999}
            return httpx.Response(200, json={**token, "scope": "read"})
        body = json.loads(request.content)
        found = _OP.search(body["query"])
        op = found[1] if found else "Organization"
        variables = body.get("variables") or {}
        authorization = request.headers.get("authorization", "")
        self.requests.append({"op": op, "variables": variables, "authorization": authorization})
        if op in self.answers:
            answer = self.answers[op]
            return answer(request) if callable(answer) else answer
        return self.default(request)

    def default(self, request: httpx.Request) -> httpx.Response:
        """The fake's own answer, whatever `answers` says."""
        body = json.loads(request.content)
        found = _OP.search(body["query"])
        op = found[1] if found else "Organization"
        variables = body.get("variables") or {}
        if op == "Organization":
            return self._data({"organization": {"id": ORG_ID}})
        if op == "Teams":
            ids = ((variables.get("filter") or {}).get("id") or {}).get("in")
            teams = [t for i, t in self.teams.items() if ids is None or i in ids]
            return self._page("teams", teams, variables)
        if op == "TeamsByKey":
            archived = "includeArchived: true" in body["query"]
            teams = [
                t
                for t in self.teams.values()
                if t["key"] in variables["keys"] and (archived or not t["archivedAt"])
            ]
            return self._data({"teams": {"nodes": teams}})
        if op in ("IssueStream", "IssueTeams"):
            issues = [
                self._live(i)
                for i in self.issues.values()
                if self._issue_matches(i, variables["filter"])
            ]
            return self._page("issues", self._newest(issues), variables)
        if op == "CommentStream":
            return self._page("comments", self._comment_nodes(variables["filter"]), variables)
        if op == "CommentIds":
            live = [n for n in self._comment_nodes(variables["filter"]) if not n["archivedAt"]]
            return self._page("comments", live, variables)
        if op == "TeamMembers":
            if variables["id"] not in self.teams:
                return _not_found()
            page = self._page("members", self.members.get(variables["id"], []), variables)
            return self._data({"team": json.loads(page.content)["data"]})
        if op == "IssueComments":
            if variables["id"] not in self.issues:
                return _not_found()
            comments = self.comments.get(variables["id"], [])
            issue = json.loads(self._page("comments", comments, variables).content)["data"]
            if variables.get("history"):
                newest = list(reversed(self.history.get(variables["id"], [])))
                first = {"first": variables["first"]}
                issue |= json.loads(self._page("history", newest, first).content)["data"]
            return self._data({"issue": issue})
        if op in ("IssueHistory", "IssueHistoryOldest"):
            if variables["id"] not in self.issues:
                return _not_found()
            newest = list(reversed(self.history.get(variables["id"], [])))
            if op == "IssueHistoryOldest":
                info = {"hasNextPage": False, "endCursor": None}
                page = {"nodes": newest[-int(variables["last"]) :], "pageInfo": info}
                return self._data({"issue": {"history": page}})
            page = self._page("history", newest, variables)
            return self._data({"issue": json.loads(page.content)["data"]})
        if op == "IssueIds":
            issues = [i for i in self.issues.values() if i["team"]["id"] == variables["team"]]
            return self._page("issues", issues, variables)
        if op == "IssueState":
            issue = self.issues.get(variables["id"])
            if issue is None:
                return _not_found()
            newest = self._newest(self.comments.get(issue["id"], []))[:1]
            latest = {"nodes": [{"updatedAt": c["updatedAt"]} for c in newest]}
            return self._data({"issue": {**self._live(issue), "comments": latest}})
        if op in ("SetStream", "SetIds"):
            root = re.match(r"\s*(\w+)\(", body["query"].split("{", 1)[1])
            data_set = _ROOTS[root[1]] if root else ""
            nodes = [n for n in self.sets[data_set].values() if _set_matches(n, variables)]
            return self._page(root[1] if root else "", self._newest(nodes), variables)
        if op == "Document":
            node = self.sets["documents"].get(variables["id"])
            if node is None:
                return _not_found()
            return self._data({"document": {**node, "content": f"# {node['title']}\n\nBody."}})
        if op == "DocumentState":
            node = self.sets["documents"].get(variables["id"])
            return _not_found() if node is None else self._data({"document": node})
        if op == "DocumentReach":
            node = self.sets["documents"].get(variables["id"])
            return _not_found() if node is None else self._data({"document": self._reach(node)})
        return httpx.Response(400)

    def _reach(self, node: dict[str, Any]) -> dict[str, Any]:
        """A document as its reach read answers it: its project, when it has one, with the
        teams that reach it (every team when its node names none), each with its
        visibility as the team now has it."""
        project = node.get("project")
        if not isinstance(project, dict):
            return node
        reached = node.get("teams")
        teams = [t for i, t in self.teams.items() if reached is None or i in reached]
        nodes = [{"id": t["id"], "visibility": t["visibility"]} for t in teams]
        page = {"nodes": nodes, "pageInfo": {"hasNextPage": False}}
        return {**node, "project": {**project, "teams": page}}

    def _live(self, issue: dict[str, Any]) -> dict[str, Any]:
        """An issue with its team's visibility as the team now has it."""
        team = self.teams.get(issue["team"]["id"])
        if team is None:
            return issue
        return {**issue, "team": {**issue["team"], "visibility": team["visibility"]}}

    def _issue_matches(self, issue: dict[str, Any], filter: dict[str, Any]) -> bool:
        if ids := (filter.get("id") or {}).get("in"):
            return issue["id"] in ids
        teams = (filter.get("team") or {}).get("id") or {}
        if "in" in teams and issue["team"]["id"] not in teams["in"]:
            return False
        if "nin" in teams and issue["team"]["id"] in teams["nin"]:
            return False
        return _since_matches(issue, {"filter": filter})

    def _comment_nodes(self, filter: dict[str, Any]) -> list[dict[str, Any]]:
        issue = filter.get("issue") or {}
        ids = (issue.get("id") or {}).get("in")
        teams = ((issue.get("team") or {}).get("id") or {}).get("in")
        since = ((filter.get("updatedAt") or {}).get("gt")) or ""
        nodes = [
            {**c, "issue": {"id": issue_id, "team": {"id": self.issues[issue_id]["team"]["id"]}}}
            for issue_id, comments in self.comments.items()
            for c in comments
            if issue_id in self.issues
            and (ids is None or issue_id in ids)
            and (teams is None or self.issues[issue_id]["team"]["id"] in teams)
            and c["updatedAt"] > since
        ]
        return self._newest(nodes)

    @staticmethod
    def _newest(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(nodes, key=lambda n: n["updatedAt"], reverse=True)

    def _page(self, root: str, nodes: list[dict[str, Any]], variables: dict[str, Any]) -> Any:
        start = int(variables.get("after") or 0)
        size = self.page_size or int(variables.get("first") or linear.PAGE_SIZE)
        more = start + size < len(nodes)
        info = {"hasNextPage": more, "endCursor": str(start + size) if more else None}
        return self._data({root: {"nodes": nodes[start : start + size], "pageInfo": info}})

    @staticmethod
    def _data(data: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json={"data": data})


def _since_matches(node: dict[str, Any], variables: dict[str, Any]) -> bool:
    filter = variables.get("filter") or {}
    if ids := (filter.get("id") or {}).get("in"):
        return node["id"] in ids
    since = ((filter.get("updatedAt") or {}).get("gt")) or ""
    return node["updatedAt"] > since


def _scope_teams(clause: Any, *, top: bool = True) -> set[str]:
    """The team ids a data set filter's scope names, at any depth below its top level."""
    found: set[str] = set()
    if isinstance(clause, list):
        for part in clause:
            found |= _scope_teams(part, top=False)
    elif isinstance(clause, dict):
        for key, value in clause.items():
            if key == "id" and not top and isinstance(value, dict):
                found.update(value.get("in") or ())
            elif key not in ("id", "updatedAt") or not top:
                found |= _scope_teams(value, top=False)
    return found


def _set_matches(node: dict[str, Any], variables: dict[str, Any]) -> bool:
    """Whether a data set's node is in a request's filter: its ids or changes since, and
    the teams its scope names, when it names any."""
    teams = _scope_teams(variables.get("filter") or {})
    reached = node.get("teams")
    in_scope = not teams or reached is None or bool(teams & set(reached))
    return in_scope and _since_matches(node, variables)
