"""A user erasure's scope is the rows filed under the user id; what the person wrote under
their own account is filed under another user id (usually `-`) and stays. `erasure.request`
and `erasure.status` of a user erasure name those memories by namespace
(`memories_written_left`), so an answer never reads as if nothing of the person were left
while their own writes are. The read on clickhouse-local, its Postgres form, and the
handlers over a stand-in for it."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import label_scope, mode_steps, pg, request_work
from server.core.errors import LegalHoldError, LoomServerError, RequestDeadlineError
from server.core.logging_config import request_id_var
from server.erasure.api.erasure import (
    ErasureRequestInput,
    ErasureRequestOutput,
    ErasureStatusInput,
    ErasureStatusOutput,
)
from server.erasure.app import handlers, namespace_purge, saga
from server.erasure.store import writes_left
from server.erasure.store.exports import Shown
from server.identity.api.models_collections import CollectionDeleteInput
from server.identity.app import collections
from server.identity.workers import namespace_gc
from server.knowledge.app import legal_holds
from server.memory.domain.trust import PRINCIPAL_KINDS, principal_subject
from server.observability import degradations
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

ORG = "adm"
USER = "ben@adm.test"
_AT = datetime(2026, 1, 2, tzinfo=UTC).replace(tzinfo=None)
_ID = "00000000-0000-4000-8000-000000000001"


# ============================================================
# The read
# ============================================================

# The person's tokens: one revoked after it wrote (a person leaving revokes every token
# they made before their erasure runs), and one made by it, which names the person in its
# lineage. (name, sa_subject, created_by, lineage, revoked)
_TOKEN = "sa:Ben-Agent-1a2b"
_CHILD = "sa:Ben-Child-3c4d"
_TOKENS = [
    ("ben-agent", _TOKEN, "Ben@ADM.test", ["Ben@ADM.test"], True),
    ("ben-child", _CHILD, _TOKEN, ["Ben@ADM.test", _TOKEN], False),
    ("ann-agent", "sa:ann-agent-9f9f", "ann@adm.test", ["ann@adm.test"], False),
]
# (namespace, agent, user_id, key, version, actor, tombstoned)
_ROWS = [
    # The person's own writes, filed under no user id: counted.
    ("team-x", "a", "-", "ben-team-1", 1, "human:ben@adm.test", False),
    ("team-x", "a", "-", "ben-team-2", 1, "human:Ben@ADM.test", False),
    # Deleted: its row and versions keep the text, so it is counted too.
    ("team-x", "a", "-", "gone", 1, "human:ben@adm.test", True),
    # Through a service-account token whose subject is the person's spelling: counted.
    ("team-y", "a", "-", "ci-note", 1, "process:ben@adm.test", False),
    # Through the person's revoked token, and through the token it made: counted.
    ("team-y", "a", "-", "agent-note", 1, f"process:{_TOKEN}", False),
    ("team-y", "a", "-", "child-note", 1, f"process:{_CHILD}", False),
    # Filed under the user id: the erasure's own scope, not counted here.
    ("team-x", "a", USER, "about-ben", 1, "human:ben@adm.test", False),
    # Written by someone else, by another person's token, or last rewritten by someone
    # else: not counted.
    ("team-x", "a", "-", "ann-note", 1, "human:ann@adm.test", False),
    ("team-y", "a", "-", "ann-agent-note", 1, "process:sa:ann-agent-9f9f", False),
    ("team-x", "a", "-", "taken-over", 1, "human:ben@adm.test", False),
    ("team-x", "a", "-", "taken-over", 2, "human:ann@adm.test", False),
    # A namespace hidden from the caller: not counted.
    ("vault", "a", "-", "secret", 1, "human:ben@adm.test", False),
]


class _Local:
    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_k: Any) -> list:
        values = ", ".join(
            f"('{ORG}', '{ns}', '{agent}', '{uid}', '-', '{key}', '\"v\"', {version},"
            f" '{actor}', {'now()' if gone else 'NULL'})"
            for ns, agent, uid, key, version, actor, gone in _ROWS
        )
        insert = (
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            f" value, version, actor, tombstoned_at) VALUES {values}"
        )
        tokens = ", ".join(
            f"('{ORG}', '{name}', '{sub}', '{by}', {lineage}, {'now()' if revoked else 'NULL'})"
            for name, sub, by, lineage, revoked in _TOKENS
        )
        made = (
            "INSERT INTO loom.service_accounts (org, name, sa_subject, created_by, lineage,"
            f" revoked_at) VALUES {tokens}"
        )
        return run([ddl("memory"), insert, ddl("service_accounts"), made], sql, params)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_read_counts_the_memories_the_person_wrote_outside_the_scope(monkeypatch) -> None:
    """Run on clickhouse-local: the heads, deleted ones included, written in any case by the
    person, a service account of the person's spelling or a token the person made, revoked
    or made below a token of theirs, filed under another user id, by namespace, less a
    hidden namespace. Fails when a deleted memory, a write through a revoked token or a
    write through a token the person's token made is left out."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    counts, truncated = asyncio.run(
        writes_left.memories_written_left(
            ORG, USER, [USER], shown=Shown(hidden=("vault",)), ch=_Local()
        )
    )
    assert counts == [("team-x", 3), ("team-y", 3)] and not truncated


class _Removed:
    """The person's writes in one namespace, one of them carrying a removal entry."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_k: Any) -> list:
        insert = (
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            " value, version, actor, reach_removed) VALUES"
            f" ('{ORG}', 'team-x', 'a', '-', '-', 'open', '\"v\"', 1, 'human:{USER}', []),"
            f" ('{ORG}', 'team-x', 'a', '-', '-', 'removed', '\"v\"', 1, 'human:{USER}',"
            " ['rm:team-x:1'])"
        )
        return run([ddl("memory"), insert, ddl("service_accounts")], sql, params)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_read_counts_only_what_the_callers_label_scope_admits(monkeypatch) -> None:
    """Run on clickhouse-local. Fails when a memory a lapsed removal hides from the caller
    is counted under the caller's label scope: the count would tell of a row the caller is
    not served. Without a scope (no principal) every row counts."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    scope = label_scope.LabelScope(targets=None, unheld={"team-x": ("rm:team-x:1",)})

    def count(label: label_scope.LabelScope | None) -> list[tuple[str, int]]:
        return asyncio.run(
            writes_left.memories_written_left(
                ORG, USER, [USER], shown=Shown(), label=label, ch=_Removed()
            )
        )[0]

    assert count(scope) == [("team-x", 1)]
    assert count(None) == [("team-x", 2)]


def test_under_postgres_the_read_takes_the_label_scope_after_the_shown_namespaces(
    monkeypatch,
) -> None:
    """The Postgres count binds the label scope's condition after the shown namespaces'
    arguments, so a lapsed removal hides the same rows there."""
    seen: list[tuple[str, tuple[object, ...]]] = []

    async def _fetch(sql, *args):
        seen.append((sql, args))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", _fetch)
    scope = label_scope.LabelScope(targets=None, unheld={"team-x": ("rm:team-x:1",)})
    asyncio.run(
        writes_left.memories_written_left(
            ORG, USER, [USER], shown=Shown(hidden=("vault",)), label=scope
        )
    )
    sql, args = seen[-1]
    assert "reach_removed" in sql
    assert args[6] == ["vault"]
    assert "team-x" in args[7:] and ["rm:team-x:1"] in args[7:]


def test_the_read_lists_at_most_its_bound_and_says_more_exist(monkeypatch) -> None:
    class _Many:
        async def query_all(self, sql, params=None, **_k):
            assert params["lim"] == writes_left.NAMESPACES_MAX + 1
            return [{"namespace": f"n{i:03d}", "n": 1} for i in range(params["lim"])]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    counts, truncated = asyncio.run(
        writes_left.memories_written_left(ORG, USER, [USER], shown=Shown(), ch=_Many())
    )
    assert len(counts) == writes_left.NAMESPACES_MAX and truncated


def test_under_postgres_the_read_counts_the_authoritys_heads(monkeypatch) -> None:
    """Under the Postgres authority the person's tokens are read first, each creator on the
    column the server lowers and each lineage lowered in Python, as lowerUTF8 lowers them,
    then the heads are counted by the writer in their stored row, with the same visibility:
    a writer folded under "C", and one longer in bytes than in characters, which that fold
    may leave a capital in, read once if its fold matches a pattern of a spelling or a token
    and lowered in Python, so a writer is matched as lowerUTF8 matches it whatever the
    database's locale. The count binds the writers Python matched and reads at most one
    namespace past the list's bound; a user id Postgres cannot store sends nothing."""
    seen: list[tuple[str, tuple[object, ...]]] = []
    tokens = [
        {"sa_subject": "sa:mine", "created_by_folded": "bén@adm.test", "lineage": ["BÉN@adm.test"]},
        {
            "sa_subject": "sa:Bén-Bot",
            "created_by_folded": "sa:mine",
            "lineage": ["BÉN@adm.test", "sa:mine"],
        },
        # A lineage the statement's ASCII fold cannot rule out, which is another person's.
        {
            "sa_subject": "sa:theirs",
            "created_by_folded": "sa:other",
            "lineage": ["ÁNN@adm.test", "sa:other"],
        },
    ]

    async def _fetch(sql, *args):
        seen.append((sql, args))
        if "FROM loom.service_accounts" in sql:
            return tokens
        if "SELECT DISTINCT" in sql:
            # The person under a capital beyond ASCII, a token of theirs, and another
            # person whose fold matches the same pattern.
            return [
                {"writer": "human:BÉN@adm.test"},
                {"writer": "process:SA:BÉN-BOT"},
                {"writer": "human:BÈN@adm.test"},
            ]
        return [{"namespace": "team-w", "n": 4}, {"namespace": "team-x", "n": 3}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", _fetch)
    spellings = [USER, "bén@adm.test"]
    counts, truncated = asyncio.run(
        writes_left.memories_written_left(
            ORG, USER, [*spellings, "bad\x00"], shown=Shown(hidden=("vault",))
        )
    )
    assert counts == [("team-w", 4), ("team-x", 3)] and not truncated
    [(made, made_args), (wide_sql, wide_args), (sql, args)] = seen
    # Every token made by a spelling or below one, revoked or expired too.
    assert made == writes_left._PG_TOKENS_MADE and made_args == (ORG, spellings)
    assert "revoked_at" not in made and "expires_at" not in made
    actor = "row->>'actor'"
    wide = f"octet_length({actor}) > length({actor})"
    assert f"SELECT DISTINCT {actor} AS writer FROM loom.memory_current" in wide_sql
    assert f"user_id <> $2 AND {wide} AND " in wide_sql
    assert wide_sql.endswith(f'lower({actor} COLLATE "C") LIKE ANY($3::text[])')
    kinds = ("", "human:", "human:user:", "process:")
    assert wide_args == (
        ORG,
        USER,
        # The names that have a pattern: an ASCII name without `k` has none.
        [*(f"{kind}b_n@adm.test" for kind in kinds), "process:sa:b_n-bot"],
    )
    assert "FROM loom.memory_current" in sql and "user_id <> $2" in sql
    assert "tombstoned_at" not in sql  # a deleted head keeps its text: it counts
    subject = f"regexp_replace({actor}, '^(human:(user:)?|process:)', '')"
    assert f'lower({subject} COLLATE "C") = ANY($3::text[])' in sql
    assert f'lower({actor} COLLATE "C") = ANY($4::text[])' in sql
    assert f" OR {actor} = ANY($5::text[]))" in sql
    assert sql.endswith(" GROUP BY namespace ORDER BY namespace LIMIT $6")
    for statement in (wide_sql, sql):  # no fold under the locale
        assert statement.count("lower(") == statement.count('COLLATE "C")')
    assert args == (
        ORG,
        USER,
        spellings,
        ["process:sa:mine", "process:sa:bén-bot"],
        ["human:BÉN@adm.test", "process:SA:BÉN-BOT"],
        writes_left.NAMESPACES_MAX + 1,
        ["vault"],
    )
    assert asyncio.run(writes_left.memories_written_left(ORG, "u\x00", ["u"], shown=Shown())) == (
        [],
        False,
    )
    assert len(seen) == 3


def test_under_postgres_names_without_a_pattern_skip_the_wide_read(monkeypatch) -> None:
    """When no spelling or token has a LIKE pattern (ASCII without `k`), each writer that
    lowers to one folds to it under "C", so only the tokens and the count are read."""
    seen: list[tuple[str, tuple[object, ...]]] = []

    async def _fetch(sql, *args):
        seen.append((sql, args))
        if "FROM loom.service_accounts" in sql:
            return [{"sa_subject": "sa:mine", "created_by_folded": USER, "lineage": [USER]}]
        return [{"namespace": "team-x", "n": 2}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", _fetch)
    left = asyncio.run(writes_left.memories_written_left(ORG, USER, [USER], shown=Shown()))
    assert left == ([("team-x", 2)], False)
    [(made, made_args), (sql, args)] = seen
    assert made == writes_left._PG_TOKENS_MADE and made_args == (ORG, [USER])
    assert "SELECT DISTINCT" not in sql
    assert args[2:6] == ([USER], ["process:sa:mine"], [], writes_left.NAMESPACES_MAX + 1)


def test_the_patterns_carry_every_kind_the_count_strips() -> None:
    """The kinds a spelling's patterns begin with are the three `PRINCIPAL_KINDS` strips: a
    kind added to the expression fails here until the patterns carry it too."""
    assert PRINCIPAL_KINDS == "^(human:(user:)?|process:)"
    kinds = writes_left._KIND_PREFIXES
    assert kinds[0] == "" and [principal_subject(f"{k}x") for k in kinds[1:]] == ["x"] * 3


def test_under_postgres_a_wide_writer_counts_before_the_namespaces_are_cut(monkeypatch) -> None:
    """The count binds the wide writers Python matched and lists at most its bound: a
    namespace that holds only such a writer's memory is listed in its place, and the answer
    says more namespaces hold one."""
    wide = "human:BÉN@adm.test"

    async def _fetch(sql, *args):
        if "FROM loom.service_accounts" in sql:
            return []
        if "SELECT DISTINCT" in sql:
            return [{"writer": wide}]
        # The heads `a-first` holds count only when the writer is bound.
        first = [{"namespace": "a-first", "n": 1}] if wide in args[4] else []
        rest = [{"namespace": f"n{i:03d}", "n": 1} for i in range(writes_left.NAMESPACES_MAX)]
        return [*first, *rest][: args[5]]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", _fetch)
    counts, truncated = asyncio.run(
        writes_left.memories_written_left(ORG, USER, ["bén@adm.test"], shown=Shown())
    )
    assert counts[0] == ("a-first", 1) and len(counts) == writes_left.NAMESPACES_MAX
    assert truncated


# ============================================================
# The handlers
# ============================================================


class _Left:
    """A stand-in for the read and the directory, recording what the read was asked, and
    the label scope each read took (`labels`)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[tuple[str, str, list[str], Shown]] = []
        self.labels: list[label_scope.LabelScope | None] = []
        self.fail = False
        self.hidden: list[str] = ["vault"]

        async def read(
            org: str,
            user_id: str,
            spellings: list[str],
            *,
            shown: Shown,
            label: label_scope.LabelScope | None = None,
        ):
            self.asked.append((org, user_id, spellings, shown))
            self.labels.append(label)
            if self.fail:
                raise TimeoutError("read timed out")
            return [("team-x", 2)], False

        async def spellings(org: str, user_id: str) -> list[str]:
            return ["ben", user_id.lower()]  # sorted, as `folded_spellings`

        async def hidden(org: str) -> list[str]:
            return self.hidden

        async def collections(org: str) -> list[str]:
            return ["col-b", "col-a"]

        async def sources(org: str) -> tuple[list, bool]:
            return [], False

        monkeypatch.setattr(handlers.writes_left, "memories_written_left", read)
        monkeypatch.setattr(handlers, "folded_spellings", spellings)
        monkeypatch.setattr(handlers.auth_context, "org_wide_read_hidden", hidden)
        monkeypatch.setattr(handlers.auth_context, "readable_collections", collections)
        monkeypatch.setattr(handlers, "_sources_left", sources)


@pytest.fixture
def left(monkeypatch: pytest.MonkeyPatch):
    degradations.begin()
    set_current_auth(
        AuthInfo(
            subject="annadmin",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ORG_ADMIN,),
            is_service_account=False,
        )
    )
    yield _Left(monkeypatch)
    set_current_auth(None)


def _row(scope_type: str, scope_value: str) -> dict[str, Any]:
    return {
        "id": _ID,
        "org": ORG,
        "scope_type": scope_type,
        "scope_value": scope_value,
        "requester": "annadmin",
        "status": "completed",
        "current_step": 99,
        "failure_reason": "",
        "requested_at": _AT,
        "completed_at": _AT,
        "residue_count": 0,
        "verified_at": _AT,
        "residue": "{}",
        "census": '{"loom.memory": 0}',
        "purge": False,
    }


async def _status(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> ErasureStatusOutput:
    async def fetch(*_: Any, **__: Any) -> dict[str, Any]:
        return row

    async def authorize(*_: Any, **__: Any) -> bool:
        return True

    async def no_holds(*_: Any, **__: Any) -> dict:
        return {}

    async def no_ledger_row(*_: Any) -> None:
        return None

    monkeypatch.setattr(handlers.erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(handlers, "_authorize_status_read", authorize)
    monkeypatch.setattr(handlers, "_hold_fields", no_holds)
    monkeypatch.setattr(handlers.erasure_pg_ledger, "keys_retired", no_ledger_row)
    return await handlers.handle_erasure_status(ErasureStatusInput(erasure_id=_ID))


async def test_a_user_erasures_status_names_the_memories_the_person_wrote(
    monkeypatch: pytest.MonkeyPatch, left: _Left
) -> None:
    """Fails when the status of a completed user erasure says nothing of the person's own
    writes, or counts them in a namespace the caller may not read."""
    out = await _status(monkeypatch, _row("user_id", USER))
    assert [(m.namespace, m.memories) for m in out.memories_written_left or []] == [("team-x", 2)]
    assert out.memories_written_left_truncated is False
    [(org, user_id, writers, shown)] = left.asked
    # The user's spellings: the read finds the tokens made under any of them.
    assert (org, user_id, writers) == (ORG, USER, ["ben", USER])
    assert shown == Shown(hidden=("vault",), collections=("col-a", "col-b"))
    assert degradations.current() == []


async def test_the_count_takes_the_callers_label_scope_decided_first(
    monkeypatch: pytest.MonkeyPatch, left: _Left
) -> None:
    """Fails when the count a caller with a principal reads takes rows a lapsed removal
    hides from it: the read takes the request's org-wide label scope, which decides the
    request's store figures before the read (`request_work.decided_scope`). With auth off
    it takes none: no row is hidden from that caller."""
    scope = label_scope.LabelScope(targets=None, unheld={"team-x": ("rm:team-x:1",)})
    decided: list[tuple[str, object]] = []

    async def decide(org: str, targets: object) -> label_scope.LabelScope:
        decided.append((org, targets))
        return scope

    monkeypatch.setattr(request_work, "decided_scope", decide)
    await _status(monkeypatch, _row("user_id", USER))
    assert (decided, left.labels) == ([(ORG, None)], [scope])
    set_current_auth(None)
    await _status(monkeypatch, _row("user_id", USER))
    assert (len(decided), left.labels[-1]) == (1, None)


@pytest.mark.parametrize("cause", ["read", "hidden", "tokens_uncopied"])
async def test_a_failed_read_answers_the_status_with_the_counts_null(
    monkeypatch: pytest.MonkeyPatch, left: _Left, cause: str
) -> None:
    """A read that fails, a hidden set that could not be read, or, under Postgres, a token
    table its upgrade has not copied yet answers null and notes it: never "none"."""
    if cause == "read":
        left.fail = True
    elif cause == "hidden":
        left.hidden = ["*"]
    else:

        async def uncopied(step: str) -> None:
            raise RuntimeError(f"{step} has not passed")

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(mode_steps, "ready", uncopied)
    out = await _status(monkeypatch, _row("user_id", USER))
    assert out.memories_written_left is None and out.status == "completed"
    assert degradations.current() == ["erasure.status: memories_written_left_unread"]


async def test_another_scope_reads_nothing(monkeypatch: pytest.MonkeyPatch, left: _Left) -> None:
    out = await _status(monkeypatch, _row("namespace", "team-x"))
    assert out.memories_written_left == [] and left.asked == []


async def test_a_user_erasures_answer_names_the_memories_the_person_wrote(
    monkeypatch: pytest.MonkeyPatch, left: _Left
) -> None:
    """`erasure.request` of a user answers the counts beside the saga's outcome; another
    scope's answer holds none."""

    async def begin(input: ErasureRequestInput, **_: Any):
        return input, {}, _ID, _AT

    async def saga(**_: Any) -> ErasureRequestOutput:
        return ErasureRequestOutput(erasure_id=_ID, status="completed", steps=[], requested_at=_AT)

    async def nothing(*_: Any, **__: Any) -> bool:
        return True

    @contextlib.asynccontextmanager
    async def session():
        yield

    monkeypatch.setattr(handlers, "begin_erasure", begin)
    monkeypatch.setattr(handlers, "run_saga", saga)
    monkeypatch.setattr(handlers, "saga_session", session)
    monkeypatch.setattr(handlers.hold_waits, "require_holds_rollout", nothing)
    monkeypatch.setattr(handlers, "_admin_of_scope_namespace", nothing)
    monkeypatch.setattr(handlers.authz, "org_reach", lambda *_a: True)

    async def no_plan(org: str, names: Any) -> str:
        return ""

    # No label namespace's rows to reach: the request reads no label state.
    monkeypatch.setattr(handlers.label_reach, "plan_detail", no_plan)
    out = await handlers.handle_erasure_request(
        ErasureRequestInput(org=ORG, scope_type="user_id", scope_value=USER, requester="a")
    )
    assert [(m.namespace, m.memories) for m in out.memories_written_left or []] == [("team-x", 2)]
    out = await handlers.handle_erasure_request(
        ErasureRequestInput(org=ORG, scope_type="namespace", scope_value="team-x", requester="a")
    )
    assert out.memories_written_left == [] and len(left.asked) == 1


_SCOPES = ["namespace", "session", "user_id", "namespace_list"]


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch, left: _Left) -> None:
    """A registration that succeeds, with every check before it passed."""

    async def begin(input: ErasureRequestInput, **_: Any):
        return input, {}, _ID, _AT

    async def nothing(*_: Any, **__: Any) -> bool:
        return True

    async def no_plan(org: str, names: Any) -> str:
        return ""

    @contextlib.asynccontextmanager
    async def session():
        yield

    monkeypatch.setattr(handlers, "begin_erasure", begin)
    monkeypatch.setattr(handlers, "saga_session", session)
    monkeypatch.setattr(handlers.hold_waits, "require_holds_rollout", nothing)
    monkeypatch.setattr(handlers, "require_session_rollout", nothing)
    monkeypatch.setattr(handlers, "_admin_of_scope_namespace", nothing)
    monkeypatch.setattr(handlers.authz, "org_reach", lambda *_a: True)
    monkeypatch.setattr(handlers.label_reach, "plan_detail", no_plan)


def _steps_that_raise(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    async def steps(run: Any, _residue: Any) -> None:
        run.completed |= {"b.delete", "a.delete"}
        raise error

    monkeypatch.setattr(saga, "_run_steps", steps)


async def _erase(scope_type: str) -> ErasureRequestOutput:
    if scope_type == "session":
        return await handlers.erase_session(ORG, "team-x", "s", requester="a")
    if scope_type == "namespace_list":
        return await handlers.erase_namespace(ORG, "team-x", requester="a")
    return await handlers.handle_erasure_request(
        ErasureRequestInput(org=ORG, scope_type=scope_type, scope_value="team-x", requester="a")
    )


@pytest.mark.parametrize(
    "error",
    [pg.PostgresUnavailableError("Postgres did not answer"), RuntimeError("no such state")],
    ids=["a store's outage", "a fault"],
)
@pytest.mark.parametrize("scope_type", _SCOPES)
async def test_a_run_that_raises_once_recorded_answers_its_id_in_progress(
    monkeypatch: pytest.MonkeyPatch, recorded: None, error: Exception, scope_type: str
) -> None:
    """Fails when an erasure whose request is recorded answers an error, so the caller is not
    told that recovery will run it, nor under which id, or leaves out the steps it finished."""
    _steps_that_raise(monkeypatch, error)
    out = await _erase(scope_type)
    assert (out.erasure_id, out.status, out.completed_at) == (_ID, "in_progress", None)
    assert out.steps_completed == ["a.delete", "b.delete"]


@pytest.mark.parametrize("scope_type", _SCOPES)
async def test_a_registration_that_fails_raises(
    monkeypatch: pytest.MonkeyPatch, recorded: None, scope_type: str
) -> None:
    """Fails when an erasure nothing recorded answers `in_progress`."""

    async def begin(*_: Any, **__: Any) -> Any:
        raise pg.PostgresUnavailableError("Postgres did not answer")

    monkeypatch.setattr(handlers, "begin_erasure", begin)
    with pytest.raises(pg.PostgresUnavailableError):
        await _erase(scope_type)


@pytest.mark.parametrize("scope_type", _SCOPES)
async def test_a_cancelled_run_is_not_answered(
    monkeypatch: pytest.MonkeyPatch, recorded: None, scope_type: str
) -> None:
    """Fails when a cancellation, as of a call whose lease is lost, is taken for an answer."""
    _steps_that_raise(monkeypatch, asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await _erase(scope_type)


async def test_a_collection_pass_fails_with_its_run_and_a_named_erasure_does_not(
    monkeypatch: pytest.MonkeyPatch, recorded: None
) -> None:
    """Fails when a namespace_gc pass whose erasure raised ends as a pass that worked, or
    when `person.remove`, which names the erasure, gets the error."""

    async def none_held(*_: Any) -> set[str]:
        return set()

    monkeypatch.setattr(legal_holds, "namespaces_with_active_holds", none_held)
    _steps_that_raise(monkeypatch, pg.PostgresUnavailableError("Postgres did not answer"))
    found: Any = [SimpleNamespace(org=ORG, namespace="team-x", rows=1)]
    cfg = namespace_gc.GcConfig(batch=10, sagas_per_pass=5, requester="gc", external=False)
    with pytest.raises(pg.PostgresUnavailableError):
        await namespace_gc._erase(found, cfg, namespace_gc.GcResult())
    out = await namespace_purge.erase_namespaces(
        ORG, ["team-x"], requester="a", external=False, answers_its_id=True
    )
    assert (out.erasure_id, out.status) == (_ID, "in_progress")


async def test_a_run_no_call_answers_for_raises_its_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the recovery worker or the CLI no longer sees why a run stopped."""
    _steps_that_raise(monkeypatch, RuntimeError("no such state"))
    with pytest.raises(RuntimeError, match="no such state"):
        await saga.run_saga(
            input=ErasureRequestInput(
                org=ORG, scope_type="namespace", scope_value="team-x", requester="a"
            ),
            row={},
            erasure_id=_ID,
            requested_at=_AT,
            previously_completed=set(),
        )


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (None, ""),
        (pg.PostgresUnavailableError("Postgres did not answer"), "POSTGRES_UNAVAILABLE"),
        (RequestDeadlineError("past its deadline"), "REQUEST_DEADLINE"),
        (LegalHoldError("held", hold_ids=["H-1"]), "LEGAL_HOLD"),
        (RuntimeError("no such state"), "INTERNAL_ERROR"),
    ],
    ids=["removed", "a store's outage", "the deadline", "a hold", "a fault"],
)
async def test_a_collection_delete_names_its_recorded_erasure(
    monkeypatch: pytest.MonkeyPatch, recorded: None, error: Exception | None, code: str
) -> None:
    """Fails when the removal that follows a recorded erasure raises without its id, or
    under another code than its own."""

    async def remove(org: str, namespace: str) -> Any:
        if error is not None:
            raise error
        return SimpleNamespace(deleted=True)

    async def not_held(*_: Any, **__: Any) -> None:
        return None

    _steps_that_raise(monkeypatch, pg.PostgresUnavailableError("Postgres did not answer"))
    monkeypatch.setattr(legal_holds, "assert_namespace_not_held", not_held)
    monkeypatch.setattr(collections, "resolve_subject", lambda _org: "u")
    monkeypatch.setattr(collections, "delete_namespace", remove)
    delete = collections.handle_collection_delete(CollectionDeleteInput(org=ORG, namespace="col-x"))
    if error is None:
        out = await delete
        assert (out.erasure_id, out.erasure_status, out.deleted) == (_ID, "in_progress", True)
        return
    bound = request_id_var.set("r-1")
    try:
        with pytest.raises(LoomServerError) as raised:
            await delete
    finally:
        request_id_var.reset(bound)
    detail = raised.value.to_detail()
    # An uncoded error's answer names the request, as the transport's own does.
    assert detail.get("request_id") == ("r-1" if code == "INTERNAL_ERROR" else None)
    assert (detail["code"], detail["erasure_id"]) == (code, _ID)
