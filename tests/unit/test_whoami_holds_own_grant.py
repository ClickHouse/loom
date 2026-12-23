"""whoami's `holds_own_grant`: for a trusted caller acting for a subject, whether that
subject holds a grant of its own within the caller's ceiling. A grant through a group,
everyone or the public principal is not the subject's own; the answer names no group and
no grant. A read that fails answers null, never true; the acted-for check beside it reads
the subject's grant map too, and answers 503 when that map cannot be read."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

import server.auth.revocation as rev
from server.auth import gateway, routes, sharing
from server.auth.jwt import mint_token
from server.core import grant_cache
from server.operations.base import grant_rank
from server.settings import settings

VIEWER = grant_rank("viewer")
# Each subject's own grant map, as grant_cache folds its spellings into it.
MAPS: dict[str, dict[str, int]] = {
    "ada@example.com": {"support": VIEWER, "": VIEWER},
    "bob@example.com": {"col-handbook": grant_rank("writer")},
    # Held only through a group, everyone or a public grant: nothing of their own.
    "cyd@example.com": {},
    "group:staff": {"support": VIEWER},
    "everyone": {"support": VIEWER},
    # A tied public row ranks 0 for anyone but the public principal.
    "dee@example.com": {"support": 0},
}


@pytest.fixture(autouse=True)
def grants(monkeypatch: pytest.MonkeyPatch) -> None:
    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks=dict(MAPS.get(subject, {})))

    async def tree(org: str) -> sharing.Tree:
        return sharing.Tree(parent={"col-handbook": "", "col-handbook-hr": "col-handbook"})

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(sharing, "tree", tree)
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "sa:chat")


@pytest.mark.parametrize(
    ("subject", "ceiling", "held"),
    [
        ("ada@example.com", ["support"], True),
        ("ada@example.com", ["billing"], False),
        ("ada@example.com", ["*"], True),
        # A grant on a collection counts on each collection below it.
        ("bob@example.com", ["col-handbook-hr"], True),
        ("bob@example.com", ["col-other"], False),
        ("cyd@example.com", ["support"], False),
        ("cyd@example.com", ["*"], False),
        ("dee@example.com", ["support"], False),
    ],
)
async def test_only_a_grant_of_the_subjects_own_counts(
    subject: str, ceiling: list[str], held: bool
) -> None:
    assert await sharing.holds_own_grant("acme", subject, ceiling) is held


def _whoami(subject: str, acting_for: str | None, namespaces: list[str]) -> dict[str, Any]:
    app = FastAPI()
    routes.attach(app)
    token = mint_token(subject=subject, org="acme", namespaces=namespaces, roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}"}
    if acting_for is not None:
        headers["X-Loom-On-Behalf-Of"] = acting_for
    r = TestClient(app).get("/v1/whoami", headers=headers)
    assert r.status_code == 200, r.text
    return dict(r.json())


def test_a_trusted_caller_learns_whether_the_person_holds_a_grant_and_nothing_more() -> None:
    body = _whoami("sa:chat", "ada@example.com", ["support"])
    assert body["holds_own_grant"] is True and body["effective_subject"] == "ada@example.com"
    assert "groups" not in body and "acting_for" not in body
    assert _whoami("sa:chat", "cyd@example.com", ["support"])["holds_own_grant"] is False


def test_no_header_or_a_caller_that_is_not_trusted_gets_no_answer() -> None:
    assert "holds_own_grant" not in _whoami("sa:chat", None, ["support"])
    assert "holds_own_grant" not in _whoami("sa:other", "ada@example.com", ["support"])


def test_a_collection_tree_that_cannot_be_read_answers_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bob's grant is on `col-handbook`, so a ceiling of `col-handbook-hr` needs the tree,
    which the acted-for check does not read."""

    async def broken(org: str) -> sharing.Tree:
        raise RuntimeError("the collections cannot be read")

    monkeypatch.setattr(sharing, "tree", broken)
    assert _whoami("sa:chat", "bob@example.com", ["col-handbook-hr"])["holds_own_grant"] is None


def test_a_grant_read_that_fails_answers_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """The acted-for check reads the subject's spellings from the same grant map: an
    unread map is no answer, never null beside an active subject."""

    async def broken(org: str, subject: str) -> grant_cache.GrantMap:
        raise RuntimeError("the grants cannot be read")

    monkeypatch.setattr(grant_cache, "grant_map", broken)
    app = FastAPI()
    routes.attach(app)
    token = mint_token(subject="sa:chat", org="acme", namespaces=["support"], roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": "ada@example.com"}
    r = TestClient(app).get("/v1/whoami", headers=headers)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "AUTH_UNAVAILABLE"


def test_the_acting_for_header_is_resolved_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    resolve = gateway.effective_auth

    def spy(auth: Any, on_behalf_of: str) -> Any:
        calls.append(on_behalf_of)
        return resolve(auth, on_behalf_of)

    monkeypatch.setattr(routes, "effective_auth", spy)
    _whoami("sa:chat", "ada@example.com", ["support"])
    assert calls == ["ada@example.com"]
