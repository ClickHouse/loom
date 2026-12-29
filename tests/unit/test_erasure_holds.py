"""An erasure beside legal holds, against fakes: the request gate, the filter every
document statement carries in each mode, how a document step runs beside held documents
(`beside_holds`), the record of the documents it skipped (`record_waits`), unread holds
failing a step so the saga runs it again, the document index of a held namespace rebuilt
rather than dropped with its state, the people scrubs keeping a held document's names, a
release leaving the rows that are not its documents', and the hold fields of an erasure:
counted per group, attributed to the hold that keeps them, for the admins of their
namespaces."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from server.code.domain.index.repo_documents import rid_of
from server.core.errors import HoldsUnreadableError, OverloadedError
from server.erasure.app import hold_waits, saga, saga_steps
from server.erasure.domain.held_scope import DocFilter, HeldScope
from server.erasure.domain.scopes import PERSON_COLUMNS
from server.erasure.store import hold_waits as wait_store
from server.erasure.store import mutations, steps_held
from server.erasure.store.predicates import PRINCIPAL_KINDS
from server.knowledge.domain.legal_holds import HoldsUnreadable

ERASURE = "00000000-0000-0000-0000-0000000000e1"


class _CH:
    """Counts answer `n`; every statement is recorded."""

    def __init__(self, n: int = 3) -> None:
        self.n = n
        self.counts: list[tuple[str, dict[str, Any]]] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, int]:
        self.counts.append((sql, params or {}))
        return {"n": self.n}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.executed.append((sql, params or {}))

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "system.mutations" in sql:
            return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]
        return []


def _delete_chunks(ch: _CH) -> int:
    return asyncio.run(
        mutations.count_then_mutate(
            "loom.chunks",
            count_where="org = {org:String} AND namespace = {ns:String}",
            mutation="DELETE",
            mutation_where="org = {org:String} AND namespace = {ns:String}",
            params={"org": "o", "ns": "legal"},
            final=False,
            ch=ch,  # type: ignore[arg-type]
        )
    )


EXCLUDE = DocFilter(mode="exclude", doc_keys=((11, 12),), namespaces=("legal",))
INCLUDE = DocFilter(mode="include", doc_keys=((13,),), docs=(("legal", "doc://free"),))
OUTSIDE = DocFilter(mode="outside", namespaces=("legal",))
# A held document of a user's scope, and the filter that leaves it out of a Postgres
# statement by its address.
HELD_SCOPE = HeldScope(
    namespaces=("legal",),
    docs=(("legal", "doc://held", "plans"),),
    doc_keys=(11,),
    version_ids=(21,),
)
HELD = ("legal", "doc://held")
HELD_BY_ADDRESS = DocFilter(mode="exclude", docs=(HELD,), namespaces=("legal",), by_address=True)
CUT = datetime(2026, 1, 2, 0, 0, 1)


@pytest.mark.parametrize(
    ("f", "fragment", "bound"),
    [
        (None, "", {}),
        (
            EXCLUDE,
            " AND cityHash64(namespace, source_uri) NOT IN {f_d0:Array(UInt64)}",
            {"f_d0": [11, 12]},
        ),
        (
            INCLUDE,
            " AND (cityHash64(namespace, source_uri) IN {f_d0:Array(UInt64)})",
            {"f_d0": [13]},
        ),
        (OUTSIDE, " AND namespace NOT IN {f_ns:Array(String)}", {"f_ns": ["legal"]}),
    ],
)
def test_a_document_statement_carries_the_filter_in_its_count_and_its_delete(
    f: DocFilter | None, fragment: str, bound: dict[str, Any]
) -> None:
    ch = _CH()
    with mutations.doc_filter_scope(f):
        _delete_chunks(ch)
    ((count_sql, count_params),) = ch.counts
    ((delete_sql, delete_params),) = ch.executed
    assert fragment in count_sql if fragment else "f_" not in count_sql
    assert fragment in delete_sql
    for k, v in bound.items():
        assert count_params[k] == v and delete_params[k] == v


def test_the_filter_changes_the_mutation_tag() -> None:
    """A resumed step finds its own filtered mutation, never another filter's."""
    plain, held = _CH(), _CH()
    _delete_chunks(plain)
    with mutations.doc_filter_scope(EXCLUDE):
        _delete_chunks(held)
    assert plain.executed[0][0] != held.executed[0][0]


@pytest.mark.parametrize("table", ["loom.document_rules", "loom.decision_sources", "loom.memory"])
def test_include_touches_only_document_rows(table: str) -> None:
    with mutations.doc_filter_scope(INCLUDE):
        assert mutations.doc_filter_sql(table) == (" AND 0", {})
    for f in (EXCLUDE, OUTSIDE):
        with mutations.doc_filter_scope(f):
            assert mutations.doc_filter_sql(table) == ("", {})


def test_a_pending_table_is_left_whole_under_include_only() -> None:
    with mutations.doc_filter_scope(INCLUDE):
        assert mutations.doc_filter_sql("loom.knowledge_uploads") == (" AND 0", {})
    with mutations.doc_filter_scope(EXCLUDE):
        assert mutations.doc_filter_sql("loom.knowledge_uploads") == ("", {})


# ---- beside_holds ----


@pytest.fixture
def scope(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """What `held_scope` answers, and the pages of a held namespace's erasable documents."""
    state: dict[str, Any] = {"held": HeldScope(namespaces=()), "pages": [], "fits": True}

    async def scope_holders(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str]]:
        if isinstance(state["held"], Exception):
            raise state["held"]
        return list(state["held"].namespaces), {}

    async def held_scope(*_a: Any, **_k: Any) -> HeldScope:
        if isinstance(state["held"], Exception):
            raise state["held"]
        return state["held"]

    def exclusion(held: HeldScope) -> DocFilter | None:
        return held.exclusion(lambda v: [v]) if state["fits"] else None

    async def pages(*_a: Any, **_k: Any) -> Any:
        for p in state["pages"]:
            yield p

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    monkeypatch.setattr(steps_held, "scope_holders", scope_holders)
    monkeypatch.setattr(steps_held, "held_scope", held_scope)
    monkeypatch.setattr(steps_held, "exclusion", exclusion)
    monkeypatch.setattr(steps_held, "erasable_pages", pages)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    yield state


def _run_beside(scope_type: str = "namespace") -> list[DocFilter | None]:
    seen: list[DocFilter | None] = []

    async def step() -> int:
        seen.append(mutations.current_doc_filter())
        return 1

    asyncio.run(saga_steps.beside_holds("o", scope_type, "legal", step, user_id="u"))
    return seen


def test_with_nothing_held_a_step_runs_as_it_always_did(scope: dict[str, Any]) -> None:
    assert _run_beside() == [None]


def test_held_keys_that_fit_run_the_step_once_under_exclude(scope: dict[str, Any]) -> None:
    scope["held"] = HeldScope(namespaces=("legal",), doc_keys=(11,))
    (f,) = _run_beside("user_id")
    assert f is not None and f.mode == "exclude" and f.doc_keys == ((11,),)


def test_held_keys_that_do_not_fit_run_outside_then_a_page_at_a_time(
    scope: dict[str, Any],
) -> None:
    scope["held"] = HeldScope(namespaces=("legal",), doc_keys=(11,))
    scope["fits"] = False
    scope["pages"] = [INCLUDE, DocFilter(mode="include", doc_keys=((14,),))]
    seen = _run_beside()
    assert [f.mode for f in seen if f is not None] == ["outside", "include", "include"]
    assert seen[0] == DocFilter(mode="outside", namespaces=("legal",))


def test_unread_holds_fail_the_step_so_the_saga_runs_it_again(scope: dict[str, Any]) -> None:
    scope["held"] = HoldsUnreadable("ValueError")
    with pytest.raises(HoldsUnreadable):
        _run_beside()

    async def step() -> int:
        return await saga_steps.beside_holds("o", "namespace", "legal", _one)

    row = type("Row", (), {"id": uuid.UUID(ERASURE), "org": "o"})()
    with pytest.raises(saga_steps.ErasureStepError) as e:
        asyncio.run(
            saga._do_step(
                step_name="chunks.supersede",
                step_fn=step,
                completed=set(),
                row=row,  # type: ignore[arg-type]
            )
        )
    assert isinstance(e.value.cause, HoldsUnreadableError)
    assert e.value.step == "chunks.supersede"
    assert isinstance(e.value.cause, saga._TRANSIENT_FAILURES)
    assert saga._gives_back_attempt(e.value)


async def _one() -> int:
    return 1


def test_document_steps_name_both_discussion_turn_steps() -> None:
    assert {"discussion_turns.delete", "discussion_turns.delete_by_user"} <= (
        saga_steps.DOCUMENT_STEPS
    )


def test_a_step_runs_beside_the_held_scope_and_spellings_its_caller_read(
    scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `beside_holds`, handed the held scope and the spellings its caller
    read, reads the held namespaces, the scope or the directory itself, runs the step
    under another filter than that scope's, or hands the pages another scope, other
    spellings or another client. A scope handed without its spellings, and spellings
    handed without a scope, are refused for either scope type before a hold is read or
    the step runs."""
    seen: list[DocFilter | None] = []
    paged: list[tuple[Any, ...]] = []
    client = object()

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the caller read the held scope and the spellings")

    async def pages(
        _org: str, _type: str, _scope: Any, held: HeldScope, *, ch: Any = None, **k: Any
    ) -> Any:
        paged.append((held, list(k["spellings"]), ch))
        for p in scope["pages"]:
            yield p

    async def step() -> int:
        seen.append(mutations.current_doc_filter())
        return 1

    def run(held: HeldScope | None, scope_type: str = "user_id", **kw: Any) -> int:
        seen.clear()
        beside = saga_steps.beside_holds(
            "o", scope_type, "u", step, user_id="u", held=held, ch=client, **kw
        )
        return asyncio.run(beside)

    for name in ("scope_holders", "held_scope"):
        monkeypatch.setattr(steps_held, name, unread)
    monkeypatch.setattr(steps_held, "erasable_pages", pages)
    monkeypatch.setattr(saga_steps, "folded_spellings", unread)
    assert run(HELD_SCOPE, spellings=["u", "U@x"]) == 1
    assert seen == [HELD_SCOPE.exclusion(lambda v: [v])]
    assert run(HeldScope(namespaces=()), spellings=["u"]) == 1
    assert seen == [None]
    scope["fits"] = False
    scope["pages"] = [INCLUDE, DocFilter(mode="include", doc_keys=((14,),))]
    assert run(HELD_SCOPE, spellings=["u", "U@x"]) == 3
    assert seen == [OUTSIDE, *scope["pages"]]
    assert paged == [(HELD_SCOPE, ["u", "U@x"], client)]
    for scope_type in ("user_id", "namespace"):
        with pytest.raises(TypeError):
            run(HELD_SCOPE, scope_type)
        with pytest.raises(TypeError):
            run(None, scope_type, spellings=["u"])
        assert seen == []


# ---- the document index of a held namespace ----


def test_a_held_namespace_keeps_its_index_state_and_rebuilds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, Any]] = []

    async def held_namespaces(_org: str, _t: str, names: Any, **_k: Any) -> list[str]:
        return [n for n in names if n == "legal"]

    async def rebuild(_org: str, names: Any, **_k: Any) -> int:
        calls.append(("rebuild", sorted(names)))
        return 2

    async def drop(_spec: Any, _org: str, names: Any, _sleep: Any) -> int:
        calls.append(("drop", names))
        return 3

    monkeypatch.setattr(steps_held, "held_namespaces", held_namespaces)
    monkeypatch.setattr(saga_steps, "rebuild_document_index", rebuild)
    monkeypatch.setattr(saga_steps, "_drop_index_by_ns", drop)
    n = asyncio.run(saga_steps._step_drop_chunk_vectors_by_ns("o", ["legal", "free"]))
    assert n == 5 and calls == [("rebuild", ["legal"]), ("drop", ["free"])]
    calls.clear()
    assert asyncio.run(saga_steps._step_drop_chunk_vectors_by_ns("o", "free")) == 3
    assert calls == [("drop", "free")]
    calls.clear()
    # A release page (`include`) rebuilds whatever it names, held or not.
    with mutations.doc_filter_scope(INCLUDE):
        asyncio.run(saga_steps._step_drop_chunk_vectors_by_ns("o", "free"))
    assert calls == [("rebuild", ["free"])]


# ---- the record of what an erasure skipped ----


class _WaitStore:
    def __init__(self, stored: dict[str, dict[str, Any]]) -> None:
        self.stored = stored
        self.written: list[dict[str, Any]] = []

    async def stored_rows(self, *_a: Any, **_k: Any) -> dict[str, dict[str, Any]]:
        return self.stored

    async def write(self, rows: list[dict[str, Any]], **_k: Any) -> None:
        self.written.extend(rows)


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> _WaitStore:
    store = _WaitStore({})
    monkeypatch.setattr(wait_store, "stored_rows", store.stored_rows)
    monkeypatch.setattr(wait_store, "write", store.write)
    return store


def _record(**kw: Any) -> None:
    held = kw.pop("held", {"doc://a": (1,), "doc://b": (2, 1)})
    asyncio.run(
        hold_waits.record_waits(
            "o",
            "legal",
            ERASURE,
            "namespace",
            held,
            reference="",
            source_names={"doc://a": "planning"},
            turns={"doc://b": 4},
            **kw,
        )
    )


def test_a_fresh_address_waits_with_its_source_turns_and_holds(waits: _WaitStore) -> None:
    _record()
    by_uri = {r["source_uri"]: r for r in waits.written}
    assert by_uri["doc://a"]["state"] == "waiting"
    assert by_uri["doc://a"]["source_name"] == "planning"
    assert by_uri["doc://b"]["hold_ids"] == [1, 2] and by_uri["doc://b"]["turns"] == 4
    assert by_uri["doc://a"]["finished_at"] is None


def test_a_waiting_row_is_rewritten_above_its_version_keeping_its_creation(
    waits: _WaitStore,
) -> None:
    created = hold_waits._now().replace(year=2026, month=1, day=2)
    far = 2**62
    waits.stored = {
        "doc://a": {"state": "waiting", "version": far, "created_at": created},
    }
    _record(held={"doc://a": (3,)})
    (row,) = waits.written
    assert row["version"] == far + 1 and row["created_at"] == created
    assert row["hold_ids"] == [3]


def test_a_done_row_stays_done_unless_reopened(waits: _WaitStore) -> None:
    far = 2**62
    waits.stored = {"doc://a": {"state": "done", "version": far, "created_at": None}}
    _record()
    assert [r["source_uri"] for r in waits.written] == ["doc://b"]
    waits.written.clear()
    _record(held={"doc://a": (5,)}, reopen_done=True)
    (row,) = waits.written
    assert (row["state"], row["finished_at"], row["hold_ids"]) == ("waiting", None, [5])
    assert row["version"] == far + 1


def test_a_rewritten_row_keeps_its_decision_keys_and_gains_new_ones(waits: _WaitStore) -> None:
    """A speaker row's keys name decisions whose heads an unconfirmed purge deleted: a
    rewrite that dropped them would leave them to no later purge."""
    waits.stored = {
        "doc://a": {"state": "waiting", "version": 1, "created_at": None, "decision_keys": ["k1"]}
    }
    _record(held={"doc://a": (3,), "doc://b": (3,)}, decision_keys={"doc://a": ["k2", "k1"]})
    by_uri = {r["source_uri"]: r for r in waits.written}
    assert by_uri["doc://a"]["decision_keys"] == ["k1", "k2"]
    assert by_uri["doc://b"]["decision_keys"] == []


@pytest.mark.parametrize(("state", "keys"), [("waiting", ("k1",)), ("done", ())])
def test_a_waiting_rows_decision_keys_are_read_and_a_done_rows_are_not(
    waits: _WaitStore, state: str, keys: tuple[str, ...]
) -> None:
    """A done row's release confirmed its keys: purging them again buys nothing."""
    waits.stored = {"doc://a": {"state": state, "decision_keys": ["k1"]}}
    read = hold_waits.waiting_decision_keys("o", "legal", ERASURE, "doc://a")
    assert asyncio.run(read) == keys
    waits.stored = {}
    assert asyncio.run(hold_waits.waiting_decision_keys("o", "legal", ERASURE, "doc://a")) == ()


def test_noting_decision_keys_writes_a_version_above_the_row_and_updates_it(
    waits: _WaitStore,
) -> None:
    row = {"erasure_id": ERASURE, "source_uri": "doc://a", "version": 2**62, "decision_keys": []}
    asyncio.run(hold_waits.note_decision_keys(row, ["k1"]))
    (written,) = waits.written
    assert written["decision_keys"] == ["k1"] and written["version"] == 2**62 + 1
    # The runner's caller writes `done` from the row it holds: above the noted version.
    assert row["version"] == written["version"] and row["decision_keys"] == ["k1"]
    assert hold_waits._done_row(row, hold_waits._now())["version"] > written["version"]
    asyncio.run(hold_waits.note_decision_keys(row, ["k1"]))
    assert len(waits.written) == 1


# ---- the request gate ----


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"held": True, "fleet": True, "fleet_reads": 0}

    async def has_held(*_a: Any, **_k: Any) -> bool:
        if isinstance(state["held"], Exception):
            raise state["held"]
        return bool(state["held"])

    async def fleet_at(_ch: Any, migration: int) -> bool:
        state["fleet_reads"] += 1
        return bool(state["fleet"])

    async def spellings(_org: str, user: str) -> list[str]:
        return [user]

    monkeypatch.setattr(steps_held, "scope_has_held_documents", has_held)
    monkeypatch.setattr(hold_waits.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    return state


def test_a_held_scope_waits_for_the_fleet(gate: dict[str, Any]) -> None:
    gate["fleet"] = False
    with pytest.raises(OverloadedError) as e:
        asyncio.run(hold_waits.require_holds_rollout("o", "namespace", "legal"))
    assert e.value.extra["retry_after_s"] == 30
    gate["fleet"] = True
    asyncio.run(hold_waits.require_holds_rollout("o", "user_id", "u"))


def test_a_scope_with_nothing_held_is_not_gated(gate: dict[str, Any]) -> None:
    gate["held"], gate["fleet"] = False, False
    asyncio.run(hold_waits.require_holds_rollout("o", "namespace", "free"))
    asyncio.run(hold_waits.require_holds_rollout("o", "session", "s"))
    assert gate["fleet_reads"] == 0


def test_unread_holds_refuse_the_request(gate: dict[str, Any]) -> None:
    gate["held"] = HoldsUnreadable("ValueError")
    with pytest.raises(HoldsUnreadableError):
        asyncio.run(hold_waits.require_holds_rollout("o", "namespace", "legal"))


def test_a_user_id_past_the_spellings_read_refuses_the_request_with_nothing_recorded(
    gate: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`erasure.request` of a user id that more pairs of handle and address name than the
    spellings read takes answers 409 `too_many_spellings` with what to do next, before the
    saga begins: no ledger row, journal entry or audit row is written."""
    from server.auth.aliases import TooManySpellings
    from server.auth.context import set_current_auth
    from server.core.errors import PreconditionFailedError
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import handlers

    async def past_the_read(_org: str, _user: str) -> list[str]:
        raise TooManySpellings

    begun: list[Any] = []

    async def begin(*a: Any, **_k: Any) -> Any:
        begun.append(a)
        raise AssertionError("the saga began")

    monkeypatch.setattr(saga_steps, "folded_spellings", past_the_read)
    monkeypatch.setattr(handlers, "begin_erasure", begin)
    set_current_auth(None)
    request = ErasureRequestInput(org="o", scope_type="user_id", scope_value="u", requester="a")
    with pytest.raises(PreconditionFailedError) as e:
        asyncio.run(handlers.handle_erasure_request(request))
    assert e.value.extra["reason"] == "too_many_spellings"
    assert "`loom claim-release`" in e.value.message and "nothing is recorded" in e.value.message
    assert begun == []


# ---- the people of documents, under each filter ----


def test_the_people_scrub_carries_the_filter_so_a_held_document_keeps_the_name() -> None:
    """A held document another writer wrote that names the user as its publisher,
    protector or hidden-passage reviewer is left as it is (`exclude`), and a release
    blanks the name on its documents alone (`include`)."""
    from server.erasure.store import steps_living_documents as living

    for f, fragment in (
        (EXCLUDE, " AND cityHash64(namespace, source_uri) NOT IN {f_d0:Array(UInt64)}"),
        (INCLUDE, " AND (cityHash64(namespace, source_uri) IN {f_d0:Array(UInt64)})"),
    ):
        ch = _CH()
        with mutations.doc_filter_scope(f):
            asyncio.run(living.scrub_document_people("o", ["ana"], ch=ch))  # type: ignore[arg-type]
        ((count_sql, _),) = ch.counts
        ((update_sql, params),) = ch.executed
        assert fragment in count_sql and fragment in update_sql
        assert "UPDATE published_by" in update_sql and params["f_d0"] == list(f.doc_keys[0])


class _PgConn:
    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> None:
        self.statements.append((sql, args))

    async def fetchval(self, sql: str, *args: Any) -> int | None:
        self.statements.append((sql, args))
        return None if "max(d.fenced_until)" in sql else 0

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.statements.append((sql, args))
        if "FROM loom.knowledge_heads WHERE" in sql and "FOR UPDATE" in sql:
            # A head naming the user with no name set before the bound: locked, unwritten.
            return [{"namespace": "docs", "source_uri": "doc://named", "n": 0}]
        return []


def test_the_postgres_people_scrub_keeps_a_held_documents_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re
    from contextlib import asynccontextmanager

    from server.erasure.store import steps_pg

    conn = _PgConn()

    @asynccontextmanager
    async def dedicated(**_k: Any) -> Any:
        yield conn

    @asynccontextmanager
    async def transaction() -> Any:
        yield

    async def wait_out(_leases: Any) -> None:
        return None

    conn.transaction = transaction  # type: ignore[attr-defined]
    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    monkeypatch.setattr(steps_pg.pg, "dedicated", dedicated)
    monkeypatch.setattr(steps_pg.pg, "wait_out", wait_out)
    held = DocFilter(
        mode="exclude", docs=(("legal", "doc://held"),), namespaces=("legal",), by_address=True
    )
    with mutations.doc_filter_scope(held):
        done = asyncio.run(steps_pg.scrub_pg_document_people("o", ["ana"], before=None))
    # The values a spelling widens by and the org's fences, read whatever the holds, then
    # one page: the heads, then the owed rows.
    wide, fences, heads_page, owed_page = conn.statements
    assert "octet_length(v) > length(v)" in wide[0] and wide[1] == ("o",)
    assert "max(d.fenced_until)" in fences[0] and fences[1] == ("o",)
    # The heads' statement answers the addresses of the heads it locks, for the step to wait
    # out their writes.
    assert "ORDER BY org, namespace, source_uri LIMIT $6 FOR UPDATE" in heads_page[0]
    assert done == (0, [("docs", "doc://named")])
    for sql, args in (heads_page, owed_page):
        assert "AND NOT (namespace, source_uri) IN (SELECT * FROM unnest(" in sql
        # Every placeholder has its argument, the held addresses before the page's size.
        assert max(int(n) for n in re.findall(r"\$(\d+)", sql)) == len(args)
        assert args[-3:-1] == (["legal"], ["doc://held"])


def test_the_postgres_people_count_leaves_out_a_held_documents_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the count of the heads and owed rows naming a user reads a held
    document's rows, reads one table alone, or counts a name whatever its time: it is one
    statement over both tables, each bound by the name's time and the held addresses."""
    import re
    from contextlib import asynccontextmanager

    from server.erasure.store import steps_pg

    conn = _PgConn()

    @asynccontextmanager
    async def dedicated(**_k: Any) -> Any:
        yield conn

    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    monkeypatch.setattr(steps_pg.pg, "dedicated", dedicated)
    with mutations.doc_filter_scope(HELD_BY_ADDRESS):
        assert asyncio.run(steps_pg.count_pg_document_people("o", ["ana"], before=CUT)) == 0
    ((wide, _), (sql, args)) = conn.statements
    assert "octet_length(v) > length(v)" in wide
    assert args == ("o", ["ana"], CUT, ["legal"], ["doc://held"])
    assert max(int(n) for n in re.findall(r"\$(\d+)", sql)) == len(args)
    held = " AND NOT (namespace, source_uri) IN (SELECT * FROM unnest($4::text[], $5::text[]))"
    assert sql.count(held) == 2
    for table in ("loom.knowledge_heads", "loom.knowledge_deliveries"):
        assert sql.count(f"(SELECT count(*) FROM {table} WHERE org = $1 AND (") == 1
    for key, set_at in PERSON_COLUMNS.items():
        named = f"row->>'{key}', '{PRINCIPAL_KINDS}', '') COLLATE \"C\") = ANY($2::text[])"
        assert sql.count(f"{named} AND (row->>'{set_at}')::timestamp < $3)") == 2
    # Nothing is read without the Postgres authority.
    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: False)
    assert asyncio.run(steps_pg.count_pg_document_people("o", ["ana"], before=CUT)) == 0
    assert len(conn.statements) == 2


# ---- the Postgres side of the name rewrite, for a restore's replay and the re-verify ----


def _held_by_address(spellings: list[str], **kw: Any) -> Any:
    """The filter by address of user `u`'s held documents, as a run of ERASURE reads it."""
    return saga_steps.held_by_address(
        "o", "user_id", "u", erasure_id=ERASURE, spellings=spellings, **kw
    )


ANOTHER_ERASURE = "00000000-0000-0000-0000-0000000000e2"
# The wait rows of ERASURE once it completed beside HELD_SCOPE: it waits on the held one.
WAITED = {ERASURE: [HELD]}


def _wait_reads(monkeypatch: pytest.MonkeyPatch, waiting: Any = WAITED) -> list[tuple[Any, ...]]:
    """The reads of the wait rows `held_by_address` makes: (org, erasure, the addresses
    asked, client). Each answers the asked addresses `waiting` holds for its erasure
    (erasure -> addresses), or raises `waiting` when it is an error."""
    reads: list[tuple[Any, ...]] = []

    async def waiting_addresses(
        org: str, erasure_id: str, addresses: Any, *, ch: Any = None
    ) -> set[tuple[str, str]]:
        reads.append((org, erasure_id, list(addresses), ch))
        if isinstance(waiting, Exception):
            raise waiting
        return set(waiting.get(erasure_id, ())) & set(addresses)

    monkeypatch.setattr(wait_store, "waiting_addresses", waiting_addresses)
    return reads


def _pg_people(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Each rewrite and count of the Postgres heads and owed rows `saga_steps` makes:
    which, the org, the spellings, the bound and the legal-hold filter it ran under. A
    page of a held namespace read, or a rewrite sent to ClickHouse, fails the case."""
    from server.erasure.store import steps_living_documents as living
    from server.erasure.store import steps_pg

    calls: list[tuple[Any, ...]] = []

    async def scrub(org: str, spellings: Any, *, before: Any = None) -> Any:
        calls.append(("scrub", org, list(spellings), before, mutations.current_doc_filter()))
        return steps_pg.ScrubbedHeads(3, [("docs", "doc://named")])

    async def count(org: str, spellings: Any, *, before: Any) -> int:
        calls.append(("count", org, list(spellings), before, mutations.current_doc_filter()))
        return 2

    async def no_pages(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a Postgres statement needs no page of a held namespace")
        yield  # pragma: no cover

    async def no_versions(*_a: Any, **_k: Any) -> int:
        raise AssertionError("the Postgres side of the name rewrite sends ClickHouse none")

    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    monkeypatch.setattr(steps_pg, "scrub_pg_document_people", scrub)
    monkeypatch.setattr(steps_pg, "count_pg_document_people", count)
    monkeypatch.setattr(steps_held, "erasable_pages", no_pages)
    monkeypatch.setattr(living, "scrub_document_people", no_versions)
    return calls


@pytest.mark.legal_holds
@pytest.mark.parametrize("fits", [True, False])
def test_the_postgres_people_scrub_leaves_out_the_held_addresses_however_many(
    scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fits: bool
) -> None:
    """Fails when the Postgres side of a user's name rewrite rewrites a held document's
    rows, runs without its caller's bound, sends ClickHouse a rewrite, or, where the held
    documents do not fit one ClickHouse filter, runs outside the held namespaces and over
    their pages: after a completed erasure no page names the user, so the other heads of
    a held namespace would keep the name."""
    calls = _pg_people(monkeypatch)
    _wait_reads(monkeypatch)
    scope["held"] = HELD_SCOPE
    scope["fits"] = fits
    held = asyncio.run(_held_by_address(["u"]))
    assert held == HELD_BY_ADDRESS
    scrub = saga_steps.scrub_pg_document_people_beside_holds("o", ["u"], held, before=CUT)
    assert asyncio.run(scrub) == 3
    assert calls == [("scrub", "o", ["u"], CUT, HELD_BY_ADDRESS)]


@pytest.mark.legal_holds
def test_the_postgres_people_count_reads_under_the_held_addresses(
    scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _pg_people(monkeypatch)
    _wait_reads(monkeypatch)
    scope["held"] = HELD_SCOPE
    scope["fits"] = False
    held = asyncio.run(_held_by_address(["u", "U@x"]))
    count = saga_steps.count_pg_document_people_beside_holds("o", ["u", "U@x"], held, before=CUT)
    assert asyncio.run(count) == 2
    assert calls == [("count", "o", ["u", "U@x"], CUT, HELD_BY_ADDRESS)]


def test_the_postgres_people_scrub_with_nothing_held_runs_under_no_filter(
    scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _pg_people(monkeypatch)
    wait_reads = _wait_reads(monkeypatch)
    held = asyncio.run(_held_by_address(["u", "v"]))
    assert held is None and wait_reads == []  # no held namespace: no wait row is read
    scrub = saga_steps.scrub_pg_document_people_beside_holds("o", ["u", "v"], held, before=CUT)
    assert asyncio.run(scrub) == 3
    assert calls == [("scrub", "o", ["u", "v"], CUT, None)]


@pytest.mark.legal_holds
def test_unread_holds_fail_the_read_of_the_held_addresses(
    scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when holds that cannot be read answer a filter, which would let the rewrite
    or the count run: a held document's rows would lose the name, or be counted as left."""
    from server.erasure.store import steps_pg

    calls = _pg_people(monkeypatch)
    scope["held"] = HoldsUnreadable("ValueError")
    with pytest.raises(HoldsUnreadable):
        asyncio.run(_held_by_address(["u"]))
    assert calls == []
    # Without the Postgres authority no such row exists, and no hold is read for one.
    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: False)
    assert asyncio.run(_held_by_address(["u"])) is None


@pytest.mark.legal_holds
def test_the_held_addresses_are_read_through_the_callers_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hold read of the filter by address goes through another client than
    its caller's, or reads the held scope under other spellings or holders than the ones
    its caller and its first read gave. The wait rows are read last, under the erasure's
    id, at every held address."""
    from server.erasure.store import steps_pg

    reads: list[tuple[Any, ...]] = []
    holders = (["legal"], {"legal-mirror": "legal"})

    async def scope_holders(org: str, scope_type: str, scope: Any, *, ch: Any = None) -> Any:
        reads.append(("holders", org, scope_type, scope, ch))
        return holders

    async def held_scope(org: str, scope_type: str, scope: Any, *, ch: Any = None, **k: Any) -> Any:
        reads.append(("scope", org, scope_type, scope, ch, k))
        return HELD_SCOPE

    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    monkeypatch.setattr(steps_held, "scope_holders", scope_holders)
    monkeypatch.setattr(steps_held, "held_scope", held_scope)
    wait_reads = _wait_reads(monkeypatch)
    client = object()
    held = _held_by_address(["u", "U@x"], ch=client)
    assert asyncio.run(held) == HELD_BY_ADDRESS
    read_under = {"user_id": "u", "spellings": ["u", "U@x"], "holders": holders}
    assert reads == [
        ("holders", "o", "user_id", "u", client),
        ("scope", "o", "user_id", "u", client, read_under),
    ]
    assert wait_reads == [("o", ERASURE, [HELD], client)]


# A held scope of two documents.
SECOND = ("legal", "doc://second")
TWO_HELD = HeldScope(
    namespaces=("legal",),
    docs=((*HELD, "plans"), (*SECOND, "plans")),
    doc_keys=(11, 12),
)


@pytest.mark.legal_holds
@pytest.mark.parametrize(
    ("waiting", "kept"),
    [
        ({}, ()),
        ({ERASURE: [SECOND]}, (SECOND,)),
        ({ANOTHER_ERASURE: [HELD, SECOND]}, ()),
        ({ERASURE: [HELD, SECOND], ANOTHER_ERASURE: [HELD]}, (HELD, SECOND)),
    ],
    ids=["no-row", "a-row-of-the-erasure", "rows-of-another-erasure", "rows-at-both"],
)
def test_a_held_address_is_left_out_by_address_only_where_the_erasure_waits_on_it(
    scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, waiting: Any, kept: Any
) -> None:
    """The filter by address leaves out the held addresses of the scope that a `waiting`
    row of the erasure names, and no other, whichever store lists the held document
    there. The wait rows are read under the erasure's id, at every held address of the
    scope, through the caller's client."""
    from server.erasure.store import steps_pg

    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    reads = _wait_reads(monkeypatch, waiting)
    scope["held"] = TWO_HELD
    client = object()
    held = asyncio.run(_held_by_address(["u"], ch=client))
    assert held == DocFilter(mode="exclude", docs=kept, namespaces=("legal",), by_address=True)
    assert reads == [("o", ERASURE, [HELD, SECOND], client)]


def _name_reads(monkeypatch: pytest.MonkeyPatch, named: Any = ()) -> list[tuple[Any, ...]]:
    """The reads `held_by_address` makes of the held documents ClickHouse still names the
    user on: (org, spellings, addresses, bound, client). Each answers the addresses
    `named`, or raises `named` when it is an error."""
    from server.erasure.store import steps_living_documents as living

    reads: list[tuple[Any, ...]] = []

    async def held_documents_naming_before(
        org: str, spellings: Any, addresses: Any, *, before: Any, ch: Any = None
    ) -> set[tuple[str, str]]:
        reads.append((org, list(spellings), list(addresses), before, ch))
        if isinstance(named, Exception):
            raise named
        return set(named)

    monkeypatch.setattr(living, "held_documents_naming_before", held_documents_naming_before)
    return reads


@pytest.mark.legal_holds
@pytest.mark.parametrize(
    ("waiting", "named", "kept"),
    [
        ({}, [HELD], (HELD,)),
        ({ERASURE: [SECOND]}, [HELD], (HELD, SECOND)),
        ({ERASURE: [SECOND]}, [], (SECOND,)),
        ({ANOTHER_ERASURE: [HELD, SECOND]}, [], ()),
    ],
    ids=["named-with-no-row", "one-named-one-waited-on", "a-row-alone", "neither"],
)
def test_a_name_rewrite_also_leaves_out_a_held_address_clickhouse_still_names_the_user_on(
    scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, waiting: Any, named: Any, kept: Any
) -> None:
    """For a name rewrite, which gives its bound, the filter by address leaves out the
    held addresses a `waiting` row of the erasure names and those where a version
    ClickHouse stores still names the user with a name set before the bound, with a row
    of the erasure or without. The named versions are read once, under the caller's
    spellings and bound, at every held address of the scope, whichever store lists the
    held document there, through the caller's client. A caller that gives no bound, as
    a replay's two delete steps do, reads none and keeps the waited addresses alone."""
    from server.erasure.store import steps_pg

    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    _wait_reads(monkeypatch, waiting)
    reads = _name_reads(monkeypatch, named)
    scope["held"] = TWO_HELD
    client = object()
    held = asyncio.run(_held_by_address(["u", "U@x"], names_before=CUT, ch=client))
    assert held == DocFilter(mode="exclude", docs=kept, namespaces=("legal",), by_address=True)
    assert reads == [("o", ["u", "U@x"], [HELD, SECOND], CUT, client)]

    reads.clear()
    waited = tuple(a for a in (HELD, SECOND) if a in waiting.get(ERASURE, ()))
    held = asyncio.run(_held_by_address(["u", "U@x"], ch=client))
    assert held == DocFilter(mode="exclude", docs=waited, namespaces=("legal",), by_address=True)
    assert reads == []


@pytest.mark.legal_holds
def test_unread_named_versions_fail_the_read_of_the_held_addresses(
    scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Versions that cannot be read fail the read of a name rewrite's filter with
    `HoldsUnreadable`, before any statement runs under it: one of them may still name
    the user on a held document."""
    from server.erasure.store import steps_pg

    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    _wait_reads(monkeypatch)
    _name_reads(monkeypatch, TimeoutError("the count's deadline passed"))
    scope["held"] = HELD_SCOPE
    with pytest.raises(HoldsUnreadable) as e:
        asyncio.run(_held_by_address(["u"], names_before=CUT))
    assert str(e.value) == "TimeoutError"


@pytest.mark.legal_holds
def test_unread_wait_rows_fail_the_read_of_the_held_addresses(
    scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wait rows that cannot be read fail the read of the filter with `HoldsUnreadable`,
    before any statement runs under it."""
    from server.erasure.store import steps_pg

    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    _wait_reads(monkeypatch, ConnectionError("no route to the store"))
    scope["held"] = HELD_SCOPE
    with pytest.raises(HoldsUnreadable) as e:
        asyncio.run(_held_by_address(["u"]))
    assert str(e.value) == "ConnectionError"


@pytest.mark.legal_holds
def test_the_filter_by_address_is_built_from_the_held_scope_its_caller_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `held_by_address`, handed the held scope its caller read, reads the
    held namespaces or the scope itself, keeps other addresses than the ones the wait
    rows and, for a name rewrite, the named versions answer at that scope's addresses,
    or reads them through another client than its caller's. Wait rows that cannot be
    read fail it as unreadable holds do; an empty scope, and any scope without the
    Postgres authority, answers no filter and reads nothing. A scope handed without
    the spellings it was read under is refused before a read, for either scope type,
    with the Postgres authority and without."""
    from server.erasure.store import steps_pg

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the caller read the held scope and the spellings")

    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    for name in ("scope_holders", "held_scope"):
        monkeypatch.setattr(steps_held, name, unread)
    wait_reads = _wait_reads(monkeypatch, {ERASURE: [SECOND]})
    name_reads = _name_reads(monkeypatch, [HELD])
    client = object()
    held = asyncio.run(_held_by_address(["u", "U@x"], names_before=CUT, held=TWO_HELD, ch=client))
    assert held == TWO_HELD.by_address({HELD, SECOND})
    assert wait_reads == [("o", ERASURE, [HELD, SECOND], client)]
    assert name_reads == [("o", ["u", "U@x"], [HELD, SECOND], CUT, client)]
    # With no bound the named versions are not read, and the waited address alone is kept.
    held = asyncio.run(_held_by_address(["u"], held=TWO_HELD, ch=client))
    assert held == TWO_HELD.by_address({SECOND}) and len(name_reads) == 1

    wait_reads.clear()
    assert asyncio.run(_held_by_address(["u"], held=HeldScope(namespaces=()))) is None
    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: False)
    assert asyncio.run(_held_by_address(["u"], names_before=CUT, held=TWO_HELD)) is None
    assert wait_reads == [] and len(name_reads) == 1

    monkeypatch.setattr(saga_steps, "folded_spellings", unread)
    for authority in (False, True):
        monkeypatch.setattr(steps_pg.pg, "enabled", lambda authority=authority: authority)
        for scope_type in ("user_id", "namespace"):
            alone = saga_steps.held_by_address(
                "o", scope_type, "u", erasure_id=ERASURE, names_before=CUT, held=TWO_HELD
            )
            with pytest.raises(TypeError):
                asyncio.run(alone)
    assert wait_reads == [] and len(name_reads) == 1

    monkeypatch.setattr(steps_pg.pg, "enabled", lambda: True)
    _wait_reads(monkeypatch, ConnectionError("no route to the store"))
    with pytest.raises(HoldsUnreadable) as e:
        asyncio.run(_held_by_address(["u"], held=TWO_HELD))
    assert str(e.value) == "ConnectionError"


# ---- a release runner leaves the rows that are not its documents' ----


def test_a_user_release_rewrites_no_setter(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.erasure.store import steps_living_documents as living

    called: list[str] = []

    def recorded(name: str) -> Any:
        async def run(*_a: Any, **_k: Any) -> Any:
            called.append(name)
            return set()

        return run

    for name in ("scrub_rules", "scrub_repository_setters", "scrub_link_targets"):
        monkeypatch.setattr(living, name, recorded(name))
    monkeypatch.setattr(living, "scrub_anchor_cursors", recorded("scrub_anchor_cursors"))

    class _Empty(_CH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            return []

    for f, expected in (
        (INCLUDE, ["scrub_link_targets", "scrub_anchor_cursors"]),
        (
            EXCLUDE,
            [
                "scrub_link_targets",
                "scrub_anchor_cursors",
                "scrub_rules",
                "scrub_repository_setters",
            ],
        ),
    ):
        called.clear()
        with mutations.doc_filter_scope(f):
            asyncio.run(living.delete_by_user("o", ["ana"], ch=_Empty(n=0)))  # type: ignore[arg-type]
        assert called == expected, f.mode


_HELD_PAGE = ("legal", "doc://brief.md")  # another writer's page a hold keeps
_FREE_PAGE = ("team", "doc://free.md")  # another writer's page no hold keeps


def _links_ch(tmp_path: Any) -> Any:
    """loom.document_links (and its reverse index) holding one derived_from edge from each
    of `_HELD_PAGE` and `_FREE_PAGE`, both written by `wes`, to `ana`'s document."""
    from tests.unit.clickhouse_local import KeptCH, ddl, view

    ch = KeptCH(
        tmp_path,
        *(ddl(t) for t in ("document_parses", "document_anchors", "code_files")),
        *(ddl(t) for t in ("document_open_marks", "document_marks", "document_mark_events")),
        *(ddl(t) for t in ("code_index_state", "document_rules")),
        *(ddl(t) for t in ("document_links", "document_link_targets")),
        view("document_link_targets_mv"),
    )
    for i, (ns, uri) in enumerate((_HELD_PAGE, _FREE_PAGE), start=1):
        asyncio.run(
            ch.execute(
                "INSERT INTO loom.document_links (org, namespace, source_uri, kind, edge_id,"
                " user_id, declared_by, target_namespace, target_uri, target_key,"
                " target_user_id, state, version) VALUES ('o', {ns:String}, {uri:String},"
                " 'derived_from', {edge:UUID}, 'wes', 'field', 'work', 'doc://notes.md', 42,"
                " 'ana', 'live', 1)",
                {"ns": ns, "uri": uri, "edge": f"00000000-0000-0000-0000-00000000000{i}"},
            )
        )
    return ch


def _edges(ch: Any) -> dict[tuple[str, str], tuple[str, int]]:
    """Each page's served edge target and the number of versions it has."""
    rows = asyncio.run(
        ch.query_all(
            "SELECT namespace, source_uri, argMax(target_uri, version) AS target,"
            " count() AS versions FROM loom.document_links GROUP BY namespace, source_uri"
        )
    )
    return {(r["namespace"], r["source_uri"]): (r["target"], int(r["versions"])) for r in rows}


def _page_key(ch: Any) -> int:
    row = asyncio.run(
        ch.query_one(
            "SELECT cityHash64({ns:String}, {uri:String}) AS k",
            {"ns": _HELD_PAGE[0], "uri": _HELD_PAGE[1]},
        )
    )
    return int(row["k"])


@pytest.mark.parametrize("mode", ["exclude", "outside"])
def test_a_held_page_keeps_its_edge_to_the_users_document_until_its_release(
    tmp_path: Any, mode: str
) -> None:
    """Another writer's held page names the erased user as its edge's target: the user's
    erasure neither scrubs nor deletes that edge, and the release does both."""
    from server.erasure.store import steps_living_documents as living
    from tests.unit.clickhouse_local import CLICKHOUSE

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    ch = _links_ch(tmp_path)
    key = _page_key(ch)
    held = (
        DocFilter(mode="exclude", doc_keys=((key,),), namespaces=(_HELD_PAGE[0],))
        if mode == "exclude"
        else DocFilter(mode="outside", namespaces=(_HELD_PAGE[0],))
    )
    with mutations.doc_filter_scope(held):
        _, touched = asyncio.run(living.delete_by_user("o", ["ana"], ch=ch))
    assert _edges(ch) == {_HELD_PAGE: ("doc://notes.md", 1), _FREE_PAGE: ("", 1)}
    assert _HELD_PAGE not in touched and _FREE_PAGE in touched

    released = DocFilter(mode="include", doc_keys=((key,),), docs=(_HELD_PAGE,))
    with mutations.doc_filter_scope(released):
        _, touched = asyncio.run(living.delete_by_user("o", ["ana"], ch=ch))
    assert _edges(ch) == {_HELD_PAGE: ("", 1), _FREE_PAGE: ("", 1)}
    assert _HELD_PAGE in touched
    for table in ("loom.document_links", "loom.document_link_targets"):
        named = asyncio.run(
            ch.query_one(f"SELECT count() AS n FROM {table} WHERE target_user_id = 'ana'")
        )
        assert int(named["n"]) == 0, table


def test_a_release_step_is_not_recorded_as_the_sagas(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.erasure.store import pg_ledger, steps_pg

    marked: list[str] = []

    async def mark_step(_conn: Any, _org: str, _saga: str, step: str) -> None:
        marked.append(step)

    monkeypatch.setattr(pg_ledger, "mark_step", mark_step)
    with mutations.saga_scope(ERASURE):
        for step in ("release:pg_knowledge.delete", "pg_knowledge.delete"):
            with mutations.step_scope(step):
                asyncio.run(steps_pg._mark_step(None, "o"))
    assert marked == ["pg_knowledge.delete"]


# ---- the record step counts what it wrote ----


def test_the_record_step_counts_the_rows_it_wrote(
    monkeypatch: pytest.MonkeyPatch, waits: _WaitStore
) -> None:
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    held = HeldScope(
        namespaces=("legal",),
        docs=(("legal", "doc://a", "planning"), ("legal", "doc://b", "")),
    )

    async def scope_holders(*_a: Any, **_k: Any) -> tuple[list[str], dict[str, str]]:
        return ["legal"], {}

    async def held_scope(*_a: Any, **_k: Any) -> HeldScope:
        return held

    async def held_set(*_a: Any, **_k: Any) -> HeldSet:
        return HeldSet(sources={"planning": (1,)}, docs={"doc://b": (2,)})

    async def by_tags(*_a: Any, **_k: Any) -> dict[str, tuple[int, ...]]:
        return {}

    monkeypatch.setattr(steps_held, "scope_holders", scope_holders)
    monkeypatch.setattr(steps_held, "held_scope", held_scope)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", by_tags)
    waits.stored = {"doc://a": {"state": "done", "version": 1, "created_at": None}}
    record = saga_steps.record_held_waits(
        "o", "namespace", "legal", erasure_id=ERASURE, reference=""
    )
    n = asyncio.run(record)
    assert n == 1 and [r["source_uri"] for r in waits.written] == ["doc://b"]


@pytest.mark.parametrize("reference", ["req-made-up-1", ""])
@pytest.mark.parametrize(
    ("stored", "scope_value", "scope_type", "run_scope"),
    [
        ("user_id", "u1", "user_id", "u1"),
        ("namespace", "a", "namespace", "a"),
        # The saga runs a list as a namespace scope; the row holds the stored type.
        ("namespace_list", '{"namespaces": ["a", "b"]}', "namespace", ["a", "b"]),
    ],
    ids=["user_id", "namespace", "namespace_list"],
)
def test_the_record_step_writes_the_reference_its_erasure_was_requested_with(
    monkeypatch: pytest.MonkeyPatch,
    scope: dict[str, Any],
    waits: _WaitStore,
    stored: str,
    scope_value: str,
    scope_type: str,
    run_scope: str | list[str],
    reference: str,
) -> None:
    """The wait row of a held document carries the reference of its erasure's ledger row,
    `""` for a request sent none, for a user, a namespace and a namespace list. A
    `waiting` row stored with no reference is written above its version with the
    erasure's."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    async def held_set(*_a: Any, **_k: Any) -> HeldSet:
        return HeldSet(sources={"plans": (1,)}, docs={})

    async def by_tags(*_a: Any, **_k: Any) -> dict[str, tuple[int, ...]]:
        return {}

    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", by_tags)
    scope["held"] = HeldScope(namespaces=("a",), docs=(("a", "doc://held", "plans"),))
    request = ErasureRequestInput(
        org="org-a",
        scope_type=stored,
        scope_value=scope_value,
        requester="ops",
        reference=reference,
    )
    ledger_row = saga.request_row_template(
        erasure_id=ERASURE,
        input=request,
        actor="ops",
        requested_at=datetime(2026, 1, 2),
        attempts=1,
        reference=request.reference,
        detail="",
    )

    assert asyncio.run(saga._record_waits("org-a", scope_type, run_scope, ledger_row)) == 1
    (row,) = waits.written
    created, version = row.pop("created_at"), row.pop("version")
    assert isinstance(created, datetime) and version > 0
    assert row == {
        "org": "org-a",
        "namespace": "a",
        "erasure_id": uuid.UUID(ERASURE),
        "source_uri": "doc://held",
        "source_name": "plans",
        "agent": "-",
        "user_id": "u1" if stored == "user_id" else "-",
        "session_id": "-",
        "scope_type": stored,
        "reference": reference,
        "hold_ids": [1],
        "turns": 0,
        "suppression_entry": "",
        "decision_keys": [],
        "state": "waiting",
        "finished_at": None,
    }

    far = 2**62
    waits.stored = {"doc://held": {**row, "reference": "", "created_at": created, "version": far}}
    waits.written.clear()
    assert asyncio.run(saga._record_waits("org-a", scope_type, run_scope, ledger_row)) == 1
    assert waits.written == [{**row, "created_at": created, "version": far + 1}]


@pytest.mark.legal_holds
@pytest.mark.usefixtures("no_mirrors")
@pytest.mark.parametrize("scope_type, scope_value", [("user_id", "u"), ("namespace", "legal")])
def test_a_run_again_records_the_document_a_hold_placed_since_made_its_step_skip(
    monkeypatch: pytest.MonkeyPatch,
    scope: dict[str, Any],
    waits: _WaitStore,
    scope_type: str,
    scope_value: str,
) -> None:
    """A run of a saga records the held documents whatever the checkpoint it resumes
    from names: a document its reopened document step skips beside a hold gets its
    `waiting` row, which the erasure's status counts and the release leg finishes."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.store import census as erasure_census
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet
    from tests.unit.erasure_saga_stub import saga_runner

    filters: list[DocFilter | None] = []
    left = {"loom.documents": 1}

    async def tombstone(org: str, s: Any) -> int:
        filters.append(mutations.current_doc_filter())
        return 1

    async def no_names(org: str, s: Any) -> int:
        return 0

    async def census(*_a: Any, **_k: Any) -> dict[str, int]:
        return dict(left)

    async def held_set(*_a: Any, **_k: Any) -> HeldSet:
        return HeldSet(sources={"plans": (1,)}, docs={})

    async def by_tags(*_a: Any, **_k: Any) -> dict[str, tuple[int, ...]]:
        return {}

    saga_runner(monkeypatch)  # a saga's ledger, audit trail and write marks, stood in for
    steps = (("documents.tombstone", tombstone),)
    monkeypatch.setattr(saga, "USER_STEPS", (*steps, (saga_steps.DOCUMENT_PEOPLE_STEP, no_names)))
    monkeypatch.setattr(saga, "NAMESPACE_STEPS", steps)
    monkeypatch.setattr(erasure_census, "residue_census", census)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", by_tags)

    async def run(done: set[str], residue: dict[str, int] | None, begun: Any = None) -> Any:
        if begun is None:
            request = ErasureRequestInput(
                org="o",
                scope_type=scope_type,
                scope_value=scope_value,
                requester="ops",
                reference="req-made-up-1",
            )
            begun = await saga.begin_erasure(request)
        inp, row, erasure_id, now = begun
        out = await saga.run_saga(
            input=inp,
            row=row,
            erasure_id=erasure_id,
            requested_at=now,
            previously_completed=done,
            residue=residue,
        )
        return out, begun

    first, begun = asyncio.run(run(set(), None))
    assert first.status == "failed" and first.failure_reason.startswith("verify.residue")
    assert "erasure_hold_waits.record" in first.steps_completed
    assert filters == [None] and waits.written == []

    scope["held"] = HELD_SCOPE  # a hold is placed on a document of the scope
    left.clear()
    second, _ = asyncio.run(run(set(first.steps_completed), first.residue, begun))
    assert second.status == "completed"
    assert filters[-1] is not None and filters[-1].mode == "exclude"
    (row,) = waits.written
    assert (row["namespace"], row["source_uri"], row["state"]) == ("legal", "doc://held", "waiting")
    assert str(row["erasure_id"]) == second.erasure_id and row["hold_ids"] == [1]
    assert row["reference"] == "req-made-up-1"


# ---- the hold fields of erasure.status and erasure.list ----


E2 = "00000000-0000-0000-0000-0000000000e2"


@pytest.fixture
def fields(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The grouped counts, the waiting rows, the source names of their heads, the holds of
    each namespace ("lost" unreadable) and the reads made."""
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    state: dict[str, Any] = {
        "counts": [],
        "targeted": [],
        "heads": {},
        "sets": {"legal": HeldSet(sources={"planning": (1,)}, docs={"doc://x": (3,)})},
        "asked": [],
    }

    async def hold_counts(_org: str, ids: Any, **_k: Any) -> list[dict[str, Any]]:
        state["asked"].append(("counts", list(ids)))
        return state["counts"]

    def kept_otherwise(r: dict[str, Any]) -> bool:
        """At a document target, or held through a head tag or in a held repository's
        document set when its source is not."""
        held = state["sets"][r["namespace"]]
        names = state["heads"].get(r["source_uri"], ())
        return r["source_uri"] in held.docs or (
            r["source_name"] not in held.sources
            and (any(n in held.sources for n in names) or rid_of(r["source_uri"]) in held.repos)
        )

    async def waiting_rows_held_otherwise(_org: str, ids: Any, names: Any, **_k: Any) -> list[Any]:
        state["asked"].append(("targeted", list(names)))
        return [r for r in state["targeted"] if r["namespace"] in names and kept_otherwise(r)]

    async def source_tags_of(_org: str, ns: str, uris: list[str], **_k: Any) -> dict[str, Any]:
        state["asked"].append(("heads", ns, list(uris)))
        return {u: (frozenset(state["heads"][u]), "") for u in uris if u in state["heads"]}

    async def held_set(_org: str, ns: str) -> HeldSet:
        if ns not in state["sets"]:
            raise HoldsUnreadable("ValueError")
        return state["sets"][ns]

    monkeypatch.setattr(wait_store, "hold_counts", hold_counts)
    monkeypatch.setattr(wait_store, "waiting_rows_held_otherwise", waiting_rows_held_otherwise)
    monkeypatch.setattr(legal_holds.store, "source_tags_of", source_tags_of)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    return state


def _group(eid: str, ns: str, state: str, name: str, holds: list[int], n: int) -> dict[str, Any]:
    return {
        "erasure_id": eid,
        "namespace": ns,
        "state": state,
        "source_name": name,
        "hold_ids": holds,
        "documents": n,
        "turns": 0,
    }


def test_hold_fields_count_groups_and_attribute_each_by_the_hold_that_keeps_it(
    fields: dict[str, Any],
) -> None:
    fields["counts"] = [
        _group(ERASURE, "legal", "waiting", "planning", [1], 3),
        _group(ERASURE, "legal", "waiting", "", [2], 2),
        _group(ERASURE, "legal", "done", "", [2], 4),
        _group(ERASURE, "lost", "waiting", "", [5, 4], 1),
        _group(E2, "legal", "done", "planning", [1], 1),
    ]
    # One of the two rows recorded under H-2 sits at H-3's document target.
    fields["targeted"] = [
        {
            "erasure_id": ERASURE,
            "namespace": "legal",
            "source_uri": "doc://x",
            "source_name": "",
            "hold_ids": [2],
            "turns": 0,
        }
    ]
    out = asyncio.run(
        hold_waits.hold_fields(
            "o", [(ERASURE, "namespace_list", '["legal", "lost"]'), (E2, "namespace", "legal")]
        )
    )
    assert out[ERASURE].held_skipped == 10
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": "H-1", "namespace": "legal", "documents": 3, "turns": 0},
        {"hold_id": "H-3", "namespace": "legal", "documents": 1, "turns": 0},
        # Recorded under H-2, which no longer covers it: released, the leg erases it next.
        {"hold_id": None, "namespace": "legal", "documents": 1, "turns": 0},
        # The namespace's holds are unread: the lowest hold it recorded.
        {"hold_id": "H-4", "namespace": "lost", "documents": 1, "turns": 0},
    ]
    assert out[E2].held_skipped == 1 and out[E2].waiting_on_holds is None
    # One grouped read; the rows read one by one are picked in the statement, which binds
    # only the namespaces whose holds may keep a row otherwise than by its recorded source.
    # The row at a document target needs no head read.
    assert fields["asked"] == [("counts", [ERASURE, E2]), ("targeted", ["legal"])]


@pytest.mark.parametrize(
    ("sources", "hold_id"),
    [
        ({"b": (5,)}, "H-5"),  # held through b, as recorded
        ({"b": (6,)}, "H-6"),  # H-5 released, H-6 placed on b since
        ({"c": (5,)}, None),  # b removed from H-5, which still holds c: free
    ],
    ids=["recorded", "another-hold", "target-removed"],
)
def test_a_document_held_through_another_source_tag_shows_the_hold_that_keeps_it(
    fields: dict[str, Any], sources: dict[str, tuple[int, ...]], hold_id: str | None
) -> None:
    """Tagged source:a and source:b, held through b: the row records source a and hold
    H-5. Its hold reads the one that keeps b now, by its head's tags; null (the release
    leg erases it next) once none does."""
    from server.knowledge.domain.legal_holds import HeldSet

    fields["sets"]["legal"] = HeldSet(sources=sources, docs={})
    fields["heads"] = {"doc://d": ("a", "b")}
    fields["counts"] = [_group(ERASURE, "legal", "waiting", "a", [5], 1)]
    fields["targeted"] = [
        {
            "erasure_id": ERASURE,
            "namespace": "legal",
            "source_uri": "doc://d",
            "source_name": "a",
            "hold_ids": [5],
            "turns": 0,
        }
    ]
    out = asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "namespace", "legal")]))
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": hold_id, "namespace": "legal", "documents": 1, "turns": 0}
    ]
    heads = [a for a in fields["asked"] if a[0] == "heads"]
    assert heads == ([("heads", "legal", ["doc://d"])] if hold_id else [])


def test_rows_whose_recorded_source_is_held_are_counted_without_a_row_read(
    fields: dict[str, Any],
) -> None:
    """With no document target and every waiting row's recorded source held, no row can
    be kept otherwise: the statement binds no namespace."""
    from server.knowledge.domain.legal_holds import HeldSet

    fields["sets"]["legal"] = HeldSet(sources={"planning": (1,)}, docs={})
    fields["counts"] = [_group(ERASURE, "legal", "waiting", "planning", [1], 4)]
    out = asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "namespace", "legal")]))
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": "H-1", "namespace": "legal", "documents": 4, "turns": 0}
    ]
    assert fields["asked"] == [("counts", [ERASURE]), ("targeted", [])]


def test_a_repository_holds_waiting_documents_show_the_hold_that_keeps_them(
    fields: dict[str, Any],
) -> None:
    """A repository's document records no source: under a hold on the repository alone,
    its rows are read apart and shown under that hold, never as kept by none."""
    from server.knowledge.domain.legal_holds import HeldSet

    rid = "0a1b2c3d4e"
    fields["sets"]["legal"] = HeldSet(sources={}, docs={}, repos={rid: (7,)})
    fields["counts"] = [_group(ERASURE, "legal", "waiting", "", [7], 2)]
    fields["targeted"] = [
        {
            "erasure_id": ERASURE,
            "namespace": "legal",
            "source_uri": f"repo-doc:{rid}:{path}",
            "source_name": "",
            "hold_ids": [7],
            "turns": 0,
        }
        for path in ("README.md", "docs/a.md")
    ]
    out = asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "namespace", "legal")]))
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": "H-7", "namespace": "legal", "documents": 2, "turns": 0}
    ]
    assert fields["asked"] == [("counts", [ERASURE]), ("targeted", ["legal"])]


def test_hold_fields_leave_out_a_namespace_the_caller_does_not_administer(
    fields: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    fields["counts"] = [
        _group(ERASURE, "legal", "waiting", "planning", [1], 2),
        _group(ERASURE, "other", "waiting", "", [7], 5),
    ]

    async def admitted(_org: str, _names: Any) -> set[str]:
        return {"legal"}

    async def partial(_org: str, _t: str, _v: str, admitted: set[str], **_k: Any) -> bool:
        return "other" not in admitted

    monkeypatch.setattr(hold_waits, "admin_namespaces", admitted)
    monkeypatch.setattr(hold_waits, "holds_partial", partial)
    out = asyncio.run(
        hold_waits.hold_fields("o", [(ERASURE, "namespace_list", '["legal", "other"]')])
    )
    assert out[ERASURE].held_skipped == 2 and out[ERASURE].holds_partial is True
    assert out[ERASURE].waiting_on_holds == [
        {"hold_id": "H-1", "namespace": "legal", "documents": 2, "turns": 0}
    ]
    assert "H-7" not in str(out)


# ---- who reads the hold fields ----

# An org-wide view that leaves out restricted namespace "r", as `every_namespace_scope`
# answers a caller holding no grant and claim for it.
_HIDING_R = (" AND namespace NOT IN {ns_hidden:Array(String)}", {"ns_hidden": ["r"]})


@pytest.fixture
def caller(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """`as_(...)` makes the caller an org admin or a member admin of `namespaces`, whose
    org-wide view hides "r" (`hiding`), nothing, or cannot be classified (`accessible`).
    The view's filter runs on clickhouse-local, as every org-wide read runs it."""
    from server.auth import authz
    from server.auth import context as auth_context
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    monkeypatch.setattr(wait_store, "_default_client", LocalCH)

    def as_(
        *,
        org_admin: bool,
        namespaces: tuple[str, ...] = ("*",),
        hiding: bool = True,
        accessible: bool = True,
    ) -> None:
        roles = (Role.ORG_ADMIN,) if org_admin else (Role.ADMIN,)
        auth_context.set_current_auth(
            AuthInfo(
                subject="ana@acme.com",
                org="o",
                namespaces=namespaces,
                roles=roles,
                is_service_account=False,
            )
        )
        where, params = _HIDING_R if hiding else ("", {})

        async def every_namespace_scope(_org: str, **_k: Any) -> Any:
            return auth_context.OrgScopeFilter(
                accessible=accessible, where=where if accessible else "", params=dict(params)
            )

        async def row_reach(_org: str, ns: str, _role: Any) -> bool:
            return ns in namespaces

        monkeypatch.setattr(auth_context, "every_namespace_scope", every_namespace_scope)
        monkeypatch.setattr(authz, "row_reach", row_reach)

    yield as_
    auth_context.set_current_auth(None)


def test_an_org_admin_reads_the_holds_of_what_its_view_admits(caller: Any) -> None:
    caller(org_admin=True)
    assert asyncio.run(hold_waits.admin_namespaces("o", ["n", "r"])) == {"n"}
    caller(org_admin=True, hiding=False)
    assert asyncio.run(hold_waits.admin_namespaces("o", ["n", "r"])) == {"n", "r"}


def test_an_unclassified_view_reads_no_hold_fields(caller: Any, fields: dict[str, Any]) -> None:
    caller(org_admin=True, accessible=False)
    assert asyncio.run(hold_waits.admin_namespaces("o", ["n"])) is None
    fields["counts"] = [_group(ERASURE, "legal", "waiting", "planning", [1], 2)]
    assert asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "user_id", "ulla")])) == {}


def test_a_member_admin_reads_the_holds_of_the_namespaces_it_administers(caller: Any) -> None:
    caller(org_admin=False, namespaces=("n",))
    assert asyncio.run(hold_waits.admin_namespaces("o", ["n", "r"])) == {"n"}


@pytest.mark.parametrize(
    ("who", "scope_type", "scope_value", "partial"),
    [
        ({"org_admin": True}, "user_id", "ulla", True),
        ({"org_admin": True, "hiding": False}, "user_id", "ulla", False),
        ({"org_admin": True}, "namespace_list", '["n", "r"]', True),
        ({"org_admin": True}, "namespace", "n", False),
        # A user's erasure reaches every namespace of the org, a member's view only some.
        ({"org_admin": False, "namespaces": ("n",)}, "user_id", "ulla", True),
    ],
    ids=["hidden", "nothing-hidden", "list-hidden", "namespace", "member"],
)
def test_holds_partial_follows_the_scope_and_the_callers_view(
    caller: Any, who: dict[str, Any], scope_type: str, scope_value: str, partial: bool
) -> None:
    caller(**who)
    names = ["n", "r"] if scope_type == "namespace_list" else ["n"]
    admitted = asyncio.run(hold_waits.admin_namespaces("o", names))
    assert admitted is not None
    got = asyncio.run(hold_waits.holds_partial("o", scope_type, scope_value, admitted))
    assert got is partial


def test_an_org_admins_answer_does_not_tell_whether_a_hidden_namespace_holds_a_wait(
    caller: Any, fields: dict[str, Any]
) -> None:
    """A user's erasure with waits in hidden "r" and in "legal" reads the same as one with
    waits in "legal" only: the count, the holds and `holds_partial`."""
    caller(org_admin=True)
    legal = _group(ERASURE, "legal", "waiting", "planning", [1], 2)
    answers = []
    for counts in ([legal, _group(ERASURE, "r", "waiting", "", [7], 5)], [legal]):
        fields["counts"] = counts
        answers.append(asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "user_id", "ulla")])))
    assert answers[0] == answers[1]
    out = answers[0][ERASURE]
    assert (out.held_skipped, out.holds_partial) == (2, True)
    assert out.waiting_on_holds == [
        {"hold_id": "H-1", "namespace": "legal", "documents": 2, "turns": 0}
    ]


@pytest.mark.parametrize(
    "who", [{"org_admin": True}, {"org_admin": False, "namespaces": ("legal", "lbl")}]
)
def test_a_shadows_waiting_documents_count_under_its_namespace(
    caller: Any, fields: dict[str, Any], who: dict[str, Any]
) -> None:
    """A derived shadow's documents are its namespace's own, kept by its namespace's holds,
    and no token names the shadow: an erasure of another namespace that waits on them
    counts them under the namespace, for an org admin and for the namespace's admin, and
    for an admin of the erased namespace alone answers no hold field."""
    from server.knowledge.domain.legal_holds import HeldSet

    fields["sets"]["legal~derived"] = HeldSet(sources={"planning": (1,)}, docs={})
    fields["counts"] = [
        _group(ERASURE, "legal", "waiting", "planning", [1], 1),
        _group(ERASURE, "legal~derived", "waiting", "planning", [1], 2),
    ]
    caller(**who)
    out = asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "namespace", "lbl")]))[ERASURE]
    assert (out.held_skipped, out.holds_partial) == (3, False)
    assert out.waiting_on_holds == [
        {"hold_id": "H-1", "namespace": "legal", "documents": 3, "turns": 0}
    ]
    caller(org_admin=False, namespaces=("lbl",))
    assert asyncio.run(hold_waits.hold_fields("o", [(ERASURE, "namespace", "lbl")])) == {}


# ---- a released document's residue ----


def test_a_released_documents_residue_counts_its_versions_and_its_originals() -> None:
    """A chunk-term row counts against the document of its version (a posting row stores
    no address), a catalog row against every document whose head names the original."""
    from server.erasure.store import census

    keys = steps_held.ReleaseKeys(
        filter=DocFilter(
            mode="include",
            doc_keys=((1, 2),),
            version_ids=((101, 102),),
            blobs=((("legal", "sha-b"),),),
            docs=(("legal", "doc://a"), ("legal", "doc://b")),
        ),
        versions={101: "doc://a", 102: "doc://b"},
        originals={("legal", "sha-b"): ("doc://b",)},
    )

    class _Left:
        def __init__(self) -> None:
            self.reads: list[str] = []

        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            self.reads.append(sql)
            if "FROM loom.chunk_terms" in sql:
                return [{"version_id": 101, "n": 3}, {"version_id": 999, "n": 5}]
            if "FROM loom.document_blobs" in sql:
                return [{"namespace": "legal", "sha": "sha-b", "n": 1}]
            if "FROM loom.chunks WHERE" in sql:
                return [{"source_uri": "doc://b", "n": 2}, {"source_uri": "doc://other", "n": 4}]
            return []

    ch = _Left()
    out = asyncio.run(
        census.document_residue(
            "o",
            "namespace",
            "legal",
            keys,
            skip=(*steps_held.GRAPH_TABLES, "loom.chunk_vectors_staging"),
            ch=ch,  # type: ignore[arg-type]
        )
    )
    assert out == {"doc://a": 3, "doc://b": 3}
    # The release runner counts the index copies apart (`released_vectors_left`), in
    # every graph table.
    assert not any("loom.chunk_vectors" in sql for sql in ch.reads)
