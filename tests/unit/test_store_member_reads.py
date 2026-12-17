"""A namespace marked `store_member` answers every chunk read with INDEXING while this
process cannot name its code store, and never with an empty result; once the multi-branch
registry names the store, the member reads through it (`server/code/app/store_members.py`).
The flag is `loom.code_repos.store_member` (migration 225). Ops that read no chunk answer as
for any namespace."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.api.models_grep import CodeGrepInput
from server.code.api.models_search import CodeSearchInput
from server.code.api.models_symbol import CodeSymbolInput
from server.code.app import backport, citations, search_fanout, store_members
from server.code.app.grep import handle_code_grep
from server.code.app.index.repo_registry import row_to_config
from server.code.app.search.handler import handle_code_search
from server.code.app.symbol.symbol import handle_code_symbol
from server.code.domain.index import repos, stores
from server.core.errors import IndexingError
from server.core.paths import MIGRATIONS_DIR
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates

MEMBER = "code-widgets-26"
OWN = "code-widgets"


def _row(namespace: str, **extra: Any) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": namespace,
        "repo": "acme/widgets",
        "git_branch": "main",
        "row_kind": "page",
        "active": True,
        **extra,
    }


@pytest.fixture(autouse=True)
def _nothing_is_seeding(monkeypatch: pytest.MonkeyPatch) -> None:
    """The seed state is the store's: no namespace here is being built from a base."""
    from server.code.app import common

    async def none(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return []

    monkeypatch.setattr(common, "seeding_each", none)


@pytest.fixture(autouse=True)
def _registry() -> Iterator[None]:
    set_current_auth(None)
    members = [row_to_config(_row(MEMBER, store_member=1)), row_to_config(_row(OWN))]
    repos.set_registry_repos(members, frozenset())
    stores.set_store_rows([])  # the multi-branch registry is read and names no store
    yield
    stores.reset_for_tests()
    repos.reset_for_tests()
    set_current_auth(None)


@pytest.fixture
def _readable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every namespace is readable, so what refuses a member is the flag alone."""

    async def _yes(*args: Any, **kwargs: Any) -> bool:
        return True

    monkeypatch.setattr("server.auth.authz.row_in_scope", _yes)
    monkeypatch.setattr(settings, "code_intel_enabled", True)


def _admin() -> AuthInfo:
    return AuthInfo(
        subject="root",
        org="*",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )


def test_the_registry_row_carries_the_flag_and_a_row_without_it_does_not() -> None:
    assert row_to_config(_row(MEMBER, store_member=1)).store_member is True
    assert row_to_config(_row(OWN, store_member=0)).store_member is False
    assert row_to_config(_row(OWN)).store_member is False


def test_the_column_is_one_additive_default_zero_migration_and_in_the_baseline() -> None:
    [path] = MIGRATIONS_DIR.glob("*_code_repo_store_member.sql")
    code = [ln for ln in path.read_text().splitlines() if not ln.startswith("--")]
    sql = " ".join(" ".join(code).split()).rstrip(";")
    assert sql == (
        "ALTER TABLE loom.code_repos ADD COLUMN IF NOT EXISTS `store_member` UInt8 DEFAULT 0"
    )
    schema = (Path(MIGRATIONS_DIR).parent / "schema.sql").read_text()
    assert "`store_member` UInt8 DEFAULT 0" in schema


def test_every_code_op_is_classified_as_a_chunk_read_or_not() -> None:
    """A new `code.*` op fails here until it is put in one of the two sets."""
    code_ops = {name for name in OPERATIONS_BY_NAME if name.startswith("code.")}
    chunk, other = store_members.CHUNK_READ_OPS, store_members.NO_CHUNK_READ_OPS
    assert not chunk & other, sorted(chunk & other)
    assert sorted(code_ops - chunk - other) == [], "classify these ops in store_members"
    assert sorted((chunk | other) - code_ops) == [], "no longer ops"
    for name in OPERATIONS_BY_NAME:
        assert store_members.reads_chunks(name) == (name in chunk), name


@pytest.mark.parametrize(
    "op_name", ["code.search", "code.grep", "code.symbol", "code.outline", "code.ask"]
)
def test_a_chunk_read_of_a_member_answers_indexing(op_name: str) -> None:
    with pytest.raises(IndexingError) as refused:
        store_members.refuse_store_member_read(op_name, "o", MEMBER)
    assert refused.value.code == "INDEXING" and refused.value.status_code == 503
    assert refused.value.to_detail()["retry_after_s"] == 60


def test_a_member_whose_store_this_process_names_reads_through_it() -> None:
    from server.code.domain.index import stores

    store = "crs-" + "a" * 24
    stores.set_store_rows(
        [
            {"org": "o", "namespace": store, "row_kind": "repository", "active": True},
            {
                "org": "o",
                "namespace": MEMBER,
                "row_kind": "member",
                "repository": store,
                "store": store,
                "active": True,
            },
        ]
    )
    try:
        store_members.refuse_store_member_read("code.search", "o", MEMBER)
        # a `namespaces` list, or a branch Loom adds, reads through it too
        store_members.refuse_store_member_reads("code.search", "o", [OWN, MEMBER])
        # moved to content of its own before the flag was cleared: still INDEXING
        stores.set_store_rows(
            [
                {"org": "o", "namespace": store, "row_kind": "repository", "active": True},
                {
                    "org": "o",
                    "namespace": MEMBER,
                    "row_kind": "member",
                    "repository": store,
                    "store": "",
                    "active": True,
                },
            ]
        )
        with pytest.raises(IndexingError):
            store_members.refuse_store_member_read("code.search", "o", MEMBER)
        with pytest.raises(IndexingError):
            store_members.refuse_store_member_reads("code.search", "o", [OWN, MEMBER])
    finally:
        stores.set_store_rows([])


@pytest.mark.parametrize(
    ("op_name", "org", "namespace"),
    [
        ("code.search", "o", OWN),  # a namespace with its own content
        ("code.search", "other", MEMBER),  # the same name in another org
        ("code.search", "o", "not-in-the-registry"),
        ("code.search", "o", ""),
        ("code.repos", "o", MEMBER),  # the registry's own listing
        ("code.index_status", "o", MEMBER),
        ("code.repo.remove", "o", MEMBER),
        ("code.callers", "o", MEMBER),  # the graph is the member's own
        ("code.impact", "o", MEMBER),
        ("code.trace", "o", MEMBER),
        ("code.pr_check", "o", MEMBER),  # the PR ledger
        ("code.history", "o", MEMBER),
        ("code.blame_range", "o", MEMBER),  # git history
        ("code.read", "o", MEMBER),  # files from git
        ("memory.get", "o", MEMBER),  # not a code op
    ],
)
def test_nothing_else_is_refused(op_name: str, org: str, namespace: str) -> None:
    store_members.refuse_store_member_read(op_name, org, namespace)


@pytest.mark.parametrize("auth", [None, _admin()])
async def test_the_gate_answers_a_member_s_chunk_read_with_indexing(
    auth: AuthInfo | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _admitted(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr("server.code.app.member_writes.authorize_op", _admitted)
    monkeypatch.setattr(
        "server.auth.personal_namespace.ensure_personal_namespace_cached", _admitted
    )
    monkeypatch.setattr("server.auth.tenancy.ensure_held", _admitted)
    search = OPERATIONS_BY_NAME["code.search"]
    target = gates.authz_target(search, org="o", namespace=MEMBER, auth=auth)
    with pytest.raises(IndexingError):
        await gates.authorize(search, auth, target, transport="http")
    own = gates.authz_target(search, org="o", namespace=OWN, auth=auth)
    await gates.authorize(search, auth, own, transport="http")
    for name in ("code.index_status", "code.callers", "code.pr_check"):
        op = OPERATIONS_BY_NAME[name]
        await gates.authorize(
            op,
            auth,
            gates.authz_target(op, org="o", namespace=MEMBER, auth=auth),
            transport="http",
        )


async def test_a_caller_the_gate_refuses_learns_nothing_of_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _admitted(*args: Any, **kwargs: Any) -> None:
        return None

    async def _refused(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("no grant")

    monkeypatch.setattr("server.code.app.member_writes.authorize_op", _refused)
    monkeypatch.setattr(
        "server.auth.personal_namespace.ensure_personal_namespace_cached", _admitted
    )
    monkeypatch.setattr("server.auth.tenancy.ensure_held", _admitted)
    search = OPERATIONS_BY_NAME["code.search"]
    auth = _admin()
    target = gates.authz_target(search, org="o", namespace=MEMBER, auth=auth)
    with pytest.raises(PermissionError, match="no grant"):
        await gates.authorize(search, auth, target, transport="http")


# ---- a member named in a `namespaces` list, past the gate ---------------------------


@pytest.mark.usefixtures("_readable")
@pytest.mark.parametrize("listed", [[OWN, MEMBER], [MEMBER]])
async def test_code_search_refuses_a_member_in_its_namespaces_list(listed: list[str]) -> None:
    """The gate checked `namespace` (here a namespace with its own content); the list names
    the member. A one-entry list is rewritten to that entry after the gate, and a longer
    one runs the single search per entry without it: both answer INDEXING."""
    inp = CodeSearchInput(org="o", namespace=OWN, namespaces=listed, query="widget factory")
    with pytest.raises(IndexingError):
        await handle_code_search(inp)


async def test_a_memo_hit_answers_indexing_where_the_member_s_store_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The memo replays a stored answer about chunk content. A member whose store this
    process cannot read has no answer to replay, so the memo probe asks the source first
    and the call answers INDEXING as `code.grep` does — not a stored `no_match`."""
    from server.code.app import search_memo as memo
    from server.code.domain.index import stores as store_rows

    store = "crs-" + "a" * 24
    store_rows.set_store_rows(
        [
            {"org": "o", "namespace": store, "row_kind": "repository", "active": True},
            {
                "org": "o",
                "namespace": MEMBER,
                "row_kind": "member",
                "repository": store,
                "store": store,
                "active": True,
            },
        ]
    )
    replayed: list[str] = []

    async def _hit(org: str, ns: str, key: str) -> Any:
        replayed.append(ns)
        return {"route": "hybrid", "results": []}

    monkeypatch.setattr(settings, "code_search_memo_enabled", True)
    monkeypatch.setattr(memo, "get", _hit)
    try:
        with pytest.raises(IndexingError):
            await handle_code_search(
                CodeSearchInput(org="o", namespace=MEMBER, query="widget factory")
            )
    finally:
        store_rows.set_store_rows([])
    assert replayed == [], "a stored answer was replayed for a member it cannot describe"


@pytest.mark.usefixtures("_readable")
async def test_code_grep_presence_refuses_a_member_in_its_namespaces_list() -> None:
    inp = CodeGrepInput(
        org="o", namespace=OWN, namespaces=[OWN, MEMBER], pattern="widget", mode="presence"
    )
    with pytest.raises(IndexingError):
        await handle_code_grep(inp)


@pytest.mark.usefixtures("_readable")
async def test_code_symbol_presence_refuses_a_member_in_its_namespaces_list() -> None:
    inp = CodeSymbolInput(
        org="o", namespace=OWN, namespaces=[OWN, MEMBER], name="Widget", presence=True
    )
    with pytest.raises(IndexingError):
        await handle_code_symbol(inp)


@pytest.mark.usefixtures("_readable")
async def test_a_list_without_a_member_is_authorized_as_before() -> None:
    await search_fanout.authorize("o", [OWN, "code-gadgets"], op="code.search")
    await search_fanout.authorize("o", [OWN, MEMBER], op="code.callers")


# ---- a member Loom adds on its own --------------------------------------------------


@pytest.mark.usefixtures("_readable")
async def test_a_member_loom_adds_to_a_chunk_read_answers_indexing() -> None:
    with pytest.raises(IndexingError):
        await search_fanout.readable_subset("o", [OWN, MEMBER], op="code.verify_citations")
    # a read of something else, a graph or a ledger, keeps the member
    readable, skipped = await search_fanout.readable_subset("o", [OWN, MEMBER])
    assert readable == [OWN, MEMBER] and skipped == []


@pytest.mark.usefixtures("_readable")
async def test_verify_citations_refuses_a_member_as_its_base_namespace() -> None:
    with pytest.raises(IndexingError):
        await citations._readable_namespaces("o", OWN, MEMBER)


@pytest.mark.usefixtures("_readable")
async def test_backport_gap_refuses_a_member_release_branch_the_caller_names() -> None:
    with pytest.raises(IndexingError):
        await backport._implicit_branches_readable(
            "o", [(OWN, "main"), (MEMBER, "26.1")], explicit=True
        )


@pytest.mark.usefixtures("_readable")
async def test_backport_gap_skips_and_discloses_a_member_release_branch_loom_adds() -> None:
    kept, skipped = await backport._implicit_branches_readable(
        "o", [(OWN, "main"), (MEMBER, "26.1")], explicit=False
    )
    assert kept == [(OWN, "main")]
    assert skipped == [{"namespace": MEMBER, "reason": "indexing"}]


def test_index_state_warns_that_a_member_counts_no_chunks_here() -> None:
    """`code.index_status` and `code.repos` count a member's chunks as 0 on this build;
    a readiness warning says why, so the count does not read as an empty index."""
    from server.code.app import index_status

    [warning] = index_status._store_member_warning("o", MEMBER)
    assert "INDEXING" in warning and "code store" in warning
    assert index_status._store_member_warning("o", OWN) == []


@pytest.mark.usefixtures("_readable")
async def test_a_member_among_dependencies_is_one_unknown_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fan-out refuses a run that lists a member; the other dependencies still answer."""
    from types import SimpleNamespace

    from server.code.app import presence
    from server.code.app.symbol import symbol

    entry = SimpleNamespace(depends_on=(OWN, MEMBER, "code-gadgets"))
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: entry)

    async def _run(inp: Any, namespaces: list[str], *a: Any, **k: Any) -> list[dict[str, Any]]:
        if MEMBER in namespaces:
            raise IndexingError("the fan-out refuses the whole list")
        return [presence._row(ns, "present", ms=1) for ns in namespaces]

    monkeypatch.setattr(presence, "run", _run)
    rows, summary = await symbol._dependency_presence(
        CodeSymbolInput(org="o", namespace="code-app", name="f"), "o", "code-app"
    )
    assert [r["namespace"] for r in rows] == [OWN, MEMBER, "code-gadgets"]
    assert summary["present"] == [OWN, "code-gadgets"] and summary["unknown"] == [MEMBER]
    assert rows[1]["reason"] == "error:INDEXING"


@pytest.mark.usefixtures("_readable")
async def test_a_dependency_in_its_first_index_is_one_unknown_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dependency whose first index is not published is not read partial; the others
    still answer."""
    from types import SimpleNamespace

    from server.code.app import common, presence
    from server.code.app.symbol import symbol

    entry = SimpleNamespace(depends_on=(OWN, "code-gadgets"))
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: entry)

    async def _building(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return [p for p in pairs if p[1] == "code-gadgets"]

    monkeypatch.setattr(common, "seeding_each", _building)

    async def _run(inp: Any, namespaces: list[str], *a: Any, **k: Any) -> list[dict[str, Any]]:
        assert "code-gadgets" not in namespaces
        return [presence._row(ns, "present", ms=1) for ns in namespaces]

    monkeypatch.setattr(presence, "run", _run)
    rows, summary = await symbol._dependency_presence(
        CodeSymbolInput(org="o", namespace="code-app", name="f"), "o", "code-app"
    )
    assert [r["namespace"] for r in rows] == [OWN, "code-gadgets"]
    assert summary["unknown"] == ["code-gadgets"]
    assert rows[1]["reason"] == "error:BACKEND_UNAVAILABLE"


# ---- the chunk source itself: an op that passes no `op` to a fan-out still refuses ---------


async def test_a_flagged_member_with_an_unknown_store_has_no_chunk_source() -> None:
    """Whatever the caller checked: a plain source over a member's namespace would read the
    rows it does not hold and answer no match."""
    from server.code.store.index import content_store

    with pytest.raises(IndexingError):
        await content_store.chunk_source("o", MEMBER)
    source = await content_store.chunk_source("o", OWN)  # not flagged: reads its own rows
    assert not source.shared


async def test_a_pinned_flagged_member_reads_its_own_rows() -> None:
    from server.code.store.index import content_store

    store = "crs-" + "e" * 24
    stores.set_store_rows(
        [
            {"org": "o", "namespace": store, "row_kind": "repository", "active": True},
            {
                "org": "o",
                "namespace": MEMBER,
                "row_kind": "member",
                "repository": store,
                "store": "",
                "pinned": 1,
                "active": True,
            },
        ]
    )
    assert not (await content_store.chunk_source("o", MEMBER)).shared
