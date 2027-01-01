"""`memory.list` with `deleted_only` marks the deleted rows whose whole text the refusal
policy of their user holds as a deleted value, for a caller who holds the role
`memory.restore` needs: a restore of such a row is refused. The mark rides every
projection, and a row without it says nothing."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import authz
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import ch as ch_client
from server.core import pg
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendUnavailableError
from server.identity.domain.read_scope import ReadFilters, read_filters_bound
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput, _MemoryListEntry
from server.memory.app import query as mq
from server.memory.app import restore_marks
from server.memory.domain import refusals as fingerprints
from server.memory.store import refusals as refusal_store
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape
from server.operations import read_projection
from server.operations.base import Role
from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS
from tests.unit.test_memory_refusals import _Policy

ORG, NS = "acme", "team"
UNREAD = "memory.list: restore_refusals_unread"
# What memory.delete removed, the same text in another case and spacing, and a text
# that holds it among other words.
DELETED = "the copper lark sings at dawn."
DELETED_RESPELLED = "The Copper  Lark sings at DAWN."
DELETED_WITHIN = f"Note: {DELETED} Then more."
EXPIRED = "The rollout plan is on the wiki."


def _row(key: str, value: Any, *, user: str = "u", deleted: bool = True, **more: Any) -> MemoryRow:
    """A row of a list page, whose `value` is the stored preview as the page read it."""
    columns: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "agent": "bot",
        "user_id": user,
        "session_id": "-",
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_OID, key)),
        "memory_key": key,
        "value": value,
        "memory_type": "semantic",
        "confidence": 1.0,
        "version": 7,
        "created_at": datetime(2026, 9, 1),
        "expires_at": None,
        "tombstoned_at": naive_utc_now() - timedelta(days=1) if deleted else None,
        "pinned": False,
    }
    return MemoryRow(**columns | more)


@pytest.fixture
def page(monkeypatch: pytest.MonkeyPatch) -> list[MemoryRow]:
    """The rows the store lists, in a namespace whose version does not move and whose
    rows no instruction file names."""
    rows: list[MemoryRow] = []

    async def nsv(org: str, ns: str, **kw: Any) -> int:
        return 0

    async def count(identity: Any, **k: Any) -> int:
        return len(rows)

    async def no_refs(input: Any, sha256_by_id: dict[str, str]) -> dict[str, Any]:
        return {}

    async def listed(*a: Any, **k: Any) -> list[MemoryRow]:
        return list(rows)

    async def same(found: list[MemoryRow], **k: Any) -> list[MemoryRow]:
        return found

    monkeypatch.setattr(memory_repo, "namespace_version", nsv)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count)
    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", same)
    monkeypatch.setattr(memory_repo, "recovered_rows", same)
    monkeypatch.setattr(mq, "_instruction_refs", no_refs)
    mq.reset_list_counts_cache()
    return rows


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> _Policy:
    """The refusal policy of the namespace: user `u` deleted `DELETED` with memory.delete."""
    ledger = _Policy().holding("identity", "u", DELETED)
    monkeypatch.setattr(restore_marks, "get_client", lambda: ledger)
    return ledger


@pytest.fixture
def notes() -> Iterator[list[str]]:
    """The `degraded` notes of the request."""
    degradations.begin()
    yield degradations.current
    degradations.begin()


@pytest.fixture
def as_caller() -> Iterator[Any]:
    """Run the rest of the test as a principal whose token names its role on the
    namespace, so the role is read from no grant, and leave none bound."""

    def bind(role: Role) -> AuthInfo:
        auth = AuthInfo(
            subject="vera",
            org=ORG,
            namespaces=(NS,),
            roles=(role,),
            session_id="",
            is_service_account=False,
            ns_roles=((NS, role.name.lower()),),
        )
        set_current_auth(auth)
        return auth

    yield bind
    set_current_auth(None)


async def _listed(**asked: Any) -> dict[str, dict[str, Any]]:
    """The page's entries as the wire carries them, by key."""
    out = await mq._handle_memory_list(
        MemoryListInput(org=ORG, namespace=NS, agent="*", **asked), None
    )
    return {e["memory_key"]: e for e in out.model_dump()["entries"]}


def _entries(rows: list[MemoryRow]) -> list[tuple[_MemoryListEntry, MemoryRow]]:
    """`rows` as the pairs the list hands the marks, each entry unmarked."""
    return [(_MemoryListEntry.model_construct(restore_refused=False), row) for row in rows]


async def test_a_deleted_page_marks_only_the_row_whose_whole_text_was_deleted(
    page: list[MemoryRow], policy: _Policy, notes: Any
) -> None:
    """One tombstone is the text a delete removed, one holds that text in another case
    and spacing, one holds it among other words, and one is an expiry's. Fails when the
    first carries no mark, so the page offers a Restore that cannot work, when another
    carries one from a match of a part of its text, when the page takes more than one
    statement, or when a page that was looked up says its marks are missing."""
    page += [
        _row("deleted", DELETED),
        _row("respelled", DELETED_RESPELLED),
        _row("within", DELETED_WITHIN),
        _row("expired", EXPIRED),
    ]
    entries = await _listed(deleted_only=True)
    assert entries["deleted"]["restore_refused"] is True
    assert [key for key, e in entries.items() if "restore_refused" in e] == ["deleted"]
    assert len(policy.sent) == 1
    assert notes() == []


async def test_a_list_that_did_not_ask_for_deleted_rows_reads_no_refusal(
    page: list[MemoryRow], policy: _Policy
) -> None:
    """The same tombstone listed among the live rows. Fails when a list other than the
    recovery view pays the policy read or carries the mark."""
    page.append(_row("deleted", DELETED))
    entries = await _listed(include_tombstoned=True)
    assert "restore_refused" not in entries["deleted"]
    assert policy.sent == []


async def test_a_viewer_gets_no_mark_and_no_refusal_is_read(
    page: list[MemoryRow], policy: _Policy, as_caller: Any
) -> None:
    """Fails when a caller without the role `memory.restore` needs learns which deleted
    texts the policy holds."""
    page.append(_row("deleted", DELETED))
    as_caller(Role.VIEWER)
    assert "restore_refused" not in (await _listed(deleted_only=True))["deleted"]
    assert policy.sent == []
    as_caller(Role.WRITER)
    assert (await _listed(deleted_only=True))["deleted"]["restore_refused"] is True


async def test_a_token_bounded_to_one_user_gets_no_mark(
    page: list[MemoryRow], policy: _Policy, as_caller: Any
) -> None:
    """The gate refuses `memory.restore` to a token bounded below the namespace, whatever
    its role. Fails when such a writer is served the mark."""
    page.append(_row("deleted", DELETED))
    auth = as_caller(Role.WRITER)
    with read_filters_bound(auth, ReadFilters(scope="own_user", user_id="u", session_id=None)):
        assert "restore_refused" not in (await _listed(deleted_only=True))["deleted"]
    assert policy.sent == []


async def test_each_row_is_looked_up_in_the_scopes_of_its_own_user(
    page: list[MemoryRow], policy: _Policy, notes: Any
) -> None:
    """Two users each deleted a text of their own, and each holds a tombstone of both
    texts. Fails when a row is marked from the deletion of another user, whose restore
    the fence admits, when a user's own deleted text is left unmarked, or when the two
    users take a statement each."""
    policy.holding("identity", "v", EXPIRED)
    page += [
        _row("u-own", DELETED),
        _row("u-other", EXPIRED),
        _row("v-own", EXPIRED, user="v"),
        _row("v-other", DELETED, user="v"),
    ]
    entries = await _listed(deleted_only=True)
    assert [key for key, e in entries.items() if e.get("restore_refused")] == ["u-own", "v-own"]
    assert len(policy.sent) == 1
    assert notes() == []


async def test_only_a_deleted_row_whose_whole_value_was_read_is_looked_up(
    page: list[MemoryRow], policy: _Policy, notes: Any
) -> None:
    """A preview cut at the stored length is not the value a restore writes, a row past
    its expiry is not deleted yet, a redacted row holds no text to bring back, and the
    list sends nothing derived from the value of a `high` row. Fails when any of them is
    marked from what the page read, or counted as a row whose mark is missing."""
    page += [
        _row("cut", DELETED, value_truncated=True),
        _row("waiting", DELETED, deleted=False, expires_at=naive_utc_now() - timedelta(hours=1)),
        _row("redacted", DELETED, redacted_at=naive_utc_now()),
        _row("high", DELETED, sensitivity="high"),
        _row("empty", None),
    ]
    entries = await _listed(deleted_only=True)
    assert [k for k, e in entries.items() if "restore_refused" in e] == []
    assert policy.sent == []
    assert notes() == []


async def test_a_deleted_value_that_is_not_text_is_not_looked_up(
    page: list[MemoryRow], policy: _Policy, notes: Any
) -> None:
    """The policy holds an object, a list, a number and a boolean as deleted values, and
    the page a tombstone of each. Fails when the list hashes a value other than text,
    marks such a row, or says a mark is missing: `memory.restore` answers for them."""
    values = {
        "record": {"door": "east", "shift": "night"},
        "items": [DELETED],
        "count": 4411,
        "flag": True,
    }
    policy.holding("identity", "u", *values.values())
    page += [_row(key, value) for key, value in values.items()]
    entries = await _listed(deleted_only=True)
    assert [k for k, e in entries.items() if "restore_refused" in e] == []
    assert policy.sent == []
    assert notes() == []


async def test_the_mark_rides_a_projection_that_does_not_name_it(
    page: list[MemoryRow], policy: _Policy
) -> None:
    """A page names the fields it reads and a replica a build behind would refuse this
    one by name. Fails when a projected entry drops the mark."""
    page += [_row("deleted", DELETED), _row("expired", EXPIRED)]
    entries = await _listed(deleted_only=True, fields=["tombstoned_at"])
    assert entries["deleted"]["restore_refused"] is True
    assert entries["expired"].keys() >= {"memory_key", "tombstoned_at"}
    assert "restore_refused" not in entries["expired"]
    assert "restore_refused" in read_projection.LIST_ENTRY_ALWAYS


async def test_a_page_of_any_size_is_looked_up_whole(
    page: list[MemoryRow], monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """A page of 300 tombstones, every second one a text its user deleted. Fails when
    the list marks only some of the rows the policy holds, takes more than one
    statement for fingerprints that fit one, or says marks are missing."""
    texts = [f"note {n} is gone" for n in range(300)]
    ledger = _Policy().holding("identity", "u", *texts[::2])
    monkeypatch.setattr(restore_marks, "get_client", lambda: ledger)
    page += [_row(f"k{n:03}", text) for n, text in enumerate(texts)]
    entries = await _listed(deleted_only=True, limit=300)
    marked = [key for key, e in entries.items() if e.get("restore_refused")]
    assert marked == [f"k{n:03}" for n in range(0, 300, 2)]
    assert len(ledger.sent) == 1
    assert notes() == []


async def test_a_policy_read_that_fails_leaves_the_marks_out_and_says_so(
    page: list[MemoryRow], policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """`memory.restore` stays the gate. Fails when a failed read fails the list, or when
    the answer does not say its marks are missing."""

    async def away(*a: Any, **k: Any) -> list[dict[str, Any]]:
        raise RuntimeError("the refusal table is away")

    monkeypatch.setattr(policy, "query_all", away)
    page.append(_row("deleted", DELETED))
    assert "restore_refused" not in (await _listed(deleted_only=True))["deleted"]
    assert notes() == [f"{UNREAD} (RuntimeError)"]


async def test_a_role_read_that_fails_leaves_the_marks_out_and_the_list_answers(
    page: list[MemoryRow], policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """The role the mark is served to is read from the grants. Fails when a read of
    them that raises fails the list, when the policy is read for a caller whose role
    is not known, or when the answer does not say its marks are missing."""

    async def away(org: str, namespace: str, role: Role) -> bool | None:
        raise BackendUnavailableError("the grants are away")

    monkeypatch.setattr(authz, "row_reach", away)
    page.append(_row("deleted", DELETED))
    assert "restore_refused" not in (await _listed(deleted_only=True))["deleted"]
    assert notes() == [f"{UNREAD} (BackendUnavailableError)"]
    assert policy.sent == []


async def test_a_role_that_could_not_be_verified_gets_no_mark_and_the_answer_says_so(
    page: list[MemoryRow], policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """A refusal after a failed grant read is no answer on the role. Fails when such a
    caller is served a mark, or is told nothing: the same call marks its rows once the
    grants are read."""

    async def unverified(org: str, namespace: str, role: Role) -> bool | None:
        return None

    monkeypatch.setattr(authz, "row_reach", unverified)
    page.append(_row("deleted", DELETED))
    assert "restore_refused" not in (await _listed(deleted_only=True))["deleted"]
    assert notes() == [f"{UNREAD} (role not verified)"]
    assert policy.sent == []


async def test_a_caller_without_the_role_is_told_nothing_of_the_marks(
    page: list[MemoryRow], policy: _Policy, as_caller: Any, notes: Any
) -> None:
    """Fails when a viewer, who gets no mark by design, reads that marks are missing."""
    page.append(_row("deleted", DELETED))
    as_caller(Role.VIEWER)
    await _listed(deleted_only=True)
    assert notes() == []


async def test_a_full_pool_is_sent_no_statement_for_the_marks(
    page: list[MemoryRow], policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """The marks are optional work beside the page: a statement that waits for a slot
    stands in the queue ahead of the reads sent after it. Fails when the caller's role
    or the policy is read while the pool has no free slot, when the answer does not say
    so, or when the page is priced for reads it did not make."""
    asked: list[Role] = []

    async def role(org: str, namespace: str, required: Role) -> bool | None:
        asked.append(required)
        return True

    monkeypatch.setattr(authz, "row_reach", role)
    monkeypatch.setattr(restore_marks, "pool_has_room", lambda slots: False)
    page.append(_row("deleted", DELETED))
    assert "restore_refused" not in (await _listed(deleted_only=True))["deleted"]
    assert notes() == [f"{UNREAD} (pool)"]
    assert (asked, policy.sent) == ([], [])
    assert current_budget_shape() == ""


@pytest.mark.parametrize("room", [True, False], ids=["room", "full"])
async def test_under_postgres_the_lookup_takes_one_connection_of_a_pool_with_room(
    policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any, room: bool
) -> None:
    """The Postgres policy is read on a Postgres connection. Fails when a page takes
    more than one connection or one statement for its marks, when a full ClickHouse
    pool, which that read takes no slot of, leaves the marks out, or when a full
    Postgres pool is asked for a connection."""
    taken: list[_Policy] = []

    @asynccontextmanager
    async def connection() -> AsyncIterator[_Policy]:
        taken.append(policy)
        yield policy

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(pg, "pool_has_room", lambda places: room)
    monkeypatch.setattr(restore_marks, "pool_has_room", lambda slots: False)
    pairs = _entries(
        [_row("mine", DELETED), _row("theirs", DELETED, user="v"), _row("within", DELETED_WITHIN)]
    )
    await restore_marks.mark_restore_refused(ORG, NS, pairs, narrowed=False)
    if room:
        assert [entry.restore_refused for entry, _ in pairs] == [True, False, False]
        assert len(taken) == 1
        assert policy.sent == [refusal_store._PG_CANDIDATES]
        assert notes() == []
    else:
        assert not any(entry.restore_refused for entry, _ in pairs)
        assert (taken, policy.sent) == ([], [])
        assert notes() == [f"{UNREAD} (pool)"]


async def test_the_policy_read_stops_when_the_page_is_cut(
    page: list[MemoryRow], policy: _Policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marks have a time bound of their own. Fails when the statement they send is
    not one ClickHouse stops once the cut closes its connection, so it runs on to its
    class deadline after the list answered."""
    read, stops = policy.query_all, []

    async def watched(sql: str, params: Any = None) -> list[dict[str, Any]]:
        stops.append(ch_client._stops_when_cut_var.get())
        return await read(sql, params)

    monkeypatch.setattr(policy, "query_all", watched)
    page.append(_row("deleted", DELETED))
    assert (await _listed(deleted_only=True))["deleted"]["restore_refused"] is True
    assert stops and all(stops)


async def test_a_row_of_another_namespace_on_the_page_is_not_looked_up(
    page: list[MemoryRow], policy: _Policy, notes: Any
) -> None:
    """The policy is read under the namespace the list was asked for. Fails when a row
    the page carries from another namespace is looked up in that policy, or counted as
    a row whose mark is missing."""
    page.append(_row("elsewhere", DELETED, namespace="team-branch"))
    assert "restore_refused" not in (await _listed(deleted_only=True))["elsewhere"]
    assert policy.sent == []
    assert notes() == []


async def test_a_lookup_past_the_time_bound_leaves_the_marks_out_and_says_so(
    policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """The policy never answers. Fails when the list waits past its bound for the
    marks, raises, or does not say which bound left them out."""

    async def hangs(*a: Any, **k: Any) -> list[dict[str, Any]]:
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(policy, "query_all", hangs)
    pairs = _entries([_row("deleted", DELETED)])
    await restore_marks.mark_restore_refused(ORG, NS, pairs, narrowed=False, within_s=0.01)
    assert pairs[0][0].restore_refused is False
    assert notes() == [f"{UNREAD} (time bound)"]


async def test_a_role_read_past_the_time_bound_leaves_the_marks_out_and_says_so(
    policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """The grants never answer. Fails when the list waits past its bound for the
    caller's role, or reads the policy for a caller whose role it does not know."""

    async def hangs(org: str, namespace: str, role: Role) -> bool | None:
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(authz, "row_reach", hangs)
    pairs = _entries([_row("deleted", DELETED)])
    await restore_marks.mark_restore_refused(ORG, NS, pairs, narrowed=False, within_s=0.01)
    assert pairs[0][0].restore_refused is False
    assert notes() == [f"{UNREAD} (time bound)"]
    assert policy.sent == []


async def test_the_marks_of_a_read_with_a_time_of_its_own_stop_by_it(
    policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """The list of the private notes beside a team's page is cut at a time of its own.
    Fails when its marks are read past that time, which would cost the caller the
    notes, when a time already past still reads the caller's role or the policy, or
    when a time still ahead leaves the marks out."""
    asked: list[Role] = []
    reach = authz.row_reach

    async def role(org: str, namespace: str, required: Role) -> bool | None:
        asked.append(required)
        return await reach(org, namespace, required)

    monkeypatch.setattr(authz, "row_reach", role)
    now = asyncio.get_running_loop().time()
    pairs = _entries([_row("deleted", DELETED)])
    await restore_marks.mark_restore_refused(ORG, NS, pairs, narrowed=False, by=now + 60)
    assert pairs[0][0].restore_refused is True
    assert notes() == []
    # One row, as a page of a few private notes: no hash loop yields before the lookup.
    late = _entries([_row("deleted", DELETED)])
    await restore_marks.mark_restore_refused(ORG, NS, late, narrowed=False, by=now - 1)
    assert (len(asked), len(policy.sent)) == (1, 1)
    assert late[0][0].restore_refused is False
    assert notes() == [f"{UNREAD} (time bound)"]


async def test_the_time_bound_cuts_the_hashes_of_a_large_page(policy: _Policy, notes: Any) -> None:
    """A page hashes one text for each row before its lookup, and its time is spent
    within the first hashes. Fails when the hashes of a large page run in one stretch
    that the bound cannot cut, so the statement is sent after the time is over."""
    pairs = _entries([_row(f"k{n:03}", f"note {n} is gone") for n in range(250)])
    await restore_marks.mark_restore_refused(ORG, NS, pairs, narrowed=False, within_s=1e-6)
    assert policy.sent == []
    assert not any(entry.restore_refused for entry, _ in pairs)
    assert notes() == [f"{UNREAD} (time bound)"]


async def test_a_page_that_reads_the_policy_is_held_to_that_shapes_budget(
    page: list[MemoryRow], policy: _Policy, as_caller: Any
) -> None:
    """The role read and the lookup may add their whole bound to a page. Fails when
    such a page is held to the budget of a list that reads neither, or when a read
    narrowed below the namespace, which reads neither, is priced for them."""
    page.append(_row("deleted", DELETED))
    auth = as_caller(Role.WRITER)
    with read_filters_bound(auth, ReadFilters(scope="own_user", user_id="u", session_id=None)):
        await _listed(deleted_only=True)
    assert current_budget_shape() == ""
    await _listed(deleted_only=True)
    assert current_budget_shape() == restore_marks.SHAPE
    priced = OP_SHAPE_BUDGETS_P99_MS["memory.list"][restore_marks.SHAPE]
    assert priced >= OP_BUDGETS_P99_MS["memory.list"] + restore_marks.PROBE_WITHIN_S * 1000


def _authority(monkeypatch: pytest.MonkeyPatch, native: bool, ledger: _Policy) -> None:
    """Serve the policy reads from `ledger`, under Postgres when `native`."""

    @asynccontextmanager
    async def connection() -> AsyncIterator[_Policy]:
        yield ledger

    if native:
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "connection", connection)


@pytest.mark.parametrize("native", [False, True], ids=["clickhouse", "postgres"])
async def test_the_lookup_answers_each_text_from_the_scopes_of_its_own_user(
    monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    """A point deletion of `u`, an erasure's of `v`, a deletion of `w` everywhere and the
    namespace's own scope each hold one text. Fails, on either authority, when a text
    is answered from the scope of another user, when one the namespace holds is missed
    for any user, when a text that respells or only contains a held one is answered as
    held, when the page takes more than one statement, or an empty page any."""
    ledger = (
        _Policy("the namespace erased this")
        .holding("identity", "u", DELETED)
        .holding("erased_identity", "v", "an erasure removed this")
        .holding("user_id", "w", "w is gone everywhere")
    )
    _authority(monkeypatch, native, ledger)
    asked = [
        ("u", DELETED, True),
        ("v", DELETED, False),
        ("v", "an erasure removed this", True),
        ("u", "an erasure removed this", False),
        ("w", "w is gone everywhere", True),
        ("u", "w is gone everywhere", False),
        ("u", "the namespace erased this", True),
        ("x", "the namespace erased this", True),
        ("u", DELETED_RESPELLED, False),
        ("u", DELETED_WITHIN, False),
        ("u", DELETED, True),
    ]
    texts = [(user, text) for user, text, _held in asked]
    held = await refusal_store.refused_whole_texts(ledger, ORG, NS, texts)
    assert held == [held_ for _user, _text, held_ in asked]
    assert len(ledger.sent) == 1
    assert await refusal_store.refused_whole_texts(ledger, ORG, NS, []) == []
    assert len(ledger.sent) == 1


@pytest.mark.parametrize("native", [False, True], ids=["clickhouse", "postgres"])
async def test_the_lookup_binds_the_fingerprint_a_deletion_records_a_whole_value_under(
    monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    """Fails when the fingerprint looked up for a text is not the one the write fence
    holds for the whole value: the mark and `memory.restore` would then disagree on a
    text a delete removed."""
    ledger = _Policy()
    _authority(monkeypatch, native, ledger)
    bound: list[tuple[str, int, str]] = []

    async def query_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
        bound.extend(tuple(c) for c in params["candidates"])
        return []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        # the namespace's leg of `_PG_CANDIDATES`: the kinds, the units and the digests
        bound.extend(zip(*args[11:14], strict=True))
        return []

    monkeypatch.setattr(ledger, "query_all", query_all)
    monkeypatch.setattr(ledger, "fetch", fetch)
    assert await refusal_store.refused_whole_texts(ledger, ORG, NS, [("u", DELETED)]) == [False]
    exact, _texts = fingerprints.inspect(DELETED)
    assert set(bound) == exact == {("value", 0, fingerprints.sha256_value(DELETED))}


async def test_a_page_past_one_parameter_is_looked_up_in_further_statements() -> None:
    """Two users whose ids fill a parameter each, and a thousand texts of a third whose
    fingerprints fill more than one. Fails when a text is looked up in a statement that
    does not read its own user's scope, or when a page past a parameter's size is cut
    short instead of taking one more statement."""
    long_a, long_b = "a" * 40_000, "b" * 40_000
    ledger = _Policy().holding("identity", long_a, DELETED).holding("identity", long_b, EXPIRED)
    asked = [(long_a, DELETED, True), (long_a, EXPIRED, False)]
    asked += [(long_b, EXPIRED, True), (long_b, DELETED, False)]
    texts = [(user, text) for user, text, _held in asked]
    held = await refusal_store.refused_whole_texts(ledger, ORG, NS, texts)
    assert held == [held_ for _user, _text, held_ in asked]
    assert len(ledger.sent) == 2

    many = [f"note {n} is gone" for n in range(1000)]
    ledger = _Policy().holding("identity", "u", *many[::2])
    held = await refusal_store.refused_whole_texts(ledger, ORG, NS, [("u", t) for t in many])
    assert held == [n % 2 == 0 for n in range(1000)]
    assert len(ledger.sent) == 2


def test_an_entry_says_nothing_of_a_restore_unless_it_would_be_refused() -> None:
    def entry(**over: Any) -> dict[str, Any]:
        row = _MemoryListEntry(
            memory_key="k",
            memory_type="semantic",
            confidence=1.0,
            version=1,
            created_at="2026-09-19T00:00:00Z",
            **over,
        )
        return row.model_dump()

    assert "restore_refused" not in entry()
    assert entry(restore_refused=True) == entry() | {"restore_refused": True}
