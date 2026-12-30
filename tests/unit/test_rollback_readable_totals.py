"""namespace.rollback tells its caller nothing of a row of the derived shadow the caller's
label scope leaves out: the answer, its counts, `truncated`, the `as_of` bounds, the
refusals, the audit row and the statements the request counts are those of a namespace
without the row, while the rollback still returns the row to its version as of the
instant, apart from what it reports and after it answered. A key of which the caller reads
one row counts as it sees it change, and a rollback sent again goes on past the keys an
earlier one returned."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.memory.store as store
from server.core import ch as ch_module
from server.core import label_scope
from server.core.diagnostics import codes_only
from server.core.errors import ChecksRequiredError, ValidationError
from server.core.past_time import record_bound_ns
from server.identity.api.models import NamespaceRollbackInput
from server.identity.app import namespace_rollback as handler
from server.memory.app import namespace_rollback as memory_rollback
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_NS, _SHADOW = "n", "n~derived"
# Label sets: the caller's own kept rows, and another person's.
_MINE = (1, ("user:owner#kept",))
_THEIRS = (2, ("user:someone#kept",))
_READS_MINE = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1,)})
_READS_BOTH = label_scope.LabelScope(targets=(_NS,), shadows={_SHADOW: (1, 2)})
_PREFIX = "notes/"
# The row kept for another person, under a key the caller may name.
_HIDDEN = f"{_PREFIX}k"
_GONE = datetime(2026, 1, 2)


def _row(namespace: str, key: str, version: int, value: object, label: Any = None) -> Any:
    over: dict[str, Any] = {}
    if label is not None:
        over = {"label_set_id": label[0], "input_namespaces": label[1]}
    return store.MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace=namespace,
        agent="a",
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_type="semantic",
        value=value,
        confidence=0.9,
        version=version,
        pinned=False,
        created_at=datetime(2026, 1, 1),
        expires_at=None,
        **over,
    )


def _state(row: Any) -> tuple[Any, ...]:
    """What the change read compares of a head and the version as of the instant."""
    return row.value, row.label_set_id, tuple(row.input_namespaces), row.tombstoned_at is None


class _World:
    """The namespace's and its shadow's history and heads as the rollback's reads find
    them, as the change read returns them (`store.rollback_change_rows`), with each read
    noted with whether the request counted it (`codes_only` is off), a required suite over
    `notes/` that holds every text when `required`, and the plans `apply_rollback` was
    handed, whose moves it writes over the heads."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope) -> None:
        from server.knowledge.domain import suites
        from server.memory.app import suite_holds
        from server.memory.domain.suite_gate import Check, SuiteAnswer
        from server.memory.store import suite_gate

        self.scope = scope
        self.required = False
        self.at: dict[tuple[str, str], Any] = {}
        self.heads: dict[tuple[str, str], Any] = {}
        self.reads: list[tuple[str, str, bool]] = []
        self.applied: list[tuple[str, list[str], bool]] = []
        self.audited: list[dict[str, Any]] = []
        # Each read of a shadow's rows, whether it ran under `op_named`.
        self.named: list[bool] = []
        self.version = 1_000

        def note(what: str, namespace: str) -> None:
            self.reads.append((what, namespace, not codes_only()))
            if namespace == _SHADOW and codes_only():
                self.named.append(ch_module._op_named_var.get())

        def versions(*names: str, readable: bool = False) -> list[int]:
            rows = [*self.at.items(), *self.heads.items()]
            return [
                r.version for (ns, _), r in rows if ns in names and (not readable or self._reads(r))
            ]

        async def _earliest(
            org: str, namespace: str, *, own_rows: bool = False, **_k: object
        ) -> int:
            # As the statement's names: the namespace, and without `own_rows` each shadow of
            # it the caller reads a set of, every row of it.
            note("earliest", namespace)
            names = [namespace] if own_rows or not self.scope.shadows else [namespace, _SHADOW]
            return min(versions(*names), default=0)

        async def _earliest_read(org: str, namespace: str, **_k: object) -> int:
            note("earliest", _SHADOW)
            return min(versions(_SHADOW, readable=True), default=0)

        async def _changes(
            org: str,
            namespace: str,
            version_at: int,
            *,
            memory_keys: list[str] | None = None,
            limit: int = 5000,
            terms: Any = None,
            **_k: object,
        ) -> list[dict[str, Any]]:
            note("changes", namespace)
            rows = []
            for key in sorted({k for ns, k in [*self.heads, *self.at] if ns == namespace}):
                if memory_keys and key not in memory_keys:
                    continue
                head, was = self.heads.get((namespace, key)), self.at.get((namespace, key))
                v_now, v_at = (head.version if head else 0), (was.version if was else 0)
                if v_now == v_at:
                    continue
                # A head that holds what the version then held, a delete over a delete too.
                if (
                    head
                    and was
                    and (_state(head) == _state(was) or head.tombstoned_at and was.tombstoned_at)
                ):
                    continue
                gone = bool(head and head.tombstoned_at)
                row = {
                    "agent": "a",
                    "user_id": "-",
                    "session_id": "-",
                    "memory_key": key,
                    "version_now": v_now,
                    "tombstoned_now": int(gone),
                    "version_at": v_at,
                    "tombstoned_then": int(bool(was and was.tombstoned_at)),
                    "protected_now": 0,
                    "protected": 0,
                    "settled": int(not head or (not was and gone)),
                }
                if terms is not None:
                    # The statement's terms: the keys the caller sees change, or the others.
                    now, then = bool(head) and self._reads(head), bool(was) and self._reads(was)
                    whole = (now or not head) and (then or not was)
                    one = bool(head and was) and (
                        now and not gone and not then or then and not was.tombstoned_at and not now
                    )
                    if (whole or one) == terms.unread:
                        continue
                    row |= {"seen_now": int(now), "seen_at": int(then)}
                rows.append(row)
            rows.sort(key=lambda r: (r["settled"], r["memory_key"]))
            return rows[: limit + 1]

        async def _versions(org: str, ns: str, pairs: list, **_k: object) -> list:
            note("versions", ns)
            return [r for (n, key), r in self.at.items() if n == ns and (key, r.version) in pairs]

        async def _heads(keys: list, **_k: object) -> dict:
            for ns in {k[1] for k in keys}:
                note("heads", ns)
            return {k: self.heads[k[1], k[-1]] for k in keys if (k[1], k[-1]) in self.heads}

        async def _cover(org: str, namespace: str, *, ch: object) -> suite_holds.Cover:
            note("cover", namespace)
            if not self.required:
                return suite_holds.Cover()
            return suite_holds.Cover(suites.coverage([("s", [], [_PREFIX])]), frozenset({"s"}))

        async def _reader(org: str, namespace: str, pairs: list, ch: object) -> SuiteAnswer:
            note("suite", namespace)
            named = [(org, namespace, key, sha) for key, sha in pairs]
            return SuiteAnswer(frozenset(named), {p: Check("s", 4, "missing") for p in named})

        async def _apply(
            org: str, namespace: str, plan: Any, *, applied: Any, **_k: object
        ) -> None:
            moves = plan.reinstate + plan.remove
            self.applied.append((namespace, [a.memory_key for a in moves], not codes_only()))
            for a in plan.reinstate:
                self.version += 1
                self.heads[namespace, a.memory_key] = self.at[namespace, a.memory_key].model_copy(
                    update={"version": self.version}
                )
            for a in plan.remove:
                self.version += 1
                head = self.heads[namespace, a.memory_key]
                self.heads[namespace, a.memory_key] = head.model_copy(
                    update={"version": self.version, "tombstoned_at": _GONE}
                )
            applied.reinstated += len(plan.reinstate)
            applied.removed += len(plan.remove)

        async def _emit(**kw: object) -> None:
            self.audited.append(dict(kw["subject"]))  # type: ignore[call-overload]

        async def _nothing(*_a: object, **_k: object) -> None:
            return None

        async def _no_window(org: str, namespace: str) -> None:
            return None

        monkeypatch.setattr(store, "earliest_version_in_namespace", _earliest)
        monkeypatch.setattr(store, "earliest_readable_version", _earliest_read)
        monkeypatch.setattr(store, "rollback_change_rows", _changes)
        monkeypatch.setattr(store, "fetch_version_rows", _versions)
        monkeypatch.setattr(store, "memory_rows_by_identity_keys", _heads)
        monkeypatch.setattr(suite_holds, "required_cover", _cover)
        monkeypatch.setattr(suite_gate, "_reader", _reader)
        monkeypatch.setattr(memory_rollback, "apply_rollback", _apply)
        monkeypatch.setattr(memory_rollback, "wait_published", _nothing)
        monkeypatch.setattr(handler.past_time, "window_days", _no_window)
        monkeypatch.setattr(handler, "get_client", lambda: object())
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
        monkeypatch.setattr("server.observability.audit.emit", _emit)
        monkeypatch.setattr("server.identity.app.namespace.resolve_subject", lambda _o: "human:t")

    def _reads(self, *rows: Any) -> bool:
        return all(
            r is None or label_scope.admits(r, self.scope, table="loom.memory") for r in rows
        )

    def changed(
        self, namespace: str, key: str, label: Any = None, *, born: bool = False, now: Any = None
    ) -> None:
        """A key whose head was written after the instant: over the version it held at
        the instant, or, `born`, with no version then. The head carries `now`, a label
        other than the version's, when given."""
        if not born:
            self.at[namespace, key] = _row(namespace, key, 200, f"{key} then", label)
        self.heads[namespace, key] = _row(namespace, key, 300, f"{key} now", now or label)

    def counted(self) -> list[tuple[str, str]]:
        return [(what, ns) for what, ns, counted in self.reads if counted]

    def shown(self, key: str) -> str | None:
        """The value the caller reads at `key` of the shadow, None for none."""
        head = self.heads.get((_SHADOW, key))
        if head is None or head.tombstoned_at or not self._reads(head):
            return None
        return str(head.value)


def _world(monkeypatch: pytest.MonkeyPatch, *, hidden: bool, scope: Any = _READS_MINE) -> _World:
    """A namespace key, a key of the shadow kept for the caller, a key born in the shadow
    under the caller's label after the instant, and with `hidden` a key of the shadow kept
    for another person: each changed after the instant."""
    world = _World(monkeypatch, scope)
    world.changed(_NS, f"{_PREFIX}plain")
    world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
    world.changed(_SHADOW, f"{_PREFIX}new", _MINE, born=True)
    if hidden:
        world.changed(_SHADOW, _HIDDEN, _THEIRS)
    return world


async def _rollback(**over: Any) -> Any:
    """The rollback's answer, once the pass it leaves after the answer ended."""
    out = await handler.handle_namespace_rollback(_input(**over))
    await asyncio.gather(
        *(t for t in asyncio.all_tasks() if t.get_name() == memory_rollback.APART_TASK)
    )
    return out


def _input(*, dry_run: bool, **over: Any) -> NamespaceRollbackInput:
    return NamespaceRollbackInput(
        org="o", namespace=_NS, as_of=datetime.now(UTC), dry_run=dry_run, **over
    )


def _answer(out: Any) -> dict[str, Any]:
    """The answer less the instants the call stamps."""
    return out.model_dump(exclude={"as_of", "version_at", "applied_at"}) | {
        "applied": out.applied_at is not None
    }


def _audit(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if k not in ("as_of", "version_at")} for r in rows]


_CALLS = [
    pytest.param({}, id="every-key"),
    pytest.param({"memory_keys": [_HIDDEN]}, id="the-hidden-key-named"),
    pytest.param({"max_keys": 2}, id="bound-of-two"),
]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("over", _CALLS)
async def test_a_row_the_caller_does_not_read_changes_nothing_the_call_reports(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool, over: dict[str, Any]
) -> None:
    """Fails when the answer of a dry run or of an applied rollback (its counts, sample,
    `truncated` and `held_total`), its audit row, or the statements the request counts
    differ with a row of the shadow kept for another person that changed after the
    instant: its key counted, its key filling the bound of `max_keys`, or a read of it
    counted, tells the caller that a row it may not read exists and changed."""
    seen = []
    for hidden in (False, True):
        world = _world(monkeypatch, hidden=hidden)
        out = await _rollback(dry_run=dry_run, **over)
        seen.append((_answer(out), _audit(world.audited), world.counted()))
    assert seen[0] == seen[1]
    answer, _, _ = seen[1]
    assert _HIDDEN not in str(answer)
    if over == {"max_keys": 2}:
        assert (answer["reinstate"], answer["remove"], answer["truncated"]) == (2, 0, True)


@pytest.mark.parametrize("over", _CALLS)
async def test_a_held_row_the_caller_does_not_read_holds_nothing_it_is_told(
    monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    """A required suite holds every text. Fails when `held_total`, the 409 of an apply
    or its message count the held row kept for another person, or when the reads the
    request counts differ with it."""
    seen = []
    for hidden in (False, True):
        world = _world(monkeypatch, hidden=hidden)
        world.required = True
        out = await _rollback(dry_run=True, **over)
        refused: Any = None
        try:
            await _rollback(dry_run=False, **over)
        except ChecksRequiredError as e:
            refused = (e.message, e.extra)
        seen.append((_answer(out), refused, world.counted(), world.applied))
    assert seen[0] == seen[1]
    # Held, the hidden row is not written either.
    assert seen[1][3] == []


async def test_a_caller_who_reads_the_row_has_it_counted_and_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row is left out for a caller whose label scope admits it."""
    _world(monkeypatch, hidden=True, scope=_READS_BOTH)
    out = await _rollback(dry_run=True)
    assert (out.reinstate, out.remove) == (3, 1)
    assert _HIDDEN in [m["memory_key"] for m in out.sample]


async def test_the_row_the_caller_does_not_read_is_rolled_back_after_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An applied rollback returns the row to its version as of the instant, by the
    shadow's own history, once it answered, as work the request does not count. Fails
    when it is left, applied with the caller's keys or before the answer, applied by a
    dry run, or read as counted work."""
    world = _world(monkeypatch, hidden=True)
    await _rollback(dry_run=True)
    assert world.applied == []

    out = await handler.handle_namespace_rollback(_input(dry_run=False))
    caller = [
        (_NS, [f"{_PREFIX}plain"], True),
        (_SHADOW, [f"{_PREFIX}mine", f"{_PREFIX}new"], True),
    ]
    assert world.applied == caller
    await _rollback(dry_run=True)
    assert world.applied == [*caller, (_SHADOW, [_HIDDEN], False)]
    assert world.heads[_SHADOW, _HIDDEN].value == f"{_HIDDEN} then"
    assert (out.reinstate, out.remove) == (2, 1)
    assert [a["reinstate"] for a in world.audited] == [2]
    # Every read of the shadow's rows the request does not count names its op.
    assert world.named and all(world.named)


async def test_a_rollback_of_the_hidden_row_alone_writes_no_audit_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an applied rollback whose only change is a row the caller does not read
    answers otherwise than one that changes nothing, or leaves an audit row."""
    world = _world(monkeypatch, hidden=True)
    out = await _rollback(dry_run=False, memory_keys=[_HIDDEN])
    assert (out.reinstate, out.remove, out.applied_at, world.audited) == (0, 0, None, [])
    assert world.applied == [(_SHADOW, [_HIDDEN], False)]


async def test_a_hidden_row_a_check_refuses_is_left_and_tells_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row the caller does not read that a required suite holds, that a blacklist
    pattern refuses, or whose apply fails, is left as it is: the rollback of the keys
    the caller reads lands and answers as it does without the row. Fails when such a row
    is written, refuses or fails the call, or counts a hit of the pattern, which whoever
    reads the blacklist reads."""
    from server.memory.app import blacklist_guard

    world = _world(monkeypatch, hidden=True)
    world.required = True
    world.heads.pop((_NS, f"{_PREFIX}plain"))
    world.heads.pop((_SHADOW, f"{_PREFIX}mine"))
    out = await _rollback(dry_run=False)
    assert (out.reinstate, out.remove, out.held_total) == (0, 1, 0)
    assert world.applied == [(_SHADOW, [f"{_PREFIX}new"], True)]

    world.required, world.applied = False, []
    world.heads[_SHADOW, f"{_PREFIX}new"] = _row(_SHADOW, f"{_PREFIX}new", 301, "again", _MINE)
    hit = blacklist_guard.BlacklistPattern("p-1", "o", _NS, "k then", "substring", "org", "no")
    matched = AsyncMock(side_effect=lambda **kw: hit if "k then" in kw["value"] else None)
    note_hit = AsyncMock()
    monkeypatch.setattr(blacklist_guard, "find_match", matched)
    monkeypatch.setattr(blacklist_guard, "note_hit", note_hit)
    out = await _rollback(dry_run=False)
    assert (out.reinstate, out.remove) == (0, 1)
    assert world.applied == [(_SHADOW, [f"{_PREFIX}new"], True)]
    assert matched.await_count and not note_hit.await_count
    monkeypatch.setattr(blacklist_guard, "find_match", AsyncMock(return_value=None))

    async def _fails(*_a: object, **_k: object) -> None:
        raise ConnectionError("no replica answered")

    monkeypatch.setattr(memory_rollback, "apply_rollback", _fails)
    world.heads.pop((_SHADOW, f"{_PREFIX}new"))
    audited = list(world.audited)
    out = await _rollback(dry_run=False)
    assert (out.reinstate, out.remove, out.applied_at, world.audited) == (0, 0, None, audited)


async def test_the_earliest_version_is_read_from_the_rows_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace holds no version, and its shadow holds only the row kept for another
    person. Fails when the refusal of an instant before the history, or of a namespace
    with none, is not the same as for a shadow without that row: the namespace's own read
    takes the shadow's rows by its name too."""
    seen = []
    for hidden in (False, True):
        world = _World(monkeypatch, _READS_MINE)
        if hidden:
            world.changed(_SHADOW, _HIDDEN, _THEIRS)
        with pytest.raises(ValidationError) as refused:
            await _rollback(dry_run=True)
        seen.append((str(refused.value), world.counted()))
    assert seen[0] == seen[1]
    assert "has no version history to roll back to" in seen[0][0]

    seen.clear()
    as_of = datetime.now(UTC) - timedelta(days=1)
    for hidden in (False, True):
        world = _World(monkeypatch, _READS_MINE)
        world.changed(_SHADOW, f"{_PREFIX}mine", _MINE)
        # Every version of the caller's row is after the instant; the hidden row's
        # first is before it.
        later = record_bound_ns(as_of) + 1_000
        world.at[_SHADOW, f"{_PREFIX}mine"] = _row(_SHADOW, f"{_PREFIX}mine", later, "x", _MINE)
        world.heads[_SHADOW, f"{_PREFIX}mine"] = _row(
            _SHADOW, f"{_PREFIX}mine", later + 1, "y", _MINE
        )
        if hidden:
            world.changed(_SHADOW, _HIDDEN, _THEIRS)
        with pytest.raises(ValidationError) as refused:
            await handler.handle_namespace_rollback(
                NamespaceRollbackInput(org="o", namespace=_NS, as_of=as_of)
            )
        seen.append((str(refused.value), world.counted()))
    assert seen[0] == seen[1]
    assert "predates this namespace's version history" in seen[0][0]


async def test_a_key_the_caller_reads_one_row_of_counts_as_it_sees_it_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key kept for the caller at the instant and for another person now comes back
    into the caller's reads; one kept for another person then and for the caller now
    leaves them; one whose row the caller reads is a delete leaves it as it was. Fails
    when the dry run does not count and name the first as reinstated and the second as
    removed with no version the caller does not read, when the applied rollback answers
    otherwise than the dry run, or when what the caller reads afterwards is not what the
    dry run said."""
    world = _World(monkeypatch, _READS_MINE)
    back, away, deleted = f"{_PREFIX}back", f"{_PREFIX}away", f"{_PREFIX}deleted"
    world.changed(_SHADOW, back, _MINE, now=_THEIRS)
    world.changed(_SHADOW, away, _THEIRS, now=_MINE)
    world.changed(_SHADOW, deleted, _THEIRS, now=_MINE)
    world.heads[_SHADOW, deleted] = world.heads[_SHADOW, deleted].model_copy(
        update={"tombstoned_at": _GONE}
    )
    before = {k: world.shown(k) for k in (back, away, deleted)}
    assert before == {back: None, away: f"{away} now", deleted: None}

    planned = await _rollback(dry_run=True)
    assert (planned.reinstate, planned.remove) == (1, 1)
    assert {m["memory_key"]: m for m in planned.sample} == {
        back: {
            "memory_key": back,
            "agent": "a",
            "action": "reinstate",
            "version_from": 0,
            "version_to": 200,
        },
        away: {
            "memory_key": away,
            "agent": "a",
            "action": "remove",
            "version_from": 300,
            "version_to": 0,
        },
    }
    applied = await _rollback(dry_run=False)
    assert _answer(applied) == _answer(planned) | {"dry_run": False, "applied": True}
    assert world.audited[-1]["reinstate"] == 1 and world.audited[-1]["remove"] == 1
    # Each is written by the shadow's history, apart from the keys whose rows it reads.
    assert world.applied == [(_SHADOW, [away, back, deleted], False)]
    after = {k: world.shown(k) for k in (back, away, deleted)}
    assert after == {back: f"{back} then", away: None, deleted: None}
    assert world.heads[_SHADOW, away].value == f"{away} then"


async def test_a_rollback_sent_again_goes_on_past_the_keys_it_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five keys of the caller and five kept for another person changed, and each call
    takes two of each. Fails when a call sent again plans a key an earlier one returned,
    so `truncated` never clears and the keys past the first two are never written."""
    world = _World(monkeypatch, _READS_MINE)
    for i in range(5):
        world.changed(_SHADOW, f"{_PREFIX}mine{i}", _MINE)
        world.changed(_SHADOW, f"{_PREFIX}theirs{i}", _THEIRS)
    answers, hidden = [], []
    for _ in range(4):
        out = await _rollback(dry_run=False, max_keys=2)
        answers.append((out.reinstate, out.truncated))
        hidden.append(sum(len(keys) for ns, keys, counted in world.applied if not counted))
        world.applied = []
    assert answers == [(2, True), (2, True), (1, False), (0, False)]
    assert hidden == [2, 2, 1, 0]
    assert all(head.value.endswith(" then") for head in world.heads.values())


# ---------------------------------------------------------------- the statements

_PLAIN = (0, ())
_ID = "22222222-2222-2222-2222-222222222222"


def _memory_rows(table: str, rows: Iterable[tuple[Any, ...]]) -> str:
    """An insert of `rows`, (namespace, key, version, (label set, entries)[, columns]),
    into `table`: each row of a key holds the key's one memory id, and the columns a row
    names beside its label are its own. Every column a reinstatement carries with an
    insert-time default holds a fixed value, as a written row does."""
    defaults = {
        "pinned": 0,
        "pinned_by": "",
        "actor": "",
        "content_sha256": "",
        "tombstoned_at": None,
    }
    names = list(defaults)
    values = []
    for ns, key, version, label, *more in rows:
        extra = more[0] if more else {}
        own = ", ".join(repr(extra.get(c, d)) for c, d in defaults.items())
        values.append(
            f"('o', '{ns}', 'a', '-', '-', '{key}', '{_ID}', {version}, {label[0]},"
            f" {list(label[1])!r}, '2026-01-01 00:00:00', '2026-01-01 00:00:00', {own})".replace(
                "None", "NULL"
            )
        )
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, label_set_id, input_namespaces, created_at, last_reinforced_at,"
        f" {', '.join(names)})"
        f" VALUES {', '.join(values)}"
    )


async def _terms(monkeypatch: pytest.MonkeyPatch, scope: label_scope.LabelScope) -> Any:
    """The terms `namespace_rollback.change_rows` renders for a caller of `scope`."""
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
    return await memory_rollback.label_terms("o", _SHADOW)


@needs_clickhouse
async def test_the_change_read_keeps_the_keys_the_caller_sees_change_or_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables: a key is the caller's when every row it has is one its label scope
    admits, or the one admitted is live and the other is not admitted. Fails when a key is
    read on the wrong side, when the bound of a read counts the keys it leaves out, when a
    head that holds what its version then held is read, when a key no plan writes comes
    before one that changes, or when a head the caller does not read is marked
    protected."""
    # Each head holds other text than its version then, but the one a rollback returned.
    now = {"content_sha256": "now"}
    pinned = {**now, "pinned": 1, "pinned_by": "human:p"}
    gone = {**now, "tombstoned_at": "2026-01-02 00:00:00"}
    history = [
        (_SHADOW, "a/theirs", 100, _THEIRS),
        (_SHADOW, "b/mine", 100, _MINE),
        # Kept for the caller then, for another person now: it comes back.
        (_SHADOW, "c/kept_since", 100, _MINE),
        # Kept for another person then, the caller's now: it goes away.
        (_SHADOW, "d/shared_since", 100, _THEIRS),
        (_SHADOW, "h/returned", 100, _MINE),
        # The caller's row now is a delete: it reads nothing at the key either way.
        (_SHADOW, "j/deleted_since", 100, _THEIRS),
        (_SHADOW, "k/pinned_since", 100, _MINE),
        (_NS, "e/plain", 100, _PLAIN),
    ]
    heads = [
        (_SHADOW, "a/theirs", 300, _THEIRS, now),
        (_SHADOW, "b/mine", 300, _MINE, now),
        (_SHADOW, "c/kept_since", 300, _THEIRS, pinned),
        (_SHADOW, "d/shared_since", 300, _MINE, pinned),
        (_SHADOW, "f/born_mine", 300, _MINE, now),
        (_SHADOW, "g/born_theirs", 300, _THEIRS, now),
        # Returned to its version then by an earlier rollback.
        (_SHADOW, "h/returned", 400, _MINE),
        (_SHADOW, "i/born_gone", 300, _MINE, gone),
        (_SHADOW, "j/deleted_since", 300, _MINE, gone),
        # Its text is the same: only the pin changed.
        (_SHADOW, "k/pinned_since", 300, _MINE, {"pinned": 1, "pinned_by": "human:p"}),
        (_NS, "e/plain", 300, _PLAIN, now),
    ]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", history + heads),
        _memory_rows("memory", heads),
    )

    async def read(scope: Any, *, unread: bool = False, **kw: Any) -> list[tuple[Any, ...]]:
        terms = await _terms(monkeypatch, scope)
        rows = await store.rollback_change_rows(
            "o", _SHADOW, 200, terms=terms.others() if unread else terms, ch=ch, **kw
        )
        return [
            (r["memory_key"], r["seen_now"], r["seen_at"], r["protected_now"], r["settled"])
            for r in rows
        ]

    assert await read(_READS_MINE, keep_protected=True) == [
        ("b/mine", 1, 1, 0, 0),
        ("c/kept_since", 0, 1, 0, 0),
        ("f/born_mine", 1, 0, 0, 0),
        ("d/shared_since", 1, 0, 1, 0),
        ("i/born_gone", 1, 0, 0, 1),
        ("k/pinned_since", 1, 1, 1, 0),
    ]
    assert [r[0] for r in await read(_READS_MINE, unread=True)] == [
        "a/theirs",
        "g/born_theirs",
        "j/deleted_since",
    ]
    # The bound counts the caller's keys alone: the first key it reads past is its own.
    assert [r[0] for r in await read(_READS_MINE, limit=1)] == ["b/mine", "c/kept_since"]
    assert [r[0] for r in await read(_READS_BOTH)] == [
        "a/theirs",
        "b/mine",
        "c/kept_since",
        "d/shared_since",
        "f/born_mine",
        "g/born_theirs",
        "j/deleted_since",
        "k/pinned_since",
        "i/born_gone",
    ]
    assert await read(label_scope.LabelScope(targets=(_NS,))) == []


@needs_clickhouse
async def test_the_change_read_sent_again_reads_on_past_the_keys_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables: five keys of the caller and five kept for another person changed,
    and each pass takes two of each and writes their version then over their head, as a
    reinstatement does, above the instant. Fails when a pass reads a key an earlier one
    returned, so the read never says it holds every key and the keys past the first two
    are never read."""
    from server.memory.domain import rollback as svc

    history = []
    for i in range(5):
        history += [(_SHADOW, f"m{i}", 100, _MINE), (_SHADOW, f"t{i}", 100, _THEIRS)]
    then = {key: (label, {"content_sha256": "then"}) for _, key, _, label in history}
    heads = [(ns, key, 300, label, {"content_sha256": "now"}) for ns, key, _, label in history]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", [(*h, then[h[1]][1]) for h in history] + heads),
        _memory_rows("memory", heads),
    )
    terms = await _terms(monkeypatch, _READS_MINE)
    passes: list[tuple[list[str], bool, list[str], bool]] = []
    version = 400
    for _ in range(4):
        taken: list[Any] = []
        for side in (terms, terms.others()):
            rows = await store.rollback_change_rows("o", _SHADOW, 200, limit=2, terms=side, ch=ch)
            plan = svc.plan_rollback(rows[:2])
            keys = [a.memory_key for a in plan.reinstate + plan.apart]
            taken += [keys, memory_rollback.left_past(rows, 2)]
            for key in keys:
                version += 1
                row = (_SHADOW, key, version, *then[key])
                ch.setup += [_memory_rows("memory", [row]), _memory_rows("memory_versions", [row])]
        passes.append(tuple(taken))  # type: ignore[arg-type]
    assert passes == [
        (["m0", "m1"], True, ["t0", "t1"], True),
        (["m2", "m3"], True, ["t2", "t3"], True),
        (["m4"], False, ["t4"], False),
        ([], False, [], False),
    ]


@needs_clickhouse
async def test_a_row_of_a_set_read_on_the_callers_own_rows_is_read_when_it_wrote_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A set the caller reads on the rows it wrote alone (`LabelScope.own_only`). Fails
    when the caller's own row of it is not the caller's, in the change read or the oldest
    version, or when another writer's is."""
    own = (3, ("user:owner#kept",))
    rows = [
        (_SHADOW, "a/written_by_me", 100, own, {"actor": "human:me"}),
        (_SHADOW, "b/written_by_them", 90, own, {"actor": "human:them"}),
    ]
    heads = [(ns, k, 300, label, {**x, "content_sha256": "now"}) for ns, k, _, label, x in rows]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", rows + heads),
        _memory_rows("memory", heads),
    )
    scope = label_scope.LabelScope(
        targets=(_NS,), own_only={_SHADOW: frozenset({3})}, own_actor="human:me"
    )
    terms = await _terms(monkeypatch, scope)
    mine = await store.rollback_change_rows("o", _SHADOW, 200, terms=terms, ch=ch)
    others = await store.rollback_change_rows("o", _SHADOW, 200, terms=terms.others(), ch=ch)
    assert [r["memory_key"] for r in mine] == ["a/written_by_me"]
    assert [r["memory_key"] for r in others] == ["b/written_by_them"]
    assert await store.earliest_readable_version("o", _NS, ch=ch) == 100


@needs_clickhouse
async def test_the_earliest_version_judges_each_shadow_version_by_its_own_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables: the namespace's own versions, and the shadow's that the caller
    reads. Fails when the oldest version counts a version kept for another person, by the
    shadow's name in the namespace's own read or in the shadow's, or leaves out a version
    of the namespace or of the caller's set."""
    ch = LocalCH(
        ddl("memory_versions"),
        _memory_rows(
            "memory_versions",
            [
                (_SHADOW, "a/theirs", 5, _THEIRS),
                (_SHADOW, "b/mine", 9, _MINE),
                (_SHADOW, "b/mine", 12, _THEIRS),
                (_NS, "e/plain", 11, _PLAIN),
            ],
        ),
    )
    now = datetime.now(UTC)
    none = label_scope.LabelScope(targets=(_NS,))
    for scope, readable, oldest in ((_READS_MINE, 9, 9), (_READS_BOTH, 5, 5), (none, 0, 11)):
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
        assert await store.earliest_readable_version("o", _NS, ch=ch) == readable
        found = await memory_rollback.earliest_version(
            "o", _NS, retention_days=None, now=now, ch=ch
        )
        assert found == oldest
