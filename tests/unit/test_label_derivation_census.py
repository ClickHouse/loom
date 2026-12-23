"""Every way content reaches a labelled or dependent table is accounted for: each op that
takes content computes a label per write or per entry, or is listed with the reason it
does not yet; each op listed in `DERIVES` that stores rows built from rows it read says
whether they carry those rows' labels; each statement that inserts into such a table,
its table named or listed in `_insert_sites.UNRESOLVED`, is listed with what labels or
carries its rows; and each background worker states how it treats labels
(`server.workers.derivation_census`). An op that takes no content and stores rows it
read is found by review, not by this test: `DERIVES` is its list.

A defect this fails on: a new op, worker or insert that stores content built from
restricted reads in the namespace itself, where readers without those namespaces are
served it.
"""

from __future__ import annotations

import ast
import importlib
import inspect
from collections.abc import Collection, Iterable, Mapping
from typing import Any, get_args

from pydantic import BaseModel

from server.core import label_scope
from server.operations.content import content_fields
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.workers import registry
from server.workers.derivation_census import DERIVATION_CENSUS
from tests.integration.label_store_cases import INGEST_CASES, STORE_CASES
from tests.unit._insert_sites import UNRESOLVED, server_sites, sites

CONTENT_TABLES = label_scope.LABELLED_TABLES | label_scope.DEPENDENT_TABLES

# (file, function) of each insert into a content table -> what labels or carries its rows:
# `op:<name>` for one op's write, `worker:<name>` for one worker's, `carry:<why>` for a
# rewrite or copy whose rows keep the label columns of the rows they replace, and
# `store:<why>` for the one insert of a table that ops and workers reach, whose rows
# take the label columns their caller computed. A statement at module level is listed
# under the name it is assigned to.
SITES: dict[tuple[str, str], str] = {
    ("server/identity/store/skills.py", "insert_rows"): (
        "store:the skill rows of skill.save, skill.delete and skill.decide; skill.save is "
        "listed in UNLABELLED, and the others rewrite a row they read with its columns"
    ),
    ("server/knowledge/store/chunks.py", "insert_chunks"): (
        "store:the chunks of a document write, each with its document row's label set"
    ),
    ("server/knowledge/store/chunks.py", "copy_revision"): (
        "carry:a move or a revision copy inserts a document's chunks again, columns kept"
    ),
    ("server/knowledge/store/chunks.py", "copy_revisions"): (
        "carry:a tag rewrite copies chunks to their document's new version, columns kept"
    ),
    ("server/knowledge/store/conversations.py", "append"): "op:conversation.append",
    ("server/knowledge/store/conversations.py", "insert_embedding"): (
        "store:the vector row of a stored turn, with the turn's label columns"
    ),
    ("server/knowledge/store/conversations.py", "_embedding_versions"): (
        "carry:a turn's vector rows again, with the turn's label columns"
    ),
    ("server/knowledge/store/conversations.py", "_reconcile_sql"): (
        "carry:the vector rows a turn lacks, built from the turn's row and its columns"
    ),
    ("server/knowledge/store/documents.py", "publish"): (
        "store:the document rows of every knowledge write: knowledge.upsert and "
        "knowledge.bulk_add label theirs, the ingest ops declare theirs, the others are "
        "listed in UNLABELLED"
    ),
    ("server/knowledge/store/reports.py", "insert_version"): "op:knowledge.reports.update",
    ("server/memory/app/reembed.py", "_rewrite_page"): (
        "carry:a re-embed rewrites a turn's vector rows with every other column, label "
        "columns included"
    ),
    ("server/workers/pg_publish_jobs.py", "insert"): (
        "carry:publishes the record rows a request committed to the Postgres authority, with "
        "the label columns it stored"
    ),
    ("server/memory/app/consolidate.py", "_vector"): (
        "carry:the vector row of a merged summary, with the summary row's label, the union "
        "of the merged rows' labels"
    ),
    ("server/memory/app/records.py", "restamp_records"): (
        "carry:a record's fields rewritten in place, with the record's label columns"
    ),
    ("server/memory/app/records.py", "write_record"): "op:memory.record.write",
    ("server/memory/app/records.py", "write_closed_record"): "op:memory.record.write",
    ("server/memory/app/working_memory.py", "_insert"): "op:working_memory.set",
    ("server/memory/store/inserts.py", "insert_memory_versions"): (
        "store:the memory rows of every memory write, each with the label its op computed "
        "or carried"
    ),
    ("server/memory/store/inserts.py", "insert_embedding_rows"): (
        "store:the vector rows of stored memories, each with its memory row's label set"
    ),
    ("server/memory/store/pg_shared.py", "insert_vectors"): (
        "carry:the shared tier's vector rows of a promoted memory, with its row's columns"
    ),
    ("server/memory/store/shared.py", "insert_shared_embedding"): (
        "carry:the shared tier's vector row of a promoted memory, with its row's columns"
    ),
    ("server/memory/store/pg_working_memory.py", "_LOCK"): (
        "store:a placeholder row that locks a new block's key, holding no content"
    ),
    ("server/memory/store/pg_working_memory.py", "_PUT"): (
        "store:a block's row under the authority, with the label its op computed"
    ),
    ("server/memory/store/pg_working_memory.py", "copy"): (
        "carry:the boot copy of every block, label columns included"
    ),
    ("server/memory/store/record_rewrites.py", "_RESTAMP"): (
        "carry:a record rewritten in place, with its label columns"
    ),
    ("server/memory/store/records.py", "_COPY_ACTIVE_RECORDS"): (
        "carry:active records copied with every column, label columns included"
    ),
    ("server/memory/store/refusals.py", "insert_content_rows"): (
        "store:the raw chunks of a memory write, with the memory row's label set"
    ),
    ("server/memory/store/session_briefs.py", "insert"): "op:session.brief_save",
    ("server/memory/store/session_briefs.py", "insert_committed"): "op:session.brief_save",
}

# Ops whose input carries content but which store no row of a labelled or dependent
# table, with why.
NOT_STORING: dict[str, str] = {
    "assistant.ask": "answers from reads and stores no row of a labelled table",
    "collection.create": "names a collection in its registry, an unlabelled table",
    "context.offload": "stores a blob in loom.context_blobs, an unlabelled table",
    "conversation.create": "opens a thread in loom.conversation_threads, an unlabelled table",
    "conversation.update": "renames a thread in loom.conversation_threads",
    "knowledge.corrections.close": "closes a correction in loom.corrections, unlabelled",
    "knowledge.legal_hold.get": "previews a hold; writes nothing",
    "knowledge.legal_hold.place": "stores a hold's targets, which name rows, no content",
    "knowledge.legal_hold.update": "stores a hold's targets, which name rows, no content",
    "knowledge.source.add": "registers a source and its rules, an unlabelled table",
    "knowledge.source.set_rules": "stores a source's rules, an unlabelled table",
    "knowledge.source.update": "stores a source's settings, an unlabelled table",
    "knowledge.suites.publish": "stores a regression suite, an unlabelled table",
    "namespace.guide_set": "stores the namespace guide, an unlabelled table",
    "namespace.register_category": "registers a category, an unlabelled table",
    "run.begin": "opens a run in the run tables, which hold no labelled row",
    "run.complete": "closes a run in the run tables",
    "run.intent": "records a run's intent in the run tables",
    "run.progress": "records a run's progress in the run tables",
    "task.create": "stores a task, an unlabelled table",
    "task.update": "stores a task, an unlabelled table",
}

# Ops that store content in a labelled table with no label computed from the writer's
# reads yet: each row is stored in the namespace itself. Shrinks as each one is labelled.
UNLABELLED: dict[str, str] = {
    "conversation.append": "stores a turn in the thread's namespace",
    "conversation.import": "stores imported turns in the thread's namespace",
    "conversation.save_message": "stores a turn in the thread's namespace",
    "knowledge.add": "stores a document in the namespace; knowledge.upsert labels it",
    "knowledge.ingest": "stores an upload's extraction in the namespace",
    "knowledge.reports.update": "stores a report's resolution under the report's own row",
    "knowledge.update_metadata": "rewrites a document's title and tags in place",
    "learnings.review": "stores an accepted learning as a memory in the namespace",
    "memory.amend": "rewrites a memory in place under its row's label",
    "memory.append_batch": "appends memories in the namespace",
    "memory.import_curated": "stores a curated file's memories in the namespace",
    "memory.import_evidence": "stores raw evidence and digests in the namespace",
    "memory.move": "moves a memory to a new key in the namespace",
    "memory.record.write": "stores a record in the namespace",
    "memory.set_from_messages": "stores extracted memories in the namespace",
    "memory.update": "revises a memory in the namespace",
    "memory.update_by_id": "revises a memory in the namespace",
    "namespace.restore": "restores a snapshot's memories in the namespace",
    "profile.set": "stores a profile section as a memory in the namespace",
    "question.answer": "stores the answer's decision record in the namespace",
    "session.brief_save": "stores a session brief in the namespace",
    "skill.save": "stores a skill in the namespace",
}

# Ops that take no content but store rows built from rows they read in a content table:
# `carries:` when each stored row keeps the labels of the rows it came from, `unlabelled:`
# when it is stored with no label yet.
DERIVES: dict[str, str] = {
    "memory.consolidate": "carries:a merged summary keeps the union of the merged rows' labels",
    "memory.consolidate_apply": (
        "carries:a summary is written as memory.consolidate writes it, with the union of the "
        "merged rows' labels"
    ),
    "memory.promote": (
        "carries:a row that carries a label or a removal is refused (labelled_row), so the "
        "shared copy names nothing its row did not"
    ),
    "memory.copy_to": "unlabelled:copies a memory into another namespace with no label",
    "memory.copy_rule.run": (
        "unlabelled:copies a rule's source memories into its namespace with no label"
    ),
    "memory.cross_promote": "unlabelled:copies a memory into another namespace with no label",
    "procedure.fork": "unlabelled:adopts a procedure from another namespace with no label",
}


def _unlisted(found: Iterable[tuple[str, str]], listed: Mapping[tuple[str, str], str]) -> list[str]:
    return [
        f"{rel}: {where or '<module>'} inserts into a content table"
        for rel, where in sorted(set(found) - set(listed))
    ]


def _server_sites() -> set[tuple[str, str]]:
    found, unresolved = server_sites(CONTENT_TABLES)
    assert unresolved == set(), "list each client insert of an unnamed table in UNRESOLVED"
    return found


def _marked(name: str) -> bool:
    op = OPERATIONS_BY_NAME[name]
    return op.stores_content or op.ingest


def _census_gaps(workers: Collection[str], census: Mapping[str, tuple[str, str]]) -> list[str]:
    missing = [
        f"worker {w} has no row in DERIVATION_CENSUS" for w in sorted(set(workers) - set(census))
    ]
    gone = [
        f"DERIVATION_CENSUS names {w}, which is no worker"
        for w in sorted(set(census) - set(workers))
    ]
    return missing + gone


def test_every_insert_into_a_content_table_is_listed() -> None:
    found = _server_sites()
    assert _unlisted(found, SITES) == []
    assert sorted(set(SITES) - found) == [], "a listed site no longer inserts"
    for where, why in SITES.items():
        kind, _, rest = why.partition(":")
        assert kind in {"op", "worker", "carry", "store"} and rest.strip(), where


def test_an_unlisted_insert_fails_with_its_file_and_function() -> None:
    source = (
        "TABLE = 'loom.memory'\n"
        "async def handle_new_write(ch, row):\n"
        "    await ch.insert(TABLE, [row])\n"
        "SQL = f'INSERT INTO {TABLE} (org) VALUES (1)'\n"
    )
    found, _ = sites(source, "server/memory/app/new_write.py", CONTENT_TABLES)
    assert _unlisted(found, SITES) == [
        "server/memory/app/new_write.py: SQL inserts into a content table",
        "server/memory/app/new_write.py: handle_new_write inserts into a content table",
    ]


def test_an_insert_whose_table_is_not_named_is_listed_with_its_tables() -> None:
    """A client insert of a table passed in a variable counts for the tables `UNRESOLVED`
    lists for it; one not listed fails, and a listed one that is gone fails too."""
    _, every = server_sites(CONTENT_TABLES, unresolved={})
    assert sorted(every - set(UNRESOLVED)) == []
    assert sorted(set(UNRESOLVED) - every) == [], "an UNRESOLVED site no longer inserts"
    assert all(why for _, why in UNRESOLVED.values())
    source = "async def write_rows(ch, table, rows):\n    await ch.insert(table, rows)\n"
    _, unknown = sites(source, "server/memory/app/new_write.py", CONTENT_TABLES)
    assert unknown == {("server/memory/app/new_write.py", "write_rows")}


def test_each_listed_op_site_names_a_marked_or_unlabelled_op() -> None:
    for where, why in SITES.items():
        kind, _, name = why.partition(":")
        if kind == "op":
            assert name in OPERATIONS_BY_NAME, where
            assert _marked(name) or name in UNLABELLED, f"{where}: {name}"
        elif kind == "worker":
            assert DERIVATION_CENSUS[name][0] != "no_content", where


def test_every_op_that_takes_content_is_marked_or_listed() -> None:
    missing = [
        op.name
        for op in ALL_OPERATIONS
        if not op.read_only
        and content_fields(op.input_model)
        and not (op.stores_content or op.ingest)
        and op.name not in NOT_STORING
        and op.name not in UNLABELLED
    ]
    assert missing == [], "mark stores_content or ingest, or list the op with its reason"
    listed = {**NOT_STORING, **UNLABELLED, **DERIVES}
    assert all(why for why in listed.values())
    assert len(listed) == len(NOT_STORING) + len(UNLABELLED) + len(DERIVES), "listed twice"
    assert not [n for n in listed if n not in OPERATIONS_BY_NAME or _marked(n)]


def test_each_op_that_stores_rows_it_read_says_what_labels_them() -> None:
    """An op that takes no content and stores rows built from rows it read is invisible to
    the content check above: `DERIVES` lists it with whether the stored rows carry the
    labels of the rows they came from or are stored unlabelled."""
    for name, why in DERIVES.items():
        op = OPERATIONS_BY_NAME[name]
        assert not op.read_only and not content_fields(op.input_model), name
        kind, _, rest = why.partition(":")
        assert kind in {"carries", "unlabelled"} and rest.strip(), name


def test_an_op_sets_at_most_one_mark() -> None:
    assert [op.name for op in ALL_OPERATIONS if op.stores_content and op.ingest] == []


def test_each_marked_op_takes_the_label_fields_and_answers_label_checked() -> None:
    for op in ALL_OPERATIONS:
        if not (op.stores_content or op.ingest):
            continue
        fields = set(op.input_model.model_fields)
        entries = op.input_model.model_fields.get("entries")
        for item in _models(entries.annotation) if entries is not None else ():
            fields |= set(item.model_fields)
        assert "labels" in fields, op.name
        if op.stores_content:
            assert "label_checked" in _answer_fields(op.output_model), op.name


def _answer_fields(model: type[BaseModel]) -> set[str]:
    """The fields of an answer and of each row its lists hold."""
    out = set(model.model_fields)
    for f in model.model_fields.values():
        out |= {name for row in _models(f.annotation) for name in row.model_fields}
    return out


def _models(annotation: Any) -> list[type[BaseModel]]:
    """The models an annotation names, through lists and optionals."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [m for arg in get_args(annotation) for m in _models(arg)]


def test_every_worker_has_one_census_row() -> None:
    assert _census_gaps({w.name for w in registry._WORKERS}, DERIVATION_CENSUS) == []
    assert all(rule and why for rule, why in DERIVATION_CENSUS.values())


def test_a_worker_missing_from_the_census_fails() -> None:
    workers = {*(w.name for w in registry._WORKERS), "synthetic_writer"}
    assert _census_gaps(workers, DERIVATION_CENSUS) == [
        "worker synthetic_writer has no row in DERIVATION_CENSUS"
    ]


def test_the_integration_cases_cover_each_marked_op() -> None:
    assert set(STORE_CASES) == {op.name for op in ALL_OPERATIONS if op.stores_content}
    assert set(INGEST_CASES) == {op.name for op in ALL_OPERATIONS if op.ingest}


def test_an_ingest_op_of_a_source_reads_its_derived_flag() -> None:
    """An ingest op that names a source declares each item through
    `labels.source_entry_declaration`, which refuses an undeclared item of a derived
    source."""
    for op in ALL_OPERATIONS:
        if not op.ingest or "name" not in op.input_model.model_fields:
            continue
        module = importlib.import_module(op.handler.__module__)
        calls = {
            node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            for node in ast.walk(ast.parse(inspect.getsource(module)))
            if isinstance(node, ast.Call)
        }
        assert "source_entry_declaration" in calls, op.name
