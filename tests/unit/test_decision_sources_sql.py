"""The lineage edge store's rewrites on real SQL (clickhouse-local over schema.sql): a
stale copy never brings back text an erasure scrubbed, two writers at one version count
once, and the deleted and erasure forms answer in edges."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.code.store.index import CodeRepo
from server.core import governance_journal
from server.erasure.store import steps_lineage
from server.memory.app import speaker_decisions
from server.memory.domain.lineage import LineageEdge, Quote
from server.memory.store import decision_sources as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

AGENT = "loom-decisions"
M1 = "00000000-0000-0000-0000-0000000000a1"
M2 = "00000000-0000-0000-0000-0000000000a2"
V1 = 1_000


def _edge(key: str = "decision:k", uri: str = "doc.md", **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="o",
        key=("trunk", AGENT, "-", "-", key),
        doc_namespace="docs",
        source_uri=uri,
        memory_id=M1,
        section="Intro",
        doc_revision=2,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(Quote("ship it now", None, "", None, None, None, ""),),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        doc_user_id="u",
        version=V1,
    )
    base.update(over)
    return LineageEdge(**base)


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("decision_sources"), ddl("documents"))


async def _put(ch: Any, edge: LineageEdge, version: int | None = None) -> None:
    await ch.insert(store.TABLE, [store._row(edge, version or edge.version)])


async def _heads(ch: Any) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT memory_key, source_uri, state, cause, quotes, section, doc_user_id, pass_id,"
        " version FROM loom.decision_sources FINAL ORDER BY memory_key, source_uri"
    )


async def _versions(ch: Any) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT memory_key, source_uri, quotes, section, version FROM loom.decision_sources"
        " ORDER BY version"
    )


async def test_a_stale_act_after_a_scrub_writes_nothing(ch: KeptCH) -> None:
    copy = _edge()
    await _put(ch, copy)
    await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    n = await store.set_edge_state([copy], state="retired", cause="deleted", ch=ch)
    assert n == 0
    (head,) = await _heads(ch)
    assert (head["state"], head["cause"], head["quotes"]) == ("live", "erasure", "[]")
    assert (head["section"], head["doc_user_id"]) == ("", "")
    assert all(v["quotes"] == "[]" and v["section"] == "" for v in await _versions(ch))


async def test_a_stale_drop_after_a_scrub_leaves_the_stamp(ch: KeptCH) -> None:
    copy = _edge()
    await _put(ch, copy)
    await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    await store.drop_edges("o", [copy], ch=ch)
    (head,) = await _heads(ch)
    assert head["cause"] == "erasure"
    assert all(v["version"] > V1 for v in await _versions(ch))


async def test_a_stale_purge_write_after_a_scrub_leaves_the_stamp(ch: KeptCH) -> None:
    copy = _edge()
    await _put(ch, copy)
    await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    await store.set_edge_state([copy], state="deleted", cause="retention", ch=ch)
    (head,) = await _heads(ch)
    assert head["source_uri"] == "doc.md" and head["cause"] == "erasure"


async def test_the_copys_text_is_never_written(ch: KeptCH) -> None:
    await _put(ch, _edge(quotes=()))
    copy = _edge(quotes=(Quote("x", None, "", None, None, None, ""),))
    assert await store.set_edge_state([copy], state="kept", kept_by="pinned", ch=ch) == 1
    (head,) = await _heads(ch)
    assert (head["state"], head["quotes"], head["version"]) == ("kept", "[]", V1 + 1)


async def test_changed_at_moves_only_on_a_state_change(ch: KeptCH) -> None:
    await _put(ch, _edge(state="kept"))
    await _put(ch, _edge(uri="b.md"))
    before = {
        r["source_uri"]: r["changed_at"]
        for r in await ch.query_all("SELECT source_uri, changed_at FROM loom.decision_sources")
    }
    kept, live = _edge(state="kept"), _edge(uri="b.md")
    await asyncio.sleep(0.01)
    await store.set_edge_state([kept], state="kept", judged_version=5, ch=ch)
    await store.set_edge_state([live], state="retired", cause="deleted", ch=ch)
    after = {
        r["source_uri"]: r["changed_at"]
        for r in await ch.query_all(
            "SELECT source_uri, changed_at FROM loom.decision_sources FINAL"
        )
    }
    assert after["doc.md"] == before["doc.md"] and after["b.md"] > before["b.md"]


async def test_a_batch_of_rewrites_lands_only_over_the_versions_read(ch: KeptCH) -> None:
    """Fails when one statement of a run's rewrites writes over a head that moved since
    its read, or writes a value that is not the edge's own."""
    read = _edge(uri="a.md", state="retired", cause="deleted")
    stamped = _edge(uri="b.md")
    for e in (read, stamped):
        await _put(ch, e)
    await _put(ch, replace(stamped, quotes=(), section="", cause="erasure"), V1 + 10**9)
    fresh = replace(
        read,
        memory_id=M2,
        state="live",
        cause="",
        section="Body",
        doc_revision=5,
        quotes=(Quote("ship it later", None, "", None, None, None, ""),),
        item_time=datetime(2026, 1, 2, 3, 4, 5),  # read back naive, in UTC
        source_name="wiki",
        doc_user_id="u2",
        judged_version=9,
    )
    missed = await store.rewrite_edges([(fresh, V1), (replace(stamped, memory_id=M2), V1)], ch=ch)
    assert [e.source_uri for e in missed] == ["b.md"]
    heads = {
        e.source_uri: e for e in (await store.edges_of_decisions("o", [read.key], ch=ch))[read.key]
    }
    got = heads["a.md"]
    assert got.version == V1 + 1
    assert replace(got, version=fresh.version, changed_at=None) == replace(
        fresh, outcome_quote_sha256=store._outcome_sha256(fresh), changed_at=None
    )
    assert (heads["b.md"].cause, heads["b.md"].quotes, heads["b.md"].memory_id) == (
        "erasure",
        (),
        M1,
    )


class _Competing(KeptCH):
    """Inserts `rival` after the rewrite and before its read-back."""

    rival: dict[str, Any] | None = None

    async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> Any:
        if self.rival is not None and "judged_version, quotes" in sql:
            rival, self.rival = self.rival, None
            await self.insert(store.TABLE, [rival])
        return await super().query_all(sql, params, settings=settings)


async def test_two_writers_at_one_version_count_once(tmp_path: Path) -> None:
    for own, answer in ((False, 0), (True, 1)):
        ch = _Competing(tmp_path / str(own), ddl("decision_sources"))
        copy = _edge()
        await _put(ch, copy)
        rival = store._row(replace(copy, state="refused"), V1 + 1)
        if own:
            rival = store._row(replace(copy, state="retired", cause="deleted", pass_id="p_1"), 0)
            rival["version"] = V1 + 1
            rival["quotes"] = store._row(copy, 0)["quotes"]
        ch.rival = rival
        n = await store.set_edge_state(
            [copy], state="retired", cause="deleted", pass_id="p_1", ch=ch
        )
        assert n == answer


async def test_the_deleted_form_answers_the_edges_that_landed(ch: KeptCH) -> None:
    first, second = _edge(uri="a.md"), _edge(uri="b.md", version=V1 + 5)
    await _put(ch, first)
    await _put(ch, second)
    stamp = replace(second, quotes=(), section="", cause="erasure")
    await _put(ch, stamp, V1 + 1_000_000_000)
    n = await store.set_edge_state(
        [first, second], state="deleted", cause="retention", pass_id="p_1", ch=ch
    )
    assert n == 1
    heads = {r["source_uri"]: r for r in await _heads(ch)}
    assert set(heads) == {"", "b.md"}
    assert (heads[""]["state"], heads[""]["cause"], heads[""]["pass_id"]) == (
        "deleted",
        "retention",
        "p_1",
    )
    assert heads["b.md"]["cause"] == "erasure"


async def test_the_erasure_form_counts_the_keys_left_with_no_edge(ch: KeptCH) -> None:
    k1, k2 = _edge(uri="a.md"), _edge(uri="b.md")
    j = _edge(key="decision:j")
    for e in (k1, k2, j):
        await _put(ch, e)
    await _put(ch, replace(j, quotes=()), time.time_ns() + 10**15)  # written after {now}
    n = await store.set_edge_state([k1, k2, j], state="deleted", cause="erasure", ch=ch)
    assert n == 2
    left = await ch.query_all("SELECT DISTINCT memory_key FROM loom.decision_sources")
    assert left == [{"memory_key": "decision:j"}]


@pytest.mark.parametrize(
    ("cause", "heads"), [("retention", ["deleted"]), ("erasure", [])], ids=["retention", "erasure"]
)
async def test_a_deleted_edge_goes_inside_the_derived_rows_path(
    ch: KeptCH, census_guard: Callable[[Any], None], cause: str, heads: list[str]
) -> None:
    """A purge confirms its keys inside `decision.purge`, whose tables do not hold the
    lineage: the store enters `store.derived` for the edge delete of either form."""
    edge = _edge()
    await _put(ch, edge)
    census_guard(ch)
    with governance_journal.not_journalled("decision.purge"):
        assert await store.set_edge_state([edge], state="deleted", cause=cause, ch=ch) == 1
    assert [h["state"] for h in await _heads(ch)] == heads


async def test_the_cascade_counts_of_several_sources_come_from_one_read(ch: KeptCH) -> None:
    """Fails when a source's counts differ from its own `cascade_counts`, or a source
    with no edge is missing."""
    rows = [
        ("calls", "a.md", "retired"),
        ("calls", "b.md", "retired"),
        ("calls", "c.md", "deleted"),
        ("calls", "d.md", "live"),  # not the cascade's
        ("decks", "e.md", "kept"),
    ]
    for n, (source, uri, state) in enumerate(rows):
        edge = _edge(key=f"decision:{n}", uri=uri, source_name=source, state=state)
        await _put(ch, replace(edge, key=("docs", *edge.key[1:]), doc_namespace="docs"))
    # The same source's documents read from another namespace are that namespace's.
    other = _edge(key="decision:x", uri="z.md", source_name="calls", state="retired")
    await _put(ch, replace(other, key=("elsewhere", *other.key[1:]), doc_namespace="elsewhere"))
    names = ["calls", "decks", "notes"]
    found = await store.cascade_by_sources("o", "docs", names, ch=ch)  # type: ignore[arg-type]
    assert found == {"calls": {"retired": 2, "deleted": 1}, "decks": {"kept": 1}}
    for name in names:
        alone = await store.cascade_counts("o", "docs", source_name=name, ch=ch)  # type: ignore[arg-type]
        assert found.get(name, {}) == alone


async def test_a_sources_edges_come_in_keyset_pages_of_its_own_namespace(ch: KeptCH) -> None:
    """Fails when a deleted edge, another source's, another namespace's or a copy read
    from another namespace is answered, or when a page repeats or skips an edge."""
    rows = [
        ("decision:1", "a.md", "calls", "live"),
        ("decision:1", "b.md", "calls", "retired"),
        ("decision:2", "a.md", "calls", "kept"),
        ("decision:3", "c.md", "calls", "deleted"),
        ("decision:4", "d.md", "decks", "live"),
    ]
    for key, uri, source, state in rows:
        edge = _edge(key=key, uri=uri, source_name=source, state=state)
        await _put(ch, replace(edge, key=("docs", *edge.key[1:]), doc_namespace="docs"))
    # The source's documents cited from another namespace, and read from another one.
    other = _edge(key="decision:5", uri="z.md", source_name="calls")
    await _put(ch, replace(other, key=("elsewhere", *other.key[1:]), doc_namespace="elsewhere"))
    read = _edge(key="decision:6", uri="y.md", source_name="calls")
    await _put(ch, replace(read, key=("docs", *read.key[1:]), doc_namespace="elsewhere"))
    pages: list[list[tuple[str, str]]] = []
    after = ("", "")
    while page := await store.edges_of_source("o", "docs", "calls", after=after, limit=2, ch=ch):  # type: ignore[arg-type]
        pages.append([(e.key[4], e.source_uri) for e in page])
        after = (page[-1].key[4], page[-1].source_uri)
    assert pages == [[("decision:1", "a.md"), ("decision:1", "b.md")], [("decision:2", "a.md")]]


OLD, OWN = "pr:github.com/Org/App#4", "pr:github.com/fork/app#4"
AT = datetime(2026, 9, 1, 12)  # when org/app's 4 merged


def _pr(key: str, uri: str, **over: Any) -> LineageEdge:
    """An edge as the extractor writes one of a PR's description."""
    return _edge(key, uri, **{"item_type": "pr_description", "doc_revision": 0, **over})


async def _keys(ch: Any) -> dict[str, list[str]]:
    rows = await ch.query_all(
        "SELECT memory_key, speaker_keys FROM loom.decision_sources FINAL ORDER BY memory_key"
    )
    return {str(r["memory_key"]): list(r["speaker_keys"]) for r in rows}


async def test_an_edge_takes_its_authors_key_over_the_version_read_alone(ch: KeptCH) -> None:
    """Fails when the key lands over a head another writer moved, or changes another
    column of the edge: a moved `changed_at` reads as a late extraction."""
    read, moved = _edge("a", OLD), _edge("b", OLD)
    for e in (read, moved):
        await _put(ch, e)
    await _put(ch, replace(moved, state="refused"), V1 + 1)
    [before] = (await store.edges_of_decisions("o", [read.key], ch=ch))[read.key]
    named = "uid:github:Org"
    assert await store.set_person_key([(read, named), (moved, named)], ch=ch) == 1
    assert await _keys(ch) == {"a": [named], "b": []}
    [after] = (await store.edges_of_decisions("o", [read.key], ch=ch))[read.key]
    assert after == replace(before, speaker_keys=(named,), version=V1 + 1)


async def test_a_decision_is_the_named_authors_or_else_the_citations(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when two authors of one number are taken for each other, when an address is
    compared by case, when a page past the first is not read, or when a document stored at a
    PR's address is taken for the PR."""
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    monkeypatch.setattr(speaker_decisions, "PR_EDGES_PAGE", 2)
    for e in (
        _pr("own", OWN),
        _pr("old", OLD, item_time=AT),
        _pr("old_refused", OLD, state="refused", item_time=AT),
        _pr("other", "pr:github.com/team/lib#4", item_time=AT),
        # org/app's 4 as another row of the number would not name it.
        _pr("old_unread", OLD, item_time=datetime(2026, 9, 2)),
        _pr("own_refused", OWN, state="refused"),
        _edge("page", "doc.md"),
        # A document may be stored at a PR's address, and its edge name whoever spoke there.
        _edge("document", OLD),
        _edge("document_4", OLD, doc_revision=0, item_time=AT),
        _edge("document_spoken", OLD, speaker_keys=("uid:github:Org",)),
        _edge("page_named", "doc.md", doc_namespace="x", speaker_keys=("uid:github:Org",)),
    ):
        await _put(ch, e)

    async def authors(numbers: list[int]) -> dict[speaker_decisions.Change, str]:
        return {(n, AT): "Org" for n in numbers if n == 4}

    assert await speaker_decisions.name_authors("o", "docs", {"github.com/org/app"}, authors)
    held = await _keys(ch)
    assert {k for k, v in held.items() if v == ["uid:github:Org"]} == {
        "old",
        "old_refused",
        "document_spoken",
        "page_named",
    }

    async def found(login: str, *cited: str) -> list[str]:
        keys = await speaker_decisions.read_back(
            "o", "docs", set(cited), lambda kind, ident: (kind, ident) == ("github", login)
        )
        return [k[4] for k in keys]

    assert await found("Org") == ["old", "old_refused"]
    # Another person's 4, even where the address is the same one.
    assert await found("fork", OWN.lower(), OLD.lower()) == ["old_unread", "own"]
    assert await speaker_decisions.authors_named("o", ["docs", "x"], ["ORG"], limit=9) == {
        "docs": ["Org"]
    }


@pytest.mark.parametrize("edge_zone", [None, UTC])
@pytest.mark.parametrize("row_zone", [None, UTC])
async def test_an_author_is_found_whichever_side_names_the_zone(
    monkeypatch: pytest.MonkeyPatch, edge_zone: Any, row_zone: Any
) -> None:
    """Fails when a merge time read with its zone and one read without are two changes: the
    author would not be kept, and the row that names them is deleted next."""
    edge = _pr("old", OLD, item_time=AT.replace(microsecond=5000, tzinfo=edge_zone))
    kept: list[tuple[LineageEdge, str]] = []

    async def pages(*a: Any, **kw: Any) -> list[LineageEdge]:
        return [edge]

    async def keep(pairs: list[tuple[LineageEdge, str]]) -> int:
        kept.extend(pairs)
        return len(pairs)

    class Ledger:
        async def query_all(self, *a: Any, **kw: Any) -> list[dict[str, Any]]:
            return [{"pr_number": 4, "merged_at": AT.replace(tzinfo=row_zone), "login": "Org"}]

    monkeypatch.setattr(store, "pr_edges", pages)
    monkeypatch.setattr(store, "set_person_key", keep)
    repo = CodeRepo(Ledger())

    async def authors(numbers: list[int]) -> dict[speaker_decisions.Change, str]:
        return await repo.pr_authors("o", "code", numbers)

    assert await speaker_decisions.name_authors("o", "docs", {"github.com/org/app"}, authors)
    assert kept == [(edge, "uid:github:Org")]
