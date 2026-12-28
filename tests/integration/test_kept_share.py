"""A person shares a row kept in their own scope with `memory.update_by_id` and
`per_item_outcome: labelled`, in this process over HTTP (`per_item_writes`): x read the
copy `P`, whose list names x and l, and keeps a row in `eng`, which r reads too.

The share stores the row's next version without x's kept entry and with `P`'s item: l
reads it, r does not, and the answer counts r. Beside a shared version of the key under
x's user, the share becomes the key's one current version; a kept row whose write named
`-` is filed under x's user, and its share leaves the version under `-` as it was. A
revision with no option keeps the row kept. Past `write_label_max_items` the share is
refused `share_width` with nothing stored, and from a token of x's that cannot write
`eng`, or once x's writer grant there is lowered to viewer, it is refused 403. A row whose
label also carries a person entry from a read made for x is refused
`audience_person_entry`. The Python SDK raises `LabelRefused` for both 422s, naming no
namespace. A share that also sends a value is refused `share_changes`, and
one into `eng` once an agent may read it, whose readers no list names, answers `withheld`
with the labelled message and counts none. The share's dry run answers its count and
stores nothing, neither a row nor a label set.
"""

from __future__ import annotations

from typing import Any

import pytest
from loom.errors import LabelRefused, from_response

from server.auth import namespace_labels
from server.core import grant_cache
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AUDIENCE_PERSON_ENTRY_TEXT,
    PER_ITEM_SHARE_TOO_WIDE_NEXT,
    PER_ITEM_SHARE_TOO_WIDE_TEXT,
)
from server.core.label_scope import label_identity
from server.memory.api.models_labels import WITHHELD_MESSAGES
from server.memory.store import label_sets
from server.settings import settings
from tests.integration._resources import grant_rows
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SHADOW,
    Writes,
    detail,
    kept_entries,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

SHARED = "Invoices close on the third working day."
KEPT = "Invoices close on the fifth working day this quarter."
# The person entry a bot's read made for x alone puts on what it writes.
FOR_X = "user:x/sa:w"


async def _kept(ws: Writes, *, beside: bool = False) -> str:
    """x's kept row of `close` under x's user, beside a shared one written first when
    `beside`; its memory id."""
    if beside:
        await ws.ok("close", SHARED, user_id="x")
    await ws.read(ws.w.item_p)
    out = await ws.ok("close", KEPT, user_id="x")
    assert out["withheld"]["reason"] == "derived_from_mirror", out
    return str(out["memory_id"])


async def _share(ws: Writes, memory_id: str, who: str = "xw", **more: Any) -> Any:
    body = {"memory_id": memory_id, "per_item_outcome": "labelled", **more}
    return await ws.w.http.post(
        "/v1/memory.update_by_id",
        json={"org": ws.w.org, **body},
        headers={"Authorization": f"Bearer {ws.w.tokens[who]}"},
    )


async def _sides(ws: Writes) -> list[tuple[str, str, bool]]:
    rows = await ws.heads("close")
    return sorted((r["namespace"], r["value"], bool(kept_entries(r["entries"]))) for r in rows)


async def _with_entry_for_x(ws: Writes) -> None:
    """x's kept row of `close` stored again a version up, its label also carrying the
    person entry of a read made for x (`FOR_X`), its label set stored first under its own
    id, as a write stores it."""
    w = ws.w
    (head,) = [h for h in await ws.heads("close") if kept_entries(h["entries"])]
    item_set = int(head["item_set_id"])
    entries = tuple(sorted({*head["entries"], FOR_X}))
    label = label_identity(entries, item_set)
    await label_sets.insert_set(
        w.org, SHADOW, label, entries, actor="x", held=None, item_set_id=item_set, item_count=1
    )
    # The filter sits in a subquery: beside the REPLACE, the columns name their aliases.
    await w.store.execute(
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " {label:UInt64} AS label_set_id, {entries:Array(String)} AS input_namespaces)"
        " FROM (SELECT * FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {shadow:String} AND memory_key = 'close' AND tombstoned_at IS NULL)",
        {"org": w.org, "shadow": SHADOW, "label": label, "entries": list(entries)},
    )
    namespace_labels.drop_shadow_sets(w.org, SHADOW)


async def _lower_writer(ws: Writes) -> None:
    """x's writer grant on `eng` lowered to viewer, a version up: x still reads `eng`, and
    the grant caps the writer claim of x's token."""
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    row = {"org": ws.w.org, "namespace": ENG, "subject": "x", "role": "viewer", "version": 3}
    await grant_rows(ws.w.store, [{**row, **granted, "revoked_at": None}])
    grant_cache.clear()


async def _value(ws: Writes, who: str) -> str | None:
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "close", "user_id": "x"}
    body["include_per_item"] = True  # another writer's row too
    got = await ws.w.ok(who, "memory.get", body)
    return str(got["value"]) if got["found"] else None


async def test_a_share_serves_the_readers_its_items_admit_and_counts_the_rest(
    writes: Writes,  # noqa: F811
) -> None:
    memory_id = await _kept(writes)
    r = await _share(writes, memory_id)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["updated"] and (out["withheld"], out["withheld_from_readers"]) == (None, 1), out
    (head,) = await writes.heads("close")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "x")
    assert kept_entries(head["entries"]) == []
    assert await writes.items_of(int(head["item_set_id"])) == {writes.w.item_p}
    assert await _value(writes, "l") == KEPT
    assert await _value(writes, "r") is None


async def test_a_shares_dry_run_answers_its_count_and_stores_nothing(
    writes: Writes,  # noqa: F811
) -> None:
    memory_id = await _kept(writes, beside=True)
    before = await _sides(writes)
    sets = (
        "SELECT count() AS n FROM loom.label_sets FINAL WHERE org = {org:String}"
        " SETTINGS select_sequential_consistency = 1"
    )
    stored = await writes.w.store.query_one(sets, {"org": writes.w.org})
    r = await _share(writes, memory_id, dry_run=True)
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["updated"], out["dry_run"]) == (False, True), out
    assert (out["withheld"], out["withheld_from_readers"]) == (None, 1), out
    assert await _sides(writes) == before
    assert await writes.w.store.query_one(sets, {"org": writes.w.org}) == stored
    assert await _value(writes, "r") == SHARED
    shared = (await _share(writes, memory_id)).json()
    assert (shared["updated"], shared["withheld_from_readers"]) == (True, 1), shared


async def test_a_shared_kept_revision_is_the_keys_one_current_version(
    writes: Writes,  # noqa: F811
) -> None:
    memory_id = await _kept(writes, beside=True)
    assert await _value(writes, "r") == SHARED
    r = await _share(writes, memory_id)
    assert r.status_code == 200, r.text
    assert await _sides(writes) == [(SHADOW, KEPT, False)]
    assert await _value(writes, "l") == KEPT
    assert await _value(writes, "r") is None


async def test_a_share_of_a_row_filed_under_its_person_leaves_the_version_under_dash(
    writes: Writes,  # noqa: F811
) -> None:
    """x's kept write named `-` and was filed under x's user beside the shared version
    under `-`: the share is the key's one current version under x's user, and leaves the
    version under `-`, which carries none of its items, as it was for that identity's
    readers."""
    await writes.ok("close", SHARED)
    await writes.read(writes.w.item_p)
    memory_id = str((await writes.ok("close", KEPT))["memory_id"])
    r = await _share(writes, memory_id)
    assert r.status_code == 200, r.text
    rows = await writes.heads("close")
    assert sorted((h["namespace"], h["user_id"], h["value"]) for h in rows) == sorted(
        [(ENG, "-", SHARED), (SHADOW, "x", KEPT)]
    )
    assert await _value(writes, "l") == KEPT
    assert await _value(writes, "r") is None
    for who in ("l", "r"):
        body = {"namespace": ENG, "agent": AGENT, "memory_key": "close"}
        assert (await writes.w.ok(who, "memory.get", body))["value"] == SHARED, who


async def test_a_revision_with_no_option_keeps_the_row_kept(
    writes: Writes,  # noqa: F811
) -> None:
    memory_id = await _kept(writes, beside=True)
    body = {"memory_id": memory_id, "value": f"{KEPT} Checked."}
    assert (await writes.w.ok("xw", "memory.update_by_id", body))["updated"]
    assert await _sides(writes) == sorted(
        [(ENG, SHARED, False), (SHADOW, f"{KEPT} Checked.", True)]
    )
    assert await _value(writes, "r") == SHARED


async def test_a_share_past_its_width_is_refused_and_stores_nothing(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory_id = await _kept(writes, beside=True)
    before = await _sides(writes)
    monkeypatch.setattr(settings, "write_label_max_items", 0)
    r = await _share(writes, memory_id)
    assert r.status_code == 422, r.text
    got = detail(r)
    assert (got["reason"], got["cause"]) == ("per_item_label_over_limit", "share_width")
    assert got["next_step"] == PER_ITEM_SHARE_TOO_WIDE_NEXT
    err = from_response(r.json(), r.status_code)
    assert type(err) is LabelRefused
    assert (err.reason, err.namespaces, err.detail["cause"]) == (
        "per_item_label_over_limit",
        (),
        "share_width",
    )
    assert PER_ITEM_SHARE_TOO_WIDE_TEXT in r.text and writes.w.item_p.source_uri not in r.text
    assert await _sides(writes) == before
    assert await _value(writes, "r") == SHARED


async def test_a_share_from_a_token_that_cannot_write_the_target_is_refused(
    writes: Writes,  # noqa: F811
) -> None:
    """x's viewer token reads the kept row and cannot write `eng`: the op's role refuses the
    share before any row is read, so it names no item, stores nothing and answers x as it
    answers r, who may not read the row."""
    memory_id = await _kept(writes, beside=True)
    before = await _sides(writes)
    r = await _share(writes, memory_id, who="x")
    refused = detail(r)
    assert (r.status_code, refused["code"]) == (403, "AUTH_INSUFFICIENT"), r.text
    assert refused["message"].startswith("role WRITER required"), r.text
    assert writes.w.item_p.source_uri not in r.text
    r = await _share(writes, memory_id, who="r")
    assert (r.status_code, detail(r)) == (403, refused), r.text
    assert await _sides(writes) == before


async def test_a_share_after_the_persons_writer_grant_is_lowered_is_refused(
    writes: Writes,  # noqa: F811
) -> None:
    """x's writer grant on `eng` is lowered to viewer once the row is kept: x still reads
    it, and the share from x's writer token is refused 403 `writer_required`, naming no
    item and storing nothing."""
    memory_id = await _kept(writes, beside=True)
    before = await _sides(writes)
    await _lower_writer(writes)
    r = await _share(writes, memory_id)
    assert (r.status_code, detail(r)["reason"]) == (403, "writer_required"), r.text
    assert writes.w.item_p.source_uri not in r.text
    assert await _sides(writes) == before
    assert await _value(writes, "r") == SHARED


async def test_a_share_of_a_row_with_a_person_entry_from_a_read_for_x_is_refused(
    writes: Writes,  # noqa: F811
) -> None:
    """A kept row whose label also carries the person entry of a read made for x alone
    stays x's: the share is refused 422 `audience_person_entry` with its text, names no
    item and stores nothing."""
    memory_id = await _kept(writes, beside=True)
    await _with_entry_for_x(writes)
    before = await _sides(writes)
    r = await _share(writes, memory_id)
    assert (r.status_code, detail(r)["reason"]) == (422, "audience_person_entry"), r.text
    assert AUDIENCE_PERSON_ENTRY_TEXT in r.text and writes.w.item_p.source_uri not in r.text
    err = from_response(r.json(), r.status_code)
    assert type(err) is LabelRefused
    assert (err.reason, err.namespaces) == ("audience_person_entry", ())
    assert await _sides(writes) == before
    assert await _value(writes, "r") == SHARED


async def test_a_share_that_also_sends_a_value_is_refused_and_stores_nothing(
    writes: Writes,  # noqa: F811
) -> None:
    memory_id = await _kept(writes, beside=True)
    before = await _sides(writes)
    r = await _share(writes, memory_id, value=f"{KEPT} Checked.")
    assert r.status_code == 422, r.text
    assert (detail(r)["reason"], detail(r)["field"]) == ("share_changes", "value")
    assert writes.w.item_p.source_uri not in r.text
    assert await _sides(writes) == before
    assert await _value(writes, "r") == SHARED


async def test_a_share_whose_readers_cannot_be_counted_answers_withheld(
    writes: Writes,  # noqa: F811
) -> None:
    """An agent's grant on `eng` leaves its readers uncounted: the share is stored for the
    readers `P`'s list admits and answers the labelled `withheld`, with no count."""
    memory_id = await _kept(writes)
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    agent = {"namespace": ENG, "subject": "agent:helper", "role": "viewer", "version": 1}
    await grant_rows(
        writes.w.store, [{"org": writes.w.org, **agent, **granted, "revoked_at": None}]
    )
    r = await _share(writes, memory_id)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["updated"] and out["withheld_from_readers"] is None, out
    held = out["withheld"]
    assert held["message"] == WITHHELD_MESSAGES[("labelled", "derived_from_mirror")], out
    assert held["kept_in"] is None
    assert await _sides(writes) == [(SHADOW, KEPT, False)]
    assert await _value(writes, "l") == KEPT
    assert await _value(writes, "r") is None
