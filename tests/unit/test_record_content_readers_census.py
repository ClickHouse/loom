"""Every reader of a typed record's content says how it treats a `high` memory's record.

A record written for a memory holds the fields that memory's row holds, and no record
table stores the row's sensitivity. So each function under `server/` that reads a record's
content is listed here with what it does with the record of a memory whose row is `high`,
and a reader added without a row fails the census. Two scans find them:

- the statements: every string of a statement, or column list of one, that names a content
  column of the record tables (`CONTENT_COLUMNS`), by the function or module constant that
  holds it (`STATEMENTS`);
- the readers: a statement of the record store hands its rows to whoever calls the store
  function that runs it, so every function outside the store package that names such a
  function is listed too (`READERS`).

The typed field rows (`loom.memory_record_fields` and a Postgres head's field rows) are
outside the census. Their value columns are named by the statements that match or link a
record by one field (a query's predicate, a link's id, a stated status) and by the writes
that carry a field to the next record, and other tables name columns alike; a read that
serves a record's fields whole reads a content column above."""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The columns that hold a record's content: its JSON, and the two values a conflict row
# quotes of its records.
CONTENT_COLUMNS = ("record_json", "prior_value", "incoming_value")
_NAMED = re.compile(r"\b(?:{})\b".format("|".join(CONTENT_COLUMNS)))
# The store package: a function of it returns the rows it read to the function that
# called it, which is the reader.
STORE = "server/memory/store/"
# What marks a file that can name a function of the store package.
_NAMES_THE_STORE = ("memory.store", "memory import store")

# What a reader does with the record of a memory whose row is `high`.
# No record read serves it: the read asks `record_query.hidden_records`, or under Postgres
# tests the writer's row in its own statement (`pg_records._unread`).
HIDDEN = "left out by hidden_records"
# A statement of the store: its rows go to the store function's callers, each in READERS.
CALLERS = "judged by each reader of the store function"
# A decision reader that tests the row's sensitivity itself (`CHECKS` names where) and
# serves a `high` decision with no field of its record.
OWN_CHECK = "blanked by the reader's own check"
# A write path, a worker or a check: it reads the record to write, close, copy, publish or
# lock it, or to decide by a field of it, and returns none of its content to a request.
SERVES_NOTHING = "read by a write path that serves nothing"
# An erasure, a redaction, a purge or an operator's move: it reads the record to delete or
# scrub it, or to carry it whole.
ON_PURPOSE = "read on purpose by an erasure, a redaction or a move"
# Not the record of a memory: no memory row is there to be `high`.
NO_ROW = "has no memory row"
# A reader that serves fields of a decision's record, or of another kind's, by its own
# rules: it tests no sensitivity of the row the record was written for. The comment above
# each row says what the reader serves and where.
BY_ITS_OWN_RULES = "serves a decision's record by its own rules"

_APP = "server/memory/app/"

# Each statement that names a content column, by `file::owner` (the function, or the module
# constant, that holds its text), with its treatment.
STATEMENTS: dict[str, str] = {
    # An operator's move of an org: whether a decision record or conflict names a person.
    "server/cli/instance_absorb.py::_check_rename": ON_PURPOSE,
    # memory.record.history, and memory.record.query's hydration, whose scan leaves the
    # hidden records out of its match before it (`records._matching`).
    _APP + "records.py::_records_by_ids": HIDDEN,
    # The records with no key that memory.record.query serves under Postgres.
    _APP + "records.py::_ANONYMOUS_RECORDS": NO_ROW,
    _APP + "records.py::handle_memory_record_conflicts": HIDDEN,
    _APP + "retrieval/side_legs.py::_search_memory_records": HIDDEN,
    # The orphaned purge's predicate: a key and a time, by two fields of the record.
    STORE + "decision_orphans.py::_UNGOVERNED": SERVES_NOTHING,
    # A decision proposal, stored in its own table until a reviewer accepts it.
    STORE + "decision_proposals.py::COLUMNS": NO_ROW,
    # A speaker's erasure: the decision records that name the person.
    STORE + "decision_purge.py::_HOLDS_PERSON": ON_PURPOSE,
    STORE + "decision_purge.py::_UNREAD_HOLDS_PERSON": ON_PURPOSE,
    STORE + "decision_purge.py::_unsettled_records": ON_PURPOSE,
    STORE + "decision_purge.py::records_holding": ON_PURPOSE,
    # The Postgres heads: the column lists every head statement is built from, and the
    # reads of a key's, a writer's and a kind's heads.
    STORE + "pg_records.py::_PRIOR_HALF": CALLERS,
    STORE + "pg_records.py::_HEAD": CALLERS,
    STORE + "pg_records.py::writer_heads": CALLERS,
    STORE + "pg_records.py::head": CALLERS,
    STORE + "pg_records.py::scoped_heads": CALLERS,
    STORE + "pg_records.py::writer_records": CALLERS,
    STORE + "pg_records.py::live_writer_head": CALLERS,
    STORE + "pg_records.py::kind_heads": CALLERS,
    STORE + "pg_records.py::heads_of_pairs": CALLERS,
    # memory.record.query's hydration under Postgres.
    STORE + "pg_records.py::heads_by_ids": HIDDEN,
    # memory.record.query with a time field.
    STORE + "record_query.py::_AS_OF_SOURCE": CALLERS,
    STORE + "record_query.py::_ROWS_AT_K": CALLERS,
    STORE + "record_query.py::_build_record_query_at": CALLERS,
    # A copy of a record under a new stamp, inserted by its own SELECT.
    STORE + "record_rewrites.py::_RESTAMP": SERVES_NOTHING,
    STORE + "records.py::_COPY_ACTIVE_RECORDS": SERVES_NOTHING,
    # The reads of a kind's records: a decision's, a requirement's, a hypothesis's, an
    # experiment's, and the record a link or a record write finds at a key.
    STORE + "records.py::_live_writer_record": CALLERS,
    STORE + "records.py::_active_record_row": CALLERS,
    STORE + "records.py::_ACTIVE_KIND_RECORDS": CALLERS,
    STORE + "records.py::_KIND_RECORD_HISTORY": CALLERS,
    STORE + "records.py::_ACTIVE_DECISION_RECORDS": CALLERS,
    STORE + "records.py::_DECISION_RECORD_VERSIONS": CALLERS,
    STORE + "records.py::_DECISION_HISTORY_VERSIONS": CALLERS,
    STORE + "records.py::_DECISION_RECORD_HISTORY": CALLERS,
    STORE + "records.py::_SCOPED_RECORD_ROWS": CALLERS,
    STORE + "records.py::_ACTIVE_RECORDS_OF_KEY": CALLERS,
    STORE + "records.py::_KEY_RECORDS": CALLERS,
    # The copy of the record heads between the Postgres authority and ClickHouse.
    STORE + "records_copy.py::_COPIED_RECORD": SERVES_NOTHING,
    STORE + "records_copy.py::_HEAD_TEXT": SERVES_NOTHING,
    # The kind records of a key's writer, as memory.redact and the narrowing read them.
    STORE + "redaction.py::kind_records": CALLERS,
}

# Each function outside the store package that names a store function whose statement is
# `CALLERS`, by `file::function`, with its treatment.
READERS: dict[str, str] = {
    # memory.chain: the status a hypothesis's writer stated, when and by whom.
    _APP + "chain.py::_assessments": BY_ITS_OWN_RULES,
    # code.draft_doc's decisions of a scope.
    _APP + "code_plane_reads.py::_decisions_in_scope": OWN_CHECK,
    # memory.redact: the records of the versions it redacts.
    _APP + "curation.py::_purge_kind_records": ON_PURPOSE,
    # The decision rows of run.get, the linked runs of code.why, code.catch_up and
    # code.review_brief, decision.precedents, memory.chain's seed decision and a context
    # pack's decision lines: every field of the active record.
    _APP + "decision.py::_decision_records": BY_ITS_OWN_RULES,
    # decision.record and decision.outcome: the record the write revises.
    _APP + "decision.py::_recorded_at": SERVES_NOTHING,
    _APP + "decision.py::_revision": SERVES_NOTHING,
    _APP + "decision.py::_write_decision": SERVES_NOTHING,
    _APP + "decision.py::_write_history": SERVES_NOTHING,
    _APP + "decision.py::handle_decision_outcome": SERVES_NOTHING,
    # The answer views of a question: the record version each answer wrote.
    _APP + "decision.py::decision_versions": BY_ITS_OWN_RULES,
    # The maker backfill, the extractor's retirement and its cascade.
    _APP + "decision_backfill.py::_rewrite": SERVES_NOTHING,
    _APP + "decision_current.py::held_versions_by_key": SERVES_NOTHING,
    _APP + "decision_current.py::retire_versions": SERVES_NOTHING,
    # The decision ends of a page: a title.
    _APP + "decision_ends.py::_of_namespace": OWN_CHECK,
    # The extractor: the keys a person deleted and its own records, which it reconciles.
    _APP + "decision_extract.py::_deleted_by_person": SERVES_NOTHING,
    _APP + "decision_extract.py::_own_records": SERVES_NOTHING,
    _APP + "decision_extract.py::_reconcile": SERVES_NOTHING,
    # The extraction prompt's support check: the text fields a document stated of each of
    # the extractor's decisions, sent to the extraction model.
    _APP + "decision_extract.py::_stated_texts": BY_ITS_OWN_RULES,
    _APP + "decision_governing.py::reassign": SERVES_NOTHING,
    # memory.chain's version nodes and the decision history's current versions.
    _APP + "decision_history.py::_active_records": OWN_CHECK,
    _APP + "decision_lineage.py::other_writer": SERVES_NOTHING,
    # The lineage classifier: the decisions a placement search found and the one read
    # again under its lease, whose text fields go to the classifying model.
    _APP + "decision_lineage_write.py::_found_in": BY_ITS_OWN_RULES,
    _APP + "decision_lineage_write.py::_reread": BY_ITS_OWN_RULES,
    # A per-item decision's governing item, which says who may read it.
    _APP + "decision_mirror.py::Admission.admit": SERVES_NOTHING,
    _APP + "decision_mirror.py::_held": SERVES_NOTHING,
    _APP + "decision_narrowing.py::_edits": SERVES_NOTHING,
    _APP + "decision_narrowing.py::_key_free": SERVES_NOTHING,
    _APP + "decision_narrowing.py::_records": SERVES_NOTHING,
    _APP + "decision_narrowing.py::_stated_unlanded": SERVES_NOTHING,
    # The owner names of a namespace's decision counts, as each oldest decision quotes one.
    _APP + "decision_owners.py::_quoted_owners": BY_ITS_OWN_RULES,
    # The orphaned and privacy purges of the extractor's decisions.
    _APP + "decision_purge.py::_clean": ON_PURPOSE,
    _APP + "decision_purge.py::_held_ids": ON_PURPOSE,
    # decision.review: the record a review reads and rewrites.
    _APP + "decision_review.py::_active_record": OWN_CHECK,
    _APP + "decision_review.py::_live_writer": OWN_CHECK,
    _APP + "decision_review_rights.py::records_by_id": SERVES_NOTHING,
    # A deployment's decision strata: the people fields of the mined decisions it samples.
    _APP + "decision_sample.py::_active": BY_ITS_OWN_RULES,
    _APP + "decision_scope_keys.py::recorded_key": SERVES_NOTHING,
    _APP + "decision_scope_keys.py::revised_keys": SERVES_NOTHING,
    # A document's decision marks and its Rests on lists (`reader_view`): the text, the
    # people fields and the revision of each decision a document governs or cites.
    _APP + "decision_targets.py::_namespace_view": BY_ITS_OWN_RULES,
    _APP + "decision_targets.py::_read": BY_ITS_OWN_RULES,
    _APP + "decision_trust.py::_active_ids": SERVES_NOTHING,
    # A decision's trust fields: its people fields.
    _APP + "decision_trust.py::_records_round": OWN_CHECK,
    # The version reader, which the decision history serves and the cascade, the narrowing,
    # the re-derivation and a speaker's erasure write from.
    _APP + "decision_versions_read.py::_page": OWN_CHECK,
    _APP + "kind_status.py::_pass": SERVES_NOTHING,
    # A record write: the pair it folds onto, whose values its `fold` quotes only while
    # the pair's writer's row is not `high`.
    _APP + "labels.py::record_pair": SERVES_NOTHING,
    _APP + "past_time_records.py::query_at": HIDDEN,
    # The publication of record rows to ClickHouse.
    _APP + "pg_delivery.py::_publish": SERVES_NOTHING,
    # The pull request extraction prompt: the statements of the team decisions the pull
    # request's linked runs recorded, sent to the extraction model.
    _APP + "pr_decision_extract.py::_run_decisions": BY_ITS_OWN_RULES,
    _APP + "record_publish.py::retire": SERVES_NOTHING,
    _APP + "record_publish.py::send": SERVES_NOTHING,
    _APP + "records.py::_all_delivered": SERVES_NOTHING,
    _APP + "records.py::_write_in_postgres": SERVES_NOTHING,
    _APP + "records.py::copy_records": SERVES_NOTHING,
    _APP + "records.py::restamp_records": SERVES_NOTHING,
    # The record a link names: a finding's title in a links read, of any schema.
    _APP + "records.py::target_records": BY_ITS_OWN_RULES,
    # The copy of the record heads between the stores, at boot and after a restore.
    _APP + "records_boot.py::_relabel": SERVES_NOTHING,
    _APP + "records_boot.py::heads_step": SERVES_NOTHING,
    _APP + "records_boot.py::reconcile_after_restore": SERVES_NOTHING,
    # A review queue row: its outcome, category, scenario and people fields.
    _APP + "review_queue.py::_statement_parts": OWN_CHECK,
    # A speaker's erasure of the decisions that name the person.
    _APP + "speaker_decisions.py::_by_namespace": ON_PURPOSE,
    _APP + "speaker_decisions.py::scrub_versions": ON_PURPOSE,
}

# The function that holds the sensitivity test of each `OWN_CHECK` reader.
CHECKS: dict[str, str] = {
    _APP + "code_plane_reads.py::_decisions_in_scope": (
        "server/memory/domain/pr_block_select.py::private_reason"
    ),
    _APP + "decision_ends.py::_of_namespace": _APP + "decision_ends.py::_of_namespace",
    _APP + "decision_history.py::_active_records": _APP + "chain.py::_version_row",
    _APP + "decision_review.py::_active_record": _APP + "decision_review.py::_answer",
    _APP + "decision_review.py::_live_writer": _APP + "decision_review.py::_answer",
    _APP + "decision_trust.py::_records_round": _APP + "decision_trust.py::_value_withheld",
    _APP + "decision_versions_read.py::_page": _APP + "decision_history.py::_served_in",
    _APP + "review_queue.py::_statement_parts": _APP + "review_queue.py::_Kept.high",
}

# Where a reader that leaves the record out asks: the check, the filter of a read's rows
# by it, and the term the Postgres hydration tests in its own statement.
_HIDES = frozenset(
    {
        STORE + "record_query.py::hidden_records",
        STORE + "record_query.py::unhidden",
        STORE + "pg_records.py::_unread",
    }
)


def _docstring(node: ast.AST) -> ast.AST | None:
    """The docstring expression of a module, class or function, which names no statement."""
    body = getattr(node, "body", None)
    if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        return body[0] if isinstance(body[0].value.value, str) else None
    return None


def _walk(node: ast.AST) -> Iterator[ast.AST]:
    """`node` and every node under it, but for the docstrings."""
    skipped = _docstring(node)
    yield node
    for child in ast.iter_child_nodes(node):
        if child is not skipped:
            yield from _walk(child)


def _scopes(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    """Each top-level statement of a module under the name that owns it: a function, a
    method as `Class.method`, an assigned constant, or `<module>` for any other."""
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for member in node.body:
                named = isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
                yield (f"{node.name}.{member.name}" if named else node.name), member
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            yield (target.id if isinstance(target, ast.Name) else "<module>"), node
        elif node is not _docstring(tree):
            yield "<module>", node


@functools.cache
def _trees() -> dict[str, ast.Module]:
    """The parsed files under server/ that name a content column or the store package."""
    words = (*CONTENT_COLUMNS, *_NAMES_THE_STORE)
    trees = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if any(word in text for word in words):
            trees[str(path.relative_to(ROOT))] = ast.parse(text)
    return trees


def _names_content(scope: ast.AST) -> bool:
    """Whether a string of `scope` names a content column: inside a longer text, as a
    statement does, or alone in a tuple or list a module constant is assigned, as a column
    list does. A column name alone anywhere else is a key of a row already read."""
    value = getattr(scope, "value", None)
    column_list = isinstance(scope, (ast.Assign, ast.AnnAssign)) and isinstance(
        value, (ast.Tuple, ast.List)
    )
    for node in _walk(scope):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            alone = node.value.strip() in CONTENT_COLUMNS
            if _NAMED.search(node.value) and (column_list or not alone):
                return True
    return False


@functools.cache
def statement_owners() -> frozenset[str]:
    """`file::owner` of each scope under server/ whose strings name a content column."""
    return frozenset(
        f"{rel}::{owner}"
        for rel, tree in _trees().items()
        for owner, scope in _scopes(tree)
        if _names_content(scope)
    )


def _module(rel: str) -> str:
    """The dotted name of the module a file under the repository is."""
    return rel.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def _file(module: str) -> str | None:
    """The file of a dotted module name, None when it names no module here."""
    base = module.replace(".", "/")
    for rel in (f"{base}.py", f"{base}/__init__.py"):
        if (ROOT / rel).is_file():
            return rel
    return None


@functools.cache
def _bound(rel: str) -> dict[str, str]:
    """What each name a file binds stands for, as a dotted name: an import at any depth of
    the file, or a function, class or constant of the module itself."""
    tree = _trees().get(rel) or ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    module = _module(rel)
    bound = {owner.split(".")[0]: f"{module}.{owner.split('.')[0]}" for owner, _ in _scopes(tree)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                first = alias.name.split(".")[0]
                bound[alias.asname or first] = alias.name if alias.asname else first
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return bound


def _function(dotted: str) -> str | None:
    """`file::name` of the module-level name a dotted name stands for, following a name a
    package's `__init__` binds to the module that defines it; None when it is none."""
    for _ in range(4):
        module, _, name = dotted.rpartition(".")
        rel = _file(module)
        if rel is None or _file(dotted) is not None:
            return None
        onward = _bound(rel).get(name)
        if onward is None or onward == dotted:
            return f"{rel}::{name}" if onward else None
        dotted = onward
    return None


def _dotted(node: ast.AST) -> str | None:
    """A name or attribute chain as dotted text."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (base := _dotted(node.value)) is not None:
        return f"{base}.{node.attr}"
    return None


def _named(rel: str, scope: ast.AST) -> set[str]:
    """`file::name` of each module-level name the names and attribute chains of `scope`
    stand for."""
    bound = _bound(rel)
    found = set()
    for node in _walk(scope):
        dotted = _dotted(node) if isinstance(node, (ast.Name, ast.Attribute)) else None
        first, _, rest = (dotted or "").partition(".")
        if first in bound:
            target = _function(bound[first] + (f".{rest}" if rest else ""))
            if target is not None:
                found.add(target)
    return found


def store_readers(seeds: frozenset[str] | None = None) -> frozenset[str]:
    """`file::name` of every function and constant of the store package that reaches one
    of `seeds` (the `CALLERS` statements when not given), through any chain of names
    inside the package: the functions that hand a record's content to their callers."""
    if seeds is None:
        seeds = frozenset(owner for owner, treated in STATEMENTS.items() if treated == CALLERS)
    scopes = [
        (f"{rel}::{owner}", _named(rel, scope))
        for rel, tree in _trees().items()
        if rel.startswith(STORE)
        for owner, scope in _scopes(tree)
    ]
    readers = set(seeds)
    grown = True
    while grown:
        grown = False
        for name, named in scopes:
            if name not in readers and named & readers:
                readers.add(name)
                grown = True
    return frozenset(readers)


def outside_readers(seeds: frozenset[str] | None = None) -> dict[str, set[str]]:
    """Each function outside the store package that names a store reader, by
    `file::function`, with the readers it names."""
    readers = store_readers(seeds)
    found: dict[str, set[str]] = {}
    for rel, tree in _trees().items():
        if rel.startswith(STORE):
            continue
        for owner, scope in _scopes(tree):
            if named := _named(rel, scope) & readers:
                found.setdefault(f"{rel}::{owner}", set()).update(named)
    return found


def _scope(site: str) -> ast.AST | None:
    """The scope `file::owner` names, None when the file holds none."""
    rel, _, owner = site.partition("::")
    tree = _trees().get(rel) or ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    return next((scope for name, scope in _scopes(tree) if name == owner), None)


def _reaches_the_check(site: str) -> bool:
    """Whether `site`, or a function of its own module it names in any chain, names
    `hidden_records` or the Postgres term (`_HIDES`)."""
    rel = site.partition("::")[0]
    seen: set[str] = set()
    todo = [site]
    while todo:
        at = todo.pop()
        scope = _scope(at)
        if at in seen or scope is None:
            continue
        seen.add(at)
        named = _named(rel, scope)
        if named & _HIDES:
            return True
        todo += [name for name in named if name.startswith(f"{rel}::")]
    return False


def test_every_statement_that_names_record_content_is_listed() -> None:
    """Fails when a statement under server/ names `record_json`, `prior_value` or
    `incoming_value` and `STATEMENTS` holds no row for the function or constant that
    holds it, so a read of record content is added with no word on a `high` memory's
    record; or when a row names a statement that is gone."""
    found = statement_owners()
    assert sorted(found - set(STATEMENTS)) == [], "list each with its treatment in STATEMENTS"
    assert sorted(set(STATEMENTS) - found) == [], "drop the rows of statements that are gone"


def test_every_reader_of_a_store_statement_is_listed() -> None:
    """Fails when a function outside the store package names a store function that hands
    it a record's content and `READERS` holds no row for it, so a reader of a decision's
    record is added unlisted; or when a row names a reader that is gone."""
    found = set(outside_readers())
    assert sorted(found - set(READERS)) == [], "list each with its treatment in READERS"
    assert sorted(set(READERS) - found) == [], "drop the rows of readers that are gone"


def test_each_row_takes_a_treatment_of_its_table() -> None:
    """Fails when a statement outside the store is left to its callers, which the scan of
    readers does not follow, or when a reader is left to callers of its own."""
    of_statements = {HIDDEN, CALLERS, SERVES_NOTHING, ON_PURPOSE, NO_ROW}
    of_readers = {HIDDEN, OWN_CHECK, SERVES_NOTHING, ON_PURPOSE, BY_ITS_OWN_RULES}
    assert {t for t in STATEMENTS.values() if t not in of_statements} == set()
    assert {t for t in READERS.values() if t not in of_readers} == set()
    left = [s for s, t in STATEMENTS.items() if t == CALLERS and not s.startswith(STORE)]
    assert left == []


def test_a_read_that_leaves_the_record_out_asks_the_check() -> None:
    """Fails when a row says a record read leaves out the record of a `high` memory while
    neither the reader, nor a function of its module it names, nor the store function it
    reads through asks `record_query.hidden_records` or tests the writer's row in its
    Postgres statement: the row would claim a check the read no longer makes."""
    readers = outside_readers()
    hidden = [s for s, t in {**STATEMENTS, **READERS}.items() if t == HIDDEN]
    assert hidden, "the record reads are listed"
    unchecked = [
        site
        for site in hidden
        if not any(_reaches_the_check(start) for start in (site, *readers.get(site, ())))
    ]
    assert unchecked == []


def test_each_reader_with_a_check_of_its_own_names_where_it_is() -> None:
    """Fails when a reader listed as blanking a `high` decision names no function that
    holds its test, or names one that is gone or reads no sensitivity: a check that was
    removed would leave the row standing."""
    assert {s for s, t in READERS.items() if t == OWN_CHECK} == set(CHECKS)
    for check in sorted(set(CHECKS.values())):
        scope = _scope(check)
        assert scope is not None, check
        text = ast.unparse(scope)
        assert "sensitivity" in text or "high" in text, check


def test_the_scan_tells_a_statement_from_the_key_of_a_row() -> None:
    """A statement's text and a column list count as a read of record content; a column
    name alone, as a key of a row already read or a keyword of a call, does not, and
    neither does a docstring. Fails when the scan would list every function that touches
    a row a reader handed it, or miss a statement built from a column list."""

    def counted(source: str) -> list[str]:
        return [owner for owner, scope in _scopes(ast.parse(source)) if _names_content(scope)]

    assert counted('Q = "SELECT record_json FROM loom.memory_records"') == ["Q"]
    assert counted('COLUMNS = ("record_id", "record_json")') == ["COLUMNS"]
    assert counted('def read():\n    return f"SELECT {x}, prior_value FROM t"') == ["read"]
    assert counted('def use(row):\n    return row["record_json"]') == []
    assert counted('def doc():\n    """Reads record_json of a row."""') == []
