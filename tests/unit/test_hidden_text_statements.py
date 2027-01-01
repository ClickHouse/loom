"""A write over a version of its key that its caller is not served sends the statements,
counts the figures and gives the answer of a write at a new key: whether or not that version
holds the write's text, and, for a copy, whether or not a person stands behind it. The commit
judges such a version as one of another text (`admission.unserved`), with the heads it reads
anyway, and a copy's commit takes the namespace's rules the copy read for a protected
version (`review_policy.known`)."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import request_work
from server.core.hashing import sha256_value_json
from server.core.naming import shadow_of, target_of
from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryCopyToInput, MemoryCrossPromoteInput
from server.memory.app import copy_ops, labels
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.labels import LabelSet, Pair
from server.memory.domain.protection import MemoryProtectedError
from server.memory.domain.suite_gate import SuiteAnswer
from server.memory.store import MemoryRow, protection_gate
from server.memory.store import suite_gate as suite_reads
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import build_memory_version_row, identity_key
from server.settings import settings
from tests.unit import test_copy_embeds_in_the_call as embeds
from tests.unit import test_set_over_hidden_head as over_hidden
from tests.unit.test_copy_embeds_in_the_call import writes  # noqa: F401 — fixture reuse
from tests.unit.test_memory_set_after_answer import _new
from tests.unit.test_memory_set_verdict import _CH, _wire

_HIDDEN_HEAD = over_hidden._hidden_head
# The store's inserts, which the `writes` fixture replaces: these copies commit.
_INSERT_DOCUMENTED = memory_repo.insert_documented_versions
_INSERT = memory_repo.insert_memory_versions


def _repeating_head() -> MemoryRow:
    """The hidden version of `test_set_over_hidden_head`, holding the text the write sends."""
    return _HIDDEN_HEAD().model_copy(update={"value": _new().value})


def _suites_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The required suites' read, one statement through the commit's client (the process's
    own where it has none), answering every pair as covered by none. With the `review_gate`
    mark the namespace's rules are read through that client too."""
    from server.core.ch import get_client

    async def reader(org: str, namespace: str, pairs: Any, ch: Any) -> SuiteAnswer:
        await (ch or get_client()).query_all("SELECT suites FROM loom.regression_suites")
        return SuiteAnswer(answered=frozenset((org, namespace, k, sha) for k, sha in pairs))

    monkeypatch.setattr(suite_reads, "_reader", reader)


@pytest.mark.review_gate
@pytest.mark.asyncio
async def test_a_set_that_repeats_a_hidden_versions_text_sends_what_one_at_a_new_key_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a memory.set that repeats the text of a version its caller is not served
    makes a statement a write at a new key does not make (the rules, the suites and the
    key's heads read again before the commit), counts another, or answers otherwise: its
    `Server-Timing`, its ledger row and its duration would tell the caller the version
    holds that text."""
    monkeypatch.setattr(over_hidden, "_hidden_head", _repeating_head)
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    _suites_read(monkeypatch)
    hidden, new, head = await over_hidden._both_worlds(monkeypatch, ch, calls)
    assert head.value == _new().value != _HIDDEN_HEAD().value
    assert hidden.answer == new.answer
    assert hidden.counted() == new.counted()
    assert hidden.audit == new.audit


# The copy's label names a namespace: it is stored in `b`'s derived shadow.
_LABELLED = LabelSet(("k#0",), (), "person", "person")


def _verified_version(value: str) -> MemoryRow:
    """A live version of the copy's key where the copy is stored, holding `value`, that a
    person verified: protected wherever the namespace's rule is on."""
    sha = sha256_value_json(json.dumps(value))
    return embeds._row(
        shadow_of("b"),
        memory_id="44444444-4444-4444-4444-444444444444",
        agent="-",
        value=value,
        content_sha256=sha,
        verified_by="human:ann@example.com",
        verified_sha256=sha,
    )


class _CopyWorld:
    """What one copy sent and answered: each statement with whether the request counted it,
    the label state it wrote among them, its answer but the copy's fresh id, and the events
    it audited."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []
        self.answer: dict[str, Any] = {}
        self.audited: list[str] = []

    def counted(self) -> Counter[tuple[str, str]]:
        """The statements the request counted, by kind, in no order."""
        return Counter((kind, what) for kind, what, counted in self.sent if counted)


def _logged(monkeypatch: pytest.MonkeyPatch, ch: _CH, running: list[_CopyWorld]) -> None:
    """Every statement the ClickHouse fake runs, and the label state the copy writes, noted
    on the running world."""
    insert, query_all, query_one, execute = ch.insert, ch.query_all, ch.query_one, ch.execute

    def note(kind: str, what: str) -> None:
        running[0].sent.append(
            (kind, " ".join(what.split())[:60], request_work.current() is not None)
        )

    async def logged_insert(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        note("insert", table)
        await insert(table, rows, **kw)

    async def logged_all(sql: str, *a: Any, **kw: Any) -> Any:
        note("query", sql)
        return await query_all(sql, *a, **kw)

    async def logged_one(sql: str, *a: Any, **kw: Any) -> Any:
        note("query", sql)
        return await query_one(sql, *a, **kw)

    async def logged_execute(sql: str, *a: Any, **kw: Any) -> Any:
        note("execute", sql)
        return await execute(sql, *a, **kw)

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        note("insert", "label state")

    monkeypatch.setattr(ch, "insert", logged_insert)
    monkeypatch.setattr(ch, "query_all", logged_all)
    monkeypatch.setattr(ch, "query_one", logged_one)
    monkeypatch.setattr(ch, "execute", logged_execute)
    monkeypatch.setattr(labels, "record_write", record_write)


async def _copy_to() -> Any:
    return await copy_ops.handle_memory_copy_to(
        MemoryCopyToInput(
            from_org="o", from_namespace="A", memory_key="deploy/freeze", to_namespace="b"
        )
    )


async def _cross_promote() -> Any:
    return await copy_ops.handle_memory_cross_promote(
        MemoryCrossPromoteInput(
            from_org="o", from_namespace="A", from_memory_id=embeds._MID, to_namespace="b"
        )
    )


async def _copied(world: _CopyWorld, copy: Callable[[], Awaitable[Any]], seen: Any) -> None:
    """One copy, in a request of its own whose work bag counts its statements."""
    with request_work.bind(request_work.RequestWork()):
        out = await copy()
    world.answer = out.model_dump(exclude={"target_memory_id"})
    world.audited, seen.audited = list(seen.audited), []


async def _copy_worlds(
    monkeypatch: pytest.MonkeyPatch, seen: Any, copy: Any, hidden: MemoryRow
) -> tuple[_CopyWorld, _CopyWorld]:
    """The same labelled copy, by a caller the namespace's protection judges (its rule off),
    over `hidden`, a version of its key the caller is not served, which the ClickHouse fake
    holds as the key's head, and at a new key: each in a task of its own after a first copy
    at a new key that fills the process's caches. The copies commit through the store's
    ClickHouse inserts."""
    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(memory_repo, "insert_documented_versions", _INSERT_DOCUMENTED)
    monkeypatch.setattr(memory_repo, "insert_memory_versions", _INSERT)
    monkeypatch.setattr(protection_gate, "judges", lambda: True)
    _suites_read(monkeypatch)

    async def labelled(*_: Any) -> tuple[LabelSet, str]:
        return _LABELLED, "-"

    held: list[MemoryRow] = []

    async def key_pair(*_: Any, **__: Any) -> Pair[MemoryRow]:
        return Pair(None, tuple(held), tuple(held))

    monkeypatch.setattr(copy_ops, "_shared_label", labelled)
    monkeypatch.setattr(labels, "key_pair", key_pair)
    running: list[_CopyWorld] = []
    _logged(monkeypatch, ch, running)
    worlds = []
    for head in (None, hidden, None):
        held[:] = [head] if head is not None else []
        ch.heads.clear()
        if head is not None:
            row = build_memory_version_row(head)
            ch.heads[identity_key(row)] = row
        running[:] = [_CopyWorld()]
        await asyncio.create_task(_copied(running[0], copy, seen))
        worlds.append(running[0])
    return worlds[1], worlds[2]


@pytest.mark.review_gate
@pytest.mark.parametrize("repeats", [True, False], ids=["its_text", "another_text"])
@pytest.mark.parametrize("copy", [_copy_to, _cross_promote], ids=["copy_to", "cross_promote"])
async def test_a_copy_over_a_protected_hidden_version_sends_what_one_at_a_new_key_sends(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, copy: Any, repeats: bool
) -> None:
    """Fails when a labelled copy over a version of its key that its caller is not served,
    which a person verified, makes a statement a copy at a new key does not make, counts
    another, or answers or audits otherwise: a read of the namespace's rules for the
    protected version that its commit makes again, and where the version holds the copy's
    text the rules, the suites and the key's heads read again before the commit. Its
    `Server-Timing`, its ledger row and its duration would tell the caller that a person
    stands behind such a version, and what it says."""
    value = embeds._VALUE if repeats else "Deploys freeze on Mondays."
    seen = request.getfixturevalue("writes")
    hidden, new = await _copy_worlds(monkeypatch, seen, copy, _verified_version(value))
    assert hidden.answer == new.answer
    assert hidden.counted() == new.counted()
    assert ("insert", "label state") in new.counted()
    audited = "memory.copy_to" if copy is _copy_to else "memory.cross_promote"
    assert hidden.audited == new.audited == [audited]


class _Authority:
    """The Postgres authority's policy generations, and the commits of the copies it took:
    a commit whose generations moved since they were taken is refused (`AdmissionMoved`),
    and one handed none takes them itself, as `pg_publish.commit` does. The first
    `moving_records` label states stored are new to the namespace, which moves the
    organisation's generation (`grant_cache.changed`). With `contended`, every commit is
    refused with no generation moved, as one where commits kept landing in the namespace
    is. `taken`: how many times the generations were read."""

    def __init__(self, seen: Any) -> None:
        self.writes = seen
        self.generations = {("", "*"): 3, ("o", "*"): 7}
        self.committed: list[dict[tuple[str, str], int]] = []
        self.recorded: list[str] = []
        self.moving_records = 0
        self.contended = False
        self.taken = 0

    def move(self) -> None:
        """A policy change: the organisation's generation moves."""
        self.generations[("o", "*")] += 1


def _authority(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, pair: Pair[MemoryRow]
) -> _Authority:
    """A labelled copy into `b` under the Postgres authority, by a caller the namespace's
    protection judges, over `pair`, the versions of its key, committed through the store's
    documented insert into `_Authority`."""
    from server.memory.store import pg_memory, pg_publish

    state = _Authority(request.getfixturevalue("writes"))

    async def taken(org: str) -> dict[tuple[str, str], int]:
        state.taken += 1
        return dict(state.generations)

    async def commit(rows: Any, *, admission: Any = None, **_: Any) -> Any:
        held = admission.generations if admission is not None else state.generations
        if held != state.generations:
            raise pg_memory.AdmissionMoved({("o", "*"): state.generations[("o", "*")]})
        if state.contended:
            raise pg_memory.AdmissionContendedError("commits kept landing")
        state.committed.append(dict(held))
        return SimpleNamespace(rows=rows)

    async def published(committed: Any) -> None:
        return None

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        if len(state.recorded) < state.moving_records:
            state.move()
        state.recorded.append(target)

    async def labelled(*_: Any) -> tuple[LabelSet, str]:
        return _LABELLED, "-"

    async def key_pair(*_: Any, **__: Any) -> Pair[MemoryRow]:
        return pair

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(memory_repo, "insert_documented_versions", _INSERT_DOCUMENTED)
    monkeypatch.setattr(pg_memory, "policy_generations", taken)
    monkeypatch.setattr(pg_publish, "commit", commit)
    monkeypatch.setattr(pg_publish, "publish", published)
    monkeypatch.setattr(protection_gate, "judges", lambda: True)
    monkeypatch.setattr(copy_ops, "_shared_label", labelled)
    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr(labels, "record_write", record_write)
    return state


@pytest.mark.parametrize("copy", [_copy_to, _cross_promote], ids=["copy_to", "cross_promote"])
async def test_under_postgres_a_labelled_copy_whose_label_state_moves_the_policy_lands(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, copy: Any
) -> None:
    """Fails when a labelled copy under the Postgres authority whose label entries are new
    to the namespace answers 503 `ADMISSION_CONTENDED`: storing them moves the
    organisation's policy generation after the copy took it, before its commit. The copy
    judges again over the moved generation, as memory.set does, and lands once."""
    state = _authority(monkeypatch, request, Pair(None, (), ()))
    state.moving_records = 1
    await copy()
    assert state.committed == [{("", "*"): 3, ("o", "*"): 8}]
    assert state.recorded[0] == "b"
    assert state.writes.audited == [
        "memory.copy_to" if copy is _copy_to else "memory.cross_promote"
    ]


@pytest.mark.parametrize("copy", [_copy_to, _cross_promote], ids=["copy_to", "cross_promote"])
async def test_under_postgres_a_copy_whose_policy_keeps_moving_stops_after_its_passes(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, copy: Any
) -> None:
    """Fails when a labelled copy under the Postgres authority whose policy generation moves
    by every commit runs more than LOOM_PG_ADMISSION_ROUNDS passes in all, or answers
    otherwise than 503 `ADMISSION_CONTENDED` past them, or commits."""
    state = _authority(monkeypatch, request, Pair(None, (), ()))
    state.moving_records = settings.pg_admission_rounds + 1
    with pytest.raises(AdmissionContendedError):
        await copy()
    assert len(state.recorded) == settings.pg_admission_rounds
    assert state.committed == [] and state.writes.audited == []


@pytest.mark.parametrize("copy", [_copy_to, _cross_promote], ids=["copy_to", "cross_promote"])
async def test_under_postgres_a_copy_contended_with_its_policy_unmoved_runs_one_pass(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, copy: Any
) -> None:
    """Fails when a labelled copy under the Postgres authority whose commit is refused 503
    `ADMISSION_CONTENDED` with no policy generation moved, commits that kept landing in its
    namespace, runs its pass again rather than answering that refusal: a second pass would
    judge nothing new."""
    state = _authority(monkeypatch, request, Pair(None, (), ()))
    state.contended = True
    with pytest.raises(AdmissionContendedError, match="commits kept landing"):
        await copy()
    assert len(state.recorded) == 1 and state.taken == 2
    assert state.committed == [] and state.writes.audited == []


@pytest.mark.parametrize("copy", [_copy_to, _cross_promote], ids=["copy_to", "cross_promote"])
async def test_under_postgres_a_rule_turned_on_after_a_copy_read_it_refuses_the_copy(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, copy: Any
) -> None:
    """Fails when a labelled copy under the Postgres authority over a version of its key that
    a person verified is stored by the rule it read, off, though the rule was turned on
    after that read and before its commit, which keeps the read: the copy took the policy
    generations after its read, so the change moved none it holds. It is judged again
    under the rule as it now is, and refused 423."""
    verified = _verified_version("Deploys freeze on Mondays.")
    state = _authority(monkeypatch, request, Pair(None, (verified,), (verified,)))
    reads: list[bool] = []

    async def of(org: str, namespace: str, *, ch: Any = None) -> frozenset[tuple[str, str]]:
        on = bool(reads)
        reads.append(on)
        if not on:
            state.move()  # turned on right after this read
        return frozenset({(org, target_of(namespace))}) if on else frozenset()

    monkeypatch.setattr(protection_gate, "of", of)
    with pytest.raises(MemoryProtectedError):
        await copy()
    assert state.committed == [] and reads == [False, True]


async def test_under_postgres_a_copy_takes_the_policy_only_where_its_commit_reads_a_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a copy under the Postgres authority whose commit reads no rule, a row filed
    under a person, which no review rule judges, by a caller the protection does not judge,
    reads the policy generations, which its commit would not read; or when a copy whose
    commit reads a rule takes none, which its commit would then take after the copy's read
    of the rule."""
    from server.memory.store import pg_memory

    taken: list[str] = []

    async def generations(org: str) -> dict[tuple[str, str], int]:
        taken.append(org)
        return {(org, "*"): 7, ("", "*"): 3}

    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "policy_generations", generations)
    monkeypatch.setattr(protection_gate, "judges", lambda: False)
    filed = build_memory_version_row(embeds._row("b", user_id="p"))
    assert await copy_ops._policy(filed) is None and taken == []
    shared = build_memory_version_row(embeds._row("b"))
    assert await copy_ops._policy(shared) == {("o", "*"): 7, ("", "*"): 3}
    assert taken == ["o"]


async def test_a_documented_write_whose_policy_moved_is_contended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write with its search documents under the Postgres authority, whose
    policy generations moved since its writer took them, raises the authority's internal
    `AdmissionMoved` rather than 503 `ADMISSION_CONTENDED`, as the same write without
    documents answers."""
    from server.memory.store import lifecycle, pg_memory, pg_publish

    async def moved(*_: Any, **__: Any) -> Any:
        raise pg_memory.AdmissionMoved({("o", "*"): 8})

    monkeypatch.setattr(lifecycle.pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_publish, "commit", moved)
    row = build_memory_version_row(embeds._row("b"))
    with pytest.raises(pg_memory.AdmissionContendedError):
        await lifecycle.insert_documented_versions([row], [{}], policy={("o", "*"): 7})
