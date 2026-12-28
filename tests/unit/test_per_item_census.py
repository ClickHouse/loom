"""`server/operations/per_item_census.py`: every surface that can serve per-item content
is classified under one rule, and each keeps to it.

The ops come from the registry, the views from `schemas/schema.sql`, and the reads
earlier clients make on their own from `tests/fixtures/previous_release.json`, which
`make previous-release` reads from the newest release tag's tree and from every build of
the plugin below its entry. A census that an op without a class leaves complete, a view
left unclassified or one that emits rows through a row policy without the predicate, a
webhook that announces a labelled row, a surface that names no function keeping its rule,
and an earlier automatic read that can serve a labelled row and is not on the
earlier-client list each fail. The code, namespace check and tracker reads on that list
serve an earlier client no labelled row, its own included, and no count
(`OWN_ROWS_UNREAD`). The scope the primer's profile binds is checked in
`test_per_item_scope.py`, and the client commands' reads against their sources in
`test_publication_commands.py`."""

from __future__ import annotations

import importlib
import json
import re
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, per_item_scope, pg
from server.core.client_build import PER_ITEM_RELEASE
from server.core.label_scope import LabelScope
from server.core.per_item_scope import CensusClass, Items, RequestFacts, Rows
from server.core.schema.mode_views import MODE_VIEWS
from server.memory.app import graph_holders
from server.memory.app import webhooks as memory_webhooks
from server.memory.domain.webhook_events import EVENT_TYPES
from server.memory.store import code_plane_reads
from server.memory.store import webhooks as webhook_store
from server.operations import content, per_item_census
from server.operations.per_item_census import (
    EARLIER_AUTOMATIC_READS,
    EARLIER_READS_WITHOUT_ROWS,
    OPERATOR_COMMANDS,
    RECALL_SURFACES,
    VIEW_PREDICATE,
    VIEWS,
    WEBHOOKS,
    Surface,
)
from server.operations.registry import OPERATIONS_BY_NAME
from server.tasks.app import per_item as task_per_item
from tests.unit.ch_fake import RecordingCH

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = (ROOT / "schemas" / "schema.sql").read_text()
_VIEW = re.compile(r"CREATE VIEW IF NOT EXISTS loom\.(sql_v1_\w+)\n(.*?);\n", re.S)
# The string columns a view may carry without emitting a row: the identity tuple's names,
# the run and request ids, and the op and event names.
NAMES = frozenset({
    "agent", "kind", "operation", "request_id", "run_id", "session_id", "thread_id",
    "trace_id", "user_id",
})  # fmt: skip
# A string the dump does not type `LowCardinality`, which it gives enums and names: free
# text, a key or a tag, through which a view can emit a memory row, a version, a
# conversation turn, a memory key or a run's line, whatever the column is named.
_TEXT = re.compile(r"(?<!LowCardinality\()\bString\b")
_CLAUSE_END = re.compile(r"(GROUP BY|HAVING|ORDER BY|UNION ALL|SETTINGS|LIMIT)\b")


def _views() -> dict[str, str]:
    return {m[1]: m[2] for m in _VIEW.finditer(SCHEMA)}


def _text_columns(view: str) -> set[str]:
    """The columns of a dumped view's column list that can emit a row (`_TEXT`), less
    `NAMES`."""
    head = view.split("\nAS ", 1)[0]
    columns = re.findall(r"^\s+`(\w+)` (.+)$", head, re.M)
    return {name for name, type_ in columns if _TEXT.search(type_)} - NAMES


def _where_clauses(sql: str) -> Iterator[str]:
    """Each WHERE clause of `sql`, to the end of its own query: the closing parenthesis
    of its subquery, or a GROUP BY, HAVING, ORDER BY, UNION ALL, SETTINGS or LIMIT at its
    depth. A quoted string is skipped whole."""
    for match in re.finditer(r"\bWHERE\b", sql):
        depth, i = 0, match.end()
        while i < len(sql):
            c = sql[i]
            if c == "'":
                i = sql.index("'", i + 1)
            elif c == "(":
                depth += 1
            elif c == ")":
                if not depth:
                    break
                depth -= 1
            elif not depth and not sql[i - 1].isalnum() and _CLAUSE_END.match(sql, i):
                break
            i += 1
        yield sql[match.end() : i]


def _row_policies(sql: str) -> list[str]:
    """The view's row policies: each WHERE that keeps the namespaces its user was granted
    and leaves out the restricted ones."""
    return [w for w in _where_clauses(sql) if re.search(r"FROM\s+restricted\b", w)]


def _without_predicate(sql: str) -> list[str]:
    flat = " ".join(VIEW_PREDICATE.split())
    return [w for w in _row_policies(sql) if flat not in " ".join(w.split())]


# --- ops --------------------------------------------------------------------------------


def test_an_op_that_loses_its_class_leaves_the_census_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`test_census_classes.py` holds the census complete; it is not without one class."""
    census = {name: cls for name, cls in content.CENSUS.items() if name != "memory.get"}
    monkeypatch.setattr(content, "CENSUS", census)
    assert OPERATIONS_BY_NAME["memory.get"].returns_content
    assert per_item_census.unclassified() == ["memory.get"]
    assert not per_item_census.complete()


# --- views ------------------------------------------------------------------------------


def test_every_view_of_the_sql_surface_is_classified() -> None:
    assert sorted(_views()) == sorted(VIEWS)


@pytest.mark.parametrize("name", sorted(VIEWS))
def test_a_view_is_classified_by_the_columns_it_emits(name: str) -> None:
    text = _text_columns(_views()[name])
    assert bool(text) == (VIEWS[name] == "emits_rows"), sorted(text)


def test_a_text_column_emits_rows_under_any_name() -> None:
    head = (
        "(\n    `run_id` String,\n    `status` LowCardinality(String),\n"
        "    `sha` FixedString(64),\n    `final_response` Nullable(String),\n"
        "    `labels` Array(String)\n)\nAS SELECT 1"
    )
    assert _text_columns(head) == {"final_response", "labels"}


@pytest.mark.parametrize("name", sorted(n for n, kind in VIEWS.items() if kind == "emits_rows"))
def test_every_row_policy_of_a_view_that_emits_rows_carries_the_predicate(name: str) -> None:
    view = _views()[name]
    assert _row_policies(view), "no row policy found"
    assert _without_predicate(view) == []


@pytest.mark.parametrize("name", sorted(MODE_VIEWS))
def test_a_storage_modes_variant_carries_the_predicate_too(name: str) -> None:
    assert VIEWS[name] == "emits_rows"
    select = MODE_VIEWS[name].select
    assert _row_policies(select)
    assert _without_predicate(select) == []


def test_a_row_policy_without_the_predicate_is_found() -> None:
    view = _views()["sql_v1_memories"]
    assert f" AND ({VIEW_PREDICATE})" in view
    assert len(_without_predicate(view.replace(f" AND ({VIEW_PREDICATE})", ""))) == 1


# --- operator commands, webhooks, the server's own recall reads -------------------------


def _function(surface: Surface) -> Any:
    module, _, name = surface.where.partition(":")
    return getattr(importlib.import_module(module), name)


@pytest.mark.parametrize(
    "surface", [*OPERATOR_COMMANDS, *WEBHOOKS, *RECALL_SURFACES], ids=lambda s: s.name
)
def test_each_surface_names_the_function_that_keeps_its_rule(surface: Surface) -> None:
    assert callable(_function(surface))
    assert surface.reason


def test_the_entity_graph_takes_nothing_from_a_labelled_row() -> None:
    assert not graph_holders.derives_graph({"label_set_id": 7})
    assert graph_holders.derives_graph({"label_set_id": 0})


async def test_a_change_in_a_derived_shadow_raises_no_memory_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hooks = {
        ("acme", ns): (memory_webhooks.Subscription("wh1", frozenset(EVENT_TYPES)),)
        for ns in ("chat", "chat~derived")
    }
    inserted: list[dict[str, Any]] = []

    async def fresh() -> memory_webhooks.Registry:
        return hooks

    async def insert_outbox(rows: list[dict[str, Any]]) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(memory_webhooks, "_fresh_hooks", fresh)
    monkeypatch.setattr(webhook_store, "insert_outbox", insert_outbox)

    def change(namespace: str) -> dict[str, Any]:
        identity = {"org": "acme", "namespace": namespace, "agent": "bot", "user_id": "u1"}
        return {**identity, "session_id": "s1", "memory_key": "k", "memory_id": "m1", "version": 2}

    assert not await memory_webhooks.announce([("memory.written", change("chat~derived"))])
    assert inserted == []
    assert await memory_webhooks.announce([("memory.written", change("chat"))])
    assert [row["namespace"] for row in inserted] == ["chat"]


async def test_the_task_webhook_sends_no_labelled_line(monkeypatch: pytest.MonkeyPatch) -> None:
    labelled_task, plain_task, kept_task = (str(uuid.uuid4()) for _ in range(3))

    async def task_line_sets(org: str, pairs: Any, **_: Any) -> dict[str, int]:
        # The labelled task's row carries a labelled line too.
        return {labelled_task: 9}

    monkeypatch.setattr(task_per_item.repo, "task_line_sets", task_line_sets)
    events = [
        {"inbox": "ops", "task_id": labelled_task, "item_set_id": 9, "kept_person": ""},
        {"inbox": "ops", "task_id": labelled_task, "item_set_id": 0, "kept_person": ""},
        {"inbox": "ops", "task_id": plain_task, "item_set_id": 9, "kept_person": ""},
        {"inbox": "ops", "task_id": plain_task, "item_set_id": 0, "kept_person": ""},
        {"inbox": "ops", "task_id": kept_task, "item_set_id": 9, "kept_person": "ana"},
    ]
    kept = await task_per_item.unlabelled("acme", events)
    assert [(e["task_id"], e["item_set_id"]) for e in kept] == [(plain_task, 0), (kept_task, 9)]


# --- earlier releases' automatic reads --------------------------------------------------

FIXTURE = json.loads((ROOT / "tests/fixtures/previous_release.json").read_text())
PREVIOUS = FIXTURE["reads"]


def test_every_read_an_earlier_release_makes_on_its_own_is_on_the_earlier_list() -> None:
    """A read an earlier release's stores, sessions, recall callbacks or hooks make on
    their own, of the class that serves what the caller's check admits when the call does
    not ask, is on the list that serves such a client only its own per-item rows, unless
    it serves no row a label or a kept entry can carry. A bulk or recall read serves no
    item unless asked, whoever calls it, and an op with no class answers no content."""
    reads = {op for op in PREVIOUS["ops"] if content.CENSUS.get(op) is CensusClass.READ}
    missing = reads - EARLIER_AUTOMATIC_READS - set(EARLIER_READS_WITHOUT_ROWS)
    assert sorted(missing) == []


def test_each_read_without_rows_is_an_earlier_read_and_says_why() -> None:
    assert set(EARLIER_READS_WITHOUT_ROWS) <= set(PREVIOUS["ops"])
    assert not set(EARLIER_READS_WITHOUT_ROWS) & EARLIER_AUTOMATIC_READS
    for op, why in EARLIER_READS_WITHOUT_ROWS.items():
        assert content.CENSUS.get(op) is CensusClass.READ and why, op


# The earlier automatic reads that read their labelled rows on no table that names its
# writer and count nothing: a code answer's lessons, a namespace check's samples, a tracker
# record or match. An earlier client's scope serves its own rows alone (`Rows.OWN`), which
# such a read renders as none, so it serves no labelled row, the caller's own included,
# and its answer has no `applied` to carry a count in.
OWN_ROWS_UNREAD = frozenset({
    "code.bisect_candidates", "code.callees", "code.callers", "code.edit_context",
    "code.enclosing", "code.grep", "code.impact", "code.outline", "code.read", "code.search",
    "code.symbol", "namespace.validate", "tracker.duplicate_check",
})  # fmt: skip


@pytest.mark.parametrize("op", sorted(OWN_ROWS_UNREAD))
def test_an_earlier_clients_code_check_and_tracker_reads_answer_no_count(op: str) -> None:
    assert op in EARLIER_AUTOMATIC_READS
    facts = RequestFacts(op=op, transport="http")
    scope = per_item_scope.resolve(CensusClass.READ, None, facts)
    assert (scope.items, scope.rows, scope.counts) == (Items.ADMITTED, Rows.OWN, True)
    assert "applied" not in OPERATIONS_BY_NAME[op].output_model.model_fields


async def test_an_earlier_clients_code_read_serves_no_labelled_lesson(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A code answer's lessons are read on no named table, so under the scope an earlier
    client's `code.read` binds they read no label set that carries items, not even on the
    rows the caller wrote, and count nothing."""
    plain, carried, shadow = 11, 12, "eng~derived"
    held = LabelScope(
        targets=("eng",),
        shadows={shadow: (plain, carried)},
        per_item={shadow: frozenset({carried})},
        own_actor="sa:x",
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return held

    monkeypatch.setattr(label_scope, "_loader", load)
    ch = RecordingCH(strict=False)
    facts = RequestFacts(op="code.read", transport="http", own_actor="sa:x")
    linked = [("eng", "a", "-", "-", "k", uuid.uuid4())]
    with per_item_scope.bound(per_item_scope.resolve(CensusClass.READ, None, facts)):
        await code_plane_reads.served_excerpts("acme", ["eng"], linked, limit=3, ch=ch)
        assert per_item_scope.applied_entry() is None
    (read,) = ch.calls
    assert read.params["ls_l0"] == [plain]
    assert "ls_l0_k" not in read.params and "ls_o" not in read.params


def test_the_reads_come_from_a_release_tag_and_every_plugin_build_below_its_entry() -> None:
    """The plugins install from the default branch, so every build below their entry is
    an earlier client: a new entry, which follows the plugins' next build, reads them again
    (`make previous-release`)."""
    assert re.fullmatch(r"v\d+\.\d+\.\d+", FIXTURE["tag"])
    assert PREVIOUS["plugin_below"] == PER_ITEM_RELEASE["loom-claude-code-plugin"]
    assert PREVIOUS["ops"] == sorted(set(PREVIOUS["ops"]))
