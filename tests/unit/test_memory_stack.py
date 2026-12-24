"""memory.stack serves the event of an out-of-date pinned or recent entry, and none once
its writer kept the text after the event: both layers' SELECTs read the attestation."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import usage_counters
from server.knowledge.app.source_access import ReadPlan
from server.memory.api.models_lifecycle import MemoryStackInput
from server.memory.app import for_file, read_receipts, stack
from server.memory.domain.read_receipts import receipts
from server.memory.domain.request_repo import set_request_repo, set_request_repos
from tests.unit import test_dispute_mark as mark_tests
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.event_ref_fakes import MERGED_AT, WIDGETS_TAG, pr_12_merged
from tests.unit.test_definition_disputes import NINETY, THIRTY

namespace = mark_tests.namespace  # the fixture: a namespace's definitions

_INPUT = MemoryStackInput(org="o", namespace="n", agent="a")
_STACK_TABLES = ("memory", "memory_usage_totals", "memory_reinforcement")


def _row(key: str, text: str, **over: Any) -> dict[str, Any]:
    return {
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": f"id-{key}",
        "version": 1,
        "value": json.dumps(text),
        "content_sha256": hashlib.sha256(json.dumps(text).encode()).hexdigest(),
        "memory_type": "semantic",
        "status": "active",
        "actor": "",
        "tags": [WIDGETS_TAG],
        "files": [],
        "verified_by": "",
        "verified_sha256": "",
        "verified_at": None,
        "recall_count": 1,
        "source_class": "asserted",
    } | over


class _Mirror:
    """ClickHouse as the stack reads it: the pinned statement answers `pinned`, the
    recent-recall statement `recent`, each row cut to the columns the statement selects."""

    def __init__(self, pinned: list[dict[str, Any]], recent: list[dict[str, Any]]) -> None:
        self.pinned, self.recent = pinned, recent

    async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
        if sql == usage_counters.TOTALS_BY_ID:
            return []
        selected = sql.split("SELECT", 1)[1].split("FROM", 1)[0]
        columns = [c.strip() for c in selected.split(",")]
        rows = self.pinned if "pinned = 1" in sql else self.recent
        return [{c: r[c] for c in columns if c in r} for r in rows]


async def _fill(monkeypatch: pytest.MonkeyPatch, mirror: _Mirror | KeptCH) -> stack._StackFill:
    """The stack as its pinned and recent readers fill it from `mirror`."""

    async def unknown(_org: str, rows: list[dict[str, Any]]) -> list[str]:
        return ["unknown"] * len(rows)

    monkeypatch.setattr(for_file.pg, "enabled", lambda: False)
    monkeypatch.setattr(stack, "guidance_code_states", unknown)
    monkeypatch.setattr(stack, "guidance_source_states", unknown)
    fill = stack._StackFill(budget=1000)
    await stack._stack_pinned(mirror, _INPUT, fill)
    await stack._stack_recent(mirror, _INPUT, fill)
    return fill


async def _entries(
    monkeypatch: pytest.MonkeyPatch, mirror: _Mirror | KeptCH
) -> list[dict[str, Any]]:
    return stack._render(await _fill(monkeypatch, mirror), []).model_dump()["entries"]


@pytest.mark.asyncio
async def test_marked_pin_is_labelled_and_verify_clears(monkeypatch: pytest.MonkeyPatch) -> None:
    pin = _row("auth", "Auth refactor in progress, waiting on PR #12.", pinned=1)
    recent = _row("login", "Login fix waits on PR #12.")
    plain = _row("deploys", "Deploys are Tue/Thu.", tags=[])
    pr_12_merged(monkeypatch, [pin, recent])
    entries = await _entries(monkeypatch, _Mirror([pin], [recent, plain]))
    by_key = {e["memory_key"]: e for e in entries}
    for key in ("auth", "login"):
        assert by_key[key]["event"]["ref"] == "#12" and by_key[key]["event"]["state"] == "merged"
        assert by_key[key]["use_guidance"]["reasons"][0] == "event_recheck_needed"
    assert "event" not in by_key["deploys"]

    # the writer kept both texts after the merge
    kept = {
        "verified_by": "human:ana",
        "verified_at": datetime(2026, 12, 10, 9, 0),
    }
    pin |= kept | {"verified_sha256": pin["content_sha256"]}
    recent |= kept | {"verified_sha256": recent["content_sha256"]}
    assert kept["verified_at"] > MERGED_AT
    entries = await _entries(monkeypatch, _Mirror([pin], [recent, plain]))
    assert [e["memory_key"] for e in entries] == ["auth", "login", "deploys"]
    assert all("event" not in e for e in entries)


@pytest.mark.asyncio
async def test_a_pinned_and_a_recent_entry_name_the_class_of_their_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pinned or recent entry names the copied class of its row, and a knowledge one its
    document's, so the fence reaches a copied entry's text; `""` for Loom's own text, and
    `imported` for a row that names no class, as its guidance then reads too. Fails when
    an entry names none: a restored pin is then served unfenced."""
    pin = _row("auth", "Auth is moving to tokens.", pinned=1, source_class="imported")
    recent = _row("login", "Login takes a passkey.", source_class="asserted")
    old = _row("deploys", "Deploys are Tue/Thu.", source_class="")
    fill = await _fill(monkeypatch, _Mirror([pin], [recent, old]))
    assert [(e.memory_key, e.source_class) for e in fill.entries] == [
        ("auth", "imported"),
        ("login", ""),
        ("deploys", "imported"),  # a row written before rows stored a class
    ]
    # The guidance of the row that names no class reads `imported`, not `unknown`.
    guidance = [e.use_guidance.source_class for e in fill.entries if e.use_guidance]
    assert guidance == ["imported", "asserted", "imported"]
    hits = [
        SimpleNamespace(content=f"Rotate keys {n}.", source_uri=f"kb://{n}.md", source_class=c)
        for n, c in (("yearly", "external"), ("monthly", "asserted"), ("weekly", ""))
    ]
    entries = stack._render(stack._StackFill(budget=1000), hits).entries
    assert [(e.source_class, e.use_guidance.source_class) for e in entries if e.use_guidance] == [
        ("external", "external"),
        ("", "asserted"),
        ("imported", "imported"),
    ]


@pytest.mark.asyncio
async def test_a_procedure_entry_names_the_class_its_guidance_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A procedure entry names the copied class its guidance read from the procedure's
    row, so the fence reaches a copied procedure's situation and steps, and `imported` for
    a row that names none, as its guidance then reads in place of `unknown`. Fails when a
    procedure entry names no class: a restored procedure is then served as steps to
    follow, unfenced."""
    from server.memory.api.models_procedure import _ProcedureMatch
    from server.memory.domain.use_guidance import guidance_for_row

    def match(key: str, stored: str) -> _ProcedureMatch:
        return _ProcedureMatch(
            use_guidance=guidance_for_row({"source_class": stored, "status": "active"}),
            name=key,
            situation="Ship a release.",
            steps=["Tag the commit."],
            similarity=0.9,
            memory_key=key,
            namespace="n",
        )

    matches = [match("copied", "imported"), match("ours", "asserted"), match("old", "")]
    assert matches[2].use_guidance is not None
    assert matches[2].use_guidance.source_class == "unknown"

    async def handle(_inp: Any) -> Any:
        return SimpleNamespace(matches=matches)

    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", handle)
    fill = stack._StackFill(budget=1000)
    await stack._stack_procedures(_INPUT.model_copy(update={"seed_query": "release"}), fill)
    assert [(e.memory_key, e.source_class) for e in fill.entries] == [
        ("copied", "imported"),
        ("ours", ""),
        ("old", "imported"),
    ]
    guidance = [e.use_guidance.source_class for e in fill.entries if e.use_guidance]
    assert guidance == ["imported", "asserted", "imported"]


@pytest.mark.asyncio
async def test_a_pinned_and_a_recent_entry_hold_the_id_of_their_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off the wire, a pinned or recent entry holds the id of the row it was read from."""
    pin = _row("auth", "Auth refactor in progress, waiting on PR #12.", pinned=1)
    recent = _row("login", "Login fix waits on PR #12.")
    pr_12_merged(monkeypatch, [pin, recent])
    fill = await _fill(monkeypatch, _Mirror([pin], [recent]))
    assert [(e.memory_key, e._memory_id) for e in fill.entries] == [
        ("auth", "id-auth"),
        ("login", "id-login"),
    ]
    served = json.dumps(stack._render(fill, []).model_dump(mode="json")["entries"])
    assert "id-auth" not in served and "id-login" not in served


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_stack_leaves_out_another_repositorys_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pinned or recent, a row tagged only with a repository the request does not name
    leaves before the limit; a request that names none keeps them all."""
    here, there = "repo:0123456789", "repo:ffffffffff"
    kept = KeptCH(tmp_path, *(ddl(t) for t in _STACK_TABLES))
    rows = [("untagged", []), ("here", [here]), ("fork", [there, here]), ("there", [there])]
    values = ", ".join(
        f"('o', 'n', 'a', '-', '-', '{key}_{pinned}', '\"x\"', {tags}, 1, {pinned}, 1)"
        for key, tags in rows
        for pinned in (0, 1)
    )
    await kept.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"value, tags, version, pinned, recall_count) VALUES {values}"
    )

    async def served() -> set[str]:
        return {e["memory_key"] for e in await _entries(monkeypatch, kept)}

    everything = {f"{key}_{pinned}" for key, _ in rows for pinned in (0, 1)}
    set_request_repo(here)  # names the line of work alone
    assert await served() == everything
    set_request_repos(here)
    assert await served() == everything - {"there_0", "there_1"}


def _served_head(state: dict[str, Any], key: str, **over: Any) -> dict[str, Any]:
    """The row the stack reads for the head under `key`."""
    row: dict[str, Any] = state["heads"][key].model_dump()
    return row | {"value": json.dumps(row["value"]), "recall_count": 1} | over


async def _definition_stack(
    monkeypatch: pytest.MonkeyPatch, pinned: list[dict[str, Any]], recent: list[dict[str, Any]]
) -> tuple[MemoryStackInput, Any, read_receipts._Bag]:
    """`memory.stack` over `pinned` and `recent` rows that name no code and no source:
    what it was asked, its answer and the revisions it noted."""

    async def unknown(_org: str, rows: list[dict[str, Any]]) -> list[str]:
        return ["unknown"] * len(rows)

    async def no_profile(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(for_file.pg, "enabled", lambda: False)
    monkeypatch.setattr(stack, "guidance_code_states", unknown)
    monkeypatch.setattr(stack, "guidance_source_states", unknown)
    monkeypatch.setattr(stack, "_stack_profile", no_profile)
    monkeypatch.setattr(stack, "get_client", lambda: _Mirror(pinned, recent))
    asked = MemoryStackInput(org="o", namespace="n", agent="-")
    bag = read_receipts._Bag()
    token = read_receipts._notes.set(bag)
    try:
        checked = await stack.run_checked_stack(asked, ReadPlan("o"))
    finally:
        read_receipts._notes.reset(token)
    return asked, checked.output, bag


@pytest.mark.asyncio
async def test_a_disputed_definition_reads_what_its_search_hit_reads(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `memory.stack` reads another dispute for a definition saved for the
    whole namespace than `memory.search` reads for the same revision, pinned or recent,
    when a statement of the stack selects no column the comparison needs, when the
    stack locates the namespace's definitions once for each section, or when the other
    claim an entry's guidance carries is no receipt item of the answer."""
    a, b, c = mark_tests.A, mark_tests.B, "definition/c"
    mark_tests._put(namespace, (a, THIRTY), (b, NINETY))
    mark_tests._put(namespace, (c, {"term": "Churn", "body": "Left."}))
    searched = {key: await mark_tests.searched(namespace, key) for key in (a, b, c)}
    assert searched[a].dispute == searched[b].dispute == "unresolved"
    namespace["order"].clear()

    asked, out, bag = await _definition_stack(
        monkeypatch,
        [_served_head(namespace, a, pinned=1)],
        [_served_head(namespace, b), _served_head(namespace, c), _row("note", "A note.")],
    )
    entries = {e.memory_key: e for e in out.entries}
    assert [(e.section, e.memory_key) for e in entries.values()] == [
        ("pinned", a),
        ("recent_recall", b),
        ("recent_recall", c),
        ("recent_recall", "note"),
    ]
    for key in (a, b, c):
        assert mark_tests.dispute_fields(entries[key].use_guidance) == mark_tests.dispute_fields(
            searched[key]
        ), key
    assert entries[c].use_guidance is not None and entries[c].use_guidance.dispute == "none"
    note = entries["note"].use_guidance
    assert note is not None and note.dispute == "unknown"
    # one locate for the stack, and nothing read again that the search had read
    assert namespace["order"] == ["located", "exceptions"]
    # each entry, and each claim an entry's guidance carries, once
    served = receipts(read_receipts.stack_items(asked, out), bag.paired())
    assert sorted((item.key, noted.version) for item, noted in served) == [
        (a, 1),
        (b, 1),
        (c, 1),
        ("note", 1),
    ]
    claims = [i.key for i in read_receipts.stack_items(asked, out) if i.version]
    assert claims == [b, a]


@pytest.mark.asyncio
async def test_a_stack_entry_keeps_its_revision_beside_a_later_claim_of_its_key(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stack reads two definitions of one name, and the pinned one is written again
    before they are compared: the recent entry's guidance carries its new head. Fails
    when the receipt names the pinned key at the later revision alone, though the entry
    serves the text of the earlier one."""
    a, b = mark_tests.A, mark_tests.B
    mark_tests._put(namespace, (a, THIRTY), (b, NINETY))
    pinned, recent = [_served_head(namespace, a, pinned=1)], [_served_head(namespace, b)]
    later = {**THIRTY, "body": "Signed in during the last 45 days."}
    mark_tests._put(namespace, (a, later), version=2)
    asked, out, bag = await _definition_stack(monkeypatch, pinned, recent)
    entries = {e.memory_key: e for e in out.entries}
    assert entries[a].use_guidance is not None and entries[a].use_guidance.dispute == "unknown"
    assert json.loads(entries[a].value) == THIRTY
    claims = [(i.key, i.version) for i in read_receipts.stack_items(asked, out) if i.version]
    assert claims == [(a, 2)]
    served = receipts(read_receipts.stack_items(asked, out), bag.paired())
    assert sorted((item.key, noted.version) for item, noted in served) == [(a, 1), (a, 2), (b, 1)]
