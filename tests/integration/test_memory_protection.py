"""A memory a person pinned or verified, in a namespace whose `memory_protection` is `people`,
against a running server that requires sign-in: every change of it an agent may not make is
refused with 423 at the commit and leaves the row as it was, whether the agent holds a
service account's token or calls over MCP with the person's own; the person's own HTTP call
makes it. A pin or a confirmation an agent makes keeps the person's, and one made with the
person's token is marked as an agent's and protects nothing until the person confirms it.

The rule is written to the registry row, as no op stores it. Runs under both authorities (the
`integration-postgres` job names the file). Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from server.core.datetimes import naive_utc_now
from server.memory.app import decision_review
from server.memory.store import MemoryRow, reads
from tests.integration import _in_process
from tests.integration._resources import protect_from_agents, unique_org
from tests.integration._spawn import loom_server

pytestmark = pytest.mark.lite_zero_server_uuid  # the module starts a second Loom server

NS, AGENT = "team", "notes"
ANN = "ann@loom.test"
KEY = "refund-window"
TEXT, OTHER = "Refunds take five days.", "Refunds take ten days."
DECISION = {
    "agent": AGENT,
    "category": "billing",
    "scenario": "how long a refund takes",
    "reasoning": "The bank settles in five days.",
    "outcome": "Refunds take five days.",
}


@pytest.fixture(scope="module")
def signed_in(control_plane_url: str) -> Iterator[str]:
    """A second server on the same store that requires sign-in: without it no call can be
    told from a person's, and the rule judges nothing."""
    posture = {"LOOM_AUTH_REQUIRED": "true", "LOOM_BACKGROUND_WORKERS": "off"}
    with loom_server("memory-protection", posture) as url:
        yield url


class _Team:
    """A namespace only people change protected memories in; `ann` calls as a person, `bot`
    as a service account, and `ann_mcp` is an agent that holds ann's own token."""

    def __init__(self, url: str, mint: Callable[..., str], ch: Any) -> None:
        self.ch = ch
        self.org = unique_org("memory-protection")
        self.http = httpx.Client(base_url=url, timeout=60)
        person = mint(org=self.org, roles=["admin"], subject=ANN, is_service_account=False)
        bot = mint(org=self.org, roles=["admin"], subject="release-bot", is_service_account=True)
        self.tokens = {"ann": person, "bot": bot}
        self.base = {"org": self.org, "namespace": NS}
        protect_from_agents(ch, self.org, NS)

    def post(self, who: str, op: str, **body: Any) -> httpx.Response:
        return self.http.post(
            f"/v1/{op}",
            json={**self.base, **body},
            headers={"Authorization": f"Bearer {self.tokens[who]}"},
        )

    def call(self, who: str, op: str, **body: Any) -> dict[str, Any]:
        r = self.post(who, op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def mcp(self, op: str, **body: Any) -> dict[str, Any]:
        """`op` called over MCP with ann's token: its answer, or its refusal."""
        call = {"name": "loom_op", "arguments": {"op": op, "arguments": {**self.base, **body}}}
        r = self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={
                "Authorization": f"Bearer {self.tokens['ann']}",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert r.status_code == 200, r.text[:400]
        return dict(r.json()["result"]["structuredContent"])

    def set(self, who: str, value: str = TEXT, **more: Any) -> dict[str, Any]:
        return self.call(who, "memory.set", **_note(value, **more))

    def expired_pin(self, **more: Any) -> str:
        """The id of a memory ann pinned, past its expiry and not swept: no worker runs."""
        mid = str(self.set("ann", pinned=True, ttl_seconds=1, **more)["memory_id"])
        expires_at = self.head(mid).expires_at
        assert expires_at is not None
        while naive_utc_now() < expires_at:
            time.sleep(0.05)
        return mid

    def head(self, memory_id: str) -> MemoryRow:
        """The stored row, with the marks no read serves."""

        async def read() -> MemoryRow:
            return (await reads.heads_by_ids(self.org, NS, [memory_id]))[memory_id]

        return _in_process.run(read)

    def refused(self, memory_id: str, action: str, r: httpx.Response) -> None:
        """`r` is the 423 of `action` on the memory, which it names."""
        assert r.status_code == 423, f"{r.status_code} {r.text[:400]}"
        said = r.json()
        said = said.get("detail", said)
        named = {k: said[k] for k in ("code", "reason", "refused_action", "memory_id")}
        assert named == {
            "code": "LOCKED",
            "reason": "memory_protected",
            "refused_action": action,
            "memory_id": memory_id,
        }
        assert "is protected and was not changed" in said["message"], said


def _note(value: str = TEXT, **more: Any) -> dict[str, Any]:
    return {"agent": AGENT, "memory_key": KEY, "value": value, "memory_type": "semantic"} | more


@pytest.fixture
def team(signed_in: str, mint_test_token: Callable[..., str], ch_client: Any) -> Iterator[_Team]:
    made = _Team(signed_in, mint_test_token, ch_client)
    try:
        yield made
    finally:
        made.http.close()


def test_agent_cannot_change_a_pinned_text(team: _Team) -> None:
    """Every line of what only a person may change, each by an op that makes it."""
    mid = team.set("ann", pinned=True)["memory_id"]
    before = team.head(mid)
    assert (before.pinned, before.pinned_by) == (True, "")
    by_key = {"agent": AGENT, "memory_key": KEY}
    changes: list[tuple[str, str, dict[str, Any]]] = [
        ("text", "memory.set", _note(OTHER, pinned=True)),
        ("text", "memory.pin", _note(OTHER)),
        ("text", "memory.update", {"memory_key": KEY, "value": OTHER}),
        ("text", "memory.update_by_id", {"memory_id": mid, "value": OTHER}),
        ("delete", "memory.delete", by_key),
        ("reject", "memory.reject", by_key),
        ("unpin", "memory.unpin", by_key),
        ("expire", "memory.set", _note(ttl_seconds=60)),
        ("retire", "memory.update", {"memory_key": KEY, "tags": ["scope:person", "person:ann"]}),
        ("retire", "memory.set", _note(sensitivity="high")),  # no search would serve it
    ]
    for action, op, body in changes:
        team.refused(mid, action, team.post("bot", op, **body))
    for change in (
        {"action": "expire", "expire": {"ttl_seconds": 60}},
        {"action": "demote", "demote": {"confidence_factor": 0.5}},
    ):
        out = team.call(
            "bot",
            "memory.apply",
            agent=AGENT,
            target={"rows": [{"memory_key": KEY, "version": before.version}]},
            reason="out of date",
            dry_run=False,
            **change,
        )
        assert [row["status"] for row in out["rows"]] == ["refused"], out
    assert team.head(mid) == before
    # A restatement and another tag are no change of it.
    team.set("bot")
    team.call("bot", "memory.update", memory_key=KEY, tags=["billing"])
    after = team.head(mid)
    assert (after.value, after.pinned, after.tags) == (TEXT, True, ["billing"])


def test_a_restatement_never_weakens(team: _Team) -> None:
    """An agent that sends the text again with a lower confidence, another type, no pin and
    no sensitivity is answered, and the memory keeps what the person gave it."""
    mid = team.set("ann", pinned=True, confidence=0.9, sensitivity="medium")["memory_id"]
    said = team.set("bot", confidence=0.3, memory_type="episodic")
    assert not [a for a in said["advisories"] if a.startswith("not_searchable")]  # it kept its type
    kept = team.head(mid)
    assert (kept.pinned, kept.expires_at, kept.memory_type) == (True, None, "semantic")
    assert kept.sensitivity == "medium"
    assert kept.confidence == pytest.approx(0.9)


def test_agent_repin_keeps_the_persons_mark(team: _Team) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    team.call("bot", "memory.pin", **_note())
    assert team.head(mid).pinned_by == ""
    # An agent's own pin protects nothing, and becomes the person's when they pin it.
    team.call("ann", "memory.unpin", agent=AGENT, memory_key=KEY)
    team.call("bot", "memory.pin", **_note())
    assert team.head(mid).pinned_by == "agent"
    team.set("ann")
    assert team.head(mid).pinned_by == "agent"
    team.call("bot", "memory.pin", **_note(OTHER))
    team.call("ann", "memory.pin", **_note(OTHER))
    assert team.head(mid).pinned_by == ""
    team.refused(mid, "text", team.post("bot", "memory.pin", **_note(TEXT)))


def test_agent_verify_keeps_the_persons_verification(team: _Team) -> None:
    mid = team.set("ann")["memory_id"]
    team.call("ann", "memory.verify", memory_id=mid)
    before = team.head(mid)
    assert (before.verified_by, before.verified_via) == (f"human:{ANN}", "")
    said = team.call("bot", "memory.verify", memory_id=mid)
    assert said["verified_by"] == f"human:{ANN}"
    assert team.mcp("memory.verify", memory_id=mid)["verified_by"] == f"human:{ANN}"
    kept = team.head(mid)
    held = (kept.verified_by, kept.verified_via, kept.verified_at, kept.verified_sha256)
    assert held == (before.verified_by, "", before.verified_at, before.verified_sha256)
    assert kept.confirmed_at is not None  # the agent's word is kept as a confirmation
    team.refused(mid, "unverify", team.post("bot", "memory.verify", memory_id=mid, revoke=True))
    team.refused(mid, "text", team.post("bot", "memory.set", **_note(OTHER)))
    assert team.call("ann", "memory.verify", memory_id=mid, revoke=True)["changed"]


def test_agent_cannot_set_aside_a_protected_decision(team: _Team) -> None:
    key = team.call("ann", "decision.record", **DECISION)["memory_key"]
    row = team.call("ann", "memory.get", agent=AGENT, memory_key=key)
    mid, read = row["memory_id"], {"if_match_sha256": row["content_sha256"]}
    team.call("ann", "decision.review", memory_id=mid, action="confirm", **read)
    aside = {"agent": AGENT, "memory_key": key, "reason": "scope"}
    team.refused(mid, "retire", team.post("bot", "memory.set_aside", **aside))
    team.refused(mid, "reject", team.post("bot", "memory.reject", agent=AGENT, memory_key=key))
    assert team.head(mid).status == "active"
    team.call("ann", "memory.set_aside", **aside)
    assert any(t.startswith("set-aside:") for t in team.head(mid).tags)


def test_person_over_http_changes_it(team: _Team) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    team.call("ann", "memory.update", memory_key=KEY, value=OTHER)
    assert team.head(mid).value == OTHER
    team.call("ann", "memory.unpin", agent=AGENT, memory_key=KEY)
    team.call("bot", "memory.update", memory_key=KEY, value=TEXT)  # nobody stands behind it
    assert team.head(mid).value == TEXT
    team.set("ann", pinned=True)
    assert team.call("ann", "memory.delete", agent=AGENT, memory_key=KEY)["tombstoned"]


@pytest.mark.parametrize("op", ["memory.set", "memory.update", "memory.bulk_set"])
def test_a_persons_edit_keeps_it_verified(team: _Team, op: str) -> None:
    mid = team.set("ann")["memory_id"]
    team.call("ann", "memory.verify", memory_id=mid)
    if op == "memory.bulk_set":
        entry = {k: v for k, v in _note(OTHER).items() if k != "agent"}
        team.call("ann", op, agent=AGENT, entries=[entry])
    elif op == "memory.set":
        team.set("ann", OTHER)
    else:
        team.call("ann", op, memory_key=KEY, value=OTHER)
    edited = team.head(mid)
    assert (edited.value, edited.verified_by, edited.verified_via) == (OTHER, f"human:{ANN}", "")
    assert edited.verified_sha256 == edited.content_sha256
    team.refused(mid, "text", team.post("bot", "memory.set", **_note(TEXT)))


def test_persons_token_over_mcp_is_refused(team: _Team) -> None:
    mid = team.set("ann", pinned=True)["memory_id"]
    refused = team.mcp("memory.update", memory_key=KEY, value=OTHER)
    assert (refused["code"], refused["reason"]) == ("LOCKED", "memory_protected")
    assert (refused["refused_action"], refused["held_by"]) == ("text", "pin")
    assert team.head(mid).value == TEXT


def test_restate_update_then_pin_beside_a_persons_pin_is_refused(team: _Team) -> None:
    """An agent's row under another identity holds the text the person pinned. A pin over it,
    or a new text under a pin it already has, would rank above the person's version."""
    mid = team.set("ann", pinned=True)["memory_id"]
    team.set("bot", agent="other")  # the same text beside the pin
    team.refused(mid, "text", team.post("bot", "memory.pin", **_note(agent="other")))
    r = team.post("bot", "memory.update", memory_key=KEY, agent="other", value=OTHER)
    assert r.status_code == 409, r.text[:400]
    team.refused(mid, "text", team.post("bot", "memory.pin", **_note(OTHER, agent="other")))
    out = team.call("bot", "memory.bulk_set", agent="other", entries=[_pinned_entry(OTHER)])
    assert out["skipped_pinned"] == [KEY], out
    # The person pins it there themselves.
    team.call("ann", "memory.pin", **_note(OTHER, agent="other"))


def test_a_new_text_under_an_agents_own_pin_beside_a_persons_is_refused(team: _Team) -> None:
    """The agent's row was pinned first: its text may stay, and take no other."""
    own = team.set("bot", agent="other", pinned=True)["memory_id"]
    mid = team.set("ann", pinned=True)["memory_id"]
    for op in ("memory.set", "memory.pin"):
        body = _note(OTHER, agent="other", pinned=True)
        team.refused(mid, "text", team.post("bot", op, **body))
        team.call("bot", op, **{**body, "value": TEXT})
    for value, skipped in ((OTHER, [KEY]), (TEXT, [])):
        entries = [_pinned_entry(value)]
        out = team.call("bot", "memory.bulk_set", agent="other", entries=entries)
        assert out["skipped_pinned"] == skipped, out
    kept = team.head(own)
    assert (kept.value, kept.pinned, kept.pinned_by) == (TEXT, True, "agent")


def _pinned_entry(value: str) -> dict[str, Any]:
    return _entry(value, pinned=True)


def _entry(value: str, **more: Any) -> dict[str, Any]:
    return {k: v for k, v in _note(value, **more).items() if k != "agent"}


@pytest.mark.parametrize(
    ("op", "body", "text"),
    [
        ("memory.set", _note(OTHER, pinned=True), OTHER),
        ("memory.set", _note(), TEXT),
        ("memory.bulk_set", {"agent": AGENT, "entries": [_pinned_entry(OTHER)]}, OTHER),
        ("memory.bulk_set", {"agent": AGENT, "entries": [_entry(TEXT, ttl_seconds=3600)]}, TEXT),
        ("memory.update", {"memory_key": KEY, "value": OTHER, "revive": True}, OTHER),
    ],
    ids=["set", "set-again", "bulk_set", "bulk_set-again", "update"],
)
def test_an_agent_that_writes_over_an_expired_pin_pins_for_itself(
    team: _Team, op: str, body: dict[str, Any], text: str
) -> None:
    """The person's pin ended with the row, which the sweep has not removed yet."""
    mid = team.expired_pin()
    team.call("bot", op, **body)
    head = team.head(mid)
    assert (head.value, head.pinned, head.pinned_by) == (text, True, "agent")
    team.call("bot", "memory.delete", agent=AGENT, memory_key=KEY)  # it protects nothing


def test_a_new_text_that_revives_an_expired_pin_beside_a_persons_is_refused(team: _Team) -> None:
    team.expired_pin(agent="other")
    mid = team.set("ann", pinned=True)["memory_id"]
    revived = {"agent": "other", "memory_key": KEY, "value": OTHER, "revive": True}
    team.refused(mid, "text", team.post("bot", "memory.update", **revived))


@pytest.mark.parametrize(("pins", "moves", "mark"), [("ann", "bot", ""), ("bot", "ann", "agent")])
def test_a_rename_keeps_who_made_the_pin(team: _Team, pins: str, moves: str, mark: str) -> None:
    """With the rule off, under which an agent may move a person's memory too."""
    protect_from_agents(team.ch, team.org, NS, on=False)
    team.set(pins, pinned=True)
    renamed = {"agent": AGENT, "from_key": KEY, "to_key": "refunds"}
    mid = team.call(moves, "memory.move", **renamed)["memory_id"]
    head = team.head(mid)
    assert (head.memory_key, head.pinned, head.pinned_by) == ("refunds", True, mark)
    # A new text is its writer's to pin.
    renamed = {"agent": AGENT, "from_key": "refunds", "to_key": "returns", "value": OTHER}
    mid = team.call(moves, "memory.move", **renamed)["memory_id"]
    assert team.head(mid).pinned_by == ("" if moves == "ann" else "agent")


def test_an_outcome_a_person_records_keeps_the_agents_pin(team: _Team) -> None:
    """They were asked for the outcome, not for the pin."""
    key = team.call("bot", "decision.record", **DECISION)["memory_key"]
    row = team.call("bot", "memory.get", agent=AGENT, memory_key=key)
    pin = {k: row[k] for k in ("value", "memory_type", "tags")}
    mid = team.call("bot", "memory.pin", agent=AGENT, memory_key=key, **pin)["memory_id"]
    team.call("ann", "decision.outcome", memory_key=key, realized_outcome="It took five days.")
    head = team.head(mid)
    assert head.version > row["version"] and (head.pinned, head.pinned_by) == (True, "agent")


def test_agent_verify_then_dashboard_confirm_protects_a_decision(team: _Team) -> None:
    """The mark is on the review record, so the review worker's replay keeps it."""
    key = team.call("bot", "decision.record", **DECISION)["memory_key"]
    row = team.call("ann", "memory.get", agent=AGENT, memory_key=key)
    mid, read = row["memory_id"], {"if_match_sha256": row["content_sha256"]}

    def replayed() -> tuple[str, str]:
        _in_process.run(
            lambda: decision_review.review_records_leg(team.org, (), stop_at=time.monotonic() + 60)
        )
        head = team.head(mid)
        return head.verified_by, head.verified_via

    team.mcp("memory.verify", memory_id=mid, **read)
    assert replayed() == (f"human:{ANN}", "agent")
    offered = team.call("ann", "memory.get_by_id", memory_id=mid, include_reviews=True)
    assert "as_agent" not in str(offered)
    assert team.call("ann", "decision.review", memory_id=mid, action="confirm", **read)["changed"]
    assert replayed() == (f"human:{ANN}", "")
    changed = {**DECISION, "outcome": "Refunds take ten days."}
    team.refused(mid, "text", team.post("bot", "decision.record", **changed))
