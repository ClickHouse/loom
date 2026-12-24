"""What an MCP client that says nothing of where it works is told: at `initialize`, before
an answer from a repository that nobody named, and in the refusal of a call that has none.
A connection that names its checkout reads as it does without these sentences."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import tests.unit.test_code_answers_mcp as answers
from server.auth import authz, tenancy
from server.auth.bot_flags import BotFlags
from server.auth.jwt import mint_token, verify_token
from server.code.app import common, source
from server.code.app.repo_scope import (
    namespace_repo_tag,
    repo_namespace_in_scope,
    session_repo_tag,
)
from server.code.app.repos import known_readable_namespaces
from server.code.domain.scope import current_code_scope, set_code_scope
from server.core import org_registry
from server.core.errors import BackendUnavailableError
from server.memory.domain.request_repo import set_request_client, set_request_repo
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import code_answers, mcp, mcp_primer
from tests.unit._mcp_request import handle_request
from tests.unit.code_fixtures import configure_repositories, repo_config
from tests.unit.principals import acting_as
from tests.unit.single_user import serve
from tests.unit.test_code_answers_mcp import APP, MAIN, ORG, SEARCH, UNKNOWN_TAG
from tests.unit.test_code_answers_mcp import ledger as ledger  # the fixture
from tests.unit.test_code_answers_mcp import needles as needles  # the fixture

ELSEWHERE = (
    "If your checkout is another one, these paths and lines are not in your files: use grep "
    "and Read."
)
FROM_APP = f"From `acme/app`, the only repository you can read here. {ELSEWHERE}"
FROM_MAIN = f"From `acme/main`, this server's default repository. {ELSEWHERE}"
BIND = (
    "Tell the user: to bind this client to a repository, set the header "
    "`X-Loom-Code-Scope: acme/code-app` in the project's own MCP config, not in a user-wide "
    "one."
)
NEXT = dataclasses.replace(answers._entry(APP), namespace="code-app-next", git_branch="next")

# The callers whose answers reach an audience: a token bound to one, and a bot that has to
# name one on each call.
FOR_AN_AUDIENCE: tuple[dict[str, Any], ...] = (
    {"aud_principal": "everyone"},
    {"is_service_account": True, "bot_flags": BotFlags(require_audience=True)},
)

UNREAD = BackendUnavailableError("down", operation="tenancy")


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    """The labels of each connection counted."""
    labels: list[dict[str, str]] = []

    class Counter:
        def add(self, n: int, attributes: dict[str, str]) -> None:
            assert n == 1
            labels.append(attributes)

    monkeypatch.setattr(common, "_CONNECTIONS_COUNTER", Counter())
    return labels


def _without(monkeypatch: pytest.MonkeyPatch, *reads: str, **connection: Any) -> str:
    """The instructions of a connection of which nothing is looked up."""

    async def silent(*_: Any) -> tuple[str, str]:
        return "", ""

    with monkeypatch.context() as patched:
        patched.setattr(mcp, "_code_connection", silent)
        return _initialize(*reads, **connection)


def _initialize(
    *reads: str,
    method: str = "initialize",
    toolset: str = "coding",
    profile: str | None = None,
    scope: str = "",
    tag: str = "",
    client: str = "",
    client_name: str = "Cursor",
    caller: dict[str, Any] | None = None,
) -> str:
    """The instructions a caller whose token names `reads` (no token for none), with the
    fields `caller`, gets."""

    async def run() -> dict[str, Any] | None:
        set_code_scope(scope and f"{ORG}/{scope}")
        set_request_repo(tag)
        set_request_client(client)
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
        auth = verify_token(answers._token(*reads)) if reads else None
        auth = dataclasses.replace(auth, **caller) if auth and caller else auth
        return await handle_request(
            request,
            auth,
            client_name,
            schema_profile=profile,
            toolset=toolset,
            headers={"x-loom-client": client},
        )

    answer = asyncio.run(run())
    assert answer is not None
    return str(answer["result"]["instructions"])


# ---- at `initialize`


def test_a_caller_of_one_repository_is_told_which_one_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = (
        "Code tools answer from `acme/app`, the only repository you can read here. If your "
        "checkout is another one, use grep and Read. Put the tag "
        f"`{namespace_repo_tag(ORG, APP)}` on memories about its code."
    )
    told = _initialize(APP)
    assert told.count(said) == 1
    assert told.replace(f"\n\n{said}", "") == _without(monkeypatch, APP)
    assert said in _initialize(APP, method="server/discover")


def test_a_caller_of_several_is_told_that_nothing_is_bound_and_three_of_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The branches of one are one, an entry with no id has no tag, and the rest of the
    repositories are neither named nor counted."""
    api = answers._entry("code-api")
    notes = repo_config(org=ORG, namespace="code-about", repo="about")
    configure_repositories(monkeypatch, *answers.ENTRIES, api, NEXT, notes)
    told = _initialize(MAIN, APP, NEXT.namespace, "code-about", "code-api")
    api_tag, app_tag = namespace_repo_tag(ORG, "code-api"), namespace_repo_tag(ORG, APP)
    assert (
        "\n\nThis connection is not bound to a repository, so Loom cannot tell which one you "
        "are in. You can read `about` (namespace `code-about`), `acme/api` (namespace "
        f"`code-api`, tag `{api_tag}`) and `acme/app` (namespace `code-app`, tag `{app_tag}`). "
        "Only when you work in one of these, pass its `namespace` to code tools and put its "
        "tag on memories about its code. In any other repository use grep and Read."
    ) in told
    assert "acme/main" not in told and "1 more" not in told


@pytest.mark.parametrize(
    "connection",
    [
        {"scope": APP},
        {"tag": APP},
        {"tag": UNKNOWN_TAG},
        {"client": "claude-code"},
        {"profile": "plugin"},
        {"toolset": "core"},
        {"toolset": "assistant"},
    ],
    ids=str,
)
def test_no_other_connection_is_told_so(
    monkeypatch: pytest.MonkeyPatch, connection: dict[str, str]
) -> None:
    """One that names its checkout, a plugin's, one that lists no code tool and an
    assistant's, whose primer says to name a namespace on each call."""
    sent = answers._headers(connection)
    for reads in ([APP], [APP, MAIN]):
        assert _initialize(*reads, **sent) == _without(monkeypatch, *reads, **sent)


def test_nothing_is_said_without_a_token_or_where_each_answer_names_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "acme/" not in _initialize()
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    assert "acme/" not in _initialize(APP, MAIN)
    serve(monkeypatch)
    assert "acme/" not in _initialize()


def test_a_default_the_caller_cannot_read_is_never_named_to_it(
    monkeypatch: pytest.MonkeyPatch, counted: list[dict[str, str]]
) -> None:
    """It is told what it reads, as on a server with no default."""
    configure_repositories(monkeypatch, *answers.ENTRIES, answers._entry("code-api"))
    without = [_initialize(APP), _initialize(APP, "code-api")]
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    assert [_initialize(APP), _initialize(APP, "code-api")] == without
    assert "acme/main" not in str(without)
    _initialize("personal")
    assert [c["binding"] for c in counted] == ["defaulted", "refused"] * 2 + ["refused"]


@pytest.mark.parametrize("fails", [True, False], ids=["failed", "never answered"])
def test_a_read_that_does_not_answer_leaves_the_handshake_as_it_was(
    monkeypatch: pytest.MonkeyPatch, counted: list[dict[str, str]], fails: bool
) -> None:
    """It is made once, so the handshake waits for one, and the connection is not counted."""
    as_it_was = _without(monkeypatch, APP)
    lookups: list[str] = []

    async def read(_auth: Any, org: str) -> None:
        lookups.append(org)
        if fails:
            raise OSError("down")
        await asyncio.Event().wait()

    monkeypatch.setattr(mcp_primer, "_CONNECTION_WAIT_S", 0.01)
    monkeypatch.setattr(source, "known_readable_namespaces", read)
    assert _initialize(APP) == as_it_was
    assert lookups == [ORG] and counted == []


@pytest.mark.parametrize("caller", FOR_AN_AUDIENCE, ids=["bound token", "bot"])
@pytest.mark.parametrize("reads", [(APP,), (APP, MAIN)], ids=["one", "several"])
def test_a_caller_that_answers_an_audience_is_told_of_no_repository(
    monkeypatch: pytest.MonkeyPatch,
    counted: list[dict[str, str]],
    caller: dict[str, Any],
    reads: tuple[str, ...],
) -> None:
    """The audience may not read what the caller does."""
    told = _initialize(*reads, caller=caller)
    assert counted == [{"client": "cursor", "binding": "refused"}]
    assert "acme/" not in told and told == _without(monkeypatch, *reads, caller=caller)


@pytest.mark.parametrize("reads", [(APP,), (APP, MAIN)], ids=["one", "several"])
def test_a_token_that_acts_for_a_refused_subject_is_told_of_no_repository(
    monkeypatch: pytest.MonkeyPatch, reads: tuple[str, ...]
) -> None:
    refused = AsyncMock(side_effect=authz.ActedForRefused("the subject is revoked"))
    monkeypatch.setattr(authz, "check_acted_for", refused)
    monkeypatch.setattr(code_answers, "check_acted_for", refused)
    assert _initialize(*reads) == _without(monkeypatch, *reads)
    result = answers._mcp("code.search", SEARCH, reads=reads)
    said = result["content"][0]["text"]
    assert result["isError"] is True and "the subject is revoked" in said
    assert "acme/" not in said and APP not in said


@pytest.mark.parametrize("reads", [(APP,), (APP, MAIN)], ids=["one", "several"])
def test_a_suspended_orgs_connection_is_told_of_no_repository_as_its_calls_are_refused(
    monkeypatch: pytest.MonkeyPatch, counted: list[dict[str, str]], reads: tuple[str, ...]
) -> None:
    monkeypatch.setattr(org_registry, "local_states", AsyncMock(return_value={ORG: "suspended"}))
    assert _initialize(*reads) == _without(monkeypatch, *reads)
    assert counted == [{"client": "cursor", "binding": "refused"}]
    result = answers._mcp("code.search", SEARCH, reads=reads)
    assert result["isError"] is True and result["structuredContent"]["code"] == "ORG_SUSPENDED"


@pytest.mark.parametrize(
    ("check", "answer", "labels"),
    [
        ("is_held", {"return_value": False}, [{"client": "cursor", "binding": "refused"}]),
        ("is_held", {"side_effect": UNREAD}, []),
        ("check_registry", {"side_effect": UNREAD}, []),
    ],
    ids=["another cell's", "cell unread", "state unread"],
)
def test_an_org_not_held_here_is_refused_and_one_that_is_unread_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
    counted: list[dict[str, str]],
    check: str,
    answer: dict[str, Any],
    labels: list[dict[str, str]],
) -> None:
    as_it_was = _without(monkeypatch, APP)
    monkeypatch.setattr(tenancy, check, AsyncMock(**answer))
    assert _initialize(APP) == as_it_was
    assert counted == labels


@pytest.mark.parametrize("found", [None, []], ids=["not known", "none"])
def test_what_the_caller_reads_is_looked_up_once_a_handshake(
    monkeypatch: pytest.MonkeyPatch, found: list[str] | None
) -> None:
    """Neither answer is kept, and a second lookup would draw the caller's budget again."""
    read = AsyncMock(return_value=found)
    monkeypatch.setattr(source, "known_readable_namespaces", read)
    _initialize(APP)
    assert read.await_count == 1


# ---- the answers


@pytest.mark.parametrize("op", ["code.search", "code.callers"])
def test_an_answer_from_the_one_readable_repository_starts_by_naming_it(op: str) -> None:
    body = answers._body(answers._mcp(op, {**SEARCH, "name": "parse"}, reads=(APP,)))
    assert list(body)[:2] == ["source_note", "source_basis"]
    assert body["source_note"].startswith(FROM_APP) and body["source_basis"] == "only_readable"


@pytest.mark.parametrize("client", ["", "claude-code"])
def test_an_answer_from_the_deployments_default_starts_by_naming_it(
    monkeypatch: pytest.MonkeyPatch, client: str
) -> None:
    """To a plugin that could not find its checkout too: it says nothing of the checkout."""
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    body = answers._body(answers._mcp("code.search", SEARCH, client=client))
    assert next(iter(body)) == "source_note"
    assert body["source_note"] == FROM_MAIN and body["source_basis"] == "deployment_default"


def test_the_one_readable_repository_answers_where_the_default_is_not_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    body = answers._body(answers._mcp("code.search", SEARCH, reads=(APP,)))
    assert body["source_note"] == FROM_APP and body["source_basis"] == "only_readable"


def _posted(arguments: dict[str, Any], bearer: str = "") -> Any:
    """The endpoint's response to a `code.search` that sends no header but `bearer`."""
    app = FastAPI()
    mcp.attach(app)
    params = {"name": OPERATIONS_BY_NAME["code.search"].mcp_tool_name, "arguments": arguments}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    return TestClient(app).post("/mcp", json=request, headers=headers)


@pytest.mark.parametrize("code_org", ["", ORG], ids=["no code org", "a code org"])
def test_a_single_user_server_answers_a_call_with_no_token_from_its_one_repository(
    monkeypatch: pytest.MonkeyPatch, code_org: str
) -> None:
    serve(monkeypatch)
    monkeypatch.setattr(settings, "code_org", code_org)
    configure_repositories(monkeypatch, answers._entry(APP), NEXT)
    body = answers._body(_posted(SEARCH).json()["result"])
    assert body["source_note"] == FROM_APP and body["source_basis"] == "only_readable"


def test_a_single_user_server_with_several_repositories_says_which_to_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call that then names one is answered: no tool lists an `org` to send with it."""
    serve(monkeypatch)
    configure_repositories(monkeypatch, *map(answers._entry, (APP, MAIN)))
    refused = _posted(SEARCH).json()["result"]
    assert refused["isError"] is True
    assert refused["structuredContent"]["namespaces"] == [APP, MAIN]
    assert refused["structuredContent"]["message"].endswith(
        f"; name one of the code namespaces you can read: code-app, code-main. {BIND}"
    )
    named = answers._body(_posted({**SEARCH, "namespace": MAIN}).json()["result"])
    assert "source_basis" not in named


@pytest.mark.parametrize("bearer", ["", "not-a-token"], ids=["no token", "an invalid one"])
def test_a_server_that_signs_callers_in_answers_no_call_without_a_valid_token(
    monkeypatch: pytest.MonkeyPatch, bearer: str
) -> None:
    """With the MCP endpoint open to such calls too, none gets a repository by default."""
    configure_repositories(monkeypatch, answers._entry(APP))
    refused = _posted(SEARCH, bearer)
    assert refused.status_code == 401 and APP not in refused.text
    monkeypatch.setattr(settings, "mcp_auth_mode", "open")
    refused = _posted(SEARCH, bearer)
    assert refused.json()["result"]["isError"] is True and APP not in refused.text
    monkeypatch.setattr(settings, "code_org", ORG)
    assert _posted(SEARCH, bearer).json()["result"]["isError"] is True


def test_a_branch_that_answers_in_place_of_the_trunk_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Else an agent in a checkout of the trunk takes its paths and lines for its own."""
    configure_repositories(monkeypatch, *answers.ENTRIES, NEXT)
    place, other = "branch `next` of `acme/app`", "If your checkout is another repository or branch"
    only = f"{place}, the only repository you can read here. {other}"
    not_yours = "these paths and lines are not in your files: use grep and Read."
    assert f"Code tools answer from {only}, use grep and Read." in _initialize(NEXT.namespace)
    assert f"You can read {place} (namespace `code-app-next`, " in _initialize(NEXT.namespace, MAIN)

    def note(*reads: str) -> str:
        return str(answers._body(answers._mcp("code.search", SEARCH, reads=reads))["source_note"])

    assert note(NEXT.namespace) == f"From {only}, {not_yours}"
    monkeypatch.setattr(settings, "code_namespace", NEXT.namespace)
    default = f"From {place}, this server's default repository. {other}, {not_yours}"
    assert note(NEXT.namespace, MAIN) == default


def test_a_namespace_no_index_has_is_answered_with_no_read_of_what_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source, "known_readable_namespaces", None)
    result = answers._mcp("code.search", {**SEARCH, "namespace": "org/payments"}, reads=(APP,))
    assert answers._body(result)["abstain_code"] == "repo_not_indexed"


def test_a_search_and_a_saved_memory_take_nothing_from_the_default() -> None:
    """A guessed tag would be stored, and the repository's documents mixed in."""
    auth = verify_token(answers._token(APP, "personal"))
    arguments = dict(SEARCH)

    async def run() -> tuple[Any, ...]:
        bound = await code_answers.bind_source(
            OPERATIONS_BY_NAME["code.search"], arguments, auth, ""
        )
        assert bound is not None and bound.basis == "only_readable"
        documents = await repo_namespace_in_scope(ORG)
        return current_code_scope(), documents, await session_repo_tag(ORG, "personal")

    with acting_as(auth):
        assert asyncio.run(run()) == (None, "", "")
    assert arguments["namespace"] == APP


# ---- the refusal


def _scoped_token(*namespaces: str) -> str:
    roles = dict.fromkeys(namespaces, "viewer")
    return mint_token("sa:reader", ORG, list(namespaces), [], ns_roles=roles, ttl_seconds=300)


@pytest.mark.parametrize("scoped", [False, True], ids=["the handler's", "the gate's"])
def test_the_refusal_names_three_namespaces_and_ends_with_how_to_bind(
    monkeypatch: pytest.MonkeyPatch, scoped: bool
) -> None:
    """Its body lists them all, and a second refusal reads nothing."""
    names = [APP, "code-books", "code-dash", MAIN]
    configure_repositories(monkeypatch, *map(answers._entry, names))
    if scoped:
        monkeypatch.setattr(answers, "_token", _scoped_token)
    lookups: list[str] = []
    read = known_readable_namespaces

    async def counted(auth: Any, org: str) -> list[str] | None:
        lookups.append(org)
        return await read(auth, org)

    monkeypatch.setattr(source, "known_readable_namespaces", counted)
    result = answers._mcp("code.search", SEARCH, reads=tuple(names))
    assert result["isError"] is True
    body = result["structuredContent"]
    assert body["namespaces"] == names
    assert body["message"].endswith(
        "; name one of the code namespaces you can read: code-app, code-books, code-dash and 1 "
        f"more; code.repos lists them. {BIND}"
    )
    assert lookups == [ORG]


def test_the_refusal_names_repositories_and_lists_their_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Else the branches of one repository take the three places."""
    branches = [
        dataclasses.replace(NEXT, namespace=f"code-app-{name}", git_branch=name)
        for name in ("next", "stable")
    ]
    configure_repositories(monkeypatch, *answers.ENTRIES, *branches)
    names = (APP, "code-app-next", "code-app-stable", MAIN)
    body = answers._mcp("code.search", SEARCH, reads=names)["structuredContent"]
    assert body["namespaces"] == list(names)
    assert body["message"].endswith(
        f"; name one of the code namespaces you can read: code-app, code-main. {BIND}"
    )


@pytest.mark.parametrize("scoped", [False, True], ids=["flat", "scoped"])
def test_a_default_the_caller_cannot_read_is_refused_naming_what_it_reads(
    monkeypatch: pytest.MonkeyPatch, scoped: bool
) -> None:
    """The refusal of the default itself says that every code tool will refuse, which is
    not so. A caller that reads none, and a plugin's, still get that one."""
    configure_repositories(monkeypatch, *answers.ENTRIES, answers._entry("code-api"))
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    if scoped:
        monkeypatch.setattr(answers, "_token", _scoped_token)
    reads = (APP, "code-api")
    refused = answers._mcp("code.search", SEARCH, reads=reads)
    assert refused["isError"] is True and MAIN not in str(refused)
    assert refused["structuredContent"]["namespaces"] == ["code-api", APP]
    assert refused["structuredContent"]["message"] == (
        "the call names no `namespace` and you cannot read this deployment's default; name one "
        "of the code namespaces you can read: code-api, code-app. "
        f"{BIND.replace(APP, 'code-api')}"
    )
    for sent in ({"reads": ("personal",)}, {"reads": reads, "client": "codex"}):
        body = answers._mcp("code.search", SEARCH, **sent)["structuredContent"]
        assert body["reason"] == "NO_REPO_ACCESS" and body["namespace"] == MAIN


def test_a_refusal_of_the_default_whose_check_failed_is_left_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the caller reads is kept, and whether it reads the default is not known."""
    configure_repositories(monkeypatch, *answers.ENTRIES, answers._entry("code-api"))
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    _one_token(monkeypatch, APP, "code-api")
    known = answers._mcp("code.search", SEARCH)["structuredContent"]
    assert known["code"] == "IDENTITY_INCOMPLETE"
    monkeypatch.setattr(authz, "read_grant_role", AsyncMock(side_effect=OSError("down")))
    unread = answers._mcp("code.search", SEARCH)["structuredContent"]
    assert unread["code"] == "AUTH_INSUFFICIENT" and unread["namespace"] == MAIN


def test_a_refusal_for_the_role_of_a_call_with_no_namespace_to_name_is_left_as_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`code.repos` reads no default, so naming a namespace would not lift it."""
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    token = mint_token("reader", ORG, ["personal"], [], ttl_seconds=300)
    monkeypatch.setattr(answers, "_token", lambda *_: token)
    monkeypatch.setattr(source, "known_readable_namespaces", AsyncMock(return_value=[APP]))
    refused = answers._mcp("code.repos", {})
    assert refused["isError"] is True and APP not in str(refused)
    assert "role VIEWER required; principal has []" in refused["content"][0]["text"]


def _one_token(monkeypatch: pytest.MonkeyPatch, *reads: str, **claims: Any) -> None:
    """Every call comes with this token, for which what it reads is kept."""
    token = mint_token("reader", ORG, list(reads), ["viewer"], ttl_seconds=300, **claims)
    monkeypatch.setattr(answers, "_token", lambda *_: token)


@pytest.mark.parametrize("audiences", [("", "everyone"), ("everyone", "")], ids=str)
def test_a_refusal_names_what_the_audience_reads_too_and_leaves_the_callers_own_as_it_was(
    monkeypatch: pytest.MonkeyPatch, audiences: tuple[str, ...]
) -> None:
    configure_repositories(
        monkeypatch, answers._entry(APP), answers._entry(MAIN, org_readable=True)
    )
    _one_token(monkeypatch, APP, MAIN)
    for audience in audiences:
        result = answers._mcp("code.search", {**SEARCH, "audience": audience})
        assert result["isError"] is True
        read = [MAIN] if audience else [APP, MAIN]
        assert result["structuredContent"]["namespaces"] == read
        assert f"X-Loom-Code-Scope: acme/{read[0]}`" in result["structuredContent"]["message"]
        assert (APP in str(result)) is not bool(audience)


@pytest.mark.parametrize("claim", [False, True], ids=["argument", "claim"])
def test_the_one_readable_repository_answers_no_call_for_an_audience(
    monkeypatch: pytest.MonkeyPatch, claim: bool
) -> None:
    """Else the gate would refuse, by its name, a repository the call did not name."""
    _one_token(monkeypatch, APP, **({"aud_principal": "everyone"} if claim else {}))
    arguments = SEARCH if claim else {**SEARCH, "audience": "everyone"}
    result = answers._mcp("code.search", arguments)
    assert result["isError"] is True and result["structuredContent"]["namespaces"] == []
    assert APP not in str(result)


def test_a_caller_that_reads_no_repository_is_not_told_to_bind() -> None:
    result = answers._mcp("code.search", SEARCH, reads=("personal",))
    assert result["isError"] is True
    assert result["structuredContent"]["namespaces"] == []
    assert "X-Loom-Code-Scope" not in result["structuredContent"]["message"]


# ---- the counter


@pytest.mark.parametrize(
    ("connection", "reads", "default", "expected"),
    [
        ({"scope": APP}, (APP,), "", ("cursor", "bound")),
        ({"tag": MAIN}, (APP, MAIN), "", ("cursor", "bound")),
        ({}, (APP,), "", ("cursor", "defaulted")),
        ({}, (APP, MAIN), MAIN, ("cursor", "defaulted")),
        ({}, (APP, MAIN), "", ("cursor", "refused")),
        ({"tag": UNKNOWN_TAG}, (APP,), "", ("cursor", "refused")),
        ({"client_name": "my-client"}, ("personal",), "", ("mcp", "refused")),
        ({"client": "claude-code"}, (APP,), "", ("claude-code", "refused")),
        # Its calls count by the header, whatever name the handshake gives.
        (
            {"client": "gemini", "client_name": "gemini-cli-mcp"},
            (APP,),
            "",
            ("gemini", "defaulted"),
        ),
        ({"profile": "plugin-memory"}, (APP,), "", None),
        ({"toolset": "core"}, (APP,), "", None),
        ({"toolset": "assistant"}, (APP,), "", None),
        ({"method": "server/discover"}, (APP,), "", None),
        ({}, (), "", None),
    ],
)
def test_each_initialize_that_lists_code_tools_is_counted_once(
    monkeypatch: pytest.MonkeyPatch,
    counted: list[dict[str, str]],
    connection: dict[str, str],
    reads: tuple[str, ...],
    default: str,
    expected: tuple[str, str] | None,
) -> None:
    monkeypatch.setattr(settings, "code_namespace", default)
    _initialize(*reads, **answers._headers(connection))
    labels = [] if expected is None else [dict(zip(("client", "binding"), expected, strict=True))]
    assert counted == labels
