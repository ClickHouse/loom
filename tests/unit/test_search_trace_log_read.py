"""Unit: memory.search_trace_log read handler.

Maps loom.search_trace_log rows to the wire model, applies the optional
agent / run_id filters + time window, and says why an answer is empty. Uses a
stub CH client (no server)."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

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
    """The label read of the keys the rows list (`hidden_keys`), whose label scope reads a
    row of each but a chunk's id, which no memory row holds; each call's org, namespace and
    keys."""
    import server.memory.store as memory_repo
    from server.memory.store import HiddenKeys

    asked: list[tuple[str, str, list[str]]] = []

    async def hidden_keys(org: str, namespace: str, keys, **_kw) -> HiddenKeys:
        asked.append((org, namespace, sorted(keys)))
        held = {k for k in keys if not k.startswith("chunk:")}
        return HiddenKeys(set(), held, {k: [{"memory_key": k}] for k in held})

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    return asked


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
        return HiddenKeys({"k2"}, set(keys), {k: [{"memory_key": k}] for k in keys if k != "k2"})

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


async def test_a_row_lists_no_key_no_row_the_reader_reads_holds(monkeypatch, keys_asked):
    """A key no memory row holds, and a chunk's id at which the reader reads no live chunk,
    say nothing of whom they may be served to: neither is listed, and the page is ordered
    before any key is judged, by columns other than the keys and their scores."""
    import server.memory.store as memory_repo
    from server.memory.store import HiddenKeys

    async def hidden_keys(org: str, namespace: str, keys, **_kw) -> HiddenKeys:
        keys_asked.append((org, namespace, sorted(keys)))
        return HiddenKeys(set(), {"k1"}, {"k1": [{"memory_key": "k1"}]})

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    asked = _chunks_read(monkeypatch, [])
    listed = ["k1", "chunk:s1:3", "summary:s1", "chunk:no-index"]
    chunk = {**_ROW, "returned_keys": listed, "returned_scores": [0.9, 0.6, 0.5, 0.4]}
    fake = _FakeCH([chunk | {"result_count": 4}])
    monkeypatch.setattr(ms, "get_client", lambda: fake)
    out = await ms.handle_memory_search_trace_log(SearchTraceLogInput(org="o", namespace="n"))
    assert [(r.returned_keys, r.returned_scores, r.result_count) for r in out.rows] == [
        (["k1"], [0.9], 1)
    ]
    assert asked[:1] == [("chunks", [("s1", 3)])]
    assert keys_asked == [("o", "n", ["k1", "summary:s1"])]
    order = fake.sql.split("ORDER BY", 1)[1].split("LIMIT", 1)[0]
    assert "returned_keys" not in order and "returned_scores" not in order


async def test_a_chunk_the_reader_is_served_stays_listed_and_counted(monkeypatch, keys_asked):
    """Fails when a row leaves out a chunk's id at which the reader reads a live chunk,
    one cut from a memory row it reads or from none (a transcript's): a search served it,
    and the reader is served it now. The memory keys and the chunks' rows are judged in
    one read each, after the one read of the chunks."""
    from server.memory.store import ReadChunk, WriterKey

    cut = WriterKey("a", "-", "k1")
    asked = _chunks_read(
        monkeypatch,
        [
            ReadChunk("memory.set:k1", 0, cut),
            ReadChunk("s1", 3, WriterKey("a", "u1", "")),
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
    served: no live chunk there it reads (its labels or removals hide it, or it is gone),
    or one cut from a memory key whose rows are hidden from it, or from a writer's rows of
    the key one of which it does not read."""
    import server.memory.store as memory_repo
    from server.memory.store import HiddenKeys, ReadChunk, WriterKey

    async def hidden_keys(org: str, namespace: str, keys, **_kw) -> HiddenKeys:
        keys_asked.append((org, namespace, sorted(keys)))
        read = {k: [{"memory_key": k}] for k in keys if k != "k2"}
        return HiddenKeys({"k2"}, set(keys), read)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    withheld = WriterKey("a", "u2", "k3")
    _chunks_read(
        monkeypatch,
        [
            ReadChunk("memory.set:k2", 0, WriterKey("a", "-", "k2")),
            ReadChunk("memory.set:k3", 1, withheld),
        ],
        {withheld},
    )
    listed = ["k1", "chunk:s1:3", "chunk:memory.set:k2:0", "chunk:memory.set:k3:1"]
    row = {**_ROW, "returned_keys": listed, "returned_scores": [0.9, 0.8, 0.7, 0.6]}
    fake = _FakeCH([row | {"result_count": 4}])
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
