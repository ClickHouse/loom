"""The user directories a person preview reads under the person's emails, over fakes of the
code-host, tracker and wiki clients: the account each kind's directory holds, in the form a
request gives it, with its login or name; a refused, failed or late read answered unread,
never as no account; one read per kind and credential the sources share; and the three
client calls' own answers (SSO identities, accounts by email, a wiki's user list). Offline.
"""

from __future__ import annotations

import asyncio
import dataclasses
import math
import time
from collections.abc import Iterator
from types import MappingProxyType
from typing import Any

import pytest

from server.clients import github_issues, linear, notion
from server.clients._vendor import CredentialRefused, VendorError
from server.knowledge.app import person_directory, source_draw, source_sync_github
from server.knowledge.app.person_directory import Account, Directory
from server.knowledge.domain.discussion import USER_ID_KINDS
from server.knowledge.domain.sources import KnowledgeSource

ORG = "acme"
ANA_UID = "a0000001-aaaa-4aaa-8aaa-000000000001"
BEN_UID = "b0000002-bbbb-4bbb-8bbb-000000000002"
EMAIL = "ana@acme.com"
REPOSITORY = {"type": "repository", "id": "acme-co/api", "owner": "Acme-Co"}


def _source(name: str, kind: str, ns: str = "eng", **kw: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG, namespace=ns, name=name, kind=kind, source_id=f"src-{ns}-{name}", **kw
    )


def _installation(**permissions: str) -> github_issues.Installation:
    granted = {"issues": "read", "metadata": "read", **permissions}
    return github_issues.Installation("ghs-1", 7, "42", MappingProxyType(granted))


def _person(ident: str, email: str | None, name: str = "Ana R") -> dict[str, Any]:
    person = {} if email is None else {"email": email}
    return {"object": "user", "id": ident, "type": "person", "name": name, "person": person}


@dataclasses.dataclass
class Upstream:
    """What each kind's directory holds and how it answers, and every call it took."""

    # (owner, email) -> [(user id, login)] the code host's SSO ties to the email
    sso: dict[tuple[str, str], list[tuple[int, str]]] = dataclasses.field(default_factory=dict)
    tracker: dict[str, tuple[str, str]] = dataclasses.field(default_factory=dict)
    wiki_pages: list[list[dict[str, Any]]] = dataclasses.field(default_factory=list)
    fail: dict[str, Exception] = dataclasses.field(default_factory=dict)  # kind -> its error
    calls: list[tuple[str, Any]] = dataclasses.field(default_factory=list)
    credentials: dict[str, str] = dataclasses.field(default_factory=dict)  # source id -> it


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[Upstream]:
    up = Upstream()

    def failing(kind: str) -> None:
        if kind in up.fail:
            raise up.fail[kind]

    async def installation(app: Any) -> github_issues.Installation:
        up.calls.append(("github", "installation"))
        failing("github")
        return _installation(members="read")

    async def sso_members(
        inst: github_issues.Installation, owner: str, emails: Any
    ) -> list[tuple[int, str]]:
        up.calls.append(("github", (owner, list(emails))))
        return sorted({m for e in emails for m in up.sso.get((owner, e), [])})

    async def users_by_email(credential: str, emails: Any) -> list[tuple[str, str]]:
        up.calls.append(("linear", (credential, list(emails))))
        failing("linear")
        return [up.tracker[e] for e in emails if e in up.tracker]

    async def users(token: str, *, cursor: str = "") -> notion.ResultPage:
        up.calls.append(("notion", cursor))
        failing("notion")
        at = int(cursor or 0)
        after = str(at + 1) if at + 1 < len(up.wiki_pages) else ""
        return notion.ResultPage(up.wiki_pages[at] if up.wiki_pages else [], after, False)

    monkeypatch.setattr(source_sync_github, "application", lambda credential: credential)
    monkeypatch.setattr(github_issues, "installation", installation)
    monkeypatch.setattr(github_issues, "sso_members", sso_members)
    monkeypatch.setattr(linear, "users_by_email", users_by_email)
    monkeypatch.setattr(notion, "users", users)
    monkeypatch.setattr(
        person_directory,
        "credential_of",
        lambda src, warn=True: up.credentials.get(src.source_id, "key-1"),
    )
    yield up


async def _lookup(*sources: KnowledgeSource, deadline: float = math.inf) -> Directory:
    return await person_directory.lookup(sources, [" Ana@Acme.com "], deadline=deadline)


# ============================================================
# Each kind's directory
# ============================================================


@pytest.mark.parametrize(
    ("kind", "found"),
    [
        ("github", Account("github", "id:4242", "ana-r")),
        ("linear", Account("linear", ANA_UID, "Ana R")),
        ("notion", Account("notion", ANA_UID, "Ana R")),
    ],
)
async def test_each_kind_s_directory_answers_the_account_under_the_email(
    upstream: Upstream, kind: str, found: Account
) -> None:
    """Fails when a kind whose items key their authors by a user id reads no directory, or
    answers its account in another form than a request gives it (GitHub's `id:<n>`)."""
    assert kind in USER_ID_KINDS
    upstream.sso[("acme-co", EMAIL)] = [(4242, "ana-r")]
    upstream.tracker[EMAIL] = (ANA_UID, "Ana R")
    upstream.wiki_pages = [[_person(BEN_UID, "ben@acme.com", "Ben"), _person(ANA_UID, EMAIL)]]
    src = _source("Work", kind, items=[REPOSITORY])
    out = await _lookup(src)
    assert out == Directory({("eng", "Work"): (found,)})


@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("github", github_issues.MissingPermission(("members:read",))),
        ("github", CredentialRefused("github installation: http_401", status=401)),
        ("linear", linear.CredentialRefused("users by email", "credential_refused", status=401)),
        ("linear", linear.TooLarge("users by email", "too_many_accounts")),
        ("notion", CredentialRefused("users: http_403", status=403)),
        ("notion", VendorError("users: http_502", status=502)),
    ],
)
async def test_a_refused_or_failed_read_is_unread_never_no_account(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch, kind: str, error: Exception
) -> None:
    """Fails when a directory that could not be read answers as one that holds no account:
    the preview would say the person has none there, and the erasure leave their items."""
    if isinstance(error, github_issues.MissingPermission):

        async def sso_members(*_: Any) -> list[tuple[int, str]]:
            raise error

        monkeypatch.setattr(github_issues, "sso_members", sso_members)
    else:
        upstream.fail[kind] = error
    out = await _lookup(_source("Work", kind, items=[REPOSITORY]))
    assert out == Directory({}, frozenset({("eng", "Work")}))


async def test_sources_sharing_a_credential_are_read_once_on_the_first_unpaused_budget(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each source holding one tracker key asks the same directory again, or a
    paused source's budget is spent while another holds the key: the answer is each
    source's."""
    drawn: list[str] = []
    live_scope = source_draw.live_scope

    def scope(src: KnowledgeSource, **kw: Any) -> Any:
        drawn.append(src.source_id)
        return live_scope(src, **kw)

    monkeypatch.setattr(source_draw, "live_scope", scope)
    upstream.tracker[EMAIL] = (ANA_UID, "Ana R")
    paused = _source("Alpha", "linear", ns="eng", paused=True)
    ops = _source("Tracker", "linear", ns="ops")
    other = _source("Other", "linear", ns="ops")
    upstream.credentials[other.source_id] = "key-2"
    out = await _lookup(paused, ops, other)
    account = (Account("linear", ANA_UID, "Ana R"),)
    assert out.found == {
        ("eng", "Alpha"): account,
        ("ops", "Tracker"): account,
        ("ops", "Other"): account,
    }
    assert sorted(c for k, c in upstream.calls if k == "linear") == [
        ("key-1", [EMAIL]),
        ("key-2", [EMAIL]),
    ]
    assert sorted(drawn) == [other.source_id, ops.source_id]


async def test_a_source_whose_credential_does_not_open_is_unread_and_asks_nothing(
    upstream: Upstream,
) -> None:
    """A connected source's directory is never read with its owner's account."""
    src = _source("Mine", "notion", credential_mode="connected")
    upstream.credentials[src.source_id] = ""
    out = await _lookup(src, _source("Chat", "slack"))
    assert out == Directory({}, frozenset({("eng", "Mine")}))
    assert upstream.calls == []


async def test_no_email_asks_no_directory(upstream: Upstream) -> None:
    out = await person_directory.lookup([_source("Work", "linear")], [" "], deadline=math.inf)
    assert out == Directory() and upstream.calls == []


async def test_a_read_past_the_deadline_is_unread_and_asks_nothing(upstream: Upstream) -> None:
    out = await _lookup(_source("Work", "linear"), deadline=time.monotonic() - 1)
    assert out.unread == {("eng", "Work")} and upstream.calls == []


async def test_a_read_not_answered_by_the_deadline_ends_unread(
    upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a directory call already running goes on past the lookups' deadline."""

    async def slow(credential: str, emails: Any) -> list[tuple[str, str]]:
        await asyncio.sleep(30)
        return [(ANA_UID, "Ana R")]

    monkeypatch.setattr(linear, "users_by_email", slow)
    started = time.monotonic()
    out = await _lookup(_source("Work", "linear"), deadline=started + 0.05)
    assert time.monotonic() - started < 5
    assert out == Directory({}, frozenset({("eng", "Work")}))


async def test_a_wiki_list_is_read_until_every_email_is_found(upstream: Upstream) -> None:
    """Fails when the list is read past the page that names every email (spending the
    source's budget), or a person on a later page is missed."""
    upstream.wiki_pages = [
        [_person(BEN_UID, "ben@acme.com", "Ben")],
        [{"object": "user", "id": "c0", "type": "bot", "bot": {}}, _person(ANA_UID, EMAIL)],
        [_person("d0", "dee@acme.com", "Dee")],
    ]
    out = await _lookup(_source("Wiki", "notion"))
    assert out.found == {("eng", "Wiki"): (Account("notion", ANA_UID, "Ana R"),)}
    assert [c for k, c in upstream.calls if k == "notion"] == ["", "1"]


@pytest.mark.parametrize("pages", [1, person_directory.WIKI_USER_PAGES + 1])
async def test_a_wiki_list_without_emails_or_past_its_pages_is_unread(
    upstream: Upstream, pages: int
) -> None:
    """Fails when a list whose people carry no email (an integration that may not read
    them), or one longer than a lookup reads, answers as holding no account."""
    no_email = pages == 1
    page = [_person(BEN_UID, None if no_email else "ben@acme.com", "Ben")]
    upstream.wiki_pages = [page] * pages
    out = await _lookup(_source("Wiki", "notion"))
    assert out == Directory({}, frozenset({("eng", "Wiki")}))


# ============================================================
# The client calls
# ============================================================


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The code host's GraphQL answer (`answer`) and each body sent."""
    seen: dict[str, Any] = {"bodies": [], "answer": {}}

    async def send(
        method: str, url: str, token: str, method_class: str, what: str, **kw: Any
    ) -> tuple[Any, Any]:
        seen["bodies"].append(kw["body"])
        return seen["answer"], {}

    monkeypatch.setattr(github_issues, "_send", send)
    return seen


def _identity(name_id: str, emails: list[str], user: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "samlIdentity": {"nameId": name_id, "emails": [{"value": e} for e in emails]},
        "user": user,
    }


async def test_sso_members_answers_each_identity_that_names_an_email(sent: dict[str, Any]) -> None:
    """Fails when an identity the NameID filter answered is taken though it names neither
    email, one with no GitHub account linked is taken, or an email is written into the
    query's text rather than sent as a variable."""
    sent["answer"] = {
        "data": {
            "repositoryOwner": {
                "samlIdentityProvider": {
                    "e0": {
                        "nodes": [
                            _identity("ANA@acme.com", [], {"login": "ana-r", "databaseId": 4242}),
                            _identity("ana@acme.com.au", [], {"login": "x", "databaseId": 1}),
                            _identity("ana@acme.com", [], None),
                        ]
                    },
                    "e1": {
                        "nodes": [
                            _identity("ar", ["ana.ruiz@acme.com"], {"login": "ar", "databaseId": 9})
                        ]
                    },
                }
            }
        }
    }
    emails = ["ana@acme.com", "ana.ruiz@acme.com"]
    out = await github_issues.sso_members(_installation(members="read"), "acme-co", emails)
    assert out == [(9, "ar"), (4242, "ana-r")]
    [body] = sent["bodies"]
    assert body["variables"] == {"owner": "acme-co", "e0": emails[0], "e1": emails[1]}
    assert "acme" not in body["query"]


async def test_sso_members_needs_the_members_read_and_reads_none_without_sso(
    sent: dict[str, Any],
) -> None:
    """Fails when an installation without read access to members is asked (GitHub would
    answer it nothing, which reads as no account), or an owner without SAML single sign-on
    is refused rather than holding none."""
    with pytest.raises(github_issues.MissingPermission):
        await github_issues.sso_members(_installation(), "acme-co", [EMAIL])
    assert sent["bodies"] == []
    inst = _installation(members="read")
    for owner in ({"samlIdentityProvider": None}, {}, None):
        sent["answer"] = {"data": {"repositoryOwner": owner}}
        assert await github_issues.sso_members(inst, "acme-co", [EMAIL]) == []
    sent["answer"] = {"data": {"repositoryOwner": None}, "errors": [{"type": "FORBIDDEN"}]}
    with pytest.raises(VendorError):
        await github_issues.sso_members(inst, "acme-co", [EMAIL])


async def test_users_by_email_reads_the_accounts_of_the_emails_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a disabled account is left out (a departed person's is the one an erasure
    looks for), an account of another email is taken, or more accounts than one request
    reads answer as all of them."""
    asked: list[tuple[str, dict[str, Any]]] = []
    answer: dict[str, Any] = {}

    async def graphql(
        api_key: str, query: str, variables: dict[str, Any], *_: Any, **__: Any
    ) -> dict[str, Any]:
        asked.append((query, variables))
        return answer

    monkeypatch.setattr(linear, "graphql", graphql)
    answer["users"] = {
        "nodes": [
            {"id": ANA_UID, "email": "Ana@Acme.com", "displayName": "ana"},
            {"id": BEN_UID, "email": "ben@acme.com", "displayName": "ben"},
            {"id": "not-an-id", "email": EMAIL, "displayName": "x"},
        ],
        "pageInfo": {"hasNextPage": False},
    }
    assert await linear.users_by_email("key-1", [EMAIL]) == [(ANA_UID, "ana")]
    [(query, variables)] = asked
    assert "includeDisabled: true" in query
    assert variables["filter"] == {"or": [{"email": {"eqIgnoreCase": EMAIL}}]}
    answer["users"]["pageInfo"]["hasNextPage"] = True
    with pytest.raises(linear.TooLarge):
        await linear.users_by_email("key-1", [EMAIL])


async def test_a_wiki_users_page_lists_users_from_its_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, str, Any]] = []

    async def call(method: str, path: str, token: str, what: str, **kw: Any) -> dict[str, Any]:
        asked.append((method, path, kw.get("params")))
        return {
            "results": [_person(ANA_UID, EMAIL), {"object": "page", "id": "p"}],
            "has_more": True,
            "next_cursor": "c2",
        }

    monkeypatch.setattr(notion, "_call", call)
    page = await notion.users("tok", cursor="c1")
    assert [u["id"] for u in page.results] == [ANA_UID]
    assert (page.next_cursor, page.incomplete) == ("c2", False)
    assert asked == [("GET", "/users", {"page_size": 100, "start_cursor": "c1"})]
