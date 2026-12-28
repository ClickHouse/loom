"""Session reach: which raw turns a caller reads in each namespace, and the writer list it
compares `writer` with."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server.auth import gateway, service_accounts
from server.auth import reach as auth_reach
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.auth.service_accounts import RegistryUnreadable
from server.knowledge.app import session_reach as app
from server.knowledge.domain.session_reach import pg_reach_sql, reach_from_rows, reach_sql
from server.knowledge.store import conversations as conversation_repo
from server.memory.app.provenance import session_owner
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run
from tests.unit.clock_fake import ManualClock
from tests.unit.principals import acting_as
from tests.unit.session_reach_fakes import read_for_a_group, reader_of

ORG = "acme"
ANA = "ana@example.com"
NOW = 1_800_000_000
DAY = 86_400
local_only = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


def _auth(subject: str, *, sa: bool = False, **fields: Any) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=(), roles=(), is_service_account=sa, **fields
    )


def _row(ns: str, *, owner: str = "", recording: bool = False, days: int = 0, org_days: int = 0):
    return {
        "namespace": ns,
        "owner_email": owner,
        "conversation_logging_enabled": recording,
        "retention_days": days,
        "org_retention_days": org_days,
    }


def _reach(rows: list[dict[str, Any]], namespaces: list[str], **kw: Any):
    args: dict[str, Any] = {
        "me": "human:" + ANA,
        "mine": ("human:" + ANA,),
        "owned": set(),
        "now_s": NOW,
        "deployment_days": 0,
    }
    args.update(kw)
    return reach_from_rows(rows, namespaces, **args)


def test_reach_from_rows_reads_everyone_where_own_or_recording() -> None:
    reach = _reach(
        [_row("personal-ana", owner=ANA), _row("rec", recording=True), _row("team", owner="b@x")],
        ["personal-ana", "rec", "team", "unknown"],
        owned={"personal-ana"},
    )
    assert reach.split() == (["personal-ana", "rec"], ["team", "unknown"])
    assert reach.by_ns["team"].owner_email == "b@x"
    assert reach.by_ns["unknown"].owner_email == ""  # no row: records nothing, owner ''
    assert reach.by_ns["personal-ana"].own and not reach.by_ns["rec"].own


def test_an_empty_writer_list_reads_no_mine_only_namespace() -> None:
    reach = _reach([_row("team")], ["team"], me="", mine=())
    assert reach.split() == ([], [])


def test_a_reach_with_no_writer_binds_no_own_session_in_either_statement() -> None:
    """The reach of a read for an audience that narrows it: no writer and no own
    namespace. The ClickHouse predicate and the Postgres one, which the waiting batches
    are read with under the Postgres authority, bind the namespaces that record
    conversations as read whole, and no namespace and no writer for the caller's own
    turns."""
    reach = _reach([_row("team"), _row("rec", recording=True)], ["team", "rec"], me="", mine=())
    bound: dict[str, Any] = {}
    reach_sql(reach, bound)
    assert bound == {
        "reach_everyone": ["rec", "rec~derived"],
        "reach_mine_ns": [],
        "reach_writers": [],
    }
    args: list[Any] = [ORG]
    pg_reach_sql(reach, args, namespace="j.namespace", writer="j.owner", time_column="j.created_at")
    assert args == [ORG, ["rec"], [], []]


@pytest.mark.parametrize(
    ("days", "org_days", "deployment_days", "floor_days"),
    [(10, 20, 30, 10), (0, 20, 30, 20), (0, 0, 30, 30), (0, 0, 0, 0)],
)
def test_retention_reads_namespace_then_org_then_deployment(
    days: int, org_days: int, deployment_days: int, floor_days: int
) -> None:
    reach = _reach(
        [_row("team", days=days, org_days=org_days)], ["team"], deployment_days=deployment_days
    )
    expected = NOW - floor_days * DAY if floor_days else 0
    assert reach.by_ns["team"].not_before_s == expected


def test_reach_sql_binds_arrays_and_adds_retention_only_with_a_window() -> None:
    reach = _reach([_row("team", days=10), _row("rec", recording=True)], ["team", "rec"])
    params: dict[str, Any] = {}
    sql = reach_sql(reach, params, time_column="ts")
    # each namespace with its derived shadow, whose turns the label condition admits
    assert params["reach_everyone"] == ["rec", "rec~derived"]
    assert params["reach_mine_ns"] == ["team", "team~derived"]
    assert params["reach_writers"] == ["human:" + ANA]
    assert params["reach_floor_ns"] == ["team"] and params["reach_floor_s"] == [NOW - 10 * DAY]
    assert "writer != ''" in sql and "toUnixTimestamp(ts)" in sql
    # Without a time column, or with no window, the statement carries no retention term.
    assert "transform" not in reach_sql(reach, {})
    open_reach = _reach([_row("team")], ["team"])
    assert "transform" not in reach_sql(open_reach, {}, time_column="ts")


def test_pg_reach_sql_binds_the_split_reach_sql_binds_after_the_statements_own() -> None:
    """The Postgres predicate reads the same split as the ClickHouse one, less the derived
    shadows, whose turns only a statement with a label condition reads: the namespaces
    where every session is read, those where only the writer list's are, and the list,
    numbered after the arguments the statement already holds."""
    reach = _reach([_row("team"), _row("rec", recording=True)], ["team", "rec"])
    bound: dict[str, Any] = {}
    reach_sql(reach, bound)
    args: list[Any] = [ORG]
    named = {"namespace": "j.namespace", "writer": "j.owner", "time_column": "j.created_at"}
    sql = pg_reach_sql(reach, args, **named)
    assert args == [ORG, ["rec"], ["team"], bound["reach_writers"]]
    assert bound["reach_everyone"] == ["rec", "rec~derived"]
    assert bound["reach_mine_ns"] == ["team", "team~derived"]
    assert sql == (
        "(j.namespace = ANY($2::text[]) OR (j.namespace = ANY($3::text[])"
        " AND j.owner = ANY($4::text[]) AND j.owner <> ''))"
    )


def test_pg_reach_sql_adds_retention_only_with_a_window() -> None:
    """The Postgres predicate leaves out a row before its namespace's retention window
    and binds the floors `reach_sql` binds, after its three arrays. With no window it
    carries no retention term and binds nothing more."""
    reach = _reach([_row("team", days=10), _row("rec", recording=True)], ["team", "rec"])
    bound: dict[str, Any] = {}
    reach_sql(reach, bound, time_column="ts")
    args: list[Any] = [ORG]
    named = {"namespace": "j.namespace", "writer": "j.owner", "time_column": "j.created_at"}
    sql = pg_reach_sql(reach, args, **named)
    assert args[4:] == [bound["reach_floor_ns"], bound["reach_floor_s"]]
    assert args[4:] == [["team"], [NOW - 10 * DAY]]
    assert sql.endswith(
        " AND j.owner <> '')) AND j.created_at >= to_timestamp(COALESCE("
        "($6::bigint[])[array_position($5::text[], j.namespace)], 0))"
    )
    args = [ORG]
    windowless = _reach([_row("team")], ["team"])
    assert "to_timestamp" not in pg_reach_sql(windowless, args, **named)
    assert len(args) == 4


_TURNS = (
    "CREATE TABLE loom.turns (namespace String, writer LowCardinality(String), ts DateTime)"
    " ENGINE = Memory",
    "INSERT INTO loom.turns VALUES"
    " ('team', 'human:ana@example.com', 1800000000), ('team', 'human:bob@example.com', 1800000000),"
    " ('team', '', 1800000000), ('team', 'process:sa:ana-ci', 1800000000),"
    " ('team', 'human:ana@example.com', 1700000000),"
    " ('rec', 'human:bob@example.com', 1800000000), ('rec', '', 1800000000)",
)


def _visible(reach: Any) -> list[tuple[str, str]]:
    params: dict[str, Any] = {}
    where = reach_sql(reach, params, time_column="ts")
    rows = run(
        list(_TURNS),
        f"SELECT namespace, writer FROM loom.turns WHERE {where} ORDER BY namespace, writer, ts",
        params,
    )
    return [(r["namespace"], r["writer"]) for r in rows]


@local_only
def test_empty_writer_is_nobodys() -> None:
    reach = _reach(
        [_row("team", days=30), _row("rec", recording=True)],
        ["team", "rec"],
        mine=("human:" + ANA, ""),  # even a list that holds '' matches no unwritten row
    )
    assert _visible(reach) == [
        ("rec", ""),
        ("rec", "human:bob@example.com"),
        ("team", "human:ana@example.com"),  # the 1700000000 turn is past the 30-day window
    ]


@local_only
def test_a_caller_with_no_writer_reads_only_everyone_namespaces() -> None:
    reach = _reach([_row("team"), _row("rec", recording=True)], ["team", "rec"], me="", mine=())
    assert {ns for ns, _ in _visible(reach)} == {"rec"}


@pytest.mark.asyncio
@local_only
async def test_admin_minted_token_never_reads_admin_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def tokens_of(*_a: Any, **_kw: Any) -> frozenset[str]:
        raise AssertionError("a token's writer list reads no registry")

    monkeypatch.setattr(app, "inheriting_tokens_of", tokens_of)
    minted = _auth("sa:ana-ci", sa=True, creator=ANA)  # an admin's shared token
    with acting_as(minted):
        me = session_owner()
        mine = await app.my_writer_list(ORG, me)
    assert me == "process:sa:ana-ci" and mine == (me,)
    reach = _reach([_row("team")], ["team"], me=me, mine=mine)
    assert [w for ns, w in _visible(reach) if ns == "team"] == ["process:sa:ana-ci"]


@pytest.mark.asyncio
async def test_person_reads_own_general_token_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    async def tokens_of(org: str, person: str, **_: Any) -> frozenset[str]:
        assert (org, person) == (ORG, ANA)
        return frozenset({"sa:ana-ci", "sa:ana-cli"})

    monkeypatch.setattr(app, "inheriting_tokens_of", tokens_of)
    assert await app.my_writer_list(ORG, "human:" + ANA) == (
        "human:" + ANA,
        "process:sa:ana-ci",
        "process:sa:ana-cli",
    )


@pytest.mark.asyncio
async def test_token_list_is_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    async def tokens_of(*_a: Any, **_kw: Any) -> frozenset[str]:
        raise AssertionError("a token's writer list reads no registry")

    monkeypatch.setattr(app, "inheriting_tokens_of", tokens_of)
    assert await app.my_writer_list(ORG, "process:sa:ana-ci") == ("process:sa:ana-ci",)
    assert await app.my_writer_list(ORG, "") == ()


@pytest.mark.asyncio
async def test_registry_unreadable_lists_me_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def tokens_of(*_a: Any, **_kw: Any) -> frozenset[str]:
        raise RegistryUnreadable("down")

    monkeypatch.setattr(app, "inheriting_tokens_of", tokens_of)
    assert await app.my_writer_list(ORG, "human:" + ANA) == ("human:" + ANA,)


def _account(name: str, created_by: str, *, inherits: bool = True, revoked: bool = False) -> str:
    revoked_at = "now()" if revoked else "NULL"
    return (
        "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by, revoked_at,"
        f" inherit_creator_grants) VALUES ('{ORG}', '{name}', 'sa:{name}', '{created_by}',"
        f" {revoked_at}, {str(inherits).lower()})"
    )


@pytest.mark.asyncio
@local_only
async def test_inheriting_tokens_leave_out_revoked_and_non_inheriting_tokens() -> None:
    ch = LocalCH(
        ddl("service_accounts"),
        _account("ana-ci", ANA),
        _account("ana-cli", "Ana@Example.com"),  # created_by in another case
        _account("ana-old", ANA, revoked=True),
        _account("ana-narrow", ANA, inherits=False),
        _account("bob-ci", "bob@example.com"),
    )
    assert await service_accounts.inheriting_tokens_of(ORG, ANA, ch=ch) == {
        "sa:ana-ci",
        "sa:ana-cli",
    }


@pytest.mark.asyncio
async def test_inheriting_tokens_are_read_once_per_ttl() -> None:
    class Counting:
        reads = 0

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            Counting.reads += 1
            return [{"sa_subject": "sa:ana-ci"}]

    ch = Counting()
    for _ in range(3):
        assert await service_accounts.inheriting_tokens_of(ORG, ANA, ch=ch) == {"sa:ana-ci"}
    assert Counting.reads == 1


@pytest.mark.asyncio
async def test_inheriting_tokens_failure_is_not_cached() -> None:
    class Down:
        reads = 0

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            Down.reads += 1
            raise RuntimeError("down")

    for _ in range(2):
        with pytest.raises(RegistryUnreadable):
            await service_accounts.inheriting_tokens_of(ORG, ANA, ch=Down())
    assert Down.reads == 2


@pytest.mark.asyncio
@local_only
async def test_session_reach_rows_read_the_directory_and_org_retention() -> None:
    ch = LocalCH(
        ddl("namespaces"),
        ddl("org_retention"),
        f"INSERT INTO loom.namespaces (org, namespace, owner_email, retention_days,"
        f" conversation_logging_enabled) VALUES ('{ORG}', 'team', '{ANA}', 7, true)",
        f"INSERT INTO loom.org_retention (org, retention_days) VALUES ('{ORG}', 90)",
    )
    rows = await conversation_repo.session_reach_rows(ORG, ["team", "other"], ch=ch)
    assert rows == [
        {
            "namespace": "team",
            "owner_email": ANA,
            "conversation_logging_enabled": True,
            "retention_days": 7,
            "org_retention_days": 90,
        }
    ]


@pytest.mark.asyncio
async def test_session_reach_for_a_signed_in_person(monkeypatch: pytest.MonkeyPatch) -> None:
    async def rows(org: str, namespaces: list[str], **_: Any) -> list[dict[str, Any]]:
        return [_row("personal-ana", owner=ANA), _row("team", owner="b@x", days=5)]

    async def tokens_of(*_a: Any, **_kw: Any) -> frozenset[str]:
        return frozenset({"sa:ana-ci"})

    monkeypatch.setattr(conversation_repo, "session_reach_rows", rows)
    monkeypatch.setattr(app, "inheriting_tokens_of", tokens_of)
    with acting_as(_auth(ANA, session_id="s-1", first_party=True)):
        reach = await app.session_reach(ORG, ["personal-ana", "team"])
    assert reach.me == "human:" + ANA
    assert reach.mine == ("human:" + ANA, "process:sa:ana-ci")
    assert reach.split() == (["personal-ana"], ["team"])
    assert reach.by_ns["team"].not_before_s > 0


@pytest.mark.asyncio
async def test_session_reach_for_an_audience_holds_no_writer_and_no_own_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under an audience that narrows the read, the reach holds no writer and no own
    namespace: every session is read only where the namespace records conversations, no
    namespace gives the caller's own turns, and each retention window stands. Read for
    the caller alone, and for an audience that is the person read as, the reach is the
    caller's. Fails when a read for an audience reaches the caller's own sessions."""

    async def rows(org: str, namespaces: list[str], **_: Any) -> list[dict[str, Any]]:
        return [
            _row("personal-ana", owner=ANA),
            _row("rec", owner="b@x", recording=True),
            _row("team", owner="b@x", days=5),
        ]

    async def tokens_of(*_a: Any, **_kw: Any) -> frozenset[str]:
        return frozenset({"sa:ana-ci"})

    monkeypatch.setattr(conversation_repo, "session_reach_rows", rows)
    monkeypatch.setattr(app, "inheriting_tokens_of", tokens_of)
    monkeypatch.setattr(app.time, "time", ManualClock(t=NOW).time)
    names = ["personal-ana", "rec", "team"]
    herself = auth_reach.Audience("user", name=ANA, sent="user:" + ANA)
    group = auth_reach.Audience("group", name="g", sent="group:g")
    with acting_as(_auth(ANA, session_id="s-1", first_party=True)):
        alone = await app.session_reach(ORG, names)
        with auth_reach.bound(auth_reach.Reach(org=ORG, person=ANA, audience=herself)):
            for_herself = await app.session_reach(ORG, names)
        with auth_reach.bound(auth_reach.Reach(org=ORG, person=ANA, audience=group)):
            for_a_group = await app.session_reach(ORG, names)
    assert (alone.me, alone.mine) == ("human:" + ANA, ("human:" + ANA, "process:sa:ana-ci"))
    assert alone.split() == (["personal-ana", "rec"], ["team"])
    assert for_herself == alone
    assert (for_a_group.me, for_a_group.mine) == ("", ())
    assert [ns for ns, r in for_a_group.by_ns.items() if r.own] == []
    assert for_a_group.split() == (["rec"], [])
    assert for_a_group.by_ns["team"].not_before_s == NOW - 5 * DAY
    assert for_a_group.by_ns["rec"].not_before_s == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("acting_for", "narrows"), [("attribution", True), ("strict", False)])
async def test_session_reach_of_a_trusted_caller_under_the_audience_of_its_person(
    monkeypatch: pytest.MonkeyPatch, acting_for: str, narrows: bool
) -> None:
    """A trusted caller acting for a person, read for the audience `user:<that person>`.
    Its turns record the person as a process, in either mode. By attribution it reads
    under its own token's roles, so every audience narrows it, the person's own
    included, and the reach holds no writer. Registered `acting_for: strict` it reads as
    the person, whose own audience narrows nothing, so the reach is the one it has with
    no audience. Fails when a caller acting by attribution reads its own sessions for
    an audience."""

    async def rows(org: str, namespaces: list[str], **_: Any) -> list[dict[str, Any]]:
        return [_row("rec", owner="b@x", recording=True), _row("team", owner="b@x")]

    monkeypatch.setattr(conversation_repo, "session_reach_rows", rows)
    monkeypatch.setattr(settings, "trusted_callers", "sa:helper")
    bot = _auth("sa:helper", sa=True, bot_flags=BotFlags(acting_for=acting_for))
    acted = gateway.effective_auth(bot, ANA)
    herself = auth_reach.Audience("user", name=ANA, sent="user:" + ANA)
    for_her = dataclasses.replace(auth_reach.for_token(acted, ORG), audience=herself)
    assert (for_her.mode, for_her.narrowed) == (acting_for, narrows)
    with acting_as(acted):
        alone = await app.session_reach(ORG, ["rec", "team"])
        with auth_reach.bound(for_her):
            read = await app.session_reach(ORG, ["rec", "team"])
    assert (alone.me, alone.mine) == ("process:" + ANA, ("process:" + ANA,))
    assert alone.split() == (["rec"], ["team"])
    if narrows:
        assert (read.me, read.mine, read.split()) == ("", (), (["rec"], []))
    else:
        assert read == alone


@pytest.mark.asyncio
async def test_session_reach_refuses_when_the_directory_is_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import BackendUnavailableError

    async def rows(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError("down")

    monkeypatch.setattr(conversation_repo, "session_reach_rows", rows)
    with pytest.raises(BackendUnavailableError):
        await app.session_reach(ORG, ["team"])


_BEN = "human:ben@example.com"
# Ana's thread, and Ben's thread that Ana wrote into last. Every turn is saved by user 'u'
# (Ben saved a copy of Ana's turn while recording was on: it keeps her as its writer).
_TEAM_TURNS = (
    ddl("conversations"),
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content,"
    " user_id, is_saved, writer, ts) VALUES"
    f" ('{ORG}', 'team', 'a', 'ana-t', 'm1', 'user', 'rollout Tuesday', 'u', true,"
    f" 'human:{ANA}', now() - 300),"
    f" ('{ORG}', 'team', 'a', 'ben-t', 'm2', 'user', 'rollout Friday', 'u', true,"
    f" '{_BEN}', now() - 200),"
    f" ('{ORG}', 'team', 'a', 'ben-t', 'm3', 'user', 'rollout Monday', 'u', true,"
    f" 'human:{ANA}', now() - 100)",
)


def _ben(*, recording: bool) -> Any:
    return _reach([_row("team", recording=recording)], ["team"], me=_BEN, mine=(_BEN,))


@pytest.mark.asyncio
@local_only
async def test_the_thread_list_holds_only_threads_and_turns_in_reach() -> None:
    ch = LocalCH(*_TEAM_TURNS)

    async def listed(reach: Any) -> list[tuple[str, int, str]]:
        rows = await conversation_repo.recent_threads(
            ORG, "team", window_days=30, limit=10, reach=reach, ch=ch
        )
        return [(r["thread_id"], r["msg_count"], r["last_content"]) for r in rows]

    # Ana's thread is not listed, and Ana's turn in Ben's thread is neither counted nor
    # shown as its last turn.
    assert await listed(_ben(recording=False)) == [("ben-t", 1, "rollout Friday")]
    assert await listed(_ben(recording=True)) == [
        ("ben-t", 2, "rollout Monday"),
        ("ana-t", 1, "rollout Tuesday"),
    ]


@pytest.mark.asyncio
@local_only
async def test_the_saved_keyword_search_reads_only_turns_in_reach() -> None:
    ch = LocalCH(*_TEAM_TURNS)

    async def found(reach: Any) -> set[str]:
        from server.knowledge.store.session_lexical import TurnFilter, rank_conversations

        turns = TurnFilter(
            org=ORG,
            namespaces=["team"],
            reach=reach,
            narrow="any",
            narrow_tokens=["rollout"],
            user_id="u",
            saved_only=True,
        )
        rows = await rank_conversations(turns, None, window=10, order="recent", ch=ch)
        return {r["msg_id"] for r in rows}

    assert await found(_ben(recording=False)) == {"m2"}
    assert await found(_ben(recording=True)) == {"m1", "m2", "m3"}


@pytest.mark.asyncio
@local_only
@pytest.mark.parametrize("recording", [False, True], ids=["own_sessions", "every_session"])
async def test_the_saved_keyword_search_for_an_audience_reads_only_where_every_session_is_read(
    monkeypatch: pytest.MonkeyPatch, recording: bool
) -> None:
    """The saved search's words statement run on the table, under the reach
    `session_reach` reads for the request. Read for an audience that narrows it, a saved
    turn of the caller's own session is not found in a namespace that is not the caller's
    own and does not record conversations; where the namespace records conversations
    every saved turn of no one user is found. Read for the caller alone, its own saved
    turn is found in both. Fails when a read for an audience reaches the caller's own
    sessions."""
    from server.identity.app.request_scope import request_scope
    from server.knowledge.store.session_lexical import TurnFilter, rank_conversations

    async def found(ch: LocalCH) -> set[str]:
        turns = TurnFilter(
            org=ORG,
            namespaces=["team"],
            reach=await app.session_reach(ORG, ["team"]),
            narrow="any",
            narrow_tokens=["rollout"],
            user_id="-",
            saved_only=True,
            scope=request_scope(),
        )
        rows = await rank_conversations(turns, None, window=10, order="recent", ch=ch)
        return {r["msg_id"] for r in rows}

    with reader_of(monkeypatch, ORG, "team", recording=recording) as me:
        ch = LocalCH(
            ddl("conversations"),
            "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
            " content, user_id, is_saved, writer, ts) VALUES"
            f" ('{ORG}', 'team', 'a', 'my-t', 'm1', 'user', 'rollout Tuesday', '-', true,"
            f" '{me}', now() - 200),"
            f" ('{ORG}', 'team', 'a', 'ben-t', 'm2', 'user', 'rollout Friday', '-', true,"
            f" '{_BEN}', now() - 100)",
        )
        alone = await found(ch)
        with read_for_a_group(ORG):
            for_a_group = await found(ch)
    assert alone == ({"m1", "m2"} if recording else {"m1"})
    assert for_a_group == ({"m1", "m2"} if recording else set())
