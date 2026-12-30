"""namespace.rollback tells its caller nothing of a row of the derived shadow the caller's
label scope leaves out: the answer, its counts, `truncated`, the `as_of` bounds, the
refusals, the audit row and the statements the request counts are those of a namespace
without the row, while the rollback still returns the row to its version as of the
instant, apart from what it reports."""

from __future__ import annotations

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


class _World:
    """The namespace's and its shadow's history and heads as the rollback's reads find
    them, with each read noted with whether the request counted it (`codes_only` is off),
    a required suite over `notes/` that holds every text when `required`, and the plans
    `apply_rollback` was handed."""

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

        def note(what: str, namespace: str) -> None:
            self.reads.append((what, namespace, not codes_only()))
            if namespace == _SHADOW and codes_only():
                self.named.append(ch_module._op_named_var.get())

        async def _earliest(org: str, namespace: str, **_k: object) -> int:
            note("earliest", namespace)
            return min((r.version for (ns, _), r in self.at.items() if ns == namespace), default=0)

        async def _earliest_read(org: str, namespace: str, **_k: object) -> int:
            note("earliest", _SHADOW)
            return min(
                (r.version for (ns, _), r in self.at.items() if ns == _SHADOW and self._reads(r)),
                default=0,
            )

        async def _changes(
            org: str,
            namespace: str,
            version_at: int,
            *,
            memory_keys: list[str] | None = None,
            limit: int = 5000,
            terms: object = None,
            unread: bool = False,
            **_k: object,
        ) -> list[dict[str, Any]]:
            note("changes", namespace)
            rows = []
            for (ns, key), head in sorted(self.heads.items()):
                if ns != namespace or (memory_keys and key not in memory_keys):
                    continue
                was = self.at.get((ns, key))
                # The statement's label terms: the keys whose head and version as of the
                # instant the caller's scope admits, or with `unread` the others.
                if terms is not None and self._reads(head, was) == unread:
                    continue
                rows.append(
                    {
                        "agent": "a",
                        "user_id": "-",
                        "session_id": "-",
                        "memory_key": key,
                        "version_now": head.version,
                        "tombstoned_now": 0,
                        "version_at": was.version if was else 0,
                        "protected_now": 0,
                        "protected": 0,
                    }
                )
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
            applied.reinstated += len(plan.reinstate)
            applied.removed += len(plan.remove)

        async def _emit(**kw: object) -> None:
            self.audited.append(dict(kw["subject"]))  # type: ignore[call-overload]

        async def _nothing(*_a: object, **_k: object) -> None:
            return None

        async def _no_window(org: str, namespace: str) -> None:
            return None

        monkeypatch.setattr(store, "earliest_version_in_namespace", _earliest)
        monkeypatch.setattr(store, "earliest_readable_version", _earliest_read, raising=False)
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
        return all(r is None or label_scope.admits(r, self.scope) for r in rows)

    def changed(self, namespace: str, key: str, label: Any = None, *, born: bool = False) -> None:
        """A key whose head was written after the instant: over the version it held at
        the instant, or, `born`, with no version then."""
        if not born:
            self.at[namespace, key] = _row(namespace, key, 200, f"{key} then", label)
        self.heads[namespace, key] = _row(namespace, key, 300, f"{key} now", label)

    def counted(self) -> list[tuple[str, str]]:
        return [(what, ns) for what, ns, counted in self.reads if counted]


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
        out = await handler.handle_namespace_rollback(_input(dry_run=dry_run, **over))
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
        out = await handler.handle_namespace_rollback(_input(dry_run=True, **over))
        refused: Any = None
        try:
            await handler.handle_namespace_rollback(_input(dry_run=False, **over))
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
    out = await handler.handle_namespace_rollback(_input(dry_run=True))
    assert (out.reinstate, out.remove) == (3, 1)
    assert _HIDDEN in [m["memory_key"] for m in out.sample]


async def test_the_row_the_caller_does_not_read_is_rolled_back_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An applied rollback returns the row to its version as of the instant, by the
    shadow's own history, after the keys the caller reads, as work the request does not
    count. Fails when it is left, applied with the caller's keys, applied by a dry run,
    or read as counted work."""
    world = _world(monkeypatch, hidden=True)
    await handler.handle_namespace_rollback(_input(dry_run=True))
    assert world.applied == []

    out = await handler.handle_namespace_rollback(_input(dry_run=False))
    assert world.applied == [
        (_NS, [f"{_PREFIX}plain"], True),
        (_SHADOW, [f"{_PREFIX}mine", f"{_PREFIX}new"], True),
        (_SHADOW, [_HIDDEN], False),
    ]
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
    out = await handler.handle_namespace_rollback(_input(dry_run=False, memory_keys=[_HIDDEN]))
    assert (out.reinstate, out.remove, out.applied_at, world.audited) == (0, 0, None, [])
    assert world.applied == [(_SHADOW, [_HIDDEN], False)]


async def test_a_hidden_row_a_check_refuses_is_left_and_tells_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row the caller does not read that a required suite holds, that a blacklist
    pattern refuses, or whose apply fails, is left as it is: the rollback of the keys
    the caller reads lands and answers as it does without the row. Fails when such a row
    is written, or refuses or fails the call."""
    from server.memory.app import blacklist_guard

    world = _world(monkeypatch, hidden=True)
    world.required = True
    world.heads.pop((_NS, f"{_PREFIX}plain"))
    world.heads.pop((_SHADOW, f"{_PREFIX}mine"))
    out = await handler.handle_namespace_rollback(_input(dry_run=False))
    assert (out.reinstate, out.remove, out.held_total) == (0, 1, 0)
    assert world.applied == [(_SHADOW, [f"{_PREFIX}new"], True)]

    world.required, world.applied = False, []
    matched = AsyncMock(side_effect=lambda **kw: object() if "k then" in kw["value"] else None)
    monkeypatch.setattr(blacklist_guard, "find_match", matched)
    out = await handler.handle_namespace_rollback(_input(dry_run=False))
    assert (out.reinstate, out.remove) == (0, 1)
    assert world.applied == [(_SHADOW, [f"{_PREFIX}new"], True)]
    # The check of the hidden row counts no hit of the pattern: its count is read by
    # whoever reads the blacklist.
    monkeypatch.setattr(blacklist_guard, "find_match", AsyncMock(return_value=None))

    async def _fails(*_a: object, **_k: object) -> None:
        raise ConnectionError("no replica answered")

    monkeypatch.setattr(memory_rollback, "apply_rollback", _fails)
    world.heads.pop((_SHADOW, f"{_PREFIX}new"))
    audited = list(world.audited)
    out = await handler.handle_namespace_rollback(_input(dry_run=False))
    assert (out.reinstate, out.remove, out.applied_at, world.audited) == (0, 0, None, audited)


async def test_the_earliest_version_is_read_from_the_rows_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace holds no version, and its shadow holds only the row kept for another
    person. Fails when the refusal of an instant before the history, or of a namespace
    with none, is not the same as for a shadow without that row."""
    seen = []
    for hidden in (False, True):
        world = _World(monkeypatch, _READS_MINE)
        if hidden:
            world.changed(_SHADOW, _HIDDEN, _THEIRS)
        with pytest.raises(ValidationError) as refused:
            await handler.handle_namespace_rollback(_input(dry_run=True))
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
        if hidden:
            world.changed(_SHADOW, _HIDDEN, _THEIRS)
        with pytest.raises(ValidationError) as refused:
            await handler.handle_namespace_rollback(
                NamespaceRollbackInput(org="o", namespace=_NS, as_of=as_of)
            )
        seen.append((str(refused.value).split(" (earliest")[0], world.counted()))
    assert seen[0] == seen[1]
    assert "predates this namespace's version history" in seen[0][0]


# ---------------------------------------------------------------- the statements


def _memory_rows(table: str, rows: Iterable[tuple[str, str, int, Any]]) -> str:
    """An insert of `rows`, (namespace, key, version, (label set, entries)), into `table`."""
    values = ", ".join(
        f"('o', '{ns}', 'a', '-', '-', '{key}', {version}, {label[0]}, {list(label[1])!r},"
        f" '2026-01-01 00:00:00')"
        for ns, key, version, label in rows
    )
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key,"
        f" version, label_set_id, input_namespaces, created_at) VALUES {values}"
    )


_PLAIN = (0, ())


def _terms(scope: label_scope.LabelScope) -> Any:
    """The terms `namespace_rollback.change_rows` renders for a caller of `scope`."""
    params: dict[str, Any] = {}
    return store.LabelTerms(
        label_scope.namespaces_sql(scope, params, column="stored_ns", alias="now", prefix="lh"),
        label_scope.namespaces_sql(scope, params, column="stored_ns", alias="at", prefix="lv"),
        params,
    )


@needs_clickhouse
async def test_the_change_read_keeps_the_keys_its_terms_admit_or_with_unread_the_others() -> None:
    """On the tables: a key is the caller's when its head and its version as of the instant
    are rows its label scope admits. Fails when a key whose head or version then is kept
    for another person is read as the caller's, when the caller's key is read as unread,
    or when the bound of a read counts the keys it leaves out."""
    history = [
        (_SHADOW, "a/theirs", 100, _THEIRS),
        (_SHADOW, "b/mine", 100, _MINE),
        # Kept for the caller then, for another person now: the head is not the caller's.
        (_SHADOW, "c/kept_since", 100, _MINE),
        # Kept for another person then, the caller's now.
        (_SHADOW, "d/shared_since", 100, _THEIRS),
        (_NS, "e/plain", 100, _PLAIN),
    ]
    heads = [
        (_SHADOW, "a/theirs", 300, _THEIRS),
        (_SHADOW, "b/mine", 300, _MINE),
        (_SHADOW, "c/kept_since", 300, _THEIRS),
        (_SHADOW, "d/shared_since", 300, _MINE),
        (_SHADOW, "f/born_mine", 300, _MINE),
        (_SHADOW, "g/born_theirs", 300, _THEIRS),
        (_NS, "e/plain", 300, _PLAIN),
    ]
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_versions"),
        _memory_rows("memory_versions", history + heads),
        _memory_rows("memory", heads),
    )

    async def read(**kw: Any) -> list[str]:
        rows = await store.rollback_change_rows("o", _SHADOW, 200, ch=ch, **kw)
        return [r["memory_key"] for r in rows]

    assert await read(terms=_terms(_READS_MINE)) == ["b/mine", "f/born_mine"]
    assert await read(terms=_terms(_READS_MINE), unread=True) == [
        "a/theirs",
        "c/kept_since",
        "d/shared_since",
        "g/born_theirs",
    ]
    # The bound counts the caller's keys alone: the first key it reads past is its own.
    assert await read(terms=_terms(_READS_MINE), limit=1) == ["b/mine", "f/born_mine"]
    assert await read(terms=_terms(_READS_BOTH)) == [
        "a/theirs",
        "b/mine",
        "c/kept_since",
        "d/shared_since",
        "f/born_mine",
        "g/born_theirs",
    ]
    assert await read(terms=_terms(label_scope.LabelScope(targets=(_NS,)))) == []


@needs_clickhouse
async def test_the_earliest_readable_version_judges_each_version_by_its_own_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On the tables. Fails when the oldest version of the shadow the caller reads counts
    a version kept for another person, or a version of the namespace itself."""
    ch = LocalCH(
        ddl("memory_versions"),
        _memory_rows(
            "memory_versions",
            [
                (_SHADOW, "a/theirs", 5, _THEIRS),
                (_SHADOW, "b/mine", 9, _MINE),
                (_SHADOW, "b/mine", 12, _THEIRS),
                (_NS, "e/plain", 3, _PLAIN),
            ],
        ),
    )
    none = label_scope.LabelScope(targets=(_NS,))
    for scope, oldest in ((_READS_MINE, 9), (_READS_BOTH, 5), (none, 0)):
        monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=scope))
        assert await store.earliest_readable_version("o", _NS, ch=ch) == oldest
