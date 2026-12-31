"""A person's `memory.set` after reading restricted items, settled by the outcome table, in
this process over HTTP (`per_item_writes`): x read the copy `P`, whose list names x and l,
and writes into `eng`, which r reads too.

Asked for nothing, the write is kept for x: stored in `eng~derived` under x's user, its
label holding x's kept entry and carrying `P`'s item set, its answer saying where and why,
and x reads it back, where l and r do not. Asked for `labelled`, it is stored for the
readers `P`'s list admits: l reads it and r does not, the answer counting the one it
leaves out. A kept write that names another user is refused and stores nothing. A
revision of x's kept row asked for `labelled` keeps its items and drops the kept entry.
Bot w's write after reading `P` is labelled, read by x and l and by neither r nor bot b;
past `write_label_max_items`, after reading two copies open to anyone, it is withheld,
read by w's own token alone.

x's `memory.set_from_messages` after reading `P` keeps each fact it extracts for x, each
written row saying where, and is extracted in the request, deferred or not; one with no
such read is queued as asked. Its turns are kept with its facts: evidence rows and
raw-turn chunks in `eng~derived` under x's user, the chunks under the facts' label, served
to x through `memory.evidence` and the chunk leg of x's search, and to neither l nor r,
whose search finds none of them.
The extraction runs under the fake model of this process, which answers one fact per
`Note <key> reads <text>.` (`notes`).
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from server.core import instances
from server.core.label_scope import ItemRef
from server.knowledge.domain.access_list import AccessList, to_json
from server.memory.app import run_reads
from server.settings import settings
from tests.integration import _mirrored_copy
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    KEY,
    SESSION,
    SHADOW,
    Writes,
    administer,
    detail,
    kept_entries,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

TEXT = "The list price rises four percent next quarter."
# What x's capture says, by the key the fake model extracts each fact under (`notes`).
FACTS = {"list_price": "list prices rise next quarter", "export_date": "exports ship"}
SAID = " ".join(f"Note {key} reads {value}." for key, value in FACTS.items())
CAPTURE = {"user_id": "x", "session_id": "s-capture"}  # the identity of x's captured facts


async def _capture(writes: Writes, **more: Any) -> httpx.Response:  # noqa: F811
    """x's `memory.set_from_messages` of `SAID` into `eng`."""
    w = writes.w
    body = {"org": w.org, "namespace": ENG, "agent": AGENT, "session_id": CAPTURE["session_id"]}
    said = {"messages": [{"role": "user", "content": SAID}]}
    sent = {"Authorization": f"Bearer {w.tokens['xw']}"}
    return await w.http.post(
        "/v1/memory.set_from_messages", json={**body, **said, **more}, headers=sent
    )


async def test_a_write_a_reader_is_left_out_of_is_kept_for_its_person(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    out = await writes.ok("kept-note", TEXT)
    held = out["withheld"]
    assert held["reason"] == "derived_from_mirror", out
    assert held["kept_in"] == {"namespace": ENG, "user_id": "x"}
    assert held["items"] == [f"knowledge:{w.item_p.mirror}/{w.item_p.source_uri}"]
    assert out["withheld_from_readers"] is None and out["applied"] is None
    (head,) = await writes.heads("kept-note")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "x")
    assert kept_entries(head["entries"]) == ["user:x#kept"]
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}
    body = {"namespace": ENG, "agent": AGENT, "user_id": "x", "memory_key": "kept-note"}
    got = await w.ok("xw", "memory.get", body)
    assert got["found"] and got["value"] == TEXT
    # Kept in x's own scope: l, whom `P`'s list names, and r read it no more than any other.
    for who in ("l", "r"):
        assert not await writes.served(who, "kept-note", user_id="x"), who


async def test_a_labelled_request_is_stored_for_the_readers_every_list_admits(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    out = await writes.ok("labelled-note", TEXT, per_item_outcome="labelled")
    # r reads `eng` and `P`'s list leaves r out.
    assert (out["withheld"], out["withheld_from_readers"]) == (None, 1), out
    (head,) = await writes.heads("labelled-note")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "-")
    assert kept_entries(head["entries"]) == []
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}
    assert await writes.served("l", "labelled-note")
    assert not await writes.served("r", "labelled-note")


async def test_a_kept_write_that_names_another_user_is_refused(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    r = await writes.set("for-l", TEXT, user_id="l")
    assert (r.status_code, detail(r)["reason"]) == (422, "person_entry_user"), r.text
    assert await writes.heads("for-l") == []


async def test_a_labelled_revision_of_a_kept_row_drops_its_kept_entry(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("revised-note", TEXT)
    out = await writes.ok(
        "revised-note", f"{TEXT} Confirmed.", user_id="x", per_item_outcome="labelled"
    )
    assert out["withheld"] is None, out
    (head,) = await writes.heads("revised-note")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "x")
    assert kept_entries(head["entries"]) == []
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}


async def test_a_bots_write_is_read_by_those_its_items_admit(
    writes: Writes,  # noqa: F811
) -> None:
    await writes.bot_wrote("bot-item", "bot-note", TEXT)
    for who in ("x", "l"):
        assert await writes.served(who, "bot-note"), who
    for who in ("r", "b"):
        assert not await writes.served(who, "bot-note"), who


async def test_a_bots_write_past_the_item_width_is_read_by_the_bot_alone(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bot's withheld row is read by its writer identity alone. Its items are two
    copies whose lists admit anyone, the bot included, as a bot reads only copies whose
    lists admit it: the kept entry of its writer identity, not a list, keeps x, l, r and
    bot b out."""
    w = writes.w
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    shared = []
    for name in ("faq", "glossary"):
        row = await _mirrored_copy.document(
            w.org,
            w.p.mirror,
            f"gdrive:{name}#{w.p.source}",
            f"# {name}\n\nOpen to anyone.\n",
            title=name,
            access_json=to_json(AccessList(anyone=True)),
            tags=("source-id:" + w.p.source,),
        )
        shared.append(ItemRef(w.p.mirror, str(row["source_uri"])))
    sent = await writes.bot_run("bot-wide", *shared)
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "bot-wide", "value": TEXT}
    out = await w.ok("wr", "memory.set", body, **sent)
    held = out["withheld"]
    assert held["reason"] == "per_item_label_too_wide", out
    assert held["kept_in"] == {"namespace": ENG, "user_id": "-"}
    assert await writes.served("wr", "bot-wide")
    for who in ("x", "l", "r", "b"):
        assert not await writes.served(who, "bot-wide"), who


@pytest.mark.usefixtures("notes")
@pytest.mark.parametrize("own", [True, False], ids=["personal review", "shared review rule"])
async def test_a_restricted_capture_stays_out_of_review(
    writes: Writes,  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    own: bool,
) -> None:
    """A person requests review at home. A bot writes to a team that requires review."""
    w = writes.w
    await administer(w, mint_test_token, "x", SESSION)
    namespace = "x" if own else ENG
    await w.ok(
        "xa",
        "namespace.register",
        {
            "namespace": namespace,
            "owner_email": "x",
            "review_policy": "off" if own else "independent",
        },
    )
    body: dict[str, Any] = {
        "org": w.org,
        "namespace": namespace,
        "agent": AGENT,
        "messages": [{"role": "user", "content": SAID}],
    }
    if own:
        # The item recorder checks the current heartbeats as well as the cached fleet version.
        monkeypatch.setattr(instances, "live_rows", lambda: [instances.row()])
        source = await w.ok(
            "xa",
            "knowledge.get",
            {"namespace": ENG, "source_uri": w.p.public_uri, "include_per_item": True},
        )
        assert source["found"] and w.p.content.strip() in source["content"]
        reads = await run_reads.marked_reads(w.org, KEY, chain=False)
        assert {entry.item for entry in reads.items} == {w.item_p}
        token = w.tokens["xa"]
        headers: dict[str, str] = {}
        body.update(proposed=True, session_id=CAPTURE["session_id"])
    else:
        headers = await writes.bot_run("capture-review", w.item_p)
        token = w.tokens["wr"]
    response = await w.http.post(
        "/v1/memory.set_from_messages",
        json=body,
        headers={"Authorization": f"Bearer {token}", **headers},
    )
    assert response.status_code == 403, response.text[:400]
    error = detail(response)
    assert (error["code"], error["reason"]) == ("AUTH_INSUFFICIENT", "review_required")
    for key in FACTS:
        assert await writes.heads(key) == []
    message = error["message"]
    assert w.item_p.source_uri not in message and w.p.public_uri not in message
    assert "Keep the capture private with all source references" in message
    assert ("your review" if own else "namespace admin") in message
    assert "without proposed" not in message
    assert "under a user or a session" not in message


@pytest.mark.usefixtures("notes")
@pytest.mark.parametrize("asked", [{}, {"defer": True}], ids=["inline", "deferred"])
async def test_an_extraction_after_a_per_item_read_keeps_each_fact_for_its_person(
    writes: Writes,  # noqa: F811
    asked: dict[str, Any],
) -> None:
    """Fails when an extraction drawn from `P` stores a fact for every reader of `eng`,
    stores it without `P`'s item set or with another value, keeps it from x, answers a
    written row without saying where it is kept, or is queued, whose replay holds no token
    to attribute it to x's reads."""
    await writes.read(writes.w.item_p)
    r = await _capture(writes, **asked)
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    assert (out["deferred"], out["queue_id"]) == (False, ""), out
    written = out["written"]
    assert sorted(row["memory_key"] for row in written) == sorted(FACTS), out
    for row in written:
        key = row["memory_key"]
        held = row["withheld"]
        assert held["reason"] == "derived_from_mirror", row
        assert held["kept_in"] == {"namespace": ENG, "user_id": "x"}, row
        (head,) = await writes.heads(key)
        assert (head["namespace"], head["user_id"], head["value"]) == (SHADOW, "x", FACTS[key])
        assert kept_entries(head["entries"]) == ["user:x#kept"]
        assert await writes.items_of(int(head["item_set_id"])) == {writes.w.item_p}
        assert await writes.served("x", key, **CAPTURE)
        for who in ("l", "r"):
            assert not await writes.served(who, key, **CAPTURE), who


@pytest.mark.usefixtures("notes")
async def test_an_extraction_after_a_per_item_read_keeps_its_turns_with_its_facts(
    writes: Writes,  # noqa: F811
) -> None:
    """Fails when the turns of an extraction drawn from `P` are stored for every reader of
    `eng`: its evidence rows or raw-turn chunks stored in `eng`, under another user than
    its facts', or chunks without its facts' label; when `memory.evidence` of a kept fact
    serves x no turn, or serves l or r anything; when x's search serves no chunk of the
    turns, as it would for chunks under a label no reader holds; or when l's or r's search
    finds a chunk of the turns or a fact."""
    w = writes.w
    await writes.read(w.item_p)
    r = await _capture(writes)
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    session = {"org": w.org, "sid": CAPTURE["session_id"]}
    consistent = " SETTINGS select_sequential_consistency = 1"
    turns = await w.store.query_all(
        "SELECT namespace, user_id, toString(evidence_id) AS evidence_id"
        " FROM loom.memory_evidence WHERE org = {org:String} AND session_id = {sid:String}"
        + consistent,
        session,
    )
    assert {(t["namespace"], t["user_id"]) for t in turns} == {(SHADOW, "x")}, turns
    assert sorted(t["evidence_id"] for t in turns) == sorted(out["evidence_ids"]), out
    facts = await w.store.query_all(
        "SELECT DISTINCT label_set_id FROM loom.memory FINAL"
        " WHERE org = {org:String} AND memory_key IN {keys:Array(String)}"
        " AND tombstoned_at IS NULL" + consistent,
        {**session, "keys": sorted(FACTS)},
    )
    (label,) = [int(f["label_set_id"]) for f in facts]
    chunks = await w.store.query_all(
        "SELECT namespace, user_id, label_set_id, parent_memory_key FROM loom.memory_chunks"
        " WHERE org = {org:String} AND session_id = {sid:String}" + consistent,
        session,
    )
    assert chunks, "the turns were chunked"
    stored = {(c["namespace"], c["user_id"], int(c["label_set_id"])) for c in chunks}
    assert stored == {(SHADOW, "x", label)}, chunks
    assert {c["parent_memory_key"] for c in chunks} <= set(FACTS), chunks
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "list_price", **CAPTURE}
    shown = await w.ok("x", "memory.evidence", body)
    assert shown["found"] and [it["content"] for it in shown["items"]] == [SAID], shown
    search = {"namespace": ENG, "agent": AGENT, "query": FACTS["list_price"], "top_k": 10}
    hits = (await w.ok("x", "memory.search", search))["results"]
    chunk = f"chunk:{CAPTURE['session_id']}:"
    chunked = [h for h in hits if str(h.get("memory_key")).startswith(chunk)]
    assert chunked and {h.get("source") for h in chunked} == {"chunk"}, hits
    assert {h.get("parent_memory_key") for h in chunked} <= set(FACTS), chunked
    for who in ("l", "r"):
        assert not (await w.ok(who, "memory.evidence", body))["found"], who
        hits = (await w.ok(who, "memory.search", search))["results"]
        keys = [str(h.get("memory_key")) for h in hits]
        assert not [k for k in keys if k in FACTS or CAPTURE["session_id"] in k], (who, keys)


@pytest.mark.usefixtures("notes")
async def test_a_deferred_extraction_with_no_per_item_read_is_queued(
    writes: Writes,  # noqa: F811
) -> None:
    """Fails when a deferred extraction that no per-item read attributes is extracted in
    the request instead of queued as asked."""
    r = await _capture(writes, defer=True)
    assert r.status_code == 200, r.text[:400]
    out = r.json()
    assert out["deferred"] and out["queue_id"] and out["written"] == [], out
