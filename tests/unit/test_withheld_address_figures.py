"""A read of one document address under a native withhold, and the coverage of a
namespace's history, answer and count the same whether a row the caller's labels hide is
there or not.

`knowledge.get` (today and at a past time), `knowledge.outline` and the chunks
`knowledge.synthesize` reads of a document (`document_reads.served_chunks`) ask first
whether the namespace withholds the address (`copy_freshness.hidden`), and so do both
reads of a citation check (`citations.served_revision_heads`, `citations._compared`),
the check of what a shared row may cite (`citations.first_unshared`), a write's label of
the documents it cites (`document_reads.readable_heads`), the passages a run at a past
time was served (`past_time.passages_as_served`) and a get's read of the address's
drafts. Under a native withhold that reads the tags of the address's rows, counted. With
the request's label scope of the target, the read takes the tags of the one name whose
head that scope serves, and of the target whenever the scope admits its head: every
version of the target, and those of a shadow the scope reads (`documents.served_tags`). A
document a label hides decides neither whether the address is withheld nor anything the
request counts. Under the Postgres authority the heads it judges are the authority's as
well as ClickHouse's, so a revision committed and not published yet is withheld as it
will be once published. The request's store figures are held back by that scope and the
org before the first statement (`documents.judged_scope`).

`namespace.history_coverage` reads where the namespace's document history starts
(`store.retained_from`) and, for a period, how many keys changed (`store.change_counts`),
counted, each under the label condition, so its rows and bytes grow with versions the
condition leaves out. It holds the figures back the same way at its start.

The answer, `Server-Timing` and the ledger row's `out_ch_*` and `out_pg_*` columns are
compared in two worlds that differ by one row the caller's labels hide. An org that holds
no labelled row keeps its figures. The cases of `_VERSIONS` run the statements on
clickhouse-local."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from server.auth import authz, namespace_labels
from server.core import ch, label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.identity.api.models import NamespaceHistoryCoverageInput
from server.identity.app import namespace_history_coverage as coverage_op
from server.identity.app import past_reads
from server.identity.store import namespace_guides, skills
from server.knowledge.api.models_citations import Citation
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeOutlineInput
from server.knowledge.app import (
    citations,
    copy_freshness,
    document_reads,
    document_rules,
    past_time,
    source_access,
)
from server.knowledge.app import drafts as drafts_app
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import (
    document_drafts,
    document_marks,
    document_parses,
    document_removals,
    document_text,
    pg_documents,
)
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import past_time as document_past_store
from server.memory.app import past_time as memory_past
from server.memory.app.search import pg_validation
from server.memory.store import past_time as memory_past_store
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, NS, URI = "acme", "docs", "kb://plan.md"
SHADOW = naming.shadow_of(NS)
REMOVED = "legal#0:r"  # a removal entry the hidden document carries
SHARED, OTHER = 8, 7  # a set of the shadow the scope reads, and one it does not
# The tag of a native source whose admin chose withhold and whose deletion clock is past
# its bound: an address whose document carries it is left out (`copy_freshness.Withheld`).
WITHHELD = source_tag("wiki")
AT = datetime(2030, 1, 1)
TAG = "knowledge.get req-1"
# The caller holds no `REMOVED` and reads the shadow's set `SHARED`: its condition reads
# label columns.
LEAVES_OUT = LabelScope(
    targets=(NS,),
    unheld={NS: (REMOVED,)},
    shadows={SHADOW: (SHARED,)},
    loaded={SHADOW: frozenset({SHARED})},
)
PLAIN = LabelScope(targets=(NS,))


def _row(
    namespace: str,
    version: int,
    *,
    removed: tuple[str, ...] = (),
    label: int = 0,
    tags: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": URI,
        "doc_id": "11111111-1111-1111-1111-111111111111",
        "title": "Plan",
        "content": "text",
        "content_sha256": "a" * 64,
        "user_id": "-",
        "tags": list(tags),
        "metadata": "{}",
        "version": version,
        "revision": version,
        "superseded_at": None,
        "ingested_at": AT,
        "source_class": "user",
        "actor": "writer",
        "label_set_id": label,
        "input_namespaces": ["hr#0"] if label else [],
        "reach_removed": list(removed),
    }


# A document of the target that `LEAVES_OUT` hides, of the withheld native source.
HIDDEN = _row(NS, 3, removed=(REMOVED,), tags=(WITHHELD,))
# Documents `LEAVES_OUT` hides that carry the withheld source's tag: under the target, with
# a removal its caller does not hold, and in the shadow, of a set it does not read.
_HIDDEN = {
    "target removal": HIDDEN,
    "shadow set": _row(SHADOW, 3, label=OTHER, tags=(WITHHELD,)),
}
# A document of the shadow of a set `LEAVES_OUT` reads, which no source wrote.
READABLE = _row(SHADOW, 2, label=SHARED)


def _counted(rows: int) -> None:
    """Note a ClickHouse statement that read `rows` rows, 100 bytes each, on the bound work."""
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
    )


def _served_first(row: dict[str, Any]) -> tuple[bool, int, bool]:
    """A head's rank among those at its address, the served one first: a live one, the
    newest, the target's."""
    return (row["superseded_at"] is not None, -row["version"], row["namespace"] != NS)


class _CH:
    """`loom.documents` rows by (namespace, address), one version each: the withhold's tags
    read and the keyed head reads. Each statement notes every row it reads, the ones its
    condition then leaves out included. The tags read answers as its statement does
    (`documents.tags_of`, `documents.served_tags`), which the cases on clickhouse-local
    below run."""

    def __init__(self, state: dict[str, Any]) -> None:
        self.state = state

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        rows: dict[tuple[str, str], dict[str, Any]] = self.state["rows"]
        if sql.startswith("SELECT source_uri, groupUniqArrayArray(tags)"):
            names = [params["ns"]] if "ns" in params else [NS, SHADOW]
            read = [r for (n, u), r in rows.items() if n in names and u in params["uris"]]
            _counted(len(read))
            if "ns" in params:  # the namespace's own rows, whatever they carry
                return [{"source_uri": r["source_uri"], "tags": r["tags"]} for r in read]
            scope = self.state["scope"]
            admitted = [r for r in read if label_scope.admits(r, scope)]
            served: dict[str, str] = {}
            for r in sorted(admitted, key=_served_first):  # the head the scope serves
                served.setdefault(r["source_uri"], r["namespace"])
            said = {(name, u) for u, name in served.items()}
            # The target whenever the scope admits its head, and the names the authority's
            # heads give a say, which the statement takes as parameters.
            said |= {(NS, r["source_uri"]) for r in admitted if r["namespace"] == NS}
            said |= {
                (name, u)
                for key, name in params.items()
                if key.startswith("said_n")
                for u in params[key.replace("said_n", "said_u")]
            }
            judged: dict[str, list[str]] = {}
            for r in read:  # every version of the target, those of a shadow the scope reads
                if (r["namespace"], r["source_uri"]) in said and (
                    r["namespace"] == NS or label_scope.admits(r, scope)
                ):
                    judged.setdefault(r["source_uri"], []).extend(r["tags"])
            return [{"source_uri": u, "tags": tags} for u, tags in judged.items()]
        assert "FROM loom.documents FINAL" in sql, sql
        found = [dict(rows[(params["ns"], u)]) for u in params["uris"] if (params["ns"], u) in rows]
        for row in found:
            row["deleted"] = row["superseded_at"] is not None
            row["text_bytes"] = len(row["content"])
        _counted(len(found))
        return found


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A native withhold applies in the target. The request's scope of the target is
    `scope`, and the org check answers `possible`."""
    state: dict[str, Any] = {"heads": {}, "rows": {}, "scope": LEAVES_OUT, "possible": True}

    async def heads(
        org: str, namespace: str, uris: list[str], *, columns: Any = ()
    ) -> dict[str, pg_documents.Head]:
        request_work.note_pg_statement(1.0)
        return {u: h for u in uris if (h := state["heads"].get((namespace, u))) is not None}

    async def purges(addresses: Any, *, ch: Any = None) -> list[Any]:
        return []

    async def withheld_for(org: str, pairs: Any, *, ch: Any = None) -> copy_freshness.Withheld:
        return copy_freshness.Withheld(org=ORG, tagged=frozenset({(NS, WITHHELD)}))

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    async def no_drafts(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def no_chunks(*_a: Any, **_k: Any) -> list[Any]:
        _counted(0)
        return []

    async def scope_of(org: str, names: Any) -> LabelScope:
        assert list(names) == [NS]
        # A loader reads the label state over a few turns of the loop, so a read started
        # beside it can run first.
        for _ in range(3):
            await asyncio.sleep(0)
        scope: LabelScope = state["scope"]
        return scope

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        return SimpleNamespace(marked=False)

    async def possible(org: str) -> bool:
        return bool(state["possible"])

    monkeypatch.setattr(documents_repo, "_default_client", lambda: _CH(state))
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(document_removals, "purges", purges)
    monkeypatch.setattr(copy_freshness, "withheld_for", withheld_for)
    monkeypatch.setattr(document_drafts, "of_documents", no_drafts)
    monkeypatch.setattr(document_parses, "section_index", nothing)
    monkeypatch.setattr(document_marks, "open_reads", nothing)
    monkeypatch.setattr(chunks_store, "list_for_doc", no_chunks)
    monkeypatch.setattr(document_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    monkeypatch.setattr(label_scope, "scope", scope_of)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    return state


def _store(state: dict[str, Any], row: dict[str, Any]) -> None:
    """Store `row`, published: its head and its ClickHouse row."""
    key = (row["namespace"], row["source_uri"])
    state["heads"][key] = pg_documents.Head(row, owed=False)
    state["rows"][key] = row


async def _get() -> Any:
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return out.found, out.source_uri


async def _outline() -> Any:
    out = await document_reads.handle_knowledge_outline(
        KnowledgeOutlineInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return out.found, out.source_uri


async def _served_chunks() -> Any:
    return await document_reads.served_chunks(ORG, NS, URI)


async def _ordinary_row() -> Any:
    """The row `knowledge.get` serves at `URI` (`document_reads._ordinary_get_row`)."""
    row = await document_reads.ordinary_row(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI)
    )
    return None if row is None else (row.namespace, row.version)


class _Reader(NamedTuple):
    read: Callable[[], Awaitable[Any]]
    missing: Any  # the answer of an address that holds nothing the caller may read


_READERS = {
    "knowledge.get": _Reader(_get, (False, URI)),
    "knowledge.outline": _Reader(_outline, (False, URI)),
    "document_reads.served_chunks": _Reader(_served_chunks, ([], 0)),
}


async def _figures(read: Callable[[], Awaitable[Any]]) -> tuple[Any, str, dict[str, str], bool]:
    """The answer of one read in its own HTTP request, its `Server-Timing`, the store
    figures of its ledger row (`out_ch_*`, `out_pg_*`) and whether it holds them back."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag(TAG):
        answer = await read()
        timing = server_timing_header(5, narrowed=False)
    ledger = {
        k: v for k, v in request_work_columns(bag).items() if k.startswith(("out_ch_", "out_pg_"))
    }
    return answer, timing, ledger, bag.store_parts_withheld


@pytest.mark.parametrize("hidden_row", list(_HIDDEN))
@pytest.mark.parametrize("reader", list(_READERS))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_hidden_document_at_a_withheld_address_moves_no_figure(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    postgres: bool,
    reader: str,
    hidden_row: str,
) -> None:
    """Fails when a document the caller's labels hide, of a source the namespace withholds,
    changes the answer or the store figures of a read at its address: the tags read takes
    it, and an address left out on its tag answered before the document read that holds
    the figures back, so `Server-Timing` and the ledger row told it from an empty address.
    Both worlds answer as an address that holds nothing, with the figures held back."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    case = _READERS[reader]
    empty = await _figures(case.read)
    _store(world, _HIDDEN[hidden_row])
    hidden = await _figures(case.read)
    assert (empty[0], hidden[0]) == (case.missing, case.missing)
    assert hidden[1:] == empty[1:] == ("app;dur=5", {}, True)


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_hidden_documents_tag_does_not_withhold_the_document_served(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a document the caller's labels hide decides whether the document the
    caller is served at the address is withheld: beside a readable document of the
    shadow, a hidden document of the target that carries the withheld source's tag left
    the address out, where without it the shadow's document is served."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _store(world, READABLE)
    alone = await _figures(_ordinary_row)
    _store(world, HIDDEN)
    beside = await _figures(_ordinary_row)
    assert alone[0] == beside[0] == (SHADOW, 2)
    assert beside[1:] == alone[1:] == ("app;dur=5", {}, True)


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_readable_document_of_the_withheld_source_stays_withheld(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the tags read under the caller's condition leaves out a document the
    caller reads: one that carries the withheld source's tag, under the target or the
    shadow, still withholds its address."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    _store(world, _row(SHADOW, 2, label=SHARED, tags=(WITHHELD,)))
    assert (await _figures(_ordinary_row))[0] is None
    world["rows"].clear()
    world["heads"].clear()
    _store(world, _row(NS, 2, tags=(WITHHELD,)))
    assert (await _figures(_ordinary_row))[0] is None


@pytest.mark.parametrize("reader", list(_READERS))
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_an_org_with_no_labelled_row_keeps_its_figures(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool, reader: str
) -> None:
    """Fails when a caller under the plain filter, in an org that holds no labelled row,
    loses the figures of a read at a withheld address: every reader reads every row at
    the address there, so nothing hidden can move them."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world["scope"], world["possible"] = PLAIN, False
    _store(world, _row(NS, 2, tags=(WITHHELD,)))
    answer, timing, ledger, held = await _figures(_READERS[reader].read)
    assert answer == _READERS[reader].missing
    assert held is False
    assert timing.startswith("app;dur=5, ch;") and ledger["out_ch_statements"] != "0"


# -- the statements on clickhouse-local ----------------------------------------------

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _Version(NamedTuple):
    """A version of the document at `URI`, ingested in `month`: each month is a partition
    of its own, so FINAL resolves the versions across parts that never merge."""

    namespace: str
    version: int
    month: int
    label: int = 0
    removed: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    deleted: bool = False


# Words of every version's text, long enough to quote.
QUOTED = "the plan ships the store before the reader"


def _insert(v: _Version, user: str) -> str:
    """The insert of `v`, written for `user` ('-' for no one user)."""
    inputs = "['hr#0']" if v.label else "[]"
    at = f"toDateTime('2030-{v.month:02d}-01 00:00:00', 'UTC')"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version,"
        " revision, content_sha256, user_id, label_set_id, input_namespaces, reach_removed,"
        f" tags, superseded_at, ingested_at) VALUES ('{ORG}', '{v.namespace}', '{URI}',"
        f" 'Plan', '{QUOTED}', {v.version}, {v.version}, 'h{v.version}', '{user}', {v.label},"
        f" {inputs}, {list(v.removed)}, {list(v.tags)}, {at if v.deleted else 'NULL'}, {at})"
    )


# The versions at `URI`, and the document `knowledge.get` serves the caller there, by
# (name, version), None for an address it withholds. A name's head the caller's labels
# hide gives none of its versions' tags a say. The target, when its head is the one the
# caller is served or whenever the caller's labels admit it, a deleted one included, is
# judged by every version's tags, an older one its labels hide included; a shadow whose
# head the caller is served, by those of the versions its labels read. A shadow the
# caller is not served gives its tags no say.
_VERSIONS: dict[str, tuple[tuple[_Version, ...], tuple[str, int] | None]] = {
    "hidden head over a tagged version": (
        (
            _Version(NS, 1, 1, tags=(WITHHELD,)),
            _Version(NS, 2, 2, removed=(REMOVED,)),
            _Version(SHADOW, 1, 1, label=SHARED),
        ),
        (SHADOW, 1),
    ),
    "readable head over a hidden tagged version": (
        (_Version(NS, 1, 1, removed=(REMOVED,), tags=(WITHHELD,)), _Version(NS, 2, 2)),
        None,
    ),
    "newer target beside a tagged shadow document": (
        (_Version(NS, 3, 3), _Version(SHADOW, 2, 2, label=SHARED, tags=(WITHHELD,))),
        (NS, 3),
    ),
    "newer shadow document beside a tagged target": (
        (_Version(NS, 1, 1, tags=(WITHHELD,)), _Version(SHADOW, 2, 2, label=SHARED)),
        None,
    ),
    "labelled revision moved to the shadow over a tagged target": (
        (
            _Version(NS, 1, 1, tags=(WITHHELD,)),
            _Version(NS, 2, 2, deleted=True),
            _Version(SHADOW, 3, 3, label=SHARED),
        ),
        None,
    ),
    "tagged shadow document": ((_Version(SHADOW, 2, 2, label=SHARED, tags=(WITHHELD,)),), None),
    "hidden tagged shadow document beside the target's": (
        (_Version(SHADOW, 3, 3, label=OTHER, tags=(WITHHELD,)), _Version(NS, 2, 2)),
        (NS, 2),
    ),
    "readable shadow version over a hidden tagged one": (
        (
            _Version(SHADOW, 1, 1, label=OTHER, tags=(WITHHELD,)),
            _Version(SHADOW, 2, 2, label=SHARED),
        ),
        (SHADOW, 2),
    ),
}


@pytest.fixture
def stored(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Store the versions of a case of `_VERSIONS` on clickhouse-local, under the
    ClickHouse authority: every read of `loom.documents` runs its statement there. The
    shadow's versions are written for `shadow_user`."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    @asynccontextmanager
    async def citing(org: str, namespace: str, cited: Any) -> AsyncIterator[LabelScope]:
        yield world["scope"]

    monkeypatch.setattr(namespace_labels, "citing", citing)

    def store(case: str, *, shadow_user: str = "-") -> None:
        inserts = [
            _insert(v, shadow_user if v.namespace == SHADOW else "-") for v in _VERSIONS[case][0]
        ]
        local = LocalCH(ddl("documents"), *inserts)
        monkeypatch.setattr(documents_repo, "_default_client", lambda: local)

    return store


@needs_clickhouse
@pytest.mark.parametrize("case", list(_VERSIONS))
async def test_a_read_of_one_document_judges_the_withhold_by_the_document_it_serves(
    stored: Callable[..., None], case: str
) -> None:
    """Fails when the withhold's tags read judges each version on its own: a tagged older
    version under a head the caller's labels hide withheld the shadow's document, and a
    readable head over a hidden tagged version was served. Fails too when the tags of a
    shadow the caller is not served decide, a tagged shadow document withholding the
    newer document of the target, or when a newer shadow document escapes the tag of the
    target it was moved from. `knowledge.get` today and at a past time agree."""
    stored(case)
    expected = _VERSIONS[case][1]
    assert (await _figures(_ordinary_row))[0] == expected
    head = (await _figures(lambda: past_time._head(ORG, NS, URI)))[0]
    assert (None if head is None else (head.namespace, head.version)) == expected


@needs_clickhouse
@pytest.mark.parametrize("case", list(_VERSIONS))
async def test_a_citation_and_a_writes_label_judge_the_withhold_as_a_get_does(
    stored: Callable[..., None], case: str
) -> None:
    """Fails when a citation check (`citations.served_revision_heads`) or a write's label
    of the documents it cites (`document_reads.readable_heads`) judges the withhold apart
    from `knowledge.get`: the check answered `missing` for the shadow's document a get
    serves, and the label left out a document the writer may have read."""
    stored(case)
    expected = _VERSIONS[case][1]
    cited = (await _figures(lambda: citations.served_revision_heads(ORG, NS, [URI])))[0]
    assert {u: (h.stored_in, h.revision) for u, h in cited.items()} == (
        {URI: expected} if expected else {}
    )
    labelled = (await _figures(lambda: document_reads.readable_heads(ORG, NS, [URI])))[0]
    assert [(r["namespace"], int(r["version"])) for r in labelled] == (
        [expected] if expected else []
    )


@needs_clickhouse
@pytest.mark.parametrize("case", list(_VERSIONS))
async def test_a_citation_is_checked_and_kept_as_a_get_serves_its_document(
    stored: Callable[..., None], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when the text read of `knowledge.citations.check` (`citations._compared`) or
    the check of what a row every reader reads may cite (`citations.first_unshared`)
    judges the withhold apart from `knowledge.get`: a quote of the shadow's document a
    get serves answered `missing`, and a citation of it, written for one user, was let
    into a shared row because the label-blind check withheld it."""
    stored(case, shadow_user="user-1")
    expected = _VERSIONS[case][1]

    async def readable(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(citations, "reads_named_namespace", readable)
    cite = Citation.model_validate(
        {"ref": {"key": URI, "version": expected[1] if expected else 1}, "quote": QUOTED}
    )
    checked = (await _figures(lambda: citations.check_citations(ORG, NS, [cite])))[0]
    answer = checked.citations[0]
    assert (answer.verdict, answer.reason) == (
        ("found", "") if expected else ("unchecked", "missing")
    )
    unshared = (await _figures(lambda: citations.first_unshared(ORG, NS, [cite])))[0]
    assert unshared == (0 if expected and expected[0] == SHADOW else None)


@needs_clickhouse
@pytest.mark.parametrize("case", list(_VERSIONS))
async def test_the_passages_a_run_was_served_are_withheld_as_its_head_is(
    stored: Callable[..., None], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when the passages a run at a past time was served
    (`past_time.passages_as_served`) judge the withhold apart from the head a read at a
    past time serves (`past_time._head`): the shadow's document a get serves answered as
    one never stored."""
    stored(case)
    expected = _VERSIONS[case][1]

    async def no_passages(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def no_retirements(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(document_past_store, "passages_named", no_passages)
    monkeypatch.setattr(document_past_store, "retirements", no_retirements)
    served = (await _figures(lambda: past_time.passages_as_served(ORG, NS, {URI: [(1, -1)]})))[0]
    assert served.live == ({URI: (expected[1], expected[1])} if expected else {})


def _drafts_case(case: str, scope: LabelScope, read: bool) -> Any:
    return pytest.param(case, scope, read, id=f"{case}, {'plain' if scope is PLAIN else 'labels'}")


@needs_clickhouse
@pytest.mark.parametrize(
    ("case", "scope", "read"),
    [
        _drafts_case("tagged shadow document", LEAVES_OUT, False),
        _drafts_case("newer target beside a tagged shadow document", LEAVES_OUT, True),
        _drafts_case("newer shadow document beside a tagged target", LEAVES_OUT, False),
        _drafts_case(
            "labelled revision moved to the shadow over a tagged target", LEAVES_OUT, False
        ),
        _drafts_case("hidden tagged shadow document beside the target's", LEAVES_OUT, True),
        _drafts_case("newer target beside a tagged shadow document", PLAIN, True),
        _drafts_case("newer shadow document beside a tagged target", PLAIN, False),
    ],
)
async def test_the_drafts_of_an_address_are_withheld_where_its_get_withholds_them(
    world: dict[str, Any],
    stored: Callable[..., None],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    scope: LabelScope,
    read: bool,
) -> None:
    """Fails when `knowledge.get` reads the drafts of an address whose document it
    withholds, or withholds those of a document it serves: a readable shadow document of
    the withheld source left the target's drafts read, and a tagged shadow document the
    caller is not served withheld the drafts of the target's document a get serves. The
    drafts are the target document's, so its own tag withholds them, and the document a
    get serves, when a newer document of the shadow is the one served. Fails too when the
    read asks the withhold twice: one tags statement decides, under either scope."""
    world["scope"] = scope
    stored(case)
    asked: list[str] = []
    tag_reads: list[str] = []

    async def of_document(org: str, namespace: str, uri: str, **_: Any) -> list[Any]:
        asked.append(uri)
        return []

    async def writer(*_a: Any, **_k: Any) -> bool:
        return True

    def counted(name: str) -> Callable[..., Awaitable[Any]]:
        read_tags = getattr(documents_repo, name)

        async def tags(*a: Any, **k: Any) -> Any:
            tag_reads.append(name)
            return await read_tags(*a, **k)

        return tags

    monkeypatch.setattr(document_drafts, "of_document", of_document)
    monkeypatch.setattr(authz, "row_reach", writer)
    monkeypatch.setattr(document_rules, "review_actor", lambda: "writer")
    for name in ("tags_of", "served_tags"):
        monkeypatch.setattr(documents_repo, name, counted(name))
    await _figures(
        lambda: drafts_app.get_reads(ORG, NS, URI, mine=False, draft_id=None, scope=scope)
    )
    assert asked == ([URI] if read else [])
    assert tag_reads == ["tags_of" if scope is PLAIN else "served_tags"]


@needs_clickhouse
@pytest.mark.parametrize("published", [False, True], ids=["committed", "published"])
async def test_a_revision_not_published_yet_keeps_its_address_withheld(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, published: bool
) -> None:
    """Fails when, under the Postgres authority, a readable revision of the target that is
    committed but not yet published serves the address while ClickHouse holds a head the
    caller's labels hide over a version that carries the withheld source's tag: judged
    by ClickHouse's head alone, the target had no say, and the revision was served where
    it is withheld once published, and where the label-blind check withholds it. The
    withhold is judged by the authority's heads as well, with the figures held back."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    versions = [_Version(NS, 1, 1, tags=(WITHHELD,)), _Version(NS, 2, 2, removed=(REMOVED,))]
    if published:
        versions.append(_Version(NS, 3, 3))
    local = LocalCH(ddl("documents"), *(_insert(v, "-") for v in versions))
    monkeypatch.setattr(documents_repo, "_default_client", lambda: local)
    world["heads"][(NS, URI)] = pg_documents.Head(_row(NS, 3), owed=not published)

    async def text_at(org: str, namespace: str, at: Any, **_: Any) -> dict[str, Any]:
        return {u: {} for u in at}  # the head's row holds its text

    monkeypatch.setattr(document_text, "text_at", text_at)
    assert await _figures(_ordinary_row) == (None, "app;dur=5", {}, True)


async def test_a_withhold_check_refuses_a_scope_of_another_target(world: dict[str, Any]) -> None:
    """Fails when the check takes a scope of one target and a namespace of another, and
    reads the names of the one for the withhold of the other, or a tags read under a
    scope reads the names of more than one target."""
    held = copy_freshness.Withheld(org=ORG, tagged=frozenset({(NS, WITHHELD)}))
    other = LabelScope(targets=("wiki",), unheld={"wiki": (REMOVED,)})
    with pytest.raises(ValueError, match="under a scope of"):
        await copy_freshness.kept(held, ORG, NS, [URI], scope=other)
    with pytest.raises(ValueError, match="one target's names"):
        await documents_repo.served_tags(ORG, LabelScope(targets=(NS, "wiki")), [URI])


# -- namespace.history_coverage ------------------------------------------------------

NOW = datetime(2030, 6, 1, tzinfo=UTC)


@pytest.fixture
def coverage(monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]) -> dict[str, Any]:
    """The reads of `namespace.history_coverage`, each counted where it is counted. The
    oldest ingestion's read (`store.retained_from`) and the change counts
    (`store.change_counts`) read every version in their ranges, `hidden` more where a
    version the caller's labels hide is there; the oldest memory version is read
    uncounted, as `_history_start` reads it. `readable` is what the caller's gate check
    answers for the namespace."""
    state: dict[str, Any] = {"hidden": 0, "readable": True}

    async def admit(*_a: Any, **_k: Any) -> bool:
        return False

    async def bounds_and_heads(*_a: Any, **_k: Any) -> Any:
        _counted(1)  # the directory leg alone
        return {}, {}, None

    async def oldest_version(*_a: Any, **_k: Any) -> int:
        return 0

    async def change_counts(*_a: Any, **_k: Any) -> dict[str, int]:
        _counted(2 + state["hidden"])
        return {"added": 2}

    async def fence(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def shared(_org: str, _ns: str, bounds: list[int], _p: str = "") -> list[Any]:
        return [memory_past.SharedSet() for _ in bounds]

    async def reach(org: str, namespaces: list[str], **_: Any) -> Any:
        found = list(namespaces) if state["readable"] else []
        return found, set(), set()

    async def first_acts(*_a: Any) -> tuple[None, None]:
        return None, None

    async def first_written(*_a: Any) -> None:
        return None

    async def retained_from(*_a: Any, **_k: Any) -> int:
        _counted(1 + state["hidden"])
        return 1_000_000_000

    async def not_fenced(*_a: Any) -> bool:
        return False

    from server.erasure.app import ledger_reads

    monkeypatch.setattr(pg_validation, "admit", admit)
    monkeypatch.setattr(memory_past_store, "bounds_and_heads", bounds_and_heads)
    monkeypatch.setattr(memory_past_store, "oldest_version", oldest_version)
    monkeypatch.setattr(memory_past_store, "change_counts", change_counts)
    monkeypatch.setattr(ledger_reads, "unfinished_reaching", fence)
    monkeypatch.setattr(memory_past, "shared_at_each", shared)
    monkeypatch.setattr(coverage_op, "reach", reach)
    monkeypatch.setattr(skills, "first_acts", first_acts)
    monkeypatch.setattr(namespace_guides, "first_written", first_written)
    monkeypatch.setattr(document_past_store, "retained_from", retained_from)
    monkeypatch.setattr(past_reads, "fenced", not_fenced)
    monkeypatch.setattr(coverage_op, "utc_now", lambda: NOW)
    return state


async def _history_coverage() -> Any:
    out = await coverage_op.handle_namespace_history_coverage(
        NamespaceHistoryCoverageInput(org=ORG, namespace=NS, since=NOW - timedelta(days=2))
    )
    return out.changes, [k.retained_from for k in out.coverage.kinds or ()]


@pytest.mark.parametrize("readable", [True, False], ids=["readable", "gate unverified"])
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_hidden_version_moves_no_figure_of_the_history_coverage(
    coverage: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool, readable: bool
) -> None:
    """Fails when `namespace.history_coverage` keeps the figures of its reads under the
    label condition, whose rows and bytes grow with a version the caller's labels hide:
    the ledger row and `Server-Timing` told a namespace that holds one from one that holds
    none. Held back at the op's start, whatever the caller's gate check answers."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    coverage["readable"] = readable
    none = await _figures(_history_coverage)
    coverage["hidden"] = 1
    one = await _figures(_history_coverage)
    assert one == none
    assert none[1:] == ("app;dur=5", {}, True)


@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_the_history_coverage_of_an_org_with_no_labelled_row_keeps_its_figures(
    coverage: dict[str, Any], world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the plain filter, in an org that holds no labelled row, loses the
    coverage's figures: no version there is hidden from any reader."""
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    world["scope"], world["possible"] = PLAIN, False
    _, timing, ledger, held = await _figures(_history_coverage)
    assert held is False
    assert timing.startswith("app;dur=5, ch;") and ledger["out_ch_statements"] != "0"
