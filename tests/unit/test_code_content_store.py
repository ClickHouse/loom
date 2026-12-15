"""A member of a multi-branch repository reads its chunk content through the store,
filtered to the chunks its member rows name and with its own lines; every other
namespace reads exactly as before (server/code/store/index/content_store.py)."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.domain.index import stores
from server.code.domain.index.repos import RegistryUnread
from server.code.store.index import content_store
from server.code.store.index.content_store import ChunkSource
from server.core.errors import IndexingError
from server.identity.app import org_rule_readers

ORG = "acme"
STORE = "crs-" + "a" * 24


def _registry(*members: tuple[str, str]) -> None:
    rows: list[dict[str, Any]] = [
        {"org": ORG, "namespace": STORE, "row_kind": "repository", "active": True}
    ]
    rows += [
        {
            "org": ORG,
            "namespace": ns,
            "row_kind": "member",
            "repository": STORE,
            "store": st,
            "active": True,
        }
        for ns, st in members
    ]
    stores.set_store_rows(rows)


@pytest.fixture(autouse=True)
def _fresh_registry() -> Any:
    stores.set_store_rows([])
    yield
    stores.set_store_rows([])


def test_a_namespace_with_its_own_content_reads_the_statement_it_read_before() -> None:
    src = ChunkSource(org=ORG, namespace="widgets-main")
    assert src.table_sql() == "loom.code_chunks FINAL"
    assert src.table_sql("loom.code_chunks_prefix") == "loom.code_chunks_prefix FINAL"
    assert src.namespace_sql() == "namespace = {ns:String}"
    assert src.params() == {}
    assert src.stats_namespace() == "widgets-main"


async def test_a_single_branch_namespace_is_not_shared() -> None:
    src = await content_store.chunk_source(ORG, "widgets-main")
    assert not src.shared


async def test_a_member_with_content_of_its_own_is_not_shared() -> None:
    _registry(("widgets-restricted", ""))
    src = await content_store.chunk_source(ORG, "widgets-restricted")
    assert not src.shared


async def test_chunk_reads_refuse_until_the_registry_is_read() -> None:
    stores.reset_for_tests()
    with pytest.raises(RegistryUnread):
        await content_store.chunk_source(ORG, "widgets-main")


async def test_an_eligible_member_reads_the_store_through_its_member_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(("widgets-main", STORE))

    async def eligible(org: str, ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    src = await content_store.chunk_source(ORG, "widgets-main")
    assert src.shared
    assert src.params() == {"content_store": STORE, "content_member": "widgets-main"}
    assert src.stats_namespace() == STORE
    where = src.namespace_sql()
    assert "namespace = {content_store:String} AND chunk_id IN (" in where
    assert "FROM loom.code_chunk_members FINAL" in where
    assert "namespace = {content_member:String}" in where
    view = src.table_sql()
    # The view answers the member's namespace and the member's lines, so a caller's
    # `namespace = {ns:String}` predicate and its line columns keep their meaning.
    assert "{content_member:String} AS namespace" in view
    for col in ("start_line", "end_line", "kind", "indexed_commit"):
        assert f"m.{col} AS {col}" in view
    # The store's name is a parameter, never spliced into the statement.
    assert STORE not in where and STORE not in view


def test_bind_leaves_a_statement_of_a_namespace_with_its_own_content_unchanged() -> None:
    sql = "SELECT path FROM loom.code_chunks FINAL WHERE org = {org:String}"
    params = {"org": ORG, "ns": "w"}
    assert ChunkSource(ORG, "w").bind(sql, params) == (sql, params)


def test_bind_reads_a_member_through_its_view_of_the_store() -> None:
    src = ChunkSource(ORG, "widgets-dev", store=STORE)
    sql, params = src.bind(
        "SELECT path FROM loom.code_chunks FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String}",
        {"org": ORG, "ns": "widgets-dev"},
    )
    assert "loom.code_chunks FINAL" not in sql
    assert src.table_sql(member_lines=False) in sql
    assert params == {
        "org": ORG,
        "ns": "widgets-dev",
        "content_store": STORE,
        "content_member": "widgets-dev",
    }


def test_a_view_without_the_members_lines_filters_by_its_chunk_ids_and_joins_nothing() -> None:
    src = ChunkSource(ORG, "widgets-dev", store=STORE)
    view = src.table_sql(member_lines=False)
    assert "JOIN" not in view
    assert view.count("{content_member:String} AS namespace") == 1
    assert "m.start_line" not in view
    assert "c.namespace = {content_store:String} AND c.chunk_id IN (" in view
    assert "FROM loom.code_chunks AS c FINAL" in view
    assert "FROM loom.code_chunks AS c WHERE" in src.table_sql(final=False, member_lines=False)
    assert STORE not in view


@pytest.mark.parametrize(
    "select",
    [
        "SELECT start_line FROM loom.code_chunks FINAL WHERE org = {org:String}",
        "SELECT path, min(end_line) FROM loom.code_chunks FINAL WHERE org = {org:String}",
        "SELECT path FROM loom.code_chunks FINAL WHERE kind = 'function'",
        "SELECT toString(indexed_commit) FROM loom.code_chunks FINAL",
        "SELECT * FROM loom.code_chunks FINAL WHERE org = {org:String}",
        "SELECT c.* FROM loom.code_chunks AS c FINAL",
        "SELECT path FROM loom.code_chunks FINAL ORDER BY path, start_line",
        "SELECT idf * 2 AS x FROM loom.code_chunks FINAL",
    ],
)
def test_a_statement_that_reads_the_members_lines_keeps_the_join(select: str) -> None:
    src = ChunkSource(ORG, "widgets-dev", store=STORE)
    assert content_store.reads_member_lines(select)
    sql, _ = src.bind(select, {"org": ORG})
    assert "INNER JOIN" in sql and "m.start_line AS start_line" in sql


@pytest.mark.parametrize(
    "select",
    [
        "SELECT path FROM loom.code_chunks FINAL WHERE org = {org:String}",
        "SELECT count(*) AS n FROM loom.code_chunks FINAL WHERE org = {org:String}",
        "SELECT count( * ) FROM loom.code_chunks FINAL",
        "SELECT uniqExact(path) AS n FROM loom.code_chunks FINAL WHERE embedding_model = 'm'",
        "SELECT chunk_id, path, content FROM loom.code_chunks FINAL",
    ],
)
def test_a_statement_that_never_reads_the_members_lines_gets_the_semi_join(select: str) -> None:
    src = ChunkSource(ORG, "widgets-dev", store=STORE)
    assert not content_store.reads_member_lines(select)
    sql, _ = src.bind(select, {"org": ORG})
    assert "JOIN" not in sql and "c.chunk_id IN (" in sql


def test_bind_takes_the_view_a_caller_asks_for() -> None:
    src = ChunkSource(ORG, "widgets-dev", store=STORE)
    line_free = "SELECT path FROM loom.code_chunks FINAL"
    reads = "SELECT start_line FROM loom.code_chunks FINAL"
    assert "INNER JOIN" in src.bind(line_free, {}, member_lines=True)[0]
    assert "JOIN" not in src.bind(reads, {}, member_lines=False)[0]
    assert src.bind(reads, {})[0] == src.bind(reads, {}, member_lines=True)[0]


def test_bind_rewrites_a_scan_without_final_and_a_vector_table_alike() -> None:
    src = ChunkSource(ORG, "widgets-dev", store=STORE)
    sql, _ = src.bind(
        "SELECT path FROM loom.code_chunks_prefix FINAL UNION ALL SELECT path FROM loom.code_chunks",
        {},
    )
    assert "FROM loom.code_chunks_prefix AS c FINAL WHERE" in sql
    assert "FROM loom.code_chunks AS c WHERE" in sql


async def test_a_member_that_lost_eligibility_answers_indexing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(("widgets-dev", STORE))

    async def ineligible(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(content_store, "member_eligible", ineligible)
    with pytest.raises(IndexingError) as e:
        await content_store.chunk_source(ORG, "widgets-dev")
    assert e.value.code == "INDEXING"
    assert e.value.status_code == 503


async def test_eligibility_fails_closed_when_a_condition_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(org: str, ns: str) -> bool:
        raise RuntimeError("directory unread")

    monkeypatch.setattr("server.auth.authz.is_org_readable_code_namespace", boom)
    assert await content_store.member_eligible(ORG, "widgets-main") is False


class _Person:
    def __init__(
        self,
        subject: str,
        role: str = "viewer",
        also: tuple[str, ...] = (),
        status: str = "active",
    ) -> None:
        self.subject, self.role, self.also, self.status = subject, role, also, status


# The org's own principals: an account's login handle and a service account.
_OURS = {"alice@acme.test", "sa:acme-bot"}


@pytest.mark.parametrize(
    ("people", "outside"),
    [
        ([], False),
        ([_Person("alice@acme.test")], False),
        ([_Person("Alice@Acme.test")], False),
        ([_Person("sa:acme-bot")], False),
        ([_Person("alice.contact@acme.test", also=("alice@acme.test",))], False),
        ([_Person("user:bob")], True),
        ([_Person("alice@acme.test", also=("user:alice",))], True),
        ([_Person("group:eng")], True),
        ([_Person("agent:helper")], True),
        ([_Person("everyone")], True),
        ([_Person("*")], True),
        # A principal of another org: no account or service account of this org.
        ([_Person("bob@other.test")], True),
        ([_Person("alice@acme.test"), _Person("bob@other.test")], True),
        ([_Person("sa:other-bot")], True),
        # Not a live grant: no admission.
        ([_Person("user:bob", role="")], False),
        ([_Person("bob@other.test", status="pending")], False),
    ],
)
async def test_a_grant_to_a_reader_outside_the_org_rule_takes_the_member_out(
    monkeypatch: pytest.MonkeyPatch, people: list[_Person], outside: bool
) -> None:
    from server.identity.store import grants as grants_repo

    async def page(org: str, ns: str, *, after: Any, limit: int) -> list[_Person]:
        return people

    async def ours(org: str, subjects: list[str]) -> set[str]:
        assert org == ORG
        return {s.lower() for s in subjects} & _OURS

    async def no_registration(org: str, ns: str) -> None:
        return None

    monkeypatch.setattr(grants_repo, "people_page", page)
    monkeypatch.setattr(grants_repo, "org_principals", ours)
    monkeypatch.setattr(grants_repo, "registered_creator", no_registration)
    assert await org_rule_readers.outside_grant(ORG, "widgets-main") is outside


async def test_a_grant_that_cannot_be_placed_in_the_org_takes_the_member_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.store import grants as grants_repo

    async def org_readable(org: str, ns: str) -> bool:
        return True

    async def unrestricted(org: str, ns: str) -> bool:
        return False

    async def page(org: str, ns: str, *, after: Any, limit: int) -> list[_Person]:
        return [_Person("alice@acme.test")]

    async def unread(org: str, subjects: list[str]) -> set[str]:
        raise RuntimeError("directory unread")

    monkeypatch.setattr("server.auth.authz.is_org_readable_code_namespace", org_readable)
    monkeypatch.setattr("server.identity.app.namespace_classification.is_restricted", unrestricted)
    monkeypatch.setattr(grants_repo, "people_page", page)
    monkeypatch.setattr(grants_repo, "org_principals", unread)
    assert await content_store.member_eligible(ORG, "widgets-main") is False


class _CH:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[Any] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        return self.rows


async def test_a_hit_takes_the_members_lines_and_a_gone_member_row_drops_it() -> None:
    src = ChunkSource(org=ORG, namespace="widgets-dev", store=STORE)
    hits = [
        {"chunk_id": "c1", "path": "a.py", "start_line": 1, "end_line": 5, "kind": "function"},
        {"chunk_id": "c2", "path": "a.py", "start_line": 7, "end_line": 9, "kind": "function"},
    ]
    ch = _CH(
        [
            {
                "chunk_id": "c1",
                "start_line": 11,
                "end_line": 15,
                "kind": "function",
                "indexed_commit": "f" * 40,
            }
        ]
    )
    out = await content_store.with_member_lines(ch, src, hits)
    assert out == [
        {"chunk_id": "c1", "path": "a.py", "start_line": 11, "end_line": 15, "kind": "function"}
    ]
    sql, params = ch.calls[0]
    assert "loom.code_chunk_members FINAL" in sql
    assert params["content_member"] == "widgets-dev" and params["ids"] == ["c1", "c2"]


async def test_hits_of_a_namespace_with_its_own_content_are_returned_unread() -> None:
    ch = _CH([])
    hits = [{"chunk_id": "c1", "start_line": 1}]
    assert await content_store.with_member_lines(ch, ChunkSource(ORG, "w"), hits) == hits
    assert ch.calls == []


_MEMBER_ROW = {"start_line": 11, "end_line": 15, "kind": "function", "indexed_commit": "f" * 40}


def _hit(chunk_id: str, **more: Any) -> dict[str, Any]:
    return {
        "chunk_id": chunk_id,
        "path": "a.py",
        "start_line": 1,
        "end_line": 5,
        "kind": "function",
        **more,
    }


async def test_nothing_is_prefetched_for_a_namespace_with_its_own_content() -> None:
    src = ChunkSource(org=ORG, namespace="widgets-main")
    ch = _CH([])
    assert content_store.prefetch_member_lines(ch, src) is None
    assert ch.calls == []


async def test_a_prefetch_answers_the_lines_without_a_second_read() -> None:
    src = ChunkSource(org=ORG, namespace="widgets-dev", store=STORE)
    ch = _CH(
        [{"chunk_id": "c1", **_MEMBER_ROW}, {"chunk_id": "c2", **_MEMBER_ROW, "kind": "other"}]
    )
    pre = content_store.prefetch_member_lines(ch, src)
    out = await content_store.with_member_lines(ch, src, [_hit("c1"), _hit("c2")], prefetch=pre)
    assert [(r["start_line"], r["kind"]) for r in out] == [(11, "function"), (11, "other")]
    assert len(ch.calls) == 1, "one read of the member's rows, started before the hits"
    sql, params = ch.calls[0]
    assert "chunk_id IN" not in sql and "LIMIT 20001" in sql
    assert params == {"org": ORG, "content_member": "widgets-dev"}


async def test_the_legs_of_a_request_share_one_prefetch_and_a_later_one_reads_again() -> None:
    src = ChunkSource(org=ORG, namespace="widgets-dev", store=STORE)
    ch = _CH([{"chunk_id": "c1", **_MEMBER_ROW}])
    first = content_store.prefetch_member_lines(ch, src)
    assert content_store.prefetch_member_lines(ch, src) is first
    other = content_store.prefetch_member_lines(
        ch, ChunkSource(org=ORG, namespace="widgets-main", store=STORE)
    )
    assert other is not first
    assert first is not None
    await first
    later = content_store.prefetch_member_lines(ch, src)
    assert later is not None and later is not first
    await later
    assert len(ch.calls) == 3


async def test_a_chunk_the_prefetch_lacks_is_read_by_its_id() -> None:
    """A member row written after the prefetch began is neither dropped nor served with
    the store's lines."""
    src = ChunkSource(org=ORG, namespace="widgets-dev", store=STORE)
    ch = _CH([{"chunk_id": "c1", **_MEMBER_ROW}])
    pre = content_store.prefetch_member_lines(ch, src)
    assert pre is not None
    await pre
    ch.rows = [{"chunk_id": "c2", **_MEMBER_ROW, "start_line": 40}]
    out = await content_store.with_member_lines(ch, src, [_hit("c1"), _hit("c2")], prefetch=pre)
    assert [r["start_line"] for r in out] == [11, 40]
    assert ch.calls[-1][1]["ids"] == ["c2"], "only the chunk the prefetch lacked"


async def test_a_hit_whose_member_row_is_gone_is_dropped_with_a_prefetch_too() -> None:
    src = ChunkSource(org=ORG, namespace="widgets-dev", store=STORE)
    ch = _CH([{"chunk_id": "c1", **_MEMBER_ROW}])
    pre = content_store.prefetch_member_lines(ch, src)
    assert pre is not None
    await pre
    ch.rows = []
    out = await content_store.with_member_lines(ch, src, [_hit("c1"), _hit("c3")], prefetch=pre)
    assert [r["chunk_id"] for r in out] == ["c1"]


async def test_a_prefetch_that_failed_falls_back_to_the_point_read() -> None:
    src = ChunkSource(org=ORG, namespace="widgets-dev", store=STORE)

    class _Away(_CH):
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            self.calls.append((sql, params))
            if "chunk_id IN" not in sql:
                raise RuntimeError("away")
            return [{"chunk_id": "c1", **_MEMBER_ROW}]

    ch = _Away([])
    pre = content_store.prefetch_member_lines(ch, src)
    out = await content_store.with_member_lines(ch, src, [_hit("c1")], prefetch=pre)
    assert [r["start_line"] for r in out] == [11]


async def test_a_member_of_more_rows_than_one_prefetch_reads_is_read_by_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(content_store, "_PREFETCH_ROWS", 2)
    src = ChunkSource(org=ORG, namespace="widgets-dev", store=STORE)

    class _Big(_CH):
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            self.calls.append((sql, params))
            if "chunk_id IN" in sql:
                return [{"chunk_id": "c1", **_MEMBER_ROW}]
            return [{"chunk_id": f"x{i}", **_MEMBER_ROW} for i in range(3)]

    ch = _Big([])
    pre = content_store.prefetch_member_lines(ch, src)
    out = await content_store.with_member_lines(ch, src, [_hit("c1")], prefetch=pre)
    assert [r["start_line"] for r in out] == [11]
    assert "LIMIT 3" in ch.calls[0][0]
    assert ch.calls[-1][1]["ids"] == ["c1"]
