"""What an agent refused on a pinned or protected memory puts in front of a person, against
a running server that requires sign-in: the `next` of a refusal, sent as given over HTTP and
through `loom_op`, files the request, the memory keeps its text until a person accepts it,
and the accept keeps the pin and the protection. No request text reaches the ledger, the
audit log or the worklist, a memory the caller may not read is neither listed nor counted,
and every request goes with its memory, its namespace, its people and its sessions.

Runs under both authorities (the `integration-postgres` job names the file). Skips without
LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text, sha256_text, sha256_value
from server.erasure.app import saga_steps
from server.erasure.store import census
from server.memory.domain import change_requests as domain
from server.memory.domain.labels import LabelSet
from server.memory.domain.protection import RefusedChange
from server.memory.store import change_requests as store
from tests.integration import _in_process
from tests.integration._eventually import wait_until
from tests.integration._spawn import loom_server
from tests.integration.test_memory_protection import (
    AGENT,
    ANN,
    KEY,
    NS,
    OTHER,
    TEXT,
    _note,
    _Team,
)

THIRD = "Refunds take a fortnight."
STEP = "change_requests.delete"


@pytest.fixture(scope="module")
def signed_in(control_plane_url: str) -> Iterator[str]:
    """A second server on the same store that requires sign-in: without it no call can be
    told from a person's."""
    posture = {"LOOM_AUTH_REQUIRED": "true", "LOOM_BACKGROUND_WORKERS": "off"}
    with loom_server("change-requests", posture) as url:
        yield url


class _Asked(_Team):
    """`_Team`, with the calls that ask, list and decide."""

    def as_given(self, who: str, call: dict[str, Any]) -> dict[str, Any]:
        """A refusal's `next`, sent with nothing added."""
        token = {"Authorization": f"Bearer {self.tokens[who]}"}
        r = self.http.post(f"/v1/{call['op']}", json=call["arguments"], headers=token)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json())

    def mcp_as_given(self, call: dict[str, Any]) -> dict[str, Any]:
        """The `next` of a refusal over MCP, sent with ann's token and nothing added."""
        params = {"name": call["tool"], "arguments": call["arguments"]}
        r = self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
            headers={
                "Authorization": f"Bearer {self.tokens['ann']}",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r.status_code == 200, r.text[:400]
        return dict(r.json()["result"]["structuredContent"])

    def ask(self, memory_id: str, value: str = OTHER, **more: Any) -> dict[str, Any]:
        return self.call(
            "bot", "memory.suggest_change", memory_id=memory_id, value=value, agent="bot", **more
        )

    def cards(self, who: str = "ann", **more: Any) -> dict[str, Any]:
        """The cards, counted now: another replica's answer may be older."""
        return self.call(who, "memory.change_requests", fresh=True, **more)

    def decide(self, who: str, card: dict[str, Any], decision: str, nth: int = 0) -> Any:
        return self.post(
            who,
            "memory.change_request_decide",
            memory_id=card["memory_id"],
            fingerprint=card["suggestions"][nth]["fingerprint"],
            decision=decision,
            if_version=card["current"]["version_text"],
        )


@pytest.fixture
def team(signed_in: str, mint_test_token: Callable[..., str], ch_client: Any) -> Iterator[_Asked]:
    made = _Asked(signed_in, mint_test_token, ch_client)
    try:
        yield made
    finally:
        made.http.close()


def _detail(r: Any) -> dict[str, Any]:
    said = r.json()
    return dict(said.get("detail", said))


@pytest.mark.parametrize("transport", ["http", "loom_op"])
def test_send_next_as_given_then_accept_keeps_pin_and_protection(
    team: _Asked, transport: str
) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    if transport == "http":
        refused = _detail(team.post("bot", "memory.update", memory_key=KEY, value=OTHER))
        said = team.as_given("bot", refused["next"])
    else:
        refused = team.mcp("memory.update", memory_key=KEY, value=OTHER)
        assert refused["next"]["tool"] == "loom_op"
        said = team.mcp_as_given(refused["next"])
    assert refused["code"] == "LOCKED" and "send `next`" in refused["message"], refused
    assert (said["recorded"], said["asked"], said["agents"]) == (True, 1, 1)
    assert team.head(mid).value == TEXT

    listed = team.cards()
    [card] = listed["cards"]
    [change] = card["suggestions"]
    assert (listed["total"], card["memory_id"], card["may_decide"]) == (1, mid, True)
    assert (card["current"]["value"], change["action"], change["value"]) == (TEXT, "text", OTHER)
    assert not change["changed_by"]
    assert not team.cards("bot")["cards"][0]["may_decide"]
    waiting = team.call("ann", "namespace.worklist", kinds=["change_request"])
    assert [e["target_key"] for e in waiting["entries"]] == [KEY]
    assert OTHER not in json.dumps(waiting) and TEXT not in json.dumps(waiting)

    decided = team.decide("ann", card, "accept")
    assert decided.json() == {"decided": True, "state": "accepted"}, decided.text[:400]
    head = team.head(mid)
    assert (head.value, head.pinned, head.pinned_by) == (OTHER, True, "")
    assert head.actor == f"human:{ANN}"
    team.refused(mid, "text", team.post("bot", "memory.update", memory_key=KEY, value=TEXT))
    assert team.cards()["cards"] == []
    _no_request_text(team)


def _no_request_text(team: _Asked) -> None:
    """Neither the ledger nor the audit log of the org holds a text asked for."""

    def rows(table: str, about: str) -> list[str]:
        return [
            str(r)
            for r in team.ch.query(
                f"SELECT * FROM {table} WHERE org = {{o:String}}",
                settings={"select_sequential_consistency": 1},
                parameters={"o": team.org},
            ).result_rows
            if about in str(r)
        ]

    for table, about in (
        ("loom.agent_events", "memory.change_request_decide"),
        ("loom.audit_log", "memory.change_request"),
    ):
        assert wait_until(lambda t=table, a=about: bool(rows(t, a)), max_wait=30), table
        assert not [r for r in rows(table, "") if OTHER in r], table


def test_a_rejected_change_is_not_filed_again(team: _Asked) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    team.ask(mid)
    [card] = team.cards()["cards"]
    assert team.decide("ann", card, "reject").json()["decided"]
    assert team.cards()["total"] == 0
    refused = _detail(team.post("bot", "memory.set", **_note(OTHER)))
    assert "next" not in refused and refused["rejected_on"] == str(naive_utc_now().date())
    assert "A person rejected this change on" in refused["message"]
    again = team.ask(mid, "Refunds  take ten days. ")  # the same change, spaced otherwise
    assert (again["recorded"], again["rejected_on"]) == (False, refused["rejected_on"])
    late = team.decide("ann", card, "accept").json()
    assert late == {"decided": False, "state": "rejected"}
    # Another text is another change.
    assert team.ask(mid, THIRD)["recorded"]


def test_two_rejects_sent_together_record_one_decision(team: _Asked) -> None:
    """Fails when two rejects of one change in flight together are both recorded. The one
    that waited for the change's claim reads the other one's decision and answers its
    state, and the audit log holds one `memory.change_request` row for the two."""
    mid = team.set("ann", pinned=True)["memory_id"]
    team.ask(mid)
    [card] = team.cards()["cards"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(lambda _: team.decide("ann", card, "reject"), range(2)))
    assert [a.status_code for a in answers] == [200, 200], [a.text[:300] for a in answers]
    said = sorted((a.json()["decided"], a.json()["state"]) for a in answers)
    assert said == [(False, "rejected"), (True, "rejected")]

    def recorded() -> int:
        counted = team.ch.query(
            "SELECT count() FROM loom.audit_log "
            "WHERE org = {o:String} AND event_type = 'memory.change_request'",
            settings={"select_sequential_consistency": 1},
            parameters={"o": team.org},
        )
        return int(counted.result_rows[0][0])

    assert wait_until(lambda: recorded() >= 1, max_wait=30)
    assert recorded() == 1


def test_a_rejection_outlives_a_thousand_later_asks(team: _Asked) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    team.ask(mid)
    [card] = team.cards()["cards"]
    assert team.decide("ann", card, "reject").json()["decided"]
    fingerprint = card["suggestions"][0]["fingerprint"]
    _put([_row(team.org, mid, 0, fingerprint=fingerprint, requester=f"r-{n}") for n in range(1001)])
    refused = _detail(team.post("bot", "memory.update", memory_key=KEY, value=OTHER))
    assert "next" not in refused and refused["rejected_on"], refused
    assert not team.ask(mid)["recorded"]


@pytest.mark.parametrize("said", ["value", "reason"])
def test_a_deleted_text_is_not_filed(team: _Asked, said: str) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    team.set("bot", THIRD, memory_key="fortnight")
    team.call("bot", "memory.delete", agent="notes", memory_key="fortnight")
    sent = {"value": OTHER} | {said: THIRD}
    r = team.post("bot", "memory.suggest_change", memory_id=mid, **sent)
    assert (r.status_code, _detail(r)["reason"]) == (422, "forgotten"), r.text[:400]
    assert _stored(team.ch, team.org) == []


def test_a_restore_beside_a_pin_does_not_hand_back_the_deleted_text(team: _Asked) -> None:
    other = {"namespace": "open"}
    team.set("bot", OTHER, agent="bot", **other)
    team.call("bot", "memory.delete", agent="bot", memory_key=KEY, **other)
    team.set("ann", pinned=True, **other)
    r = team.post("bot", "memory.restore", agent="bot", memory_key=KEY, **other)
    refused = _detail(r)
    assert (r.status_code, refused["code"]) == (409, "PINNED_CONFLICT"), r.text[:400]
    assert "next" not in refused and OTHER not in r.text


def test_no_text_of_a_high_memory_is_filed_or_shown(team: _Asked) -> None:
    """Its reads are audited, whatever its text looks like."""
    high = team.set("ann", memory_key="high", pinned=True, sensitivity="high")["memory_id"]
    refused = _detail(team.post("bot", "memory.update", memory_key="high", value=OTHER))
    assert refused["code"] == "LOCKED" and "next" not in refused, refused
    r = team.post("bot", "memory.suggest_change", memory_id=high, value=OTHER)
    assert (r.status_code, _detail(r)["reason"]) == (422, "high_sensitivity"), r.text[:400]
    # A text its writer labels, refused beside a pin that is not `high`.
    mid = team.set("ann", pinned=True)["memory_id"]
    beside = _note(OTHER, agent="other", sensitivity="high")
    refused = _detail(team.post("bot", "memory.set", **beside))
    assert refused["pinned_blocker_id"] == mid and "next" not in refused, refused

    # A memory labelled after the ask.
    team.ask(mid, reason="the bank wrote it")
    team.set("ann", pinned=True, sensitivity="high")
    [card] = team.cards()["cards"]
    [change] = card["suggestions"]
    assert card["current"]["withheld"] and (change["value"], change["reason"]) == (None, "")
    r = team.decide("ann", card, "accept")
    assert (r.status_code, _detail(r)["reason"]) == (422, "high_sensitivity"), r.text[:400]
    assert team.decide("ann", card, "reject").json()["decided"]


def test_a_text_utf8_cannot_encode_is_refused(team: _Asked) -> None:
    """JSON writes half of a surrogate pair as an escape. A refusal that repeated it, and a
    list that showed it, would fail as they are written."""
    mid = team.set("ann", pinned=True)["memory_id"]

    def sent(op: str, **body: Any) -> Any:
        token = {"Authorization": f"Bearer {team.tokens['bot']}"}
        content = json.dumps({**team.base, **body, "value": "ten \ud800 days"})
        return team.http.post(f"/v1/{op}", content=content, headers=token)

    refused = sent("memory.update", memory_key=KEY)
    assert refused.status_code == 423 and "next" not in _detail(refused), refused.text[:400]
    r = sent("memory.suggest_change", memory_id=mid)
    assert r.status_code == 422 and "surrogate" in r.text, r.text[:400]
    assert _stored(team.ch, team.org) == []


def test_a_person_is_told_when_the_version_read_is_gone(team: _Asked) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    team.ask(mid, if_version="1")
    [change] = team.cards()["cards"][0]["suggestions"]
    assert change["changed_by"] == f"human:{ANN}"


def test_a_pin_without_the_rule_offers_the_request_too(team: _Asked) -> None:
    """A write beside a pinned row (409), in a namespace that protects nothing."""
    other = {"namespace": "open"}
    mid = team.set("ann", pinned=True, **other)["memory_id"]
    beside = team.post("bot", "memory.set", **_note(OTHER, **other))
    refused = _detail(beside)
    assert (beside.status_code, refused["code"]) == (409, "PINNED_CONFLICT"), refused
    assert refused["next"]["arguments"]["memory_id"] == mid
    assert team.as_given("bot", refused["next"])["recorded"]
    assert team.cards(**other)["total"] == 1
    # A memory nobody pinned or verified is changed, not asked about.
    free = team.set("bot", memory_key="free", **other)["memory_id"]
    r = team.post("bot", "memory.suggest_change", memory_id=free, value=OTHER, **other)
    assert (r.status_code, _detail(r)["code"]) == (409, "NOT_PROTECTED")


def test_one_memory_of_a_call_over_many_offers_no_request(team: _Asked) -> None:
    """The reason of a refused section names no `next`: its row carries none."""
    other = {"namespace": "open"}
    team.set("ann", pinned=True, memory_key="refunds", **other)
    content = f"## Refunds\n\n{OTHER}\n"
    [row] = team.call("bot", "memory.import_curated", content=content, **other)["rows"]
    assert row["verdict"] == "rejected_pinned"
    assert "tell the user what you would change." in row["rejection_reason"], row


def test_same_session_twice_is_one_ask(team: _Asked) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    team.ask(mid, session_id="s-1", reason="the bank says so")
    said = team.ask(mid, session_id="s-1", reason="the bank wrote it")
    assert (said["asked"], said["agents"]) == (1, 1)
    [change] = team.cards()["cards"][0]["suggestions"]
    assert (change["asked"], change["reason"]) == (1, "the bank wrote it")
    assert team.ask(mid, session_id="s-2")["asked"] == 2


def test_two_calls_without_a_session_are_one_ask(team: _Asked) -> None:
    """A caller's calls that name no session are one asker, whose second call rewrites the
    row of its first in place of adding one."""
    mid = team.set("ann", pinned=True)["memory_id"]
    assert team.ask(mid, reason="the bank says so")["asked"] == 1
    said = team.ask(mid, reason="the bank wrote it")
    assert (said["asked"], said["agents"]) == (1, 1)
    [change] = team.cards()["cards"][0]["suggestions"]
    assert (change["asked"], change["agents"], change["reason"]) == (1, 1, "the bank wrote it")
    assert len({r["requester"] for r in _stored(team.ch, team.org) if r["requester"]}) == 1
    assert team.ask(mid, session_id="s-1")["asked"] == 2


def _row(org: str, memory_id: str, n: int, **over: Any) -> dict[str, Any]:
    """Ask `n` of a new text on the memory, each a change of its own, by an asker that read
    nothing labelled."""
    text = over.pop("value", OTHER)
    change = RefusedChange(org, over.pop("namespace", NS), memory_id, KEY, 1, "text", text)
    made = store.ask_row(
        change,
        fingerprint=sha256_text(f"{memory_id}:{n}"),
        requester=f"asker-{n}",
        identity={"agent": "notes", "user_id": "-", "session_id": "-"},
        reason="",
        base_sha256="",
        asked_by="process:release-bot",
        asked_agent="bot",
        asked_session="",
        now=naive_utc_now().replace(microsecond=0) - timedelta(minutes=1),
        label=LabelSet((), (), "bot", "agent"),
    )
    return made | over


def _asked_about(team: _Asked) -> set[str]:
    """The memories whose requests are stored. A decision row holds no text, and the close
    of a settled change writes one after the response."""
    return {str(r["memory_id"]) for r in _stored(team.ch, team.org) if r["requester"]}


def _put(rows: Sequence[dict[str, Any]]) -> None:
    _in_process.run(lambda: store.put(rows))


def _stored(ch: Any, org: str) -> list[dict[str, Any]]:
    """Every stored version of the org's requests and decisions, without FINAL."""
    result = ch.query(
        f"SELECT * FROM {domain.TABLE} WHERE org = {{o:String}}",
        settings={"select_sequential_consistency": 1},
        parameters={"o": org},
    )
    return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]


def test_settled_changes_that_fill_a_read_do_not_hide_an_open_one(team: _Asked) -> None:
    """The settled ones, asked later, fill the first read of the open changes; the list
    reads past them and closes them."""
    mid = team.set("ann", pinned=True)["memory_id"]
    waits = _row(team.org, mid, 0)
    settled = [
        _row(team.org, mid, n, value=TEXT, asked_at=waits["asked_at"] + timedelta(milliseconds=n))
        for n in range(1, store.OPEN_READ_MAX + 2)
    ]
    _put([waits, *settled])
    listed = team.cards()
    assert listed["total"] == 1
    [change] = listed["cards"][0]["suggestions"]
    assert change["fingerprint"] == waits["fingerprint"]

    def closed() -> bool:
        states = [r["state"] for r in _stored(team.ch, team.org) if r["requester"] == ""]
        return len(states) == len(settled) and set(states) == {"closed"}

    assert wait_until(closed, max_wait=30)
    assert team.cards()["total"] == 1


def test_accept_against_another_pin_says_so(team: _Asked) -> None:
    """The memory is verified and unpinned, and another agent's memory at its key is pinned
    after the request: the accept is refused as any edit of the person's is, and the change
    keeps waiting."""
    mid = team.set("ann")["memory_id"]
    team.call("ann", "memory.verify", memory_id=mid)
    team.ask(mid)
    [card] = team.cards()["cards"]
    pin = team.call("ann", "memory.pin", **_note(THIRD, agent="other"))["memory_id"]
    before = team.head(mid)
    card["current"]["version_text"] = str(before.version)
    r = team.decide("ann", card, "accept")
    said = _detail(r)
    assert (r.status_code, said["code"]) == (409, "PINNED_CONFLICT"), r.text[:400]
    assert said["pinned_blocker_id"] == pin and "next" not in said
    assert team.head(mid) == before
    assert team.cards()["total"] == 1


def test_moved_memory_writes_nothing(team: _Asked) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    team.ask(mid)
    [read] = team.cards()["cards"]
    team.call("ann", "memory.update_by_id", memory_id=mid, value=THIRD)
    moved = team.head(mid)
    for decision in ("accept", "reject"):
        r = team.decide("ann", read, decision)
        said = _detail(r)
        assert (r.status_code, said["code"]) == (409, "MEMORY_MOVED"), r.text[:400]
        assert said["current"]["value"] == THIRD
        assert said["current"]["version_text"] == str(moved.version)
    assert team.head(mid) == moved
    [card] = team.cards()["cards"]
    assert card["suggestions"][0]["changed_by"] == f"human:{ANN}"
    assert team.decide("ann", card, "accept").json()["decided"]
    assert team.head(mid).value == OTHER


def test_an_accept_sent_again_under_its_key_answers_the_change_it_settled(team: _Asked) -> None:
    """The op keeps no stored answer: its handler decides the call sent again, which names
    a change that waits no more, and the memory keeps the one revision the accept wrote."""
    mid = team.set("ann", pinned=True)["memory_id"]
    team.ask(mid)
    [card] = team.cards()["cards"]
    sent = {
        **team.base,
        "memory_id": mid,
        "fingerprint": card["suggestions"][0]["fingerprint"],
        "decision": "accept",
        "if_version": card["current"]["version_text"],
    }
    keyed = {
        "Authorization": f"Bearer {team.tokens['ann']}",
        "Idempotency-Key": f"accept-{uuid.uuid4()}",
    }

    def decide() -> Any:
        return team.http.post("/v1/memory.change_request_decide", json=sent, headers=keyed)

    first = decide()
    assert first.json() == {"decided": True, "state": "accepted"}, first.text[:400]
    accepted = team.head(mid)
    assert accepted.value == OTHER
    again = decide()
    assert again.status_code == 200, again.text[:400]
    assert again.json() == {"decided": False, "state": "accepted"}
    assert "x-idempotent-replay" not in again.headers
    assert team.head(mid) == accepted
    assert team.cards()["total"] == 0


def test_agent_cannot_decide(team: _Asked) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    team.ask(mid)
    [card] = team.cards()["cards"]
    r = team.decide("bot", card, "accept")
    assert r.status_code == 403 and "Only a person decides" in r.text, r.text[:400]
    said = team.mcp(  # with ann's own token
        "memory.change_request_decide",
        memory_id=mid,
        fingerprint=card["suggestions"][0]["fingerprint"],
        decision="accept",
        if_version=card["current"]["version_text"],
    )
    assert "decided" not in said, said
    assert team.head(mid).value == TEXT
    assert team.cards()["total"] == 1


def test_unreadable_row_is_not_listed_or_counted(
    team: _Asked, mint_test_token: Callable[..., str]
) -> None:
    team.tokens["narrow"] = mint_test_token(
        org=team.org, roles=["writer"], subject="u1-bot", read_user_id="u1"
    )
    theirs = team.set("ann", pinned=True, user_id="u2")["memory_id"]
    team.ask(theirs)
    assert team.cards()["total"] == 1
    assert team.cards("narrow") == {"cards": [], "total": 0, "next_cursor": ""}
    r = team.post("narrow", "memory.suggest_change", memory_id=theirs, value=THIRD)
    missing = team.post(
        "narrow", "memory.suggest_change", memory_id=theirs[:-4] + "0000", value=THIRD
    )
    assert (r.status_code, _detail(r)["message"]) == (404, _detail(missing)["message"])


def test_a_redaction_reaches_the_requests_on_every_memory_of_its_key(team: _Asked) -> None:
    """A key written again takes a new id, and a request there may quote the old text too."""
    first = team.set("ann", pinned=True)
    by_key = {"agent": AGENT, "memory_key": KEY}
    asked = {first["memory_id"]}
    team.ask(first["memory_id"])
    for week in ("one", "two"):
        team.call("ann", "memory.delete", **by_key)
        again = team.set("ann", f"Refunds take {week} weeks.", pinned=True)["memory_id"]
        team.ask(again)
        asked.add(again)
    # Another identity's memory at the key is another memory.
    kept = team.set("ann", THIRD, agent="other", pinned=True)["memory_id"]
    team.ask(kept)
    assert _asked_about(team) == asked | {kept} and len(asked) == 3
    redacted = {"memory_id": first["memory_id"], "version": str(first["version"])}
    assert team.call("ann", "memory.redact", reason="a secret", **redacted)["redacted"]
    assert _asked_about(team) == {kept}


def test_a_text_is_accepted_over_a_redacted_head(team: _Asked) -> None:
    """A redaction scrubs the pinned profile built from the memory, its live head included,
    and keeps the hash of the text it scrubbed."""
    user = {"user_id": "u1"}
    fact = team.set("ann", memory_key="fact", **user)
    profile = team.set(
        "ann",
        agent="-",
        memory_type="profile",
        source_trace=f"profile.fold:card:{fact['memory_id']}",
        pinned=True,
        **user,
    )["memory_id"]
    team.set("ann", THIRD, memory_key="fact", **user)
    redacted = {"memory_id": fact["memory_id"], "version": str(fact["version"])}
    assert team.call("ann", "memory.redact", reason="a secret", **redacted)["redacted"]
    head = team.head(profile)
    assert (head.value, head.content_sha256) == ("[REDACTED]", sha256_value(TEXT))
    team.ask(profile)
    [card] = team.cards()["cards"]
    decided = team.decide("ann", card, "accept")
    assert decided.json() == {"decided": True, "state": "accepted"}, decided.text[:400]
    head = team.head(profile)
    assert (head.value, head.pinned) == (OTHER, True)


def test_a_key_files_the_request_on_its_guarded_memory(team: _Asked) -> None:
    """Of the memories at a key, the one an agent was refused on, whichever was written last."""
    free = team.set("bot", agent="other")["memory_id"]
    pinned = team.set("ann", pinned=True)["memory_id"]
    team.call("ann", "memory.update_by_id", memory_id=free, tags=["billing"])
    assert team.head(free).version > team.head(pinned).version
    by_key = {"memory_key": KEY, "value": OTHER}
    assert team.call("bot", "memory.suggest_change", **by_key)["recorded"]
    assert _asked_about(team) == {pinned}

    second = team.call("ann", "memory.pin", **_note(THIRD, agent="other"))["memory_id"]
    r = team.post("bot", "memory.suggest_change", **by_key)
    said = _detail(r)
    assert (r.status_code, said["code"]) == (409, "AMBIGUOUS_KEY"), r.text[:400]
    assert {c["memory_id"] for c in said["candidates"]} == {pinned, second}
    assert "send the memory_id of one of them" in said["message"]


def test_a_key_does_not_tell_of_a_memory_the_caller_may_not_read(
    team: _Asked, mint_test_token: Callable[..., str]
) -> None:
    team.tokens["narrow"] = mint_test_token(
        org=team.org, roles=["writer"], subject="u1-bot", read_user_id="u1"
    )
    theirs = team.set("ann", pinned=True, user_id="u2")["memory_id"]
    r, missing = (
        team.post("narrow", "memory.suggest_change", memory_key=key, value=OTHER)
        for key in (KEY, "no-such-key")
    )
    assert (r.status_code, _detail(r)["message"]) == (404, _detail(missing)["message"])
    # Beside a free memory of their own, the answer is about that one alone.
    team.set("ann", user_id="u1")
    r = team.post("narrow", "memory.suggest_change", memory_key=KEY, value=OTHER)
    assert (r.status_code, _detail(r)["code"]) == (409, "NOT_PROTECTED"), r.text[:400]
    assert theirs not in r.text
    assert _stored(team.ch, team.org) == []


def test_redact_deletes_the_requests_on_the_memory(team: _Asked) -> None:
    first = team.set("ann", pinned=True)
    kept = team.set("ann", memory_key="kept", pinned=True)["memory_id"]
    mid = first["memory_id"]
    team.ask(mid)
    team.ask(kept)
    team.call("ann", "memory.update_by_id", memory_id=mid, value=THIRD)
    team.call(
        "ann", "memory.redact", memory_id=mid, version=str(first["version"]), reason="a secret"
    )
    assert {str(r["memory_id"]) for r in _stored(team.ch, team.org)} == {kept}


@pytest.mark.parametrize(
    ("scope_type", "scope", "left"),
    [
        ("user_id", ("ana@loom.test",), {3, 4, 5}),
        ("namespace", (NS,), {5}),
        ("session", (NS, "S"), {0, 1, 4, 5}),
    ],
)
def test_erasure_deletes_the_requests(
    ch_client: Any, scope_type: str, scope: tuple[str, ...], left: set[int]
) -> None:
    """The step of each scope, then its census over the table: a request goes with the
    memory's user and session and with the asker's."""
    from tests.integration._resources import unique_org

    org = unique_org("change-requests-erase")
    ana = "ana@loom.test"
    ids = [f"00000000-0000-4000-8000-00000000000{n}" for n in range(6)]
    rows = [
        _row(org, ids[0], 0, user_id=ana),
        _row(org, ids[1], 1, asked_by="human:Ana@loom.test"),
        _row(org, ids[2], 2, user_id=ana, session_id="S"),
        _row(org, ids[3], 3, asked_session="S"),
        _row(org, ids[4], 4),
        _row(org, ids[5], 5, namespace="elsewhere"),
    ]
    decision = rows[4] | {
        "requester": domain.DECISION,
        "suggested_value": "",
        "asked_by": "",
        "asked_agent": "",
        "state": "rejected",
        "decided_by": f"human:{ana}",
        "decided_at": naive_utc_now(),
    }
    steps = {
        "user_id": saga_steps.USER_STEPS,
        "namespace": saga_steps.NAMESPACE_STEPS,
        "session": saga_steps.SESSION_STEPS,
    }

    async def erase() -> int:
        await store.put([*rows, decision])
        [step] = [fn for name, fn in steps[scope_type] if name == STEP]
        await step(org, *scope)
        value = scope[0]
        if scope_type == "session":
            value = json.dumps({"namespace": scope[0], "session_id": scope[1]})
        spellings = await saga_steps.census_spellings(org, scope_type, value)
        residue = await census.table_residue(
            org, scope_type, value, contact_keys=[], spellings=spellings
        )
        return int(residue[domain.TABLE])

    assert _in_process.run(erase) == 0
    stored = _stored(ch_client, org)
    assert {ids.index(str(r["memory_id"])) for r in stored} == left
    decided = {(r["state"], r["decided_by"]) for r in stored if r["requester"] == domain.DECISION}
    named = "human:<erased>" if scope_type == "user_id" else f"human:{ana}"
    # A person's refusal outlives their name: what they rejected is not filed again.
    assert decided == (set() if scope_type == "namespace" else {("rejected", named)})
    assert all(len(hash_text(r["fingerprint"])) == 64 for r in stored)
