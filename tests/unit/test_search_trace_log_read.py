"""Unit: memory.search_trace_log read handler.

Maps loom.search_trace_log rows to the wire model, applies the optional
agent / run_id filters + time window, and says why an answer is empty. Uses a
stub CH client (no server)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_search import SearchTraceLogInput, SearchTraceLogOutput
from server.memory.app.search import trace as ms
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

_ROW = {
    "ts": datetime(2026, 7, 9, 12, 0, 0),
    "agent": "clickgap",
    "query": "copy on write mutation",
    "returned_keys": ["k1", "k2"],
    "returned_scores": [0.9, 0.4],
    "top_k": 5,
    "result_count": 2,
    "abstain": 0,
    "retrieval_risk": "low",
    "embedding_model": "text-embedding-3-large",
    "latency_ms": 42,
    "run_id": "pr_1",
    "operation": "memory.ask",
}


class _FakeCH:
    """Answers `rows` to the one statement the handler issues and counts every call; it
    has no other method, so a second kind of statement fails the test that makes it."""

    def __init__(self, rows: list[dict] | None = None):
        self.sql = ""
        self.params: dict = {}
        self.calls = 0
        self.rows = [_ROW] if rows is None else rows

    async def query_all(self, sql, params=None):
        self.calls += 1
        self.sql = sql
        self.params = params or {}
        return self.rows


@pytest.fixture(autouse=True)
def keys_asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, list[str]]]:
    """The label read of the keys the rows list (`hidden_keys`), whose label scope reads
    every row of each in the namespace but a chunk's id, which no memory row holds; each
    call's org, namespace and keys."""
    import server.memory.store as memory_repo
    from server.memory.store import HiddenKeys

    asked: list[tuple[str, str, list[str]]] = []

    async def hidden_keys(org: str, namespace: str, keys, **_kw) -> HiddenKeys:
        asked.append((org, namespace, sorted(keys)))
        held = {k for k in keys if not k.startswith("chunk:")}
        return HiddenKeys(set(), held, {k: [{"memory_key": k}] for k in held}, _whole(held))

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    return asked


def _whole(read: set[str], hidden: set[str] = frozenset()) -> dict[tuple[str, str], bool]:
    """`HiddenKeys.whole` of keys whose every row in the namespace the reader reads
    (`read`), and of keys one row of which it does not (`hidden`)."""
    return {("n", k): k not in hidden for k in read | hidden}


async def test_search_trace_log_maps_rows_and_filters(monkeypatch):
    fake = _FakeCH()
    monkeypatch.setattr(ms, "get_client", lambda: fake)

    out = await ms.handle_memory_search_trace_log(
        SearchTraceLogInput(
            org="o",
            namespace="n",
            since_hours=6,
            agent="clickgap",
            run_id="pr_1",
            limit=10,
        )
    )

    assert len(out.rows) == 1
    r = out.rows[0]
    assert r.returned_keys == ["k1", "k2"]
    assert r.returned_scores == [0.9, 0.4]
    assert r.result_count == 2
    assert r.abstain is False
    assert r.run_id == "pr_1"
    assert r.latency_ms == 42
    assert r.operation == "memory.ask"
    assert "operation" in fake.sql
    # Optional filters + window bind into the query.
    assert "run_id = {rid:String}" in fake.sql and fake.params["rid"] == "pr_1"
    assert "agent = {agent:String}" in fake.sql and fake.params["agent"] == "clickgap"
    assert fake.params["h"] == 6


@pytest.mark.parametrize(
    ("stored", "served"),
    [("asserted", ""), ("derived", ""), ("external", "external"), ("", "imported")],
)
async def test_a_row_names_the_class_of_a_copied_query(monkeypatch, stored, served):
    """The log stores the class of each query: a copied one, and one logged before the log
    stored a class, are named so their text is fenced; a caller's own query names none."""
    fake = _FakeCH([_ROW | {"source_class": stored}])
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    out = await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    assert [r.source_class for r in out.rows] == [served]
    assert "source_class" in fake.sql


def _as(monkeypatch, subject: str, *, admin: bool) -> None:
    from server.auth import authz
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject=subject,
            org="o",
            namespaces=("n",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )

    async def _row_in_scope(org, ns, role=Role.VIEWER, *, hides_answer=True):
        return admin or role.value <= Role.VIEWER.value

    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)


async def test_a_row_lists_no_key_the_readers_labels_hide(monkeypatch, keys_asked):
    """A search served its caller a labelled row, which a namespace admin or the caller
    later may not read: a row lists only the keys the reader's label scope serves, with
    their scores, and counts those alone. The keys of the page are judged in one read."""
    import server.memory.store as memory_repo
    from server.memory.store import HiddenKeys

    async def hidden_keys(org: str, namespace: str, keys, **_kw) -> HiddenKeys:
        keys_asked.append((org, namespace, sorted(keys)))
        read = {k: [{"memory_key": k}] for k in keys if k != "k2"}
        return HiddenKeys({"k2"}, set(keys), read, _whole(set(read), {"k2"}))

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    other = {**_ROW, "returned_keys": ["k2", "k3"], "returned_scores": [0.8, 0.7]}
    fake = _FakeCH([_ROW, other])
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    out = await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    assert [(r.returned_keys, r.returned_scores, r.result_count) for r in out.rows] == [
        (["k1"], [0.9], 1),
        (["k3"], [0.7], 1),
    ]
    assert keys_asked == [("o", "n", ["k1", "k2", "k3"])]


def _chunks_read(
    monkeypatch: pytest.MonkeyPatch,
    found: list,
    withheld: set | None = None,
) -> list[tuple[str, object]]:
    """The read of the chunks at the ids the rows list answers `found`, and the read of
    the rows those chunks were cut from withholds `withheld`; each call's read and what it
    was asked."""
    import server.memory.store as memory_repo

    asked: list[tuple[str, object]] = []

    async def read_chunks(org: str, namespace: str, chunks, **_kw) -> list:
        asked.append(("chunks", sorted(chunks)))
        return found

    async def withheld_writer_keys(org: str, namespace: str, writers, **_kw) -> set:
        asked.append(("writers", sorted(writers)))
        return set(withheld or ())

    monkeypatch.setattr(memory_repo, "read_chunks", read_chunks)
    monkeypatch.setattr(memory_repo, "withheld_writer_keys", withheld_writer_keys)
    return asked


def _digests_withheld(monkeypatch: pytest.MonkeyPatch, withheld: set[str]) -> list[list[str]]:
    """The read of the sessions whose latest digest the reader is not served answers the
    digest keys `withheld`; each call's keys are kept."""
    from server.memory.app import link_ends

    asked: list[list[str]] = []

    async def withheld_digests(org: str, namespace: str, keys, *, scope: Any) -> set[str]:
        # A trace row's keys are judged over the whole namespace: its ops refuse a narrowed
        # request, and run.complete names no key.
        assert scope is WHOLE_NAMESPACE
        asked.append(sorted(keys))
        return withheld & set(keys)

    monkeypatch.setattr(link_ends, "withheld_digests", withheld_digests)
    return asked


async def test_a_row_lists_a_digest_the_reader_is_served_and_no_key_no_row_holds(
    monkeypatch, keys_asked
):
    """Fails when a row leaves out a session digest's key whose latest digest the reader
    is served, or lists one whose digest it is not served (`withheld_digests`), or one a
    hidden row holds. A key no row holds now, and a chunk's id at which the reader reads
    no live chunk, say nothing of whom they may be served to: neither is listed."""
    import server.memory.store as memory_repo
    from server.memory.store import HiddenKeys

    async def hidden_keys(org: str, namespace: str, keys, **_kw) -> HiddenKeys:
        keys_asked.append((org, namespace, sorted(keys)))
        read = {"k1": [{"memory_key": "k1"}]}
        return HiddenKeys(
            {"summary:s3"}, {"k1", "summary:s3"}, read, _whole({"k1"}, {"summary:s3"})
        )

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    asked = _chunks_read(monkeypatch, [])
    digests = _digests_withheld(monkeypatch, {"summary:s2"})
    listed = ["k1", "gone", "chunk:s1:3", "summary:s1", "summary:s2", "summary:s3", "chunk:x"]
    scores = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3]
    fake = _FakeCH(
        [{**_ROW, "returned_keys": listed, "returned_scores": scores} | {"result_count": 7}]
    )
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    out = await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    assert [(r.returned_keys, r.returned_scores, r.result_count) for r in out.rows] == [
        (["k1", "summary:s1"], [0.9, 0.6], 2)
    ]
    assert asked[:1] == [("chunks", [("s1", 3)])]
    named = ["gone", "k1", "summary:s1", "summary:s2", "summary:s3"]
    assert keys_asked == [("o", "n", named)]
    assert digests == [named]


async def test_a_row_lists_an_observation_or_entity_summary_the_reader_reads(
    monkeypatch, keys_asked
):
    """Fails when a row judges a current-state hit's key (`observation:<key>`) other than
    by the rows at the key it quotes, an entity summary's (`entity_summary:<entity>`) other
    than by every summary of the entity, in the namespace or its shadow, live or deleted,
    which the reader must read, or a computed hit's key, which names no row, other than by
    every row a key of that name holds, which the reader must read."""
    import server.memory.store as memory_repo
    from server.memory.store import HiddenKeys

    async def hidden_keys(org: str, namespace: str, keys, **_kw) -> HiddenKeys:
        keys_asked.append((org, namespace, sorted(keys)))
        read = {"k1": [{"memory_key": "k1"}]}
        # A row of `temporal_diff`'s name is stored, which the reader does not read.
        whole = _whole({"k1"}, {"k2", "temporal_diff"})
        return HiddenKeys({"k2", "temporal_diff"}, {"k1", "k2"}, read, whole)

    async def read_entity_summaries(org: str, namespace: str, entities, **_kw) -> dict:
        summaries.append(sorted(entities))
        # Every summary of alice is read; carol's are stored in the shadow, one unread.
        return {("n", "alice"): True, ("n~derived", "carol"): False}

    summaries: list[list[str]] = []
    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    monkeypatch.setattr(memory_repo, "read_entity_summaries", read_entity_summaries)
    listed = [
        "observation:k1",
        "observation:k2",
        "entity_summary:alice",
        "entity_summary:bob",
        "entity_summary:carol",
        "derived_aggregate",
        "temporal_diff",
    ]
    scores = [0.9, 0.8, 0.7, 0.6, 0.55, 0.5, 0.4]
    fake = _FakeCH(
        [{**_ROW, "returned_keys": listed, "returned_scores": scores} | {"result_count": 7}]
    )
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    out = await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    assert [(r.returned_keys, r.returned_scores, r.result_count) for r in out.rows] == [
        (["observation:k1", "entity_summary:alice", "derived_aggregate"], [0.9, 0.7, 0.5], 3)
    ]
    assert keys_asked == [("o", "n", ["derived_aggregate", "k1", "k2", "temporal_diff"])]
    assert summaries == [["alice", "bob", "carol"]]


async def test_the_page_is_ordered_by_no_column_that_tells_of_a_key(monkeypatch):
    """Fails when the page is ordered by the keys, their scores, their rows or their
    count, which tell of the keys a reader's labels hide, before every other column: the
    keys, scores and rows order only rows equal in every other column, through a hash, as
    the last term."""
    fake = _FakeCH([])
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    order = " ".join(fake.sql.split("ORDER BY", 1)[1].split("LIMIT", 1)[0].split())
    hashed = "cityHash64(returned_keys, returned_scores, returned_rows)"
    assert order.startswith("ts DESC,") and order.endswith(f", {hashed}")
    head = order.removesuffix(hashed)
    told = ("returned_keys", "returned_scores", "returned_rows", "result_count")
    assert not any(c in head for c in told)


async def test_a_chunk_the_reader_is_served_stays_listed_and_counted(monkeypatch, keys_asked):
    """Fails when a row leaves out a chunk's id at which the reader reads every chunk
    stored in the namespace or its shadow, each cut from a memory row it reads or from none
    (a transcript's): a search served it, and the reader is served it now. The memory keys
    and the chunks' rows are judged in one read each, after the one read of the chunks."""
    from server.memory.store import ReadChunk, WriterKey

    cut = WriterKey("a", "-", "k1")
    asked = _chunks_read(
        monkeypatch,
        [
            ReadChunk("memory.set:k1", 0, cut, "n", True),
            ReadChunk("s1", 3, WriterKey("a", "u1", ""), "n~derived", True),
        ],
    )
    listed = ["k2", "chunk:memory.set:k1:0", "chunk:s1:3"]
    row = {**_ROW, "returned_keys": listed, "returned_scores": [0.9, 0.6, 0.5], "result_count": 3}
    fake = _FakeCH([row])
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    out = await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    assert [(r.returned_keys, r.returned_scores, r.result_count) for r in out.rows] == [
        (listed, [0.9, 0.6, 0.5], 3)
    ]
    assert asked == [("chunks", [("memory.set:k1", 0), ("s1", 3)]), ("writers", [cut])]
    assert keys_asked == [("o", "n", ["k1", "k2"])]


async def test_a_chunk_hidden_from_the_reader_is_not_listed_or_counted(monkeypatch, keys_asked):
    """Fails when a row lists, or counts in `result_count`, a chunk's id the reader is not
    served: no chunk stored there (it is gone), one stored there it does not read, live or
    deleted, beside one it does (its labels or removals hide it), or one cut from a memory
    key whose rows are hidden from it, or from a writer's rows of the key one of which it
    does not read."""
    import server.memory.store as memory_repo
    from server.memory.store import HiddenKeys, ReadChunk, WriterKey

    async def hidden_keys(org: str, namespace: str, keys, **_kw) -> HiddenKeys:
        keys_asked.append((org, namespace, sorted(keys)))
        read = {k: [{"memory_key": k}] for k in keys if k != "k2"}
        return HiddenKeys({"k2"}, set(keys), read, _whole(set(read), {"k2"} & set(keys)))

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    withheld = WriterKey("a", "u2", "k3")
    _chunks_read(
        monkeypatch,
        [
            ReadChunk("memory.set:k2", 0, WriterKey("a", "-", "k2"), "n", True),
            ReadChunk("memory.set:k3", 1, withheld, "n", True),
            ReadChunk("s2", 4, WriterKey("a", "u1", ""), "n", True),
            ReadChunk("s2", 4, WriterKey("a", "u1", ""), "n~derived", False),
        ],
        {withheld},
    )
    listed = [
        "k1",
        "chunk:s1:3",
        "chunk:memory.set:k2:0",
        "chunk:memory.set:k3:1",
        "chunk:s2:4",
    ]
    row = {**_ROW, "returned_keys": listed, "returned_scores": [0.9, 0.8, 0.7, 0.6, 0.5]}
    fake = _FakeCH([row | {"result_count": 5}])
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    out = await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    assert [(r.returned_keys, r.returned_scores, r.result_count) for r in out.rows] == [
        (["k1"], [0.9], 1)
    ]


async def test_a_chunk_read_that_fails_serves_no_row(monkeypatch):
    """The read of the chunks decides which ids are listed: one that fails raises, and no
    row is served as stored."""
    import server.memory.store as memory_repo

    async def read_chunks(*_a, **_kw) -> list:
        raise RuntimeError("the chunk read failed")

    monkeypatch.setattr(memory_repo, "read_chunks", read_chunks)
    fake = _FakeCH([{**_ROW, "returned_keys": ["k1", "chunk:s1:3"]}])
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    with pytest.raises(RuntimeError, match="chunk read"):
        await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))


async def test_a_reader_sees_only_the_rows_stamped_for_it(monkeypatch):
    """The filter is the server-stamped actor, whatever `agent` the body names; the dashboard's
    history page (no agent) still shows the person their own searches."""
    from server.auth.context import set_current_auth

    fake = _FakeCH()
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    _as(monkeypatch, "alice", admin=False)
    try:
        await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    finally:
        set_current_auth(None)
    assert "actor IN {actors:Array(String)}" in fake.sql
    assert fake.params["actors"] == ["human:alice"]


async def test_a_namespace_admin_sees_every_row(monkeypatch):
    from server.auth.context import set_current_auth

    fake = _FakeCH()
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    _as(monkeypatch, "ops", admin=True)
    try:
        await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    finally:
        set_current_auth(None)
    assert "actor" not in fake.params


def test_the_trace_row_stamps_the_reader(monkeypatch):
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import telemetry
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject="bot", org="o", namespaces=("n",), roles=(Role.VIEWER,), is_service_account=True
        )
    )
    try:
        row = telemetry._build_trace_row(
            MemorySearchInput(org="o", namespace="n", agent="someone-else", query="q"),
            None,
            None,
            5,
        )
    finally:
        set_current_auth(None)
    assert row["actor"] == "process:bot" and row["agent"] == "someone-else"


async def test_every_spelling_of_the_reader_reads_one_history(monkeypatch):
    """A person signed in by login handle sees the searches recorded under their email too
    (the directory ties the two, as grants fold them)."""
    import server.auth.aliases as aliases
    from server.auth.context import set_current_auth

    async def _aliases(org, subject, **_):
        return [subject, "alice@x.com"] if subject == "alice" else [subject]

    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    fake = _FakeCH()
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    _as(monkeypatch, "alice", admin=False)
    try:
        await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    finally:
        set_current_auth(None)
    assert fake.params["actors"] == ["human:alice", "human:alice@x.com"]


async def _read(
    monkeypatch, *, log_on: bool, admin: bool, rows: list[dict], subject: str = "alice"
) -> tuple[SearchTraceLogOutput, _FakeCH]:
    """One read as `subject` (an admin of the namespace or a viewer) on a deployment whose
    log is on or off, against a table holding `rows` for that caller."""
    from server.auth.context import set_current_auth

    fake = _FakeCH(rows)
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    monkeypatch.setattr(settings, "search_trace_log_enabled", log_on)
    _as(monkeypatch, subject, admin=admin)
    try:
        out = await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    finally:
        set_current_auth(None)
    return out, fake


async def test_an_empty_answer_with_the_log_off_says_log_off(monkeypatch):
    """The setting is the cause whoever asks: an admin, a reader, and a caller with no
    recorded actor (the early return) all read `log_off`."""
    admin, _ = await _read(monkeypatch, log_on=False, admin=True, rows=[])
    reader, _ = await _read(monkeypatch, log_on=False, admin=False, rows=[])
    nobody, _ = await _read(monkeypatch, log_on=False, admin=False, rows=[], subject="")
    assert admin.rows == reader.rows == nobody.rows == []
    assert admin.empty_reason == reader.empty_reason == nobody.empty_reason == "log_off"


async def test_a_reader_with_no_rows_and_the_log_on_reads_own_rows_only(monkeypatch):
    """Both for the read filtered to the caller's actors and for the early return of a
    caller with no recorded actor."""
    filtered, fake = await _read(monkeypatch, log_on=True, admin=False, rows=[])
    assert "actor IN {actors:Array(String)}" in fake.sql
    assert (filtered.rows, filtered.empty_reason) == ([], "own_rows_only")

    early, fake = await _read(monkeypatch, log_on=True, admin=False, rows=[], subject="")
    assert fake.calls == 0
    assert (early.rows, early.empty_reason) == ([], "own_rows_only")


async def test_an_admin_with_the_log_on_and_no_rows_reads_no_reason(monkeypatch):
    out, _ = await _read(monkeypatch, log_on=True, admin=True, rows=[])
    assert (out.rows, out.empty_reason) == ([], "")


@pytest.mark.parametrize(
    "rows",
    [[], [{**_ROW, "returned_keys": [], "returned_scores": [], "result_count": 0}]],
    ids=["no-row", "no-key"],
)
async def test_a_page_with_no_key_to_judge_waits_for_postgres(monkeypatch, rows) -> None:
    """Fails when a page that holds no row, or no row that lists a key, skips the wait for
    Postgres: while ClickHouse lags such a page would be answered and one that lists only
    keys hidden from the reader refused, which tells of them. Each waits once for the
    namespace and its shadow, and is refused with a 503 while ClickHouse is behind."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    admitted: list[list[str]] = []
    behind = False

    async def admit(org: str, namespaces: Any, *_: Any, **__: Any) -> bool:
        admitted.append(list(namespaces))
        if behind:
            raise ProjectionBehindError("ClickHouse is behind")
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    out, _ = await _read(monkeypatch, log_on=True, admin=True, rows=rows)
    assert len(out.rows) == len(rows)
    assert admitted == [["n", "n~derived"]]
    behind = True
    with pytest.raises(ProjectionBehindError) as refused:
        await _read(monkeypatch, log_on=True, admin=True, rows=rows)
    assert refused.value.status_code == 503
    assert admitted == [["n", "n~derived"]] * 2


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("log_on", [True, False])
async def test_rows_carry_no_reason(monkeypatch, log_on: bool, admin: bool):
    """Rows recorded before the log was turned off are still served, and an answer that
    holds rows names no reason for being empty."""
    out, _ = await _read(monkeypatch, log_on=log_on, admin=admin, rows=[_ROW])
    assert len(out.rows) == 1
    assert out.empty_reason == ""


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("log_on", [True, False])
@pytest.mark.parametrize("rows", [[], [_ROW]])
async def test_the_reason_adds_no_statement(monkeypatch, log_on: bool, admin: bool, rows):
    """The reason comes from the setting, the role check the handler already makes and the
    row count: the read of the rows stays one statement beside the label read of the keys
    they list, and the early return reads nothing."""
    _, fake = await _read(monkeypatch, log_on=log_on, admin=admin, rows=rows)
    assert fake.calls == 1
    _, fake = await _read(monkeypatch, log_on=log_on, admin=False, rows=rows, subject="")
    assert fake.calls == 0


async def test_a_role_check_that_raises_answers_no_reason(monkeypatch):
    """With the log off the role check still runs first: a check that cannot answer
    raises, and `log_off` is not returned in its place."""
    from server.auth import authz

    fake = _FakeCH([])
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    monkeypatch.setattr(settings, "search_trace_log_enabled", False)

    async def _unreadable(*_args, **_kwargs):
        raise RuntimeError("grants unreadable")

    monkeypatch.setattr(authz, "row_in_scope", _unreadable)
    with pytest.raises(RuntimeError, match="grants unreadable"):
        await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    assert fake.calls == 0


def _trace_row(query: str) -> str:
    # One INSERT a row, so each is its own part, and every row in the same second.
    return (
        "INSERT INTO loom.search_trace_log (ts, org, namespace, agent, query) "
        f"VALUES (toStartOfHour(now()), 'o', 'n', 'agent-a', '{query}')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("stored", [("a", "b", "c"), ("c", "b", "a")], ids=["rising", "falling"])
def test_rows_of_one_second_come_in_one_order(
    monkeypatch: pytest.MonkeyPatch, stored: tuple[str, ...]
) -> None:
    """A cut answer continues by replaying the call, so rows written in the same second
    come in one order on every call, whichever order the table stores them in, and a
    later page serves each once."""
    from server.auth.context import set_current_auth

    ch = LocalCH(ddl("search_trace_log"), *(_trace_row(f"query {q}") for q in stored))
    monkeypatch.setattr(ms, "get_client", lambda: ch)
    _as(monkeypatch, "ops", admin=True)
    try:
        out = asyncio.run(
            ms.handle_memory_search_trace_log(
                SearchTraceLogInput(org="o", namespace="n", since_hours=2)
            )
        )
    finally:
        set_current_auth(None)
    assert [r.query for r in out.rows] == ["query a", "query b", "query c"]


def _keyed_row(key: str) -> str:
    # One INSERT a row, every row in the same second and equal in every column but the keys.
    return (
        "INSERT INTO loom.search_trace_log (ts, org, namespace, agent, query, returned_keys,"
        " returned_scores, result_count) VALUES (toStartOfHour(now()), 'o', 'n', 'agent-a',"
        f" 'q', ['{key}'], [0.5], 1)"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_rows_equal_but_for_their_keys_come_in_one_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when rows of one second equal in every column but their keys come in the
    order the table stores them in: a cut answer continues by replaying the call, which
    would serve them in another order."""
    from server.auth.context import set_current_auth

    _as(monkeypatch, "ops", admin=True)
    served = []
    try:
        for stored in ("a", "b", "c"), ("c", "b", "a"):
            ch = LocalCH(ddl("search_trace_log"), *(_keyed_row(k) for k in stored))
            monkeypatch.setattr(ms, "get_client", lambda ch=ch: ch)
            out = asyncio.run(
                ms.handle_memory_search_trace_log(
                    SearchTraceLogInput(org="o", namespace="n", since_hours=2)
                )
            )
            served.append([r.returned_keys for r in out.rows])
    finally:
        set_current_auth(None)
    assert served[0] == served[1] and sorted(served[0]) == [["a"], ["b"], ["c"]]


def _counted(monkeypatch: pytest.MonkeyPatch, name: str, answer) -> None:
    """The store read `name` counts one statement on the request, as the client counts each
    statement's summary, and answers `answer`."""
    import server.memory.store as memory_repo
    from server.core import request_work

    async def read(*_a, **_kw):
        request_work.note_ch_summary({"read_rows": 10, "read_bytes": 100, "elapsed_ns": 1000})
        return answer

    monkeypatch.setattr(memory_repo, name, read)


async def test_the_keys_judged_leave_no_statement_on_the_request(monkeypatch):
    """Fails when the reads that judge a page's keys, or the page's own read, count on the
    request: which of them run, and what they read, follow the kinds of key listed and the
    rows hidden from the reader, and the page's bytes include those of hidden keys, so a
    page that lists a chunk's id, or a row, hidden from it would show more statements,
    rows and bytes in `Server-Timing` than one that lists no key. Fails too when a page
    that lists no key skips the label scope, which a cold cache reads on the request: only
    it counts, the same for both."""
    from server.core import label_scope, request_work
    from server.core.label_scope import LabelScope
    from server.memory.store import HiddenKeys

    _counted(monkeypatch, "read_chunks", [])
    _counted(monkeypatch, "hidden_keys", HiddenKeys(set(), set()))
    _counted(monkeypatch, "withheld_writer_keys", set())
    _counted(monkeypatch, "read_entity_summaries", {})
    _counted(monkeypatch, "rows_read", set())
    counts = []
    named = [("", ""), ("n~derived", "00000000-0000-0000-0000-000000000001")]
    for listed, rows in ((["chunk:s1:3", "k1"], named), ([], [])):
        fake = _FakeCH(
            [
                {
                    **_ROW,
                    "returned_keys": listed,
                    "returned_scores": [0.5] * len(listed),
                    "returned_rows": rows,
                }
            ]
        )
        page_read = fake.query_all

        async def query_all(sql, params=None, page_read=page_read):
            request_work.note_ch_summary({"read_rows": 1, "read_bytes": 10, "elapsed_ns": 1000})
            return await page_read(sql, params)

        monkeypatch.setattr(fake, "query_all", query_all)
        monkeypatch.setattr(ms, "get_client", lambda fake=fake: fake)
        loaded: list[Any] = []

        async def load(org, targets, loaded=loaded):
            if targets not in loaded:  # the request's first load reads its cold cache
                request_work.note_ch_summary(
                    {"read_rows": 10, "read_bytes": 100, "elapsed_ns": 1000}
                )
            loaded.append(targets)
            return LabelScope(targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)
        bag = request_work.begin()
        try:
            out = await ms.handle_memory_search_trace_log(
                SearchTraceLogInput(org="o", namespace="n")
            )
        finally:
            request_work._current.set(None)
        assert [r.returned_keys for r in out.rows] == [[]]
        counts.append((bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes))
    assert counts[0] == counts[1] == (1, 10, 100)


def _run_row(
    ts: str,
    run_id: str,
    keys: list[str],
    namespace: str = "n",
    rows: list[tuple[str, str]] | None = None,
) -> str:
    """A trace row; with `rows` the row each key came from, else none, as an older build
    logs."""
    listed = ", ".join(f"'{k}'" for k in keys)
    if rows is None:
        column, named = "", ""
    else:
        column = ", returned_rows"
        named = ", [" + ", ".join(f"('{ns}', '{mid}')" for ns, mid in rows) + "]"
    return (
        "INSERT INTO loom.search_trace_log (ts, org, namespace, agent, query, returned_keys,"
        f" run_id{column}) VALUES ('{ts}', 'o', '{namespace}', 'agent-a', 'q', [{listed}],"
        f" '{run_id}'{named})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_runs_trace_keys_are_read_in_pages_from_its_start() -> None:
    """Run against the table. Fails when a page of a run's trace hits repeats a hit, holds
    one of another run or namespace, is out of key and row order, starts at or before the
    hit it reads after, names a row other than the one the hit came from, or, given the
    run's start, holds a hit only a search logged before that start served. A row logged
    with no rows, or with rows that do not match its keys one for one, names none."""
    from server.memory.domain.search_types import TraceHit
    from server.memory.store import run_trace_keys

    ch = LocalCH(
        ddl("search_trace_log"),
        _run_row(
            "2026-10-01 10:00:00",
            "r1",
            ["b", "a", "c"],
            rows=[("n", "id-b"), ("n~derived", "id-a"), ("", "")],
        ),
        _run_row("2026-10-01 10:05:00", "r1", ["a", "d"]),
        _run_row("2026-10-01 10:06:00", "r1", ["e"], rows=[("n", "id-e"), ("n", "id-f")]),
        _run_row("2026-10-01 09:00:00", "r1", ["early"]),
        _run_row("2026-10-01 10:00:00", "r2", ["other-run"]),
        _run_row("2026-10-01 10:00:00", "r1", ["other-ns"], namespace="n2"),
    )
    since = datetime(2026, 10, 1, 9, 59, 59, 500000)
    pages = []
    after = TraceHit("")
    while True:
        page = await run_trace_keys("o", "n", "r1", after, 2, since=since, ch=ch)  # type: ignore[arg-type]
        pages.append(page)
        if not page:
            break
        after = page[-1]
    assert pages == [
        [TraceHit("a"), TraceHit("a", "n~derived", "id-a")],
        [TraceHit("b", "n", "id-b"), TraceHit("c")],
        [TraceHit("d"), TraceHit("e")],
        [],
    ]
    # With no start every row the log keeps is read.
    whole = await run_trace_keys("o", "n", "r1", TraceHit(""), 10, ch=ch)  # type: ignore[arg-type]
    assert [h.memory_key for h in whole] == ["a", "a", "b", "c", "d", "e", "early"]


@pytest.fixture(autouse=True)
def _shadow_holds_no_label_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shadow's live label sets, read past the scope's copy when a hit is judged by its
    name (`namespace_labels.live_set_ids`), its rows of any other set
    (`shadow_holds_other_sets`), and the namespace's live shared copies at the keys judged
    (`shared.live_copies`): none, as no test here stores a set or a copy."""
    from server.auth import namespace_labels
    from server.memory import store
    from server.memory.store import shared

    async def live_set_ids(org: str, shadow: str) -> frozenset[int]:
        return frozenset()

    async def no_other_sets(*_a: object, **_kw: object) -> bool:
        return False

    async def no_copies(*_a: object, **_kw: object) -> dict[str, dict[str, object]]:
        return {}

    monkeypatch.setattr(namespace_labels, "live_set_ids", live_set_ids)
    monkeypatch.setattr(store, "shadow_holds_other_sets", no_other_sets)
    monkeypatch.setattr(shared, "live_copies", no_copies)
