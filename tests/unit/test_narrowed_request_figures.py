"""A request whose read scope is narrowed to a user or a session holds its store figures
back, decided once as the transports resolve that scope (`gates.read_scope`), before any
statement of the handler, from the scope alone; so does one under an audience that
narrows the read, and the MCP primer's render of a narrowed token's profile, which no op
gate admits. `loom.memory` sorts by agent before user and session, so
the granules that hold the caller's rows hold other users' rows beside them, and a read
that keeps to the scope by a user or a session condition reads those too: no condition
prunes inside a granule. The rows and bytes it reads, in the ledger row and in the
compute `cost.summary` counts, would grow with rows the caller may not read.

A defect these fail on: a narrowed request whose ledger row differs between a world with
another user's row of the namespace and one without, or carries a store figure, whatever
it reads (a list by recency or by score, its counts and its poll, a key read, a search
leg, a decision read), its first statement failing or not, pinned to a user or not; a
scope that does not resolve that keeps its figures; a handshake, `loom` prompt or
`loom_activate` call of a narrowed token whose profile render reads with the figures
counted; and a request that reads the whole namespace that holds them back in an org with
no labelled row.
"""

from __future__ import annotations

import contextlib
import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import server.core.ch as ch_mod
from server.auth import reach
from server.auth.jwt import AuthInfo
from server.core import label_scope, per_item_scope, pg, request_work
from server.core.errors import IdentityIncompleteError
from server.core.label_scope import LabelScope
from server.core.ttl_cache import clear_all
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryGetInput, MemoryListInput
from server.memory.api.models_profile import ProfileRenderOutput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import decision_targets, query, retrieval
from server.memory.domain.search_types import SearchQuery
from server.observability.event_args import request_work_columns
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates, mcp_primer
from server.transport.http import server_timing_header
from server.transport.mcp_config import served_legacy_versions
from tests.unit._mcp_request import handle_request
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "team"
DECISION = "decision:" + "a" * 16
# The newest version a poll has, which the namespace still holds in both worlds.
POLLED = 7
# An unpinned token's read under a group audience binds the rows of no one user.
AUDIENCE = "a group audience"
NARROWED = ("own user", "own session", AUDIENCE)
GROUP = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


class World:
    """A ClickHouse client over `rows`, one namespace name per row: each statement reads
    every row of the namespaces it binds, as a read reads the granules that hold them,
    whatever its user or session condition keeps, and answers no row, but `version` to a
    read of the newest version. Each statement's summary is folded into the request as the
    client folds it; with `fails`, the statement then fails."""

    def __init__(self, rows: list[str], *, fails: bool = False) -> None:
        self.rows, self.fails, self.version = rows, fails, 0

    def _read(self, sql: str, params: dict[str, Any] | None) -> dict[str, Any] | None:
        names = {t for v in (params or {}).values() for t in _bound(v)}
        n = sum(1 for ns in self.rows if ns in names)
        request_work.note_ch_summary(
            {"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1_000_000 * (n + 1)}
        )
        if self.fails:
            raise RuntimeError("the statement failed after it read")
        return {"v": self.version} if self.version and "max(version)" in sql else None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        answer = self._read(sql, params)
        return [answer] if answer else []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        return self._read(sql, params)


def _bound(value: Any) -> Iterator[str]:
    """Every text a statement parameter binds, inside lists and tuples too."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list | tuple | set | frozenset):
        for v in value:
            yield from _bound(v)


# The caller's rows, and another user's row of the namespace beside them.
SERVED = [NS, NS]
OTHER_USERS = [NS]


@pytest.fixture(autouse=True)
def org_with_no_labelled_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the ClickHouse memory authority, in an org that holds no labelled row: every
    reader's label scope of NS is the plain filter, which holds nothing back. A decision's
    namespace grants the caller the viewer role."""
    monkeypatch.setattr(pg, "enabled", lambda: False)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(LabelScope(targets=(NS,)), targets=targets)

    async def labels_possible(org: str) -> bool:
        return False

    async def viewer(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    monkeypatch.setattr(decision_targets, "row_in_scope", viewer)


def _token(narrowed: str | None) -> AuthInfo:
    """A viewer's token of NS: pinned to `u1`, read to one session of `u1`, or of the whole
    namespace (None, and under an audience)."""
    if narrowed in (None, AUDIENCE):
        return principal("viewer", org=ORG, namespaces=(NS,))
    claims = {"read_scope": "own_session"} if narrowed == "own session" else {}
    return principal("viewer", org=ORG, namespaces=(NS,), read_user_id="u1", **claims)


def _identity(narrowed: str | None) -> dict[str, str]:
    """The body's session, which a token read to one session needs."""
    return {"session_id": "s1"} if narrowed == "own session" else {}


async def _poll(ch: World, input: MemoryListInput) -> Any:
    """A poll answered "nothing moved" from the change watermark's own reads."""
    ch.version = POLLED
    out = await query.handle_memory_list_op(input)
    assert out.unchanged
    return out


async def _key_read(ch: World, input: MemoryGetInput) -> Any:
    identity = memory_repo.Identity(
        org=ORG, namespace=NS, agent="a", user_id=input.user_id, session_id=input.session_id
    )
    return await memory_repo.get_by_key(identity, input.memory_key, scope=request_scope(), ch=ch)


async def _vector_leg(ch: World, input: MemorySearchInput) -> Any:
    scope = request_scope()
    leg = SearchQuery(
        org=ORG,
        namespace=NS,
        agent="a",
        scope="private",
        embedding_model="m",
        query_vec=[0.1] * 4,
        top_k=5,
        query_text=input.query,
        user_id=scope.user_id,
        session_id=scope.session_id,
    )
    return await retrieval.vector_search(leg, ch=ch)


# Each read a request can make: the op it is admitted as, its body (given the identity the
# token needs) and the read, given the client and the body as admitted.
Read = tuple[str, Callable[..., Any], Callable[[World, Any], Awaitable[Any]]]
READS: dict[str, Read] = {
    "memory.list": (
        "memory.list",
        lambda **ids: MemoryListInput(org=ORG, namespace=NS, agent="*", **ids),
        lambda ch, input: query.handle_memory_list_op(input),
    ),
    "memory.list, count_only": (
        "memory.list",
        lambda **ids: MemoryListInput(org=ORG, namespace=NS, agent="*", count_only=True, **ids),
        lambda ch, input: query.handle_memory_list_op(input),
    ),
    "memory.list, by score": (
        "memory.list",
        lambda **ids: MemoryListInput(org=ORG, namespace=NS, agent="*", sort_by="score", **ids),
        lambda ch, input: query.handle_memory_list_op(input),
    ),
    "memory.list, a poll nothing moved for": (
        "memory.list",
        lambda **ids: MemoryListInput(
            org=ORG, namespace=NS, agent="*", known_version=str(POLLED), **ids
        ),
        _poll,
    ),
    "a key read": (
        "memory.get",
        lambda **ids: MemoryGetInput(org=ORG, namespace=NS, agent="a", memory_key="k", **ids),
        _key_read,
    ),
    "a search's vector leg": (
        "memory.search",
        lambda **ids: MemorySearchInput(org=ORG, namespace=NS, agent="a", query="q", **ids),
        _vector_leg,
    ),
    # The view of a decision a search hit names (its mark), read whoever wrote its records.
    "a decision read": (
        "memory.search",
        lambda **ids: MemorySearchInput(org=ORG, namespace=NS, agent="a", query="q", **ids),
        lambda ch, input: decision_targets.reader_view(ORG, [(NS, DECISION)]),
    ),
}


@contextlib.contextmanager
def _admitted(
    name: str, narrowed: str | None, world: World, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[request_work.RequestWork, Any]]:
    """A request for `name`'s read under `_token(narrowed)`, admitted through the read-scope
    gate as the transports admit one, its bag bound, every client reading `world`: the bag
    and the body as admitted."""
    op_name, body, _read = READS[name]
    clear_all()
    monkeypatch.setattr(ch_mod, "_ch", world)
    auth = _token(narrowed)
    audience = reach.bound(GROUP) if narrowed == AUDIENCE else contextlib.nullcontext()
    with request_work.http_owner({}), acting_as(auth), audience:
        work = request_work.begin()
        yield work, gates.read_scope(OPERATIONS_BY_NAME[op_name], auth, body(**_identity(narrowed)))


async def _figures(
    name: str, narrowed: str | None, rows: list[str], monkeypatch: pytest.MonkeyPatch
) -> tuple[str, dict[str, str]]:
    """The `Server-Timing` the request's bag gives one that reads the whole namespace, and
    its ledger row's work columns, after `name`'s read over `rows`."""
    world = World(rows)
    with _admitted(name, narrowed, world, monkeypatch) as (work, admitted):
        await READS[name][2](world, admitted)
        header = server_timing_header(1, narrowed=False)
    return header, request_work_columns(work)


@pytest.mark.parametrize("name", sorted(READS))
@pytest.mark.parametrize("narrowed", NARROWED)
async def test_a_narrowed_request_reports_no_figure_of_other_users_rows(
    name: str, narrowed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same read, in a world where another user holds a row of the namespace and in
    one where they do not: the request's ledger row is the same in both, with no store
    figure, and says it held them back."""
    (alone_header, alone), (header, columns) = [
        await _figures(name, narrowed, rows, monkeypatch)
        for rows in (SERVED, [*SERVED, *OTHER_USERS])
    ]
    assert alone == columns, "the ledger row's figures"
    assert alone_header == header and "ch;dur=" not in header, header
    assert "out_ch_statements" not in columns and columns["store_parts_withheld"] == "true"


@pytest.mark.parametrize("name", sorted(READS))
async def test_a_narrowed_request_holds_its_figures_though_its_first_statement_fails(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scope decides the hold before any statement of the handler: a request whose
    first statement read other users' rows and then failed leaves its figures held back,
    whether the read raises or answers without the part that failed."""
    world = World([*SERVED, *OTHER_USERS], fails=True)
    with _admitted(name, "own user", world, monkeypatch) as (work, admitted):
        with contextlib.suppress(Exception):
            await READS[name][2](world, admitted)
    assert work.ch_read_rows > 0 and work.store_parts_withheld


@pytest.mark.parametrize("name", sorted(READS))
async def test_a_request_of_the_whole_namespace_keeps_its_figures(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token that reads the whole namespace, in an org that holds no labelled row, keeps
    the figures of the same read."""
    header, columns = await _figures(name, None, SERVED, monkeypatch)
    assert "ch;dur=" in header, header
    assert int(columns["out_ch_statements"]) > 0 and "store_parts_withheld" not in columns


async def test_a_scope_that_does_not_resolve_holds_the_figures_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token read to one session whose body names none resolves no scope: the gate holds
    the request's figures back before it refuses it, as it does for a narrowed one."""
    world = World(SERVED)
    clear_all()
    monkeypatch.setattr(ch_mod, "_ch", world)
    auth = _token("own session")
    with request_work.http_owner({}), acting_as(auth):
        work = request_work.begin()
        with pytest.raises(IdentityIncompleteError):
            gates.read_scope(
                OPERATIONS_BY_NAME["memory.list"],
                auth,
                MemoryListInput(org=ORG, namespace=NS, agent="*"),
            )
    assert work.store_parts_withheld


# The MCP requests that render the caller's profile into the primer, with no op gate, and
# file a ledger row for it: the handshake's instructions too.
PRIMERS: dict[str, dict[str, Any]] = {
    "initialize": {
        "method": "initialize",
        "params": {
            "protocolVersion": served_legacy_versions()[0],
            "clientInfo": {"name": "client"},
        },
    },
    "the loom prompt": {"method": "prompts/get", "params": {"name": "loom"}},
    "loom_activate": {
        "method": "tools/call",
        "params": {"name": "loom_activate", "arguments": {}},
    },
}
SECTION = '<section label="persona">answer in English</section>'


@pytest.fixture
def primer_steps(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, bool]]]:
    """The caller's defaults in NS, a standard namespace and no mentor warm-up: the
    primer's profile render and its row, each with whether the request's store figures
    were held back as it ran."""
    import server.identity.app.namespace_classification as classification
    from server.insights.app import mentor

    steps: list[tuple[str, bool]] = []

    async def defaults(*_: Any, **__: Any) -> dict[str, Any]:
        return {"org": ORG, "namespace": NS, "agent": "a"}

    async def standard(org: str, namespace: str) -> bool:
        return False

    async def render(_input: Any) -> ProfileRenderOutput:
        steps.append(("render", request_work.store_parts_withheld()))
        return ProfileRenderOutput(
            rendered=SECTION, section_count=1, total_chars=len(SECTION), labels=["persona"]
        )

    def row(**_: Any) -> None:
        steps.append(("row", request_work.store_parts_withheld()))

    monkeypatch.setattr(mcp_primer, "_caller_defaults", defaults)
    monkeypatch.setattr(mcp_primer, "_emit_mcp_event", row)
    monkeypatch.setattr(classification, "is_restricted", standard)
    monkeypatch.setattr(mentor, "warm_profile", lambda *_a, **_k: None)
    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", render)
    RecordingCH(strict=False).install(monkeypatch)
    per_item_scope.clear()
    yield steps
    per_item_scope.clear()


@pytest.mark.parametrize("primer", PRIMERS)
@pytest.mark.parametrize("narrowed", ["own user", "own session", None])
async def test_the_primers_profile_render_holds_a_narrowed_tokens_figures(
    primer: str, narrowed: str | None, primer_steps: list[tuple[str, bool]]
) -> None:
    """The handshake, the `loom` prompt and `loom_activate` render the caller's profile
    under the token's own scope: a token pinned to a user, or read to one session, holds
    the request's figures back before the render and in the row the primer files; one that
    reads the whole namespace keeps them."""
    auth = _token(narrowed)
    with acting_as(auth):
        answer = await handle_request({"jsonrpc": "2.0", "id": 1, **PRIMERS[primer]}, auth=auth)
    assert answer is not None and SECTION in str(answer)
    held = narrowed is not None
    assert primer_steps == [("render", held), ("row", held)]


def _insert(*rows: tuple[str, str, int]) -> str:
    """Rows of NS of `(user, key, version)`, by one agent, in one part, so in one granule."""
    values = [
        f"('{ORG}', '{NS}', 'a', '{user}', '-', '{key}', "
        f"toUUID('00000000-0000-0000-0000-00000000000{version}'), 'v', {version}, 'active', "
        "'2025-01-01 00:00:00', '2025-01-01 00:00:00')"
        for user, key, version in rows
    ]
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, value, version, status, created_at, updated_at) VALUES {', '.join(values)}"
    )


class _Statements:
    """A client that keeps each statement and its parameters and answers no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self.calls.append((sql, dict(params or {})))
        return None


OWN_USER = ReadFilters(scope="own_user", user_id="u1", session_id=None)
EVERY_WRITER = memory_repo.Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")


async def _version(ch: Any) -> int:
    label = await label_scope.scope(ORG, [NS])
    return await memory_repo.namespace_version(ORG, NS, scope=OWN_USER, label=label, ch=ch)


# A narrowed read's first statement, sent through the client given.
STATEMENTS: dict[str, Callable[[Any], Awaitable[Any]]] = {
    "list_by_namespace": lambda ch: memory_repo.list_by_namespace(
        EVERY_WRITER, scope=OWN_USER, ch=ch
    ),
    "count_by_namespace": lambda ch: memory_repo.count_by_namespace(
        EVERY_WRITER, scope=OWN_USER, ch=ch
    ),
    "namespace_version": _version,
}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("name", sorted(STATEMENTS))
async def test_another_users_row_grows_the_rows_a_narrowed_read_reads(name: str) -> None:
    """Why a narrowed request holds its figures back: a read's statement, run on
    clickhouse-local over the production table, answers alike with and without another
    user's row in the granule of the caller's row, and reads more rows with it there. The
    user condition prunes no row inside a granule."""
    recorded = _Statements()
    await STATEMENTS[name](recorded)
    (sql, params), *_ = recorded.calls
    mine, theirs = ("u1", "mine", 1), ("u2", "theirs", 2)
    worlds = {"alone": [_insert(mine)], "beside another user's row": [_insert(mine, theirs)]}
    read = {}
    for case, rows in worlds.items():
        with tempfile.TemporaryDirectory() as path:
            setup = [ddl("memory"), *rows]
            read[case] = rows_read(sql, params, path=Path(path), setup=setup)
    (alone, n_alone), (beside, n_beside) = read["alone"], read["beside another user's row"]
    assert alone == beside != []
    assert n_beside > n_alone, read
