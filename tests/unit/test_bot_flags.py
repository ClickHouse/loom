"""A bot's flags (`server/auth/bot_flags.py`): read from its row, copied into its tokens,
read back from them, and refused where this build cannot enforce them.

This build enforces `read_only`, `grants_only`, `acting_for` and `require_audience`: a
grants-only bot's grant ops pass to their own checks, a content read is refused in a missing
namespace's words and every other op 403 `grants_only`, and a token with any other narrowing
flag, or one it cannot read, is refused 503 `bot_flags_pending` with a 30-second retry. The
run record's flags travel in a token and narrow nothing. Row-only attributes never enter a
token and are read through `for_subject`. A replace names each flag it would drop."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.auth import authz, bot_flags, machines
from server.auth.bot_flags import NO_FLAGS, BotFlagRefusal, BotFlags
from server.auth.jwt import AuthInfo, BotFlagsPending, TokenError, mint_token, verify_token
from server.core import instances
from server.core.errors import BackendUnavailableError
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.clock_fake import ManualClock

# Each flag a token carries on its own, as a row stores it and as the token carries it.
_EACH = [
    (BotFlags(read_only=True), {"read_only": 1}, {"read_only": True}),
    (
        BotFlags(grants_only=True),
        {"grants_only": 1},
        {"grants_only": True, "grants_only_max_role": "viewer"},
    ),
    (
        BotFlags(grants_only=True, grants_only_max_role=Role.WRITER),
        {"grants_only": 1, "grants_only_max_role": "writer"},
        {"grants_only": True, "grants_only_max_role": "writer"},
    ),
    (BotFlags(acting_for="strict"), {"acting_for": "strict"}, {"acting_for": "strict"}),
    (BotFlags(require_audience=True), {"require_audience": 1}, {"require_audience": True}),
    (BotFlags(companion_writer="w"), {"companion_writer": "w"}, {"companion_writer": "w"}),
    (
        BotFlags(declares_derivation=True),
        {"declares_derivation": 1},
        {"declares_derivation": True},
    ),
    (BotFlags(isolates_contexts=True), {"isolates_contexts": 1}, {"isolates_contexts": True}),
]


def _bot(flags: BotFlags = NO_FLAGS) -> AuthInfo:
    return AuthInfo(
        subject="sa:triage",
        org="acme",
        namespaces=("team",),
        roles=(),
        ns_roles=(("team", "admin"),),
        is_service_account=True,
        bot_flags=flags,
    )


@pytest.fixture(autouse=True)
def _fresh_memo() -> Any:
    authz._ENDED.clear()
    yield
    authz._ENDED.clear()


def test_a_row_without_the_columns_is_an_unflagged_bot() -> None:
    assert bot_flags.from_row({"name": "triage", "org": "acme"}) == NO_FLAGS
    assert not NO_FLAGS.any_set() and bot_flags.label(NO_FLAGS) == ""


def test_an_unflagged_bots_token_carries_no_claim() -> None:
    """Fails when an unflagged bot's token gains a claim, which a build before the flags
    would not read."""
    assert bot_flags.to_claim(NO_FLAGS) is None
    row_only = BotFlags(
        delegation="consented",
        public_client=True,
        client_id_url="https://bot.example.com/client.json",
        redirect_uris=("https://bot.example.com/back",),
        reads_as=("support",),
        audience_groups=("ops",),
    )
    # Row-only attributes never enter a token, and none of them refuses one.
    assert row_only.any_set() and bot_flags.to_claim(row_only) is None
    assert bot_flags.unenforced(row_only) == frozenset()


@pytest.mark.parametrize(("flags", "row", "claim"), _EACH)
def test_each_flag_reads_the_same_from_its_row_and_its_token(
    flags: BotFlags, row: dict[str, Any], claim: dict[str, Any]
) -> None:
    assert bot_flags.from_row(row) == flags
    assert bot_flags.to_claim(flags) == claim
    assert bot_flags.from_claim(claim) == flags
    assert flags.any_set()


@pytest.mark.parametrize(
    "flags",
    [
        NO_FLAGS,
        *(flags for flags, _, _ in _EACH),
        BotFlags(
            delegation="consented",
            public_client=True,
            client_id_url="https://bot.example.com/client.json",
            redirect_uris=("https://bot.example.com/back",),
            reads_as=("support",),
            audience_groups=("ops",),
        ),
    ],
)
def test_the_row_a_writer_stores_reads_back_as_the_same_flags(flags: BotFlags) -> None:
    """Fails when a writer of a bot's row stores a flag in words its readers do not read
    back, or leaves out a column the stores write."""
    row = bot_flags.to_row(flags)
    assert set(row) == set(bot_flags.COLUMNS)
    assert bot_flags.from_row(row) == flags


def test_a_row_stores_each_words_default_as_empty() -> None:
    row = bot_flags.to_row(NO_FLAGS)
    assert (row["grants_only_max_role"], row["acting_for"]) == ("", "")


def test_a_false_in_a_claim_reads_as_unset() -> None:
    claim = {"read_only": False, "grants_only": False, "require_audience": False}
    assert bot_flags.from_claim(claim) == NO_FLAGS
    assert bot_flags.from_claim({"acting_for": "attribution"}) == NO_FLAGS
    assert bot_flags.from_claim(None) == NO_FLAGS


@pytest.mark.parametrize(
    ("claim", "unknown"),
    [
        ({"reads_as": ["support"]}, ("reads_as",)),
        ({"acting_for": "x"}, ("acting_for",)),
        ({"grants_only": True, "grants_only_max_role": "admin"}, ("grants_only_max_role",)),
        ({"read_only": "yes"}, ("read_only",)),
        ({"grants_only": 1}, ("grants_only",)),
    ],
)
def test_a_claim_this_build_cannot_read_refuses(
    claim: dict[str, Any], unknown: tuple[str, ...]
) -> None:
    """Fails when a claim key or value this build does not know is dropped, which would
    serve the bot wider than the build that minted its token meant."""
    flags = bot_flags.from_claim(claim)
    assert flags.unknown == unknown
    assert set(unknown) <= bot_flags.unenforced(flags)
    with pytest.raises(BotFlagsPending):
        bot_flags.check_enforced(_bot(flags))


def test_a_row_word_this_build_cannot_read_gives_a_token_it_refuses() -> None:
    flags = bot_flags.from_row({"acting_for": "later", "grants_only_max_role": "owner"})
    assert flags.unknown == ("grants_only_max_role", "acting_for")
    claim = bot_flags.to_claim(flags)
    assert claim == {"grants_only_max_role": True, "acting_for": True}
    assert set(bot_flags.from_claim(claim).unknown) == {"grants_only_max_role", "acting_for"}


@pytest.mark.parametrize("claim", ["grants_only", ["grants_only"], 1])
def test_a_claim_that_is_no_object_is_an_invalid_token(claim: object) -> None:
    with pytest.raises(TokenError):
        bot_flags.from_claim(claim)


@pytest.mark.parametrize(
    "flags",
    [
        BotFlags(unknown=("later",)),
        BotFlags(require_audience=True, unknown=("later",)),
        BotFlags(grants_only=True, unknown=("grants_only",)),
    ],
)
def test_a_flag_this_build_does_not_enforce_is_refused_with_a_retry(flags: BotFlags) -> None:
    with pytest.raises(BotFlagsPending) as e:
        bot_flags.check_enforced(_bot(flags))
    assert e.value.reason == "bot_flags_pending"
    assert e.value.retry_after_s == 30
    assert "retry in 30 s" in str(e.value)


@pytest.mark.parametrize(
    "flags",
    [
        NO_FLAGS,
        BotFlags(grants_only=True, grants_only_max_role=Role.WRITER),
        BotFlags(read_only=True),
        BotFlags(acting_for="strict"),
        BotFlags(read_only=True, acting_for="strict"),
        BotFlags(require_audience=True),
        BotFlags(read_only=True, acting_for="strict", require_audience=True),
        BotFlags(reads_as=("support",)),
        # The run record's flags narrow nothing: a token with them is served.
        BotFlags(companion_writer="w", declares_derivation=True),
        BotFlags(read_only=True, companion_writer="w"),
    ],
)
def test_a_token_whose_flags_this_build_enforces_is_served(flags: BotFlags) -> None:
    bot_flags.check_enforced(_bot(flags))


def test_this_build_enforces_and_sets_require_audience() -> None:
    """Fails when a bot that requires an audience is refused 503 by this build, which
    refuses its calls that answer content and name none, or when `bots.create` cannot set
    the flag."""
    assert "require_audience" in bot_flags.ENFORCED
    assert bot_flags.unenforced(BotFlags(require_audience=True)) == frozenset()
    assert "require_audience" in bot_flags.SETTABLE
    # The flag waits for the fleet at its own file, not at the earlier flags' gate.
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    gate = f"{bot_flags.REQUIRE_AUDIENCE_MIGRATION}_require_audience_gate.sql"
    assert (migrations / gate).is_file()
    assert bot_flags.REQUIRE_AUDIENCE_MIGRATION > bot_flags.BOT_FLAGS_MIGRATION


@pytest.mark.parametrize(
    ("roles", "ns_roles"),
    [(["admin"], None), ([], {"team": "writer", "docs": "admin"})],
    ids=["flat", "scoped"],
)
@pytest.mark.parametrize("read_only", [True, False])
async def test_a_read_only_token_is_served_at_viewer_whichever_build_minted_it(
    monkeypatch: pytest.MonkeyPatch,
    roles: list[str],
    ns_roles: dict[str, str] | None,
    read_only: bool,
) -> None:
    """Fails when a token whose claim reads `read_only` is served a write because the roles
    it names reach writer: the claim alone holds it at viewer, whichever build minted it."""
    from server.auth import tenancy

    async def _none(*_: Any, **__: Any) -> None:
        return None

    async def _no(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(tenancy, "acted_for_and_held", _none)
    monkeypatch.setattr(authz, "may_be_restricted", _no)
    monkeypatch.setattr(authz, "_standard_code_read", _no)
    monkeypatch.setattr(authz, "claim_cap", _none)
    monkeypatch.setattr(authz, "_is_code_namespace", lambda _org, _ns: False)
    secret = "s3" * 16
    claim = {"read_only": True} if read_only else None
    token = mint_token(
        "sa:triage",
        "acme",
        ["team", "docs"],
        roles,
        ns_roles=ns_roles,
        bot_flags=claim,
        secret=secret,
    )
    auth = verify_token(token, secret=secret)
    write = OPERATIONS_BY_NAME["memory.set"].required_role
    for ns in ("team", "docs"):
        await authz.check_authorized(auth, Role.VIEWER, "acme", ns, known_grant=None)
        if not read_only:
            await authz.check_authorized(auth, write, "acme", ns, known_grant=None)
            continue
        with pytest.raises(PermissionError):
            await authz.check_authorized(auth, write, "acme", ns, known_grant=None)


@pytest.mark.parametrize("op", ["code.search", "memory.search", "knowledge.search"])
def test_a_grants_only_read_is_refused_as_a_namespace_that_does_not_exist(op: str) -> None:
    """Fails when a grants-only bot's content read is refused in other words than a missing
    namespace's, or carries the `grants_only` reason: either tells the two apart."""
    operation = OPERATIONS_BY_NAME[op]
    auth = _bot(BotFlags(grants_only=True))
    refused = bot_flags.refusal(auth, operation, "acme", "team")
    assert isinstance(refused, BotFlagRefusal)
    # The gate's words for `nope`, which does not exist and which the claim does not name,
    # though the claim holds `team` at admin.
    missing = authz._scoped_refusal(
        auth, operation.required_role, "acme", "nope", None, cap=None, member_write=False
    )
    assert str(refused) == str(missing).replace("nope", "team")
    assert refused.reason == refused.ledger_refusal == "grants_only_read"
    assert bot_flags.said_reason(refused) is None
    unnamed = bot_flags.refusal(auth, operation, "acme", None)
    assert unnamed is not None and str(unnamed) == authz._denied_message(auth, "acme", "*")


@pytest.mark.parametrize(
    "op",
    [
        "code.repo.set_access",
        "ops.capabilities",
        "memory.delete",
        "erasure.speaker_preview",
        "erasure.request",
        "erasure.export",
    ],
)
def test_a_grants_only_bots_other_op_is_refused_with_its_reason(op: str) -> None:
    refused = bot_flags.refusal(
        _bot(BotFlags(grants_only=True)), OPERATIONS_BY_NAME[op], "acme", "team"
    )
    assert isinstance(refused, BotFlagRefusal)
    assert refused.reason == refused.ledger_refusal == "grants_only"
    assert bot_flags.said_reason(refused) == "grants_only"
    assert str(refused) == f"{op} is not open to a grants-only bot"


@pytest.mark.parametrize("method", ["prompts/get", "resources/read"])
async def test_a_grants_only_bots_prompt_or_resource_is_refused_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Fails when a grants-only bot reads an MCP prompt or resource, which serve memory
    routing and the caller's profile, or is refused without its reason or uncounted."""
    from server.transport import mcp

    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        bot_flags,
        "record_auth_refusal",
        lambda e, *, transport, surface: counted.append((e.reason, transport)),
    )
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
    out = await mcp._dispatch_request(request, _bot(BotFlags(grants_only=True)))
    assert out is not None
    data = out["error"]["data"]
    assert (data["code"], data["reason"]) == ("AUTH_INSUFFICIENT", "grants_only")
    assert counted == [("grants_only", "mcp")]


@pytest.mark.parametrize("op", sorted(bot_flags.PERSON_ERASURE_OPS))
@pytest.mark.parametrize("namespace", ["team", "nope", None])
def test_the_person_erasure_is_refused_alike_whatever_it_names(
    op: str, namespace: str | None
) -> None:
    """Fails when a grants-only bot's person erasure is answered as a missing namespace,
    or in words that change with the namespace it names: the 403 says nothing of it."""
    refused = bot_flags.refusal(
        _bot(BotFlags(grants_only=True)), OPERATIONS_BY_NAME[op], "acme", namespace
    )
    assert isinstance(refused, BotFlagRefusal)
    assert (refused.reason, str(refused)) == (
        "grants_only",
        f"{op} is not open to a grants-only bot",
    )


@pytest.mark.parametrize("op", sorted(bot_flags.GRANT_OPS))
def test_a_grants_only_bots_grant_ops_pass_to_their_own_checks(op: str) -> None:
    auth = _bot(BotFlags(grants_only=True))
    assert bot_flags.refusal(auth, OPERATIONS_BY_NAME[op], "acme", "team") is None


def test_a_grants_only_bot_is_refused_every_op_but_the_grant_ops() -> None:
    """Fails when the op gate serves a grants-only bot an op beyond the grant ops, or
    refuses it one of them, or when the refusal the gate words disagrees with the one the
    MCP screen reads."""
    auth = _bot(BotFlags(grants_only=True))
    served = {n for n, op in OPERATIONS_BY_NAME.items() if not bot_flags.refuses_op(auth, op)}
    assert served == bot_flags.GRANT_OPS
    for op in OPERATIONS_BY_NAME.values():
        refused = bot_flags.refusal(auth, op, "acme", "team")
        assert (refused is not None) == bot_flags.refuses_op(auth, op), op.name


@pytest.mark.parametrize("most", [Role.VIEWER, Role.WRITER])
def test_a_grants_only_bot_refuses_routes_at_either_maximum(most: Role) -> None:
    flags = BotFlags(grants_only=True, grants_only_max_role=most)
    assert bot_flags.refuses(_bot(flags))


@pytest.mark.parametrize(("op", "screened"), [("grants.list", True), ("memory.search", False)])
async def test_the_mcp_screen_reads_a_grants_only_bots_namespace_for_a_grant_op_alone(
    monkeypatch: pytest.MonkeyPatch, op: str, screened: bool
) -> None:
    """Fails when the MCP namespace screen skips a grants-only bot's grant op, which the
    op gate serves, or reads a namespace for its content read, which the op gate refuses
    whatever it names."""
    from server.transport import mcp_auth
    from server.transport.mcp_op import TOOLS_BY_NAME

    seen: list[str] = []

    async def screen(*args: Any, **_: Any) -> None:
        seen.append(str(args[1]))

    monkeypatch.setattr(mcp_auth, "_screen_namespace", screen)
    tool = next(name for name, o in TOOLS_BY_NAME.items() if o.name == op)
    params = {"name": tool, "arguments": {"org": "acme", "namespace": "team"}}
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    assert await mcp_auth._screen_tool_call(call, _bot(BotFlags(grants_only=True))) is None
    assert seen == ([tool] if screened else [])


@pytest.mark.parametrize("op_name", ["code.search", "knowledge.vector_search_set"])
async def test_a_grants_only_bots_branch_name_is_resolved_for_no_op_the_gate_refuses(
    op_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `<repository>@<branch>` namespace is resolved for a grants-only bot's
    call of an op the gate refuses whatever it names, a code op or a vector search op: an
    unindexed branch would answer the repository's branches, where the gate answers its
    own refusal. An unflagged bot's call still resolves it."""
    from server.transport import gates
    from server.transport import namespace_resolve as nr

    asked: list[str] = []

    async def resolve(org: str, name: str, readable: Any, hidden: Any) -> str:
        asked.append(name)
        return "code-main"

    monkeypatch.setattr(nr, "resolve_branch", resolve)
    op = OPERATIONS_BY_NAME[op_name]
    args = {"org": "acme", "namespace": "acme/app@main"}
    assert await gates.with_branch_name(op, args, _bot(BotFlags(grants_only=True))) is args
    assert asked == []
    named = await gates.with_branch_name(op, args, _bot())
    assert (named["namespace"], asked) == ("code-main", ["acme/app@main"])


def test_any_other_token_has_no_bot_flag_refusal() -> None:
    for flags in (
        NO_FLAGS,
        BotFlags(reads_as=("support",)),
        BotFlags(read_only=True),
        BotFlags(acting_for="strict"),
    ):
        assert not bot_flags.refuses(_bot(flags))
        for op in ("code.search", "grants.create"):
            assert not bot_flags.refuses_op(_bot(flags), OPERATIONS_BY_NAME[op])
            assert bot_flags.refusal(_bot(flags), OPERATIONS_BY_NAME[op], "acme", "team") is None
    assert bot_flags.said_reason(PermissionError("no")) is None


def test_the_wire_shape_holds_every_key_and_the_row_alone_its_delegation() -> None:
    token = bot_flags.flags_out(NO_FLAGS, row=False)
    assert token == {
        "read_only": False,
        "grants_only": False,
        "grants_only_max_role": "viewer",
        "acting_for": "attribution",
        "require_audience": False,
        "companion_writer": "",
        "declares_derivation": False,
        "isolates_contexts": False,
        "unknown": [],
    }
    assert bot_flags.flags_out(NO_FLAGS, row=True) == {**token, "delegation": ""}
    consented = BotFlags(delegation="consented", unknown=("later",))
    assert bot_flags.flags_out(consented, row=True)["delegation"] == "consented"
    assert bot_flags.flags_out(consented, row=False)["unknown"] == ["later"]


def test_one_wording_names_every_flag() -> None:
    every = BotFlags(read_only=True, grants_only=True, acting_for="strict", require_audience=True)
    assert bot_flags.label(every) == (
        "read-only, grants only (max viewer), strict acting-for, requires an audience"
    )
    writer = BotFlags(grants_only=True, grants_only_max_role=Role.WRITER, reads_as=("support",))
    assert bot_flags.label(writer) == "grants only (max writer)"
    assert bot_flags.label(BotFlags(delegation="consented")) == "reads as consenting people"
    runs = BotFlags(read_only=True, companion_writer="scribe", declares_derivation=True)
    assert bot_flags.label(runs) == "read-only, writes through scribe, declares derivation"
    assert bot_flags.label(BotFlags(isolates_contexts=True)) == "keeps contexts apart"


def test_a_replace_without_the_context_flag_names_it() -> None:
    old = BotFlags(isolates_contexts=True)
    assert bot_flags.dropped(old, NO_FLAGS) == ("--isolates-contexts",)
    assert bot_flags.dropped(old, old) == ()


@pytest.mark.parametrize(("fleet", "said"), [(True, "enforced"), (False, "pending")])
async def test_the_fleet_state_follows_the_gate_migration(
    monkeypatch: pytest.MonkeyPatch, fleet: bool, said: str
) -> None:
    asked: list[int] = []

    async def fleet_state_cached(migration: int) -> bool:
        asked.append(migration)
        return fleet

    monkeypatch.setattr(instances, "fleet_state_cached", fleet_state_cached)
    assert await bot_flags.state() == said
    assert asked == [bot_flags.BOT_FLAGS_MIGRATION]


async def test_an_unread_fleet_is_pending_and_kept_for_no_later_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fleet that cannot be read lets a flag be set, or holds the answer
    `pending` past the read that failed."""
    from server.core import instances

    current = [{"schema_version": bot_flags.BOT_FLAGS_MIGRATION}]
    answers: list[Any] = [ConnectionError("heartbeats unread"), current]

    async def read_live(*_: Any, **__: Any) -> Any:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(instances, "read_live", read_live)
    monkeypatch.setattr(instances, "get_client", lambda: None)
    assert await bot_flags.state() == "pending"
    assert await bot_flags.state() == "enforced"


async def test_an_enforced_fleet_is_read_once_per_period(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when whoami and `ops.capabilities` read the heartbeats on every call."""
    from server.core import ttl_cache

    clock = ManualClock(t=100.0)
    reads: list[Any] = []

    async def fleet_schema_version(ch: Any) -> int:
        reads.append(ch)
        return bot_flags.BOT_FLAGS_MIGRATION

    monkeypatch.setattr(ttl_cache.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(instances, "fleet_schema_version", fleet_schema_version)
    assert [await bot_flags.state() for _ in range(3)] == ["enforced"] * 3
    assert len(reads) == 1
    clock.advance(instances.FLEET_CACHE_S)
    assert await bot_flags.state() == "enforced" and len(reads) == 2


@pytest.mark.parametrize(
    "subject", ["alice@example.com", "alice", "Alice@Example.com", "user:42", " user:42 "]
)
def test_a_person_is_a_grant_subject_of_a_grants_only_bot(subject: str) -> None:
    assert bot_flags.is_person_subject(subject)


@pytest.mark.parametrize(
    "subject",
    ["group:g", "agent:a", "sa:b", "sa:b:a", "everyone", "public", "Public", "*", "", "unmapped:x"],
)
def test_no_principal_but_a_person_is(subject: str) -> None:
    assert not bot_flags.is_person_subject(subject)


def _row(role: str) -> Any:
    from server.identity.domain.grants import GrantState

    return GrantState(
        role=role, granted_by="ops", status="active", pending_role=None, pending_since=None
    )


def _granter(most: Role = Role.VIEWER) -> AuthInfo:
    return _bot(BotFlags(grants_only=True, grants_only_max_role=most))


def test_a_grant_change_by_any_other_caller_is_not_checked() -> None:
    for auth in (None, _bot(), _bot(BotFlags(read_only=True))):
        assert bot_flags.check_grant_change(auth, subject="group:g", role="admin") is None


@pytest.mark.parametrize(
    ("most", "role", "passes"),
    [
        (Role.VIEWER, "viewer", True),
        (Role.VIEWER, "writer", False),
        (Role.WRITER, "writer", True),
        (Role.VIEWER, "admin", False),
        (Role.WRITER, "admin", False),
        (Role.VIEWER, None, True),
    ],
)
def test_a_grants_only_bot_grants_a_person_at_most_its_maximum(
    most: Role, role: str | None, passes: bool
) -> None:
    if passes:
        check = bot_flags.check_grant_change(_granter(most), subject="alice", role=role)
        assert check is not None
        return
    with pytest.raises(bot_flags.GrantsOnlyRefused) as e:
        bot_flags.check_grant_change(_granter(most), subject="alice", role=role)
    assert e.value.status_code == 403 and e.value.extra == {"reason": "grants_only"}
    assert e.value.ledger_refusal == "grants_only"
    assert (
        str(e.value)
        == f"a grants-only bot grants at most {most.name.lower()} (the grant is {role})"
    )


@pytest.mark.parametrize("subject", ["group:g", "everyone", "public", "agent:a", "sa:b"])
def test_a_grants_only_bot_changes_no_grant_but_a_persons(subject: str) -> None:
    for role in ("viewer", None):
        with pytest.raises(bot_flags.GrantsOnlyRefused, match="for persons only"):
            bot_flags.check_grant_change(_granter(), subject=subject, role=role)


@pytest.mark.parametrize(("most", "held"), [(Role.VIEWER, "writer"), (Role.WRITER, "admin")])
def test_the_live_row_above_the_maximum_is_refused(most: Role, held: str) -> None:
    """Fails when a grants-only bot replaces, lowers or revokes a grant wider than it may
    give, such as the owner's admin grant."""
    for role in ("viewer", None):  # a create with replace, and a revoke
        check = bot_flags.check_grant_change(_granter(most), subject="alice", role=role)
        assert check is not None
        check(_row("viewer"))
        with pytest.raises(bot_flags.GrantsOnlyRefused, match=f"the grant is {held}"):
            check(_row(held))


async def test_a_grants_only_bot_is_known_by_its_trust_and_its_agents(rows: _Rows) -> None:
    rows.bots["granter"] = {"name": "granter", "org": "acme", "grants_only": 1}
    for subject in ("sa:granter", "sa:granter:a1", "SA:Granter"):
        assert await bot_flags.grants_only_bot("acme", subject)
    assert not await bot_flags.grants_only_bot("other", "sa:granter")
    for subject in ("sa:triage", "sa:nobody", "granter", "sa:", "group:granter"):
        assert not await bot_flags.grants_only_bot("acme", subject)


async def test_an_unread_bot_row_refuses_the_grants_only_check(rows: _Rows) -> None:
    rows.fail = True
    with pytest.raises(BackendUnavailableError):
        await bot_flags.grants_only_bot("acme", "sa:granter")


_LATER = "(this release cannot set it; set it from a later one)"


def test_a_replace_names_each_flag_it_would_drop_as_it_is_passed() -> None:
    """Fails when a replace would drop a flag or attribute without naming it, or names it
    in words `loom bot create` does not take."""
    old = BotFlags(
        grants_only=True,
        grants_only_max_role=Role.WRITER,
        acting_for="strict",
        delegation="consented",
        redirect_uris=("https://a.example/cb", "https://b.example/cb"),
        reads_as=("support",),
        audience_groups=("group:eng",),
    )
    assert bot_flags.dropped(old, NO_FLAGS) == (
        "--grants-only writer",
        "--acting-for strict",
        "--delegation consented",
        "--redirect-uri https://a.example/cb",
        "--redirect-uri https://b.example/cb",
        "--reads-as support",
        "--audience-groups group:eng",
    )
    assert bot_flags.dropped(old, old) == ()
    other = BotFlags(
        grants_only=True,
        acting_for="strict",
        delegation="consented",
        redirect_uris=("https://c.example/cb",),
        reads_as=("billing",),
        audience_groups=("group:ops",),
    )
    # Another value is named by the replace: no drop, the viewer maximum included.
    assert bot_flags.dropped(old, other) == ()


def test_every_other_flag_a_replace_would_drop_is_named() -> None:
    old = BotFlags(
        read_only=True,
        require_audience=True,
        public_client=True,
        client_id_url="https://bot.example.com/client.json",
        unknown=("acting_for",),
    )
    assert bot_flags.dropped(old, NO_FLAGS) == (
        "--read-only",
        "--require-audience",
        "--public-client --client-id-url https://bot.example.com/client.json",
        f"acting_for {_LATER}",
    )
    assert bot_flags.dropped(NO_FLAGS, old) == ()


class _Rows:
    """`machines.get` over a few bots, counting reads."""

    def __init__(self) -> None:
        self.reads: list[str] = []
        self.bots: dict[str, dict[str, Any]] = {
            "triage": {
                "name": "triage",
                "org": "acme",
                "reads_as": ["support"],
                "audience_groups": ["ops"],
                "delegation": "consented",
            }
        }
        self.fail = False

    async def get(self, name: str, **_: Any) -> dict[str, Any] | None:
        self.reads.append(name)
        if self.fail:
            raise ConnectionError("store down")
        return self.bots.get(name)


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> _Rows:
    fake = _Rows()
    monkeypatch.setattr(machines, "get", fake.get)
    return fake


async def test_a_bots_row_attributes_are_read_once_within_the_memo(rows: _Rows) -> None:
    """Fails when each check reads the bot's row again, or when an attribute is read from
    anywhere but the row."""
    flags = await bot_flags.for_subject("acme", "triage")
    assert flags.reads_as == ("support",) and flags.audience_groups == ("ops",)
    assert flags.delegation == "consented"
    assert await bot_flags.for_subject("acme", "Triage") == flags
    assert rows.reads == ["triage"]


async def test_no_bot_of_the_org_has_no_flags(rows: _Rows) -> None:
    assert await bot_flags.for_subject("acme", "nobody") == NO_FLAGS
    assert await bot_flags.for_subject("acme", "nobody") == NO_FLAGS
    assert await bot_flags.for_subject("other", "triage") == NO_FLAGS
    # A name no bot holds is kept too, so a probe costs one read per memo.
    assert rows.reads == ["nobody", "triage"]


async def test_a_save_here_drops_the_memo(rows: _Rows) -> None:
    assert (await bot_flags.for_subject("acme", "triage")).reads_as == ("support",)
    rows.bots["triage"] = {**rows.bots["triage"], "reads_as": ["billing"]}
    authz.forget_ended("bot", "triage")
    assert (await bot_flags.for_subject("acme", "triage")).reads_as == ("billing",)
    assert rows.reads == ["triage", "triage"]


async def test_an_unread_row_refuses(rows: _Rows) -> None:
    rows.fail = True
    with pytest.raises(BackendUnavailableError):
        await bot_flags.for_subject("acme", "triage")
    # A failed read is not kept: the next check reads again.
    rows.fail = False
    assert (await bot_flags.for_subject("acme", "triage")).reads_as == ("support",)


async def test_a_call_into_another_org_gets_the_tenancy_refusal() -> None:
    """Fails when a grants-only bot's call into another org is answered by its flags rather
    than by the tenancy check: its read would be answered as a missing namespace of an org
    the token cannot act in."""
    from server.transport import gates

    target = gates.Target("globex", "team", "team", "team")
    with pytest.raises(PermissionError) as refused:
        await gates.authorize(
            OPERATIONS_BY_NAME["code.search"],
            _bot(BotFlags(grants_only=True)),
            target,
            transport="http",
        )
    assert not isinstance(refused.value, BotFlagRefusal)
    assert "token is for another org" in str(refused.value)


def test_the_flag_columns_migration_is_the_file_that_adds_them() -> None:
    """Fails when the migration the governance journal files a bot's flag columns from is
    not the one that adds them, as after a renumbered migration."""
    from pathlib import Path

    from server.core.governance_fields import BOT_FLAG_COLUMNS_MIGRATION

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [path] = migrations.glob("*_bot_flags.sql")
    assert int(path.name.split("_", 1)[0]) == BOT_FLAG_COLUMNS_MIGRATION


def test_the_gate_migration_is_the_file_that_raises_the_schema_version() -> None:
    """Fails when the migration every replica must run before a flag is set is not the
    bot flag gate's file, as after a renumbered migration."""
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [path] = migrations.glob("*_bot_flags_gate.sql")
    assert int(path.name.split("_", 1)[0]) == bot_flags.BOT_FLAGS_MIGRATION
