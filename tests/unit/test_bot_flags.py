"""A bot's flags (`server/auth/bot_flags.py`): read from its row, copied into its tokens,
read back from them, and refused where this build cannot enforce them.

This build enforces `grants_only` alone: a grants-only bot's content read is refused in a
missing namespace's words and every other op 403 `grants_only`, and a token with any
other flag, or one it cannot read, is refused 503 `bot_flags_pending` with a 30-second
retry. Row-only attributes never enter a token and are read through `for_subject`."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz, bot_flags, machines
from server.auth.bot_flags import NO_FLAGS, BotFlagRefusal, BotFlags
from server.auth.jwt import AuthInfo, BotFlagsPending, TokenError
from server.core.errors import BackendUnavailableError
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME

# Each narrowing flag on its own, as a row stores it and as a token carries it.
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
        BotFlags(read_only=True),
        BotFlags(acting_for="strict"),
        BotFlags(require_audience=True),
        BotFlags(grants_only=True, read_only=True),
        BotFlags(unknown=("later",)),
        BotFlags(grants_only=True, unknown=("grants_only",)),
    ],
)
def test_a_flag_this_build_does_not_enforce_is_refused_with_a_retry(flags: BotFlags) -> None:
    with pytest.raises(BotFlagsPending) as e:
        bot_flags.check_enforced(_bot(flags))
    assert e.value.reason == "bot_flags_pending"
    assert e.value.retry_after_s == 30
    assert "retry in 30 s" in str(e.value)


def test_a_grants_only_or_unflagged_token_is_served() -> None:
    bot_flags.check_enforced(_bot(BotFlags(grants_only=True, grants_only_max_role=Role.WRITER)))
    bot_flags.check_enforced(_bot())
    bot_flags.check_enforced(_bot(BotFlags(reads_as=("support",))))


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


@pytest.mark.parametrize("op", ["grants.create", "grants.list", "ops.capabilities"])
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


def test_any_other_token_has_no_bot_flag_refusal() -> None:
    assert bot_flags.refuses(_bot(BotFlags(grants_only=True)))
    for flags in (NO_FLAGS, BotFlags(reads_as=("support",)), BotFlags(read_only=True)):
        assert not bot_flags.refuses(_bot(flags))
        for op in ("code.search", "grants.create"):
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


async def test_the_fleet_state_is_pending() -> None:
    assert await bot_flags.state() == "pending"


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
