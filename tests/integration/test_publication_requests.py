"""A person's request to publish a row kept for them, in this process over HTTP
(`publication_world`).

x, who cannot publish x's kept row, asks the people who could: the request names l, who
reads that row alone, by id and never by search, previews and confirms its disclosure, which closes the request as
published, or declines it, which x's drawer and worklist show. A target no one could
publish to is refused `no_publisher`, a dry run stores nothing, and only a dry run may
leave the target out. Any caller but the row's person is answered as for a missing row,
and a decline of a request that does not name the caller as for a missing request. A
holder's disclosure to another target than the request's answers as for a missing row and
leaves the request open. A row kept in x's personal namespace, which l holds no grant
on, is read by id and published by l through the request alone, while every other op l
sends by its id answers as for a missing row; once x could publish it, x's own request
names x, and x publishes it to the request's target alone. Once x shares the kept row, its
declined request leaves x's worklist, since no request can name the row. Once x publishes
the kept row to `eng`, the copy stored there under the row's id is the row a read by id
answers: no request can name the kept row either, and its declined request leaves x's
worklist too. A declined request of a row kept in a namespace that is then soft-deleted
leaves x's worklist of it, as no op addressed by an id finds an id there, until the
namespace is registered active again.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from server.core.datetimes import naive_utc_now
from server.core.errors import DISCLOSURE_TARGET_TEXT, NO_PUBLISHER_TEXT
from tests.integration._resources import register_rows
from tests.integration.per_item_world import R1, email
from tests.integration.publication_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SESSION,
    TEXT,
    Requesting,
    detail,
    item_id,
    kept_entries,
    per_item,
    requesting,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

# A namespace l does not write.
T2 = "eng-two"
# x's personal namespace, which l holds no grant on.
HOME = "personal-x"  # the namespace Loom provisions for x
NEXT = "The list price rises five percent next quarter."
# The text of a second kept row: one that restates `TEXT` is merged into the first.
OTHER = "The warehouse lease ends in the spring of next year."


def _missing(r: httpx.Response, memory_id: str) -> tuple[int, str]:
    """An answer's status and body with the id it names and its request id blanked: what
    the answers for two ids share when neither confirms the id exists."""
    body = r.text.replace(memory_id, "<id>")
    rid = r.headers.get("X-Request-Id")
    return r.status_code, body.replace(rid, "<request>") if rid else body


async def _kept_at_home(d: Requesting, key: str, **more: Any) -> str:
    """x's row of `key` kept in x's personal namespace after reading `P`, written with a
    token of x's sign-in session that reaches it (`xh`) and the `memory.set`
    fields `more`; its memory id."""
    home = {"namespace": HOME, "owner_email": "x", "contact_email": email("x")}
    return await _kept_in(d, home, "xh", key, **more)


async def _kept_in(d: Requesting, named: dict[str, str], token: str, key: str, **more: Any) -> str:
    """x's row of `key` kept after reading `P` in a namespace x writes that mirrors nothing,
    registered with the name and owner `named` gives its row, written with a token of x's
    sign-in session that reaches it, stored as `token`, and the `memory.set` fields `more`;
    its memory id."""
    w, namespace = d.w, named["namespace"]
    now = naive_utc_now()
    account = {"org": w.org, "password_hash": "", "description": "", "tags": [], "active": True}
    account |= {"visibility": "private", "created_at": now, "updated_at": now}
    await register_rows(w.store, [{**account, **named}])
    await d.grant("x", namespace, "writer")
    w.tokens[token] = mint_token(
        subject="x",
        org=w.org,
        namespaces=[ENG, R1, namespace],
        roles=["writer"],
        is_service_account=False,
        session_id=SESSION,
        first_party=True,
    )
    await d.writes.read(w.item_p)
    body = {"namespace": namespace, "agent": AGENT, "memory_key": key, "value": TEXT}
    r = await d.call(token, "memory.set", {**body, "per_item_outcome": "kept", **more})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["withheld"]["kept_in"] == {"namespace": namespace, "user_id": "x"}, out
    return str(out["memory_id"])


async def _home_state(d: Requesting, memory_id: str) -> dict[str, Any]:
    """The row's request to `eng` as x's drawer reads it."""
    r = await d.request(memory_id, ENG, dry_run=True, who="xh")
    assert r.status_code == 200, r.text
    return dict(r.json()["request"])


async def test_a_holder_reads_the_requested_row_alone_and_publishes_it(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    other = await d.kept("kept-other", w.item_p, value=OTHER)
    assert other != memory_id
    assert not (await d.read("ld", memory_id))["found"]
    label = (await d.read("xw", memory_id))["label"]
    assert (label["can_disclose"], label["can_request_publication"]) == (False, True)

    request = await d.opened(memory_id)
    check = await d.request(memory_id, dry_run=True)
    assert check.json()["mirrored"] is True
    assert request["holders"] == ["l"]
    # Right after the open: the opening moved the count, so no stale count hides it.
    got = await d.read("ld", memory_id)
    assert got["found"] and got["value"] == TEXT, got
    assert got["mirrored"] is True
    # A personal token can read the requested version without the dashboard's disclosure preview.
    w.tokens["la"] = mint_token(
        subject="l",
        org=w.org,
        namespaces=[ENG, R1],
        roles=["admin"],
        is_service_account=False,
        session_id="l-session",
        first_party=True,
    )
    hidden = await d.read("la", other)
    assert not hidden["found"] and not hidden.get("mirrored")
    served_row = await d.read("la", memory_id)
    assert served_row["found"] and served_row["value"] == TEXT, served_row
    assert served_row["mirrored"] is True
    assert not (await d.read("ld", other))["found"]
    assert not (await d.read("r", memory_id))["found"]
    (line,) = await d.requests_view()
    assert (line["request_id"], line["memory_id"], line["target"]) == (
        request["request_id"],
        memory_id,
        ENG,
    )
    assert line["items"] == [item_id(w.item_p)] and line["requester"] == "x"

    preview = await d.preview(memory_id, who="ld")
    assert preview.status_code == 200, preview.text
    assert preview.json()["mirrored"] is True
    done = await d.confirm(memory_id, preview.json()["disclosure_preview"], who="ld")
    assert done.status_code == 200 and done.json()["updated"] is True, done.text
    heads = await d.writes.heads("kept-plan")
    copies = [h for h in heads if not kept_entries(h["entries"])]
    assert len(copies) == 1 and copies[0]["value"] == TEXT, heads
    assert (await d.state(memory_id))["state"] == "published"
    listed = await d.call(
        "ld", "governance.labelled_list", {"namespace": ENG, "view": "disclosures"}
    )
    assert [r["from_memory_id"] for r in listed.json()["disclosures"]] == [memory_id], listed.text
    # Closed: l is no longer named, so the kept row is x's alone again.
    assert await d.requests_view() == []


async def _declined(d: Requesting, namespace: str = ENG, who: str = "xw") -> int:
    """How many declined requests x's worklist of `namespace` lists to x's token `who`."""
    body = {"namespace": namespace, "kinds": ["publication_declined"]}
    listed = await d.call(who, "namespace.worklist", body)
    assert listed.status_code == 200, listed.text
    (kind,) = [k for k in listed.json()["kinds"] if k["kind"] == "publication_declined"]
    return int(kind["total"])


async def test_a_decline_is_shown_to_the_person_and_ends_the_holders_read(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    request = await d.opened(memory_id)
    assert (await d.read("ld", memory_id))["found"]
    assert await d.decline(request["request_id"])
    assert not await d.decline(request["request_id"])
    state = await d.state(memory_id)
    assert state["state"] == "declined" and state["closed_at"], state
    assert not (await d.read("ld", memory_id))["found"]
    assert await _declined(d) == 1


async def test_a_declined_request_leaves_the_worklist_once_its_row_is_shared(
    requesting: Requesting,  # noqa: F811
) -> None:
    """x's share of the kept row is the row's next version under the same id, without x's
    kept entry: `memory.publish_request` answers it as a missing row, so no request can
    settle the declined one, and x's worklist leaves it out."""
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    request = await d.opened(memory_id)
    assert await d.decline(request["request_id"])
    assert await _declined(d) == 1
    share = {"memory_id": memory_id, "per_item_outcome": "labelled"}
    shared = await d.call("xw", "memory.update_by_id", share)
    assert shared.status_code == 200 and shared.json()["updated"] is True, shared.text
    (head,) = await d.writes.heads("kept-plan")
    assert kept_entries(head["entries"]) == [], head
    assert (await d.read("xw", memory_id))["found"]
    asked = await d.request(memory_id, ENG, dry_run=True)
    assert asked.status_code == 200 and asked.json()["found"] is False, asked.text
    assert await _declined(d) == 0


async def test_a_declined_request_leaves_the_worklist_once_the_person_published_the_row(
    requesting: Requesting,  # noqa: F811
) -> None:
    """x's own disclosure of the kept row to `eng` stores its copy in `eng` under the row's
    id, beside the kept row: a read by id answers the copy, so `memory.publish_request`
    answers the row as a missing one, no request can settle the declined one, and x's
    worklist leaves it out."""
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    request = await d.opened(memory_id)
    assert await d.decline(request["request_id"])
    assert await _declined(d) == 1
    # x now holds `eng`'s declassify role and writes it, as l does.
    await d.grant("x", ENG, "admin", version=3)
    await d.disclose(memory_id)
    heads = await d.writes.heads("kept-plan")
    assert sorted(len(kept_entries(h["entries"])) for h in heads) == [0, 1], heads
    listed = await d.call(
        "ld", "governance.labelled_list", {"namespace": ENG, "view": "disclosures"}
    )
    assert listed.status_code == 200, listed.text
    # The copy `eng`'s readers read carries the id of the kept row it was published from.
    (copy,) = listed.json()["disclosures"]
    assert (copy["memory_id"], copy["from_memory_id"]) == (memory_id, memory_id), copy
    asked = await d.request(memory_id, ENG, dry_run=True)
    assert asked.status_code == 200 and asked.json()["found"] is False, asked.text
    assert await _declined(d) == 0


async def test_a_declined_request_leaves_the_worklist_while_its_namespace_is_soft_deleted(
    requesting: Requesting,  # noqa: F811
) -> None:
    """x's declined request of a row kept in `eng-two` leaves x's worklist of `eng-two` once
    that namespace is soft-deleted: an op addressed by a memory id finds no id held there,
    so `memory.publish_request` answers the row as a missing one, though the kept row is
    stored as before. Registered active again, the namespace holds the id: the op finds the
    row and the worklist lists the request."""
    d = requesting
    team = {"namespace": T2, "owner_email": "", "contact_email": ""}
    memory_id = await _kept_in(d, team, "xt", "team-plan")
    opened = await d.request(memory_id, ENG, who="xt")
    assert opened.status_code == 200 and opened.json()["requested"] is True, opened.text
    assert await d.decline(opened.json()["request"]["request_id"])
    assert await _declined(d, T2, "xt") == 1

    deleted = await d.call("admin", "namespace.delete", {"namespace": T2})
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True, deleted.text
    asked = await d.request(memory_id, ENG, dry_run=True, who="xt")
    assert asked.status_code == 200 and asked.json()["found"] is False, asked.text
    assert await _declined(d, T2, "xt") == 0
    (head,) = await d.writes.heads("team-plan")
    assert head["namespace"] == f"{T2}~derived" and kept_entries(head["entries"]), head

    back = {"namespace": T2, "owner_email": "", "active": True}
    restored = await d.call("admin", "namespace.register", back)
    assert restored.status_code == 200 and restored.json()["registered"] is True, restored.text
    asked = await d.request(memory_id, ENG, dry_run=True, who="xt")
    assert asked.status_code == 200 and asked.json()["request"]["state"] == "declined", asked.text
    assert await _declined(d, T2, "xt") == 1


async def _keyed(
    d: Requesting, who: str, op: str, body: dict[str, Any], key: str
) -> httpx.Response:
    """`who`'s call of `op` sent with the idempotency key `key`."""
    sent = {"Authorization": f"Bearer {d.w.tokens[who]}", "Idempotency-Key": key}
    return await d.w.http.post(f"/v1/{op}", json={"org": d.w.org, **body}, headers=sent)


async def test_a_request_sent_again_with_its_key_answers_the_request_it_opened(
    requesting: Requesting,  # noqa: F811
) -> None:
    """`memory.publish_request` keeps no stored answer, so the same call sent again with
    its idempotency key runs the handler: it answers the request the first call opened,
    as one that was there already, and opens no other."""
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    body = {"memory_id": memory_id, "target": ENG}
    key = f"request-{uuid.uuid4()}"
    first = await _keyed(d, "xw", "memory.publish_request", body, key)
    again = await _keyed(d, "xw", "memory.publish_request", body, key)
    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert "X-Idempotent-Replay" not in first.headers, first.headers
    assert "X-Idempotent-Replay" not in again.headers, again.headers
    opened, repeat = first.json(), again.json()
    assert opened["requested"] is True and opened["request"]["state"] == "open", opened
    assert repeat["requested"] is False and repeat["holders"] == opened["holders"], repeat
    asked = ("request_id", "state", "target", "holders")
    assert [repeat["request"][f] for f in asked] == [opened["request"][f] for f in asked]
    stored = [(r["request_id"], r["state"]) for r in await d.stored()]
    assert stored == [(opened["request"]["request_id"], "open")], stored


async def test_a_decline_sent_again_with_its_key_answers_it_as_already_made(
    requesting: Requesting,  # noqa: F811
) -> None:
    """`memory.publish_decline` keeps no stored answer, so the same call sent again with
    its idempotency key runs the handler: the request is closed by then, so the answer is
    `declined: false`, and the request stays declined."""
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    request = await d.opened(memory_id)
    body = {"request_id": request["request_id"]}
    key = f"decline-{uuid.uuid4()}"
    first = await _keyed(d, "ld", "memory.publish_decline", body, key)
    again = await _keyed(d, "ld", "memory.publish_decline", body, key)
    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert "X-Idempotent-Replay" not in first.headers, first.headers
    assert "X-Idempotent-Replay" not in again.headers, again.headers
    assert (first.json()["declined"], again.json()["declined"]) == (True, False)
    state = await d.state(memory_id)
    assert state["state"] == "declined" and state["request_id"] == request["request_id"], state


async def test_no_holder_is_refused_and_a_dry_run_stores_nothing(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    for dry_run in (True, False):
        r = await d.request(memory_id, T2, dry_run=dry_run)
        assert r.status_code == 409, r.text
        assert detail(r)["reason"] == "no_publisher"
        assert NO_PUBLISHER_TEXT.format(target=T2) in r.text
    dry = await d.request(memory_id, ENG, dry_run=True)
    assert dry.status_code == 200 and dry.json()["holders"] == ["l"], dry.text
    assert dry.json()["request"] is None
    # Only a dry run may leave the target out.
    assert (await d.request(memory_id, None)).status_code == 422
    assert (await d.request(memory_id, None, dry_run=True)).json()["request"] is None
    assert await d.stored() == []


async def test_a_holder_whom_the_list_does_not_name_is_not_asked(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    # r administers `eng` too, and `P`'s list leaves r out.
    await d.grant("r", ENG, "admin", version=2)
    rd = d.dashboard("r", ENG)
    memory_id = await d.kept("kept-plan", w.item_p)
    request = await d.opened(memory_id)
    assert request["holders"] == ["l"]
    assert not (await d.read(rd, memory_id))["found"]
    assert await d.requests_view(rd) == []


async def test_a_requested_row_is_read_by_id_and_never_searched(
    requesting: Requesting,  # noqa: F811
) -> None:
    # A request admits its version on the live heads alone (`REQUESTED_TABLES`): a search,
    # with per-item rows or without them, reads none of it while l reads it by id.
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    await d.opened(memory_id)
    assert (await d.read("ld", memory_id))["found"]
    for with_items in (True, False):
        body = {"namespace": ENG, "query": "list price", "include_per_item": with_items}
        r = await d.call("ld", "memory.search", body)
        assert r.status_code == 200, r.text
        assert memory_id not in r.text, with_items


async def test_memory_publish_request_out_of_reach_answers_as_missing(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    for who in ("r", "ld"):
        held = await d.request(memory_id, ENG, who=who)
        missing = await d.request(str(uuid.uuid4()), ENG, who=who)
        assert held.status_code == missing.status_code == 200, held.text
        assert held.json() == missing.json() and held.json()["found"] is False, held.text
    assert await d.stored() == []


async def test_memory_publish_decline_out_of_reach_answers_as_missing(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    request = await d.opened(memory_id)
    for who in ("r", "xw"):
        assert not await d.decline(request["request_id"], who=who)
        assert not await d.decline(uuid.uuid4().hex, who=who)
    assert (await d.state(memory_id))["state"] == "open"


async def test_a_holders_disclosure_to_another_target_answers_as_missing(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    await d.grant("l", T2, "writer")
    ld = d.dashboard("l", ENG, T2)
    memory_id = await d.kept("kept-plan", w.item_p)
    unknown = str(uuid.uuid4())
    await d.opened(memory_id)
    for mid in (memory_id, unknown):
        preview = await d.preview(mid, target=T2, who=ld)
        assert preview.status_code == 200, preview.text
        assert preview.json()["updated"] is False, preview.text
        assert preview.json().get("disclosure_preview") is None, preview.text
    sent = {"items": [item_id(w.item_p)], "preview_sha256": "e" * 64}
    held = await d.confirm(memory_id, sent, target=T2, who=ld)
    missing = await d.confirm(unknown, sent, target=T2, who=ld)
    assert _missing(held, memory_id) == _missing(missing, unknown), held.text
    assert held.json()["updated"] is False, held.text
    assert all(h["namespace"] != T2 for h in await d.writes.heads("kept-plan"))
    assert (await d.state(memory_id))["state"] == "open"


async def test_a_row_kept_in_a_personal_collection_is_published_through_its_request(
    requesting: Requesting,  # noqa: F811
) -> None:
    d = requesting
    memory_id = await _kept_at_home(d, "home-plan")
    label = (await d.read("xh", memory_id))["label"]
    assert (label["can_disclose"], label["can_request_publication"]) == (False, True)
    drawer = await d.request(memory_id, None, dry_run=True, who="xh")
    assert drawer.status_code == 200, drawer.text
    assert (drawer.json()["request"], drawer.json()["holders"]) == (None, []), drawer.text

    opened = await d.request(memory_id, ENG, who="xh")
    assert opened.status_code == 200 and opened.json()["requested"] is True, opened.text
    assert opened.json()["holders"] == ["l"], opened.text
    # Right after the open, by id: no grant of l's reaches x's personal namespace.
    got = await d.read("ld", memory_id)
    assert got["found"] and got["value"] == TEXT, got
    (line,) = await d.requests_view()
    assert (line["memory_id"], line["target"]) == (memory_id, ENG)

    # Every op l sends by the row's id but its read and its disclosure to the request's
    # target answers as for a missing row, and stores nothing.
    await d.grant("l", T2, "writer")
    ld = d.dashboard("l", ENG, T2)
    unknown = str(uuid.uuid4())
    sent = (
        ("memory.update_by_id", {"disclosure": {"target": T2}, "dry_run": True}),
        ("memory.update_by_id", {"value": NEXT}),
        ("memory.verify", {}),
    )
    for op, body in sent:
        held = await d.call(ld, op, {"memory_id": memory_id, **body})
        missing = await d.call(ld, op, {"memory_id": unknown, **body})
        assert _missing(held, memory_id) == _missing(missing, unknown), (op, held.text)
    heads = await d.writes.heads("home-plan")
    assert [(h["value"], bool(kept_entries(h["entries"]))) for h in heads] == [(TEXT, True)]
    assert (await _home_state(d, memory_id))["state"] == "open"

    preview = await d.preview(memory_id, who=ld)
    assert preview.status_code == 200, preview.text
    done = await d.confirm(memory_id, preview.json()["disclosure_preview"], who=ld)
    assert done.status_code == 200 and done.json()["updated"] is True, done.text
    copies = [h for h in await d.writes.heads("home-plan") if h["namespace"] == ENG]
    assert len(copies) == 1 and copies[0]["value"] == TEXT, copies
    assert not kept_entries(copies[0]["entries"]), copies
    assert (await _home_state(d, memory_id))["state"] == "published"


async def test_a_holders_review_of_a_requested_decision_answers_as_missing(
    requesting: Requesting,  # noqa: F811
) -> None:
    """l reads x's requested decision, kept in x's personal namespace, by its id, yet l's
    confirm and l's correction with a wrong hash answer as for an id nobody holds, with no
    hash of the decision, and record no review."""
    d = requesting
    memory_id = await _kept_at_home(d, "home-decision")
    await d.writes.seed_labelled_decision("home-decision", HOME)
    opened = await d.request(memory_id, ENG, who="xh")
    assert opened.status_code == 200 and opened.json()["requested"] is True, opened.text
    got = await d.read("ld", memory_id)
    assert got["found"] and got["memory_type"] == "decision", got
    sha = str(got["content_sha256"])
    assert sha, got
    unknown = str(uuid.uuid4())
    confirm = {"namespace": ENG, "action": "confirm", "if_match_sha256": sha}
    correct = {"namespace": ENG, "action": "correct", "if_match_sha256": "0" * 64}
    for body in (confirm, {**correct, "fields": {"outcome": NEXT}}):
        held = await d.call("ld", "decision.review", {"memory_id": memory_id, **body})
        missing = await d.call("ld", "decision.review", {"memory_id": unknown, **body})
        assert held.status_code == 404, held.text
        assert _missing(held, memory_id) == _missing(missing, unknown), held.text
        assert "current_sha256" not in held.text and sha not in held.text, held.text
    mine = await d.call("xh", "memory.get_by_id", {"memory_id": memory_id, "include_reviews": True})
    assert mine.status_code == 200, mine.text
    assert mine.json()["reviews"] == [], mine.text
    assert (await _home_state(d, memory_id))["state"] == "open"


@pytest.mark.parametrize("can_write_home", [False, True])
async def test_a_person_named_in_their_own_request_publishes_to_its_target_alone(
    requesting: Requesting,  # noqa: F811
    can_write_home: bool,
) -> None:
    d = requesting
    # x now holds `eng`'s declassify role and writes it, as l does.
    await d.grant("x", ENG, "admin", version=3)
    memory_id = await _kept_at_home(d, "home-plan")
    if not can_write_home:
        await d.grant("x", HOME, "viewer", version=4)
    xd = d.dashboard("x", ENG, HOME, session=SESSION)
    opened = await d.request(memory_id, ENG, who="xh")
    assert opened.status_code == 200 and opened.json()["requested"] is True, opened.text
    assert sorted(opened.json()["holders"]) == ["l", "x"], opened.text
    label = (await d.read(xd, memory_id))["label"]
    # Only a direct disclosure prefers a writable home. The request names its target.
    assert (label["can_disclose"], label["disclosure_target"]) == (
        True,
        HOME if can_write_home else ENG,
    ), label
    assert label["can_request_publication"] is False, label

    preview = await d.preview(memory_id, who=xd)
    assert preview.status_code == 200, preview.text
    sent = preview.json()["disclosure_preview"]
    refused = await d.confirm(memory_id, sent, target=T2, who=xd)
    assert refused.status_code == 422, refused.text
    # A target no request names is refused against the row's own namespace.
    assert detail(refused)["message"] == DISCLOSURE_TARGET_TEXT.format(target=HOME)
    assert (await _home_state(d, memory_id))["state"] == "open"
    done = await d.confirm(memory_id, sent, who=xd)
    assert done.status_code == 200 and done.json()["updated"] is True, done.text
    copies = [h for h in await d.writes.heads("home-plan") if h["namespace"] == ENG]
    assert [c["value"] for c in copies] == [TEXT], copies
    assert (await _home_state(d, memory_id))["state"] == "published"
