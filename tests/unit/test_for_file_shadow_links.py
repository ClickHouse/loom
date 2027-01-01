"""`memory.for_file` reads a file's code links under each name the request reads rows of
on loom.memory (`label_scope.read_names`): the namespaces it addresses and each derived
shadow of them where it reads a label set. A row moved into its namespace's shadow, by a
labelled restatement, keeps its links under the shadow's name. A reader of its label is
served it with the code state of those links, and reaches it through them when its files
do not name the path. A caller who reads no set of the shadow reads none of its links: the
answer, each statement sent, `Server-Timing` and the ledger row's columns are those of a
namespace without the moved row. A reader of one set answers alike beside a row of another
set in the shadow. A scope that cannot be loaded reads no link at all.

A defect these fail on: a file read that takes no link stored under a shadow, so a
reader of the label is served the moved row with no code state, or not at all when only
its links name the file; and one that reads the shadows' links whatever the caller reads,
so a caller without the label sends other statements beside the moved row."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.core.ttl_cache import clear_all
from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.app import code_link_reads
from server.memory.app import for_file as mff
from server.memory.store import code_links as store
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header

ORG, NS, CNS, PATH = "o", "n", "code-a", "src/a.py"
SHADOW = naming.shadow_of(NS)
# the caller's other namespace, read beside the request's under `all_mine`
OTHER = "notes"
ME = "human:me"
REPO_TAG = "repo:a"
SHA = "a" * 64
LABEL = 7
SHARED_ID = "00000000-0000-0000-0000-000000000001"
MOVED_ID = "00000000-0000-0000-0000-000000000002"


def _row(namespace: str, key: str, mid: str, files: list[str], label_set: int) -> dict[str, Any]:
    """A stored row of `namespace`, as the file read selects it."""
    return {
        "org": ORG,
        "namespace": namespace,
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": key,
        "actor": ME,
        "memory_id": mid,
        "memory_type": "semantic",
        "value": f'"{key}: Reader.read buffers the whole file"',
        # a row of a namespace that indexes no repository is linked by its `repo:` tag
        "tags": [REPO_TAG],
        "files": files,
        "confidence": 1.0,
        "pinned": 0,
        "status": "active",
        "status_text": "active",
        "version": 1,
        "label_set_id": label_set,
        "updated_at": datetime(2026, 9, 11, 12, 0) if label_set else datetime(2026, 9, 1, 12, 0),
        "created_at": datetime(2026, 3, 2, 9, 0),
        "source_class": "asserted",
        "content_sha256": SHA,
    }


def _link(row: dict[str, Any], state: str, qualified_name: str, **over: Any) -> store.LinkRow:
    """A link of `row` to code in `PATH`, stored under its name and made from it as it is."""
    return store.LINK_COLS | {
        "org": ORG,
        **{k: row[k] for k in ("namespace", "agent", "user_id", "session_id", "memory_key")},
        "memory_id": row["memory_id"],
        "code_namespace": CNS,
        "path": PATH,
        "qualified_name": qualified_name,
        "anchored_path": PATH,
        "anchored_name": qualified_name,
        "inputs_hash": code_link_reads.inputs_hash(SHA, row["files"], CNS, "u"),
        "state": state,
        "version": 1,
        **over,
    }  # type: ignore[return-value]


# The namespace's own row, which names the file and links to it.
SHARED = _row(NS, "k0", SHARED_ID, [PATH], 0)
SHARED_LINK = _link(SHARED, "fresh", "src.a::Reader::open")


def _moved(named: bool) -> tuple[dict[str, Any], store.LinkRow]:
    """The row moved into the shadow under `LABEL`, and its link there to changed code. Its
    files name the file when `named`; otherwise only its link does."""
    row = _row(SHADOW, "k", MOVED_ID, [PATH] if named else ["src/b.py"], LABEL)
    return row, _link(
        row, "changed", "src.a::Reader::read", changed_since="c" * 40, anchored_commit="1" * 40
    )


def _admitted(row: dict[str, Any], params: dict[str, Any]) -> bool:
    """Whether the label condition a statement binds (`label_scope.namespaces_sql`, `ls_`)
    admits `row`: a target's row, or a shadow's of a set it names."""
    ns = row["namespace"]
    for name, value in params.items():
        if re.fullmatch(r"ls_t\d+", name) and value == ns:
            return True
        shadow = re.fullmatch(r"ls_s(\d+)", name)
        if shadow and value == ns and row["label_set_id"] in params[f"ls_l{shadow[1]}"]:
            return True
    return False


def _identity(row: dict[str, Any]) -> tuple[str, ...]:
    keys = ("namespace", "agent", "user_id", "session_id", "memory_key", "memory_id")
    return tuple(str(row[k]) for k in keys)


class _Store:
    """loom.memory and loom.memory_code_links over `rows` and `links`, recording each
    statement. The link table answers the links of the ids a statement binds, or of the
    memory namespaces it names to its paths. A read of loom.memory answers the rows its
    label condition admits: at the identities a heads read binds, at the names and ids a
    linked read binds, or naming the file. Any other statement answers no row."""

    def __init__(self, rows: list[dict[str, Any]], links: list[store.LinkRow]) -> None:
        self.rows, self.links = rows, links
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        params = dict(params or {})
        self.calls.append((sql, params))
        if "FROM loom.memory_code_links" in sql:
            if "ids" in params:  # the links of served ids, for their guidance
                return [dict(a) for a in self.links if a["memory_id"] in params["ids"]]
            return [
                dict(a)
                for a in self.links
                if a["namespace"] in params["namespace"] and a["path"] in params["path"]
            ]
        if "FROM loom.memory FINAL" not in sql:
            return []
        rows = [r for r in self.rows if _admitted(r, params)]
        if "{memories:" in sql:
            wanted = {tuple(str(v) for v in m) for m in params["memories"]}
            return [
                r | {"mid": r["memory_id"], "sha": SHA, "tombstoned_at": None}
                for r in rows
                if _identity(r) in wanted
            ]
        if "{linked:" in sql:
            linked = {(ns, str(mid)) for ns, mid in params["linked"]}
            found = [r for r in rows if (r["namespace"], r["memory_id"]) in linked]
        elif (
            "SELECT org, namespace, agent, user_id, session_id, memory_key FROM loom.memory" in sql
        ):
            found = [r for r in rows if PATH in r["files"]]
        else:
            return []
        # what a listing that carries its source links selects of each row
        src = bool(params.get("include_source_links"))
        return [
            r
            | {
                "matched_files": [f for f in r["files"] if f == PATH],
                "source_files": r["files"] if src else [],
                "source_user_id": r["user_id"] if src else "",
                "source_session_id": r["session_id"] if src else "",
                "source_sha": SHA if src else "",
            }
            for r in found
        ]

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None


def _reads_the_label(targets: tuple[str, ...]) -> LabelScope:
    """The reader reads `LABEL` in each target's shadow."""
    return LabelScope(targets=targets, shadows={naming.shadow_of(t): (LABEL,) for t in targets})


def _reads_no_label(targets: tuple[str, ...]) -> LabelScope:
    return LabelScope(targets=targets)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _Store]:
    """A repository whose trunk `CNS` holds the links, an org that may hold labelled rows,
    and the store `install` builds, under the scope `make` builds of the targets asked."""

    async def labels_possible(org: str) -> bool:
        return True

    async def readable(org: str, namespaces: set[str]) -> set[str]:
        return set(namespaces)

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    monkeypatch.setattr(mff, "_request_trunks", lambda input: [CNS])
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(code_link_reads, "code_namespace_for", lambda org, ns, tags: CNS)

    def install(
        make: Callable[[tuple[str, ...]], LabelScope],
        rows: list[dict[str, Any]],
        links: list[store.LinkRow],
    ) -> _Store:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(make(targets or ()), org=org)

        clear_all()  # each world loads what a request caches, as the first one does
        ch = _Store(rows, links)
        monkeypatch.setattr(label_scope, "_loader", load)
        for target in ("server.core.ch", "server.memory.app.for_file"):
            monkeypatch.setattr(f"{target}.get_client", lambda: ch)
        return ch

    return install


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


def _links_asked(ch: _Store) -> list[list[str]]:
    """The memory namespaces each read of the file's links named."""
    return [
        sorted(p["namespace"])
        for sql, p in ch.calls
        if "FROM loom.memory_code_links" in sql and "path" in p
    ]


Answered = tuple[list[tuple[str, str]], dict[str, Any], str, dict[str, str]]


async def _answer(ch: _Store) -> Answered:
    """(key, code state) of each hit, the answer, `Server-Timing` and the ledger row's work
    columns of a `memory.for_file` of `PATH` in `NS`."""
    with _request() as work:
        out = await mff.handle_memory_for_file(MemoryForFileInput(org=ORG, namespace=NS, path=PATH))
        timing = server_timing_header(1, narrowed=False)
    hits = [(h.memory_key, str(h.code_state)) for h in out.hits]
    return hits, out.model_dump(), timing, request_work_columns(work)


@pytest.mark.parametrize("named", [True, False], ids=["files name the path", "links alone"])
async def test_a_reader_of_the_label_is_served_the_moved_row_with_its_links_state(
    named: bool, world: Callable[..., _Store]
) -> None:
    """The moved row's link to changed code is read under the shadow's name, so the row is
    served with that state, and is reached through the link when its files name another
    path. The namespace's own row keeps its own link's state."""
    moved, moved_link = _moved(named)
    ch = world(_reads_the_label, [SHARED, moved], [SHARED_LINK, moved_link])
    hits, _, _, _ = await _answer(ch)
    assert hits == [("k", "changed"), ("k0", "fresh")]
    assert _links_asked(ch) == [[NS, SHADOW]]


@pytest.mark.parametrize("own_linked", [True, False], ids=["own row linked", "own row unlinked"])
@pytest.mark.parametrize("named", [True, False], ids=["files name the path", "links alone"])
async def test_a_caller_without_the_label_reads_the_file_as_if_the_row_never_moved_there(
    named: bool, own_linked: bool, world: Callable[..., _Store]
) -> None:
    """Two worlds that differ only in the moved row and its link under the shadow: a caller
    who reads no set of the shadow gets the same answer, sends the same statements, as
    many and with the same parameters, and gets the same `Server-Timing` and ledger row.
    Where the namespace's own row has no link to the file, a link read under the shadow
    would add a statement: the read of that link's head."""
    moved, moved_link = _moved(named)
    own = [SHARED_LINK] if own_linked else []
    worlds = {"without": ([SHARED], own), "moved": ([SHARED, moved], [*own, moved_link])}
    answered, sent, asked = {}, {}, {}
    for case, (rows, links) in worlds.items():
        ch = world(_reads_no_label, rows, links)
        answered[case] = await _answer(ch)
        sent[case], asked[case] = ch.calls, _links_asked(ch)
    assert len(sent["moved"]) == len(sent["without"])
    assert sent["moved"] == sent["without"]
    assert answered["moved"] == answered["without"]
    assert asked["moved"] == asked["without"] == [[NS]]
    hits, _, timing, columns = answered["moved"]
    assert hits == [("k0", "fresh" if own_linked else "")]
    # the org may hold a labelled row: the reads of loom.memory hold their figures back
    assert timing == "app;dur=1" and columns.get("store_parts_withheld") == "true"


@pytest.mark.parametrize("named", [True, False], ids=["files name the path", "links alone"])
async def test_a_reader_of_one_set_reads_the_file_alike_beside_a_row_of_another(
    named: bool, world: Callable[..., _Store]
) -> None:
    """The shadow holds the moved row under `LABEL`, which the caller reads, and in one
    world a row of another set beside it, linked to the file too. The link table carries
    no label column, so its link is read with the shadow's, and the read of its head finds
    no row the label condition admits: the answer is the same in both worlds, and
    `Server-Timing` and the ledger row hold the figures of the statements back, as a scope
    that reads a label column holds them for every read of the request."""
    moved, moved_link = _moved(named)
    other = _row(SHADOW, "h", "00000000-0000-0000-0000-000000000003", [PATH], LABEL + 1)
    other_link = _link(other, "changed", "src.a::Reader::close", changed_since="d" * 40)
    rows, links = [SHARED, moved], [SHARED_LINK, moved_link]
    worlds = {"alone": (rows, links), "beside": ([*rows, other], [*links, other_link])}
    answered = {}
    for case, (stored, linked) in worlds.items():
        answered[case] = await _answer(world(_reads_the_label, stored, linked))
    assert answered["beside"] == answered["alone"]
    hits, _, timing, columns = answered["alone"]
    assert hits == [("k", "changed"), ("k0", "fresh")]
    assert timing == "app;dur=1" and columns.get("store_parts_withheld") == "true"


@pytest.mark.parametrize(
    "target_elsewhere", [False, True], ids=["one repository", "two repositories"]
)
async def test_a_listing_gives_the_moved_row_its_own_source_links(
    target_elsewhere: bool, world: Callable[..., _Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing a code answer matches to its source windows keeps the links each row
    owns: the moved row's, stored under the shadow's name and made from the row under that
    name, and the namespace's own row's. With `target_elsewhere` the namespace's name gives
    its rows another repository than the shadow's name gives the moved row
    (`code_namespace_for`), so the namespace's own row's links to `CNS` are of other inputs
    and none is its own, while the moved row's links are made under the shadow's name."""
    moved, moved_link = _moved(True)
    world(_reads_the_label, [SHARED, moved], [SHARED_LINK, moved_link])
    if target_elsewhere:
        monkeypatch.setattr(
            code_link_reads,
            "code_namespace_for",
            lambda org, ns, tags: CNS if naming.is_shadow(ns) else "code-b",
        )
    request = MemoryForFileInput(org=ORG, namespace=NS, path=PATH)
    rows, skipped = await mff.listing_rows(request, include_source_links=True)
    owned = {r["memory_key"]: [a["qualified_name"] for a in r["source_links"]] for r in rows}
    shared = [] if target_elsewhere else ["src.a::Reader::open"]
    assert owned == {"k": ["src.a::Reader::read"], "k0": shared}
    assert not skipped


@pytest.fixture
def all_mine(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment's default scope is `all_mine`, and the caller (`ME`) also writes in
    `OTHER`: a request that names its repository reads the caller's rows there too
    (`for_file._read_own`)."""
    from server.auth import fanout
    from server.memory.app import provenance
    from server.memory.app.search import trace
    from server.settings import settings

    async def fan_out(org: str, namespace: str, scope: str | None, **_: Any) -> fanout.Split:
        return fanout.Split([namespace, OTHER], [])

    async def spellings(org: str, me: str) -> list[str]:
        return [me]

    monkeypatch.setattr(fanout, "namespaces_to_search", fan_out)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(provenance, "writer_actor", lambda fallback="": ME)
    monkeypatch.setattr(trace, "reader_actors", spellings)
    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", "all_mine")


@pytest.mark.usefixtures("all_mine")
@pytest.mark.parametrize("named", [True, False], ids=["files name the path", "links alone"])
async def test_the_callers_row_moved_in_their_other_namespace_keeps_its_links_state(
    named: bool, world: Callable[..., _Store]
) -> None:
    """The caller's row in their other namespace, moved into its shadow under `LABEL`, is
    read with the links stored under that shadow's name: a reader of the label is served
    it with its link's state, after the request's own rows, and reached through the link
    when its files name another path. A caller who reads no set of the shadow gets the answer, the
    statements, `Server-Timing` and the ledger row of a world without the moved row."""
    own = _row(naming.shadow_of(OTHER), "mine", MOVED_ID, [PATH] if named else [], LABEL)
    own_link = _link(own, "changed", "src.a::Reader::read", changed_since="c" * 40)
    request = MemoryForFileInput(org=ORG, namespace=NS, path=PATH, tags=[REPO_TAG])

    async def answer(ch: _Store) -> Answered:
        with _request() as work:
            out = await mff.handle_memory_for_file(request)
            timing = server_timing_header(1, narrowed=False)
        hits = [(h.memory_key, str(h.code_state)) for h in out.hits]
        return hits, out.model_dump(), timing, request_work_columns(work)

    ch = world(_reads_the_label, [SHARED, own], [SHARED_LINK, own_link])
    hits, dumped, _, _ = await answer(ch)
    assert hits == [("k0", "fresh"), ("mine", "changed")]
    # each as stored; the transport names a shadow row by its target (`present_answer`)
    assert [h["namespace"] for h in dumped["hits"]] == [NS, naming.shadow_of(OTHER)]
    assert sorted(_links_asked(ch)) == [[NS, SHADOW], [OTHER, naming.shadow_of(OTHER)]]
    worlds = {
        "without": ([SHARED], [SHARED_LINK]),
        "moved": ([SHARED, own], [SHARED_LINK, own_link]),
    }
    answered, sent = {}, {}
    for case, (rows, links) in worlds.items():
        ch = world(_reads_no_label, rows, links)
        answered[case] = await answer(ch)
        sent[case] = ch.calls
        assert sorted(_links_asked(ch)) == [[NS], [OTHER]]
    assert len(sent["moved"]) == len(sent["without"])
    assert sent["moved"] == sent["without"]
    assert answered["moved"] == answered["without"]
    assert answered["moved"][0] == [("k0", "fresh")]


async def test_a_scope_that_cannot_be_loaded_reads_no_link(
    world: Callable[..., _Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The links read names no memory namespace before the request's scope is loaded: when
    the load fails, no link is read and the file read fails with it."""
    moved, moved_link = _moved(True)
    ch = world(_reads_the_label, [SHARED, moved], [SHARED_LINK, moved_link])

    async def unloadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise RuntimeError("label sets unread")

    monkeypatch.setattr(label_scope, "_loader", unloadable)
    request = MemoryForFileInput(org=ORG, namespace=NS, path=PATH)
    assert await mff._linked(request, PATH, [NS]) is None
    with pytest.raises(RuntimeError, match="label sets unread"):
        await mff.handle_memory_for_file(request)
    assert _links_asked(ch) == []
    assert not any(SHADOW in repr(params) for _, params in ch.calls)
