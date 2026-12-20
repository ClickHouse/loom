"""The erasure steps over lineage edges (`server.erasure.store.steps_lineage`): stamps
that land above every version read, keys chosen from every version so a resumed step
finishes, a bound on rounds, slices that fit one form field, and the repair of an erasure
a build with no step for the table completed, bounded to the versions before its census."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.core.ch import sequential_reads_active
from server.erasure.store import steps_lineage
from server.erasure.store.predicates import EDGE_NS_EQ, USER_DOC_EDGES
from server.memory.domain.lineage import LineageEdge, Quote
from server.memory.store import decision_sources as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

AGENT = "loom-decisions"
M1 = "00000000-0000-0000-0000-0000000000a1"
V1 = 1_000
local = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _edge(namespace: str = "trunk", **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="o",
        key=(namespace, AGENT, "-", "-", "decision:k"),
        doc_namespace="docs",
        source_uri="doc.md",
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


class _Hooked(KeptCH):
    """Runs `hooks[(kind, n)]` after the n-th statement of that kind (INSERT, DELETE);
    `refuse` names a kind whose next statement raises instead."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.hooks: dict[tuple[str, int], Any] = {}
        self.seen: dict[str, int] = {}
        self.refuse = ""

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        kind = sql.split()[0]
        if kind == self.refuse:
            self.refuse = ""
            raise RuntimeError("stopped")
        await super().execute(sql, params, settings=settings)
        if kind in ("INSERT", "DELETE"):
            self.seen[kind] = self.seen.get(kind, 0) + 1
            hook = self.hooks.pop((kind, self.seen[kind]), None)
            if hook is not None:
                await hook()


@pytest.fixture
def ch(tmp_path: Path) -> _Hooked:
    return _Hooked(tmp_path, ddl("decision_sources"), ddl("documents"))


async def _put(ch: Any, edge: LineageEdge, version: int | None = None) -> None:
    rows = [store._row(edge, version or edge.version)]
    await KeptCH.insert(ch, store.TABLE, rows)


async def _count(ch: Any, where: str, **params: Any) -> int:
    row = await ch.query_one(
        f"SELECT count() AS n FROM loom.decision_sources WHERE org = {{org:String}} AND {where}",
        {"org": "o", **params},
    )
    return int(row["n"])


async def _head(ch: Any) -> dict[str, Any]:
    (head,) = await ch.query_all(
        "SELECT state, cause, quotes, section, doc_user_id, version FROM loom.decision_sources FINAL"
    )
    return head


@local
async def test_a_user_scrub_stopped_after_its_stamp_finishes_when_resumed(ch: _Hooked) -> None:
    await _put(ch, _edge())
    ch.refuse = "DELETE"
    with pytest.raises(RuntimeError):
        await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    assert await _count(ch, USER_DOC_EDGES, uid="u") == 1  # the text under the stamp
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 1
    assert await _count(ch, USER_DOC_EDGES, uid="u") == 0
    assert await _count(ch, "1") == 1
    head = await _head(ch)
    assert (head["cause"], head["quotes"], head["doc_user_id"]) == ("erasure", "[]", "")


@local
async def test_a_text_less_backfilled_edge_is_stamped_once(ch: _Hooked) -> None:
    await _put(ch, _edge(quotes=(), section=""))
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 1
    head = await _head(ch)
    assert (head["state"], head["cause"], head["doc_user_id"]) == ("live", "erasure", "")
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 0


@local
async def test_an_edge_quoting_a_users_document_before_doc_user_id_counts(ch: _Hooked) -> None:
    await _put(ch, _edge(doc_user_id=""))
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, user_id) VALUES"
        " ('o', 'docs', 'doc.md', 'u')"
    )
    assert await _count(ch, USER_DOC_EDGES, uid="u") == 1
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 1
    assert await _count(ch, USER_DOC_EDGES, uid="u") == 0


@local
async def test_the_cross_scrub_keeps_the_uploader(ch: _Hooked) -> None:
    await _put(ch, _edge())
    await _put(ch, _edge(namespace="docs"))  # the erased namespace's own decision
    assert await steps_lineage.scrub_cross_edges("o", ["docs"], ch=ch) == 1
    (cross,) = await ch.query_all(
        "SELECT cause, quotes, doc_user_id FROM loom.decision_sources FINAL"
        " WHERE namespace = 'trunk'"
    )
    assert (cross["cause"], cross["quotes"], cross["doc_user_id"]) == ("erasure", "[]", "u")


@local
async def test_a_cross_scrub_stopped_after_its_stamp_finishes_when_resumed(ch: _Hooked) -> None:
    await _put(ch, _edge())
    ch.refuse = "DELETE"
    with pytest.raises(RuntimeError):
        await steps_lineage.scrub_cross_edges("o", "docs", ch=ch)
    assert await _count(ch, EDGE_NS_EQ, ns="docs") == 1
    assert await steps_lineage.scrub_cross_edges("o", "docs", ch=ch) == 1
    assert await _count(ch, EDGE_NS_EQ, ns="docs") == 0


@local
async def test_a_rewrite_interleaved_with_a_round_is_deleted(ch: _Hooked) -> None:
    await _put(ch, _edge())
    stale = _edge(quotes=(Quote("stale words", None, "", None, None, None, ""),))

    async def stale_rewrite() -> None:
        await _put(ch, stale, V1 + 1)
        assert (await _head(ch))["cause"] == "erasure"

    ch.hooks[("INSERT", 1)] = stale_rewrite  # between the stamp and its delete
    ch.hooks[("DELETE", 1)] = stale_rewrite  # after the delete: the next round's work
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 1
    assert ch.seen["DELETE"] == 2  # a second round deleted the late rewrite
    assert await _count(ch, "1") == 1
    assert (await _head(ch))["cause"] == "erasure"


@local
async def test_a_key_selected_by_three_rounds_in_a_row_fails_the_step(
    ch: _Hooked, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _put(ch, _edge())

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(steps_lineage, "_stamp_slice", nothing)
    with pytest.raises(RuntimeError):
        await steps_lineage.scrub_user_edges("o", "u", ch=ch)


LONG = "u" * 200


@pytest.mark.parametrize("scope", ["user", "cross"])
async def test_each_slice_is_stamped_above_its_own_top(scope: str) -> None:
    columns = ("namespace", "agent", "user_id", "session_id", "memory_key", "doc_namespace")
    keys = [
        dict(zip(columns, ("trunk", AGENT, "-", "-", f"k{i}", "docs"), strict=True))
        | {"source_uri": f"{LONG}{i}", "top": 10_000 + i}
        for i in range(1000)
    ]
    ch = RecordingCH().on("AS top FROM loom.decision_sources", keys, times=1)
    ch.on("AS top FROM loom.decision_sources", [])
    if scope == "user":
        n = await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    else:
        n = await steps_lineage.scrub_cross_edges("o", "docs", ch=ch)
    assert n == 1000
    for s in ch.calls:
        for name, value in s.params.items():
            assert len(ch_params.format_bind_value(value).encode()) <= ch_params.FIELD_BYTES, name
    kinds = [s.sql.split()[0] for s in ch.statements()]
    assert kinds[0] == "SELECT" and kinds[-1] == "SELECT"
    stamps = ch.statements()[1:-1]
    assert len(stamps) > 2 and [s.sql.split()[0] for s in stamps] == ["INSERT", "DELETE"] * (
        len(stamps) // 2
    )
    tops = {(k["memory_key"]): k["top"] for k in keys}
    for insert, delete in zip(stamps[::2], stamps[1::2], strict=True):
        assert insert.params["v"] == delete.params["below"]
        assert insert.params["keys"] == delete.params["keys"]
        top = max(tops[key[4]] for key in insert.params["keys"])
        assert insert.params["v"] >= top + steps_lineage.SCRUB_MARGIN


# A census time and the versions on either side of it.
CENSUS = datetime(2026, 10, 17, 8, 0)
BEFORE = steps_lineage.version_at(CENSUS) - 1_000
SINCE = steps_lineage.version_at(CENSUS) + 1_000


def test_version_at_is_nanoseconds_of_utc() -> None:
    assert steps_lineage.version_at(datetime(1970, 1, 1, 0, 0, 1, 5)) == 1_000_005_000


@local
async def test_a_repair_stamps_only_heads_written_before_the_census(ch: _Hooked) -> None:
    """The user's edge written before the census is stamped; one at another address
    written since keeps its quotes, and an older version under it goes."""
    await _put(ch, _edge(), BEFORE)
    later = _edge(source_uri="later.md")
    await _put(ch, later, BEFORE - 5)
    await _put(ch, later, SINCE)
    assert await steps_lineage.count_before("o", "user", "u", verified_at=CENSUS, ch=ch) == 2
    assert await steps_lineage.scrub_user_edges("o", "u", before=CENSUS, ch=ch) == 2
    assert await steps_lineage.count_before("o", "user", "u", verified_at=CENSUS, ch=ch) == 0
    rows = await ch.query_all(
        "SELECT source_uri, cause, quotes, version FROM loom.decision_sources ORDER BY source_uri"
    )
    assert [(r["source_uri"], r["cause"]) for r in rows] == [
        ("doc.md", "erasure"),
        ("later.md", ""),
    ]
    assert rows[1]["version"] == SINCE and rows[1]["quotes"] != "[]"


@local
async def test_a_namespace_repair_deletes_and_scrubs_up_to_the_census(ch: _Hooked) -> None:
    await _put(ch, _edge(namespace="docs"), BEFORE)  # the erased namespace's decision
    await _put(ch, _edge(namespace="docs", key=("docs", AGENT, "-", "-", "decision:new")), SINCE)
    await _put(ch, _edge(), BEFORE)  # another namespace's decision quoting its document
    assert (
        await steps_lineage.count_before("o", "namespace", ["docs"], verified_at=CENSUS, ch=ch) == 2
    )
    await steps_lineage.delete_edges_by_namespace("o", ["docs"], before=CENSUS, ch=ch)
    assert await steps_lineage.scrub_cross_edges("o", ["docs"], before=CENSUS, ch=ch) == 1
    assert (
        await steps_lineage.count_before("o", "namespace", "docs", verified_at=CENSUS, ch=ch) == 0
    )
    rows = await ch.query_all(
        "SELECT namespace, memory_key, cause FROM loom.decision_sources FINAL ORDER BY namespace"
    )
    assert [(r["namespace"], r["memory_key"], r["cause"]) for r in rows] == [
        ("docs", "decision:new", ""),
        ("trunk", "decision:k", "erasure"),
    ]


class _Sent(_Hooked):
    """Keeps every statement sent to execute, with the values it bound."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        self.sent.append((sql, dict(params or {})))
        await super().execute(sql, params, settings=settings)

    def deletes(self) -> list[tuple[str, dict[str, Any]]]:
        return [(sql, bound) for sql, bound in self.sent if sql.split()[0] == "DELETE"]


@pytest.fixture
def proposals(tmp_path: Path) -> _Sent:
    return _Sent(tmp_path, ddl("decision_proposals"), ddl("documents"))


_PROPOSE = (
    "INSERT INTO loom.decision_proposals (org, namespace, agent, memory_key, proposal_id,"
    " doc_namespace, source_uri, doc_user_id, quotes, state, version) "
)


async def _propose(ch: Any, proposal_id: str, uri: str, uploader: str, **over: Any) -> None:
    await ch.execute(
        _PROPOSE + "VALUES ({org:String}, 'trunk', {agent:String}, 'decision:k', {id:String},"
        " 'docs', {uri:String}, {uploader:String}, '[\"ship it now\"]', 'pending', {v:UInt64})",
        {"org": "o", "agent": AGENT, "id": proposal_id, "uri": uri, "uploader": uploader, "v": V1}
        | over,
    )


async def _wrote(ch: Any, uri: str, user_id: str) -> None:
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, user_id) VALUES"
        " ('o', 'docs', {uri:String}, {uid:String})",
        {"uri": uri, "uid": user_id},
    )


async def _left(ch: Any) -> list[tuple[str, str]]:
    rows = await ch.query_all(
        "SELECT org, proposal_id FROM loom.decision_proposals ORDER BY org, proposal_id"
    )
    return [(r["org"], r["proposal_id"]) for r in rows]


@local
async def test_a_user_delete_takes_the_proposals_of_both_arms_by_bound_keys(
    proposals: _Sent,
) -> None:
    """Every version of a proposal stamped with the user and of one that only a document
    the user wrote names goes, each counted once; another user's and another org's stay.
    No delete holds a subquery, and a run that reads no proposal sends nothing."""
    await _propose(proposals, "stamped", "doc.md", "u")
    await _propose(proposals, "stamped", "doc.md", "u", v=V1 + 1)
    await _wrote(proposals, "doc.md", "u")  # the same proposal through both arms
    await _propose(proposals, "unstamped", "old.md", "")
    await _wrote(proposals, "old.md", "u")
    await _propose(proposals, "theirs", "theirs.md", "v")
    await _wrote(proposals, "theirs.md", "v")
    await _propose(proposals, "elsewhere", "doc.md", "u", org="o2")
    assert await steps_lineage.delete_proposals_by_user("o", "u", ch=proposals) == 3
    assert await _left(proposals) == [("o", "theirs"), ("o2", "elsewhere")]
    (delete,) = proposals.deletes()
    assert "SELECT" not in delete[0]
    assert sorted(key[5] for key in delete[1]["keys"]) == ["stamped", "unstamped"]
    sent = len(proposals.sent)
    assert await steps_lineage.delete_proposals_by_user("o", "u", ch=proposals) == 0
    assert len(proposals.sent) == sent


@local
async def test_a_user_delete_of_more_keys_than_a_field_holds_goes_a_slice_at_a_time(
    proposals: _Sent,
) -> None:
    """Each delete binds keys that fit one form field, and a run stopped after a slice
    reads what is left when it runs again."""
    await proposals.execute(
        _PROPOSE + "SELECT 'o', 'trunk', {agent:String},"
        " concat('decision:', repeat('k', 200), toString(number)), concat('p', toString(number)),"
        " 'docs', 'doc.md', 'u', '[]', 'pending', 1 FROM numbers(600)",
        {"agent": AGENT},
    )
    await _propose(proposals, "theirs", "theirs.md", "v")

    async def stop() -> None:
        raise RuntimeError("stopped")

    proposals.hooks[("DELETE", 1)] = stop
    with pytest.raises(RuntimeError):
        await steps_lineage.delete_proposals_by_user("o", "u", ch=proposals)
    (first,) = proposals.deletes()
    left = 600 - len(first[1]["keys"])
    assert 0 < left < 600 and len(await _left(proposals)) == left + 1
    assert await steps_lineage.delete_proposals_by_user("o", "u", ch=proposals) == left
    assert await _left(proposals) == [("o", "theirs")]
    deletes = proposals.deletes()
    assert len(deletes) > 2
    for sql, bound in deletes:
        assert "SELECT" not in sql
        assert len(ch_params.format_bind_value(bound["keys"]).encode()) <= ch_params.FIELD_BYTES
    assert len({tuple(key) for _, bound in deletes for key in bound["keys"]}) == 600


async def test_a_user_delete_that_reads_no_proposal_sends_no_other_statement() -> None:
    ch = RecordingCH().on("FROM loom.decision_proposals", [])
    assert await steps_lineage.delete_proposals_by_user("o", "u", ch=ch) == 0
    assert [(s.kind, s.sql.split()[0]) for s in ch.calls] == [("query_all", "SELECT")]


async def test_a_user_delete_counts_a_slice_as_its_key_read_reads() -> None:
    """The count that decides whether a slice's delete is sent reads with sequential
    consistency, as the key read does, so it finds the proposals that read found."""
    sequential: list[tuple[str, bool]] = []

    class _Scoped(RecordingCH):
        def _read(self, kind: str, sql: str, *args: Any, **kwargs: Any) -> Any:
            if "FROM loom.decision_proposals" in sql:
                sequential.append((kind, sequential_reads_active()))
            return super()._read(kind, sql, *args, **kwargs)

    key = dict(zip(steps_lineage._PROPOSAL_KEY, ("trunk", AGENT, "-", "-", "k", "p"), strict=True))
    ch = _Scoped().on("SELECT DISTINCT", [key]).on("count()", [{"n": 2}])
    ch.on("system.mutations", [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0}])
    assert await steps_lineage.delete_proposals_by_user("o", "u", ch=ch) == 2
    assert sequential == [("query_all", True), ("query_one", True)]
    (delete,) = ch.statements(kind="execute")
    assert delete.params["keys"] == [("trunk", AGENT, "-", "-", "k", "p")]
