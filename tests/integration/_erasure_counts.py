"""An erasure's counts, as the stored rows keep them for a test whose caller is withheld
them.

A caller with a principal reads a namespace, namespace-list or user erasure's receipt
without its counts (`receipts.counts_withheld`), and with `LOOM_AUTH_REQUIRED` off the
server still verifies a token a request sends, so every receipt a test reads with a
minted token is withheld. `withheld` checks that shape; the counts are read from where
they are kept: the steps and census from the `erasure.completed` audit row (`kept`), the
census, the stores reached, the rows a label reach plan left outside and the owner
notices' documents from the terminal ledger row (`ledger_census`, `ledger_reached`,
`derived_outside`, `notice_documents`), and the documents a legal hold keeps from the
erasure's waiting rows (`held_documents`). Each takes the suite's ClickHouse client, or
None for one on the store the server writes to."""

from __future__ import annotations

import json
from contextlib import closing
from typing import Any

from server.core.naming import target_of
from server.erasure.app import label_reach
from server.erasure.domain.owner_notices import notices_of
from server.knowledge.domain.legal_holds import hold_label
from tests.integration._resources import ch_client_from_env


def withheld(receipt: dict[str, Any]) -> None:
    """A receipt as a caller with a principal reads it (an `erasure.request` answer or an
    `erasure.status`): its steps by name, each without its rows, its stores reached
    without their counts, and no census, residue or held document count."""
    assert receipt["counts_withheld"] is True, receipt
    assert receipt["census"] is None and receipt["residue"] == {}, receipt
    assert receipt["residue_count"] == 0, receipt
    assert {s["rows_affected"] for s in receipt.get("steps") or []} <= {0}, receipt
    assert all(c["residue"] is None for c in receipt.get("copies_reached") or []), receipt
    assert receipt.get("held_skipped") is None, receipt
    assert receipt.get("derived_outside_scope") is None, receipt
    assert {n["documents"] for n in receipt.get("owner_notices") or []} <= {None}, receipt
    assert {w["documents"] for w in receipt.get("waiting_on_holds") or []} <= {0}, receipt


def _rows(ch: Any, sql: str, parameters: dict[str, Any]) -> list[Any]:
    """The rows of `sql` read through `ch`, or through a client on the store the server
    writes to, closed once read, when `ch` is None."""
    if ch is not None:
        return list(ch.query(sql, parameters=parameters).result_rows)
    with closing(ch_client_from_env()) as built:
        return list(built.query(sql, parameters=parameters).result_rows)


def kept(ch: Any, erasure_id: str) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """The steps, by name, and the census of a completed erasure as its
    `erasure.completed` audit row keeps them: written whole, and cut only as a caller with
    a principal reads it."""
    rows = _rows(
        ch,
        "SELECT JSONExtractRaw(subject, 'steps'), JSONExtractRaw(subject, 'census')"
        " FROM loom.audit_log"
        " WHERE request_id = {rid:String} AND event_type = 'erasure.completed'"
        " AND JSONHas(subject, 'steps')",
        {"rid": erasure_id},
    )
    assert len(rows) == 1, rows
    steps, census = (json.loads(v) for v in rows[0])
    return {s["step"]: s for s in steps}, census


def _ledger(ch: Any, column: str, erasure_id: str) -> str:
    """A column of the erasure's latest ledger row (`census`, `detail`)."""
    [(value,)] = _rows(
        ch,
        f"SELECT argMax({column}, version) FROM loom.erasure_requests WHERE id = {{rid:UUID}}",
        {"rid": erasure_id},
    )
    return str(value)


def ledger_census(ch: Any, erasure_id: str) -> dict[str, int]:
    """The census the erasure's latest ledger row keeps."""
    return dict(json.loads(_ledger(ch, "census", erasure_id)))


def nothing_left(ch: Any, erasure_id: str) -> bool:
    """Whether the erasure's latest ledger row holds a census that found nothing in its
    scope: what a reader withheld the counts reads as `residue_count` 0."""
    census = _ledger(ch, "census", erasure_id)
    return bool(census) and not any(json.loads(census).values())


def ledger_reached(ch: Any, erasure_id: str) -> list[dict[str, Any]]:
    """The stores reached that the erasure's latest ledger row keeps, with their counts."""
    return list(json.loads(_ledger(ch, "detail", erasure_id))["copies_reached"])


def derived_outside(ch: Any, erasure_id: str) -> int | None:
    """The rows other namespaces hold labelled with an erased name that the erasure's label
    reach plan left, as its latest ledger row keeps them (`derived_outside_scope`)."""
    return label_reach.outside(_ledger(ch, "detail", erasure_id))


def notice_documents(ch: Any, erasure_id: str) -> dict[str, int]:
    """The documents each owner notice of the erasure names, by source, as its latest
    ledger row keeps them."""
    notices = notices_of(json.loads(_ledger(ch, "detail", erasure_id) or "{}")) or []
    return {n.source: n.documents for n in notices}


def held_documents(ch: Any, org: str, erasure_id: str) -> tuple[int, dict[tuple[str, str], int]]:
    """The documents of the erasure legal holds kept, as `held_skipped` counts them for a
    reader who reads its counts (its waiting rows of any state), and those still waiting
    per (namespace, hold): a derived shadow's rows under its namespace, each row under the
    lowest hold it recorded, which is the hold `waiting_on_holds` names while that hold
    stays active. A person erasure's derived documents wait apart and are left out."""
    rows = _rows(
        ch,
        "SELECT namespace, state, hold_ids FROM loom.erasure_hold_waits FINAL"
        " WHERE org = {org:String} AND erasure_id = {rid:UUID}"
        " AND scope_type NOT IN ('speaker_derived', 'speaker_derived_scrub')",
        {"org": org, "rid": erasure_id},
    )
    waiting: dict[tuple[str, str], int] = {}
    for namespace, state, holds in rows:
        if state == "waiting" and holds:
            key = (target_of(str(namespace)), hold_label(min(int(h) for h in holds)))
            waiting[key] = waiting.get(key, 0) + 1
    return len(rows), waiting
