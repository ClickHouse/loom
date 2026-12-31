"""The scope `derived`, a namespace's derived shadow, on a real ClickHouse through the
operations served in this process: `knowledge.vector_search_set` and
`knowledge.vector_search_status` (`server/knowledge/app/vector_search_option.py`), the
status's existence read of the namespace and its shadow (`methods.classes_present`), a
document search that reads a shadow by its own method (`search._shadow_parts`), one
that reads a filled shadow from the coded copy by the reader's label sets
(`server/knowledge/app/shadow_copy.py`), the shadow's clusters trained within its label
sets and a search routed by them (`server/knowledge/app/shadow_clusters.py`), the same
for a shadow's memories (`server/memory/app/shadow_clusters.py`), and a declassified
document's move out of a shadow (`chunk_writes.copy_revision`).

A defect these fail on: a set of a graph on the scope, of clusters on a class whose copy
holds no shadow's rows, or of a class no shadow holds rows of, that answers anything but
its refusal or writes a row; a dry run of clusters that writes a row; clusters that
serve before their check, hold rows of two label sets, or read below the recall floor
against the exact neighbours the label predicate admits, or a routed read that serves a
reader missing an input any row of that input's set, of documents or of memories; a
memory written once a shadow's clusters serve that its writer copies outside its label
set's fresh tier, or that a reader of its input misses; a scan's row written anywhere
but under the target; a status that leaves out the scope of a class the shadow holds
rows of, lists it for one it holds none of, counts no rows of a shadow that holds them,
shows a viewer its rows or refusals, or names the shadow; and a document search that
serves none of a shadow's chunks to a reader of every namespace they came from once the
shadow's method differs from its target's, or serves them to a reader of the target
alone; a shadow's copy row outside its chunk's label set, a filled shadow read other
than by the key ranges of set 0 and the reader's label sets, a row an older writer left
in set 0 that is not served before the re-stamp, or not moved into its label set by it;
and a move out of a shadow whose copy lacks a chunk that leaves the target with no copy
row of it.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.auth import namespace_labels
from server.core import ch, instances, label_scope, ratelimit
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index import budget, methods
from server.core.vectors.index import build as index_build
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.knowledge.app import chunk_writes, shadow_clusters, shadow_copy, shadow_routers
from server.knowledge.domain.vector_copy import COPY_COLUMNS
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import vector_copy as copy_repo
from server.memory.app import shadow_clusters as memory_shadow_clusters
from server.memory.app import vector_ivf_build as memory_ivf_build
from server.memory.app.retrieval import memory_vector_leg
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_copy as memory_copy_repo
from server.settings import settings
from tests.integration import _in_process, _vector_index
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.unit._fleet import lowest_live

pytestmark = pytest.mark.asyncio

SHADOW = "~derived"
VALUE = "The r1 incident review names three follow-ups for the platform team."
QUERY = "incident review follow-ups"
DOC = "notes/review.md"


@dataclass
class Served:
    """The operations over HTTP in this process, for one org with a restricted namespace
    `r1` and a target `c`, each name tagged so runs never share them."""

    http: httpx.AsyncClient
    org: str
    r1: str
    c: str
    mint: Any

    def token(self, *namespaces: str, role: str) -> str:
        """A person's token with `role` on `namespaces`."""
        return str(
            self.mint(
                org=self.org,
                namespaces=list(namespaces),
                roles=[role],
                subject=f"{role}-{uuid.uuid4().hex[:6]}@example.com",
                is_service_account=False,
            )
        )

    def bot(self, *namespaces: str) -> str:
        """A writer bot's token on `namespaces`."""
        subject = f"sa:derived-{uuid.uuid4().hex[:6]}"
        return str(self.mint(org=self.org, namespaces=list(namespaces), subject=subject))

    async def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        r = await self.http.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert SHADOW not in r.text, f"{op} named a shadow: {r.text[:400]}"
        return r

    async def ok(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(token, op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def set(
        self, token: str, cls: str, method: str, *, scope: str = "derived", dry_run: bool = False
    ) -> httpx.Response:
        body = {
            "namespace": self.c,
            "vector_class": cls,
            "scope": scope,
            "method": method,
            "dry_run": dry_run,
        }
        return await self.post(token, "knowledge.vector_search_set", body)

    async def scopes(self, token: str, cls: str | None = None) -> dict[str, dict[str, Any]]:
        """Each listed class's scopes by id, as `<class>/<scope>`."""
        body: dict[str, Any] = {"namespace": self.c}
        if cls:
            body["vector_class"] = cls
        status = await self.ok(token, "knowledge.vector_search_status", body)
        return {
            f"{block['vector_class']}/{s['scope']}": s
            for block in status["classes"]
            for s in block["scopes"]
        }


@pytest.fixture
async def served(monkeypatch: pytest.MonkeyPatch, mint_test_token: Any) -> AsyncIterator[Served]:
    """The real operations over HTTP in this process (`serving`)."""
    async with serving(monkeypatch, mint_test_token) as s:
        yield s


@contextlib.asynccontextmanager
async def serving(monkeypatch: pytest.MonkeyPatch, mint_test_token: Any) -> AsyncIterator[Served]:
    """The real operations, gates, handlers and label scope over HTTP in this process, on
    a server that requires a token, every replica current. It records no read: each
    labelled write here declares its label."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.memory.app import run_reads
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    async def gate() -> str:
        return "closed"

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    lowest_live(monkeypatch, instances.schema_version())  # this process sends no heartbeat
    monkeypatch.setattr(run_reads, "gate", gate)
    # The loader boot installs, with the memory plane's writer rules; put back after.
    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(namespace_labels, "_bot_of", namespace_labels._bot_of)
    namespace_labels.install(bot_of=run_reads.bot_family)
    tag = uuid.uuid4().hex[:6]
    async with _in_process.stores():
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=_in_process.BASE_URL, timeout=60.0
        ) as http:
            yield Served(
                http, unique_org("derived-scope"), f"r1-{tag}", f"c-{tag}", mint_test_token
            )
    set_current_auth(None)


def _refused(r: httpx.Response, reason: str) -> None:
    assert r.status_code == 422, r.text[:400]
    assert r.json()["detail"]["reason"] == reason, r.text[:400]


async def _conversation_slots(org: str) -> list[tuple[str, str, str]]:
    rows = await ch.get_client().query_all(
        "SELECT namespace, slot, value FROM loom.conversations_vector_state FINAL"
        " WHERE org = {org:String} ORDER BY namespace, slot",
        {"org": org},
    )
    return [(str(r["namespace"]), str(r["slot"]), str(r["value"])) for r in rows]


async def test_the_scope_refuses_what_a_shadow_cannot_serve_and_writes_a_scan_under_the_target(
    served: Served,
) -> None:
    s = served
    admin = s.token(s.c, role="admin")
    # Seven sets, under the op's limit per namespace; the unit cases cover each refusal
    # as a dry run too.
    for cls in ("documents", "memory", "conversations"):
        _refused(await s.set(admin, cls, "hnsw"), "label_predicate")
    _refused(await s.set(admin, "conversations", "ivf"), "method_unavailable")
    _refused(await s.set(admin, "code", "exact"), "no_derived_scope")
    dry = await s.set(admin, "conversations", "exact", dry_run=True)
    assert dry.status_code == 200, dry.text[:400]
    # The shadow holds no rows and no refusal or dry run wrote one: no scope is listed.
    assert "conversations/derived" not in await s.scopes(admin, "conversations")
    assert await _conversation_slots(s.org) == []

    wrote = await s.set(admin, "conversations", "exact")
    assert wrote.status_code == 200, wrote.text[:400]
    assert await _conversation_slots(s.org) == [(s.c, "method/conversations/derived", "exact")]
    derived = (await s.scopes(admin, "conversations"))["conversations/derived"]
    assert (derived["configured"], derived["serving"], derived["source"]) == (
        "exact",
        "exact",
        "override",
    )
    assert set(derived["refused"]) == {"hnsw", "ivf"}
    seen = (await s.scopes(s.token(s.c, role="viewer"), "conversations"))["conversations/derived"]
    assert (seen["configured"], seen["rows"], seen["refused"]) == ("exact", None, {})


async def test_a_shadows_rows_list_its_scopes_and_a_search_reads_it_by_its_own_method(
    served: Served,
) -> None:
    s = served
    bot = s.bot(s.r1, s.c)
    # A bot's write declares where its content came from: `[]` for outside Loom.
    incident = {"namespace": s.r1, "agent": "x", "memory_key": "incident", "value": VALUE}
    await s.ok(bot, "memory.set", {**incident, "labels": []})
    summary = {**incident, "namespace": s.c, "memory_key": "summary", "labels": [s.r1]}
    out = await s.ok(bot, "memory.set", summary)
    assert (out["label_checked"], out["input_namespaces"]) == (True, [s.r1]), out
    page = {"namespace": s.c, "source_uri": DOC, "title": "Review", "content": VALUE}
    out = await s.ok(bot, "knowledge.upsert", {**page, "labels": [s.r1]})
    assert out["input_namespaces"] == [s.r1], out

    # An admin of the target alone reads the shadow's rows of each class it holds.
    admin = s.token(s.c, role="admin")
    listed = await s.scopes(admin)
    for cls in ("documents", "memory"):
        assert (listed[f"{cls}/derived"]["rows"] or 0) > 0, listed[f"{cls}/derived"]
    memory = listed["memory/derived"]
    assert (memory["source"], memory["reason"] or None) == ("default", None), memory
    assert "conversations/derived" not in listed

    # The target reads codes first and its shadow at full precision: a reader of both
    # namespaces is served the shadow's chunk, a reader of the target alone is not.
    for scope, method in (("", "codes_first"), ("derived", "exact")):
        r = await s.set(admin, "documents", method, scope=scope)
        assert r.status_code == 200, r.text[:400]
    both, alone = s.token(s.c, s.r1, role="viewer"), s.token(s.c, role="viewer")
    asked = {"namespace": s.c, "query": QUERY, "top_k": 10}

    async def served_to(token: str) -> bool:
        out = await s.ok(token, "knowledge.search", asked)
        return any(h.get("source_uri") == DOC for h in out.get("results", []))

    await eventually(lambda: served_to(both), max_wait=30.0, description="the shadow's chunk")
    assert not await served_to(alone)


async def _labelled_page(s: Served) -> None:
    """A page of the target, written by a bot that read `r1`: stored in the shadow."""
    bot = s.bot(s.r1, s.c)
    page = {"namespace": s.c, "source_uri": DOC, "title": "Review", "content": VALUE}
    out = await s.ok(bot, "knowledge.upsert", {**page, "labels": [s.r1]})
    assert out["input_namespaces"] == [s.r1], out


async def _shadow_copy_rows(s: Served) -> list[tuple[int, int]]:
    """The (set, label set) of each of the shadow's copy rows."""
    rows = await ch.get_client().query_all(
        "SELECT set_id, label_set_id FROM loom.chunk_ivf"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": s.org, "ns": s.c + SHADOW},
    )
    return sorted((int(r["set_id"]), int(r["label_set_id"])) for r in rows)


async def copy_to_set_0(org: str, shadow: str, uri: str = "") -> None:
    """A second copy row in set 0 for each chunk of `shadow`, or of its document `uri`, as a
    build before derived shadows leaves one."""
    columns = (*COPY_COLUMNS, *STAMP_COLUMNS)
    set_0 = ", ".join("0" if c == "set_id" else c for c in columns)
    await ch.get_client().execute(
        f"INSERT INTO loom.chunk_ivf ({', '.join(columns)}) SELECT {set_0} FROM loom.chunk_ivf"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND ({uri:String} = '' OR source_uri = {uri:String})",
        params={"org": org, "ns": shadow, "uri": uri},
    )


async def mark_filled(s: Served) -> None:
    """The target's row of its shadow's copy, `ready` for the serving model, as a fill
    whose walk sent no statement writes it: its walk's start stamped with its mark, since
    a row that records none is stale (`shadow_copy.stale`)."""
    await index_state.write_slot(
        DOCUMENT_INDEX,
        s.org,
        s.c,
        methods.SHADOW_COPY_SLOT,
        vi.READY,
        detail=json.dumps({"model": get_embedder().model_name}),
        stamp=(vi.READY_AT, vi.STARTED_AT),
        actor=DOCUMENT_INDEX.actor,
    )
    index_state.forget(DOCUMENT_INDEX, s.org)


def _ranges_read(monkeypatch: pytest.MonkeyPatch) -> list[list[tuple[str, int]]]:
    """The key ranges each search of a shadow's copy reads whole, as it binds them."""
    read: list[list[tuple[str, int]]] = []
    real = copy_repo.shadow_ranges_sql

    def recorded(pairs: Any, whole: Any, params: dict[str, Any], *, clusters: Any = ()) -> str:
        read.append(list(pairs))
        return real(pairs, whole, params, clusters=clusters)

    monkeypatch.setattr(copy_repo, "shadow_ranges_sql", recorded)
    return read


Routes = list[tuple[list[tuple[str, int]], list[tuple[str, int, int]]]]


def routes_read(monkeypatch: pytest.MonkeyPatch) -> Routes:
    """The key ranges each search of a shadow's copy reads: the (shadow, set) pairs it
    reads whole and the (shadow, set, cluster) ranges it routes to, as it binds them."""
    read: Routes = []
    real = copy_repo.shadow_ranges_sql

    def recorded(pairs: Any, whole: Any, params: dict[str, Any], *, clusters: Any = ()) -> str:
        read.append((list(pairs), list(clusters)))
        return real(pairs, whole, params, clusters=clusters)

    monkeypatch.setattr(copy_repo, "shadow_ranges_sql", recorded)
    return read


async def _served_to(s: Served, token: str) -> bool:
    out = await s.ok(token, "knowledge.search", {"namespace": s.c, "query": QUERY, "top_k": 10})
    return any(h.get("source_uri") == DOC for h in out.get("results", []))


async def test_a_filled_shadow_is_read_from_the_copy_by_the_readers_label_sets(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write copies the shadow's chunks in their label set; once the fill marks the
    shadow, a reader of every input is served its chunk through the copy, within set 0 and
    that label set, and a reader missing one input reads no range of it and is served none
    of its rows."""
    s = served
    await _labelled_page(s)
    rows = await _shadow_copy_rows(s)
    assert rows and all(set_id == label != 0 for set_id, label in rows), rows
    width = await copy_repo.copy_width()
    model = get_embedder().model_name
    done = await shadow_copy.fill_one(
        s.org, s.c + SHADOW, model=model, width=width, after=shadow_copy.START, spent=lambda: False
    )
    assert done == shadow_copy.FILLED
    assert await _shadow_copy_rows(s) == rows  # every chunk had its row: nothing copied
    index_state.forget(DOCUMENT_INDEX, s.org)
    read = _ranges_read(monkeypatch)

    both, alone = s.token(s.c, s.r1, role="viewer"), s.token(s.c, role="viewer")
    await eventually(lambda: _served_to(s, both), max_wait=30.0, description="the shadow's chunk")
    label = rows[0][1]
    assert read and read[-1] == [(s.c + SHADOW, 0), (s.c + SHADOW, label)], read
    read.clear()
    assert not await _served_to(s, alone)
    assert read == []


async def test_a_shadows_set_0_rows_are_served_before_the_restamp_and_stamped_after(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy row the copy back-fill of a build before derived shadows left in set 0 is
    served to a reader of every input through the range of set 0, to no other reader,
    before the re-stamp; the re-stamp moves it into its label set, where it is served the
    same."""
    s = served
    await _labelled_page(s)
    stamped = await _shadow_copy_rows(s)
    client = ch.get_client()
    scope = {"org": s.org, "ns": s.c + SHADOW}
    await copy_to_set_0(s.org, s.c + SHADOW)
    await client.execute(
        "DELETE FROM loom.chunk_ivf WHERE org = {org:String} AND namespace = {ns:String}"
        " AND set_id != 0",
        params=scope,
        settings={"lightweight_deletes_sync": 2},
    )
    assert await _shadow_copy_rows(s) == [(0, label) for _, label in stamped]
    await mark_filled(s)
    read = _ranges_read(monkeypatch)

    both, alone = s.token(s.c, s.r1, role="viewer"), s.token(s.c, role="viewer")
    await eventually(lambda: _served_to(s, both), max_wait=30.0, description="the set-0 row")
    assert read, "the shadow was not read from the copy"
    assert not await _served_to(s, alone)

    model = get_embedder().model_name

    async def started() -> None:
        return None

    moved = await copy_repo.restamp_shadow(s.org, s.c + SHADOW, model=model, started=started)
    assert moved == len(stamped)
    assert await _shadow_copy_rows(s) == stamped
    assert await _served_to(s, both)
    assert not await _served_to(s, alone)


async def test_a_move_out_of_an_unfilled_shadow_copies_each_chunks_vector(
    served: Served,
) -> None:
    """A shadow's copy may lack a chunk until its fill, as one an older writer stored
    does: a declassified document's move out of such a shadow takes each copy row's
    vector from the shadow's chunk, so the target holds a copy row, in set 0, for every
    chunk the move copies."""
    s = served
    await _labelled_page(s)
    client = ch.get_client()
    shadow = s.c + SHADOW
    await client.execute(
        "DELETE FROM loom.chunk_ivf WHERE org = {org:String} AND namespace = {ns:String}",
        params={"org": s.org, "ns": shadow},
        settings={"lightweight_deletes_sync": 2},
    )
    live = await documents_repo.get_one(s.org, shadow, DOC, own_write=True)
    assert live is not None
    version = documents_repo.version_past(live.version)
    assert await chunk_writes.copy_revision(
        s.org,
        shadow,
        DOC,
        revision=live.revision,
        upto_version=live.version,
        to_namespace=s.c,
        to_version=version,
        to_revision=live.revision,
        labels=(0, []),
    )
    chunks = await client.query_one(
        "SELECT count() AS n FROM loom.chunks WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String} AND embedding_dim > 0",
        {"org": s.org, "ns": shadow, "uri": DOC},
    )
    copied = await client.query_one(
        "SELECT count() AS n, countIf(set_id = 0 AND label_set_id = 0) AS unlabelled"
        " FROM loom.chunk_ivf WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri = {uri:String} AND doc_version = {v:UInt64} AND L2Norm(embedding) > 0",
        {"org": s.org, "ns": s.c, "uri": DOC, "v": version},
    )
    assert chunks is not None and copied is not None
    assert int(chunks["n"]) > 0
    assert int(copied["n"]) == int(copied["unlabelled"]) == int(chunks["n"]), (chunks, copied)


# The topics of the pages each label set of the clusters' cases holds, each of words its
# own, so a set's rows fall into one cluster a topic and a query of a topic routes to its
# cluster alone; the rows of each set, and the scan threshold the cases set to it: every
# set of that many rows takes `len(TOPICS)` clusters of `CLUSTER_ROWS` rows, and a
# read's clamp, at the threshold, keeps every cluster of such a set.
TOPICS = (
    "harbor ferry tide lighthouse mooring",
    "orchard pruning blossom harvest cider",
    "glacier crevasse moraine icefall summit",
    "violin rosin bow concerto rehearsal",
)
CLUSTER_ROWS = 12
SET_ROWS = CLUSTER_ROWS * len(TOPICS)


def cluster_scale(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan threshold and cluster size of a shadow of `SET_ROWS` rows a set."""
    monkeypatch.setattr(settings, "vector_method_threshold_documents", SET_ROWS)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", CLUSTER_ROWS)


async def clustered_pages(s: Served, bot: str, label: str, *, mark: str = "") -> list[str]:
    """`SET_ROWS` pages of the target, each of one of `TOPICS` in turn, written by `bot`
    from a read of `label` alone, so each is stored in the shadow in that label set; the
    addresses. `mark` is a word of the first page alone. The pages outnumber the burst of
    the op's rate limit, so the target's and the org's are raised first."""
    limiter, limit = ratelimit.get_limiter(), ratelimit.Limit(capacity=1000, rate=100)
    op_class = ratelimit.op_class_for("knowledge.upsert")
    limiter.set_namespace_limit(s.c, op_class, limit)
    limiter.set_org_limit(s.org, op_class, limit)
    uris = []
    for i in range(SET_ROWS):
        uri = f"notes/{label}/{i:02d}.md"
        words = f"{mark} " if mark and not i else ""
        topic = TOPICS[i % len(TOPICS)]
        content = f"{words}{topic}. The {topic.split()[0]} log, entry {i // len(TOPICS)}."
        page = {"namespace": s.c, "source_uri": uri, "title": f"Log {i}", "content": content}
        out = await s.ok(bot, "knowledge.upsert", {**page, "labels": [label]})
        assert out["input_namespaces"] == [label], out
        uris.append(uri)
    return uris


async def build_shadow_clusters(org: str, target: str) -> list[str]:
    """Turns of the shadow's `ivf` build, each as a pass of the index worker runs it over
    the state it reads, until the build is `ready`; the outcomes. The process's cached
    state and clusters are dropped after, as they were read while the build ran, so a
    search that follows routes by the generation the build serves."""
    embedder = get_embedder()
    outcomes: list[str] = []

    async def none_in_flight() -> budget.Flights:
        return budget.Flights()

    async def ready() -> bool:
        rows = await index_state.read_slots(DOCUMENT_INDEX, list(shadow_clusters.SLOTS), org=org)
        env = shadow_clusters.Pass(
            model=embedder.model_name,
            dim=int(embedder.dim),
            slots={(str(r["org"]), str(r["namespace"]), str(r["slot"])): r for r in rows},
            states={},
            started=time.monotonic(),
            flights=none_in_flight,
        )
        outcomes.append(await shadow_clusters.turn(env, org, target))
        return outcomes[-1] == vi.READY

    await eventually(ready, max_wait=120.0, interval=1.0, description="the shadow's clusters")
    index_state.forget(DOCUMENT_INDEX, org)
    shadow_routers.reset_cache()
    return outcomes


async def _slot(org: str, target: str, slot: str) -> dict[str, Any]:
    rows = await index_state.read_slots(DOCUMENT_INDEX, [slot], org=org, namespace=target)
    return rows[0] if rows else {}


Key = tuple[str, int, int]


async def exact_top_k(org: str, shadow: str, set_id: int, vector: list[float]) -> dict[Key, float]:
    """The exact `vi.RECALL_NEIGHBOURS` nearest rows of `vector` among those the label
    predicate gives a reader of `set_id` alone, set 0 and that set, at full precision: a
    statement of its own, apart from the build's and the search's."""
    rows = await ch.get_client().query_all(
        "SELECT source_uri, chunk_idx, doc_version, cosineDistance(embedding, {q:Array(Float32)})"
        " AS d FROM loom.chunk_ivf WHERE org = {org:String} AND namespace = {ns:String}"
        " AND set_id IN (0, {set:UInt64}) AND hidden = 0 ORDER BY d ASC LIMIT {k:UInt32}",
        {"org": org, "ns": shadow, "q": vector, "set": set_id, "k": vi.RECALL_NEIGHBOURS},
    )
    return {
        (str(r["source_uri"]), int(r["chunk_idx"]), int(r["doc_version"])): float(r["d"])
        for r in rows
    }


def ranked_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[float], dict[Key, float]]]:
    """The query vector and the nearest `vi.RECALL_NEIGHBOURS` copy rows of each ranking a
    search sends that reads a shadow's clusters (`copy_repo.ranked`), as it ranked them."""
    read: list[tuple[list[float], dict[Key, float]]] = []
    real = copy_repo.ranked

    async def recorded(where: list[str], params: dict[str, Any], **kw: Any) -> Any:
        rows = await real(where, params, **kw)
        if "shadow_clusters" in " ".join(where):
            top = sorted(rows, key=lambda r: float(r["distance"]))[: vi.RECALL_NEIGHBOURS]
            keys = {
                (str(r["source_uri"]), int(r["chunk_idx"]), int(r["doc_version"])): float(
                    r["distance"]
                )
                for r in top
            }
            read.append((list(params["q"]), keys))
        return rows

    monkeypatch.setattr(copy_repo, "ranked", recorded)
    return read


async def test_clusters_on_a_shadow_serve_its_label_sets_once_their_recall_is_checked(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run of `ivf` on the documents scope `derived` writes nothing; the set queues
    the build under the target. The build clusters each label set within itself and
    serves once its recall check passes. A search routes each set the reader holds by its
    clusters, reading fewer than all of them at one probe, and recall@10 of what it ranks
    reaches the floor against the exact neighbours the label predicate admits; a reader
    missing one input is served no row of that input's set, and a reader of the target
    alone none of the shadow."""
    s = served
    cluster_scale(monkeypatch)
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    r2 = "r2-" + s.r1.split("-", 1)[1]
    bot = s.bot(s.r1, r2, s.c)
    first = await clustered_pages(s, bot, s.r1)
    second = await clustered_pages(s, bot, r2)
    await mark_filled(s)
    admin = s.token(s.c, role="admin")
    ivf_slots = (methods.SHADOW_BUILD_SLOT, methods.SHADOW_METHOD_SLOT)

    dry = await s.set(admin, "documents", "ivf", dry_run=True)
    assert dry.status_code == 200, dry.text[:400]
    assert [await _slot(s.org, s.c, slot) for slot in ivf_slots] == [{}, {}]
    wrote = await s.set(admin, "documents", "ivf")
    assert wrote.status_code == 200, wrote.text[:400]
    assert [(await _slot(s.org, s.c, slot))["value"] for slot in ivf_slots] == [
        vi.QUEUED,
        vi.IVF,
    ]

    outcomes = await build_shadow_clusters(s.org, s.c)
    assert outcomes[-1] == vi.READY, outcomes
    built = await _slot(s.org, s.c, methods.SHADOW_BUILD_SLOT)
    assert built["detail"]["recall"] >= vi.RECALL_FLOOR_METHOD, built
    named = await _slot(s.org, s.c, methods.SHADOW_GENERATION_SLOT)
    assert methods.generation_of(named["value"]) == built["detail"]["generation"], named
    runs = {int(set_id): (int(lo), int(hi)) for set_id, lo, hi in named["detail"]["sets"]}
    shadow = s.c + SHADOW
    stored = await ch.get_client().query_all(
        "SELECT source_uri, set_id, cid FROM loom.chunk_ivf"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": s.org, "ns": shadow},
    )
    assert len(runs) == 2 and len(stored) == 2 * SET_ROWS
    assert all(hi - lo + 1 == len(TOPICS) for lo, hi in runs.values()), runs
    # Every row in a cluster of its own set's run: no cluster holds two sets' rows.
    for r in stored:
        lo, hi = runs[int(r["set_id"])]
        assert lo <= int(r["cid"]) <= hi, r
    sets = {str(r["source_uri"]): int(r["set_id"]) for r in stored}
    set_1, set_2 = sets[first[0]], sets[second[0]]

    routes = routes_read(monkeypatch)
    ranked = ranked_reads(monkeypatch)
    every = s.token(s.c, s.r1, r2, role="viewer")
    one, alone = s.token(s.c, s.r1, role="viewer"), s.token(s.c, role="viewer")

    async def uris(token: str, query: str = QUERY) -> set[str]:
        out = await s.ok(token, "knowledge.search", {"namespace": s.c, "query": query, "top_k": 10})
        return {str(h.get("source_uri")) for h in out.get("results", [])}

    async def every_served() -> bool:
        return bool(await uris(every) & {*first, *second})

    await eventually(every_served, max_wait=30.0, description="the shadow's rows")
    assert any(probed for _pairs, probed in routes), routes

    # Recall@10 of what a search of each topic ranks, as a reader of the first set alone,
    # against the exact neighbours the label predicate admits; one probe reads fewer than
    # all of the set's clusters.
    routes.clear()
    ranked.clear()
    for topic in TOPICS:
        seen = await uris(one, topic)
        assert seen & set(first) and not seen & set(second), seen
    routed_sets = {k for _pairs, probed in routes for _ns, k, _c in probed}
    assert routed_sets == {set_1}, routes
    assert all(set_2 not in {k for _ns, k in pairs} for pairs, _probed in routes), routes
    lo, hi = runs[set_1]
    probed_clusters = [{c for _ns, _k, c in probed if lo <= c <= hi} for _p, probed in routes]
    assert probed_clusters and all(len(c) < len(TOPICS) for c in probed_clusters), routes
    assert ranked, "no search ranked the shadow's clusters"
    hits = wanted = 0
    for vector, top in ranked:
        got, of = vi.neighbours_found(top, await exact_top_k(s.org, shadow, set_1, vector))
        hits, wanted = hits + got, wanted + of
    assert vi.recall(hits, wanted) >= vi.RECALL_FLOOR_METHOD, (hits, wanted)
    assert not await uris(alone) & {*first, *second}


# The memories each label set of the memory case holds, each of a text unlike every
# other's, so the write path judges none a near duplicate of another.
MEMORIES = 12
SYLLABLES = ("ka", "lo", "mi", "ren", "tu", "sha", "vor", "pel", "dan", "qui", "zor", "bex")


def memory_text(label: str, i: int) -> str:
    rng = random.Random(f"{label}-{i}")
    words = " ".join("".join(rng.choice(SYLLABLES) for _ in range(3)) for _ in range(8))
    return f"{words}: the {TOPICS[i % len(TOPICS)]} log"


async def shadow_memories(s: Served, bot: str, label: str) -> list[str]:
    """`MEMORIES` memories of the target, written by `bot` from a read of `label` alone,
    so each is stored in the shadow in that label set; their keys."""
    keys = []
    for i in range(MEMORIES):
        key = f"{label}-{i:02d}"
        body = {"namespace": s.c, "agent": "x", "memory_key": key, "value": memory_text(label, i)}
        out = await s.ok(bot, "memory.set", {**body, "labels": [label]})
        assert out["input_namespaces"] == [label], out
        keys.append(key)
    return keys


async def build_memory_shadow_clusters(org: str, target: str) -> list[str]:
    """Turns of the memory shadow's `ivf` build, each as a pass of the index worker runs
    it over the state it reads, until the build is `ready`; the outcomes."""
    embedder = get_embedder()
    outcomes: list[str] = []

    async def ready() -> bool:
        rows = await index_state.read_slots(
            MEMORY_INDEX, list(memory_shadow_clusters.SLOTS), org=org
        )
        env = memory_ivf_build.Pass(
            memory_ivf_build.FACTS,
            model=embedder.model_name,
            dim=int(embedder.dim),
            flights=budget.Flights(),
        )
        state = await index_state.build_state(memory_shadow_clusters.UNIT, org, target)
        slots = {(str(r["org"]), str(r["namespace"]), str(r["slot"])): r for r in rows}
        outcomes.append(await memory_shadow_clusters.turn(env, slots, state))
        return outcomes[-1] == vi.READY

    await eventually(ready, max_wait=180.0, interval=1.0, description="the memory clusters")
    return outcomes


async def _memory_slot(org: str, target: str, slot: str) -> dict[str, Any]:
    rows = await index_state.read_slots(MEMORY_INDEX, [slot], org=org, namespace=target)
    return rows[0] if rows else {}


ShadowRead = tuple[list[tuple[str, int]], list[tuple[str, int, int]], set[str]]


def memory_shadow_reads(monkeypatch: pytest.MonkeyPatch) -> list[ShadowRead]:
    """The key ranges each search's read of a shadow's memory copy takes, the (shadow,
    set) pairs it reads whole and the (shadow, set, cluster) ranges it routes to, and the
    memory keys it proposes."""
    read: list[ShadowRead] = []
    real = memory_copy_repo.shadow_candidates

    async def recorded(org: str, **kw: Any) -> list[dict[str, Any]]:
        found = await real(org, **kw)
        keys = {str(r["memory_key"]) for r in found}
        read.append((list(kw.get("pairs", ())), list(kw.get("clusters", ())), keys))
        return found

    monkeypatch.setattr(memory_copy_repo, "shadow_candidates", recorded)
    return read


async def test_clusters_on_a_memory_shadow_serve_its_label_sets_once_their_recall_is_checked(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run of `ivf` on the memory scope `derived` writes nothing; the set writes its
    rows under the target. The build copies the shadow's memories into their label sets,
    clusters each set within itself and serves once its recall check passes. Beside the
    target's own clusters a search reads the shadow's copy within set 0 and the sets the
    reader holds, each clustered set by its clusters; a reader missing one input is served
    no memory of that input's set, and a reader of the target alone none of the shadow. A
    memory written after the serve is copied by its writer into its label set's fresh
    tier, which the clustered read of a reader of that input probes."""
    s = served
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    # The test is the namespaces' only writer and no search holds an older state.
    monkeypatch.setattr(index_build, "whole_after_ms", lambda: 0)
    monkeypatch.setattr(index_build, "unread_after_ms", lambda: 0)
    r2 = "r2-" + s.r1.split("-", 1)[1]
    bot = s.bot(s.r1, r2, s.c)
    first = await shadow_memories(s, bot, s.r1)
    second = await shadow_memories(s, bot, r2)
    model = get_embedder().model_name
    sizes = await memory_shadow_clusters.source_set_rows(s.org, s.c, model=model)
    labelled = sorted(n for set_id, n in sizes.items() if set_id)
    assert len(labelled) == 2 and labelled[0] == labelled[1] > 0, sizes
    # Each label set holds the scan threshold's rows, four clusters' worth: the clamp at
    # the threshold keeps every cluster of a set, so the check can widen to all of them.
    monkeypatch.setattr(settings, "vector_method_threshold_memory", labelled[0])
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", labelled[0] // 4)
    admin = s.token(s.c, role="admin")
    ivf_slots = (methods.MEMORY_SHADOW_BUILD_SLOT, methods.MEMORY_SHADOW_METHOD_SLOT)

    dry = await s.set(admin, "memory", "ivf", dry_run=True)
    assert dry.status_code == 200, dry.text[:400]
    assert [await _memory_slot(s.org, s.c, slot) for slot in ivf_slots] == [{}, {}]
    wrote = await s.set(admin, "memory", "ivf")
    assert wrote.status_code == 200, wrote.text[:400]
    assert (await _memory_slot(s.org, s.c, methods.MEMORY_SHADOW_METHOD_SLOT))["value"] == vi.IVF

    outcomes = await build_memory_shadow_clusters(s.org, s.c)
    assert outcomes[-1] == vi.READY, outcomes
    built = await _memory_slot(s.org, s.c, methods.MEMORY_SHADOW_BUILD_SLOT)
    assert built["detail"]["recall"] >= vi.RECALL_FLOOR_METHOD, built
    named = await _memory_slot(s.org, s.c, methods.MEMORY_SHADOW_GENERATION_SLOT)
    assert methods.generation_of(named["value"]) == built["detail"]["generation"], named
    runs = {int(set_id): (int(lo), int(hi)) for set_id, lo, hi in named["detail"]["sets"]}
    shadow = s.c + SHADOW
    stored = await ch.get_client().query_all(
        "SELECT memory_key, set_id, cid FROM loom.memory_ivf"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": s.org, "ns": shadow},
    )
    assert len(runs) == 2 and len(stored) == sum(labelled), (runs, len(stored))
    # Every row in a cluster of its own set's run: no cluster holds two sets' rows.
    for r in stored:
        lo, hi = runs[int(r["set_id"])]
        assert lo <= int(r["cid"]) <= hi, r
    sets = {str(r["memory_key"]): int(r["set_id"]) for r in stored}
    set_1, set_2 = sets[first[0]], sets[second[0]]
    # A process keeps the state it read for a time: the build's end shows at once here.
    index_state.forget(MEMORY_INDEX, s.org)
    status = (await s.scopes(admin, "memory"))["memory/derived"]
    assert (status["configured"], status["serving"]) == (vi.IVF, vi.IVF), status

    # The target's own scopes serve their clusters, one each: the shadow's are read beside.
    await _vector_index.set_method(s.org, s.c, vi.IVF, spec=MEMORY_INDEX)
    await _vector_index.memory_ivf_until_ready(s.org, s.c)
    index_state.forget(MEMORY_INDEX, s.org)
    shadow_routers.reset_cache()
    memory_vector_leg.reset_caches()
    reads = memory_shadow_reads(monkeypatch)
    every = s.token(s.c, s.r1, r2, role="viewer")
    one, alone = s.token(s.c, s.r1, role="viewer"), s.token(s.c, role="viewer")

    async def keys(token: str, query: str) -> set[str]:
        out = await s.ok(token, "memory.search", {"namespace": s.c, "query": query, "top_k": 10})
        return {str(h.get("memory_key")) for h in out.get("results", [])}

    async def every_served() -> bool:
        return bool(await keys(every, memory_text(s.r1, 0)) & {*first, *second})

    await eventually(every_served, max_wait=30.0, description="the shadow's memories")
    assert any(probed for _pairs, probed, _keys in reads), reads

    reads.clear()
    seen = await keys(one, memory_text(s.r1, 0))
    assert seen & set(first) and not seen & set(second), seen
    assert reads, "the search read no shadow's copy"
    for pairs, probed, _keys in reads:
        assert set(pairs) <= {(shadow, 0), (shadow, set_1)}, reads
        assert {(ns, k) for ns, k, _c in probed} <= {(shadow, set_1)}, reads
        assert (shadow, set_2) not in pairs
    reads.clear()
    assert not await keys(alone, memory_text(s.r1, 0)) & {*first, *second}
    assert reads == []

    # A memory written once the clusters serve: its writer copies it into the fresh tier
    # of its own label set, which a reader of that input's clustered read probes.
    late, text = f"{s.r1}-late", memory_text(s.r1, MEMORIES)
    body = {"namespace": s.c, "agent": "x", "memory_key": late, "value": text}
    out = await s.ok(bot, "memory.set", {**body, "labels": [s.r1]})
    assert out["input_namespaces"] == [s.r1], out

    async def late_rows(table: str, columns: str) -> list[dict[str, Any]]:
        return await ch.get_client().query_all(
            f"SELECT DISTINCT {columns} FROM {table} WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND memory_key = {key:String}",
            {"org": s.org, "ns": shadow, "key": late},
        )

    async def embedded() -> bool:
        # Its copy rows go in right before its embedding row.
        return bool(await late_rows("loom.memory_embeddings", "label_set_id"))

    await eventually(embedded, max_wait=30.0, description="the late memory's rows")
    labelled_as = await late_rows("loom.memory_embeddings", "label_set_id")
    assert len(labelled_as) == 1 and labelled_as[0]["label_set_id"], labelled_as
    set_id = vi.copy_set_id(shadow, label_set_id=int(labelled_as[0]["label_set_id"]))
    assert set_id == set_1, (set_id, set_1)
    copied = await late_rows("loom.memory_ivf", "set_id, cid")
    assert [(int(r["set_id"]), int(r["cid"])) for r in copied] == [(set_1, 0)], copied

    async def late_served() -> bool:
        reads.clear()
        return late in await keys(one, text)

    await eventually(late_served, max_wait=30.0, description="the late memory")
    assert any(
        late in proposed and (shadow, set_1, 0) in probed for _pairs, probed, proposed in reads
    ), reads
