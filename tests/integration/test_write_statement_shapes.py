"""The ClickHouse statements of a write, and of a read sent with no time field, are the
ones its snapshot file holds: `tests/snapshots/write_statement_shapes/<authority>/<op>.txt`,
one line a statement with its tables, written rows, fired views, settings and shape.

A change that adds a statement, a view, a row or a setting to one of these ops changes
its file, so the diff shows it. `make write-shapes` (`LOOM_UPDATE_WRITE_SHAPES=1`)
rewrites the files. The ClickHouse storage authority is the one whose statements are
read (`_AUTHORITY`); against a server of another authority the test skips. Against a
server of that authority that lists no code repository, each case and the rewrite fail
with one message and write no file (`_require_code_repository`): `memory.search` reads
a hit's code links only where a repository is configured.

A queued insert is one line, its own; the flush ClickHouse runs later for the queue,
and the views that flush fires, belong to no single request and are not in a file.
Neither is the read of a registry that a process refreshes by time (`_REFRESH_READS`):
it is left out by the shape of its statement, so another read of the same table is a
line. So is a delete a request sends only while ClickHouse has not merged a row away
(`_UNMERGED_PURGES`): the count before it is a line of every request.

A request that retires an orphan row or reads a shared row's consent replaces its
query tag (`_SWITCHED_TAGS`), and its later statements carry no request id. They are
read by the tag and by the time between the send and the answer, so `memory.demote`'s
file holds its writes.

An op is sent in a fresh org: once to fill the per-process caches (a table's column
types are read once per process), then again with a request id of its own. A cache
that expires by time is read again in some requests and not in others, so the op is
sent again in another fresh org, with the same content, and a file holds the
statements every such request issued.

A write takes its lease names in waves, and a wave's statements are a line by its
size. `memory.bulk_set` takes three names for each refusal stripe its entries hash to
(`fence_names`), and the hash holds the org, so the same entries in another org take
another number of names and send other waves. The entries cannot differ from org to
org: a key is part of the text its entry is embedded from, and the statement that
reads an entry's peers holds its vector. So the agent is picked for each org
(`_bulk_agent`): under it every entry of the request that is read is on a stripe of
its own, the most names its entries can take, and every org sends the same waves.
"""

from __future__ import annotations

import asyncio
import difflib
import os
import secrets
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench.scale_load import WORDS
from bench.write_parity import shape_counts, shape_lines
from server.core.ch_statement_text import statement_shape
from server.memory.store.refusals import fence_names
from tests.integration._resources import unique_org

pytestmark = pytest.mark.lite_differs(
    "the snapshots are the statements a ClickHouse server takes over HTTP: Lite's in-process "
    "chDB transport sends other settings (its own loom_query_id per statement, none of the "
    "HTTP interface's) and keeps no system.query_views_log"
)

SNAPSHOTS = Path(__file__).resolve().parents[1] / "snapshots" / "write_statement_shapes"
WRITES = [
    "memory.set",
    "memory.update",
    "memory.update_by_id",
    "memory.amend",
    "memory.delete",
    "memory.bulk_set",
    "memory.promote",
    "memory.demote",
    "memory.redact",
    "memory.redact.promoted",
    "knowledge.add",
    "knowledge.restore",
]
# A snapshot named for one case of an op, and the op it sends.
_WIRE_OP = {"memory.redact.promoted": "memory.redact"}
READS = ["memory.get", "memory.list", "memory.search", "knowledge.search"]
_NS = "shapes"
_KEYS = ["first", "second"]
_BULK_ITEMS = 20
# The agents `_bulk_agent` tries before it fails: about one in two thousand puts twenty
# keys on twenty of the policy's stripes.
_AGENT_CANDIDATES = 100_000
_PASSAGES = 20
# The most fresh orgs an op is sent in before its statements are judged, and when the
# files are rewritten: a statement of a cache that expired drops out of the common set.
_REPEATS = 4
_UPDATE_REPEATS = 6
# How long the statements a request leaves running after its answer may take to end.
_SETTLE_S = 30.0
# How long a request's statements must stay the same, with none running, before they
# are taken: a statement the request sends in the background (the served-reads insert
# of a search) starts after its answer, up to most of a second later on a busy host.
_QUIET_S = 2.0

Call = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
Bodies = Callable[[Call, dict[str, str]], Awaitable[list[dict[str, Any]]]]


def _text(n: int, words: int = 8) -> str:
    """A text of its own for each `n`, the same in every run."""
    return " ".join(WORDS[(n * 7 + j * (n % 11 + 3)) % len(WORDS)] for j in range(words))


def _document(n: int) -> str:
    return "\n\n".join(
        f"Passage {p} of document {n}. " + " ".join(_text(n * _PASSAGES + p, 12) for _ in range(40))
        for p in range(_PASSAGES)
    )


async def _stored(call: Call, ident: dict[str, str], keys: list[str]) -> list[dict[str, Any]]:
    """Each key set once, with a text of its own; the answers, in order."""
    out = []
    for i, key in enumerate(keys):
        body = {**ident, "memory_key": key, "memory_type": "semantic", "value": _text(100 + i)}
        out.append(await call("memory.set", body))
    return out


async def _set(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    await _stored(call, ident, ["seed"])
    return [
        {**ident, "memory_key": f"new-{i}", "memory_type": "semantic", "value": _text(i)}
        for i in range(2)
    ]


async def _update(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    await _stored(call, ident, _KEYS)
    return [{**ident, "memory_key": key, "value": _text(i)} for i, key in enumerate(_KEYS)]


async def _update_by_id(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    rows = await _stored(call, ident, _KEYS)
    return [{**ident, "memory_id": r["memory_id"], "value": _text(i)} for i, r in enumerate(rows)]


async def _amend(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    """A span that ends before the head's start: the two version rows, and no re-emit of
    the search document."""
    await _stored(call, ident, _KEYS)
    span = {"valid_from": "2020-01-05T00:00:00Z", "valid_to": "2020-01-15T00:00:00Z"}
    return [{**ident, "memory_key": key, "value": _text(i), **span} for i, key in enumerate(_KEYS)]


async def _by_key(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    await _stored(call, ident, _KEYS)
    return [{**ident, "memory_key": key} for key in _KEYS]


def _bulk_entries(c: int) -> list[dict[str, str]]:
    return [
        {
            "memory_key": f"bulk-{c}-{i}",
            "memory_type": "semantic",
            "value": _text(c * _BULK_ITEMS + i),
        }
        for i in range(_BULK_ITEMS)
    ]


def _bulk_agent(ident: dict[str, str], keys: list[str]) -> str:
    """The first agent `bot-<n>` of the org of `ident` under which no two of `keys`
    share a lease name of the refusal policy, so each is on a stripe of its own. A
    stripe is a hash of a row's identity: the agent differs from org to org, and the
    names a request of these keys takes do not differ in number."""
    for n in range(_AGENT_CANDIDATES):
        row = {**ident, "agent": f"bot-{n}", "user_id": "-", "session_id": "-"}
        taken: set[str] = set()
        for key in keys:
            names = set(fence_names([{**row, "memory_key": key}]))
            if not taken.isdisjoint(names):
                break
            taken |= names
        else:
            return row["agent"]
    raise AssertionError(
        f"none of {_AGENT_CANDIDATES} agents puts {len(keys)} keys on a refusal stripe each"
    )


async def _bulk_set(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    fills_caches, read = _bulk_entries(0), _bulk_entries(1)
    ident = {**ident, "agent": _bulk_agent(ident, [e["memory_key"] for e in read])}
    await _stored(call, ident, ["seed"])
    return [{**ident, "entries": entries} for entries in (fills_caches, read)]


async def _demote(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    bodies = await _by_key(call, ident)
    for body in bodies:
        await call("memory.promote", body)
    return bodies


def _redact(promoted: bool) -> Bodies:
    """A redaction of the first version of each key, which a second set made history:
    of a key never promoted, or with `promoted` of one whose first version was."""

    async def bodies(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
        first = await _stored(call, ident, _KEYS)
        for i, key in enumerate(_KEYS):
            if promoted:
                await call("memory.promote", {**ident, "memory_key": key})
            again = {**ident, "memory_key": key, "memory_type": "semantic", "value": _text(200 + i)}
            await call("memory.set", again)
        return [
            {"org": ident["org"], "memory_id": r["memory_id"], "version": str(r["version"])}
            for r in first
        ]

    return bodies


async def _knowledge_add(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    scope = {"org": ident["org"], "namespace": ident["namespace"]}
    return [{**scope, "source_uri": f"doc://shapes/{n}", "content": _document(n)} for n in range(2)]


async def _knowledge_restore(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    """Two documents added and deleted: each body restores one."""
    scope = {"org": ident["org"], "namespace": ident["namespace"]}
    bodies = []
    for n in range(2):
        body = {**scope, "source_uri": f"doc://shapes/{n}"}
        await call("knowledge.add", {**body, "content": _document(n)})
        await call("knowledge.delete", body)
        bodies.append(body)
    return bodies


def _same_read(body: dict[str, Any]) -> Bodies:
    async def bodies(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
        await _stored(call, ident, [*_KEYS, "third"])
        return [{**ident, **body}] * 2

    return bodies


async def _knowledge_search(call: Call, ident: dict[str, str]) -> list[dict[str, Any]]:
    scope = {"org": ident["org"], "namespace": ident["namespace"]}
    await call("knowledge.add", {**scope, "source_uri": "doc://shapes/0", "content": _document(0)})
    return [{**scope, "query": _text(3, 4)}] * 2


# What each op needs stored, then its two request bodies: the one that fills the
# caches and the one whose statements are read.
_BODIES: dict[str, Bodies] = {
    "memory.set": _set,
    "memory.update": _update,
    "memory.update_by_id": _update_by_id,
    "memory.amend": _amend,
    "memory.delete": _by_key,
    "memory.bulk_set": _bulk_set,
    "memory.promote": _by_key,
    "memory.demote": _demote,
    "memory.redact": _redact(promoted=False),
    "memory.redact.promoted": _redact(promoted=True),
    "knowledge.add": _knowledge_add,
    "knowledge.restore": _knowledge_restore,
    "memory.get": _same_read({"memory_key": _KEYS[0]}),
    "memory.list": _same_read({}),
    "memory.search": _same_read({"query": _text(100, 4)}),
    "knowledge.search": _knowledge_search,
}

# Registries a process reads again once its copy is older than a period: the read is
# made by whichever request comes first after it, so it is no statement of the op.
# Named by statement, not by table: another read of one of these tables is a line.
_REFRESH_READS = frozenset(
    statement_shape(f"{sql} FORMAT Native")
    for sql in (
        "SELECT filename FROM loom._migrations FINAL",
        "SELECT count() AS n, sum(version) AS s FROM loom.blacklist_version",
        "SELECT org, namespace, webhook_id, url, secret_ref, events, created_at, is_deleted,"
        " version FROM loom.memory_webhooks FINAL WHERE is_deleted = 0"
        " LIMIT _CAST(100000, 'UInt32')",
        "SELECT org FROM loom.org_model_calls FINAL WHERE enabled = 0",
    )
)
# A redaction deletes the vector rows of the key's older texts. One stays beside the
# head's row until a merge folds it, so the delete is sent by the requests that come
# before that merge and not by the others; the count before it is sent by all.
_UNMERGED_PURGES = frozenset(
    statement_shape(sql)
    for sql in (
        "DELETE FROM loom.memory_embeddings WHERE (org = 'o') AND (namespace = 'n')"
        " AND (agent = 'a') AND (user_id = '-') AND (session_id = '-') AND (memory_key = 'k')"
        " AND (((if(match(content_sha256, '^[0-9a-f]{64}$'), content_sha256 != 'live',"
        " (content_excerpt NOT IN _CAST(['excerpt'], 'Array(String)'))))"
        " AND ((version <= _CAST(1, 'UInt64')) OR (NOT (match(content_sha256, '^[0-9a-f]{64}$')))))"
        " OR (content_sha256 = 'redacted')) AND (NOT ((content_excerpt = '') AND (embedding_dim = 0)"
        " AND empty(entities) AND empty(concepts))) SETTINGS lightweight_deletes_sync = 2",
    )
)
# Tags a request replaces its own with (`set_query_tag` in
# server/memory/store/refusals.py): its statements from there on hold no request id.
_SWITCHED_TAGS = [
    "memory.retire_orphan_vector",
    "memory.shared_consent",
    "memory.retire_orphan_shared",
]
# The storage authority whose statements are read. Under the Postgres authority a
# write's inserts are sent by its process's publication batch
# (server/memory/store/pg_batch.py), under a tag that names no request.
_AUTHORITY = "clickhouse"


def _tagged(q: str = "") -> str:
    """The statements of a request: the ones under its tag, and the ones under a tag
    it switched to that started between its send and its answer. A flush ClickHouse
    runs for queued inserts is not one: it holds the rows of whichever requests
    queued before it ran, under the tag of one of them."""
    word, started = f"splitByChar(' ', {q}log_comment)[1]", f"{q}query_start_time_microseconds"
    return (
        f"({q}log_comment = {{tag:String}} OR startsWith({q}log_comment, {{tag_sp:String}}) "
        f"OR (has({{switched:Array(String)}}, {word}) "
        f"AND {started} >= fromUnixTimestamp64Micro({{sent:Int64}}) "
        f"AND {started} <= fromUnixTimestamp64Micro({{answered:Int64}}))) "
        f"AND {q}query_kind != 'AsyncInsertFlush'"
    )


_LOGGED = f"""
SELECT q.type AS type, q.query_kind AS query_kind, q.tables AS tables,
       q.written_rows AS written_rows, q.Settings AS settings, q.query AS query,
       groupArrayIf(concat(v.view_name, ':', toString(v.written_rows)), v.view_name != '')
           AS views
FROM system.query_log AS q
LEFT JOIN system.query_views_log AS v ON v.initial_query_id = q.query_id
WHERE q.type != 'QueryStart' AND {_tagged("q.")}
GROUP BY q.query_id, q.type, q.query_kind, q.tables, q.written_rows, q.Settings, q.query
"""
# A statement that failed before it started has no `QueryStart` row.
_RUNNING = f"""
SELECT countIf(type = 'QueryStart')
     - countIf(type IN ('QueryFinish', 'ExceptionWhileProcessing'))
FROM system.query_log
WHERE {_tagged()}
"""


def _micros(seconds: float) -> int:
    return int(seconds * 1_000_000)


async def _logged(ch_client: Any, tag: str, sent: float, answered: float) -> list[dict[str, Any]]:
    """Every ended statement of the request tagged `tag`, sent at `sent` and answered
    at `answered`, once none is running and none was added for `_QUIET_S`: a request
    may leave statements running after its answer, and start others."""
    # A statement digest may follow the tag.
    params = {"tag": tag, "tag_sp": f"{tag} ", "switched": _SWITCHED_TAGS}
    params.update(sent=_micros(sent), answered=_micros(answered))
    deadline = time.monotonic() + _SETTLE_S
    seen, quiet_since = -1, time.monotonic()
    while True:
        ch_client.command("SYSTEM FLUSH LOGS query_log, query_views_log")
        running = int(ch_client.query(_RUNNING, parameters=params).first_row[0])
        ended = list(ch_client.query(_LOGGED, parameters=params).named_results())
        now = time.monotonic()
        if running != 0 or len(ended) != seen:
            seen, quiet_since = len(ended), now
        elif now - quiet_since >= _QUIET_S:
            return ended
        assert now < deadline, f"{tag}: {running} statements still run"
        await asyncio.sleep(0.2)


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        yield client


async def _sent_once(op: str, http: httpx.AsyncClient, ch_client: Any) -> Counter[str]:
    """The statements of the op's second send in a fresh org, as counted lines."""
    ident = {"org": unique_org("shapes"), "namespace": _NS, "agent": "bot"}

    async def call(name: str, body: dict[str, Any], request_id: str = "") -> dict[str, Any]:
        r = await http.post(f"/v1/{name}", json=body, headers={"X-Request-Id": request_id})
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    fills_caches, read = await _BODIES[op](call, ident)
    wire_op = _WIRE_OP.get(op, op)
    await call(wire_op, fills_caches)
    request_id = secrets.token_hex(8)
    sent = time.time()
    await call(wire_op, read, request_id)
    rows = await _logged(ch_client, f"{wire_op} {request_id}", sent, time.time())
    failed = [r["query"][:200] for r in rows if r["type"] != "QueryFinish"]
    assert not failed, f"{op}: a statement of the request failed: {failed}"
    return shape_counts(rows, _REFRESH_READS | _UNMERGED_PURGES)


async def _require_code_repository(http: httpx.AsyncClient) -> None:
    """Fail unless the server lists a code repository: `code.repos` lists the entries
    `memory.search` asks for before it reads a hit's code links, and this process's
    environment says nothing about the server's. Never a skip: every CI job that runs
    these cases configures one, so a skip would turn the check off unseen."""
    r = await http.post("/v1/code.repos", json={"fields": ["namespace"]})
    if r.status_code == 200 and r.json().get("repos"):
        return
    answered = "" if r.status_code == 200 else f" (code.repos: {r.status_code} {r.text[:200]})"
    pytest.fail(
        f"the server at LOOM_BASE_URL lists no code repository{answered}, so memory.search "
        "sends no read of loom.memory_code_links and the snapshot files are not this "
        "server's statements; start it with LOOM_CODE_ORG, LOOM_CODE_NAMESPACE and "
        "LOOM_CODE_REPO as .github/workflows/ci.yml sets them",
        pytrace=False,
    )


async def _check(op: str, http: httpx.AsyncClient, ch_client: Any) -> None:
    authority = str((await http.get("/v1/health")).json()["storage_authority"])
    if authority != _AUTHORITY:
        pytest.skip(
            f"the server runs the {authority} storage authority: the statements read "
            f"and the snapshot files are those of the {_AUTHORITY} authority"
        )
    await _require_code_repository(http)
    update = bool(os.environ.get("LOOM_UPDATE_WRITE_SHAPES"))
    folder, name = SNAPSHOTS / authority, f"{op}.txt"
    path = folder / name
    assert update or path.is_file(), (
        f"tests/snapshots/write_statement_shapes/{authority}/{name} is missing: "
        "run `make write-shapes` and commit it"
    )
    stored = None if update else path.read_text(encoding="utf-8")
    common = await _sent_once(op, http, ch_client)
    text = "\n".join(shape_lines(common)) + "\n"
    for _ in range((_UPDATE_REPEATS if update else _REPEATS) - 1):
        if text == stored:
            return
        common &= await _sent_once(op, http, ch_client)
        text = "\n".join(shape_lines(common)) + "\n"
    if update:
        folder.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return
    assert stored is not None
    diff = "".join(
        difflib.unified_diff(
            stored.splitlines(keepends=True),
            text.splitlines(keepends=True),
            f"{authority}/{name}",
            "this server",
        )
    )
    assert text == stored, (
        f"{op} sends other statements than its snapshot holds; if the change is meant, "
        f"run `make write-shapes` and commit the file:\n{diff}"
    )


@pytest.mark.parametrize("op", WRITES)
async def test_shape_matches_snapshot(op: str, http: httpx.AsyncClient, ch_client: Any) -> None:
    # Fails when the write issues another statement, fires another view, writes another
    # row or sends another setting than its file holds.
    await _check(op, http, ch_client)


@pytest.mark.parametrize("op", READS)
async def test_read_shape_without_time_field(
    op: str, http: httpx.AsyncClient, ch_client: Any
) -> None:
    # Fails when a read sent with no time field issues another statement or sends
    # another setting than its file holds.
    await _check(op, http, ch_client)


async def test_a_statement_that_failed_before_it_started_is_reported(ch_client: Any) -> None:
    # Fails when a statement ClickHouse refused before running it is waited for as one
    # that still runs: it has no `QueryStart` row, and the request's rows must hold it
    # as a failed statement.
    tag = f"shapes.refused {secrets.token_hex(8)}"
    sent = time.time()
    with pytest.raises(Exception, match="UNKNOWN_FUNCTION"):
        ch_client.command("SELECT no_such_function_of_loom()", settings={"log_comment": tag})
    rows = await _logged(ch_client, tag, sent, time.time())
    assert [r["type"] for r in rows] == ["ExceptionBeforeStart"]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        pytest.param(200, {"repos": []}, id="no repository listed"),
        pytest.param(503, {"error": "the listing is unavailable"}, id="listing unanswered"),
    ],
)
async def test_a_server_that_lists_no_code_repository_is_refused(
    status: int, body: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a rewrite against a server that lists no code repository, or whose
    # listing does not answer, sends the op and writes a file without the read of
    # `loom.memory_code_links`.
    paths: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"storage_authority": _AUTHORITY})
        if request.url.path == "/v1/code.repos":
            return httpx.Response(status, json=body)
        return httpx.Response(404)

    monkeypatch.setenv("LOOM_UPDATE_WRITE_SHAPES", "1")
    monkeypatch.setitem(globals(), "SNAPSHOTS", tmp_path)
    transport = httpx.MockTransport(answer)
    async with httpx.AsyncClient(transport=transport, base_url="http://loom") as client:
        with pytest.raises(pytest.fail.Exception, match="LOOM_CODE_REPO"):
            await _check("memory.search", client, None)
    assert paths == ["/v1/health", "/v1/code.repos"]
    assert os.listdir(tmp_path) == []
