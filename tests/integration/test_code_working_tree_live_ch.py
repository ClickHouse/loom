"""A checkout's edited files over a live index: two Python files are ingested, one is sent
edited, and the reads that take a working tree answer as the sent text has it, name each
call it adds, removes or moves, and write none of it. Handlers run in this process; skips
without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import difflib
import secrets
from typing import Any

import pytest

from server.observability import degradations
from tests.integration._resources import residue
from tests.integration.test_code_overlay_live_ch import (
    APP,
    APP_TEXT,
    NS,
    UTIL,
    indexed,  # noqa: F401 — the fixture
)

pytestmark = pytest.mark.asyncio

RUN, IDLE, REST = "pkg.app::run", "pkg.app::idle", "pkg.app::rest"
LOAD, STORE = "pkg.util::load", "pkg.util::store"
# `load` is no longer called by `run`, `store` is one line lower, `idle` calls `load`
EDITED = APP_TEXT.replace("    load()\n", "    a = 1\n    b = 2\n").replace(
    "return 0", "return load()"
)


async def _ask(op: str, org: str, **kw: Any) -> dict[str, Any]:
    """The answer of `op` as it goes on the wire, with no store read that failed; this host
    has no mirror, which a brief notes."""
    from server.operations.registry import OPERATIONS_BY_NAME

    operation = OPERATIONS_BY_NAME[op]
    with degradations.unit():
        out = await operation.handler(operation.input_model(org=org, namespace=NS, **kw))
        assert not [n for n in degradations.current() if not n.startswith("git_mirror:")]
    return out.model_dump(mode="json")


def _edges(answer: dict[str, Any]) -> list[tuple[str, str, int]]:
    return sorted((e["from_symbol"], e["to_symbol"], e["line"]) for e in answer["edges"])


def _changes(answer: dict[str, Any]) -> list[tuple[str, str, str, int, int]]:
    assert answer["overlay"] is True and answer["overlay_changes_known"] is True
    return sorted(
        (c["change"], c["caller"], c["callee"], c["was_line"], c["line"])
        for c in answer.get("overlay_changes", [])
    )


async def test_the_answers_name_the_added_removed_and_moved_calls(
    indexed: str,  # noqa: F811
) -> None:
    sent = {"working_files": {APP: EDITED}}
    callees = await _ask("code.callees", indexed, name=RUN, **sent)
    assert _edges(callees) == [(RUN, STORE, 7)]
    assert _changes(callees) == [("moved", RUN, STORE, 6, 7), ("removed", RUN, LOAD, 5, 5)]
    callers = await _ask("code.callers", indexed, name=LOAD, **sent)
    assert _edges(callers) == [(IDLE, LOAD, 11)]
    assert _changes(callers) == [("added", IDLE, LOAD, 0, 11), ("removed", RUN, LOAD, 5, 5)]
    impact = await _ask("code.impact", indexed, name=LOAD, **sent)
    assert [s["qualified_name"] for s in impact["impacted_symbols"]] == [IDLE]
    assert _changes(impact) == _changes(callers)

    # the next request, which sends nothing, reads the index as it was
    assert _edges(await _ask("code.callers", indexed, name=LOAD)) == [(RUN, LOAD, 5)]


async def test_a_deleted_file_leaves_the_calls_of_its_functions_unresolved(
    indexed: str,  # noqa: F811
) -> None:
    callers = await _ask("code.callers", indexed, name=STORE, working_deleted=[UTIL])
    assert [(e["path"], e["line"], e["resolved"]) for e in callers["edges"]] == [(APP, 6, False)]
    assert _changes(callers) == [("unresolved", RUN, STORE, 6, 6)]
    cited = await _ask("code.verify_citations", indexed, text=f"{UTIL}:2", working_deleted=[UTIL])
    assert cited["citations"][0]["verdict"] == "unresolved"


async def test_a_definition_and_an_outline_are_read_from_the_sent_text(
    indexed: str,  # noqa: F811
) -> None:
    before = await _ask("code.symbol", indexed, name=RUN)
    now = await _ask("code.symbol", indexed, name=RUN, working_files={APP: EDITED})
    [was], [unit] = before["definitions"], now["definitions"]
    assert unit["body"] == "def run():\n    a = 1\n    b = 2\n    return store()"
    assert (unit["start_line"], unit["end_line"], unit["tier"]) == (4, 7, "overlay")
    assert unit["unit_id"] == was["unit_id"]
    assert _changes(now) == []  # it starts where it did
    # one that only the text has, one it no longer has
    text = EDITED.replace("def idle", "def rest")
    new = await _ask("code.symbol", indexed, name="rest", working_files={APP: text})
    assert _changes(new) == [("added", "", REST, 0, 10)]
    gone = await _ask("code.symbol", indexed, name=IDLE, working_files={APP: text})
    assert gone["definitions"] == []
    assert [c["qualified_name"] for c in gone["candidates"]] == [REST]
    assert _changes(gone) == [("removed", "", IDLE, 9, 9)]

    outline = await _ask("code.outline", indexed, path=APP, working_files={APP: EDITED})
    assert [(e["qualified_name"], e["start_line"], e["end_line"]) for e in outline["entries"]] == [
        (RUN, 4, 7),
        (IDLE, 10, 11),
    ]
    assert _changes(outline) == [("moved", "", IDLE, 9, 10)]
    deleted = await _ask("code.outline", indexed, path=APP, working_deleted=[APP])
    assert (deleted["entries"], deleted["overlay_note"]) == ([], "deleted in the sent files")


async def test_nothing_sent_is_written(
    indexed: str,  # noqa: F811
    ch_client: Any,
) -> None:
    """Every read that takes a working tree is asked with a marker in the sent text: the
    statements it runs only read, the org gains no row but the code traces and the read
    receipts, which are written past the query tag, and none of its rows holds the marker."""
    from server.code.app import common
    from server.core.ch import query_tag

    marker = f"m{secrets.token_hex(8)}"
    text = f"{EDITED}\n# {marker}\nNOTE = '{marker}'\n"
    diff = "".join(
        [
            f"diff --git a/{APP} b/{APP}\n",
            *difflib.unified_diff(
                APP_TEXT.splitlines(keepends=True),
                text.splitlines(keepends=True),
                f"a/{APP}",
                f"b/{APP}",
            ),
        ]
    )
    sent = {"working_files": {APP: text}, "working_diff": diff}
    database, org = ch_client.database, frozenset({indexed})
    before = residue(ch_client, database, org)
    with query_tag(marker):
        for op, asked in (
            ("code.callers", {"name": LOAD}),
            ("code.callees", {"name": RUN}),
            ("code.impact", {}),
            ("code.symbol", {"name": RUN}),
            ("code.outline", {"path": APP}),
            ("code.verify_citations", {"text": f"{APP}:11"}),
            ("code.review_brief", {"store": True}),
        ):
            answer = await _ask(op, indexed, **asked, **sent)
            assert answer["overlay"] is True, op
        await asyncio.gather(*common._TRACE_TASKS)

    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    [[kinds]] = ch_client.query(
        "SELECT groupUniqArray(query_kind) FROM system.query_log WHERE log_comment LIKE {tag:String}",
        parameters={"tag": f"%{marker}%"},
    ).result_rows
    assert kinds == ["Select"]

    held = residue(ch_client, database, org)
    gained = {t for t, rows in held.items() if rows > before.get(t, 0)}
    assert gained <= {"code_search_trace", "read_receipts"} and "code_search_trace" in gained
    for table in held:
        [[found]] = ch_client.query(
            f"SELECT count() FROM `{database}`.`{table}` WHERE org = {{org:String}}"
            " AND position(formatRowNoNewline('JSONEachRow', *), {marker:String}) > 0",
            parameters={"org": indexed, "marker": marker},
        ).result_rows
        assert found == 0, table
