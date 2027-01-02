"""memory.changes with a stubbed store: the bounds, the cursor, the erasure fence, and
that a statement, a barrier or a ledger that fails fails the request with no partial
answer. Three cases run the store's statements on clickhouse-local: the head check a
read by key applies, that check beside a version the reader may not read, and a key
stored again as it was. Each case names the defect that fails it."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import (
    BackendUnavailableError,
    KnownAsOfInFutureError,
    ValidationError,
)
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns
from server.memory.api.models_temporal import MemoryChange, MemoryChangesInput
from server.memory.app import changes
from server.memory.app.past_time import Fence, HistoryStart, head_verdict
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store.past_time import ChangedKey, ChangedPage, ChangeQuery, Head, KeyBounds
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    NEWER_CAPITAL,
    LocalCH,
    assert_folds_apart,
    ddl,
)

SINCE = datetime(2020, 5, 1, 12, 0, tzinfo=UTC)
UNTIL = SINCE + timedelta(hours=3)
_VERSION = 1_900_000_000_000_000_000


# A key's bounds and head when its newest version is its live head.
_PLAIN = KeyBounds(_VERSION, None, None, None, False, SINCE, "", "active")
_NEWEST = Head(_VERSION, None, None, SINCE, "active")


class _Down(RuntimeError):
    pass


def _input(**fields: Any) -> MemoryChangesInput:
    return MemoryChangesInput(
        **{"org": "o", "namespace": "ns", "since": SINCE, "until": UNTIL, **fields}
    )


def _key(user: str, name: str, kind: str = "added") -> ChangedKey:
    return ChangedKey(
        key=("a", user, "-", name),
        kind=kind,
        version_before=None,
        version_after=_VERSION,
        retired_at=None,
        actor="svc",
        source_class="asserted",
        source_trace="",
        text_changed=True,
        versions_in_window=1,
    )


class _Store:
    """A namespace that holds `held`; every statement and the ledger answer, except
    `failing`, which raises. `erasures` is what each read of the ledger holds, the
    last one for every read after. `registration` is the namespace's directory row,
    `due` the epoch second a key passes its deadline under a retention window, and
    `heads` and `bounds` a key's head (None: it has none) and history bounds by name
    where they are not those of a key whose newest version is its live head. The
    statements judge the heads ClickHouse holds, as `store._changes` does: those of
    `heads`, but where `mirror` names another one, for a key whose head under the
    Postgres authority is ahead of ClickHouse's."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        held: list[ChangedKey],
        *,
        failing: str = "",
        erasures: list[Fence] | None = None,
    ) -> None:
        self.held = held
        self.failing = failing
        self.erasures = erasures or [Fence()]
        self.queries: list[tuple[str, ChangeQuery]] = []
        self.ledger_since: list[int] = []
        self.registration: Any = None
        self.due: dict[str, int] = {}
        self.heads: dict[str, Head | None] = {}
        self.mirror: dict[str, Head | None] = {}
        self.bounds: dict[str, KeyBounds] = {}
        self.head_reads: list[list[Any]] = []
        for owner, name, stub in (
            (changes, "_admit", self._admit),
            (changes.store, "bounds_and_heads", self._directory),
            (changes, "_history_start", self._history),
            (changes.store, "changed_keys", self._page),
            (changes.store, "change_counts", self._counts),
            (changes, "_fence", self._fence),
        ):
            monkeypatch.setattr(owner, name, stub)

    def _fail(self, name: str) -> None:
        if self.failing == name:
            raise _Down(name)

    def _kept(self, query: ChangeQuery) -> list[ChangedKey]:
        def due(k: ChangedKey) -> bool:
            # The statement's retention clause: judged at the query's own now.
            return query.retention_days is not None and self.due.get(k.key[3], 2**62) <= query.now_s

        def fenced(k: ChangedKey) -> bool:
            extractor = k.key[:3] == (EXTRACTOR_AGENT, "-", "-")
            return k.key[1].lower() in query.fenced_users or (query.fenced_extractor and extractor)

        def served(k: ChangedKey) -> bool:
            # The statement's head check, on ClickHouse's heads.
            name = k.key[3]
            head = self.mirror[name] if name in self.mirror else self.heads.get(name, _NEWEST)
            now = datetime.fromtimestamp(query.now_s, UTC)
            return head_verdict(head, self.bounds.get(name, _PLAIN), None, now) == "serve"

        return [k for k in self.held if not fenced(k) and not due(k) and served(k)]

    async def _admit(self, *_a: Any, **_kw: object) -> None:
        self._fail("admit")

    async def _directory(self, _org: str, _ns: str, ids: list[Any], *_a: Any, **_k: Any) -> Any:
        self._fail("bounds_and_heads")
        if not ids:
            return {}, {}, self.registration
        self.head_reads.append(list(ids))
        # Each key under the namespace alone (`store.ByName`).
        bounds = {key: {"ns": self.bounds.get(key[3], _PLAIN)} for key in ids}
        heads = {key: self.heads.get(key[3], _NEWEST) for key in ids}
        named = {key: {"ns": h} for key, h in heads.items() if h is not None}
        return bounds, named, self.registration

    async def _history(self, *_a: Any, **_k: Any) -> HistoryStart:
        self._fail("history_start")
        return HistoryStart()

    async def _page(
        self, query: ChangeQuery, *, scope: Any, kinds: Any, after: Any, limit: int, ch: Any = None
    ) -> ChangedPage:
        self._fail("changed_keys")
        self.queries.append(("page", query))
        rows = [
            k
            for k in self._kept(query)
            if (not kinds or k.kind in kinds) and (after is None or k.key > after)
        ]
        return ChangedPage(rows[:limit], len(rows) > limit)

    async def _counts(self, query: ChangeQuery, *, scope: Any, ch: Any = None) -> dict[str, int]:
        self._fail("change_counts")
        self.queries.append(("counts", query))
        out: dict[str, int] = {}
        for k in self._kept(query):
            out[k.kind] = out.get(k.kind, 0) + 1
        return out

    async def _fence(self, _org: str, _ns: str, started_s: int) -> Fence:
        self._fail("ledger")
        self.ledger_since.append(started_s)
        return self.erasures[min(len(self.ledger_since), len(self.erasures)) - 1]


_FOUR = [_key("bob", "k1"), _key("carol", "k2", "deleted"), _key("carol", "k3"), _key("dan", "k4")]


async def test_changes_fence_read_failure_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The erasure ledger is read after the statements: when that read fails the
    request fails, and no entry or count read before it is returned."""
    _Store(monkeypatch, _FOUR, failing="ledger")
    with pytest.raises(_Down, match="ledger"):
        await changes.handle_memory_changes(_input())


@pytest.mark.parametrize(
    "failing", ["admit", "bounds_and_heads", "history_start", "changed_keys", "change_counts"]
)
async def test_changes_store_failure_is_503_no_partial(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """The barrier and each statement failing in turn fail the request: an answer built
    from the statements that succeeded would be a page without its counts, or counts
    without their page."""
    _Store(monkeypatch, _FOUR, failing=failing)
    with pytest.raises(_Down, match=failing):
        await changes.handle_memory_changes(_input())


async def test_changes_projection_behind_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the Postgres authority a write answers at its commit, before ClickHouse's
    history holds its version. The read waits at the delivery barrier of its own
    namespace, then reads with sequential consistency; past the wait it answers 503
    PROJECTION_BEHIND and sends no statement. Fails when the keys are read before the
    barrier, which lists a window written a moment ago as empty, or when a history
    that is behind is read."""
    from server.core.ch import sequential_reads_active
    from server.memory.app import past_time
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    store = _Store(monkeypatch, _FOUR)
    monkeypatch.setattr(changes, "_admit", past_time._admit)
    delivered: list[tuple[str, list[str], int]] = []
    page_of = store._page

    async def _admit(org: str, namespaces: list[str], *, owed: int, **_kw: object) -> bool:
        delivered.append((org, namespaces, owed))
        return True

    async def _keys(query: ChangeQuery, **asked: Any) -> ChangedPage:
        # ClickHouse holds the versions once the barrier's wait has ended.
        if not (delivered and sequential_reads_active()):
            return ChangedPage([], False)
        return await page_of(query, **asked)

    monkeypatch.setattr(pg_validation, "admit", _admit)
    monkeypatch.setattr(changes.store, "changed_keys", _keys)
    out = await changes.handle_memory_changes(_input())
    assert [c.memory_key for c in out.changes] == ["k1", "k2", "k3", "k4"]
    assert delivered == [("o", ["ns"], pg_memory.MEMORY_ROW)]

    async def _behind(org: str, namespaces: list[str], *, owed: int, **_kw: object) -> bool:
        raise ProjectionBehindError("the history is behind")

    store.queries = []
    store.ledger_since = []
    monkeypatch.setattr(pg_validation, "admit", _behind)
    with pytest.raises(ProjectionBehindError) as refused:
        await changes.handle_memory_changes(_input())
    assert (refused.value.status_code, refused.value.code) == (503, "PROJECTION_BEHIND")
    assert store.queries == [] and store.ledger_since == []


@pytest.mark.parametrize("retained_from", [False, True])
async def test_the_history_of_an_erased_user_starts_no_coverage(
    monkeypatch: pytest.MonkeyPatch, retained_from: bool
) -> None:
    """The namespace's only versions are a user's whose erasure is unfinished, all
    recorded after `since`. The answer is that of a namespace that holds no history: a
    history start read without the fence adds `before_retained_history`, or the user's
    oldest stamp as `retained_from`, which says the namespace held something."""
    from server.core.past_time import record_bound_ns
    from server.memory.app import past_time
    from server.memory.app.past_time import _history_start

    oldest = record_bound_ns(SINCE) + 5
    versions = [("carol", oldest), ("Carol", oldest + 7)]

    def _readable(fenced_users: Any) -> list[int]:
        return [v for user, v in versions if user.lower() not in fenced_users]

    async def _before(
        _org: str,
        _ns: str,
        record_ns: int,
        *,
        label: Any,
        scope: Any,
        fenced_users: Any = (),
        ch: Any = None,
    ) -> bool:
        held = _readable(fenced_users)
        return bool(held) and all(v > record_ns for v in held)

    async def _oldest(
        _org: str, _ns: str, *, label: Any, scope: Any, fenced_users: Any = (), ch: Any = None
    ) -> int:
        return min(_readable(fenced_users), default=0)

    def _stubbed(held: list[ChangedKey], fence: Fence) -> None:
        _Store(monkeypatch, held, erasures=[fence])
        monkeypatch.setattr(changes, "_history_start", _history_start)
        monkeypatch.setattr(past_time.store, "before_retained_history", _before)
        monkeypatch.setattr(past_time.store, "oldest_version", _oldest)
        monkeypatch.setattr(past_time.settings, "past_time_retained_from", retained_from)

    _stubbed([_key("carol", "k2")], Fence())
    unfenced = await changes.handle_memory_changes(_input())
    assert [g.reason for g in unfenced.coverage.gaps] == ["before_retained_history"]

    _stubbed([_key("carol", "k2")], Fence(users=frozenset({"carol"})))
    erased = await changes.handle_memory_changes(_input())
    versions.clear()
    _stubbed([], Fence())
    empty = await changes.handle_memory_changes(_input())
    assert erased == empty
    assert erased.coverage.complete and erased.coverage.gaps == []
    assert erased.coverage.kinds[0].retained_from is None


async def test_the_page_and_the_counts_of_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page of two of four changed keys: the counts are of the whole window, the
    coverage names `cut` with the keys of the asked kinds still to list, and the last
    page names no gap. Counts taken per page, or a `cut` that counted the page's own
    keys, fail this."""
    store = _Store(monkeypatch, _FOUR)
    first = await changes.handle_memory_changes(_input(limit=2))
    assert [c.memory_key for c in first.changes] == ["k1", "k2"]
    assert first.counts == {"added": 3, "revised": 0, "retired": 0, "deleted": 1, "restored": 0}
    assert first.truncated and first.next_cursor
    assert [(g.reason, g.count) for g in first.coverage.gaps] == [("cut", 2)]
    assert not first.coverage.complete
    second = await changes.handle_memory_changes(_input(limit=2, cursor=first.next_cursor))
    assert [c.memory_key for c in second.changes] == ["k3", "k4"]
    assert second.counts == first.counts
    assert (second.truncated, second.next_cursor) == (False, None)
    assert second.coverage.gaps == [] and second.coverage.complete
    # The counts ride in the cursor: the second page sends the page statement alone.
    assert [name for name, _ in store.queries] == ["page", "counts", "page"]


async def test_a_star_on_an_axis_names_every_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """`*` on an axis reads every value of it, as an absent one does, and a name keeps
    the read to that value: a `*` bound as a value would match no row."""
    store = _Store(monkeypatch, [])
    await changes.handle_memory_changes(_input(agent="*", user_id="*", session_id="s-1"))
    for _, query in store.queries:
        assert (query.agent, query.user_id, query.session_id) == (None, None, "s-1")


async def test_kinds_narrow_the_page_and_never_the_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`kinds` keeps the page to those kinds; the counts and the `cut` count are of the
    window and of the asked kinds."""
    _Store(monkeypatch, _FOUR)
    out = await changes.handle_memory_changes(_input(kinds=["added"], limit=1))
    assert [c.memory_key for c in out.changes] == ["k1"]
    assert out.counts["deleted"] == 1 and out.counts["added"] == 3
    assert [(g.reason, g.count) for g in out.coverage.gaps] == [("cut", 2)]


async def test_a_later_page_resolves_as_the_first_page_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no `until` the first page reads at its own now, which is settled. A later
    page reads that instant and answers the same `until`, `record_defaulted` and
    settled coverage: a page that took the cursor's time for an `until` the request
    named would call it unsettled and add a `pending` gap. An `until` sent inside the
    settle window is `pending` on every page."""
    store = _Store(monkeypatch, _FOUR)
    asked = {"until": None, "since": datetime.now(UTC) - timedelta(days=1), "limit": 3}
    first = await changes.handle_memory_changes(_input(**asked))
    later = await changes.handle_memory_changes(_input(**asked, cursor=first.next_cursor))
    assert later.until == first.until
    assert first.coverage.record_defaulted and later.coverage.record_defaulted
    assert later.coverage.precision.settled and later.coverage.gaps == []
    assert {q.until_ns for _, q in store.queries} == {store.queries[0][1].until_ns}
    # Every page reads the erasure ledger from the start of the first page.
    assert len(set(store.ledger_since)) == 1

    near = {"until": datetime.now(UTC) - timedelta(seconds=1), "limit": 3}
    near["since"] = near["until"] - timedelta(days=1)
    first = await changes.handle_memory_changes(_input(**near))
    later = await changes.handle_memory_changes(_input(**near, cursor=first.next_cursor))
    for page in (first, later):
        assert "pending" in [g.reason for g in page.coverage.gaps]
        assert not page.coverage.precision.settled and not page.coverage.record_defaulted


@pytest.mark.parametrize(
    "other",
    [
        {"since": SINCE - timedelta(seconds=1)},
        {"until": UNTIL + timedelta(seconds=1)},
        {"until": None},
        {"namespace": "other"},
        {"agent": "a"},
        {"user_id": "bob"},
        {"session_id": "s"},
        {"kinds": ["added"]},
    ],
)
async def test_cursor_needs_its_bounds_and_filters(
    monkeypatch: pytest.MonkeyPatch, other: dict[str, Any]
) -> None:
    """A cursor is refused under another bound, axis, kind filter or namespace:
    accepted, it would carry one read's counts and position into another's. `limit`
    may change."""
    _Store(monkeypatch, _FOUR)
    first = await changes.handle_memory_changes(_input(limit=1))
    again = await changes.handle_memory_changes(_input(limit=2, cursor=first.next_cursor))
    assert [c.memory_key for c in again.changes] == ["k2", "k3"]
    with pytest.raises(ValidationError, match="cursor is not one this op issued"):
        await changes.handle_memory_changes(_input(limit=1, cursor=first.next_cursor, **other))
    with pytest.raises(ValidationError, match="cursor is not one this op issued"):
        await changes.handle_memory_changes(_input(cursor="bm90IGEgY3Vyc29y"))


async def test_a_cursor_names_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The position is sealed: a cursor read without the deployment's secret names no
    key and no count."""
    import base64
    import re

    from server.core.secrets_at_rest import open_sealed

    _Store(monkeypatch, _FOUR)
    first = await changes.handle_memory_changes(_input(limit=1))
    assert first.next_cursor is not None
    mac, at, sealed = base64.urlsafe_b64decode(first.next_cursor.encode()).decode().split("|", 2)
    # What reads without the secret is a hex MAC and a timestamp. The position, its key and
    # counts, opens only with the secret; its ciphertext is random text, in which a
    # search for a short name such as "k1" matches by chance.
    assert re.fullmatch(r"[0-9a-f]+", mac)
    datetime.fromisoformat(at)
    position = open_sealed(changes._POSITION, sealed)
    assert position is not None and "k1" in position and "added" in position
    assert position not in sealed


async def test_bounds_are_checked_before_anything_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bound in the future is 422 KNOWN_AS_OF_IN_FUTURE naming the field, and an
    `until` at or before `since` is 422 VALIDATION_FAILED; neither reads the store."""
    store = _Store(monkeypatch, _FOUR, failing="admit")
    ahead = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(KnownAsOfInFutureError, match="^since is a record time in the future"):
        await changes.handle_memory_changes(_input(since=ahead, until=None))
    with pytest.raises(KnownAsOfInFutureError, match="^until is a record time in the future"):
        await changes.handle_memory_changes(_input(until=ahead))
    for until in (SINCE, SINCE - timedelta(seconds=1)):
        with pytest.raises(ValidationError, match="until is at or before since") as refused:
            await changes.handle_memory_changes(_input(until=until))
        assert (refused.value.status_code, refused.value.code) == (422, "VALIDATION_FAILED")
    assert store.queries == []


async def test_an_erased_user_is_in_no_page_and_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ledger read after the statements names a user: the statements run again
    without that user's keys, so neither the page nor the counts hold one, and the
    answer says nothing of an erasure. An answer that only dropped the user's entries
    from the page would still count them. A continuation counts again under the
    fence: the first page's counts may hold the user's keys."""
    store = _Store(monkeypatch, _FOUR)
    before = await changes.handle_memory_changes(_input(limit=3))
    assert before.counts["added"] == 3 and before.next_cursor

    carol = Fence(users=frozenset({"carol"}))
    store.erasures, store.ledger_since, store.queries = [carol], [], []
    out = await changes.handle_memory_changes(_input())
    assert [c.memory_key for c in out.changes] == ["k1", "k4"]
    assert out.counts == {"added": 2, "revised": 0, "retired": 0, "deleted": 0, "restored": 0}
    assert out.coverage.complete
    # Read once without the fence, then again under the fence the ledger held.
    assert [q.fenced_users for _, q in store.queries] == [(), (), ("carol",), ("carol",)]
    assert len(store.ledger_since) == 2

    store.queries = []
    later = await changes.handle_memory_changes(_input(limit=3, cursor=before.next_cursor))
    assert [c.memory_key for c in later.changes] == ["k4"]
    assert later.counts == out.counts
    assert ("counts", ("carol",)) in [(name, q.fenced_users) for name, q in store.queries]

    # The answer is the one a namespace that never held the user's keys gives.
    _Store(monkeypatch, [k for k in _FOUR if k.key[1] != "carol"])
    assert out == await changes.handle_memory_changes(_input())


async def test_an_erasure_of_the_namespace_answers_as_an_empty_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace or list erasure that may cover the namespace: no entry, zero counts
    and the coverage of a namespace that holds no history, on a first page and on a
    continuation. The answer of a namespace that never held a key is the same."""
    store = _Store(monkeypatch, _FOUR)
    before = await changes.handle_memory_changes(_input(limit=1))
    store.erasures = [Fence(whole=True)]
    erased = await changes.handle_memory_changes(_input())
    continued = await changes.handle_memory_changes(_input(limit=1, cursor=before.next_cursor))
    empty_store = _Store(monkeypatch, [])
    empty = await changes.handle_memory_changes(_input())
    assert erased == empty
    assert continued.model_dump(exclude={"coverage"}) == empty.model_dump(exclude={"coverage"})
    assert continued.coverage.gaps == [] and set(erased.counts.values()) == {0}
    assert empty_store.queries


async def test_a_speaker_erasure_leaves_out_the_extractors_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speaker erasure whose decision reach covers the namespace: the statements run
    again without the extractor's keys (its agent, no user, no session), which hold the
    decisions it purges, so neither the page nor the counts hold one; every other key,
    the extractor's under a user among them, is listed. A continuation counts again
    under the fence. Fails when the fence's extractor is not carried into the
    statements: the read then ends under that fence with the decisions still listed."""
    from dataclasses import replace

    decision = replace(_key("-", "d1"), key=(EXTRACTOR_AGENT, "-", "-", "d1"))
    of_a_user = replace(_key("bob", "d2"), key=(EXTRACTOR_AGENT, "bob", "-", "d2"))
    store = _Store(monkeypatch, [*_FOUR, decision, of_a_user])
    before = await changes.handle_memory_changes(_input(limit=2))
    assert before.counts["added"] == 5 and before.next_cursor

    store.erasures, store.ledger_since, store.queries = [Fence(extractor=True)], [], []
    out = await changes.handle_memory_changes(_input())
    assert [c.memory_key for c in out.changes] == ["k1", "k2", "k3", "k4", "d2"]
    assert out.counts["added"] == 4
    assert [q.fenced_extractor for _, q in store.queries] == [False, False, True, True]

    later = await changes.handle_memory_changes(_input(limit=2, cursor=before.next_cursor))
    assert [c.memory_key for c in later.changes] == ["k3", "k4"]
    assert later.counts == out.counts


async def test_a_key_a_read_by_key_would_not_serve_has_no_entry_and_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key with no head (or one the caller may not read), one an erasure stamped
    deleted in place and a `high` key past its own expiry have no entry, no trace and no
    count, and the exposure ledger names none of them; a writer's own delete is listed.
    A count of such a key would tell the caller that a key it cannot read changed. A
    page of one entry then holds the next key a read by key serves, not an empty page.
    Fails when the counts are of the history alone, or the page is served by it."""
    from server.memory.app import query

    store = _Store(monkeypatch, _FOUR)
    store.heads = {
        "k1": None,
        "k2": Head(_VERSION, SINCE, None, SINCE, "active"),
        "k3": Head(_VERSION, SINCE, None, SINCE, "active"),
        "k4": Head(_VERSION, None, SINCE, SINCE, "active"),
    }
    store.bounds = {
        "k2": KeyBounds(_VERSION, _VERSION, None, None, False, SINCE, "", "active"),
        "k4": KeyBounds(_VERSION, None, None, None, True, SINCE, "", "active"),
    }
    exposed: list[list[str]] = []
    monkeypatch.setattr(query, "_record_read_exposure", lambda _op, _in, keys: exposed.append(keys))
    out = await changes.handle_memory_changes(_input())
    assert [c.memory_key for c in out.changes] == ["k2"]
    assert out.counts == {"added": 0, "revised": 0, "retired": 0, "deleted": 1, "restored": 0}
    assert store.head_reads == [[_FOUR[1].key]] and exposed == [["k2"]]

    first = await changes.handle_memory_changes(_input(limit=1))
    assert ([c.memory_key for c in first.changes], first.truncated) == (["k2"], False)


async def test_a_key_whose_head_a_read_by_key_judges_otherwise_has_no_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page's keys are judged again by the heads a read by key reads, the Postgres
    authority's under it: a key whose head there has gone while ClickHouse still holds
    it has no entry and no trace, though the statements counted it, and the cursor
    continues after it, so a page of one may be empty and truncated. Fails when the
    page is served on ClickHouse's heads alone."""
    store = _Store(monkeypatch, _FOUR)
    store.heads = {"k1": None}
    store.mirror = {"k1": _NEWEST}
    out = await changes.handle_memory_changes(_input())
    assert [c.memory_key for c in out.changes] == ["k2", "k3", "k4"]
    assert (out.counts["added"], out.counts["deleted"]) == (3, 1)

    first = await changes.handle_memory_changes(_input(limit=1))
    assert (first.changes, first.truncated) == ([], True)
    second = await changes.handle_memory_changes(_input(limit=1, cursor=first.next_cursor))
    assert [c.memory_key for c in second.changes] == ["k2"]


async def test_a_cursor_reads_back_only_for_its_audience(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page read for an audience binds its cursor to it: the counts the cursor carries
    were read for that audience. Sent for another audience, or for none, the cursor is
    refused as not issued; for the same one it continues. A read for the caller alone
    binds none, so its cursor is the one a build that reads no audience issues."""
    from server.auth import reach

    _Store(monkeypatch, _FOUR)
    group = reach.Reach(org="o", audience=reach.Audience("group", "g", "group:g"))
    with reach.bound(group):
        first = await changes.handle_memory_changes(_input(limit=1))
        again = await changes.handle_memory_changes(_input(limit=1, cursor=first.next_cursor))
    assert [c.memory_key for c in again.changes] == ["k2"]
    with reach.bound(reach.Reach(org="o", audience=reach.Audience("everyone", sent="everyone"))):
        with pytest.raises(ValidationError, match="cursor is not one this op issued"):
            await changes.handle_memory_changes(_input(limit=1, cursor=first.next_cursor))
    with pytest.raises(ValidationError, match="cursor is not one this op issued"):
        await changes.handle_memory_changes(_input(limit=1, cursor=first.next_cursor))
    assert len(changes._cursor_scope(_input())) == 7
    with reach.bound(group):
        assert changes._cursor_scope(_input())[7:] == ["audience:group:g"]


async def test_a_read_whose_every_reading_meets_a_new_erasure_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Users are erased one after another: every read of the ledger holds a user the
    statements did not run without. The statements run a bounded number of times and
    the request is then refused with a 503 the caller retries."""
    from server.memory.app.past_time import _PAGE_READINGS_MAX

    store = _Store(
        monkeypatch,
        _FOUR,
        erasures=[Fence(users=frozenset({f"u{n}"})) for n in range(_PAGE_READINGS_MAX + 2)],
    )
    with pytest.raises(BackendUnavailableError) as refused:
        await changes.handle_memory_changes(_input())
    assert (refused.value.status_code, refused.value.code) == (503, "BACKEND_UNAVAILABLE")
    assert len(store.ledger_since) == _PAGE_READINGS_MAX


def test_an_entry_and_the_answer_carry_no_value() -> None:
    """The op returns no memory text: no field of an entry or of the answer holds a value,
    a preview, a hash, a tag or an entity. Its one content is the free text each after
    version's writer sent as `source_trace`, so the op is a content read: it takes the
    audience and echoes it."""
    from server.memory.api.models_temporal import MemoryChangesOutput
    from server.operations.content import content_fields

    content = {
        "value",
        "value_text",
        "value_json",
        "preview",
        "content_sha256",
        "tags",
        "entities",
        "sensitivity",
        "memory_type",
        "confidence",
    }
    assert not content & set(MemoryChange.model_fields)
    assert set(MemoryChangesOutput.model_fields) == {
        "since",
        "until",
        "changes",
        "counts",
        "truncated",
        "next_cursor",
        "coverage",
        "audience",
    }
    assert MemoryChangesOutput.model_fields["coverage"].is_required()
    assert content_fields(MemoryChangesOutput) == ["changes[].source_trace"]


async def test_an_entry_dates_a_judged_retirement_by_its_own_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`changed_at` is the time a judged retirement names, else when the after version
    was recorded, so it is never before `since`; the versions also ride as decimal
    strings. An `invalid_at` a later write carried forward would date that write's
    change before the window."""
    from dataclasses import replace

    retired_at = datetime(2030, 5, 1, 13, 0)
    held = [
        replace(_key("bob", "k1", "retired"), retired_at=retired_at, version_before=_VERSION - 5),
        _key("bob", "k2"),
    ]
    # A delete of a key retired before the window: the delete carries the key's
    # `invalid_at`, older than its own stamp and than `since`.
    carried = replace(_key("bob", "k3", "deleted"), retired_at=SINCE - timedelta(days=2))
    _Store(monkeypatch, [*held, carried])
    out = await changes.handle_memory_changes(_input())
    retired, added, deleted = out.changes
    assert retired.changed_at == retired_at.replace(tzinfo=UTC)
    assert added.changed_at == added.recorded_after
    assert deleted.changed_at == deleted.recorded_after > SINCE
    assert retired.version_before_text == str(_VERSION - 5)
    assert (added.version_before, added.version_before_text, added.recorded_before) == (
        None,
        None,
        None,
    )
    assert added.version_after_text == str(_VERSION)


async def test_the_lean_result_keeps_the_counts_the_versions_and_the_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over MCP the trimmed result keeps `coverage` whole, `counts` with its zeros and
    both versions of an entry, and its text starts with the coverage sentence."""
    from dataclasses import replace

    from server.memory.api.models_temporal import MemoryChangesOutput
    from server.transport.lean_results import keep_coverage, lean, tool_text

    _Store(monkeypatch, [replace(_key("bob", "k1", "revised"), version_before=_VERSION - 5)])
    out = await changes.handle_memory_changes(_input())
    full = out.model_dump(mode="json")
    leaned = keep_coverage(MemoryChangesOutput, full, lean(full, top=True))
    assert leaned["coverage"] == full["coverage"]
    assert leaned["counts"] == full["counts"] and leaned["counts"]["added"] == 0
    entry = leaned["changes"][0]
    assert (entry["version_before"], entry["version_after"]) == (_VERSION - 5, _VERSION)
    assert tool_text(MemoryChangesOutput, leaned).startswith(out.coverage.summary)


def test_the_statement_binds_every_value() -> None:
    """The change statement carries no value of the request in its text: the scope, the
    axes, the bounds, the kinds, the cursor, the fenced users and the window are bound."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.past_time import _changes

    query = ChangeQuery(
        org="org'x",
        namespace="ns'x",
        agent="agent'x",
        user_id="user'x",
        session_id="session'x",
        since_ns=11,
        until_ns=_VERSION,
        retention_days=37,
        now_s=1_900_000_123,
        fenced_users=("fenced'x",),
    )
    sql, params = _changes(
        query,
        scope=WHOLE_NAMESPACE,
        label=LabelScope(targets=("ns'x",)),
        after=("a'x", "u'x", "s'x", "k'x"),
        up_to=("a'y", "u'y", "s'y", "k'y"),
    )
    assert "'x" not in sql and "'y" not in sql
    assert str(_VERSION) not in sql and "1900000123" not in sql and "37" not in sql
    bound = [v for p in params.values() for v in (p if isinstance(p, list) else [p])]
    for value in ("org'x", "ns'x", "agent'x", "user'x", "session'x", "k'x", "fenced'x", 37, 11):
        assert value in bound, value
    assert "k'y" in bound
    assert "FROM loom.memory_versions FINAL" in sql
    # The aggregate and the keys the fence drops from each of the four reads read the
    # namespace by its names alone; the aggregate judges by their label columns the
    # version each bound resolves to, the deletes, the versions in the window and the
    # newest version and delete the head check reads, and the heads leg and the narrow
    # pass of each test each row under the whole condition.
    assert sql.count("namespace IN {lk_n:Array(String)}") == 5
    assert sql.count("(namespace = {ls_t0:String})") == 9
    assert "HAVING gate_ok AND versions_in_window > 0 AND after.4" in sql
    assert sql.count("has(tags, 'consolidated')") == 4


def test_the_statement_leaves_out_the_extractors_keys_under_a_speaker_fence() -> None:
    """Under a speaker erasure's fence the aggregate and its narrow pass both leave out
    the keys of the extractor's agent with no user and no session, by a bound value;
    with no such fence neither names the agent. Fails when one of them reads those keys:
    the page or the counts then hold a decision the erasure purges."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.past_time import _changes

    asked: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": None,
        "user_id": None,
        "session_id": None,
        "since_ns": 11,
        "until_ns": _VERSION,
        "now_s": 1_900_000_123,
    }
    label = LabelScope(targets=("n",))
    left_out = "NOT (agent = {fenced_agent:String} AND user_id = '-' AND session_id = '-')"
    plain, params = _changes(ChangeQuery(**asked), scope=WHOLE_NAMESPACE, label=label, after=None)
    assert left_out not in plain and "fenced_agent" not in params
    fenced, params = _changes(
        ChangeQuery(**asked, fenced_extractor=True),
        scope=WHOLE_NAMESPACE,
        label=label,
        after=None,
    )
    # The range of the aggregate and of the heads, and the narrow pass of each.
    assert fenced.count(left_out) == 4 and EXTRACTOR_AGENT not in fenced
    assert params["fenced_agent"] == EXTRACTOR_AGENT


def test_under_a_retention_window_the_aggregate_reads_every_life_of_a_key() -> None:
    """The aggregate reads past the lives begun by `until`, and the narrow pass keeps
    that bound. With a retention window in force the deadline is that of each name's
    head, tested on the name's row after the join and not in the heads leg, so the name
    of the head a read by key serves decides for the key, and the key's `HAVING` tests
    the life of the version that counts at `until`. Fails when the head is read from the
    lives begun by `until`: a key written again later is then judged by a life that is
    not its head's; or when a head term is tested in the heads leg, which then drops a
    due head and passes the key to another name's."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.past_time import _changes

    bound = "created_at <= toDateTime({k_settle:UInt32}, 'UTC')"
    asked: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": None,
        "user_id": None,
        "session_id": None,
        "since_ns": 11,
        "until_ns": _VERSION,
        "now_s": 1_900_000_123,
    }
    label = LabelScope(targets=("n",))
    plain, _ = _changes(ChangeQuery(**asked), scope=WHOLE_NAMESPACE, label=label, after=None)
    expiry = "AND (head_expires_at IS NULL OR head_expires_at > "
    assert "after_born" not in plain and "head_created_at +" not in plain
    assert expiry not in plain
    kept, _ = _changes(
        ChangeQuery(**asked, retention_days=30),
        scope=WHOLE_NAMESPACE,
        label=label,
        after=None,
    )
    for sql in (plain, kept):
        aggregate, narrow_pass, heads_pass = sql.split(" IN (\n")
        assert bound not in aggregate and bound in narrow_pass and bound in heads_pass
    judged, rest = kept.split(" AS ok\n")
    judged = judged.rsplit("SELECT *,", 1)[1]
    heads_leg = rest.split(") AS named\n")[1].split(") AS heads USING")[0]
    _, having = rest.split("HAVING ")
    assert "AND picked.3 + toIntervalDay({n:UInt32}) > " in having
    # Neither head term, the first write's nor the expiry's, is tested in the heads leg.
    assert "toIntervalDay" not in heads_leg
    assert "{now_s:UInt32}" not in heads_leg
    assert "AND head_created_at + toIntervalDay({n:UInt32}) > " in judged
    assert expiry in judged


async def test_the_history_start_statements_leave_out_what_the_fence_drops() -> None:
    """Both statements that say where the retained history starts leave out the versions
    of a fenced user and the keys that hold a version a consolidation wrote, and bind
    the users. Fails when one of them drops the predicate: a namespace that holds only
    such versions then answers with a history start, beside a list that names none."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store
    from tests.unit.ch_fake import RecordingCH

    ch = RecordingCH().on("min(version)", [{"v": 7}]).on("SELECT 1 AS held", [])
    read = {"label": LabelScope(targets=("ns",)), "scope": WHOLE_NAMESPACE}
    for fenced in (["alice"], []):
        ch.calls.clear()
        oldest = await store.oldest_version("o", "ns", **read, fenced_users=fenced, ch=ch)
        before = await store.before_retained_history(
            "o", "ns", 5, **read, fenced_users=fenced, ch=ch
        )
        assert (oldest, before) == (7, False)
        # The oldest stamp, a version by the bound, and any version at all.
        assert len(ch.calls) == 3
        for sent in ch.calls:
            folded = (
                "NOT has(arrayMap(u -> lowerUTF8(u), {fenced:Array(String)}), lowerUTF8(user_id))"
            )
            assert (folded in sent.sql) is bool(fenced)
            assert ("has(tags, 'consolidated')" in sent.sql) is bool(fenced)
            assert sent.params.get("fenced") == (fenced or None)
            # The versions under the label condition; the fence's keys by the names alone.
            assert (sent.params["org"], sent.params["ls_t0"]) == ("o", "ns")
            assert sent.params.get("lk_n") == (["ns"] if fenced else None)


def _page_rows(names: list[str], kind: str = "added") -> list[dict[str, Any]]:
    """The rows of the statement that names a page's keys."""
    return [
        {
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": name,
            "before": (0, "", False),
            "rows_before": 0,
            "after": (_VERSION, "active", False),
            "versions_in_window": 1,
            "took_effect": 0,
            "kind": kind,
        }
        for name in names
    ]


def _detail_rows(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "agent": agent,
            "user_id": user,
            "session_id": session,
            "memory_key": name,
            "version": version,
            "sha256": "abc",
            "invalid_at": None,
            "actor": "svc",
            "source_class": "asserted",
            "source_trace": "",
        }
        for agent, user, session, name, version in params["ids"]
    ]


async def test_a_page_reads_up_to_the_key_that_ends_it() -> None:
    """The statement that names a page's keys reads no further than the key that ends
    the next keys the window touches, as many as the page asks and never fewer than
    the floor. Where those did not fill the page, the next one reads on from that key,
    further each time, and the last one has no end. Fails when a page statement has no
    upper key while more keys follow: its aggregate then reads every changed key after
    the position to keep one page of them."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store
    from tests.unit.ch_fake import RecordingCH

    query = ChangeQuery(
        org="o",
        namespace="ns",
        agent=None,
        user_id=None,
        session_id=None,
        since_ns=11,
        until_ns=99,
        now_s=1_900_000_123,
    )
    end = {"agent": "a", "user_id": "-", "session_id": "-"}
    ch = (
        RecordingCH()
        # The key that ends each span: two spans end at a key, the third has no end.
        .on("LIMIT 1 OFFSET", [{**end, "memory_key": "k4"}], times=1)
        .on("LIMIT 1 OFFSET", [{**end, "memory_key": "k8"}], times=1)
        .on("LIMIT 1 OFFSET", [])
        # Two of the first span's keys changed, none of the second's, two after it.
        .on("AS kind", _page_rows(["k1", "k3"]), times=1)
        .on("AS kind", [], times=1)
        .on("AS kind", _page_rows(["k9", "k10"]))
        .on("content_sha256", _detail_rows)
    )
    got = await store.changed_keys(
        query, scope=WHOLE_NAMESPACE, kinds=[], after=("a", "-", "-", "k0"), limit=2, ch=ch
    )
    # The statements ask for the page's two keys and the one after them. The third
    # asked for the one key still lacked and the stub answers two: the page is cut at
    # its two keys, and says another follows.
    assert got is not None
    assert ([k.key[3] for k in got.keys], got.more) == (["k1", "k3"], True)
    # The details are read for the page's keys alone, not for the keys after them.
    assert {i[3] for i in ch.statements("content_sha256")[0].params["ids"]} == {"k1", "k3"}
    spans = ch.statements("LIMIT 1 OFFSET")
    floor = store._SPAN_FLOOR
    assert [s.params["skip"] for s in spans] == [
        floor - 1,
        floor * store._SPAN_GROWTH - 1,
        floor * store._SPAN_GROWTH**2 - 1,
    ]
    assert [s.params["c_key"] for s in spans] == ["k0", "k4", "k8"]
    pages = ch.statements("AS kind")
    assert [(s.params["c_key"], s.params.get("e_key")) for s in pages] == [
        ("k0", "k4"),
        ("k4", "k8"),
        ("k8", None),
    ]
    assert [s.params["page"] for s in pages] == [3, 1, 1]
    for sent in pages[:2]:
        # The range of the aggregate and of the heads, and the narrow pass of each.
        assert sent.sql.count("memory_key <= {e_key:String}") == 4
    assert "e_key" not in pages[2].sql

    # A page the first span fills sends one statement of each.
    full = (
        RecordingCH()
        .on("LIMIT 1 OFFSET", [{**end, "memory_key": "k4"}])
        .on("AS kind", _page_rows(["k1", "k2", "k3"]))
        .on("content_sha256", _detail_rows)
    )
    got = await store.changed_keys(
        query, scope=WHOLE_NAMESPACE, kinds=["added"], after=None, limit=2, ch=full
    )
    assert got is not None
    assert ([k.key[3] for k in got.keys], got.more) == (["k1", "k2"], True)
    assert full.statements("AS kind")[0].params["page"] == 3
    assert len(full.statements("LIMIT 1 OFFSET")) == len(full.statements("AS kind")) == 1
    assert full.statements("AS kind")[0].params["kinds"] == ["added"]


def _after_the_kinds_are_named(sql: str) -> list[str]:
    """The words of a page statement after the subquery its outer select reads from."""
    start = sql.index("(", sql.index("AS kind"))
    depth = 0
    for at in range(start, len(sql)):
        depth += {"(": 1, ")": -1}.get(sql[at], 0)
        if depth == 0:
            return sql[at + 1 :].split()
    raise AssertionError("the subquery of the page statement does not close")


@pytest.mark.parametrize(
    ("kinds", "opens"),
    [
        (["added", "deleted"], ["WHERE", "kind", "IN", "{kinds:Array(String)}", "ORDER", "BY"]),
        ([], ["ORDER", "BY"]),
    ],
    ids=["some-kinds", "every-kind"],
)
async def test_a_page_of_some_kinds_filters_in_a_clause_of_its_own(
    kinds: list[str], opens: list[str]
) -> None:
    """A page asked for some kinds filters on the kind in a WHERE of the outer select,
    which names the kind: the subquery that select reads from ends the statement
    `store._changes` builds, so the filter has no clause to join. Fails when the filter
    is appended as one more condition: it then follows the subquery's closing
    parenthesis, and ClickHouse refuses the statement as a syntax error."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store
    from tests.unit.ch_fake import RecordingCH

    query = ChangeQuery(
        org="o",
        namespace="ns",
        agent=None,
        user_id=None,
        session_id=None,
        since_ns=11,
        until_ns=99,
        now_s=1_900_000_123,
    )
    ch = (
        RecordingCH()
        .on("LIMIT 1 OFFSET", [])
        .on("AS kind", _page_rows(["k1"]))
        .on("content_sha256", _detail_rows)
    )
    got = await store.changed_keys(
        query, scope=WHOLE_NAMESPACE, kinds=kinds, after=None, limit=2, ch=ch
    )
    assert got is not None
    (sent,) = ch.statements("AS kind")
    assert _after_the_kinds_are_named(sent.sql)[: len(opens)] == opens


async def test_the_page_and_the_counts_cap_the_touched_keys_they_look_up() -> None:
    """The heads leg of a page reads the keys after the cursor and up to the span's end,
    as the history does, and the page and the counts statements look their sets of
    touched keys up in the index only up to the cap (`sql.INDEX_SET_CAP`). Fails when
    the heads are read by the set alone, which reads the whole namespace's heads for a
    page past the cap, or when a statement has no cap: for 100,000 touched keys the
    counts then take seconds (`store._changes`)."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store
    from server.memory.store.sql import INDEX_SET_CAP
    from tests.unit.ch_fake import RecordingCH

    query = ChangeQuery(
        org="o",
        namespace="ns",
        agent=None,
        user_id=None,
        session_id=None,
        since_ns=11,
        until_ns=99,
        now_s=1_900_000_123,
    )
    end = {"agent": "a", "user_id": "-", "session_id": "-", "memory_key": "k4"}
    ch = (
        RecordingCH()
        .on("LIMIT 1 OFFSET", [end])
        .on("GROUP BY kind", [{"kind": "added", "n": 1}])
        .on("AS kind", _page_rows(["k1"]))
        .on("content_sha256", _detail_rows)
    )
    await store.changed_keys(
        query, scope=WHOLE_NAMESPACE, kinds=[], after=("a", "-", "-", "k0"), limit=1, ch=ch
    )
    assert await store.change_counts(query, scope=WHOLE_NAMESPACE, ch=ch) == {"added": 1}
    page, counts = ch.statements("AS kind")[0], ch.statements("GROUP BY kind")[0]
    heads = page.sql.split("FROM loom.memory FINAL", 1)[1]
    assert "memory_key > {c_key:String}" in heads and "memory_key <= {e_key:String}" in heads
    for sent in (page, counts):
        assert sent.sql.rstrip().endswith(INDEX_SET_CAP)


def _stored(
    name: str, at: datetime, text: str, *, table: str = "memory_versions", user: str = "-"
) -> str:
    """One active version of key `name` that holds `text`, stamped at `at`, in a life
    begun before the window, written to `table` for `user`."""
    born = SINCE - timedelta(days=1)
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, value, content_sha256, version, created_at, actor) VALUES"
        f" ('o', 'ns', 'a', '{user}', '-', '{name}', 'semantic', '{text}',"
        f" '{hashlib.sha256(text.encode()).hexdigest()}', {record_bound_ns(at)},"
        f" '{born:%Y-%m-%d %H:%M:%S}', 'svc')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_key_stored_again_as_it_was_is_revised_with_its_text_unchanged() -> None:
    """A key stored again with the text and status it had has a newer version, so the
    statement lists it as `revised`, and its two versions hold one content hash, so
    `text_changed` is false: the entry a client marks `text unchanged`. A key stored
    with another text is `revised` with the flag set. Each key's head is its newer
    version. Run on clickhouse-local against the production tables. Fails when a key
    stored again is not listed, is of another kind, or reads as a change of its text."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store

    earlier, inside = SINCE - timedelta(hours=1), SINCE + timedelta(hours=1)
    ch = LocalCH(
        ddl("memory_versions"),
        ddl("memory"),
        _stored("rewritten", earlier, "old text"),
        _stored("rewritten", inside, "new text"),
        _stored("stored-again", earlier, "same text"),
        _stored("stored-again", inside, "same text"),
        _stored("rewritten", inside, "new text", table="memory"),
        _stored("stored-again", inside, "same text", table="memory"),
    )
    query = ChangeQuery(
        org="o",
        namespace="ns",
        agent=None,
        user_id=None,
        session_id=None,
        since_ns=record_bound_ns(SINCE),
        until_ns=record_bound_ns(UNTIL),
        now_s=int(UNTIL.timestamp()),
    )
    got = await store.changed_keys(
        query, scope=WHOLE_NAMESPACE, kinds=[], after=None, limit=10, ch=ch
    )
    assert got is not None
    assert [(k.key[3], k.kind, k.text_changed) for k in got.keys] == [
        ("rewritten", "revised", True),
        ("stored-again", "revised", False),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    "user", ["Émile", f"{NEWER_CAPITAL}mile"], ids=["past ascii", "newer unicode"]
)
async def test_the_fence_folds_a_user_id_as_its_names_are_folded(user: str) -> None:
    """The fence names a user lowercased as Python folds the ledger's id
    (`past_time._fence_of`), and `fenced_and` folds those names and the stored id alike
    with `lowerUTF8`: under the fence of the user, where the history starts leaves out the
    oldest version, stored for that user, and starts at the next one. The user is `Émile`,
    whose capital is past ASCII, or one whose id starts with U+A7DC, a capital ClickHouse
    lowers and a Python whose Unicode data lacks it keeps; that case first checks that the
    two folds still differ on it. Run on clickhouse-local. Fails when the stored id is
    folded with `lower`, which folds ASCII letters alone, so `Émile` stays unlike `émile`,
    or when only the stored id is folded, so U+A7DC turns into U+019B there and stays
    U+A7DC in the name: the version still starts the history."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store

    if user.startswith(NEWER_CAPITAL):
        assert_folds_apart()

    erased, kept = SINCE - timedelta(hours=2), SINCE - timedelta(hours=1)
    ch = LocalCH(
        ddl("memory_versions"),
        _stored("k1", erased, "a text", user=user),
        _stored("k2", kept, "another text"),
    )
    read = {"label": LabelScope(targets=("ns",)), "scope": WHOLE_NAMESPACE, "ch": ch}
    assert await store.oldest_version("o", "ns", **read) == record_bound_ns(erased)
    fenced = [user.lower()]
    assert await store.oldest_version("o", "ns", **read, fenced_users=fenced) == record_bound_ns(
        kept
    )


def _real_page(monkeypatch: pytest.MonkeyPatch, ch: Any, counted: int) -> _Store:
    """The handler over the store's own page statements, sent to `ch`; the barrier, the
    history start, the counts (`counted` added keys) and the ledger are stubbed."""
    read = changes.store.changed_keys
    stubbed = _Store(monkeypatch, [])

    async def _page(query: ChangeQuery, **asked: Any) -> Any:
        return await read(query, **asked, ch=ch)

    async def _counts(*_a: Any, **_k: Any) -> dict[str, int]:
        return {"added": counted}

    monkeypatch.setattr(changes.store, "changed_keys", _page)
    monkeypatch.setattr(changes.store, "change_counts", _counts)
    return stubbed


def _details_without(gone: str) -> Any:
    """The detail read of a history that lost the versions of `gone` after the statement
    that names the keys read them."""
    return lambda sql, params: [r for r in _detail_rows(sql, params) if r["memory_key"] != gone]


async def test_a_version_gone_before_its_details_never_ends_the_list_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statement that names the keys finds one more than the page holds, and the
    versions of one of them are gone when the details are read. The page is read
    again, so it is cut where the statement cut it: it says `truncated`, carries a
    cursor and a `cut` gap, and the next page lists the key that follows. Fails when
    the page is the keys the detail read kept: a full page that lost one key then
    carries no cursor, and no page lists the keys after it."""
    from tests.unit.ch_fake import RecordingCH

    ch = (
        RecordingCH()
        .on("LIMIT 1 OFFSET", [])
        .on("AS kind", _page_rows(["k1", "k2", "k3"]), times=1)
        .on("content_sha256", _details_without("k2"), times=1)
        .on("AS kind", _page_rows(["k1", "k3", "k4"]), times=1)
        .on("AS kind", _page_rows(["k4"]))
        .on("content_sha256", _detail_rows)
    )
    stubbed = _real_page(monkeypatch, ch, counted=3)
    first = await changes.handle_memory_changes(_input(limit=2))
    assert [c.memory_key for c in first.changes] == ["k1", "k3"]
    assert first.truncated and first.next_cursor
    assert [(g.reason, g.count) for g in first.coverage.gaps] == [("cut", 1)]
    # The first reading is dropped whole, and the ledger is read after each.
    assert len(ch.statements("AS kind")) == 2 and len(stubbed.ledger_since) == 2
    last = await changes.handle_memory_changes(_input(limit=2, cursor=first.next_cursor))
    assert [c.memory_key for c in last.changes] == ["k4"]
    assert (last.truncated, last.next_cursor, last.coverage.gaps) == (False, None, [])
    assert ch.statements("AS kind")[-1].params["c_key"] == "k3"


async def test_a_read_whose_every_reading_loses_a_version_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Versions leave during every reading of the page: the statements run a bounded
    number of times and the request is refused with a 503, never answered with the
    keys that were left."""
    from server.memory.app.past_time import _PAGE_READINGS_MAX
    from tests.unit.ch_fake import RecordingCH

    ch = (
        RecordingCH()
        .on("LIMIT 1 OFFSET", [])
        .on("AS kind", _page_rows(["k1", "k2", "k3"]))
        .on("content_sha256", _details_without("k2"))
    )
    _real_page(monkeypatch, ch, counted=3)
    with pytest.raises(BackendUnavailableError) as refused:
        await changes.handle_memory_changes(_input(limit=2))
    assert (refused.value.status_code, refused.value.code) == (503, "BACKEND_UNAVAILABLE")
    # No erasure took part: the error names the read, not the erasure ledger.
    assert refused.value.extra["operation"] == "memory_changes"
    assert len(ch.statements("AS kind")) == _PAGE_READINGS_MAX


async def test_a_later_page_under_a_retention_window_counts_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a retention window every page judges each key's deadline at its own now,
    as a read by key does. A key whose deadline passed after the first page is in no
    later page, so a later page counts again: its counts hold no key that no page
    can list. Fails when a later page answers the first page's counts: the key is
    counted, listed on no page, and the last page is complete with no gap. With no
    window a later page sends the page statement alone
    (`test_the_page_and_the_counts_of_one_read`)."""
    from server.memory.store.past_time import Registration

    first_now = UNTIL + timedelta(hours=1)
    clock = [first_now, first_now + timedelta(hours=2)]
    monkeypatch.setattr(changes, "utc_now", lambda: clock.pop(0))
    store = _Store(monkeypatch, _FOUR)
    # A namespace younger than its window: no key has left it by the window's age.
    store.registration = Registration(retention_days=30, created_at=SINCE - timedelta(days=1))
    store.due = {"k4": int((first_now + timedelta(hours=1)).timestamp())}

    first = await changes.handle_memory_changes(_input(limit=2))
    assert [c.memory_key for c in first.changes] == ["k1", "k2"]
    assert first.counts["added"] == 3 and first.coverage.retention_days == 30
    assert [(g.reason, g.count) for g in first.coverage.gaps] == [("cut", 2)]

    store.queries = []
    last = await changes.handle_memory_changes(_input(limit=2, cursor=first.next_cursor))
    assert [c.memory_key for c in last.changes] == ["k3"]
    assert (last.truncated, last.next_cursor) == (False, None)
    assert last.counts == {"added": 2, "revised": 0, "retired": 0, "deleted": 1, "restored": 0}
    assert last.coverage.gaps == [] and last.coverage.complete
    # The page and the counts are judged at the same now, the later page's own.
    assert [name for name, _ in store.queries] == ["page", "counts"]
    assert {q.now_s for _, q in store.queries} == {
        int((first_now + timedelta(hours=2)).timestamp())
    }


# Three versions of a key an hour apart, and when the heads' expiries fall around the
# read's now.
_T0 = datetime(2026, 1, 1, tzinfo=UTC)
_V1, _V2, _V3 = (int((_T0 + timedelta(hours=h)).timestamp()) * 1_000_000_000 for h in (1, 2, 3))
_NOW = _T0 + timedelta(hours=12)
_PAST, _LATER = _T0 + timedelta(hours=5), _T0 + timedelta(days=2)
# (key, its history as (version, deleted, high), its head as (version, deleted, expires)
# or None for none): one key per test of the head check.
_HEAD_CASES: list[tuple[str, list[tuple[int, bool, bool]], tuple[int, bool, Any] | None]] = [
    ("served", [(_V1, False, False), (_V2, False, False)], (_V2, False, None)),
    ("purged", [(_V1, False, False), (_V2, False, False)], None),
    ("stamped_by_an_erasure", [(_V1, False, False), (_V2, False, False)], (_V2, True, None)),
    ("deleted_by_its_writer", [(_V1, False, False), (_V2, True, False)], (_V2, True, None)),
    ("history_behind", [(_V1, False, False), (_V2, False, False)], (_V3, False, None)),
    ("high_past_expiry", [(_V1, False, True), (_V2, False, False)], (_V2, False, _PAST)),
    ("high_before_expiry", [(_V1, False, True), (_V2, False, False)], (_V2, False, _LATER)),
    ("past_expiry_not_high", [(_V1, False, False), (_V2, False, False)], (_V2, False, _PAST)),
]


def _row(key: str, version: int, *, deleted: bool, high: bool = False, expires: Any = None) -> str:
    def at(t: datetime | None) -> str:
        return "NULL" if t is None else f"'{t:%Y-%m-%d %H:%M:%S}'"

    return (
        f"('o', 'ns', 'a', '-', '-', '{key}', generateUUIDv4(), 'semantic', '{version}',"
        f" {version}, '2026-01-01 00:00:00', {at(_T0 if deleted else None)}, {at(expires)},"
        f" '{'high' if high else ''}')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_statements_head_check_is_the_one_a_read_by_key_applies() -> None:
    """For each test of the head check, the change statement lists and counts a key when
    `head_verdict` serves it over the same head and history, on clickhouse-local
    against the production tables. Fails when the statement judges the versions alone,
    or tests the head otherwise than a read by key does."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store

    columns = (
        "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type,"
        " value, version, created_at, tombstoned_at, expires_at, sensitivity"
    )
    versions = [
        _row(key, v, deleted=d, high=h) for key, history, _ in _HEAD_CASES for v, d, h in history
    ]
    heads = [
        _row(key, head[0], deleted=head[1], expires=head[2])
        for key, _, head in _HEAD_CASES
        if head is not None
    ]
    ch = LocalCH(
        ddl("memory_versions"),
        ddl("memory"),
        f"INSERT INTO loom.memory_versions ({columns}) VALUES " + ", ".join(versions),
        f"INSERT INTO loom.memory ({columns}) VALUES " + ", ".join(heads),
    )
    query = ChangeQuery("o", "ns", None, None, None, _V1 - 1, _V3 + 1, now_s=int(_NOW.timestamp()))
    page = await store.changed_keys(
        query, scope=WHOLE_NAMESPACE, kinds=[], after=None, limit=20, ch=ch
    )
    counts = await store.change_counts(query, scope=WHOLE_NAMESPACE, ch=ch)

    def serves(history: list[tuple[int, bool, bool]], head: Any) -> bool:
        deletes = [v for v, d, _ in history if d]
        bounds = KeyBounds(
            max(v for v, _, _ in history),
            max(deletes) if deletes else None,
            None,
            None,
            any(h for _, _, h in history),
            _T0,
            "",
            "active",
        )
        held = (
            None
            if head is None
            else Head(head[0], _T0 if head[1] else None, head[2], _T0, "active")
        )
        return head_verdict(held, bounds, None, _NOW) == "serve"

    served = sorted(key for key, history, head in _HEAD_CASES if serves(history, head))
    assert served == [
        "deleted_by_its_writer",
        "high_before_expiry",
        "past_expiry_not_high",
        "served",
    ]
    assert page is not None and [k.key[3] for k in page.keys] == served
    assert counts == {"added": 3, "deleted": 1}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_hidden_version_above_a_readable_head_leaves_its_history_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key with a version the reader reads in the window, a head the reader reads above
    it that the history lacks, and above the head a version written after the window
    under a removal the reader does not hold, has no entry and counts in no change, as
    in the namespace without the hidden version: the head check judges the history
    behind the head (`head_verdict` over the versions the reader reads, as
    `bounds_and_heads` reads them), as a read by key does. Fails when the statement's
    head check takes the name's newest version and newest delete from every version:
    the hidden one is above the head, so the key is listed as added. Within the window
    the hidden version would be the one the window's end picks, which the reader does
    not read, so the key would be left out either way."""
    from server.core import label_scope
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"ns": ("r#1:x",)})

    monkeypatch.setattr(label_scope, "_loader", load)
    columns = (
        "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type,"
        " value, version, created_at, reach_removed"
    )

    def row(version: int, removed: tuple[str, ...] = ()) -> str:
        return (
            f"('o', 'ns', 'a', '-', '-', 'k', generateUUIDv4(), 'semantic', '{version}',"
            f" {version}, '2026-01-01 00:00:00', {list(removed)})"
        )

    async def changed(history: list[str]) -> tuple[list[str], dict[str, int]]:
        ch = LocalCH(
            ddl("memory_versions"),
            ddl("memory"),
            f"INSERT INTO loom.memory_versions ({columns}) VALUES " + ", ".join(history),
            f"INSERT INTO loom.memory ({columns}) VALUES {row(_V2)}",
        )
        query = ChangeQuery(
            "o", "ns", None, None, None, _V1 - 1, _V1 + 1, now_s=int(_NOW.timestamp())
        )
        page = await store.changed_keys(
            query, scope=WHOLE_NAMESPACE, kinds=[], after=None, limit=20, ch=ch
        )
        counts = await store.change_counts(query, scope=WHOLE_NAMESPACE, ch=ch)
        assert page is not None
        return [k.key[3] for k in page.keys], counts

    with_hidden = await changed([row(_V1), row(_V3, ("r#1:x",))])
    without = await changed([row(_V1)])
    assert without == ([], {})
    assert with_hidden == without
