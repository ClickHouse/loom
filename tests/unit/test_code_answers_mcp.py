"""What a code call over MCP answers where Loom has no index of the repository, no index of
the name given or no definition of the symbol, and what it says first when another
repository than the checkout's answers (`server.transport.code_answers`). HTTP keeps its
status codes."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any
from unittest.mock import AsyncMock

import jsonschema
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.code.app.symbol as symbol_ops
from server.auth import authz, tenancy
from server.auth.bot_flags import BotFlags
from server.auth.fail_closed import answered_unverified
from server.auth.jwt import mint_token, verify_token
from server.code.app.common import resolve_code_identity
from server.code.app.repo_scope import namespace_repo_tag
from server.code.app.symbol import examples, graph, impact
from server.code.domain.index import repos
from server.code.domain.scope import set_code_scope
from server.code.store.index import CodeRepo
from server.core.errors import OrgSuspendedError
from server.identity.app import registration
from server.memory.domain.request_repo import set_request_client, set_request_repo
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import code_answers, mcp_auth, mcp_call, mcp_outcome, mcp_tools
from server.transport import http as http_mod
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_fixtures import configure_repositories, repo_config

ORG = "acme"
APP, MAIN, SECRET = "code-app", "code-main", "code-secret"
UNKNOWN_TAG = "repo:0123456789"

NOT_INDEXED = (
    "Loom does not index this repository. Use grep and Read here; the other Loom code tools "
    "will answer the same. An admin can add it in the dashboard under Sources > Repositories."
)
ABOUT_MAIN = "This answer is about `acme/main`: its paths and lines are not in your files."
GRAPH_OPS = {
    "code.callers": {"edges": []},
    "code.callees": {"edges": []},
    "code.impact": {"impacted_symbols": []},
    "code.examples": {"examples": []},
    "code.symbol_history": {},
}
SYMBOL_ID = "0" * 32


def _entry(namespace: str, **fields: Any) -> repos.RepoConfig:
    repo = namespace.replace("code-", "acme/")
    remote = f"https://github.com/{repo}.git"
    return repo_config(org=ORG, namespace=namespace, repo=repo, git_remote=remote, **fields)


ENTRIES = (_entry(APP), _entry(MAIN), _entry(SECRET, classification="restricted"))


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The error code of each row the calls write, "" for a success."""
    rows: list[str] = []

    def emit(_op: str, *_a: Any, error_code: str = "", **_k: Any) -> None:
        rows.append(error_code)

    monkeypatch.setattr(mcp_call, "_emit_mcp_event", emit)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", emit)
    monkeypatch.setattr(
        mcp_auth, "_ledger_refusal", lambda *_a, error_code, **_k: rows.append(error_code)
    )
    return rows


@pytest.fixture(autouse=True)
def needles(monkeypatch: pytest.MonkeyPatch, ledger: list[str]) -> list[str]:
    """No symbol resolves, a near-name read finds one overloaded name and another,
    `code.search` finds one place, and the needles the near-name read is asked for are
    returned."""
    seen: list[str] = []

    async def unresolved(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    async def fuzzy(_repo: Any, _org: str, _ns: str, needle: str, **_k: Any) -> list[Any]:
        seen.append(needle)
        row = {"path": "a.py", "tier": "scip", "start_line": 1, "end_line": 2}
        return [{**row, "qualified_name": name} for name in (*["A::parse"] * 6, "parse2")]

    async def found(input: Any) -> Any:
        resolve_code_identity(input.org, input.namespace)  # refuses a call that names none
        hit = {"path": "a.py", "start_line": 1, "end_line": 2, "body": "x", "symbol": "x"}
        return OPERATIONS_BY_NAME["code.search"].output_model(results=[hit], route="hybrid")

    RecordingCH(strict=False).install(monkeypatch)
    configure_repositories(monkeypatch, *ENTRIES)
    for module in (graph, impact, examples, symbol_ops):
        monkeypatch.setattr(module, "_resolve_symbols", unresolved)
    monkeypatch.setattr(CodeRepo, "symbols_fuzzy", fuzzy)
    search = dataclasses.replace(OPERATIONS_BY_NAME["code.search"], handler=found)
    monkeypatch.setitem(mcp_call.TOOLS_BY_NAME, search.mcp_tool_name, search)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "code_org", "")
    monkeypatch.setattr(settings, "code_namespace", "")
    return seen


def _token(*namespaces: str) -> str:
    return mint_token(
        subject="reader", org=ORG, namespaces=list(namespaces), roles=["viewer"], ttl_seconds=300
    )


def _mcp(
    op: str,
    arguments: dict[str, Any],
    *,
    reads: tuple[str, ...] = (APP, MAIN),
    scope: str = "",
    tag: str = "",
    client: str = "",
    flags: BotFlags | None = None,
) -> dict[str, Any]:
    """The tool result of one call through the screen and the pipeline, for a caller whose
    token names `reads`, a bot's with `flags`, on a connection that sends the headers."""
    auth = verify_token(_token(*reads))
    if flags is not None:
        auth = dataclasses.replace(auth, is_service_account=True, bot_flags=flags)
    params = {"name": OPERATIONS_BY_NAME[op].mcp_tool_name, "arguments": {**arguments}}

    async def run() -> dict[str, Any]:
        set_code_scope(scope and f"{ORG}/{scope}")
        set_request_repo(tag)
        set_request_client(client)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        screened = await mcp_auth._screen_tool_call(request, auth)
        answer = screened or await mcp_call._call_tool(1, params, auth=auth)
        result: dict[str, Any] = answer["result"]
        return result

    return asyncio.run(run())


def _headers(sent: dict[str, str]) -> dict[str, str]:
    """`sent` with a `tag` that names a configured namespace as that repository's tag."""
    tag = sent.get("tag", "")
    return {**sent, "tag": namespace_repo_tag(ORG, tag) or tag}


def _body(result: dict[str, Any]) -> dict[str, Any]:
    """The structured body of an answer that is no error; its text is the same JSON."""
    assert result["isError"] is False, result
    body: dict[str, Any] = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == body
    return body


SEARCH = {"query": "parse a record"}


# ---- a repository no index holds


def test_an_unindexed_checkout_is_answered_and_no_error(ledger: list[str]) -> None:
    assert _body(_mcp("code.search", SEARCH, tag=UNKNOWN_TAG)) == {
        "source_note": NOT_INDEXED,
        "abstain": True,
        "abstain_code": "repo_not_indexed",
    }
    assert ledger == ["UNKNOWN_NAMESPACE"]


@pytest.mark.parametrize("headers", [{"tag": namespace_repo_tag}, {"scope": SECRET}])
def test_a_hidden_repository_is_answered_as_one_that_is_not_configured(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, Any]
) -> None:
    sent = {k: v if isinstance(v, str) else v(ORG, SECRET) for k, v in headers.items()}
    hidden = _mcp("code.search", SEARCH, **sent)
    configure_repositories(monkeypatch, *ENTRIES[:-1])
    assert hidden == _mcp("code.search", SEARCH, **sent)
    assert _body(hidden)["abstain_code"] == "repo_not_indexed"


def test_a_repository_hidden_by_a_failed_read_is_answered_alike_and_counts_as_the_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[tuple[str, bool]] = []

    def emit(_op: str, *_a: Any, error_code: str = "", **_k: Any) -> None:
        rows.append((error_code, answered_unverified()))

    async def down(*_a: Any, **_k: Any) -> None:
        raise OSError("down")

    monkeypatch.setattr(mcp_call, "_emit_mcp_event", emit)
    hidden = _mcp("code.search", SEARCH, tag=namespace_repo_tag(ORG, SECRET))
    monkeypatch.setattr(registration, "namespace_row", down)
    assert _mcp("code.search", SEARCH, tag=namespace_repo_tag(ORG, SECRET)) == hidden
    assert rows == [("UNKNOWN_NAMESPACE", False), ("UNKNOWN_NAMESPACE", True)]


def test_a_grants_only_bot_is_refused_alike_from_any_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate refuses whatever it names, so its answer tells no configured repository."""
    monkeypatch.setattr(code_answers, "resolve_code_source", None)  # nothing is read for it
    bot = BotFlags(grants_only=True)
    tags = [namespace_repo_tag(ORG, APP), namespace_repo_tag(ORG, SECRET), UNKNOWN_TAG]
    by_tag = [_mcp("code.search", SEARCH, tag=tag, flags=bot) for tag in tags]
    assert by_tag[0]["isError"] is True and by_tag == by_tag[:1] * 3
    by_scope = [
        json.dumps(_mcp("code.search", SEARCH, scope=ns, flags=bot)).replace(ns, "<ns>")
        for ns in (APP, SECRET, "code-gone")
    ]
    assert '"code": "AUTH_INSUFFICIENT"' in by_scope[0] and by_scope == by_scope[:1] * 3


@pytest.mark.parametrize(
    ("module", "check", "refusal"),
    [
        (authz, "check_acted_for", authz.ActedForRefused("the subject is revoked")),
        (tenancy, "ensure_held", OrgSuspendedError(ORG, "suspended")),
    ],
    ids=["acted-for subject", "suspended org"],
)
def test_a_caller_the_gate_refuses_whatever_it_names_is_refused_alike_from_any_checkout(
    monkeypatch: pytest.MonkeyPatch, module: Any, check: str, refusal: Exception
) -> None:
    monkeypatch.setattr(module, check, AsyncMock(side_effect=refusal))
    tags = [{"tag": tag} for tag in (APP, SECRET, UNKNOWN_TAG)]
    scopes = [{"scope": ns} for ns in (APP, SECRET, "code-gone")]
    said = [_mcp("code.search", SEARCH, **_headers(sent)) for sent in (*tags, *scopes)]
    assert said[0]["isError"] is True and str(refusal) in said[0]["content"][0]["text"]
    assert said == said[:1] * 6


def test_a_plugin_connection_that_sends_no_tag_is_not_told_its_checkout_is_unindexed() -> None:
    result = _mcp("code.search", SEARCH, client="claude-code")
    assert result["isError"] is True
    assert "does not index" not in json.dumps(result)


def test_the_repositories_are_still_listed_in_an_unindexed_checkout() -> None:
    result = _mcp("code.repos", {}, tag=UNKNOWN_TAG)
    assert result["isError"] is False
    assert "source_basis" not in result["structuredContent"]
    assert [r["namespace"] for r in result["structuredContent"]["repos"]] == [APP, MAIN]


def test_the_scoped_code_reads_are_these() -> None:
    """A new code read joins the list, or finds its repository itself."""
    scoped = {
        op.name.removeprefix("code.")
        for op in ALL_OPERATIONS
        if code_answers.reads_a_repository(op, {})
    }
    assert scoped == set(
        """
        ask backport_gap backport_gaps bisect_candidates blame_range branch.diff callees
        callers changed_paths context_pack context_packs conventions coverage coverage_claim
        diagram edit_context enclosing examples files first_build grep history impact
        index_errors index_status map outline path_guards paths_status pr_check read
        recent_commits rename_plan review_brief scip_status search setting_facts symbol
        symbol_history test_gate test_home tests_for trace verify verify_citations
        """.split()
    )
    search = OPERATIONS_BY_NAME["code.search"]
    for other in ({"namespaces": [APP]}, {"repo_group": "all"}):
        assert not code_answers.reads_a_repository(search, other)


# ---- another repository than the checkout's


@pytest.mark.parametrize(
    ("headers", "note"),
    [
        (
            {"tag": UNKNOWN_TAG},
            f"This checkout is not indexed. {ABOUT_MAIN} Use grep and Read for this checkout.",
        ),
        ({"scope": MAIN, "tag": APP}, ABOUT_MAIN),
    ],
)
def test_an_answer_about_another_repository_says_so_first(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], note: str
) -> None:
    """The last sentence is left out where the person scoped the connection there."""
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    body = _body(_mcp("code.search", SEARCH, **_headers(headers)))
    assert list(body)[:2] == ["source_note", "source_basis"]
    assert body["source_note"] == note
    assert body["source_basis"] == ("scope" if "scope" in headers else "deployment_default")
    assert body["results"]


def test_the_checkouts_own_repository_answers_with_no_note() -> None:
    """Also under a tag no repository has: its remote may be written another way."""
    for tag in (namespace_repo_tag(ORG, APP), UNKNOWN_TAG):
        body = _body(_mcp("code.search", SEARCH, scope=APP, tag=tag))
        assert "source_note" not in body and body["source_basis"] == "scope"


def test_a_repository_the_call_names_answers_as_it_did() -> None:
    body = _body(_mcp("code.search", {**SEARCH, "namespace": MAIN}, scope=APP, tag=UNKNOWN_TAG))
    assert not {"source_note", "source_basis"} & body.keys()


def test_a_repository_the_caller_is_told_of_but_may_not_read_is_an_error() -> None:
    for sent in ({"scope": APP}, {"tag": namespace_repo_tag(ORG, APP)}):
        result = _mcp("code.search", SEARCH, reads=("personal",), **sent)
        assert result["isError"] is True
        assert result["structuredContent"]["code"] == "AUTH_INSUFFICIENT"


def test_a_registry_not_read_yet_calls_no_repository_unindexed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    result = _mcp("code.search", {**SEARCH, "namespace": "code-ap"}, tag=UNKNOWN_TAG)
    assert result["isError"] is True


# ---- a name that is no index


def test_an_unknown_namespace_is_answered_with_at_most_three_names(
    monkeypatch: pytest.MonkeyPatch, ledger: list[str]
) -> None:
    near = [f"code-app-{n}" for n in range(4)]
    configure_repositories(monkeypatch, *ENTRIES, *map(_entry, near))
    body = _body(_mcp("code.search", {**SEARCH, "namespace": "app-"}, tag=UNKNOWN_TAG))
    assert body == {
        "source_note": "No code index is named `app-`. Did you mean `code-app-0`, `code-app-1` "
        "or `code-app-2`? Send one of them as `namespace`.",
        "did_you_mean": near[:3],
        "abstain": True,
        "abstain_code": "unknown_namespace",
    }
    assert ledger == ["UNKNOWN_NAMESPACE"]


def test_a_typo_beside_an_indexed_checkout_never_says_to_use_grep() -> None:
    result = _mcp("code.search", {**SEARCH, "namespace": "code-ap"}, scope=APP)
    body = _body(result)
    assert body["did_you_mean"][0] == APP
    assert "grep" not in json.dumps(result)


@pytest.mark.parametrize("name", ["org/payments", "payments", "code-payments"])
@pytest.mark.parametrize("sent", [{}, {"scope": SECRET}, {"tag": SECRET}, {"tag": UNKNOWN_TAG}])
def test_a_name_with_none_near_it_is_a_repository_no_index_holds(
    monkeypatch: pytest.MonkeyPatch, name: str, sent: dict[str, str]
) -> None:
    """Never another repository to search, whatever is configured or the default."""
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    body = _body(_mcp("code.search", {**SEARCH, "namespace": name}, **_headers(sent)))
    assert body == {
        "source_note": NOT_INDEXED.replace("repository.", f"repository (`{name}`).", 1),
        "abstain": True,
        "abstain_code": "repo_not_indexed",
    }


@pytest.mark.parametrize("sent", [{"scope": MAIN}, {"tag": MAIN}])
def test_a_name_with_none_near_it_from_an_indexed_checkout_is_offered_that_one(
    sent: dict[str, str],
) -> None:
    result = _mcp("code.search", {**SEARCH, "namespace": "org/payments"}, **_headers(sent))
    body = _body(result)
    assert body["abstain_code"] == "unknown_namespace" and body["did_you_mean"] == [MAIN]
    assert "grep" not in json.dumps(result)


@pytest.mark.parametrize("op", ["code.refresh", "tracker.duplicate_check"])
def test_a_write_and_a_tracker_read_of_an_unknown_name_stay_errors(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The error says which repository a code tool reads without the name, where one is."""

    def said(scope: str = "") -> str:
        result = _mcp(op, {"namespace": "nope", "query": "q"}, scope=scope)
        assert result["isError"] is True
        assert result["structuredContent"]["code"] == "UNKNOWN_NAMESPACE"
        error: str = result["structuredContent"]["error"]
        return error

    checkout = "omit `namespace` to use this checkout's repository."
    default = "omit `namespace` to use this server's default repository."
    assert "omit `namespace`" not in said()
    assert checkout in said(scope=APP)
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    assert default in said() and checkout not in said()
    assert checkout in said(scope=APP) and default not in said(scope=APP)
    # A default the page added or retired is refused to a code tool that names none.
    page = frozenset({(str(settings.code_org), MAIN)})
    monkeypatch.setattr(repos, "page_namespaces", lambda: page)
    assert "omit `namespace`" not in said()


def test_the_search_tools_output_schema_accepts_these_answers() -> None:
    schema = mcp_tools._op_output_schema(OPERATIONS_BY_NAME["code.search"])
    for answer in (
        code_answers.not_indexed(),
        code_answers.unknown_namespace("a", ["b"]),
    ):
        jsonschema.validate(answer["structuredContent"], schema)


# ---- a symbol no index holds


@pytest.mark.parametrize("op", GRAPH_OPS)
def test_an_unknown_name_is_answered_with_the_names_near_it(
    op: str, needles: list[str], ledger: list[str]
) -> None:
    body = _body(_mcp(op, {"name": "A::pars", "namespace": APP}))
    assert list(body)[0] == "source_note"
    said = {
        "source_note": "No definition named `A::pars` is indexed.",
        "abstain": True,
        "abstain_code": "symbol_not_found",
        "candidates": ["A::parse", "parse2"],
        **GRAPH_OPS[op],
    }
    assert body.items() >= said.items()
    assert needles == ["pars"] and ledger == [""]
    if op == "code.symbol_history":
        assert body["causes"] == ["symbol_unresolved"] and body["verdict"] == "unknown"


@pytest.mark.parametrize("op", GRAPH_OPS)
def test_an_unknown_id_is_answered_with_no_read(op: str, needles: list[str]) -> None:
    body = _body(_mcp(op, {"symbol_id": SYMBOL_ID, "namespace": APP}))
    assert body["source_note"] == f"No definition with id `{SYMBOL_ID}` is indexed."
    assert not body.get("candidates") and needles == []


@pytest.mark.parametrize("op", GRAPH_OPS)
def test_an_unknown_id_sent_with_a_name_is_what_was_not_found(op: str) -> None:
    """The id wins over the name, which may be indexed; the names near it are offered."""
    asked = {"symbol_id": SYMBOL_ID, "name": "parse", "namespace": APP}
    body = _body(_mcp(op, asked))
    assert body["source_note"] == f"No definition with id `{SYMBOL_ID}` is indexed."
    assert body["candidates"] == ["A::parse", "parse2"]


@pytest.mark.parametrize("op", GRAPH_OPS)
def test_an_unknown_name_echoes_the_audience_it_is_answered_for(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    configure_repositories(monkeypatch, _entry(APP, org_readable=True))  # everyone reads it
    asked = {"name": "parse", "namespace": APP}
    assert "audience" not in _body(_mcp(op, asked))
    assert _body(_mcp(op, {**asked, "audience": "everyone"}))["audience"] == "everyone"


@pytest.mark.parametrize("op", GRAPH_OPS)
def test_a_failed_near_name_read_leaves_the_answer_and_is_said(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Else no candidates would read as no near name."""

    async def down(*_a: Any, **_k: Any) -> list[Any]:
        raise OSError("down")

    monkeypatch.setattr(CodeRepo, "symbols_fuzzy", down)
    body = _body(_mcp(op, {"name": "parse", "namespace": APP}))
    assert body["abstain_code"] == "symbol_not_found" and not body.get("candidates")
    assert any("near_names_unread" in note for note in body["degraded"])


@pytest.mark.parametrize("op", GRAPH_OPS)
def test_the_ledger_counts_the_time_of_the_near_name_read(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    order: list[str] = []

    async def fuzzy(*_a: Any, **_k: Any) -> list[Any]:
        order.append("read")
        return []

    def ms_since(_began: float) -> int:
        order.append("timed")
        return 0

    monkeypatch.setattr(CodeRepo, "symbols_fuzzy", fuzzy)
    monkeypatch.setattr(mcp_call.request_work, "ms_since", ms_since)
    _body(_mcp(op, {"name": "parse", "namespace": APP}))
    assert order[:2] == ["read", "timed"]


def test_a_symbol_missed_in_another_repository_says_both() -> None:
    tag = namespace_repo_tag(ORG, APP)
    body = _body(_mcp("code.callers", {"name": "parse"}, scope=MAIN, tag=tag))
    assert body["source_note"] == f"{ABOUT_MAIN} No definition named `parse` is indexed."


@pytest.mark.parametrize("op", GRAPH_OPS)
@pytest.mark.parametrize("asked", [{"name": "parse"}, {"symbol_id": SYMBOL_ID}])
def test_http_keeps_its_status(
    monkeypatch: pytest.MonkeyPatch, op: str, asked: dict[str, str], needles: list[str]
) -> None:
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [OPERATIONS_BY_NAME[op]])
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    response = TestClient(app, raise_server_exceptions=False).post(
        f"/v1/{op}",
        json={"namespace": APP, **asked},
        headers={"Authorization": f"Bearer {_token(APP)}"},
    )
    if op == "code.symbol_history":  # it answers an unknown symbol itself
        assert response.status_code == 200 and "abstain" not in response.json()
    else:
        assert response.status_code == 404
        [value] = asked.values()
        assert response.json()["detail"] == {
            "code": "RESOURCE_NOT_FOUND",
            "message": f"symbol not found: {value}",
        }
    assert needles == []
