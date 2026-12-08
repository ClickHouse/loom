"""The default a call with no namespace lands in is a memory-kind namespace
the token can write, the owner's own first — not
the newest viewer grant on a code index."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core.errors import BackendUnavailableError
from server.core.errors import ValidationError as LoomValidationError
from server.identity.app import caller_home as home
from server.operations.base import Role

CLAIMED = [
    "alice",
    "code-example-private-26-3",
    "code-example-private-26-6",
    "code-example-private-26-5",
    "code-example-private",
    "code-loom",
    "tracker-example-private",
]
KINDS = {
    "alice": "memory",
    "core-tracker": "memory",
    "code-example-private": "code",
    "code-loom": "code",
    "code-example-private-26-3": "code",
    "code-example-private-26-5": "code",
    "code-example-private-26-6": "code",
    "tracker-example-private": "qa",
}


@pytest.fixture()
def _inputs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The home's saved pick and ranked grants (empty unless a test sets
    them), the kinds above, one spelling per subject."""
    import server.auth.aliases as aliases
    import server.core.ch as chmod
    import server.identity.app.caller_defaults as caller_defaults
    import server.identity.app.namespace_classification as nc
    import server.identity.app.namespace_kinds as nk
    from server.settings import settings

    state: dict[str, Any] = {"saved": "", "rows": [], "kinds": dict(KINDS)}

    async def _saved(org: str, subject: str, *, ch: Any = None) -> str:
        return str(state["saved"])

    async def _ranked(org: str, subs: list[str], *, ch: Any = None) -> list[dict[str, str]]:
        return [{"namespace": ns, "role": "writer"} for ns in state["rows"]]

    async def _kinds(org: str) -> dict[str, str]:
        return dict(state["kinds"])

    async def _aliases(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject]

    async def _none_restricted(org: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(caller_defaults, "saved_default", _saved)
    monkeypatch.setattr(caller_defaults, "ranked_grants", _ranked)
    monkeypatch.setattr(nk, "kind_map", _kinds)
    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    monkeypatch.setattr(nc, "restricted_set", _none_restricted)
    monkeypatch.setattr(chmod, "get_client", lambda: None)
    monkeypatch.setattr(settings, "identity_provider", "trust-network")
    return state


def _pick(claimed: list[str], writable: set[str], who: str = "alice", readable: Any = None) -> str:
    """`_pick_default` for a token the gate lets write `writable` and read
    `readable` (everything when not given)."""

    async def _admits(ns: str, role: Role) -> bool:
        if role is Role.WRITER:
            return ns in writable
        return readable is None or ns in readable

    return asyncio.run(home._pick_default(None, "o", who, claimed, _admits, []))


def test_the_owners_writable_memory_namespace_wins_over_index_claims(_inputs) -> None:
    everything = set(CLAIMED) | {"core-tracker", "team-x"}
    assert _pick(CLAIMED, everything) == "alice"
    # The claim order does not matter: a code namespace first still loses.
    assert _pick(list(reversed(CLAIMED)), everything) == "alice"
    assert _pick(["core-tracker", "alice"], everything) == "alice"
    # No namespace named after the owner: the saved pick, then the first memory-kind one.
    _inputs["kinds"].update({"team-x": "memory"})
    assert _pick(["core-tracker", "team-x"], everything, "someone") == "core-tracker"
    _inputs["saved"] = "team-x"
    assert _pick(["core-tracker", "team-x"], everything, "someone") == "team-x"


def test_viewer_only_memory_claims_still_pick_a_memory_namespace_and_indexes_never_win(
    _inputs,
) -> None:
    assert _pick(["core-tracker", "alice"], {"alice"}, "nobody") == "alice", "the writable one"
    assert _pick(["core-tracker"], set(), "nobody") == "core-tracker", "nothing writable: read"
    assert _pick(["code-loom", "tracker-example-private"], set(CLAIMED)) == "", "only indexes"
    assert _pick([], set()) == ""
    # An unknown kind (legacy namespace without a row) counts as memory.
    assert _pick(["legacy-ns"], {"legacy-ns"}, "x") == "legacy-ns"


def test_a_writable_grant_beats_a_claim_the_token_only_reads(_inputs) -> None:
    # Writable anywhere comes before readable anywhere, across every step.
    _inputs["rows"] = ["team-x"]
    assert _pick(["core-tracker"], {"team-x"}, "nobody") == "team-x"


def test_a_claim_capped_below_writer_is_not_the_write_home(
    _inputs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import grant_cache

    async def _viewer_on_alice(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={"alice": 1})

    monkeypatch.setattr(grant_cache, "_read", _viewer_on_alice)
    token = AuthInfo(
        subject="alice",
        org="o",
        namespaces=("alice", "core-tracker"),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    assert asyncio.run(home.default_namespace(token, "o")) == "core-tracker"


def test_the_home_is_the_signed_creator_and_a_failure_names_no_default(
    _inputs, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _token(subject: str, creator: str = "") -> AuthInfo:
        return AuthInfo(
            subject=subject,
            org="o",
            namespaces=("alice",),
            roles=(Role.WRITER,),
            is_service_account=subject.startswith("sa:"),
            creator=creator,
        )

    # A delegated token: its signed creator is the home.
    assert home.home_subject(_token("sa:claude-desktop-3b9fb8", "alice")) == "alice"
    # No creator (a bot, an operator-minted or self-signup token): its own subject.
    assert home.home_subject(_token("sa:bot")) == "sa:bot"

    reached: list[str] = []

    async def _boom(*_a: Any, **_k: Any) -> Any:
        reached.append("boom")
        raise RuntimeError("down")

    async def _none(*_a: Any, **_k: Any) -> str:
        return ""

    # Provisioning is not what fails here: each case reaches the gate's view.
    monkeypatch.setattr(home, "_provisioned", _none)
    # The gate's answer cannot be worked out: no default and nothing readable.
    monkeypatch.setattr(home, "_gate_view", _boom)
    assert asyncio.run(home.default_and_readable(_token("alice"), "o")) == ("", [])

    async def _down(*_a: Any, **_k: Any) -> Any:
        reached.append("down")
        raise BackendUnavailableError("grants could not be read", operation="grant_map")

    # ClickHouse is down: the call is answered 503, to retry.
    monkeypatch.setattr(home, "_gate_view", _down)
    with pytest.raises(BackendUnavailableError):
        asyncio.run(home.default_and_readable(_token("alice"), "o"))
    assert reached == ["boom", "down"]


def test_the_resolver_asks_the_claims_before_it_ranks_grants() -> None:
    src = inspect.getsource(home._pick_default)
    assert src.index("_owner_first(claimed") < src.index("ranked_grants(")


def _list_token(saves_to: str, namespaces: tuple[str, ...]) -> AuthInfo:
    return AuthInfo(
        subject="sa:ci-ab12cd",
        org="o",
        namespaces=namespaces,
        roles=(),
        ns_roles=tuple((ns, "writer") for ns in namespaces),
        is_service_account=True,
        creator="someone",
        saves_to=saves_to,
    )


def _pick_for(token: AuthInfo, writable: set[str], readable: set[str]) -> str:
    async def _admits(ns: str, role: Role) -> bool:
        return ns in (writable if role is Role.WRITER else readable)

    return asyncio.run(home._pick_default(token, "o", "someone", [], _admits, []))


def test_a_recorded_saves_to_wins_over_the_owners_saved_pick(_inputs) -> None:
    _inputs["kinds"].update({"team-x": "memory", "team-y": "memory"})
    _inputs["saved"] = "team-x"
    token = _list_token("team-y", ("team-x", "team-y"))
    both = {"team-x", "team-y"}
    assert _pick_for(token, both, both) == "team-y"
    # A token minted before the claim (or by build N-1) follows the saved pick.
    assert _pick_for(_list_token("", ("team-x", "team-y")), both, both) == "team-x"


def test_a_downgraded_target_falls_to_its_list_never_to_the_saved_pick(_inputs) -> None:
    _inputs["kinds"].update({"team-x": "memory", "team-y": "memory", "team-z": "memory"})
    _inputs["saved"] = "team-z"  # writable, and not the token's
    _inputs["rows"] = ["team-z"]
    token = _list_token("team-y", ("team-x", "team-y"))
    # team-y lowered to viewer, team-x still written: the list's next writable entry.
    assert _pick_for(token, {"team-x", "team-z"}, {"team-x", "team-y", "team-z"}) == "team-x"
    # Nothing in the token writes any more: the target at viewer, in the list's order.
    assert _pick_for(token, {"team-z"}, {"team-x", "team-y", "team-z"}) == "team-y"
    # Revoked outright: the rest of its list, then nothing.
    assert _pick_for(token, {"team-z"}, {"team-x", "team-z"}) == "team-x"
    assert _pick_for(token, {"team-z"}, {"team-z"}) == ""


def test_a_downgraded_target_never_falls_into_a_collection(_inputs) -> None:
    from server.core.principals import COLLECTION_PREFIX

    col = f"{COLLECTION_PREFIX}team"
    _inputs["kinds"].update({"team-y": "memory", col: "memory"})
    token = _list_token("team-y", ("team-y", col))
    # team-y lowered to viewer while the collection is still written: the target at viewer.
    assert _pick_for(token, {col}, {"team-y", col}) == "team-y"


def test_a_collection_is_no_delegated_tokens_home_at_any_step(_inputs) -> None:
    """A `*` token whose claim names a collection before `*` (as build N-1 mints one) never
    saves there unasked, whatever the gate admits; a person's own sign-in still may."""
    from server.core.principals import COLLECTION_PREFIX

    col = f"{COLLECTION_PREFIX}team"
    _inputs["kinds"].update({"team-x": "memory", col: "memory"})
    token = AuthInfo(
        subject="sa:ci-ab12cd",
        org="o",
        namespaces=(col, "*"),
        roles=("writer",),
        is_service_account=True,
        creator="someone",
    )
    both = {"team-x", col}
    # No saved pick and the collection writable: not the collection.
    assert asyncio.run(home._pick_default(token, "o", "someone", [col], _admits_in(both), [])) == ""
    _inputs["saved"] = "team-x"
    assert _pick_for(token, both, both) == "team-x"
    _inputs["saved"] = ""
    person = AuthInfo(
        subject="alice", org="o", namespaces=(col,), roles=("writer",), is_service_account=False
    )
    assert asyncio.run(home._pick_default(person, "o", "alice", [col], _admits_in(both), [])) == col


def test_a_read_only_collection_is_still_a_tokens_default_to_read(_inputs) -> None:
    """Reading a shared handbook by default is fine; only a default it could write is not."""
    from server.core.principals import COLLECTION_PREFIX

    col = f"{COLLECTION_PREFIX}handbook"
    _inputs["kinds"].update({col: "memory"})
    token = _list_token("", (col,))

    def pick(writable: set[str]) -> str:
        async def _admits(ns: str, role: Role) -> bool:
            return ns == col and (role is not Role.WRITER or ns in writable)

        return asyncio.run(home._pick_default(token, "o", "someone", [col], _admits, []))

    assert pick(set()) == col
    assert pick({col}) == ""
    # A list token whose recorded target was revoked reads the collection it may only read.
    _inputs["kinds"].update({"team-y": "memory"})
    listed = _list_token("team-y", ("team-y", col))
    assert _pick_for(listed, set(), {col}) == col


def _admits_in(names: set[str]):
    async def _admits(ns: str, role: Role) -> bool:
        return ns in names

    return _admits


def _platform_admin() -> AuthInfo:
    from tests.unit.principals import principal

    return principal(Role.PLATFORM_ADMIN, org="o", namespaces=("alice",), service_account=False)


def _org_wide_writer() -> AuthInfo:
    from tests.unit.principals import principal

    return principal(Role.WRITER, org="*", namespaces=("*",), service_account=False)


def _bind(
    monkeypatch: pytest.MonkeyPatch,
    op_name: str,
    arguments: dict[str, Any],
    auth: AuthInfo,
    scope: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """`arguments` as the MCP transport fills them for `auth`, whose default is
    `o/alice`, on a connection whose code scope is `scope`."""
    import server.transport.mcp_call as mcp_call
    from server.operations.registry import OPERATIONS_BY_NAME

    async def _defaults(auth: Any, client_name: Any = None) -> dict[str, Any]:
        return {"org": "o", "namespace": "alice", "agent": "a"}

    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(mcp_call, "current_code_scope", lambda: scope)
    op = OPERATIONS_BY_NAME[op_name]
    asyncio.run(mcp_call._bind_caller_identity(op, arguments, auth, None))
    return arguments


@pytest.mark.parametrize("namespace", [None, "-"])
def test_a_call_with_no_token_takes_the_installs_namespace_whatever_org_it_names(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """A single-user server with no token has no platform authority to reach another
    org's namesake, and HTTP fills the install's namespace whatever org the call
    names (`gates.with_single_user_identity`): MCP does the same."""
    args: dict[str, Any] = {"org": "acme", "memory_key": "k", "value": "v"}
    if namespace is not None:
        args["namespace"] = namespace
    bound = _bind(monkeypatch, "memory.set", args, None)  # type: ignore[arg-type]
    assert bound["namespace"] == "alice"


@pytest.mark.parametrize("who", ["platform_admin", "org_wide_writer"])
@pytest.mark.parametrize(("org", "namespace"), [(None, "alice"), ("o", "alice"), ("acme", None)])
def test_the_default_namespace_is_filled_only_in_the_callers_org(
    monkeypatch: pytest.MonkeyPatch, who: str, org: str | None, namespace: str | None
) -> None:
    """The default is a namespace of the caller's org: another org's namesake is not it."""
    auth = _platform_admin() if who == "platform_admin" else _org_wide_writer()
    args: dict[str, Any] = {"agent": "a", "memory_key": "k"}
    if org:
        args["org"] = org
    _bind(monkeypatch, "memory.get", args, auth)
    assert (args["org"], args.get("namespace")) == (org or "o", namespace)


@pytest.mark.parametrize(
    ("org", "code_org", "scope", "lessons"),
    [
        (None, "o", None, ["alice"]),  # the code plane is the caller's org
        (None, "acme", None, None),  # the code plane is another org's
        (None, "o", ("acme", "code-x"), None),  # the connection's code scope is another org's
        ("acme", "o", None, None),  # the call names another org
    ],
)
def test_a_code_reads_lessons_come_from_the_home_only_in_the_callers_org(
    monkeypatch: pytest.MonkeyPatch,
    org: str | None,
    code_org: str,
    scope: tuple[str, str] | None,
    lessons: list[str] | None,
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.settings import settings

    assert "lesson_namespaces" in OPERATIONS_BY_NAME["code.search"].input_model.model_fields
    monkeypatch.setattr(settings, "code_org", code_org)
    args: dict[str, Any] = {"query": "q"}
    if org:
        args["org"] = org
    _bind(monkeypatch, "code.search", args, _platform_admin(), scope)
    assert args.get("lesson_namespaces") == lessons


@pytest.mark.parametrize("namespace", [None, "", "-", "  "])
def test_a_call_naming_another_org_and_no_namespace_fails_validation_naming_it(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """A blank or "-" namespace names none, as the gates read it: the call fails
    validation, never runs on that literal namespace of the other org."""
    import dataclasses

    import server.transport.mcp_call as mcp_call
    from server.settings import settings
    from tests.unit.ch_fake import RecordingCH

    ran: list[Any] = []

    async def _handler(inp: Any) -> Any:
        ran.append(inp)
        raise RuntimeError("not reached")

    async def _defaults(auth: Any, client_name: Any = None) -> dict[str, Any]:
        return {"org": "o", "namespace": "alice", "agent": "a"}

    tool = "loom_memory_get"
    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME,
        tool,
        dataclasses.replace(mcp_call.TOOLS_BY_NAME[tool], handler=_handler),
    )
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    RecordingCH(strict=False).install(monkeypatch)
    args = {"org": "acme", "agent": "a", "memory_key": "k"}
    if namespace is not None:
        args["namespace"] = namespace
    answer = asyncio.run(
        mcp_call._call_tool(1, {"name": tool, "arguments": args}, auth=_platform_admin())
    )
    result = answer["result"]
    assert result["isError"] and not ran
    body = result["structuredContent"]
    assert body["code"] == "VALIDATION_FAILED"
    assert [list(e["loc"]) for e in body["errors"]] == [["namespace"]]


# What each tracker op's stand-in handler answers.
_TRACKER_OUTPUTS: dict[str, dict[str, Any]] = {
    "tracker.item": {"items": [], "unknown": []},
    "tracker.source.list": {},
    "tracker.contract": {"database": "d"},
}


def _tracker_call(
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
    op_name: str = "tracker.item",
    tracker_org: str = "acme",
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """A call of the tracker op `op_name` over MCP from `_platform_admin`, whose default
    is `o/alice`, on a deployment whose tracker org is `tracker_org`: its result, and the
    (org, namespace) its handler ran in ("" for an op that takes no namespace)."""
    import dataclasses

    import server.transport.mcp_call as mcp_call
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.settings import settings
    from tests.unit.ch_fake import RecordingCH

    op = OPERATIONS_BY_NAME[op_name]
    ran: list[tuple[str, str]] = []

    async def _handler(inp: Any) -> Any:
        ran.append((inp.org, getattr(inp, "namespace", "")))
        return op.output_model(**_TRACKER_OUTPUTS[op_name])

    async def _defaults(auth: Any, client_name: Any = None) -> dict[str, Any]:
        return {"org": "o", "namespace": "alice", "agent": "a"}

    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME, op.mcp_tool_name, dataclasses.replace(op, handler=_handler)
    )
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(settings, "tracker_org", tracker_org)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    RecordingCH(strict=False).install(monkeypatch)
    params = {"name": op.mcp_tool_name, "arguments": arguments}
    answer = asyncio.run(mcp_call._call_tool(1, params, auth=_platform_admin()))
    return answer["result"], ran


def test_a_tracker_call_naming_no_org_runs_in_the_tracker_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As over HTTP (`gates.org_for_op`): no default fills in the caller's org."""
    result, ran = _tracker_call(monkeypatch, {"namespace": "tracker-acme", "numbers": [1]})
    assert result["isError"] is False, result
    assert ran == [("acme", "tracker-acme")]


def test_a_tracker_call_acting_in_another_org_gets_no_default_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default is a namespace of the caller's org, and a tracker call naming no org acts
    in the tracker org: one naming no namespace fails validation naming it, as over HTTP."""
    result, ran = _tracker_call(monkeypatch, {"numbers": [1]})
    assert result["isError"] and not ran
    body = result["structuredContent"]
    assert body["code"] == "VALIDATION_FAILED"
    assert [list(e["loc"]) for e in body["errors"]] == [["namespace"]]


def test_a_tracker_call_in_the_callers_org_takes_the_default_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where the tracker org is the caller's, a tracker call naming no org and no namespace
    acts in the caller's org, so the default namespace fills in."""
    result, ran = _tracker_call(monkeypatch, {"numbers": [1]}, tracker_org="o")
    assert result["isError"] is False, result
    assert ran == [("o", "alice")]


@pytest.mark.parametrize("op_name", ["tracker.source.list", "tracker.contract"])
def test_a_tracker_op_whose_org_is_required_runs_in_the_callers_org(
    monkeypatch: pytest.MonkeyPatch, op_name: str
) -> None:
    """MCP hides `org` from the tool's schema and help, so a call cannot name the org a
    required field asks for: the caller's fills it in, not the tracker org."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.mcp_schemas import _HIDDEN_IDENTITY_PROPS

    assert OPERATIONS_BY_NAME[op_name].input_model.model_fields["org"].is_required()
    assert "org" in _HIDDEN_IDENTITY_PROPS
    result, ran = _tracker_call(monkeypatch, {}, op_name)
    assert result["isError"] is False, result
    assert ran == [("o", "")]


@pytest.mark.parametrize("org", ["acme", " acme "])
@pytest.mark.parametrize("who", ["platform_admin", "org_wide_writer"])
@pytest.mark.parametrize(
    ("fanout", "namespace"), [(("team-a", "HOME"), "HOME"), (("team-a",), "team-a")]
)
def test_a_search_naming_another_org_addresses_that_orgs_fanout(
    monkeypatch: pytest.MonkeyPatch,
    org: str,
    who: str,
    fanout: tuple[str, ...],
    namespace: str | None,
) -> None:
    """`loom_search` takes no namespace (the screen drops one), so a search naming another
    org searches the caller's namespaces there, its home first. A padded org is that org,
    as the gates read it."""
    from types import SimpleNamespace

    import server.auth.fanout as fanout_mod
    from server.transport.mcp_auth import _screen_tool_call

    asked: list[str] = []
    auth = _platform_admin() if who == "platform_admin" else _org_wide_writer()
    home = auth.subject.split("@")[0]  # the namespace named after the caller
    fanout = tuple(home if ns == "HOME" else ns for ns in fanout)
    namespace = home if namespace == "HOME" else namespace

    async def _fanout(org: str, *a: Any, **k: Any) -> Any:
        asked.append(org)
        return SimpleNamespace(namespaces=fanout)

    monkeypatch.setattr(fanout_mod, "resolve_fanout", _fanout)
    import server.transport.mcp_call as mcp_call
    from server.transport.mcp_identity import default_namespace_note

    notes: list[dict[str, str]] = []
    note = mcp_call.note_default_namespace

    def _note(filled: bool, ns: str, a: Any) -> None:
        note(filled, ns, a)
        notes.append(default_namespace_note())

    monkeypatch.setattr(mcp_call, "note_default_namespace", _note)
    args: dict[str, Any] = {"org": org, "namespace": "alice", "query": "q"}
    req = {"params": {"name": "loom_search", "arguments": args}}
    assert asyncio.run(_screen_tool_call(req, auth)) is None
    assert "namespace" not in args
    for scope in ("all_mine", "this"):
        asked.clear()
        bound = _bind(monkeypatch, "search.query", {**args, "namespace_scope": scope}, auth)
        assert (bound["org"].strip(), bound.get("namespace"), asked) == (
            "acme",
            namespace,
            ["acme"],
        )
        # The result notes a namespace the search landed on that is not the caller's own.
        away = namespace not in (None, home)
        assert notes[-1] == ({"namespace_defaulted": namespace} if away else {})


@pytest.mark.parametrize("scope", [None, "all_mine", "this"])
def test_a_search_reaching_none_of_its_namespaces_in_another_org_is_refused_as_empty(
    monkeypatch: pytest.MonkeyPatch, scope: str | None
) -> None:
    """The screen drops a namespace from `loom_search`, so asking for one would loop: the
    refusal says the search has nothing to search there and asks for no argument, and the
    ledger row is written as for a fan-out that could not be read."""
    from types import SimpleNamespace

    import server.auth.fanout as fanout_mod
    import server.transport.mcp_call as mcp_call

    async def _fanout(org: str, *a: Any, **k: Any) -> Any:
        return SimpleNamespace(namespaces=())

    rows: list[tuple[str, str]] = []
    monkeypatch.setattr(fanout_mod, "resolve_fanout", _fanout)
    monkeypatch.setattr(
        mcp_call,
        "emit_token_refusal",
        lambda op, auth, *, error_code, request_id="", **k: rows.append((op, error_code)),
    )
    args: dict[str, Any] = {"org": "acme", "query": "q"}
    if scope is not None:
        args["namespace_scope"] = scope
    with pytest.raises(LoomValidationError) as refused:
        _bind(monkeypatch, "search.query", args, _platform_admin())
    assert refused.value.message == (
        "loom_search reaches none of your namespaces in org 'acme', so it has nothing to "
        "search there"
    )
    assert rows == [("search.query", "VALIDATION_FAILED")]
    assert "namespace" not in args


@pytest.mark.parametrize(
    ("org", "away"), [(None, False), ("o", False), ("acme", True), (" acme ", True)]
)
def test_the_screens_refusal_in_another_org_never_advises_omitting_the_namespace(
    monkeypatch: pytest.MonkeyPatch, org: str | None, away: bool
) -> None:
    """Omitting the namespace there would only fail validation (no default fills it), so
    the screen's refusal names the grant alone; in the caller's org it keeps the advice."""
    from server.transport import mcp_auth

    async def _refused(auth: Any, org: str, ns: str) -> tuple[bool, bool]:
        return False, False

    monkeypatch.setattr(mcp_auth, "_may_read", _refused)
    monkeypatch.setattr(mcp_auth, "_ledger_refusal", lambda *a, **k: None)
    args: dict[str, Any] = {"namespace": "team", "agent": "a", "memory_key": "k"}
    if org is not None:
        args["org"] = org
    req = {"id": 1, "params": {"name": "loom_memory_get", "arguments": args}}
    out = asyncio.run(mcp_auth._screen_tool_call(req, _platform_admin()))
    assert out is not None
    body = out["result"]["structuredContent"]
    assert body["code"] == "NAMESPACE_NOT_ACCESSIBLE"
    assert ("Omit the namespace argument" in body["error"]) is not away


def test_a_search_naming_another_org_raises_when_its_fanout_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No default stands in there, so a failed fan-out read is the server's 503, not a
    validation failure telling the caller to name a namespace it cannot name."""
    import server.auth.fanout as fanout_mod

    async def _down(org: str, *a: Any, **k: Any) -> Any:
        raise BackendUnavailableError("grants could not be read", operation="grant_map")

    import server.transport.mcp_call as mcp_call

    rows: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        mcp_call,
        "emit_token_refusal",
        lambda op, auth, *, error_code, request_id="", **k: rows.append(
            (op, error_code, request_id)
        ),
    )
    monkeypatch.setattr(fanout_mod, "resolve_fanout", _down)
    with pytest.raises(BackendUnavailableError):
        _bind(monkeypatch, "search.query", {"org": "acme", "query": "q"}, _platform_admin())
    [(op, code, request_id)] = rows
    assert (op, code) == ("search.query", BackendUnavailableError.code) and request_id
    # In the caller's org the default stands: the search runs on it, and nothing is ledgered.
    bound = _bind(monkeypatch, "search.query", {"query": "q"}, _platform_admin())
    assert (bound["org"], bound["namespace"], len(rows)) == ("o", "alice", 1)


@pytest.mark.parametrize("error", ["wrong_cell", "too_long"])
def test_the_callers_own_fanout_error_in_another_org_answers_as_a_tool_error(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    """An org another cell holds, or a name past the limit, is the caller's to fix: the
    search answers it as a tool error with its code, as the gate would, never an
    unframed exception that loses a batch's other answers."""
    import dataclasses

    import server.auth.fanout as fanout_mod
    import server.transport.mcp_call as mcp_call
    from server.core.errors import ValidationError, WrongCellError
    from server.settings import settings
    from tests.unit.ch_fake import RecordingCH

    raised = WrongCellError("acme") if error == "wrong_cell" else ValidationError("org too long")
    ran: list[Any] = []
    rows: list[str] = []

    async def _refused(org: str, *a: Any, **k: Any) -> Any:
        raise raised

    async def _handler(inp: Any) -> Any:
        ran.append(inp)

    async def _defaults(auth: Any, client_name: Any = None) -> dict[str, Any]:
        return {"org": "o", "namespace": "alice", "agent": "a"}

    tool = "loom_search"
    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME,
        tool,
        dataclasses.replace(mcp_call.TOOLS_BY_NAME[tool], handler=_handler),
    )
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(fanout_mod, "resolve_fanout", _refused)
    monkeypatch.setattr(
        mcp_call,
        "emit_token_refusal",
        lambda op, auth, *, error_code, **k: rows.append(error_code),
    )
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    RecordingCH(strict=False).install(monkeypatch)
    args = {"org": "acme", "query": "q"}
    answer = asyncio.run(
        mcp_call._call_tool(1, {"name": tool, "arguments": args}, auth=_platform_admin())
    )
    result = answer["result"]
    assert result["isError"] and not ran
    assert result["structuredContent"]["code"] == raised.code
    assert rows == [raised.code]


def test_a_search_naming_another_cells_org_answers_wrong_cell_not_nothing_to_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a cell, another cell's org reads no namespaces here: the search answers
    WRONG_CELL naming the org's cell, as the gate would, before an empty fan-out could
    refuse it as having nothing to search. A padded org is that org."""
    from types import SimpleNamespace

    import server.auth.fanout as fanout_mod
    import server.auth.tenancy as tenancy
    import server.transport.mcp_call as mcp_call
    from server.core.errors import WrongCellError
    from server.settings import settings

    async def _empty(org: str, *a: Any, **k: Any) -> Any:
        return SimpleNamespace(namespaces=())

    rows: list[str] = []
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(tenancy, "_held", set())
    monkeypatch.setattr(tenancy, "_not_held", {})
    monkeypatch.setattr(tenancy, "_elsewhere", {"acme": "us-1"})
    monkeypatch.setattr(fanout_mod, "resolve_fanout", _empty)
    monkeypatch.setattr(
        mcp_call,
        "emit_token_refusal",
        lambda op, auth, *, error_code, request_id="", **k: rows.append(error_code),
    )
    args = {"org": " acme ", "query": "q"}
    with pytest.raises(WrongCellError) as refused:
        _bind(monkeypatch, "search.query", args, _platform_admin())
    assert "'acme'" in str(refused.value) and "'us-1'" in str(refused.value)
    assert rows == ["WRONG_CELL"]


def test_a_search_in_another_org_for_a_refused_subject_answers_the_gates_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate checks the subject a token acts for before the org's cell: a search
    naming another org does the same, so a deprovisioned subject learns nothing of where
    the org is placed and records nothing for it."""
    import dataclasses

    import server.auth.authz as authz
    import server.auth.tenancy as tenancy
    import server.transport.mcp_call as mcp_call
    from server.settings import settings
    from tests.unit.ch_fake import RecordingCH

    held: list[Any] = []
    rows: list[str] = []
    ran: list[Any] = []

    async def _refused(auth: Any, org: Any) -> None:
        raise authz.ActedForRefused("deprovisioned")

    async def _ensure_held(org: Any, auth: Any) -> None:
        held.append(org)

    async def _handler(inp: Any) -> Any:
        ran.append(inp)

    async def _defaults(auth: Any, client_name: Any = None) -> dict[str, Any]:
        return {"org": "o", "namespace": "alice", "agent": "a"}

    tool = "loom_search"
    monkeypatch.setitem(
        mcp_call.TOOLS_BY_NAME,
        tool,
        dataclasses.replace(mcp_call.TOOLS_BY_NAME[tool], handler=_handler),
    )
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    monkeypatch.setattr(authz, "check_acted_for", _refused)
    monkeypatch.setattr(tenancy, "ensure_held", _ensure_held)
    monkeypatch.setattr(
        mcp_call,
        "emit_token_refusal",
        lambda op, auth, *, error_code, **k: rows.append(error_code),
    )
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    RecordingCH(strict=False).install(monkeypatch)
    args = {"org": "acme", "query": "q"}
    answer = asyncio.run(
        mcp_call._call_tool(1, {"name": tool, "arguments": args}, auth=_platform_admin())
    )
    result = answer["result"]
    assert result["isError"] and not ran and held == []
    assert result["structuredContent"]["code"] == "AUTH_INSUFFICIENT"
    assert rows == ["AUTH_INSUFFICIENT"]


@pytest.mark.parametrize("namespace", [None, "-", ""])
def test_a_failed_fanout_in_another_org_is_a_503_whatever_it_raised(
    monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """A raw driver error or a bug is not the caller's either: it answers 503, never a
    bare 500. A blank or "-" namespace names none, as the gates read it."""
    import server.auth.fanout as fanout_mod

    async def _broken(org: str, *a: Any, **k: Any) -> Any:
        raise RuntimeError("Code: 241. Memory limit exceeded")

    monkeypatch.setattr(fanout_mod, "resolve_fanout", _broken)
    args: dict[str, Any] = {"org": "acme", "query": "q", "namespace_scope": "this"}
    if namespace is not None:
        args["namespace"] = namespace
    with pytest.raises(BackendUnavailableError) as raised:
        _bind(monkeypatch, "search.query", args, _platform_admin())
    assert isinstance(raised.value.__cause__, RuntimeError)


def test_a_filled_default_moves_to_the_callers_home_among_its_fanout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import server.auth.fanout as fanout_mod

    auth = _platform_admin()
    home = auth.subject.split("@")[0]

    async def _fanout(org: str, *a: Any, **k: Any) -> Any:
        return SimpleNamespace(namespaces=("alice", home))

    monkeypatch.setattr(fanout_mod, "resolve_fanout", _fanout)
    bound = _bind(monkeypatch, "search.query", {"query": "q"}, auth)
    assert (bound["org"], bound["namespace"]) == ("o", home)


def test_an_optional_namespace_op_naming_another_org_runs_org_wide_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    model = OPERATIONS_BY_NAME["learnings.quality"].input_model
    assert not model.model_fields["namespace"].is_required()
    bound = _bind(monkeypatch, "learnings.quality", {"org": "acme"}, _platform_admin())
    assert (bound["org"], bound.get("namespace")) == ("acme", None)
    model.model_validate(bound)  # valid as filled: the handler runs its org-wide rollup


@pytest.mark.parametrize(
    ("make", "crosses"),
    [
        (_platform_admin, True),
        (_org_wide_writer, True),
        (lambda: _list_token("alice", ("alice",)), False),
        (lambda: None, False),
    ],
    ids=["platform-admin", "org-wide", "org-token", "no-token"],
)
def test_the_primer_names_the_other_org_limit_only_to_a_caller_that_may_act_there(
    monkeypatch: pytest.MonkeyPatch, make: Any, crosses: bool
) -> None:
    """A platform admin or an org-wide token gets no default namespace in another org, so
    each primer's default line says so; an org token is refused there (`ORG_MISMATCH`) and a
    call with no token takes the default in any org, so theirs stay as they were."""
    from server.transport import mcp_identity, mcp_primer

    async def _default(auth: Any, org: str) -> tuple[str, list[str]]:
        return "alice", []

    monkeypatch.setattr(mcp_identity, "default_and_readable", _default)
    monkeypatch.setattr(mcp_identity, "caller_org", lambda auth: "o")  # single-user with none
    defaults = asyncio.run(mcp_identity._caller_defaults(make(), assistant=False))
    assert defaults is not None
    lines = [
        mcp_primer._assistant_defaults(defaults),
        mcp_primer._defaults_clause(defaults),
        mcp_primer._coding_workspace_line(defaults),
        asyncio.run(mcp_identity._caller_default_context(None, defaults)),
    ]
    note = f"A call naming an org other than `{defaults['org']}` gets no default namespace."
    assert [note in line for line in lines] == [crosses] * 4


def test_a_default_the_registry_could_not_check_is_a_retry_never_another_namespace(
    _inputs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A platform admin's saved pick that only platform authority reaches is checked at
    writer against the repository registry. With the registry unreadable the default is a
    503 to retry, never the next candidate (the claim's `alice`), where writes would land."""
    from server.code.app.index import repo_registry
    from server.core import grant_cache

    async def _no_grants(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={})

    async def _unprovisioned(*_a: Any, **_k: Any) -> str:
        return ""

    monkeypatch.setattr(grant_cache, "_read", _no_grants)
    monkeypatch.setattr(home, "_provisioned", _unprovisioned)
    _inputs["kinds"].update({"team": "memory"})
    _inputs["saved"] = "team"
    assert asyncio.run(home.default_namespace(_platform_admin(), "o")) == "team"

    async def _down(org: str, namespace: str) -> bool:
        raise OSError("connection reset")

    monkeypatch.setattr(repo_registry, "registered", _down)
    with pytest.raises(BackendUnavailableError):
        asyncio.run(home.default_namespace(_platform_admin(), "o"))
