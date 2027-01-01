"""A review of a decision mined from a per-item document, in this process over HTTP on a
server that requires a token (`per_item_writes`): the decision is stored in `eng`'s mirror
and read through `P`, whose list names x and l, and x, a writer of `eng`, reviews it.

x's correction drawn from `P` alone, of the outcome or of a people field (the due date),
is the decision's next version in the mirror, with no copy anywhere else: x and l read it,
and r, who reads `eng` but is not on `P`'s list, reads no decision before or after. Its dry
run, sent first, answers the decision as it stands and changes no row, record, review,
label set or item set, and the only run read it may add is x's read of `P`, which a dry run
records as any read does. Once x also read `Q`, the correction and its dry run are refused
422 `derived_from_mirror`, naming `Q` to x, whom its list admits, and write nothing;
`dry_run` with another action is refused before anything is written. The cases read the
stored rows from ClickHouse, so they skip under the Postgres authority, as `served` does.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.api.models_decision import DecisionRecordInput
from server.memory.app.decision import handle_decision_record
from server.memory.app.provenance import acting_as
from server.memory.domain.decision_provenance import DecisionProvenance
from server.memory.domain.decision_scope import item_scope
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.run_reads import ITEM, ITEM_INCOMPLETE
from server.memory.store import memory_rows_by_identity_keys
from tests.integration._in_process import drain
from tests.integration.per_item_world import PerItemWorld
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    ENG,
    KEY,
    Writes,
    detail,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

CATEGORY = "release"
SCENARIO = "list prices for the next quarter"
OUTCOME = "Raise list prices four percent next quarter"
CORRECTED = "Hold list prices until the audit closes"
# How the corrected outcome reads inside the decision's statement.
CORRECTED_TAIL = "until the audit closes"
# The due date a correction sets on the decision, which was mined with none.
DUE = "2027-03-31"

# What a dry run leaves as it was: each live row of the decision's key, its records and its
# review records, the org's label sets and item sets, and its run reads (`_READS`).
_KEYED = {
    "rows": "SELECT namespace, user_id, version, value FROM loom.memory FINAL"
    " WHERE org = {org:String} AND memory_key = {key:String} ORDER BY namespace, user_id",
    "records": "SELECT toString(record_id) AS id, status, version FROM loom.memory_records FINAL"
    " WHERE org = {org:String} AND memory_key = {key:String} ORDER BY id",
    "reviews": "SELECT review_id, namespace, action, actor FROM loom.decision_reviews"
    " WHERE org = {org:String} AND memory_key = {key:String} ORDER BY review_id",
}
_COUNTED = {
    "label_sets": "SELECT count() AS n FROM loom.label_sets WHERE org = {org:String}",
    "item_sets": "SELECT count() AS n FROM loom.label_item_sets WHERE org = {org:String}",
}
# The org's run reads, each once: a read the record holds twice is the same read. A process
# stores an item entry again when it kept no entry of the first (`run_reads._stored_lately`),
# as after a record that failed.
_READS = (
    "SELECT DISTINCT run_key, kind, namespace, item FROM loom.run_reads"
    " WHERE org = {org:String} ORDER BY run_key, kind, namespace, item"
)
_FRESH = " SETTINGS select_sequential_consistency = 1"
# What `_state` reads, by name.
_State = dict[str, list[dict[str, Any]]]


async def _mined(w: PerItemWorld) -> tuple[str, str]:
    """A decision the extractor mined from `P` into `eng`'s mirror, read through `P`, as a
    pass records it; its key and memory id. Once it is written, the work that follows a
    write has run, so nothing changes the row after."""
    mirror, uri = w.p.mirror, w.p.uri
    scope = item_scope(ENG, mirror, "", uri)
    with acting_as(SYNC_WORKER_ACTOR):
        out = await handle_decision_record(
            DecisionRecordInput(
                org=w.org,
                namespace=mirror,
                agent=EXTRACTOR_AGENT,
                category=CATEGORY,
                scenario=SCENARIO,
                reasoning="The supplier's costs rose in the spring.",
                outcome=OUTCOME,
                confidence=0.5,
                source_class="derived",
                source_resource_id=f"knowledge:{mirror}/{uri}#Pricing",
            ),
            provenance=DecisionProvenance(),
            key=scope.key(CATEGORY, SCENARIO),
            scope=scope,
            origin_item=uri,
        )
    await drain()
    key = str(out.memory_key)
    ident = (w.org, mirror, EXTRACTOR_AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    return key, str(row.memory_id)


async def _state(w: PerItemWorld, key: str) -> _State:
    """What a dry run must leave as it was (`_KEYED`, `_COUNTED`, `_READS`), read past
    every write."""
    state: _State = {}
    for name, sql in _KEYED.items():
        state[name] = list(await w.store.query_all(sql + _FRESH, {"org": w.org, "key": key}))
    for name, sql in _COUNTED.items():
        state[name] = list(await w.store.query_all(sql + _FRESH, {"org": w.org}))
    state["run_reads"] = list(await w.store.query_all(_READS + _FRESH, {"org": w.org}))
    return state


def _reads(state: _State) -> set[tuple[str, str, str, str]]:
    return {(r["run_key"], r["kind"], r["namespace"], r["item"]) for r in state["run_reads"]}


def _dry_run_left(w: PerItemWorld, before: _State, after: _State) -> None:
    """Fails when x's dry run changed anything `_state` reads, except that it may add x's
    read of `P` under x's writer key: a dry run is a read, and its record holds the item
    entry, or the `item_incomplete` marker a failed record leaves (`run_reads._failed`). It
    usually stores nothing, since this process stored the same entry for x's
    `memory.get_by_id` moments before (`run_reads._stored_lately`); after a transient
    failure of either record it stores the entry or the marker."""
    assert {**after, "run_reads": []} == {**before, "run_reads": []}
    p = w.item_p
    x_read_p = {(KEY, ITEM, p.mirror, p.source_uri), (KEY, ITEM_INCOMPLETE, "", "")}
    added, dropped = _reads(after) - _reads(before), _reads(before) - _reads(after)
    assert not dropped and added <= x_read_p, (before["run_reads"], after["run_reads"])


async def _post(w: PerItemWorld, who: str, op: str, body: dict[str, Any]) -> httpx.Response:
    sent = {"Authorization": f"Bearer {w.tokens[who]}"}
    return await w.http.post(f"/v1/{op}", json={"org": w.org, **body}, headers=sent)


def _correction(memory_id: str, sha: str, **more: Any) -> dict[str, Any]:
    """`decision.review`'s correction of the outcome to `CORRECTED`, over the content `sha`;
    `more` adds to the body or replaces its `fields`."""
    return {
        "namespace": ENG,
        "memory_id": memory_id,
        "action": "correct",
        "if_match_sha256": sha,
        "fields": {"outcome": CORRECTED},
        **more,
    }


async def _by_id(w: PerItemWorld, who: str, memory_id: str) -> dict[str, Any]:
    return dict(await w.ok(who, "memory.get_by_id", {"memory_id": memory_id}))


async def test_a_correction_drawn_from_its_own_item_is_the_next_version_for_its_lists_readers(
    writes: Writes,  # noqa: F811
) -> None:
    """Fails when a correction drawn only from the decision's own item is refused, stored
    anywhere but the decision's row in the mirror, kept in the reviewer's scope, or served
    to a reader of the collection the item's list leaves out; or when its dry run answers
    otherwise than the decision as it stands, or changes a row, a record, a review, a label
    set or an item set, or records a run read other than x's read of `P`."""
    w = writes.w
    key, mid = await _mined(w)
    await writes.read(w.item_p)
    before = await _by_id(w, "xw", mid)
    shown = (before["found"], before["namespace"], before["access"], before["memory_key"])
    assert shown == (True, ENG, "per_item", key), before
    assert (await _by_id(w, "r", mid))["found"] is False
    sha = before["content_sha256"]

    state = await _state(w, key)
    dry = await w.ok("xw", "decision.review", _correction(mid, sha, dry_run=True))
    assert (dry["dry_run"], dry["changed"], dry["review_id"]) == (True, False, ""), dry
    assert (dry["version"], dry["content_sha256"]) == (before["version"], sha), dry
    assert (dry["namespace"], dry["review_rule"]) == (ENG, "writer"), dry
    _dry_run_left(w, state, await _state(w, key))

    out = await w.ok("xw", "decision.review", _correction(mid, sha))
    await drain()  # the work that follows the version's write, before it is read back
    assert (out["changed"], out["dry_run"], out["sha256_before"]) == (True, False, sha), out
    assert (out["namespace"], out["review_rule"]) == (ENG, "writer"), out
    assert out["version"] > before["version"] and out["content_sha256"] != sha, out
    for who in ("xw", "l"):
        got = await _by_id(w, who, mid)
        served_as = (got["found"], got["namespace"], got["access"], got["memory_key"])
        assert served_as == (True, ENG, "per_item", key), (who, got)
        assert (got["version"], got["content_sha256"]) == (out["version"], out["content_sha256"])
        assert CORRECTED_TAIL in got["value"], (who, got["value"])
    assert (await _by_id(w, "r", mid))["found"] is False
    stored = await _state(w, key)
    assert [(r["namespace"], r["user_id"]) for r in stored["rows"]] == [(w.p.mirror, "-")]
    assert CORRECTED_TAIL in stored["rows"][0]["value"]
    reviews = [(r["namespace"], r["action"], r["actor"]) for r in stored["reviews"]]
    assert reviews == [(w.p.mirror, "correct", out["actor"])]


async def test_a_due_date_drawn_from_its_own_item_is_the_next_version_for_its_lists_readers(
    writes: Writes,  # noqa: F811
) -> None:
    """Fails when a correction of a people field, the due date, drawn only from the
    decision's own item is refused, stored anywhere but the decision's row in the mirror,
    answered without the date it stored, or served to a reader of the collection the
    item's list leaves out."""
    w = writes.w
    key, mid = await _mined(w)
    await writes.read(w.item_p)
    before = await _by_id(w, "xw", mid)
    assert before.get("due") is None, before
    body = _correction(mid, before["content_sha256"], fields={"due": DUE})
    out = await w.ok("xw", "decision.review", body)
    await drain()  # the work that follows the version's write, before it is read back
    assert out["changed"] and out["version"] > before["version"], out
    assert (out["stored_people"]["due"], out["stored_people"]["due_basis"]) == (DUE, "reviewed")
    for who in ("xw", "l"):
        got = await _by_id(w, who, mid)
        served_as = (got["found"], got["namespace"], got["access"], got["memory_key"])
        assert served_as == (True, ENG, "per_item", key), (who, got)
        assert (got["version"], got["due"]) == (out["version"], DUE), (who, got)
    assert (await _by_id(w, "r", mid))["found"] is False
    stored = await _state(w, key)
    assert [(r["namespace"], r["user_id"]) for r in stored["rows"]] == [(w.p.mirror, "-")]
    reviews = [(r["namespace"], r["action"]) for r in stored["reviews"]]
    assert reviews == [(w.p.mirror, "correct")]


async def test_text_drawn_from_another_item_is_refused_and_writes_nothing(
    writes: Writes,  # noqa: F811
) -> None:
    """Fails when a correction, or its dry run, drawn from an item other than the one the
    decision is read through is stored or answered as storable, when the refusal does not
    name and count that item to a reviewer its list admits, or when it changes anything;
    and when `dry_run` is taken with another action."""
    w = writes.w
    key, mid = await _mined(w)
    await writes.read(w.item_p, w.item_q)
    before = await _by_id(w, "l", mid)
    state = await _state(w, key)
    named = [f"knowledge:{w.p.mirror}/{w.q['source_uri']}"]
    for dry_run in (True, False):
        body = _correction(mid, before["content_sha256"], dry_run=dry_run)
        r = await _post(w, "xw", "decision.review", body)
        assert r.status_code == 422, r.text[:400]
        refused = detail(r)
        assert (refused["code"], refused["reason"]) == ("VALIDATION_FAILED", "derived_from_mirror")
        assert (refused["items"], refused["items_total"]) == (named, 1), refused
    other = {
        "namespace": ENG,
        "memory_id": mid,
        "action": "confirm",
        "if_match_sha256": before["content_sha256"],
        "dry_run": True,
    }
    r = await _post(w, "xw", "decision.review", other)
    assert r.status_code == 422, r.text[:400]
    assert (detail(r)["reason"], detail(r)["field"]) == ("dry_run", "dry_run")
    assert await _state(w, key) == state
    after = await _by_id(w, "l", mid)
    assert (after["version"], after["content_sha256"]) == (
        before["version"],
        before["content_sha256"],
    )
