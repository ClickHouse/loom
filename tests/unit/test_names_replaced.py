"""A namespace's list of replaced decisions and the marks a page takes from it
(`server.memory.app.names_replaced`): what each costs, how the list ages, and what an
erasure, a cap or a late read leaves out. The names themselves are
`test_replaced_names.py`'s; the marks against live stores are
`tests/integration/test_names_replaced.py`'s."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, ttl_cache
from server.core.label_scope import LabelScope
from server.core.naming import is_reserved_name, shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.knowledge.app import correction_plan
from server.memory.api.models_profile import ProfileAppendInput, ProfileReplaceInput
from server.memory.app import handlers, names_replaced, past_time, procedure, profile, upstream
from server.memory.domain import replaced_names
from server.memory.domain.past_time import Decision
from server.memory.domain.upstream import Edge, Successor, Version
from server.memory.store import names_replaced as store
from server.memory.store import operator_edges
from server.memory.store.past_time import KeyId
from server.memory.store.rows import MemoryRow
from tests.unit.clock_fake import ManualClock, idle_time, needs_session_loop

pytestmark = [pytest.mark.names_replaced, pytest.mark.upstream_edges]

NS = "acme"
KEY = ("o", NS)
OP = "memory.get"
T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
STORE = "decisions/session-store"
NOTE = "setup/tests"
EXPORT = "Export `REDIS_URL` before the tests."


def _id(key: str) -> KeyId:
    return ("a", "-", "-", key)


class Team:
    """The versions one namespace holds, answered as the statements answer them, and the
    statements sent. A key is stored in `NS` under no label set unless `stored` names the
    namespace and label set it is stored under: the list reads a namespace by its name, and
    a read of versions keeps those the request's label scope of the namespace it names
    admits. `names` holds every namespace a statement named."""

    def __init__(self) -> None:
        self.held: dict[str, list[tuple[Version, str]]] = {}
        self.stored: dict[str, tuple[str, int]] = {}
        self.naming: list[store.NamingRow] = []
        self.full = False
        self.sent: list[str] = []
        self.names: set[str] = set()
        self.delay = 0.0
        self.minutes = 0

    def _stored(self, key: str) -> tuple[str, int]:
        return self.stored.get(key, (NS, 0))

    def write(self, key: str, text: str, memory_type: str = "decision", **state: Any) -> None:
        self.minutes += 1
        stamp = T0 + timedelta(minutes=self.minutes)
        version = Version(
            memory_key=key,
            memory_id=f"id-{key}",
            agent="a",
            user_id="-",
            session_id="-",
            version=int(stamp.timestamp() * 1e9),
            stamped_at=stamp,
            content_sha256=text,
            memory_type=memory_type,
            **state,
        )
        self.held.setdefault(key, []).append((version, text))

    def last(self, key: str) -> datetime:
        """When the newest version of `key` was written."""
        return self.held[key][-1][0].stamped_at

    def supersede(self, key: str, by: str) -> None:
        self.write(key, self.held[key][-1][1], status="superseded", superseded_by=f"id-{by}")

    def row(self, version: Version, text: str) -> MemoryRow:
        return MemoryRow(
            memory_id=version.memory_id,
            org="o",
            namespace=NS,
            agent="a",
            user_id="-",
            session_id="-",
            memory_key=version.memory_key,
            memory_type=version.memory_type,
            value=text,
            value_text=json.dumps(text),
            confidence=1.0,
            version=version.version,
            pinned=False,
            created_at=version.stamped_at,
            expires_at=None,
            content_sha256=version.content_sha256,
        )

    async def replaced_rows(self, _org: str, ns: str, *, limit: int) -> list[store.ReplacedRow]:
        self.sent.append("replaced_rows")
        self.names.add(ns)
        found = [
            store.ReplacedRow(_id(key), f"id-{key}", held[-1][0].version, 0, len(held))
            for key, held in self.held.items()
            if len(held) > 1 and self._stored(key)[0] == ns
        ]
        return sorted(found, key=lambda row: row.head, reverse=True)[:limit]

    async def read_keys(self, org: str, ns: str, keys: Any, **_: Any) -> upstream.KeysRead:
        self.sent.append("read_keys")
        self.names.add(ns)
        await asyncio.sleep(self.delay)
        label = await label_scope.scope(org, [ns])

        def admitted(key: str) -> bool:
            namespace, label_set_id = self._stored(key)
            return label_scope.admits({"namespace": namespace, "label_set_id": label_set_id}, label)

        return upstream.KeysRead(
            {k: [v for v, _ in self.held.get(k, [])] if admitted(k) else [] for k in keys},
            set(),
            {},
        )

    async def read_versions(self, _org: str, ns: str, asked: Any, **_: Any) -> Any:
        self.names.add(ns)
        rows = {(_id(k), v.version): self.row(v, t) for k, vs in self.held.items() for v, t in vs}
        answers = {ref: past_time.KeyAnswer(Decision("value", rows[ref])) for ref in asked}
        return past_time.VersionsRead(answers, {}, {}, None)

    async def rows_today(self, _org: str, ns: str, ids: Any) -> dict[KeyId, MemoryRow]:
        self.names.add(ns)
        return {i: self.row(*self.held[i[3]][-1]) for i in ids if i[3] in self.held}

    async def successor_chains(self, _org: str, ns: str, ids: Any, **_: Any) -> Any:
        self.names.add(ns)
        heads = [held[-1][0] for held in self.held.values()]
        return {
            v.memory_id: (
                Successor(v.memory_key, v.memory_id, *v.identity[:3], v.content_sha256),
                "",
            )
            for v in heads
            if v.memory_id in ids
        }

    async def rows_naming(
        self, _org: str, ns: str, *_: Any, **__: Any
    ) -> tuple[list[store.NamingRow], bool]:
        self.sent.append("rows_naming")
        self.names.add(ns)
        return self.naming, self.full

    async def counted_edges(self, _org: str, ns: str, *_: Any, **__: Any) -> list[Any]:
        self.sent.append("counted_edges")
        self.names.add(ns)
        return []

    async def version_rows(self, _org: str, ns: str, refs: Any, **_: Any) -> Any:
        self.names.add(ns)
        texts = {(_id(k), v.version): t for k, vs in self.held.items() for v, t in vs}
        return {ref: SimpleNamespace(value_text=json.dumps(texts[ref])) for ref in refs}


class Clock:
    """The monotonic clock of the lists and their cache, moved by hand."""

    time = staticmethod(time.time)

    def __init__(self) -> None:
        self.now = 10_000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(names_replaced, "time", c)
    monkeypatch.setattr(ttl_cache, "time", c)
    return c


@pytest.fixture
async def idle_loop(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[list[Callable[..., Any]]]:
    """The loop of the test on a clock that moves only while every task waits
    (`clock_fake.idle_time`), with the comparison a build hands to a thread run on the
    loop: a wait for a thread is a wait of every task, which moves that clock. The wait
    for a first list (`COLD_WAIT_S`) and the slice of a confirmation (`SLICE_S`) then
    expire only where a case holds a read back (`Team.delay`), whatever the host's load.
    Yields the functions handed to a thread, in the order they were handed."""
    needs_session_loop(request)
    handed: list[Callable[..., Any]] = []

    async def on_the_loop(work: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        handed.append(work)
        return work(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", on_the_loop)
    loop = asyncio.get_running_loop()
    with idle_time(loop, ManualClock(t=loop.time())):
        yield handed


@pytest.fixture
def handed(idle_loop: list[Callable[..., Any]]) -> list[Callable[..., Any]]:
    """The functions handed to a thread (`idle_loop`), in the order they were handed."""
    return idle_loop


@pytest.fixture
def team(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, idle_loop: list[Callable[..., Any]]
) -> Team:
    t = Team()
    monkeypatch.setattr(store, "replaced_rows", t.replaced_rows)
    monkeypatch.setattr(store, "rows_naming", t.rows_naming)
    monkeypatch.setattr(upstream, "read_keys", t.read_keys)
    monkeypatch.setattr(upstream, "version_rows", t.version_rows)
    monkeypatch.setattr(upstream, "successor_chains", t.successor_chains)
    monkeypatch.setattr(past_time, "read_versions", t.read_versions)
    monkeypatch.setattr(past_time, "rows_today", t.rows_today)
    monkeypatch.setattr(operator_edges, "counted_edges", t.counted_edges)
    names_replaced._LISTS.clear()
    t.write(STORE, "Sessions live in Redis.")
    t.write(NOTE, EXPORT, "semantic")
    t.write(STORE, "Sessions live in Postgres.")
    return t


@pytest.fixture
def degraded(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    notes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        names_replaced.degradations,
        "partial",
        lambda op, effect, reason="": notes.append((op, effect)),
    )
    return notes


def _naming(
    key: str,
    text: str,
    *,
    minute: int = 0,
    memory_type: str = "decision",
    tags: tuple[str, ...] = (),
) -> store.NamingRow:
    """A live memory the namespace's index finds a name in, last written at `minute`."""
    version = int((T0 + timedelta(minutes=minute)).timestamp() * 1e9)
    return store.NamingRow(_id(key), memory_type, tags, version, json.dumps(text))


def _noted(text: str = EXPORT) -> names_replaced.Noted:
    ref = upstream.RowRef(NS, *_id(NOTE))
    return names_replaced.Noted(ref, json.dumps(text), "semantic", [], "final", dated=False)


async def _marks(text: str = EXPORT) -> names_replaced.RowMarks:
    row = _noted(text)
    found = await names_replaced.marks("o", [row], scope=WHOLE_NAMESPACE, op=OP)
    return found.get(row.ref, names_replaced.RowMarks())


async def _named(text: str = EXPORT) -> list[tuple[str, str]]:
    return [(mark.name, mark.about) for mark in (await _marks(text)).marks]


def _held() -> set[str]:
    """The names the namespace's list holds, "" for no list."""
    held = names_replaced._LISTS.get(KEY)
    if held is None:
        return {""}
    return {name.key for found in held.by_probe.values() for _, name in found}


async def _refreshed(clock: Clock, after: float = names_replaced.REFRESH_S + 1) -> None:
    """A read once the list is due, and the build it starts behind itself."""
    clock.now += after
    assert names_replaced.prepare(*KEY) is not None
    build = names_replaced._BUILDING.running(KEY)
    assert build is not None
    await build


async def test_a_list_build_hands_its_comparison_to_a_thread(
    team: Team, handed: list[Callable[..., Any]]
) -> None:
    """The comparison of a build's texts runs off the loop: the build hands it to a thread
    (`asyncio.to_thread`), which this file runs on the loop (`idle_loop`)."""
    assert await _named() == [("REDIS_URL", "Redis")]
    assert names_replaced._dropped in handed


async def test_a_page_without_a_candidate_costs_no_statement(team: Team) -> None:
    assert await _named() == [("REDIS_URL", "Redis")]
    team.sent.clear()
    assert await _named("Redistribute the load across the pools.") == []
    assert team.sent == []
    # A candidate costs its confirmation: the generality of its name is known by now.
    assert await _named() == [("REDIS_URL", "Redis")]
    assert sorted(team.sent) == ["counted_edges", "read_keys"]


@pytest.mark.parametrize(
    ("fields", "read"), [([], True), (["value"], False), (["value", "names_replaced"], True)]
)
async def test_a_get_reads_the_marks_only_where_it_serves_them(
    team: Team, monkeypatch: pytest.MonkeyPatch, fields: list[str], read: bool
) -> None:
    from server.memory import store as memory_repo
    from server.memory.api.models_crud import MemoryGetInput

    async def get_by_key(*_: Any, **__: Any) -> MemoryRow:
        return team.row(*team.held[NOTE][-1])

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr("server.memory.app.query._record_read_exposure", lambda *_: None)
    out = await handlers.handle_memory_get(
        MemoryGetInput(org="o", namespace=NS, agent="a", memory_key=NOTE, fields=fields)
    )
    assert out.found and bool(out.names_replaced) is read
    assert bool(team.sent) is read


@pytest.mark.parametrize(
    ("using", "full", "marked"), [(20, False, True), (21, False, False), (3, True, False)]
)
async def test_a_name_in_more_than_twenty_memories_marks_none(
    team: Team, using: int, full: bool, marked: bool
) -> None:
    team.naming = [_naming(f"setup/{i}", EXPORT) for i in range(using)]
    # A memory that says it is gone does not use the name.
    team.naming.append(_naming("setup/gone", "Redis is gone."))
    team.full = full
    assert bool(await _named()) is marked


async def test_a_name_known_to_be_general_costs_no_statement(team: Team) -> None:
    """Fails when each read of a memory with a common name confirms a mark it cannot take."""
    team.full = True
    assert await _named() == [] and team.sent
    team.sent.clear()
    assert await _named() == []
    assert team.sent == []


async def test_two_forms_of_one_word_are_counted_apart(
    team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer about `black`, a word in backticks, stands for Black, which
    other statements count."""
    team.write("decisions/theme", "The theme is `black`.")
    team.write("decisions/format", "Format the code with Black.")
    team.write(NOTE, "Run `black` first.", "semantic")
    team.write("decisions/theme", "The theme is drawn in Figma.")
    team.write("decisions/format", "Format the code with Ruff.")

    async def rows_naming(_org: str, _ns: str, name: Any, **_: Any) -> Any:
        return [], name.needs == "cap"

    monkeypatch.setattr(store, "rows_naming", rows_naming)
    (mark,) = (await _marks("Run `black` first.")).marks
    assert mark.memory_key == "decisions/theme"


async def test_the_newest_of_many_decisions_that_dropped_one_name_are_confirmed(
    team: Team, monkeypatch: pytest.MonkeyPatch, degraded: list
) -> None:
    """Fails when a name that many decisions dropped is looked for once a decision, or all of
    them are confirmed in one slice, which then always runs out."""
    looked_for: list[str] = []
    confirmed: list[int] = []

    def named(text: str, name: Any) -> str:
        looked_for.append(name.key)
        return replaced_names.named(text, name)

    async def still_changed(org: str, asks: Any, **more: Any) -> Any:
        confirmed.append(len(asks))
        return await still(org, asks, **more)

    still = upstream.still_changed
    monkeypatch.setattr(names_replaced, "named", named)
    monkeypatch.setattr(upstream, "still_changed", still_changed)
    many = names_replaced.CANDIDATES_MAX + 5
    for i in range(many):
        team.write(f"decisions/{i}", f"Part {i} is cached in Redis.")
        team.write(f"decisions/{i}", f"Part {i} is cached in Postgres.")
    marks = await _marks()
    assert [mark.memory_key for mark in marks.marks] == [
        f"decisions/{many - i}" for i in range(1, names_replaced.SHOWN_MAX + 1)
    ]
    assert marks.more == names_replaced.CANDIDATES_MAX - names_replaced.SHOWN_MAX
    assert (looked_for, confirmed) == (["redis"], [names_replaced.CANDIDATES_MAX])
    assert degraded == []


@pytest.mark.parametrize(
    "row", [{"memory_type": "episodic"}, {"stage": "undecided"}, {"dated": True}]
)
async def test_a_memory_no_decision_can_mark_waits_for_no_list(
    team: Team, degraded: list, row: dict[str, Any]
) -> None:
    noted = _noted()._replace(**row)
    assert await names_replaced.marks("o", [noted], scope=WHOLE_NAMESPACE, op=OP) == {}
    assert team.sent == [] and degraded == []


WHO = {"org": "o", "namespace": NS, "agent": "a"}


@pytest.mark.parametrize(
    "rewrite",
    [
        lambda: profile.handle_profile_append(
            ProfileAppendInput(**WHO, label="persona", addition="more")
        ),
        lambda: profile.handle_profile_replace(
            ProfileReplaceInput(**WHO, label="persona", old="a", new="b")
        ),
        lambda: procedure._load_procedure_value("o", NS, "a", "-", "-", "procedure_x"),
        lambda: correction_plan.exact_row(
            WHO, {"agent": "a", "user_id": "-", "session_id": "-", "memory_key": "procedure_x"}
        ),
    ],
    ids=["append", "replace", "procedure", "correction"],
)
async def test_a_read_that_serves_no_reader_asks_for_no_marks(
    monkeypatch: pytest.MonkeyPatch, rewrite: Any
) -> None:
    """Fails when a write waits for marks it drops."""

    class ReadError(Exception):
        pass

    async def handle_memory_get(input: Any) -> Any:
        assert not handlers._serves_names(input)
        raise ReadError

    monkeypatch.setattr(handlers, "handle_memory_get", handle_memory_get)
    with pytest.raises(ReadError):
        await rewrite()


RATE_LIMITS = "Rate limit counters are in Redis."


@pytest.mark.parametrize(
    ("other", "marked"),
    [
        ({}, False),
        ({"minute": 1}, True),  # older than the replacement
        ({"memory_type": "semantic"}, True),  # no decision
        ({"memory_type": "semantic", "tags": ("constraint",)}, False),
        ({"tags": ("decision:proposed",)}, True),
        ({"tags": ("set-aside:scope",)}, True),
        ({"tags": ("repo:aaaaaaaaaa",)}, False),
        ({"tags": ("repo:bbbbbbbbbb",)}, True),  # another repository's
        ({"text": "Decided Sessions live in Postgres. Rejected: Redis."}, True),
        ({"key": NOTE}, True),  # the memory itself
    ],
)
async def test_a_name_another_later_decision_still_uses_marks_nothing(
    team: Team, other: dict[str, Any], marked: bool
) -> None:
    team.naming = [_naming(**{"key": "decisions/limits", "text": RATE_LIMITS, "minute": 9} | other)]
    row = _noted()._replace(tags=["repo:aaaaaaaaaa"])
    found = await names_replaced.marks("o", [row], scope=WHOLE_NAMESPACE, op=OP)
    assert bool(found) is marked


SHADOW = shadow_of(NS)
QUEUE = "decisions/job-queue"
# The label set of the shadow rows the request reads, and of those it does not.
READ_SET, HIDDEN_SET = 7, 8


@pytest.fixture
def labelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loader whose scope of a namespace reads label set `READ_SET` of its shadow, as the
    loader builds one: a reserved name, a shadow among them, has no shadow of its own."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        readable = [t for t in targets or () if not is_reserved_name(t)]
        return LabelScope(targets=targets, shadows={shadow_of(t): (READ_SET,) for t in readable})

    monkeypatch.setattr(label_scope, "_loader", load)


def _labelled_noted(text: str = EXPORT) -> names_replaced.Noted:
    """`NOTE` as a read serves it from the shadow, where a labelled write stored it."""
    return _noted(text)._replace(ref=upstream.RowRef(SHADOW, *_id(NOTE)))


async def test_a_labelled_memory_is_marked_by_its_targets_decisions_under_its_scope(
    team: Team, labelled: None
) -> None:
    """A memory stored in the derived shadow under a label set the request reads names what
    a decision of the target dropped (`REDIS_URL`), and what a decision of the shadow under
    a set the request does not read dropped (`RABBITMQ_URL`). Fails when the memory is
    marked by a list of the shadow confirmed under the shadow's own scope: the list holds
    every decision of the shadow, whatever its label set, and a scope whose target is the
    shadow holds none of its sets, so it reads every row of it. The hidden decision would
    mark the memory with its key, writer and id. The memory is marked as one of its target,
    by the target's decisions confirmed under the target's scope, and no statement names the
    shadow."""
    team.stored[NOTE] = (SHADOW, READ_SET)
    team.stored[QUEUE] = (SHADOW, HIDDEN_SET)
    team.write(QUEUE, "Jobs run on RabbitMQ.")
    team.write(QUEUE, "Jobs run on Kafka.")
    row = _labelled_noted("Export `REDIS_URL` and `RABBITMQ_URL` before the tests.")
    found = await names_replaced.marks("o", [row], scope=WHOLE_NAMESPACE, op=OP)
    marked = found.get(row.ref, names_replaced.RowMarks()).marks
    assert [(mark.name, mark.namespace, mark.memory_key) for mark in marked] == [
        ("REDIS_URL", NS, STORE)
    ]
    assert SHADOW not in team.names


async def test_a_labelled_memory_linked_to_the_decision_takes_no_mark(
    team: Team, labelled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the edges a confirmation reads leave out a memory stored in the shadow: an
    edge is stored under the namespace its call names, the target, so a memory linked to
    the decision, which has its upstream note, would take a mark too."""
    team.stored[NOTE] = (SHADOW, READ_SET)

    async def counted_edges(_org: str, ns: str, keys: Any, **_: Any) -> list[Edge]:
        return [Edge(NOTE, STORE, "depends_on", T0)] if ns == NS and NOTE in keys else []

    monkeypatch.setattr(operator_edges, "counted_edges", counted_edges)
    row = _labelled_noted()
    assert await names_replaced.marks("o", [row], scope=WHOLE_NAMESPACE, op=OP) == {}
    monkeypatch.setattr(operator_edges, "counted_edges", team.counted_edges)
    found = await names_replaced.marks("o", [row], scope=WHOLE_NAMESPACE, op=OP)
    assert [mark.memory_key for mark in found[row.ref].marks] == [STORE]


async def test_a_kept_version_and_the_shared_one_at_a_key_are_marked_apart(
    team: Team, labelled: None
) -> None:
    """A page that holds a key's shared version, stored in the target, and a person's kept
    version of it, stored in the shadow under the same identity, as `memory.search` serves
    a hit for each. Fails when the two are answered as one row of the target: one answer
    would mark both, the shared text with a name only the kept text uses, spelled as the
    kept text spells it, and a row that cannot be marked with the other's marks."""

    async def marked(*rows: names_replaced.Noted) -> dict[upstream.RowRef, list[str]]:
        found = await names_replaced.marks("o", rows, scope=WHOLE_NAMESPACE, op=OP)
        return {ref: [mark.name for mark in got.marks] for ref, got in found.items()}

    shared, kept = _noted("Start Redis before the tests."), _labelled_noted()
    assert shared.ref.memory_key == kept.ref.memory_key and shared.ref != kept.ref
    assert await marked(shared, kept) == {shared.ref: ["Redis"], kept.ref: ["REDIS_URL"]}
    plain = _noted("Run the tests.")
    assert await marked(plain, kept) == {kept.ref: ["REDIS_URL"]}
    floated = kept._replace(stage="undecided")
    assert await marked(shared, floated) == {shared.ref: ["Redis"]}
    assert SHADOW not in team.names


async def test_a_list_in_use_never_goes_cold(team: Team, clock: Clock) -> None:
    assert await _named() == [("REDIS_URL", "Redis")]
    for _ in range(3 * int(names_replaced.KEEP_S / names_replaced.REFRESH_S)):
        await _refreshed(clock)
        assert _held() == {"redis"}


async def test_a_build_reads_as_the_org_s_own_and_not_the_reader_s(
    team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every reader of the namespace shares its list, so the build's statements carry their
    own tag, the org's quota key and the org's tenant key, and the reader keeps its own.
    Fails when the build counts under the `-` tenant key: the builds of every org would
    then share the slots the tenant reserve leaves one key."""
    from server.core import ch, tenant_pool

    seen: list[tuple[str, str, str]] = []
    replaced_rows = team.replaced_rows

    async def noted(org: str, ns: str, *, limit: int) -> list[store.ReplacedRow]:
        seen.append((ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()))
        return await replaced_rows(org, ns, limit=limit)

    monkeypatch.setattr(store, "replaced_rows", noted)

    async def read() -> tuple[str, str, str]:
        ch.set_query_tag("memory.get req-1")
        ch.set_quota_key("o:alice")
        assert await _named() == [("REDIS_URL", "Redis")]
        return ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()

    assert await asyncio.create_task(read()) == ("memory.get req-1", "o:alice", "-")
    assert seen == [("memory.names_replaced", "o:", "o")]


async def test_a_refresh_that_fails_leaves_the_list_as_it_was(
    team: Team, clock: Clock, monkeypatch: pytest.MonkeyPatch, degraded: list
) -> None:
    async def fail(*_: Any, **__: Any) -> Any:
        team.sent.append("failed")
        raise RuntimeError("no store")

    await _marks()
    monkeypatch.setattr(store, "replaced_rows", fail)
    await _refreshed(clock)
    assert await _named() == [("REDIS_URL", "Redis")] and degraded == []
    # A namespace whose first list failed says so, and is not listed again at each read.
    names_replaced._LISTS.clear()
    team.sent.clear()
    assert await _named() == [] and await _named() == []
    assert team.sent == ["failed"] and degraded == [(OP, names_replaced.UNREAD)] * 2
    monkeypatch.setattr(store, "replaced_rows", team.replaced_rows)
    await _refreshed(clock)
    assert await _named() == [("REDIS_URL", "Redis")]


async def test_a_removed_version_is_judged_again(team: Team, clock: Clock) -> None:
    team.held.clear()
    for text in ("Sessions live in Kafka.", "Sessions live in Redis.", "Sessions live in Etcd."):
        team.write(STORE, text)
    await _marks()
    assert _held() == {"kafka", "redis"}
    team.sent.clear()
    await _refreshed(clock)
    assert team.sent == ["replaced_rows"]  # nothing moved, so nothing is judged
    del team.held[STORE][0]
    await _refreshed(clock)
    assert _held() == {"redis"}


async def test_a_superseded_decision_is_judged_again_with_its_successor(
    team: Team, clock: Clock
) -> None:
    """Fails when a decision that dropped no name at first stays so once the memory that
    superseded it says that the name is gone."""
    team.held.clear()
    team.write(STORE, "Sessions live in Redis.")
    team.write(NOTE, EXPORT, "semantic")
    team.write("decisions/table", "Sessions live in a table.")
    team.supersede(STORE, "decisions/table")
    assert await _named() == [] and _held() == set()
    team.write("decisions/table", "Sessions live in Postgres. Redis is gone.")
    await _refreshed(clock)
    assert await _named() == [("REDIS_URL", "Redis")]


async def test_a_successor_that_took_the_name_back_marks_nothing_before_a_refresh(
    team: Team,
) -> None:
    team.held.clear()
    team.write(STORE, "Sessions live in Redis.")
    team.write(NOTE, EXPORT, "semantic")
    team.write("facts/table", "Sessions live in Postgres.", "semantic")
    team.supersede(STORE, "facts/table")
    assert await _named() == [("REDIS_URL", "Redis")]
    team.write("facts/table", "Sessions live in Redis again.", "semantic")
    assert await _named() == []


@pytest.mark.parametrize("left", [{"tombstoned_at": T0}, {"status": "superseded"}])
@pytest.mark.parametrize("back", [{}, {"redacted_at": T0}], ids=["held", "redacted"])
async def test_a_departure_that_was_undone_dates_no_replacement(
    team: Team, left: dict[str, Any], back: dict[str, Any]
) -> None:
    """Fails when the mark names the day of the first departure, and a memory written after
    the decision came back carries none."""
    team.held.clear()
    team.write(STORE, "Sessions live in Redis.")
    team.write(STORE, "Sessions live in Redis.", **left)
    team.write(STORE, "Sessions live in Redis.", **back)
    team.write(NOTE, EXPORT, "semantic")
    team.write("decisions/table", "Sessions live in Postgres.")
    team.supersede(STORE, "decisions/table")
    (mark,) = (await _marks()).marks
    assert mark.changed_at == team.last(STORE)


async def test_a_kept_version_deleted_beside_the_shared_one_dates_the_shared_text_s_return(
    team: Team,
) -> None:
    """The decision's shared version names Redis, its holder's newer kept version beside
    it names Kafka, the holder deletes the kept version, and the shared row then drops
    Redis. Fails when the shared text's return at the delete is read by the delete's own
    version, which holds the kept text: Redis then reads as dropped when the kept version
    replaced it, before a memory written while Redis stood again."""
    team.held.clear()
    team.write(STORE, "Sessions live in Redis.", namespace=NS)
    team.write(STORE, "Sessions live in Kafka.", namespace=SHADOW)
    gone = team.last(STORE) + timedelta(seconds=30)
    team.write(STORE, "Sessions live in Kafka.", namespace=SHADOW, tombstoned_at=gone)
    team.write(NOTE, EXPORT, "semantic")
    team.write(STORE, "Sessions live in Postgres.", namespace=NS)
    (mark,) = (await _marks()).marks
    assert (mark.name, mark.changed_at) == ("REDIS_URL", team.last(STORE))


async def test_a_redaction_dates_no_replacement(team: Team) -> None:
    """Fails when the mark names the day of the redaction, and a memory confirmed between
    the replacement and the redaction is marked."""
    redacted = T0 + timedelta(days=1)
    team.held.clear()
    team.write(STORE, "Sessions live in Redis.")
    team.write(NOTE, EXPORT, "semantic")
    team.write(STORE, "", redacted_at=redacted)
    team.write(STORE, "Sessions live in Postgres.")
    (mark,) = (await _marks()).marks
    assert mark.changed_at == team.last(STORE)
    team.write(NOTE, EXPORT, "semantic", confirmed_at=team.last(STORE) + timedelta(minutes=1))
    assert await _named() == []


async def test_a_redaction_of_the_text_before_hides_no_replacement(team: Team) -> None:
    team.held.clear()
    team.write(STORE, "", redacted_at=T0 + timedelta(days=1))
    team.write(STORE, "Sessions live in Redis.")
    team.write(NOTE, EXPORT, "semantic")
    team.write(STORE, "Sessions live in Postgres.")
    assert await _named() == [("REDIS_URL", "Redis")]


async def test_an_erased_name_leaves_the_process_at_the_next_refresh(
    team: Team, clock: Clock
) -> None:
    await _marks()
    held = names_replaced._LISTS.get(KEY)
    assert held is not None and {name.key for name in held.uses} == {"redis"}
    await _refreshed(clock)
    held = names_replaced._LISTS.get(KEY)
    assert held is not None and {name.key for name in held.uses} == {"redis"}
    del team.held[STORE]
    await _refreshed(clock)
    held = names_replaced._LISTS.get(KEY)
    assert held is not None and (held.rows, held.by_probe, held.uses) == ({}, {}, {})


async def test_a_rejudge_keeps_the_marks_of_rows_it_has_not_reached(
    team: Team, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    team.write("decisions/queue", "Queues run on Kafka.")
    team.write("decisions/queue", "Queues run on Pulsar.")
    monkeypatch.setattr(names_replaced, "BUILD_SLICE", 1)
    monkeypatch.setattr(names_replaced, "REJUDGE_S", 2 * names_replaced.REFRESH_S)
    await _marks()
    assert _held() == {"kafka", "redis"}
    second, go = asyncio.Event(), asyncio.Event()
    reads: list[Any] = []

    async def read_versions(_org: str, _ns: str, asked: Any, **more: Any) -> Any:
        reads.append(asked)
        if len(reads) == 2:
            second.set()
            await go.wait()
        return await team.read_versions(_org, _ns, asked, **more)

    monkeypatch.setattr(past_time, "read_versions", read_versions)
    clock.now += names_replaced.REJUDGE_S + 1
    names_replaced.prepare(*KEY)
    await second.wait()
    assert _held() == {"kafka", "redis"}
    build = names_replaced._BUILDING.running(KEY)
    go.set()
    assert build is not None
    await build
    assert _held() == {"kafka", "redis"} and len(reads) == 2


async def test_the_cap_counts_only_replacements_that_dropped_a_name(
    team: Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a newer replacement that dropped no name takes a place under
    `REPLACEMENTS_MAX`, leaving out an older one that did."""
    team.write("decisions/queue", "Queues run on Pulsar.")
    team.write("decisions/queue", "Queues run on Pulsar with three partitions.")
    monkeypatch.setattr(names_replaced, "REPLACEMENTS_MAX", 1)
    assert await _named() == [("REDIS_URL", "Redis")]
    held = names_replaced._LISTS.get(KEY)
    assert held is not None and len(held.rows) == 2 and _held() == {"redis"}


async def test_a_slow_confirmation_marks_nothing_and_says_so(
    team: Team, monkeypatch: pytest.MonkeyPatch, degraded: list
) -> None:
    assert await _named() == [("REDIS_URL", "Redis")] and degraded == []
    monkeypatch.setattr(names_replaced, "SLICE_S", 0.01)
    monkeypatch.setattr(names_replaced.settings, "latency_budget_multiplier", 1.0)
    team.delay = 0.2
    assert await _named() == []
    assert degraded == [(OP, names_replaced.UNREAD)]


async def test_a_read_that_leaves_names_out_says_so_and_the_next_one_reads_them(
    team: Team, degraded: list
) -> None:
    """Fails when the names past the eight a read looks up are left out with no sign of it."""
    others = ("Kafka", "Grafana", "Jenkins", "Consul", "Nomad", "Vault", "Puppet", "Sentry")
    assert len(others) == names_replaced.NAMING_MAX
    for old in others:
        team.write(f"decisions/{old}", f"The team runs {old}. Alerts of {old} go to a channel.")
        team.write(f"decisions/{old}", "The team runs Pulsar.")
    text = " and ".join(f"{name.upper()}_URL" for name in ("Redis", *others)) + " are set in CI."
    shown = names_replaced.SHOWN_MAX
    assert (await _marks(text)).more == names_replaced.NAMING_MAX - shown
    assert degraded == [(OP, names_replaced.UNREAD)]
    assert (await _marks(text)).more == names_replaced.NAMING_MAX + 1 - shown
    assert degraded == [(OP, names_replaced.UNREAD)]
    assert team.sent.count("rows_naming") == names_replaced.NAMING_MAX + 1


async def test_a_text_that_cannot_be_read_leaves_out_its_own_mark_only(
    team: Team, monkeypatch: pytest.MonkeyPatch, degraded: list
) -> None:
    queue = "decisions/queue"
    team.write(queue, "Queues run on Kafka.")
    team.write(queue, "Queues run on Pulsar.")

    async def version_rows(org: str, ns: str, refs: Any, **_: Any) -> Any:
        return await team.version_rows(org, ns, [ref for ref in refs if ref[0][3] != queue])

    monkeypatch.setattr(upstream, "version_rows", version_rows)
    assert await _named("Set REDIS_URL and KAFKA_URL.") == [("REDIS_URL", "Redis")]
    assert degraded == [(OP, names_replaced.UNREAD)]


async def test_a_late_first_list_marks_nothing_and_answers_the_next_read(
    team: Team, monkeypatch: pytest.MonkeyPatch, degraded: list
) -> None:
    monkeypatch.setattr(names_replaced, "COLD_WAIT_S", 0.01)
    team.delay = 0.1
    assert await _named() == [] and degraded == [(OP, names_replaced.UNREAD)]
    build = names_replaced._BUILDING.running(KEY)
    assert build is not None
    await build
    team.delay = 0.0
    assert await _named() == [("REDIS_URL", "Redis")]


async def test_a_first_list_still_being_built_marks_by_what_it_holds_and_says_so(
    team: Team, monkeypatch: pytest.MonkeyPatch, degraded: list
) -> None:
    """Fails when a memory is read as naming nothing replaced before every decision was
    judged."""
    team.write("decisions/queue", "Queues run on Kafka.")
    team.write("decisions/queue", "Queues run on Pulsar.")
    monkeypatch.setattr(names_replaced, "BUILD_SLICE", 1)
    reached, go = asyncio.Event(), asyncio.Event()
    replacements = names_replaced._replacements

    async def second_waits(*asked: Any) -> Any:
        if _held() != {""}:
            reached.set()
            await go.wait()
        return await replacements(*asked)

    monkeypatch.setattr(names_replaced, "_replacements", second_waits)
    assert names_replaced.prepare(*KEY) is None
    await reached.wait()
    text = "Set REDIS_URL and KAFKA_URL."
    assert await _named(text) == [("KAFKA_URL", "Kafka")]
    assert degraded == [(OP, names_replaced.UNREAD)]
    go.set()
    build = names_replaced._BUILDING.running(KEY)
    assert build is not None
    await build
    assert await _named(text) == [("KAFKA_URL", "Kafka"), ("REDIS_URL", "Redis")]
    assert len(degraded) == 1


async def test_a_memory_shows_its_three_newest_marks_and_counts_the_rest(team: Team) -> None:
    for old, new in (("Kafka", "Pulsar"), ("Grafana", "Datadog"), ("Jenkins", "Buildkite")):
        key = f"decisions/{old}"
        team.write(key, f"The team runs {old}. Alerts of {old} go to a channel.")
        team.write(key, f"The team runs {new}.")
    marks = await _marks("REDIS_URL, KAFKA_URL, GRAFANA_URL and JENKINS_URL are set in CI.")
    assert [mark.about for mark in marks.marks] == ["Jenkins", "Grafana", "Kafka"]
    assert marks.more == 1


async def test_a_cut_list_is_counted(
    team: Team, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace with more replacements than a list holds loses the oldest
    with no sign of it, or each refresh judges rows the full list has no place for."""
    cut: list[int] = []
    monkeypatch.setattr(names_replaced.metrics, "record_names_replaced_cut", lambda: cut.append(1))
    team.write("decisions/queue", "Queues run on Kafka.")
    team.write("decisions/queue", "Queues run on Pulsar.")
    monkeypatch.setattr(names_replaced, "ROWS_READ", 2)  # as many as there are
    await _marks()
    assert _held() == {"kafka", "redis"} and cut == []
    names_replaced._LISTS.clear()
    monkeypatch.setattr(names_replaced, "ROWS_READ", 1)
    await _marks()
    assert _held() == {"kafka"} and cut == [1]
    names_replaced._LISTS.clear()
    monkeypatch.setattr(names_replaced, "ROWS_READ", 2)
    monkeypatch.setattr(names_replaced, "REPLACEMENTS_MAX", 1)
    await _marks()
    assert _held() == {"kafka"} and cut == [1, 1]
    team.sent.clear()
    await _refreshed(clock)
    assert team.sent == ["replaced_rows"]
    assert _held() == {"kafka"} and cut == [1, 1, 1]
