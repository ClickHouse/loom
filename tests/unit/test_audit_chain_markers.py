"""Every receipt delete writes the audit chain's markers first, with the delete's own
predicate: an erasure's and an org deletion's `erased`, a revocation purge's `revoked`, so
a recount of a sealed window reads the removal as lawful, while a delete with no marker
reads as a deletion; the verifier's expired markers advance each stream's coverage at most
once per pass and never back. The statements run on clickhouse-local when the binary is
installed."""

from __future__ import annotations

import ast
import asyncio
import functools
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.ch import TOTAL_REPLICAS
from server.erasure.app import receipt_markers
from server.erasure.store import org_scope, removal_markers
from server.erasure.store import steps_ledgers as ledger_steps
from server.insights.domain import audit_chain as chain
from server.insights.domain import audit_checkpoints as svc
from server.insights.store import audit_markers
from server.memory.store import read_receipts
from server.settings import settings
from server.settings.catalog import receipt_retention_cap_days
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import KeptCH, ddl, migration

T0 = datetime(2026, 12, 1, 10, 0, 0)
H = 3600
APPLIED = T0 - timedelta(minutes=30)  # the chain's migration was applied then
MARKING = T0 + timedelta(hours=2)  # the last slice's first marker insert begins then

needs_ch = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed"
)


@pytest.fixture(autouse=True)
def _no_wait_between_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    """No pause between a slice's attempts, and the last slice bound after every receipt
    the cases write but those a reader writes later (`_landing`), whatever the clock
    says."""
    monkeypatch.setattr(removal_markers, "MARK_RETRY_S", 0.0)
    monkeypatch.setattr(removal_markers, "_now", lambda: MARKING)


def test_the_receipt_tables_are_named_alike_everywhere() -> None:
    assert chain.RECEIPT_TABLES == (read_receipts.TABLE, read_receipts.PRIVATE_TABLE)
    assert chain.MARKERS == "loom.audit_removal_markers"


ROOT = Path(__file__).resolve().parents[2]
STORE = read_receipts.__name__
# The names a marker writer goes by: the erasure's, and the one a store delete takes.
MARKER_WRITERS = frozenset({"mark", "mark_erased"})
# The sites that delete receipts and name no marker writer, each with what marks for it.
MARKED_SITES = {
    "server.erasure.store.mutations.count_then_mutate": (
        "an erasure step's delete, which runs the step's `before_mutation`: "
        "`mark_erased` for a receipt table (`steps_ledgers._delete_receipts`)"
    ),
}
# The sites that name a receipt table and delete other rows only, each with why.
OTHER_DELETES: dict[str, str] = {
    "server.erasure.app.content_masking.mask_shard": (
        "deletes from content shard tables, for a dropped namespace its batch logs, term "
        "statistics, org list records and lease rows on the cell, and the org list records "
        "of a model a namespace stopped serving"
    ),
    "server.erasure.app.content_compaction._rewrite": (
        "rewrites the content shard tables of `content_passes.DROPPED`"
    ),
    "server.knowledge.app.content_cutover._cutover_namespace": (
        "deletes from a content shard the rows a stopped copy of the namespace left there"
    ),
    "server.knowledge.app.content_restore._restore_database": (
        "drops a copy of the content shard and removes namespaces no longer placed there"
    ),
    "server.knowledge.app.content_restore.Leftover.remove": (
        "deletes from the tables of a replaced content shard's old database"
    ),
    "server.knowledge.app.content_restore._keep_placed": (
        "deletes from a restored content shard the rows of namespaces it no longer places"
    ),
    "server.knowledge.app.content_restore._copy_back": (
        "deletes an org's rows of the content shard tables a restore then copies back"
    ),
    "server.knowledge.app.content_restore._drop_unowned": (
        "deletes from a restored content shard the rows of writer buckets another shard holds"
    ),
    "server.knowledge.app.content_move._drop_buckets": (
        "deletes from a split's source shard the rows of the writer buckets it moved"
    ),
}
_Def = ast.FunctionDef | ast.AsyncFunctionDef
_Ref = tuple[str, str]  # (module, name)


@dataclass(frozen=True)
class _Symbol:
    """A module constant or function: the names it reads and calls, each resolved through
    its module's imports, and what its literals hold."""

    refs: frozenset[_Ref]
    calls: frozenset[_Ref]
    receipt_literal: bool  # a `loom.read_receipts*` literal
    statement: bool  # a DELETE statement, or a bare "DELETE" command
    writer: bool  # names a marker writer


@dataclass(frozen=True)
class _Module:
    constants: dict[str, _Symbol]
    functions: dict[str, _Symbol]  # by qualified name, `Class.method` for a method
    imports: dict[str, _Ref]  # `from M import C as A`: A is M's C


@functools.cache
def _server_file(dotted: str) -> Path | None:
    path = ROOT.joinpath(*dotted.split("."))
    return next((p for p in (path.with_suffix(".py"), path / "__init__.py") if p.is_file()), None)


def _parse(name: str, source: str, is_module: Callable[[str], bool]) -> _Module:
    """One module's constants, functions and imported names. `from M import C` names M's
    C, `alias.C` names M's C when `alias` is module M, and any other name this module's
    own."""
    tree = ast.parse(source)
    aliases: dict[str, str] = {}
    imports: dict[str, _Ref] = {}
    docstrings: set[int] = set()  # no statement
    parts: set[int] = set()  # the parts of f-strings: no bare command
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                if is_module(f"{node.module}.{a.name}"):
                    aliases[a.asname or a.name] = f"{node.module}.{a.name}"
                else:
                    imports[a.asname or a.name] = (node.module, a.name)
        elif isinstance(node, ast.Import):
            aliases |= {a.asname: a.name for a in node.names if a.asname}
        elif isinstance(node, ast.JoinedStr):
            parts |= {id(v) for v in node.values}
        elif (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
        ):
            docstrings.add(id(node.body[0].value))

    def ref(n: ast.expr) -> _Ref | None:
        if isinstance(n, ast.Name):
            return imports.get(n.id, (name, n.id))
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
            module = aliases.get(n.value.id)
            return (module, n.attr) if module else None
        return None

    def symbol(root: ast.AST, *, function: bool) -> _Symbol:
        refs: set[_Ref] = set()
        calls: set[_Ref] = set()
        literal = statement = writer = False
        for n in ast.walk(root):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings:
                literal |= "loom.read_receipts" in n.value
                statement |= "DELETE FROM" in n.value or "DELETE WHERE" in n.value
                # a bare command: anywhere in a function, as a call's argument; a constant's
                # whole value (`_KIND = "DELETE"`), not a word in a list of keywords
                bare = n.value.strip() == "DELETE" and id(n) not in parts
                statement |= bare and (function or n is root)
            elif isinstance(n, (ast.Name, ast.Attribute)):
                writer |= getattr(n, "id", getattr(n, "attr", "")) in MARKER_WRITERS
                if (r := ref(n)) is not None:
                    refs.add(r)
            if isinstance(n, ast.Call) and (r := ref(n.func)) is not None:
                calls.add(r)
        return _Symbol(frozenset(refs), frozenset(calls), literal, statement, writer)

    constants = {
        t.id: symbol(st.value, function=False)
        for st in tree.body
        if isinstance(st, (ast.Assign, ast.AnnAssign)) and st.value is not None
        for t in (st.targets if isinstance(st, ast.Assign) else [st.target])
        if isinstance(t, ast.Name)
    }
    defs = [(n.name, n) for n in tree.body if isinstance(n, _Def)] + [
        (f"{c.name}.{n.name}", n)
        for c in tree.body
        if isinstance(c, ast.ClassDef)
        for n in c.body
        if isinstance(n, _Def)
    ]
    return _Module(constants, {q: symbol(n, function=True) for q, n in defs}, imports)


def _receipt_deletes(extra: dict[str, str] | None = None) -> dict[str, bool]:
    """Each function that names a receipt table and deletes, by its dotted name, and
    whether it names a marker writer: of every module of `server/`, or of `extra`'s
    modules alone (each in place of the module of `server/` of its name), read with the
    constants and functions they reach and no more.

    Only a module's top-level definitions are read: its constants (each name a top-level
    `=` or annotated `=` binds, not by unpacking), its functions and the methods of its
    classes, with nothing under an `if`, `try` or `with` and no nested class; imports are
    read wherever they stand, for the whole module. A name is followed only
    as a bare name, the module's own or one `from M import C` brings in, or as `A.<name>`
    where `import M as A` or `from P import A` makes `A` a module, and every import is read
    as absolute. A receipt table is named only by a `loom.read_receipts*` literal or a
    module constant that holds one, built from one, imported, or re-exported
    (`from M import C` read as M's C). A function deletes when its literals, or a module
    constant it names, hold a DELETE statement or a bare "DELETE" command, or when it calls
    a function that deletes, found by adding callers until a pass adds none: a delete
    passes to another function only through a call to a name followed that way."""
    extra = extra or {}
    modules: dict[str, _Module | None] = {}

    def is_module(dotted: str) -> bool:
        return dotted in extra or _server_file(dotted) is not None

    def module(dotted: str) -> _Module | None:
        if dotted not in modules:
            path = _server_file(dotted)
            source = extra[dotted] if dotted in extra else path.read_text() if path else None
            modules[dotted] = None if source is None else _parse(dotted, source, is_module)
        return modules[dotted]

    symbols: dict[_Ref, tuple[_Symbol, bool]] = {}  # each one reached, and if a constant

    def resolve(r: _Ref) -> _Ref | None:
        """The constant or function `r` names, through any re-exports."""
        seen: set[_Ref] = set()
        while r not in seen:
            seen.add(r)
            if (m := module(r[0])) is None:
                return None
            for table, constant in ((m.constants, True), (m.functions, False)):
                if r[1] in table:
                    symbols.setdefault(r, (table[r[1]], constant))
                    return r
            if r[1] not in m.imports:
                return None
            r = m.imports[r[1]]
        return None

    starts = set(extra) or {
        ".".join(p.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
        for p in (ROOT / "server").rglob("*.py")
    }
    edges: dict[_Ref, tuple[set[_Ref], set[_Ref]]] = {}  # what each one names and calls
    todo = [
        r
        for name in starts
        if (m := module(name)) is not None
        for q in [*m.constants, *m.functions]
        if (r := resolve((name, q))) is not None
    ]
    while todo:
        r = todo.pop()
        if r in edges:
            continue
        s = symbols[r][0]
        refs = {t for x in s.refs if (t := resolve(x)) is not None}
        calls = {t for x in s.calls if (t := resolve(x)) is not None}
        edges[r] = (refs, calls)
        todo += [t for t in refs | calls if t not in edges]
    constants = {r for r in edges if symbols[r][1]}
    receipt = {r for r in constants if symbols[r][0].receipt_literal}
    statement = {r for r in constants if symbols[r][0].statement}
    deletes = {r for r in edges if r not in constants and symbols[r][0].statement}
    grew = True
    while grew:
        sizes = (len(receipt), len(statement), len(deletes))
        for r, (refs, calls) in edges.items():
            if r in constants:
                if refs & receipt:
                    receipt.add(r)
                if refs & statement:
                    statement.add(r)
            elif refs & statement or calls & deletes:
                deletes.add(r)
        grew = (len(receipt), len(statement), len(deletes)) != sizes
    return {
        f"{name}.{q}": symbols[name, q][0].writer
        for name, q in deletes
        if name in starts and (symbols[name, q][0].receipt_literal or edges[name, q][0] & receipt)
    }


def test_every_receipt_delete_names_a_marker_writer() -> None:
    """Every function of `server/` that names a receipt table and deletes, as
    `_receipt_deletes` traces them, names a marker writer (`mark_erased`, or the `mark` a
    store delete takes), or is a site `MARKED_SITES` or `OTHER_DELETES` names, so a new or
    changed receipt delete cannot skip the markers. The scan reads only a module's
    top-level constants, functions and the methods of its top-level classes, follows a
    name only as a bare name or `<module alias>.<name>`, passes a delete from one function
    to another only through a call to such a name, reads imports wherever they stand, as
    absolute, and finds a receipt table only in a literal or a module constant. The
    verifier still reports a receipt deleted with no marker by code the scan does not
    reach."""
    found = _receipt_deletes()
    unmarked = {name for name, marks in found.items() if not marks}
    assert unmarked == set(MARKED_SITES) | set(OTHER_DELETES)
    assert {
        "server.erasure.store.steps_ledgers._delete_receipts",
        "server.erasure.store.org_scope.delete_orgs",
        f"{STORE}.delete_for_source",
        f"{STORE}.delete_for_addresses",
    } <= {name for name, marks in found.items() if marks}


def test_no_receipt_table_is_on_a_content_shard() -> None:
    """The entries of `OTHER_DELETES` rest on this."""
    from server.erasure.store import content_passes

    receipts = {"read_receipts", "read_receipts_private"}
    assert content_passes.DROPPED and not receipts & set(content_passes.DROPPED)


@pytest.mark.parametrize(
    ("module", "source", "sites"),
    [
        # the purge's receipt delete before it took a marker writer
        (
            STORE,
            "TABLE = 'loom.read_receipts'\n"
            "PRIVATE_TABLE = 'loom.read_receipts_private'\n"
            "async def delete_for_source(org, namespace, source_id, *, ch=None):\n"
            "    for table in (TABLE, PRIVATE_TABLE):\n"
            "        await ch.execute(\n"
            "            f'DELETE FROM {table} WHERE org = {{org:String}}'\n"
            "            ' AND source_id = {source_id:String}', {})\n",
            ("delete_for_source",),
        ),
        (
            "server.knowledge.app.purge",
            "from server.memory.store import read_receipts as store\n"
            "async def purge(ch):\n"
            "    await ch.execute(f'DELETE FROM {store.PRIVATE_TABLE} WHERE org = 1')\n",
            ("purge",),
        ),
        (
            "server.erasure.store.steps",
            "from server.erasure.store.mutations import run_mutation\n"
            "from server.insights.domain.audit_chain import RECEIPT_TABLES\n"
            "_TABLES = (*RECEIPT_TABLES, 'loom.memory')\n"
            "class Step:\n"
            "    async def run(self, ch):\n"
            "        for table in _TABLES:\n"
            "            await run_mutation(\n"
            "                table, mutation='DELETE', where='org = 1', params={}, ch=ch)\n",
            ("Step.run",),
        ),
        # a delete helper whose literals hold no statement, through the one it calls
        (
            "server.erasure.store.steps",
            "from server.erasure.store import mutations\n"
            "from server.insights.domain import audit_chain\n"
            "async def step(ch):\n"
            "    for table in audit_chain.RECEIPT_TABLES:\n"
            "        await mutations.delete_counted(ch, table, 'org = 1', {})\n",
            ("step",),
        ),
        # a wrapper of the bare command, under a table set another module builds
        (
            "server.erasure.workers.compaction",
            "from server.erasure.store.mutations import LIGHTWEIGHT_PURGE_TABLES as TABLES\n"
            "from server.erasure.store.mutations import submit_mutation\n"
            "async def _drop(table, ch):\n"
            "    await submit_mutation(\n"
            "        table, mutation='DELETE', where='1', params={}, tag='t', ch=ch)\n"
            "async def compact(ch):\n"
            "    for table in TABLES:\n"
            "        await _drop(table, ch)\n",
            ("compact",),
        ),
        # a statement, and a bare command, held in module constants
        (
            "server.erasure.store.receipt_purge",
            "from server.erasure.store.mutations import run_mutation\n"
            "_PURGE = 'ALTER TABLE loom.read_receipts DELETE WHERE org = {org:String}'\n"
            "_KIND = 'DELETE'\n"
            "async def purge(ch):\n"
            "    await ch.command(_PURGE)\n"
            "async def purge_private(ch):\n"
            "    await run_mutation(\n"
            "        'loom.read_receipts_private', mutation=_KIND, where='1', params={})\n",
            ("purge", "purge_private"),
        ),
        # a table set re-exported by a module that imports it
        (
            "server.erasure.store.receipt_step",
            "from server.erasure.store import steps_ledgers\n"
            "from server.erasure.store.mutations import delete_counted\n"
            "async def step(ch):\n"
            "    for table in steps_ledgers.RECEIPT_TABLES:\n"
            "        await delete_counted(ch, table, 'org = 1', {})\n",
            ("step",),
        ),
    ],
)
def test_the_scan_finds_a_receipt_delete_with_no_marker(
    module: str, source: str, sites: tuple[str, ...]
) -> None:
    """`sites` names the functions of the sample that delete receipts with no marker
    writer; the sample is read with what it reaches, not all of `server/`."""
    assert _receipt_deletes({module: source}) == {f"{module}.{q}": False for q in sites}


def test_a_store_receipt_delete_runs_the_marker_writer_it_requires_first() -> None:
    """Each delete of the receipt store requires a marker writer and runs it before its
    statement, so the purge cannot delete a receipt unmarked."""
    store = Path(read_receipts.__file__).read_text()
    deletes = [
        n
        for n in ast.parse(store).body
        if isinstance(n, ast.AsyncFunctionDef) and "DELETE FROM" in ast.unparse(n)
    ]
    assert {n.name for n in deletes} == {"delete_for_source", "delete_for_addresses"}
    for fn in deletes:
        names = [a.arg for a in fn.args.kwonlyargs]
        assert "mark" in names and fn.args.kw_defaults[names.index("mark")] is None, fn.name
        body = ast.unparse(fn)
        assert body.index("await mark(table, where, params, client)") < body.index("DELETE FROM"), (
            fn.name
        )


class _Recorder:
    """Records each statement; the step's count finds `rows`, the ledger names the
    receipt stream's start (`start`) and two hours, `HOURS`, each hold as many of the
    scope's receipts as one slice marks. A marker insert raises when `fail` is set, and the
    checks after the inserts find `unmarked` receipts of their slice with no marker in
    turn, the last count ever after, as a retry whose first blocks were dropped as a cut
    attempt's would leave them; `dedup` holds whether each insert was sent with a
    deduplication token, `bounds` each insert's slice and `marked` its reason and removal
    id."""

    def __init__(
        self,
        *,
        fail: bool = False,
        rows: int = 1,
        start: Any = APPLIED,
        unmarked: tuple[int, ...] = (0,),
    ) -> None:
        self.fail, self.rows, self.start, self.unmarked = fail, rows, start, list(unmarked)
        self.commands: list[str] = []
        self.reads: list[str] = []
        self.dedup: list[bool] = []
        self.bounds: list[tuple[datetime, datetime]] = []
        self.marked: list[tuple[str, str]] = []
        self.replicas = 2
        self.quorums: list[Any] = []

    async def execute(self, sql: str, params: Any = None, **kw: Any) -> None:
        marker = "audit_removal_markers" in sql
        if self.fail and marker:
            raise RuntimeError("insert failed")
        self.commands.append(" ".join(sql.split()))
        if marker:
            self.dedup.append(kw.get("dedup", True))
            self.quorums.append(kw["settings"]["insert_quorum"])
            self.bounds.append((params["marker_from"], params["marker_to"]))
            self.marked.append((params["marker_reason"], params["marker_removal"]))

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.reads.append(sql)
        if "loom._migrations" in sql:
            return {"applied_at": self.start}
        if sql == TOTAL_REPLICAS:
            return {"n": self.replicas}
        if " AS unmarked " in sql:
            return {"unmarked": self.unmarked.pop(0) if self.unmarked[1:] else self.unmarked[0]}
        return {"n": self.rows}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.reads.append(sql)
        if "toStartOfHour(ts) AS h" in sql:
            return [{"h": h, "n": removal_markers.MARK_SLICE_MAX} for h in HOURS]
        return [{"mutation_id": "m", "is_done": 1, "parts_to_do": 0, "latest_fail_reason": ""}]


HOURS = (T0 - timedelta(days=30), T0)


def _inserts(ch: _Recorder) -> list[str]:
    return [c for c in ch.commands if c.startswith("INSERT INTO loom.audit_removal_markers")]


@pytest.mark.parametrize(("replicas", "quorum"), [(0, "auto"), (1, 1), (2, "auto")])
def test_the_markers_wait_for_no_replica_the_table_does_not_have(
    replicas: int, quorum: Any
) -> None:
    """Fails when an erasure on the one replica left after a loss waits out an automatic
    quorum that needs a second one. A stopped replica still counts as one."""
    ch = _Recorder()
    ch.replicas = replicas
    asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    assert ch.quorums and set(ch.quorums) == {quorum}


def test_the_last_slice_ends_after_the_replica_read_and_keeps_its_end_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A receipt that lands during the replica read belongs to the last slice.
    A retry must cover the same interval as the first insert."""
    ch = _Recorder(unmarked=(0, 1, 0))

    def now() -> datetime:
        # Each replica lookup and each insert takes a second.
        return MARKING + timedelta(seconds=ch.reads.count(TOTAL_REPLICAS) + len(ch.bounds))

    monkeypatch.setattr(removal_markers, "_now", now)
    asyncio.run(
        removal_markers.mark_erased(
            "loom.read_receipts", "org = {org:String}", {"org": "acme"}, ch=ch
        )
    )
    end = MARKING + timedelta(seconds=3)  # two replica reads and the first slice's insert
    assert ch.bounds == [(APPLIED, T0), (T0, end), (T0, end)]


def test_a_failed_marker_insert_stops_the_delete() -> None:
    ch = _Recorder(fail=True)
    with pytest.raises(RuntimeError):
        asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    assert ch.commands == []


def test_an_unknown_stream_start_stops_the_delete() -> None:
    """With no ledger row for the chain's migration to place the markers by, no receipt is
    deleted: a NULL bound would mark none, and the delete would then run unmarked."""
    ch = _Recorder(start=None)
    with pytest.raises(removal_markers.ReceiptStreamUnknown):
        asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    assert ch.commands == []


def test_a_receipt_left_unmarked_stops_the_delete() -> None:
    """A slice whose every check finds one of its receipts with no marker, as a retry
    whose first blocks were dropped as a cut attempt's would leave it, stops the step
    after its last attempt and before the delete: none of the receipts is removed."""
    ch = _Recorder(rows=3, unmarked=(1,))
    with pytest.raises(removal_markers.MarkersShort):
        asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    assert len(_inserts(ch)) == removal_markers.MARK_ATTEMPTS and ch.commands == _inserts(ch)
    assert " AS unmarked " in ch.reads[-1]


def test_a_check_that_finds_the_markers_on_a_later_attempt_lets_the_delete_run() -> None:
    """A check that misses the slice's markers once, as a replica that had not fetched
    their part would, writes those it found missing, finds them, and the step goes on to
    delete."""
    ch = _Recorder(unmarked=(2, 0))
    assert asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch)) == 2
    first, again = ch.commands[:2]
    assert [first, again] == _inserts(ch)[:2] and len(_inserts(ch)) == 5
    # the retry is the slice's insert cut to the receipts no marker names
    assert " NOT IN " not in first and again.startswith(f"{first} AND ") and " NOT IN " in again
    assert any(c.startswith("DELETE FROM loom.read_receipts ") for c in ch.commands)


def test_a_step_that_deletes_nothing_reads_no_receipt_to_mark() -> None:
    """The count comes first: a bounded re-verify of a completed erasure, which finds
    nothing, neither reads the ledger nor writes a marker."""
    ch = _Recorder(rows=0)
    assert asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch)) == 0
    assert ch.commands == [] and not [r for r in ch.reads if "_migrations" in r]


def test_the_markers_are_written_a_slice_a_statement_before_the_delete() -> None:
    """Each hour holds as many receipts as a slice marks, so each is a slice: the first
    from the stream's start, the last up to the time its first insert begins, every
    receipt from the stream's start in one of them."""
    ch = _Recorder()
    asyncio.run(ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch))
    first = ch.commands[:2]
    assert first == _inserts(ch)[:2] and len(_inserts(ch)) == 4  # two slices, two tables
    assert all("ts >= {marker_from:DateTime} AND ts < {marker_to:DateTime}" in c for c in first)
    assert ch.bounds[:2] == [(APPLIED, T0), (T0, MARKING)]
    assert ch.commands[2].startswith("DELETE FROM loom.read_receipts ")
    # no token: a retry selects every receipt again, and no block of it is dropped
    assert ch.dedup == [False] * 4


def test_an_org_deletion_marks_its_receipts_with_its_own_predicate() -> None:
    ch = _Recorder()
    for table in (*chain.RECEIPT_TABLES, "loom.memory"):
        ch.commands.clear()
        asyncio.run(org_scope.delete_orgs(table, "MergeTree", ["acme"], wait_s=1, ch=ch))
        markers = _inserts(ch)
        if table not in chain.RECEIPT_TABLES:
            assert markers == []
            continue
        assert ch.commands[: len(markers)] == markers and len(markers) == 2
        assert f"FROM {table} WHERE (org IN {{orgs:Array(String)}} AND " in markers[0]


REVOKED = receipt_markers.revoked("s-1", T0 - timedelta(hours=1))
# A revocation purge's receipt deletes, as the purge runs them: by its copies' addresses and
# by its source id.
PURGE_DELETES = {
    "by address": lambda ch: read_receipts.delete_for_addresses(
        "acme", "team", ["drive/a"], mark=REVOKED, ch=ch
    ),
    "by source": lambda ch: read_receipts.delete_for_source(
        "acme", "team", "s-1", mark=REVOKED, ch=ch
    ),
}


@pytest.mark.parametrize("delete", PURGE_DELETES.values(), ids=PURGE_DELETES)
def test_a_revocation_purges_receipt_delete_marks_each_store_first(delete: Any) -> None:
    """Each receipt store's delete runs after its slices' `revoked` markers, written under
    the source's id and learned time, with the delete's own predicate."""
    ch = _Recorder()
    asyncio.run(delete(ch))
    inserts = _inserts(ch)
    assert len(inserts) == 4  # two slices, two tables
    assert [c.split(" WHERE ")[0].split()[:3] for c in ch.commands] == [
        ["INSERT", "INTO", "loom.audit_removal_markers"],
        ["INSERT", "INTO", "loom.audit_removal_markers"],
        ["DELETE", "FROM", "loom.read_receipts"],
        ["INSERT", "INTO", "loom.audit_removal_markers"],
        ["INSERT", "INTO", "loom.audit_removal_markers"],
        ["DELETE", "FROM", "loom.read_receipts_private"],
    ]
    assert set(ch.marked) == {("revoked", "s-1@2026-12-01T09:00:00")}
    for insert, delete_sql in ((inserts[0], ch.commands[2]), (inserts[2], ch.commands[5])):
        where = delete_sql.split(" WHERE ", 1)[1].removesuffix(
            " SETTINGS lightweight_deletes_sync = 2"
        )
        assert f"WHERE ({where}) AND ts >= {{marker_from:DateTime}}" in insert


@pytest.mark.parametrize("delete", PURGE_DELETES.values(), ids=PURGE_DELETES)
def test_a_revocation_purges_receipt_delete_fails_closed(delete: Any) -> None:
    """A marker insert that fails, or a ledger that names no start for the receipt stream,
    leaves every receipt in place: no delete is sent."""
    ch = _Recorder(fail=True)
    with pytest.raises(RuntimeError, match="insert failed"):
        asyncio.run(delete(ch))
    assert ch.commands == []
    ch = _Recorder(start=None)
    with pytest.raises(removal_markers.ReceiptStreamUnknown):
        asyncio.run(delete(ch))
    assert ch.commands == []


def test_consecutive_hours_share_a_slice_up_to_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slice takes the next hour while its receipts stay within the bound; an hour past
    the bound is a slice of its own, so no slice but such an hour holds more."""
    monkeypatch.setattr(removal_markers, "MARK_SLICE_MAX", 4)
    hours = [{"h": T0 + timedelta(hours=i), "n": n} for i, n in enumerate((1, 3, 2, 9, 1, 1))]
    starts = removal_markers._slice_starts(hours)
    assert starts == [T0 + timedelta(hours=2), T0 + timedelta(hours=3), T0 + timedelta(hours=4)]
    assert removal_markers._slice_starts(hours[:2]) == []


# ----------------------------------------------------------------------
# On clickhouse-local
# ----------------------------------------------------------------------


def _applied(path: Path, at: datetime) -> None:
    """The ledger row of the chain's migration, applied `at`."""
    clickhouse_local.run(
        [
            "INSERT INTO loom._migrations (filename, checksum, applied_at) "
            "SELECT {f:String}, {c:String}, {at:DateTime}"
        ],
        "SELECT 1",
        {"f": f"{chain.AUDIT_CHAIN_MIGRATION}_audit_chain_receipts.sql", "c": "0" * 64, "at": at},
        path=path,
    )


def _kept(path: Path, applied: datetime = APPLIED) -> KeptCH:
    ch = KeptCH(
        path,
        ddl("read_receipts"),
        ddl("read_receipts_private"),
        ddl("audit_removal_markers"),
        ddl("audit_checkpoints"),
        # The person step deletes the person's citation credits after their receipts.
        ddl("citation_credits"),
        *migration("000_migrations.sql"),
    )
    _applied(path, applied)
    return ch


def _receipt(minutes: int, **kw: Any) -> dict[str, Any]:
    return {
        "ts": T0 + timedelta(minutes=minutes),
        "org": "acme",
        "namespace": "team",
        "kind": "memory",
        "item_key": f"k{minutes}",
        "operation": "memory.get",
        "actor": "alice@example.com",
        **kw,
    }


async def _markers(ch: KeptCH) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT stream, reason, record_ts, record_hash, removal_id, drop_after "
        "FROM loom.audit_removal_markers ORDER BY record_ts"
    )


@needs_ch
@pytest.mark.asyncio
async def test_an_erasure_marks_what_it_deletes_and_the_recount_matches_the_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a marker outlives the longest retention, whatever the retention is now
    monkeypatch.setattr(settings, "retention_read_receipts_days", 120)
    keep = timedelta(days=receipt_retention_cap_days()) + chain.REMOVED_KEEP_MARGIN
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5), _receipt(40, namespace="other")])
    await ch.insert("loom.read_receipts_private", [_receipt(20)])
    # stamped before the receipt stream started: no seal holds it, so no marker either
    await ch.insert("loom.read_receipts", [_receipt(-45)])
    end = T0 + timedelta(hours=1)
    hashes = await ch.query_all(
        f"SELECT {chain.RECEIPT_HASH_SQL} AS h, ts FROM loom.read_receipts_private "
        f"UNION ALL SELECT {chain.RECEIPT_HASH_SQL} AS h, ts FROM loom.read_receipts "
        "WHERE namespace = 'team' AND ts >= {at:DateTime}",
        {"at": APPLIED},
    )
    sealed = await audit_markers.receipt_seal(T0, end, expected=0, ch=ch)
    assert (sealed.count, sealed.removed_seen) == (3, 0)

    deleted = await ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch)
    assert deleted == 3
    marks = await _markers(ch)
    assert sorted(m["record_hash"] for m in marks) == sorted(h["h"] for h in hashes)
    for m in marks:
        assert (m["stream"], m["reason"], m["removal_id"]) == ("receipts", "erased", "")
        assert m["drop_after"] == m["record_ts"].replace(microsecond=0) + keep
    after = await audit_markers.receipt_seal(T0, end, expected=3, ch=ch)
    assert (after.count, after.digest, after.removed_seen) == (3, sealed.digest, 2)
    assert after.reasons == frozenset({"erased"})


@needs_ch
@pytest.mark.asyncio
async def test_a_person_erasure_marks_what_it_deletes_and_the_window_stays_verified(
    tmp_path: Path,
) -> None:
    """The person step deletes across the scope's namespaces and their mirrors with its
    namespace list and spellings; its markers carry the same predicate, so they name
    exactly the receipts it deletes, and the sealed window recounts as erased."""
    ch = _kept(tmp_path)
    mirror = "acl-0123456789abcdef01234567"
    person = {"person": "unmapped:U123", "actor": "svc:chat-bridge"}
    await ch.insert(
        "loom.read_receipts",
        [_receipt(5, **person), _receipt(6, person="unmapped:U999", actor="svc:chat-bridge")],
    )
    await ch.insert("loom.read_receipts_private", [_receipt(7, namespace=mirror, **person)])
    # another namespace of the org is outside the scope
    await ch.insert("loom.read_receipts", [_receipt(8, namespace="elsewhere", **person)])
    end = T0 + timedelta(hours=1)
    cp = svc.seal(T0, end, 0, "", "")
    obs = await audit_markers.receipt_seal(T0, end, expected=0, ch=ch)
    cp = replace(cp, receipt_count=obs.count, receipts_digest=obs.digest)
    assert obs.count == 4
    removed = await ch.query_all(
        f"SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts WHERE minute(ts) = 5 "
        f"UNION ALL SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts_private"
    )
    deleted = await ledger_steps.delete_speaker_receipts(
        "acme", ["team", mirror], ["unmapped:u123"], ch=ch
    )
    assert deleted == 2
    marks = await _markers(ch)
    assert sorted(m["record_hash"] for m in marks) == sorted(r["h"] for r in removed)
    many = await audit_markers.receipt_stats_many([cp], ch=ch)
    verdict = chain.classify_window(cp, (0, svc.EMPTY_DIGEST), many[T0], {}, "ok")
    assert (verdict.state, verdict.removals) == ("verified", frozenset({"erased"}))


@needs_ch
@pytest.mark.asyncio
async def test_a_readers_erasure_marks_only_their_receipts(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5, user_id="u1"), _receipt(6, user_id="u2")])
    assert await ledger_steps.delete_read_receipts_by_user("acme", ["u1"], ch=ch) == 1
    marks = await _markers(ch)
    assert [m["record_ts"] for m in marks] == [T0 + timedelta(minutes=5)]


@needs_ch
@pytest.mark.asyncio
async def test_a_receipt_no_marker_names_stays_until_a_run_marks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check reads the receipts and the markers themselves: inserts that never write
    one receipt's marker leave both receipts in place after the slice's last attempt, and
    the retries write no second marker of the other. The step run again writes the slice's
    markers once more, a duplicate beside the one there, and deletes both."""
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5), _receipt(6)])
    execute = ch.execute

    async def _all_but_one(sql: str, params: Any = None, **kw: Any) -> int:
        if sql.startswith(f"INSERT INTO {chain.MARKERS}"):
            sql += " AND item_key != 'k6'"
        return await execute(sql, params, **kw)

    monkeypatch.setattr(ch, "execute", _all_but_one)
    with pytest.raises(removal_markers.MarkersShort, match="from 2026-12-01 09:30: 1$"):
        await ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch)
    left = await ch.query_all("SELECT count() AS n FROM loom.read_receipts")
    assert left == [{"n": 2}] and len(await _markers(ch)) == 1
    monkeypatch.setattr(ch, "execute", execute)
    assert await ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch) == 2
    marks = await _markers(ch)
    assert len(marks) == 3 and len({m["record_hash"] for m in marks}) == 2


def _landing(ch: KeptCH, minutes: int, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A receipt of the scope stamped `minutes` past T0 lands just after the slice's first
    marker insert, which began at `MARKING`; the inserts the step sends."""
    execute = ch.execute
    sent: list[str] = []

    async def _then_one_more(sql: str, params: Any = None, **kw: Any) -> int:
        written = await execute(sql, params, **kw)
        if sql.startswith(f"INSERT INTO {chain.MARKERS}"):
            sent.append(sql)
            if len(sent) == 1:
                await ch.insert("loom.read_receipts", [_receipt(minutes)])
        return written

    monkeypatch.setattr(ch, "execute", _then_one_more)
    return sent


@needs_ch
@pytest.mark.asyncio
async def test_a_receipt_written_during_the_replica_count_is_marked_before_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last slice includes a receipt stamped while its quorum was being chosen."""
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5)])
    query_one = ch.query_one
    now = T0 + timedelta(hours=1)
    monkeypatch.setattr(removal_markers, "_now", lambda: now)

    async def during_count(sql: str, params: Any = None, **kw: Any) -> Any:
        nonlocal now
        if sql == TOTAL_REPLICAS:
            await ch.insert("loom.read_receipts", [_receipt(90)])
            now = MARKING
        return await query_one(sql, params, **kw)

    monkeypatch.setattr(ch, "query_one", during_count)
    await ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch)
    assert await ch.query_all("SELECT count() AS n FROM loom.read_receipts") == [{"n": 0}]
    assert len({row["record_hash"] for row in await _markers(ch)}) == 2


@needs_ch
@pytest.mark.asyncio
async def test_a_receipt_stamped_after_the_slices_first_insert_lets_the_step_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader still active writes a receipt into the scope between the slice's insert
    and its check: stamped after the insert began, it lies in a window no seal holds yet,
    so the check leaves it, and the step deletes every receipt after one attempt."""
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5), _receipt(6)])
    sent = _landing(ch, 150, monkeypatch)
    assert await ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch) == 2
    assert len(sent) == 1 and len(await _markers(ch)) == 2
    assert await ch.query_all("SELECT count() AS n FROM loom.read_receipts") == [{"n": 0}]


@needs_ch
@pytest.mark.asyncio
async def test_a_receipt_landing_after_the_slices_insert_is_marked_by_the_next_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt stamped before the slice's first insert that an async insert lands after
    it is unmarked at the first check; the next attempt marks it alone, and the step
    deletes all three."""
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5), _receipt(6)])
    sent = _landing(ch, 30, monkeypatch)
    assert await ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch) == 2
    marks = await _markers(ch)
    assert len(sent) == 2 and len({m["record_hash"] for m in marks}) == len(marks) == 3
    assert await ch.query_all("SELECT count() AS n FROM loom.read_receipts") == [{"n": 0}]


@needs_ch
@pytest.mark.asyncio
async def test_expired_markers_advance_once_a_window_and_never_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "retention_read_receipts_days", 90)
    monkeypatch.setattr(settings, "retention_audit_log_days", 0)  # kept: never covered
    ch = _kept(tmp_path)
    await ch.insert(
        "loom.audit_checkpoints",
        [
            {"window_start": T0 + timedelta(hours=i), "window_end": T0 + timedelta(hours=i + 1)}
            for i in range(4)
        ],
    )
    # retention cuts at now - 90 days, and coverage leads it by a day
    now = T0 + timedelta(days=89, hours=2, minutes=30)
    coverage = await audit_markers.expiry_coverage(ch=ch)
    assert coverage == {"audit": None, "receipts": None}
    two = T0 + timedelta(hours=2)
    assert await audit_markers.write_expired(now, H, coverage, ch=ch) == {"receipts": two}
    coverage = await audit_markers.expiry_coverage(ch=ch)
    assert coverage == {"audit": None, "receipts": two}
    # the same pass again writes nothing; a window later it advances by one
    assert await audit_markers.write_expired(now, H, coverage, ch=ch) == {}
    later = now + timedelta(minutes=40)
    three = T0 + timedelta(hours=3)
    assert await audit_markers.write_expired(later, H, coverage, ch=ch) == {"receipts": three}
    assert (await audit_markers.expiry_coverage(ch=ch))["receipts"] == three
    # an earlier clock never moves coverage back
    assert (
        await audit_markers.write_expired(
            now - timedelta(hours=3), H, await audit_markers.expiry_coverage(ch=ch), ch=ch
        )
        == {}
    )
    assert (await audit_markers.expiry_coverage(ch=ch))["receipts"] == three


@needs_ch
@pytest.mark.asyncio
async def test_the_stream_starts_at_the_migrations_apply_time(tmp_path: Path) -> None:
    ch = _kept(tmp_path)
    assert await audit_markers.receipts_from(ch=ch) == APPLIED
    # recorded twice: the later row, the one a merge of the ledger keeps
    _applied(tmp_path, APPLIED + timedelta(minutes=5))
    assert await audit_markers.receipts_from(ch=ch) == APPLIED + timedelta(minutes=5)
    empty = KeptCH(tmp_path / "empty", *migration("000_migrations.sql"))
    assert await audit_markers.receipts_from(ch=empty) is None


@needs_ch
@pytest.mark.asyncio
async def test_a_scope_is_marked_a_slice_a_statement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each slice's markers are one insert, with its own deadline, and together they name
    every receipt the delete removes from the stream's start: under a bound of one
    receipt, the scope's three hours over three months are three slices, the last hour's
    two receipts one of them."""
    monkeypatch.setattr(removal_markers, "MARK_SLICE_MAX", 1)
    ch = _kept(tmp_path, applied=datetime(2026, 10, 1))
    sent: list[str] = []
    execute = ch.execute

    async def _execute(sql: str, params: Any = None, **kw: Any) -> int:
        sent.append(sql)
        return await execute(sql, params, **kw)

    ch.execute = _execute  # type: ignore[method-assign]
    await ch.insert(
        "loom.read_receipts",
        [_receipt(-60 * 24 * 20), _receipt(-60 * 24 * 40), _receipt(5), _receipt(6)],
    )
    hashes = await ch.query_all(f"SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts")
    assert await ledger_steps.delete_read_receipts_by_namespace("acme", "team", ch=ch) == 4
    assert len([s for s in sent if s.startswith("INSERT INTO loom.audit_removal_markers")]) == 3
    marks = await _markers(ch)
    assert sorted(m["record_hash"] for m in marks) == sorted(h["h"] for h in hashes)


@needs_ch
@pytest.mark.asyncio
async def test_an_org_deletion_marks_what_it_deletes_and_the_window_stays_verified(
    tmp_path: Path,
) -> None:
    ch = _kept(tmp_path)
    await ch.insert("loom.read_receipts", [_receipt(5, org="o2"), _receipt(6)])
    await ch.insert("loom.read_receipts_private", [_receipt(7, org="o2")])
    end = T0 + timedelta(hours=1)
    obs = await audit_markers.receipt_seal(T0, end, expected=0, ch=ch)
    cp = replace(svc.seal(T0, end, 0, "", ""), receipt_count=obs.count, receipts_digest=obs.digest)
    removed = await ch.query_all(
        f"SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts WHERE org = 'o2' "
        f"UNION ALL SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts_private"
    )
    for table in chain.RECEIPT_TABLES:
        await org_scope.delete_orgs(table, "MergeTree", ["o2"], wait_s=5, ch=ch)
    marks = await _markers(ch)
    assert sorted(m["record_hash"] for m in marks) == sorted(r["h"] for r in removed)
    assert {m["removal_id"] for m in marks} == {""}  # the org-less table holds no org name
    left = await ch.query_all("SELECT org FROM loom.read_receipts")
    assert [r["org"] for r in left] == ["acme"]
    many = await audit_markers.receipt_stats_many([cp], ch=ch)
    verdict = chain.classify_window(cp, (0, svc.EMPTY_DIGEST), many[T0], {}, "ok")
    assert (verdict.state, verdict.removals) == ("verified", frozenset({"erased"}))


async def _sealed_window(ch: KeptCH) -> svc.Checkpoint:
    """The checkpoint of the hour from T0, its receipts sealed as they stand."""
    end = T0 + timedelta(hours=1)
    obs = await audit_markers.receipt_seal(T0, end, expected=0, ch=ch)
    return replace(
        svc.seal(T0, end, 0, "", ""), receipt_count=obs.count, receipts_digest=obs.digest
    )


async def _recount(ch: KeptCH, cp: svc.Checkpoint) -> chain.Verdict:
    many = await audit_markers.receipt_stats_many([cp], ch=ch)
    return chain.classify_window(cp, (0, svc.EMPTY_DIGEST), many[T0], {}, "ok")


def _copy(minutes: int, uri: str, **kw: Any) -> dict[str, Any]:
    """A receipt of a source's copy at `uri`: fetched (`source_copy`, naming the source)
    unless `kw` says otherwise."""
    return _receipt(
        minutes,
        **{"kind": "source_copy", "item_key": uri, "operation": "knowledge.get", **kw},
    )


@needs_ch
@pytest.mark.asyncio
async def test_a_revocation_purge_marks_what_it_deletes_and_the_window_stays_verified(
    tmp_path: Path,
) -> None:
    """A revocation purge deletes a source's copies' receipts after their window was sealed,
    by address (a recalled document's receipt names no source) and by source id: its
    `revoked` markers, under the source's id and learned time, name exactly the receipts it
    deletes, and the window recounts as sealed, a lawful removal named `revoked`."""
    ch = _kept(tmp_path)
    recalled = {"kind": "document", "operation": "knowledge.search", "source_id": ""}
    await ch.insert(
        "loom.read_receipts",
        [_copy(5, "drive/a", **recalled), _copy(6, "drive/b", source_id="s-1"), _receipt(7)],
    )
    await ch.insert("loom.read_receipts_private", [_copy(8, "drive/c", source_id="s-1")])
    cp = await _sealed_window(ch)
    assert cp.receipt_count == 4
    removed = await ch.query_all(
        f"SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts WHERE minute(ts) != 7 "
        f"UNION ALL SELECT {chain.RECEIPT_HASH_SQL} AS h FROM loom.read_receipts_private"
    )
    await read_receipts.delete_for_addresses("acme", "team", ["drive/a"], mark=REVOKED, ch=ch)
    await read_receipts.delete_for_source("acme", "team", "s-1", mark=REVOKED, ch=ch)
    marks = await _markers(ch)
    assert sorted(m["record_hash"] for m in marks) == sorted(r["h"] for r in removed)
    assert {(m["reason"], m["removal_id"]) for m in marks} == {
        ("revoked", "s-1@2026-12-01T09:00:00")
    }
    left = await ch.query_all("SELECT item_key FROM loom.read_receipts")
    assert [r["item_key"] for r in left] == ["k7"]
    verdict = await _recount(ch, cp)
    assert (verdict.state, verdict.removals, verdict.breaks) == (
        "verified",
        frozenset({"revoked"}),
        (),
    )


@needs_ch
@pytest.mark.asyncio
async def test_a_receipt_deleted_with_no_marker_reads_as_a_deletion(tmp_path: Path) -> None:
    """A receipt removed from a sealed window by a statement that wrote no marker is a
    deletion, even beside one a revocation purge removed with its marker: a marker excuses
    only the receipt it names."""
    ch = _kept(tmp_path)
    await ch.insert(
        "loom.read_receipts", [_copy(5, "drive/a", source_id="s-1"), _receipt(6), _receipt(7)]
    )
    cp = await _sealed_window(ch)
    await read_receipts.delete_for_source("acme", "team", "s-1", mark=REVOKED, ch=ch)
    assert (await _recount(ch, cp)).state == "verified"
    await ch.execute(
        "DELETE FROM loom.read_receipts WHERE item_key = 'k6' SETTINGS lightweight_deletes_sync = 2"
    )
    verdict = await _recount(ch, cp)
    assert verdict.state == "deletion"
    assert [(b["stream"], b["sealed_count"], b["observed_count"]) for b in verdict.breaks] == [
        ("receipts", 3, 2)
    ]


@needs_ch
@pytest.mark.asyncio
async def test_a_retention_drop_reads_as_expired_and_drops_the_removal_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verifier's expired marker covers a window a day before retention drops it, and
    the removed receipts' markers there go: once the receipts' parts are dropped, the
    recount reads fewer records as lawful, and no window outside coverage loses a
    marker."""
    monkeypatch.setattr(settings, "retention_read_receipts_days", 30)
    monkeypatch.setattr(settings, "retention_audit_log_days", 0)
    ch = _kept(tmp_path)
    await ch.insert(
        "loom.read_receipts",
        [
            _receipt(5, user_id="u1"),
            _receipt(6),
            _receipt(7),
            _receipt(65, user_id="u1"),
            _receipt(70),
        ],
    )
    cps = []
    for i in range(2):
        ws = T0 + timedelta(hours=i)
        obs = await audit_markers.receipt_seal(ws, ws + timedelta(hours=1), expected=0, ch=ch)
        cps.append(
            replace(
                svc.seal(ws, ws + timedelta(hours=1), 0, "", ""),
                receipt_count=obs.count,
                receipts_digest=obs.digest,
            )
        )
    await ch.insert(
        "loom.audit_checkpoints",
        [{"window_start": cp.window_start, "window_end": cp.window_end} for cp in cps],
    )
    # a reader's erasure in both windows: each marker stays until coverage reaches its window
    assert await ledger_steps.delete_read_receipts_by_user("acme", ["u1"], ch=ch) == 2
    now = T0 + timedelta(days=29, hours=1, minutes=30)  # covers the first window only
    coverage = await audit_markers.expiry_coverage(ch=ch)
    through = (await audit_markers.write_expired(now, H, coverage, ch=ch))["receipts"]
    assert through == T0 + timedelta(hours=1)
    assert await audit_markers.drop_covered_removed(through, ch=ch) == 1
    erased = [m["record_ts"] for m in await _markers(ch) if m["reason"] == "erased"]
    assert erased == [T0 + timedelta(minutes=65)]
    # retention drops the first window's receipts, forced here by a TTL at its end
    await ch.execute("ALTER TABLE loom.read_receipts MODIFY SETTING ttl_only_drop_parts = 0")
    await ch.execute(
        "ALTER TABLE loom.read_receipts MODIFY TTL "
        "if(ts < toDateTime('2026-12-01 11:00:00', 'UTC'), ts, toDateTime('2100-01-01', 'UTC'))"
    )
    await ch.execute("OPTIMIZE TABLE loom.read_receipts FINAL")
    assert [r["n"] for r in await ch.query_all("SELECT count() AS n FROM loom.read_receipts")] == [
        1
    ]
    coverage = await audit_markers.expiry_coverage(ch=ch)
    many = await audit_markers.receipt_stats_many(cps, ch=ch)
    first, second = (
        chain.classify_window(cp, (0, svc.EMPTY_DIGEST), many[cp.window_start], coverage, "ok")
        for cp in cps
    )
    assert (first.state, first.removals) == ("verified", frozenset({"expired"}))
    assert (second.state, second.removals) == ("verified", frozenset({"erased"}))
