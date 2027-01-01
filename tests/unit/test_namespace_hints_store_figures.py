"""A bare decision key's namespace hints (`decision_targets.namespace_hints`): the
org-wide lookup of the namespaces holding an active record at the key
(`records.namespaces_holding`), the caller's reach check of each holder and the read of
the key's rows in each holder it reaches, under that holder's label scope. What that pass
reads follows active records at the key in namespaces the caller cannot reach, so it runs
apart from the request: none of its statements counts in `Server-Timing` or the request's
ledger row, it reads and fills copies of the request's memos and collection limits, and
its scopes note nothing on the run's record or in the per-item entry. What the checks and
reads of a namespace the hint names note for the caller stays the request's, and nothing
those of a holder it does not name note. Once it ends, the run's record takes what each
namespace a hint names rests on: each live row in the caller's read scope that named it,
with its label columns, and no removal of the records the lookup found it by.

A defect these fail on: a hint pass whose lookup, reach checks or reads count in the
request, so that its figures grow with active records at the key in a namespace the caller
cannot reach, under either memory authority; one that fills the request's memos (a gate
check, an item's collection) or its collection limits, so a later read of the request runs
fewer statements, or fails on a limits read that failed in the pass; one that notes a shadow
its scopes let in on the run's record; one that leaves off the run's record the label set or
a removal of a row that named a hint, or that notes the removals of the records at the key,
or a namespace it checked and did not name; one whose named holder's check could not be
verified and leaves the request unmarked, or whose unreachable holder's unread grant marks
it; one that leaves on the request what the check, the label scope or the read of a holder
it does not name noted (a check a repeat must pass, a platform grant, a degraded read, a
check that could not be verified); one whose failed lookup answers anything but the error;
one that fails the pass, or drops a namespace it names, for a failed read of a holder it
does not name; and one that logs such failures in more than one line a pass, with the
request's id, or where diagnostics are not public, or keeps as logged a holder its line does
not name.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, context, fail_closed, namespace_labels
from server.auth.jwt import AuthInfo
from server.core import grant_cache, label_scope, per_item_scope, pg, request_work
from server.core.diagnostics import private_work, public_log
from server.core.label_scope import ItemRef
from server.core.logging_config import request_id_var
from server.core.naming import shadow_of
from server.core.ttl_cache import clear_all
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.app import decision_mark_reads, item_check, source_access
from server.knowledge.store import mirrors as mirrors_repo
from server.memory.app import decision_targets
from server.memory.app.log_once import LogOnce
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.record_identity import KEY_HEX
from server.memory.store import pg_records, records
from server.memory.store.records import ScopedRow
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.operations.base import Role
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run, summarized
from tests.unit.not_public import NOT_PUBLIC, NotPublic, unfiltered_lines

# The caller reads NS, where the document is, and PEER; it cannot reach APART, whose name
# sorts first, so its check runs before PEER's.
ORG, NS, PEER, APART = "acme", "team", "peer", "apart"
# A namespace the caller reaches that holds no live row at the key in its scope.
OTHER = "other"
KEY = f"{SCHEMA_NAME}:" + "0" * KEY_HEX
SCHEMA_ID = "00000000-0000-0000-0000-0000000000aa"
MID = "00000000-0000-0000-0000-000000000001"
AUTH = AuthInfo(
    subject="user:ada",
    org=ORG,
    namespaces=(NS, PEER),
    roles=(Role.VIEWER,),
    is_service_account=False,
)

# One statement the request sends outside the hint pass.
_OWN = {"read_rows": 5, "read_bytes": 2048, "elapsed_ns": 2 * 10**6}
_OWN_TIMING = 'app;dur=9, handler;dur=8, ch;dur=2.0;desc="1 statement, 2 kB"'

# The statements the kept tables answer: the lookup's and the read of the key's rows.
_KEPT = re.compile(r"FROM loom\.memory(?:_records)? FINAL")


def _record(namespace: str, n: int, body: str = "{}", removals: tuple[str, ...] = ()) -> str:
    """An active record at KEY in `namespace`, its id the `n`th, carrying `removals`."""
    return (
        "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name, "
        "memory_key, record_json, status, reach_removed) VALUES "
        f"('00000000-0000-0000-0001-{n:012d}', '{ORG}', '{namespace}', '{SCHEMA_ID}', "
        f"'{SCHEMA_NAME}', '{KEY}', '{body}', 'active', {list(removals)})"
    )


def _decision_row(namespace: str, removals: tuple[str, ...] = ()) -> str:
    """The live decision row at KEY in `namespace`, carrying `removals`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, status, memory_type, reach_removed) VALUES "
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{KEY}', '{MID}', 'blue-green', 1, "
        f"'active', '{SCHEMA_NAME}', {list(removals)})"
    )


# What each world stores: the records at KEY in NS and PEER, and PEER's live row, the row
# and the record each carrying a removal the other does not; the second adds three active
# records at KEY in APART, each insert a part of its own, carrying a removal of their own.
HIDDEN = '{"outcome": "' + "h" * 4000 + '"}'
_PEER_ROWS = [
    _record(NS, 1),
    _record(PEER, 2, removals=("ops#1:default_label",)),
    _decision_row(PEER, ("hr#2:public",)),
]
WORLDS = {
    "alone": _PEER_ROWS,
    "beside records it cannot reach": [
        *_PEER_ROWS,
        *(_record(APART, 10 + i, HIDDEN, ("fin#3:public",)) for i in range(3)),
    ],
}


class _LocalCH:
    """A ClickHouse client whose statements on the decision tables run on clickhouse-local
    over the database kept under `path`, each folded into the request as the client
    folds a statement's summary, with the rows and bytes it read; any other statement (a
    grant, directory or label state read) answers no row and folds one row of 100 bytes.
    Each takes 1 ms."""

    def __init__(self, path: Path) -> None:
        self.path = path

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        read, nbytes = 1, 100
        if _KEPT.search(sql):
            rows, summary = summarized((), sql, params, path=self.path)
            read, nbytes = summary["read_rows"], summary["read_bytes"]
        request_work.note_ch_summary({"read_rows": read, "read_bytes": nbytes, "elapsed_ns": 10**6})
        return rows

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any]:
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else {}

    async def insert(self, *_: Any, **__: Any) -> None:
        return None


@contextmanager
def _request(auth: AuthInfo = AUTH) -> Iterator[request_work.RequestWork]:
    """An HTTP request of `auth`'s and its bag, as the transports bind them, that sends one
    statement of its own first and collects what its handler serves (`bag.served`)."""
    context.set_current_auth(auth)
    try:
        with request_work.http_owner({}):
            bag = request_work.begin()
            with request_work.collect_served():
                request_work.note_ch_summary(dict(_OWN))
                yield bag
    finally:
        context.set_current_auth(None)


Hints = dict[str, tuple[str, ...]]


async def _hinted(
    may_read_ns: Callable[[str], Awaitable[bool]] | None = None,
) -> tuple[Hints, str, dict[str, str], request_work.Served | None]:
    """The hints of KEY for a document in NS in a request on cold caches, the request's
    `Server-Timing`, its ledger row's figures and what it noted on the run's record."""
    grant_cache.clear()
    clear_all()
    with _request() as bag:
        got = await decision_targets.namespace_hints(
            ORG,
            [KEY],
            home_ns=NS,
            may_read_ns=may_read_ns or decision_mark_reads.reads_namespace(ORG),
            scope=WHOLE_NAMESPACE,
        )
        header = server_timing_header(9, 8, narrowed=False)
    return got, header, request_work_columns(bag), bag.served


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.claim_cap
@pytest.mark.sharing_loads
@pytest.mark.label_state
async def test_records_at_the_key_the_caller_cannot_reach_count_in_no_figure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two worlds differ only by three active records at the key in APART. The lookup
    reads them, the real reach check of APART reads that namespace's grant rows, and the
    answer is PEER alone in both. The request's `Server-Timing` and its ledger row's
    figures are those of the one statement it sent itself, with those records or
    without them. The run's record takes PEER's live row, with the removal no record
    carries, and no removal of PEER's record or of APART's."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    got: dict[str, tuple[Hints, str, dict[str, str], request_work.Served | None]] = {}
    for case, rows in WORLDS.items():
        with tempfile.TemporaryDirectory() as path:
            run([ddl("memory_records"), ddl("memory"), *rows], "SELECT 1", path=Path(path))
            ch = _LocalCH(Path(path))
            monkeypatch.setattr(records, "_default_client", lambda ch=ch: ch)
            monkeypatch.setattr("server.core.ch.get_client", lambda ch=ch: ch)
            got[case] = await _hinted()
    alone, beside = got["alone"], got["beside records it cannot reach"]
    assert beside == alone
    assert alone[0] == {KEY: (PEER,)}
    assert alone[1] == _OWN_TIMING
    assert alone[2]["out_ch_statements"] == "1"
    assert alone[2]["out_ch_read_bytes"] == "2048"
    assert alone[3] == request_work.Served(aside={PEER}, removals={"hr#2"})


Holders = Callable[[list[str]], None]


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Holders:
    """The namespaces holding an active record at KEY, under either authority, read as one
    statement whose time grows with them; PEER's live row read as one statement."""

    def install(holders: list[str]) -> None:
        async def on_postgres(org: str, schema: str, key: str, *, limit: int) -> list[str]:
            request_work.note_pg_statement(float(len(holders)))
            return holders[:limit]

        async def on_clickhouse(org: str, key: str, *, limit: int, **_: Any) -> list[str]:
            if pg.enabled():
                return await pg_records.namespaces_holding(org, SCHEMA_NAME, key, limit=limit)
            n = len(holders)
            request_work.note_ch_summary(
                {"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": n * 10**6}
            )
            return holders[:limit]

        monkeypatch.setattr(pg_records, "namespaces_holding", on_postgres)
        monkeypatch.setattr(records, "namespaces_holding", on_clickhouse)

    async def rows(org: str, namespace: str, keys: list[str], **_: Any) -> Any:
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 10**6})
        return {k: [ScopedRow("-", "-", "human:ann", 1, True)] for k in keys}

    monkeypatch.setattr(records, "decision_rows_in_scope", rows)
    return install


async def _reaches(namespace: str) -> bool:
    """The caller's reach of `namespace`: one that is not NS or PEER is refused after a
    read of its grant rows, one statement."""
    if namespace in (NS, PEER):
        return True
    request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 10**6})
    return False


@pytest.mark.parametrize("on_postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_the_lookup_counts_in_no_store_part_under_either_authority(
    on_postgres: bool, held: Holders, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres the lookup is a Postgres statement whose time grows with the holders:
    the `pg` part, like the `ch` part, is the same with a holder the caller cannot reach."""
    monkeypatch.setattr(pg, "enabled", lambda: on_postgres)
    got = {}
    for case, holders in {"alone": [PEER, NS], "beside": [APART, PEER, NS]}.items():
        held(holders)
        got[case] = await _hinted(_reaches)
    assert got["beside"] == got["alone"]
    assert got["alone"][0] == {KEY: (PEER,)}
    assert got["alone"][1] == _OWN_TIMING
    assert "out_pg_statements" not in got["alone"][2]


async def test_the_pass_fills_no_memo_of_the_request(held: Holders) -> None:
    """A check of a holder keeps what it learns in a copy of the request's memo, so no
    later read of the request runs fewer statements for a holder the caller cannot
    reach."""
    held([APART, PEER, NS])

    async def remembers(namespace: str) -> bool:
        request_work.memo("test.reach")[namespace] = True
        return namespace == PEER

    with _request():
        got = await decision_targets.namespace_hints(
            ORG, [KEY], home_ns=NS, may_read_ns=remembers, scope=WHOLE_NAMESPACE
        )
        assert got == {KEY: (PEER,)}
        assert request_work.memo("test.reach") == {}


async def test_a_check_a_reached_holders_read_could_not_verify_marks_the_request(
    held: Holders, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read of PEER's rows, a holder the caller reaches and the hint names, takes PEER's
    label scope, whose build could not verify a check. Inside the pass that marks nothing,
    as private work hides the request's bag, so the request is marked answered unverified
    once the pass ends, as the read would mark it outside the pass. The hint stands on what
    the read answered."""
    held([APART, PEER, NS])

    async def rows(org: str, namespace: str, keys: list[str], **_: Any) -> Any:
        if namespace == PEER:
            fail_closed.note_answered_unverified()
        return {k: [ScopedRow("-", "-", "human:ann", 1, True)] for k in keys}

    monkeypatch.setattr(records, "decision_rows_in_scope", rows)
    with _request() as bag:
        got = await decision_targets.namespace_hints(
            ORG, [KEY], home_ns=NS, may_read_ns=_reaches, scope=WHOLE_NAMESPACE
        )
    assert got == {KEY: (PEER,)}
    assert bag.answered_unverified


async def test_a_holder_whose_grant_could_not_be_read_marks_nothing(
    held: Holders, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real reach check (`decision_mark_reads.reads_namespace`) of APART, a namespace
    the caller's token does not name, reads the caller's grant there, and that read
    fails. The check counts the grant as none and marks nothing, so the hint is PEER's, as
    with APART refused, and the request is not marked: the namespace is one the caller
    cannot reach."""
    held([APART, PEER, NS])
    asked: list[str] = []

    async def fails(org: str, namespace: str, spellings: list[str]) -> Role | None:
        asked.append(namespace)
        raise ConnectionError("grant rows unreachable")

    monkeypatch.setattr(authz, "read_grant_role", fails)
    with _request() as bag:
        got = await decision_targets.namespace_hints(
            ORG,
            [KEY],
            home_ns=NS,
            may_read_ns=decision_mark_reads.reads_namespace(ORG),
            scope=WHOLE_NAMESPACE,
        )
    assert asked == [APART]
    assert got == {KEY: (PEER,)}
    assert not bag.answered_unverified


async def test_a_failed_lookup_answers_its_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass names no namespace it could not read: the lookup's error is the answer,
    which a knowledge read turns into its generic hint, and the request counts the
    statements it sends after it again."""

    async def fails(*_: Any, **__: Any) -> list[str]:
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(records, "namespaces_holding", fails)
    with _request() as bag:
        with pytest.raises(RuntimeError, match="lookup failed"):
            await decision_targets.namespace_hints(
                ORG, [KEY], home_ns=NS, may_read_ns=_reaches, scope=WHOLE_NAMESPACE
            )
        request_work.note_ch_summary(dict(_OWN))
    assert bag.ch_statements == 2


# The namespace the label sets name, which the caller reads; the mirror of the items the
# sets carry, and the collection it copies.
GATE, MIRROR, COLLECTION = "hr", "acl-" + "a" * 24, "docs"
# The one label set of each shadow, (its id, its item set), naming GATE: PEER's shadow and
# NS's each hold one, and each carries a document of MIRROR.
_SETS = {shadow_of(PEER): (11, 111), shadow_of(NS): (21, 121)}
_ITEMS = {
    111: ItemRef(MIRROR, "https://docs.example.com/peer"),
    121: ItemRef(MIRROR, "https://docs.example.com/team"),
}
# An automatic `include_per_item: true` read, which the recall limit clamps, so a scope's
# item check reads its collection's limits.
_CLAMPED = per_item_scope.resolve(
    per_item_scope.CensusClass.READ,
    True,
    per_item_scope.RequestFacts(op="knowledge.get", transport="http", automatic=True),
)
LABELLED_AUTH = AuthInfo(
    subject="user:ada",
    org=ORG,
    namespaces=(NS, PEER, GATE),
    roles=(Role.VIEWER,),
    is_service_account=False,
)


class _Plan:
    """A mirror plan whose check admits each item it is asked about."""

    failed = unread = False

    async def check(self, docs: list[dict[str, Any]], *, chunks: bool) -> list[Any]:
        return [SimpleNamespace(document=d) for d in docs]


class _Labelled:
    """The reads of the labelled world, each a statement of one row, kept as (what, of
    what, whether it counted in the request); `fails` makes the limits read made inside
    private work fail, `limits` are the limits each collection stores, `platform` makes a
    platform grant admit the caller's check of GATE, `holders` are the namespaces the
    lookup answers, and `row` is the one row the read of the key's rows answers, None for
    none in the caller's read scope."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, bool]] = []
        self.fails = False
        self.limits: dict[str, dict[str, str]] = {}
        self.platform = False
        self.holders: tuple[str, ...] = (APART, PEER, NS)
        self.row: dict[str, Any] | None = {
            "memory_key": KEY,
            "user_id": "-",
            "session_id": "-",
            "actor": "human:ann",
            "version": 1,
            "live": 1,
            "namespace": PEER,
            "label_set_id": 0,
            "reach_removed": [],
        }

    def read(self, what: str, of: Any) -> bool:
        counted = request_work.current() is not None
        self.calls.append((what, of, counted))
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 10**6})
        return counted


class _LabelledCH:
    """The lookup answers APART, PEER and NS; the read of the key's rows the world's row
    (`_Labelled.row`)."""

    def __init__(self, world: _Labelled) -> None:
        self.world = world

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if "FROM loom.memory_records" in sql:
            self.world.read("holders", KEY)
            return [{"namespace": ns} for ns in self.world.holders]
        self.world.read("rows", KEY)
        return [] if self.world.row is None else [dict(self.world.row)]


@pytest.fixture
def labelled(monkeypatch: pytest.MonkeyPatch) -> _Labelled:
    """The real label scope loader (`namespace_labels.request_scope`) and the knowledge
    plane's item check (`item_check.check`) on cold caches, for a caller that reads NS,
    PEER and GATE. Each scope of NS or PEER checks GATE at the gate, loads its shadow's
    item set, reads the items' collection, plans their mirror and, under a clamp, reads
    the collection's limits."""
    world = _Labelled()

    async def read_sets(org: str, shadows: list[str]) -> list[dict[str, Any]]:
        world.read("sets", tuple(shadows))
        return [
            {
                "namespace": shadow,
                "label_set_id": _SETS[shadow][0],
                "input_namespaces": [f"{GATE}#0"],
                "item_set_id": _SETS[shadow][1],
                "item_count": 1,
            }
            for shadow in shadows
            if shadow in _SETS
        ]

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        world.read("items", tuple(ids))
        return [(i, _ITEMS[i].mirror, _ITEMS[i].source_uri) for i in ids]

    async def owners_of(keys: Any, **_: Any) -> dict[tuple[str, str], str]:
        world.read("collections", tuple(keys))
        return dict.fromkeys(keys, COLLECTION)

    async def facts(org: str, names: Any) -> dict[str, Any]:
        world.read("facts", tuple(sorted(names)))
        return {n: namespace_labels.NamespaceLabelFacts() for n in names}

    async def reach(org: str, namespace: str, *_: Any, **__: Any) -> bool:
        world.read("reach", namespace)
        if namespace == GATE and world.platform:
            request_work.note_platform_access(org, namespace)
        return namespace in (NS, PEER, GATE)

    async def reach_among(org: str, namespaces: Any, *_: Any) -> set[str]:
        return set(namespaces)

    async def open_requests(org: str, subject: str) -> list[Any]:
        world.read("requests", subject)
        return []

    async def prepare(org: str, namespaces: list[str], **_: Any) -> _Plan:
        world.read("plan", tuple(namespaces))
        return _Plan()

    async def limits(org: str, collections: Any, **_: Any) -> dict[str, dict[str, str]]:
        if not world.read("limits", tuple(collections)) and world.fails:
            raise ConnectionError("per-item limits unreachable")
        return world.limits

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    ch = _LabelledCH(world)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(records, "_default_client", lambda: ch)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(label_scope, "_item_check", item_check.check)
    monkeypatch.setattr(namespace_labels, "_read_sets", read_sets)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(mirrors_repo, "owners_of", owners_of)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "open_requests_for", open_requests)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(authz, "reach_among", reach_among)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(namespaces_repo, "per_item_limits", limits)
    return world


async def _read_after(world: _Labelled, *, hinted: bool) -> dict[str, Any]:
    """In a clamped request on cold caches, the hints of KEY for a document in NS when
    `hinted`, then a counted read of NS's label scope: the statements that read counted,
    the scope it took, what the request noted on the run's record, and the hints."""
    grant_cache.clear()
    clear_all()
    world.calls.clear()
    # As the transport binds a request's scope, so no read of an earlier call is taken.
    per_item_scope.bind(_CLAMPED)
    got: Hints = {}
    with _request(LABELLED_AUTH) as bag:
        if hinted:
            got = await decision_targets.namespace_hints(
                ORG,
                [KEY],
                home_ns=NS,
                may_read_ns=decision_mark_reads.reads_namespace(ORG),
                scope=WHOLE_NAMESPACE,
            )
        start = len(world.calls)
        scope = await label_scope.scope(ORG, [NS])
        after = [(what, of) for what, of, counted in world.calls[start:] if counted]
    return {"after": after, "scope": scope, "served": bag.served, "hints": got}


@pytest.mark.parametrize("fails", [False, True], ids=["", "limits fail in the pass"])
async def test_a_read_after_the_pass_reads_what_it_reads_with_no_pass(
    fails: bool, labelled: _Labelled
) -> None:
    """The pass reaches PEER, whose scope checks GATE at the gate, loads PEER's item set,
    reads the items' collection, plans the mirror and reads the collection's limits, all
    apart from the request. The read of NS's scope after it then checks GATE, reads the
    collection, plans the mirror and reads the same collection's limits counted, as it
    does in a request that hints nothing: no gate check, collection or limits read of the
    pass's answers it. Where the pass's limits read failed, NS's read reads them again
    and takes the same scope. Nothing the pass's scopes let in is noted on the run's
    record: it takes PEER, which the hint names for its row there, and nothing more."""
    labelled.fails = fails
    alone = await _read_after(labelled, hinted=False)
    beside = await _read_after(labelled, hinted=True)
    pass_reads = [(w, of) for w, of, counted in labelled.calls if not counted]
    assert beside["hints"] == {KEY: (PEER,)}
    # The pass built PEER's scope, its limits read among it, uncounted.
    assert {("reach", GATE), ("items", (111,)), ("limits", (COLLECTION,))} <= set(pass_reads)
    assert ("limits", (COLLECTION,)) in alone["after"]
    assert beside["after"] == alone["after"]
    assert beside["scope"] == alone["scope"]
    assert beside["served"].aside == {PEER}
    assert dataclasses.replace(beside["served"], aside=set()) == alone["served"]


async def test_a_hint_a_shadow_row_named_notes_its_set_on_the_runs_record(
    labelled: _Labelled,
) -> None:
    """PEER's one live row at the key in the caller's scope is a row of PEER's derived
    shadow, of label set 11, which the caller reads: the hint names PEER for it. The
    run's record takes PEER and that set, as a read of the row notes it, so a write of the
    run that follows carries the label the answer rests on; what the pass's scopes let in
    adds nothing more."""
    assert labelled.row is not None
    labelled.row |= {"namespace": shadow_of(PEER), "label_set_id": _SETS[shadow_of(PEER)][0]}
    alone = await _read_after(labelled, hinted=False)
    beside = await _read_after(labelled, hinted=True)
    served = beside["served"]
    assert beside["hints"] == {KEY: (PEER,)}
    assert served.label_sets == {(shadow_of(PEER), 11)}
    assert served.aside == {PEER}
    assert dataclasses.replace(served, label_sets=set(), aside=set()) == alone["served"]


async def test_a_namespace_checked_and_not_named_notes_nothing(
    held: Holders,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller cannot reach APART; OTHER's one row at the key in its scope is a derived
    shadow's that is not live, so the hint names PEER alone, for its live shadow row of
    set 11. The run's record takes that row's set and removal, its target PEER: nothing
    of APART or OTHER, which the answer does not rest on, and nothing of PEER's row that
    is not live."""
    held([APART, OTHER, PEER, NS])
    found = {
        OTHER: [
            ScopedRow(
                "-", "-", "human:ann", 1, False, shadow_of(OTHER), 31, ("ops#1:default_label",)
            )
        ],
        PEER: [
            ScopedRow("-", "-", "human:ann", 2, True, shadow_of(PEER), 11, ("hr#2:public",)),
            ScopedRow("B", "-", "human:bob", 1, False, PEER, 0, ("legal#1:public",)),
        ],
    }

    async def rows(org: str, namespace: str, keys: list[str], **_: Any) -> Any:
        return {k: found[namespace] for k in keys if namespace in found}

    async def reaches(namespace: str) -> bool:
        return namespace != APART

    monkeypatch.setattr(records, "decision_rows_in_scope", rows)
    with _request() as bag:
        got = await decision_targets.namespace_hints(
            ORG, [KEY], home_ns=NS, may_read_ns=reaches, scope=WHOLE_NAMESPACE
        )
    assert got == {KEY: (PEER,)}
    assert bag.served == request_work.Served(
        aside={PEER}, label_sets={(shadow_of(PEER), 11)}, removals={"hr#2"}
    )


async def _noted(world: _Labelled, *, holders: tuple[str, ...], takes_peer: bool) -> Any:
    """In a clamped request on cold caches whose answer counts what it leaves out, the
    hints of KEY for a document in NS when the lookup answers `holders`, and with
    `takes_peer` a read of PEER's label scope by the request itself after them: the hints,
    the answer's `include_per_item` entry, what the run's record took and the platform
    grants the call noted."""
    grant_cache.clear()
    clear_all()
    world.calls.clear()
    world.holders = holders
    per_item_scope.bind(_CLAMPED)
    with _request(LABELLED_AUTH) as bag:
        per_item_scope.note_left_out()
        got = await decision_targets.namespace_hints(
            ORG,
            [KEY],
            home_ns=NS,
            may_read_ns=decision_mark_reads.reads_namespace(ORG),
            scope=WHOLE_NAMESPACE,
        )
        if takes_peer:
            await label_scope.scope(ORG, [PEER])
        entry = per_item_scope.applied_entry()
    return got, entry, bag.served, set(bag.platform_access)


async def test_a_holder_whose_row_the_caller_cannot_read_notes_nothing_its_scope_noted(
    labelled: _Labelled,
) -> None:
    """PEER, which the caller reaches, holds an active record at the key, and its one row
    there lies outside the caller's read scope, so the hint names nothing. The pass takes
    PEER's label scope: the recall limit leaves PEER's document out of it, and a platform
    grant admitted its check of GATE. The answer's `include_per_item` entry, the run's
    record and the call's platform grants are the same as with no record at PEER, while a
    read of PEER's scope by the request itself notes the document, the limit and the
    grant."""
    labelled.limits = {COLLECTION: {per_item_scope.RECALL_LIMIT: "off"}}
    labelled.platform, labelled.row = True, None
    beside = await _noted(labelled, holders=(APART, PEER, NS), takes_peer=False)
    assert ("limits", (COLLECTION,)) in [(w, of) for w, of, counted in labelled.calls]
    alone = await _noted(labelled, holders=(APART, NS), takes_peer=False)
    taken = await _noted(labelled, holders=(APART, NS), takes_peer=True)
    assert beside == alone
    assert alone[0] == {KEY: ()}
    assert (taken[1].left_out, taken[1].setting) == (1, per_item_scope.RECALL_LIMIT)
    assert (taken[1] != alone[1], taken[3] - alone[3]) == (True, {(ORG, GATE)})


async def test_a_holder_the_hint_does_not_name_leaves_no_note_on_the_request(
    held: Holders, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each check the caller passes notes a handler check and a platform grant, and each
    read of a holder's rows notes a degradation and a platform grant of its own. OTHER,
    which the caller reaches, holds an active record at the key and no row in the
    caller's read scope, and its read could not verify a check. The request keeps the
    notes of PEER, which the hint names, and none of OTHER's: the same as with no record
    at OTHER. It is not marked answered unverified."""

    async def reaches(namespace: str) -> bool:
        if namespace == APART:
            return False
        request_work.note_handler_check(ORG, namespace, "viewer", 1)
        request_work.note_platform_access(ORG, namespace)
        return True

    async def rows(org: str, namespace: str, keys: list[str], **_: Any) -> Any:
        request_work.note_platform_access(ORG, f"gate-of-{namespace}")
        degradations.partial("labels", f"read_{namespace}")
        if namespace == OTHER:
            fail_closed.note_answered_unverified()
            return {}
        return {k: [ScopedRow("-", "-", "human:ann", 1, True)] for k in keys}

    got = {}
    for case, holders in {"alone": [APART, PEER, NS], "beside": [APART, OTHER, PEER, NS]}.items():
        held(holders)
        monkeypatch.setattr(records, "decision_rows_in_scope", rows)
        degradations.begin()
        with _request() as bag, request_work.handler_checks_noted():
            hints = await decision_targets.namespace_hints(
                ORG, [KEY], home_ns=NS, may_read_ns=reaches, scope=WHOLE_NAMESPACE
            )
            got[case] = (
                hints,
                request_work.handler_checks(),
                set(bag.platform_access),
                degradations.current(),
                bag.answered_unverified,
            )
    assert got["beside"] == got["alone"]
    hints, checks, platform, degraded, unverified = got["alone"]
    assert (hints, checks, unverified) == ({KEY: (PEER,)}, {(ORG, PEER): ("viewer", 1)}, False)
    assert platform == {(ORG, PEER), (ORG, f"gate-of-{PEER}")}
    assert degraded and all(f"read_{PEER}" in note for note in degraded)


class _Logged(logging.Handler):
    """The message of each record of `decision_targets` a handler of the root logger takes,
    with the request id bound when it was written; it filters records as the server's
    handlers do (`public_log`)."""

    def __init__(self) -> None:
        super().__init__()
        self.addFilter(public_log)
        self.seen: list[tuple[str, str | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == decision_targets.log.name:
            self.seen.append((record.getMessage(), request_id_var.get()))


@contextmanager
def _root_logged() -> Iterator[_Logged]:
    logged = _Logged()
    logging.getLogger().addHandler(logged)
    try:
        yield logged
    finally:
        logging.getLogger().removeHandler(logged)


@dataclasses.dataclass
class _Failing:
    """The holders whose rows read fails, and whether PEER's fails past its first read
    since `peer_reads` was last zero."""

    holders: set[str] = dataclasses.field(default_factory=set)
    peer_again: bool = False
    peer_reads: int = 0


@pytest.fixture
def failing(monkeypatch: pytest.MonkeyPatch) -> _Failing:
    """Rows reads that fail as `_Failing` says; each other holder the caller reaches holds a
    live row at the key. The walk's failures are logged as if no line had been before."""
    fails = _Failing()

    async def rows(org: str, namespace: str, keys: list[str], **_: Any) -> Any:
        if namespace == PEER:
            fails.peer_reads += 1
        if namespace in fails.holders or (
            namespace == PEER and fails.peer_again and fails.peer_reads > 1
        ):
            raise ConnectionError("rows unreachable")
        return {k: [ScopedRow("-", "-", "human:ann", 1, True)] for k in keys}

    monkeypatch.setattr(records, "decision_rows_in_scope", rows)
    monkeypatch.setattr(decision_targets, "_UNREAD_LOGGED", LogOnce())
    return fails


async def _failing_hints(not_public: NotPublic | None = None) -> Hints:
    """The hints of KEY for a document in NS, in a request whose id is bound, under private
    work or in a request a mirror marked when `not_public` says so."""
    token = request_id_var.set("req-1")
    try:
        with _request():
            if not_public == "mirror_marked_owner":
                assert request_work.mark_mirrored()
            with private_work() if not_public == "private_work" else nullcontext():
                return await decision_targets.namespace_hints(
                    ORG, [KEY], home_ns=NS, may_read_ns=_not_apart, scope=WHOLE_NAMESPACE
                )
    finally:
        request_id_var.reset(token)


async def _not_apart(namespace: str) -> bool:
    return namespace != APART


async def test_a_holder_whose_read_fails_in_the_walk_is_left_out(
    held: Holders, failing: _Failing
) -> None:
    """OTHER, which the caller reaches, holds an active record at the key, and the walk's
    read of its rows fails. The hint names PEER, as with no record at OTHER. When the read
    of PEER, which the walk named, fails as the pass reads it again, the pass fails."""
    failing.holders.add(OTHER)
    got = {}
    for case, holders in {"alone": [APART, PEER, NS], "beside": [APART, OTHER, PEER, NS]}.items():
        held(holders)
        got[case] = await _failing_hints()
    assert got["beside"] == got["alone"] == {KEY: (PEER,)}
    failing.peer_again, failing.peer_reads = True, 0
    with pytest.raises(ConnectionError, match="rows unreachable"):
        await _failing_hints()


async def test_the_walks_failed_reads_are_logged_in_one_line_with_no_request_id(
    held: Holders, failing: _Failing
) -> None:
    """The walk's reads of OTHER and OTHER_B fail. Once it ends, one line names both, with
    no request id although the request's is bound; the same failures in a later pass log
    no line."""
    other_b = f"{OTHER}-b"
    failing.holders.update({OTHER, other_b})
    held([APART, OTHER, other_b, PEER, NS])
    with _root_logged() as logged:
        first = await _failing_hints()
        seen = list(logged.seen)
        again = await _failing_hints()
    assert first == again == {KEY: (PEER,)}
    assert [(OTHER in m and other_b in m and "(2)" in m, rid) for m, rid in seen] == [(True, None)]
    assert logged.seen == seen


async def test_a_line_names_five_failed_holders_and_a_later_pass_the_next(
    held: Holders, failing: _Failing
) -> None:
    """The walk's reads of seven holders fail in each of three passes. Each line counts the
    seven; the first names five of them, the second the other two, and the third logs
    none: a holder is kept as logged only once a line names it."""
    many = [f"{OTHER}-{i}" for i in range(7)]
    failing.holders.update(many)
    held([APART, *many, PEER, NS])
    with _root_logged() as logged:
        for _ in range(3):
            assert await _failing_hints() == {KEY: (PEER,)}
    named = [[ns for ns in many if f"{ns} (" in m] for m, _ in logged.seen]
    assert named == [many[:5], many[5:]]
    assert all("(7)" in m and rid is None for m, rid in logged.seen)


@pytest.mark.parametrize("kind", NOT_PUBLIC)
async def test_a_walks_failed_read_is_not_logged_where_diagnostics_are_not_public(
    held: Holders, failing: _Failing, kind: NotPublic, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under private work, or in a request a mirror marked, where `public_log` drops every
    other line of the request, the walk's failed read of OTHER writes no line, and keeps
    no key: a later request whose diagnostics are public logs it."""
    failing.holders.add(OTHER)
    held([APART, OTHER, PEER, NS])
    lines = unfiltered_lines(monkeypatch, decision_targets.log)
    with _root_logged() as logged:
        hidden = await _failing_hints(kind)
        seen, written = list(logged.seen), list(lines)
        await _failing_hints()
    assert hidden == {KEY: (PEER,)}
    assert (seen, written) == ([], [])
    assert [OTHER in m for m, _ in logged.seen] == [True]
