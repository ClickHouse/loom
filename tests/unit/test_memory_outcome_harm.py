"""memory.outcome / memory.outcome_run under a negative outcome emit `harm`:
the caller relied on the row and the work ended badly. memory.outcome judges the
memory itself, so it emits `misled` too.
Handlers run against a scripted fake ClickHouse; usage events are captured at
`memory_repo.record_usage_event`."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_OID, uuid5

import pytest

from server.memory.api.models_temporal import MemoryOutcomeInput, MemoryOutcomeRunInput
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl


class _FakeCH:
    def __init__(self) -> None:
        self.one: list[dict[str, Any] | None] = []
        self.all: list[list[dict[str, Any]]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql, params=None):
        return self.one.pop(0) if self.one else None

    async def query_all(self, sql, params=None):
        self.calls.append((sql, params or {}))
        return self.all.pop(0) if self.all else []

    async def insert(self, table, rows, settings=None):
        self.inserted.append((table, rows))


@pytest.fixture
def env(monkeypatch):
    import server.core.ch as ch_mod
    from server.memory import store as memory_repo

    fake = _FakeCH()
    events: list[dict[str, Any]] = []

    async def record(**kw):
        events.append(kw)

    async def get_by_id(memory_id, **kw):
        return SimpleNamespace(memory_id=memory_id, namespace="n", evidence_count=1)

    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(ch_mod, "get_client", lambda: fake)
    return fake, events


def test_outcome_run_negative_emits_one_harm_per_resolved_row(env) -> None:
    from server.memory.app.ops import handle_memory_outcome_run

    fake, events = env
    fake.all.append(
        [
            {"memory_id": "id-a", "memory_key": "k1", "namespace": "n"},
            {"memory_id": "id-b", "memory_key": "k2", "namespace": "n"},
        ]
    )
    out = asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(
                org="o",
                namespace="n",
                outcome="negative",
                memory_keys=["k1", "k2", "missing"],
                weight=2,
            )
        )
    )
    assert out.applied == 2 and out.keys_matched == 3
    assert [(e["memory_id"], e["event_type"], e["event_count"]) for e in events] == [
        ("id-a", "harm", 2),
        ("id-b", "harm", 2),
    ]


def test_outcome_run_positive_and_used_are_unchanged(env) -> None:
    from server.memory.app.ops import handle_memory_outcome_run

    fake, events = env
    fake.all.append([{"memory_id": "id-a", "memory_key": "k1", "namespace": "n"}])
    asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(org="o", namespace="n", outcome="positive", memory_keys=["k1"])
        )
    )
    fake.all.append([{"memory_id": "id-a", "memory_key": "k1", "namespace": "n"}])
    asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(org="o", namespace="n", outcome="used", memory_keys=["k1"])
        )
    )
    assert [e["event_type"] for e in events] == ["evidence", "used"]


def test_outcome_negative_by_id_emits_harm_and_keeps_the_quarantine_gate_off(
    env, monkeypatch
) -> None:
    from server.memory.app.ops import handle_memory_outcome
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_negative_demote_threshold", 0)
    fake, events = env
    fake.one.append({"evidence_count": 1})  # the read-back after the write
    out = asyncio.run(
        handle_memory_outcome(
            MemoryOutcomeInput(
                org="o",
                namespace="n",
                memory_id="id-a",
                outcome="negative",
                weight=1,
            )
        )
    )
    assert out.recorded and not out.quarantined
    assert [(e["memory_id"], e["event_type"]) for e in events] == [
        ("id-a", "harm"),
        ("id-a", "misled"),
    ]
    # the `rejection` counter is the quarantine gate and stays off at threshold 0
    assert fake.inserted == []


# ---- the audit rows that name the memory ----------------------------------------------

_REMOVAL = "finance#0:default_label"
# The label of a row of `n` that carries a removal, as `audit_label.label_of` names it.
_LABEL = {"namespace": "n", "input_namespaces": [], "label_set_id": 0, "reach_removed": [_REMOVAL]}


def _stored(event: str, inp: Any) -> dict[str, Any]:
    """The subject the transport's audit row of the call stores, through the funnel."""
    from server.observability.audit import audit_row, input_subject

    return dict(json.loads(audit_row(event, "o", "n", "a", input_subject(inp))["subject"]))


def test_an_outcome_names_a_memory_carrying_a_removal_only_to_its_readers(env, monkeypatch) -> None:
    """memory.outcome reads the row and writes usage events alone: the store's read by id
    notes the row, so the transport's audit row of the call carries its label; a plain
    row's carries none."""
    from server.core import request_work
    from server.memory import store as memory_repo
    from server.memory.app.ops import handle_memory_outcome
    from server.memory.store import reads

    fake, _ = env
    monkeypatch.setattr(memory_repo, "get_by_id", reads.get_by_id)
    inp = MemoryOutcomeInput(org="o", namespace="n", memory_id="id-a", outcome="positive")
    for removal, label in (([_REMOVAL], [_LABEL]), ([], None)):

        async def row_by_id(memory_id, removal=removal, **kw):
            return SimpleNamespace(
                memory_id=memory_id,
                org="o",
                namespace="n",
                evidence_count=1,
                reach_removed=removal,
            )

        monkeypatch.setattr(reads, "_row_by_id", row_by_id)
        fake.one.append({"evidence_count": 2})  # the read-back after the write
        with request_work.bind(request_work.RequestWork()):
            assert asyncio.run(handle_memory_outcome(inp)).recorded
            stored = _stored("memory.outcome", inp)
        assert stored.get("row_labels") == label, stored


@pytest.mark.parametrize("admitted", [True, False], ids=["admitted", "left_out"])
def test_an_outcome_of_recalled_keys_names_a_memory_carrying_a_removal_only_to_its_readers(
    env, monkeypatch, admitted
) -> None:
    """memory.outcome_run notes each row it reads that the caller's label scope admits: an
    audit row that names the key of one carrying a removal carries its label, and one that
    names only a plain row's carries none. Each row the read returns is judged again, so
    a row the scope leaves out is noted for none: the caller's own audit row stays listed
    to it."""
    from server.core import label_scope, request_work
    from server.memory.app.ops import handle_memory_outcome_run

    async def load(org, targets):
        return label_scope.LabelScope(targets=targets, unheld={"n": (_REMOVAL,)})

    if not admitted:
        monkeypatch.setattr(label_scope, "_loader", load)
    fake, events = env
    fake.all.append(
        [
            {
                "memory_id": "id-a",
                "memory_key": "k1",
                "org": "o",
                "namespace": "n",
                "input_namespaces": [],
                "label_set_id": 0,
                "reach_removed": [_REMOVAL],
            },
            {
                "memory_id": "id-b",
                "memory_key": "k2",
                "org": "o",
                "namespace": "n",
                "input_namespaces": [],
                "label_set_id": 0,
                "reach_removed": [],
            },
        ]
    )
    both = MemoryOutcomeRunInput(
        org="o", namespace="n", outcome="positive", memory_keys=["k1", "k2"]
    )
    plain = both.model_copy(update={"memory_keys": ["k2"]})
    with request_work.bind(request_work.RequestWork()):
        assert asyncio.run(handle_memory_outcome_run(both)).applied == 2
        named, unnamed = _stored("memory.outcome_run", both), _stored("memory.outcome_run", plain)
    assert named.get("row_labels") == ([_LABEL] if admitted else None), named
    assert "row_labels" not in unnamed, unnamed


_ID_A = "00000000-0000-0000-0000-00000000000a"
_ID_B = "00000000-0000-0000-0000-00000000000b"


@pytest.mark.parametrize(
    ("removal", "labelled_org", "withheld"),
    [(True, False, True), (False, True, True), (False, False, False)],
    ids=["scope-reads-labels", "labelled-org", "plain-org"],
)
def test_an_outcome_of_recalled_keys_holds_its_store_figures_back_where_a_row_may_be_hidden(
    env, monkeypatch, removal, labelled_org, withheld
) -> None:
    """Fails when memory.outcome_run's read of the recalled rows (`_recalled_rows`) keeps
    the request's store figures in an org that may hold a row its caller is not served:
    the read prunes by the namespace name and judges after the merge, so its rows and bytes
    grow with a row at the key that the caller's labels leave out, and `Server-Timing` and
    the ledger row would tell that row from no row. Decided by the scope and the org before
    the read: a scope that reads a label column holds them back whatever the org check
    answers, and otherwise an org that holds no labelled row keeps its figures."""
    from server.core import label_scope, request_work
    from server.memory.app.ops import handle_memory_outcome_run

    async def load(org, targets):
        unheld = {"n": (_REMOVAL,)} if removal else {}
        return label_scope.LabelScope(targets=tuple(targets), unheld=unheld)

    async def possible(org: str) -> bool:
        return labelled_org

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    fake, _ = env
    fake.all.append([{"memory_id": "id-a", "memory_key": "k1", "namespace": "n"}])
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        out = asyncio.run(
            handle_memory_outcome_run(
                MemoryOutcomeRunInput(
                    org="o", namespace="n", outcome="positive", memory_keys=["k1"]
                )
            )
        )
    assert out.applied == 1
    assert bag.store_parts_withheld is withheld


def test_an_outcome_of_a_runs_keys_credits_and_counts_only_what_the_caller_reads(
    env, monkeypatch
) -> None:
    """Fails when memory.outcome_run counts in `keys_matched` a key the run's trace lists
    that the caller's label scope does not serve, credits a row of a served key that no
    served hit came from, or reads the recalled rows beyond the namespace's own: a
    labelled row, stored in the derived shadow, would be credited and counted in
    `applied`. A key whose hits name no row of the namespace's own, a hit of the shadow or
    one an older build logged, can take no credit: it is neither judged nor counted."""
    from server.core import label_scope
    from server.memory import store as memory_repo
    from server.memory.app.ops import handle_memory_outcome_run
    from server.memory.store import HiddenKeys

    async def load(org, targets):
        return label_scope.LabelScope(targets=tuple(targets), shadows={"n~derived": (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    asked: list[list[Any]] = []

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> HiddenKeys:
        if keys:  # the store sends no statement for no key
            asked.append(sorted(keys))
        return HiddenKeys(set(), set(keys), {"k3": [{"memory_key": "k3"}]}, {("n", "k3"): True})

    async def rows_read(org: str, namespace: str, rows: Any, **_: Any) -> set[Any]:
        asked.append(sorted(rows))
        return {("n", _ID_A, "k1"), ("n~derived", _ID_B, "k2")} & set(rows)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "rows_read", rows_read)
    fake, events = env
    fake.all.append(  # the run's trace
        [
            {"memory_key": "k1", "row_namespace": "n", "row_id": _ID_A},
            {"memory_key": "k2", "row_namespace": "n~derived", "row_id": _ID_B},
            {"memory_key": "k3", "row_namespace": "", "row_id": ""},
            {"memory_key": "secret", "row_namespace": "n~derived", "row_id": _ID_B},
        ]
    )
    fake.all.append([{"memory_id": _ID_A, "memory_key": "k1", "namespace": "n"}])
    out = asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(org="o", namespace="n", outcome="positive", run_id="r1")
        )
    )
    assert (out.applied, out.keys_matched) == (1, 1)
    assert asked == [[("n", _ID_A, "k1")]]
    sql, params = fake.calls[-1]
    # The shadow is named nowhere in the read: its rows take no credit, and only the row
    # the served hit of the namespace's own came from is read.
    assert "n~derived" not in repr(params) and params["keys"] == ["k1"]
    assert params["ids"] == [_ID_A] and "memory.memory_id IN {ids:Array(UUID)}" in sql
    assert [(e["memory_id"], e["namespace"]) for e in events] == [(_ID_A, "n")]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_recalled_rows_are_the_namespaces_own_that_the_caller_reads(monkeypatch) -> None:
    """Run against the table. Fails when the rows an outcome is recorded for take in a
    labelled row of the derived shadow, which the caller reads but whose credit, recorded
    under the namespace named, the usage fold would never find, or a row of the namespace
    carrying a removal the caller does not hold."""
    from server.core import label_scope
    from server.memory.app.ops import _recalled_rows

    async def load(org, targets):
        return label_scope.LabelScope(
            targets=tuple(targets), shadows={"n~derived": (7,)}, unheld={"n": (_REMOVAL,)}
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    local = LocalCH(
        ddl("memory"),
        _memory_row("n", "k1", "00000000-0000-0000-0000-000000000001"),
        _memory_row("n~derived", "k1", "00000000-0000-0000-0000-000000000002", label_set_id=7),
        _memory_row("n", "k2", "00000000-0000-0000-0000-000000000003", removed=_REMOVAL),
    )
    inp = MemoryOutcomeRunInput(org="o", namespace="n", outcome="positive", run_id="r1")
    rows = asyncio.run(_recalled_rows(inp, ["k1", "k2"], local))
    assert [(r["memory_id"], r["namespace"]) for r in rows] == [
        ("00000000-0000-0000-0000-000000000001", "n")
    ]


def _memory_row(
    namespace: str, key: str, memory_id: str, *, label_set_id: int = 0, removed: str = ""
) -> str:
    entries = f"['{removed}']" if removed else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, value, version, label_set_id, reach_removed) VALUES ('o',"
        f" '{namespace}', 'a', '-', '-', '{key}', '{memory_id}', 'v', 1, {label_set_id},"
        f" {entries})"
    )


def _key_id(key: str) -> str:
    """The id of the row of the namespace a trace's hit at `key` came from."""
    return str(uuid5(NAMESPACE_OID, key))


def _paged_trace(
    fake: Any, monkeypatch: Any, keys: list[str], rows: dict[str, tuple[str, str]] | None = None
) -> list[tuple[str, int]]:
    """The run's trace lists `keys`, each a hit of the namespace's row `_key_id`, or of the
    (namespace, memory id) `rows` names for it: a read of it answers, in key order, at most
    its `lim` hits after its `after`, as the statement does; each read's `after` key and
    `lim` are kept."""
    answered = fake.query_all
    reads: list[tuple[str, int]] = []
    named = {k: (rows or {}).get(k, ("n", _key_id(k))) for k in keys}

    async def query_all(sql: str, params: dict[str, Any] | None = None) -> Any:
        if "loom.search_trace_log" not in sql:
            return await answered(sql, params)
        bound = params or {}
        assert "ORDER BY memory_key, row_namespace, row_id" in sql
        assert "(k, r.1, r.2) > ({after:String}, {after_ns:String}, {after_id:String})" in sql
        # The op holds no run row: no start bounds the read.
        assert "since" not in bound
        reads.append((bound["after"], bound["lim"]))
        after = (bound["after"], bound["after_ns"], bound["after_id"])
        later = sorted(h for h in {(k, *named[k]) for k in keys} if h > after)
        return [
            {"memory_key": k, "row_namespace": ns, "row_id": i}
            for k, ns, i in later[: bound["lim"]]
        ]

    monkeypatch.setattr(fake, "query_all", query_all)
    return reads


@pytest.mark.parametrize("paged", [False, True], ids=["one-hidden", "a-page-of-hidden"])
def test_an_outcome_of_a_runs_keys_cuts_them_after_it_leaves_out_hidden_ones(
    env, monkeypatch, paged
) -> None:
    """Fails when memory.outcome_run cuts the run's trace keys, to `max_keys` or to a read
    bound, before it leaves out the hidden ones: hidden keys that sort first take the
    places of keys the caller reads past them, which go uncredited. The hits are read a
    page at a time in key order, each page judged, until the cut is filled or the hits
    run out, and the rows the served hits came from take the outcome."""
    from server.memory import store as memory_repo
    from server.memory.app import key_holders
    from server.memory.app.ops import handle_memory_outcome_run

    async def rows_read(org: str, namespace: str, rows: Any, **_: Any) -> set[Any]:
        return {r for r in rows if not r[2].startswith("a")}

    monkeypatch.setattr(memory_repo, "rows_read", rows_read)
    fake, events = env
    # A page of hidden keys but 400: the first page serves 400 keys, short of the cut of
    # 500, so the next page is read.
    hidden = key_holders.TRACE_KEYS_PAGE - 400 if paged else 1
    secret = [f"a{i:05d}" for i in range(hidden)]
    shown = [f"b{i:04d}" for i in range(600)]
    reads = _paged_trace(fake, monkeypatch, secret + shown)
    fake.all.append(
        [{"memory_id": _key_id(k), "memory_key": k, "namespace": "n"} for k in shown[:500]]
    )
    out = asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(
                org="o", namespace="n", outcome="positive", run_id="r1", max_keys=500
            )
        )
    )
    assert (out.keys_matched, out.applied) == (500, 500)
    assert fake.calls[-1][1]["keys"] == shown[:500]
    assert fake.calls[-1][1]["ids"] == sorted(_key_id(k) for k in shown[:500])
    # A page short of the cut reads the next one, after its last key.
    page, ordered = key_holders.TRACE_KEYS_PAGE, sorted(secret + shown)
    pages = [("", page)] if len(ordered) < page else [("", page), (ordered[page - 1], page)]
    assert reads == pages


def test_an_outcome_of_a_run_whose_keys_are_all_hidden_counts_as_one_that_recalled_none(
    env, monkeypatch
) -> None:
    """Fails when memory.outcome_run counts more on its request for a run whose trace lists
    only keys hidden from the caller than for one whose trace lists none: the label scope,
    whose load on a cold cache reads the label settings and grants, is taken either way,
    and the keys' judgment is private work."""
    from server.core import label_scope, request_work
    from server.memory import store as memory_repo
    from server.memory.app.ops import handle_memory_outcome_run
    from server.memory.store import HiddenKeys

    def note() -> None:
        request_work.note_ch_summary({"read_rows": 10, "read_bytes": 100, "elapsed_ns": 1000})

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> HiddenKeys:
        note()
        return HiddenKeys(set(keys), set(keys), {})

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    fake, events = env
    counts = []
    for traced in ([], ["secret"]):
        loaded: set[Any] = set()

        async def load(org: str, targets: Any, loaded: set[Any] = loaded) -> Any:
            if targets not in loaded:  # the request's first load reads its cold cache
                loaded.add(targets)
                note()
            return label_scope.LabelScope(targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)
        _paged_trace(fake, monkeypatch, traced)
        bag = request_work.RequestWork()
        with request_work.bind(bag):
            out = asyncio.run(
                handle_memory_outcome_run(
                    MemoryOutcomeRunInput(org="o", namespace="n", outcome="positive", run_id="r1")
                )
            )
        assert out.keys_matched == 0
        counts.append((bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes))
    assert counts[0] == counts[1] == (1, 10, 100)
    assert events == []


@pytest.mark.parametrize("digest_row", [False, True], ids=["digest-alone", "digest-row"])
def test_an_outcome_of_a_runs_keys_gives_no_place_in_the_cut_to_a_hit_that_names_no_row(
    env, monkeypatch, digest_row
) -> None:
    """Fails when memory.outcome_run fills `max_keys` with trace keys no credit can reach:
    a chunk's, a current-state hit's (whose trace names the row it quotes), an entity
    summary's or a computed hit's, and a session digest's key no memory row stands behind,
    whose hit names no row. They sort before creditable keys such as `proc:b`, match no
    row, and would leave those uncredited and uncounted. A digest's key whose hit names a
    memory row the caller reads keeps its place and takes the credit."""
    from server.memory import store as memory_repo
    from server.memory.app.ops import handle_memory_outcome_run

    judged: list[Any] = []

    async def rows_read(org: str, namespace: str, rows: Any, **_: Any) -> set[Any]:
        judged.append(sorted(rows))
        return set(rows)

    monkeypatch.setattr(memory_repo, "rows_read", rows_read)
    fake, events = env
    digest_id = _key_id("summary:s1") if digest_row else ""
    rows = {
        "chunk:s1:0": ("n", ""),
        "derived_aggregate": ("", ""),
        "entity_summary:e": ("n", ""),
        "observation:proc:b": ("n", _key_id("proc:b")),
        "summary:s1": ("n", digest_id),
        "temporal_diff": ("", ""),
    }
    _paged_trace(fake, monkeypatch, [*rows, "proc:b"], rows)
    credited = [("proc:b", _key_id("proc:b"))] + ([("summary:s1", digest_id)] if digest_row else [])
    fake.all.append([{"memory_id": i, "memory_key": k, "namespace": "n"} for k, i in credited])
    out = asyncio.run(
        handle_memory_outcome_run(
            MemoryOutcomeRunInput(
                org="o", namespace="n", outcome="positive", run_id="r1", max_keys=2
            )
        )
    )
    keys = [k for k, _ in credited]
    assert fake.calls[-1][1]["keys"] == keys
    assert (out.keys_matched, out.applied) == (len(keys), len(keys))
    assert [e["memory_id"] for e in events] == [i for _, i in credited]
    # Only the hits that can take credit are judged, each by its row.
    assert judged == [sorted(("n", i, k) for k, i in credited)]


@pytest.fixture(autouse=True)
def _shadow_holds_no_label_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shadow's live label sets, read past the scope's copy when a hit is judged by its
    name (`namespace_labels.live_set_ids`), its rows of any other set
    (`shadow_holds_other_sets`), and the namespace's live shared copies at the keys judged
    (`shared.live_keys`): none, as no test here stores a set or a copy."""
    from server.auth import namespace_labels
    from server.memory import store
    from server.memory.store import shared

    async def live_set_ids(org: str, shadow: str) -> frozenset[int]:
        return frozenset()

    async def no_other_sets(*_a: object, **_kw: object) -> bool:
        return False

    async def no_copies(*_a: object, **_kw: object) -> set[str]:
        return set()

    monkeypatch.setattr(namespace_labels, "live_set_ids", live_set_ids)
    monkeypatch.setattr(store, "shadow_holds_other_sets", no_other_sets)
    monkeypatch.setattr(shared, "live_keys", no_copies)
