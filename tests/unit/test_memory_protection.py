"""Which memories a person stands behind, and which change of one the commit refuses an agent
(`server.memory.domain.protection`)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_value
from server.memory.api.models_bulk import MemoryBulkSetInput
from server.memory.api.models_crud import (
    MemorySetInput,
    MemoryUpdateByIdInput,
    MemoryUpdateInput,
)
from server.memory.app import bulk_set, provenance, update
from server.memory.app.write import handle_memory_set
from server.memory.domain import admission
from server.memory.domain import protection as p
from server.memory.domain.decision_schema import PROPOSED_TAG
from server.memory.domain.record_kinds import SET_ASIDE_TAGS
from server.memory.domain.review_policy import NamespaceRules
from server.memory.domain.suite_gate import SuiteAnswer, pairs
from server.memory.store import protection_gate, review_gate
from server.memory.store.rows import (
    MemoryRow,
    build_memory_version_row,
    identity_key,
    served_now,
)
from server.settings import settings
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.memory_store import MemoryStore, wire_memory_store

NOW = naive_utc_now().replace(microsecond=0)
LATER, SOON, PAST = NOW + timedelta(days=9), NOW + timedelta(days=1), NOW - timedelta(days=1)
TEXT, OTHER = "Refunds take five days.", "Refunds take ten days."
PINNED: dict[str, Any] = {"pinned": True, "pinned_by": ""}
VERIFIED: dict[str, Any] = {
    "verified_by": "human:ann@acme.com",
    "verified_at": NOW,
    "verified_sha256": sha256_value(TEXT),
    "verified_via": "",
}
NOT_VERIFIED: dict[str, Any] = {"verified_by": "", "verified_at": None, "verified_sha256": ""}
AGENT_VERIFIED = VERIFIED | {"verified_via": "agent"}
DECISION = VERIFIED | {"memory_type": "decision"}


def _head(**over: Any) -> MemoryRow:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_id": "00000000-0000-4000-8000-000000000001",
        "memory_key": "refunds",
        "memory_type": "semantic",
        "value": TEXT,
        "content_sha256": sha256_value(TEXT),
        "version": 1,
        "confidence": 0.8,
        "tags": ["repo:shop"],
        "pinned": False,
        "expires_at": LATER,
        "created_at": PAST,
    }
    return MemoryRow(**(fields | over))


def _next(head: MemoryRow, **changes: Any) -> dict[str, Any]:
    if "value" in changes:
        changes = {"content_sha256": sha256_value(changes["value"])} | changes
    return build_memory_version_row(head, version=head.version + 1, **changes)


# (what holds the head, the change, the refused action; '' for one an agent may make)
CHANGES: list[tuple[dict[str, Any], dict[str, Any], str]] = [
    (PINNED, {"tombstoned_at": NOW}, "delete"),
    (PINNED, {"status": "superseded"}, "retire"),
    (PINNED, {"status": "rejected"}, "reject"),
    (PINNED, {"value": OTHER}, "text"),
    (PINNED, {"pinned": 0}, "unpin"),
    (PINNED, {"pinned_by": "agent"}, "unpin"),
    (VERIFIED, NOT_VERIFIED, "unverify"),
    (VERIFIED, {"verified_via": "agent"}, "unverify"),
    (VERIFIED, {"verified_by": "process:bot"}, "unverify"),
    (PINNED, {"confidence": 0.5}, "lower"),
    (PINNED, {"expires_at": SOON}, "expire"),
    (PINNED, {"valid_to": SOON}, "expire"),
    (PINNED, {"memory_type": "episodic"}, "retire"),
    (PINNED, {"tags": ["repo:shop", "scope:person", "person:ann"]}, "retire"),
    (PINNED, {"tags": ["repo:shop", "repo:web"]}, "retire"),
    (DECISION, {"tags": ["repo:shop", PROPOSED_TAG]}, "retire"),
    (PINNED, {"tags": ["repo:shop", *SET_ASIDE_TAGS[:1]]}, "retire"),
    (PINNED, {"sensitivity": "high"}, "retire"),
    (PINNED, {"input_namespaces": ["elsewhere"]}, "retire"),
    (PINNED, {"tags": ["repo:shop", "billing"]}, ""),
    (PINNED, {"status": "conflicted", "conflict_with": "refunds-2"}, ""),
    (PINNED, {"confidence": 0.9, "confirmed_at": NOW}, ""),
    (PINNED, {"expires_at": None}, ""),
    (PINNED, {"locked_by": "bot", "locked_at": NOW}, ""),
    (PINNED, {"sensitivity": "medium"}, ""),
    (PINNED | {"sensitivity": "high"}, {"confidence": 0.9}, ""),
    (VERIFIED, PINNED, ""),
    (PINNED, AGENT_VERIFIED, ""),
]


@pytest.mark.parametrize("stored", ["row", "dict"])
@pytest.mark.parametrize(("held", "change", "action"), CHANGES)
def test_refused_change_table(
    held: dict[str, Any], change: dict[str, Any], action: str, stored: str
) -> None:
    """The heads of the two storage authorities: a `MemoryRow` and a row dict."""
    head = _head(**held)
    current = head if stored == "row" else _next(head)
    row = _next(head, **change)
    assert p.refused_change(row, current) == action
    batch = ([row], {identity_key(head): current})
    p.enforce_protection(*batch, protection=p.NONE)
    if not action:
        return p.enforce_protection(*batch, protection=frozenset({("acme", "team")}))
    with pytest.raises(p.MemoryProtectedError) as refused:
        p.enforce_protection(*batch, protection=frozenset({("acme", "team")}))
    assert refused.value.extra["refused_action"] == action
    # The rule of another namespace judges nothing here.
    p.enforce_protection(*batch, protection=frozenset({("acme", "elsewhere")}))


TEAM_RULE = frozenset({("acme", "team")})
LABEL = {"input_namespaces": ["elsewhere"]}


@pytest.mark.parametrize("held", [PINNED, VERIFIED], ids=["pinned", "verified"])
@pytest.mark.parametrize(
    ("holds", "stores", "label"),
    [("team", "team~derived", LABEL), ("team~derived", "team", {})],
    ids=["labelled", "unlabelled"],
)
def test_a_row_is_judged_against_the_memory_its_key_holds_under_either_name(
    held: dict[str, Any], holds: str, stores: str, label: dict[str, Any]
) -> None:
    """A key has one current version across its namespace and the derived shadow."""
    head = _head(namespace=holds, **held)

    def beside(row: dict[str, Any], rule: p.Protection) -> list[Any]:
        # No required suite covers the key.
        return admission.other_names([row], {}, rule, SuiteAnswer(frozenset(pairs([row]))))

    def judge(row: dict[str, Any], *heads: MemoryRow) -> None:
        current = {identity_key(h): h for h in (head, *heads)}
        p.enforce_protection([row], current, protection=TEAM_RULE)

    for changes in ({"value": OTHER}, {}):  # the same text too: the memory leaves its place
        row = _next(head, namespace=stores, **label, **changes)
        assert beside(row, TEAM_RULE) == [identity_key(head)]
        assert not beside(row, p.NONE)
        with pytest.raises(p.MemoryProtectedError) as refused:
            judge(row)
        change = refused.value.change
        assert change is not None
        assert (change.namespace, change.memory_id) == (holds, head.memory_id)
        assert change.apart == bool(label)
    # A row that takes no memory's place changes none: what its key serves stays.
    for retired in ({"tombstoned_at": NOW}, {"status": "superseded"}, {"status": "proposed"}):
        row = _next(head, namespace=stores, value=OTHER, **retired)
        assert not beside(row, TEAM_RULE)
        judge(row)
    # A newer served version under the row's own name is the current one, and not protected.
    own = _head(namespace=stores, version=5)
    judge(_next(own, value=OTHER), own)
    assert not p.held_apart(own, head)
    for passed in ({"version": 0}, {"expires_at": PAST}, {"status": "duplicate"}):
        older = own.model_copy(update=passed)
        assert p.held_apart(older, head)
        with pytest.raises(p.MemoryProtectedError):
            judge(_next(own, value=OTHER), older)


def test_an_agent_changes_what_no_person_stands_behind() -> None:
    judged = frozenset({("acme", "team")})
    for head in (
        _head(),
        _head(pinned=True, pinned_by="agent"),
        _head(**AGENT_VERIFIED),
        _head(**PINNED, tombstoned_at=PAST),
        _head(**PINNED, expires_at=PAST),
    ):
        row = _next(head, value=OTHER)
        p.enforce_protection([row], {identity_key(head): head}, protection=judged)
    p.enforce_protection([_next(_head(), value=OTHER)], {}, protection=judged)


def test_the_refusal_fits_each_action() -> None:
    for action in ("text", "move"):
        said = p.refusal_text("refunds", "pin", action)
        assert "`refunds` is protected and was not changed: it is pinned" in said
        assert said.endswith("Do not save your version under another key.")
    said = p.refusal_text("refunds", "verification", "delete")
    assert "a person verified it" in said and "tell the user" in said
    assert "another key" not in said

    e = p.refusal(_head(**PINNED, **VERIFIED), "pin", "unpin")
    assert (e.status_code, e.code) == (423, "LOCKED")
    assert e.extra == {
        "reason": "memory_protected",
        "memory_key": "refunds",
        "memory_id": "00000000-0000-4000-8000-000000000001",
        "version": 1,
        "refused_action": "unpin",
        "held_by": "pin",
    }


def test_an_empty_mark_is_a_persons() -> None:
    """A row older than the two marks was pinned or verified by nobody known."""
    assert p.held_by(_head(pinned=True)) == "pin"
    assert p.held_by(_head(**VERIFIED)) == "verification"
    assert p.held_by(_head(pinned=True, pinned_by="agent", **VERIFIED)) == "verification"
    assert p.held_by(_head(**(VERIFIED | {"verified_by": "process:bot"}))) == ""


def test_a_stale_verification_protects_nothing() -> None:
    head = _head(**VERIFIED, value=OTHER, content_sha256=sha256_value(OTHER))
    assert not p.is_protected(head)
    assert p.refused_change(_next(head, value=TEXT), head) == "text"  # judged by its hash alone


def test_a_restatement_without_pinned_keeps_the_agents_mark() -> None:
    agents, persons = _head(pinned=True, pinned_by="agent"), _head(**PINNED)
    assert p.pin_mark(agents, persons=False, mark="") == "agent"  # a person sent the text again
    assert p.pin_mark(agents, persons=True, mark="") == ""
    assert p.pin_mark(persons, persons=False, mark="agent") == ""
    for no_pin in (None, _head()):
        assert p.pin_mark(no_pin, persons=False, mark="agent") == "agent"


def test_a_persons_pin_ends_with_the_row() -> None:
    """The commit lets an agent write over an expired head: the row is its own to pin."""
    persons = _head(**PINNED, expires_at=PAST)
    assert p.pin_mark(persons, persons=False, mark="agent") == "agent"
    assert p.pin_mark(persons, persons=False, mark="") == ""
    agents = _head(pinned=True, pinned_by="agent", expires_at=PAST)
    assert p.pin_mark(agents, persons=False, mark="") == "agent"


def test_only_a_changed_text_a_person_verified_is_vouched_for() -> None:
    sha = sha256_value(OTHER)
    vouch = {"actor": "human:bo@acme.com", "at": NOW}
    assert p.vouched(_head(**VERIFIED), sha, **vouch) == {
        "verified_by": "human:bo@acme.com",
        "verified_at": NOW,
        "verified_sha256": sha,
        "verified_via": "",
    }
    assert p.vouched(_head(**VERIFIED), sha256_value(TEXT), **vouch) == {}
    assert p.vouched(_head(**AGENT_VERIFIED), sha, **vouch) == {}
    assert p.vouched(_head(**PINNED), sha, **vouch) == {}


@pytest.mark.parametrize("extracted", [False, True])
async def test_a_persons_batch_vouches_for_its_text_and_an_extraction_for_none(
    monkeypatch: pytest.MonkeyPatch, extracted: bool
) -> None:
    """Both on the person's own call, over a text they verified: nobody read the text a model
    took from their messages, so the attestation stays on the one it replaced."""
    held = {"memory_key": "refunds", "value": f'"{TEXT}"', "content_sha256": sha256_value(TEXT)}
    ch = StubCH([held | VERIFIED])
    no_delete_in_flight(monkeypatch)
    wire_stubs(monkeypatch, ch, BatchEmbedder(), [])
    monkeypatch.setattr(protection_gate, "_own_call", lambda: True)
    monkeypatch.setattr(provenance, "writer_actor", lambda: "human:bo@acme.com")
    batch = MemoryBulkSetInput(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s",
        entries=[{"memory_key": "refunds", "value": OTHER}],
    )
    batch._extracted = extracted
    await bulk_set.handle_memory_bulk_set(batch)
    (row,) = ch.rows_for("loom.memory")
    by, text = ("human:ann@acme.com", TEXT) if extracted else ("human:bo@acme.com", OTHER)
    assert (row["verified_by"], row["verified_sha256"]) == (by, sha256_value(text))
    assert row["content_sha256"] == sha256_value(OTHER)


@pytest.fixture
def guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server with sign-in, whose every namespace lets only people change what they
    stand behind."""

    async def people_only(_ch: Any, _org: str, namespaces: Any) -> dict[str, NamespaceRules]:
        return dict.fromkeys(namespaces, NamespaceRules("", p.PEOPLE))

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    monkeypatch.setattr(review_gate, "read", people_only)


@pytest.mark.usefixtures("guarded")
@pytest.mark.parametrize(
    ("end", "sent", "stored"),
    [
        (SOON, None, SOON),  # none named: the row's own stays
        (SOON, LATER, LATER),
        (LATER, SOON, "expire"),
        (PAST, None, None),  # past, so reads would hide the text said again
    ],
    ids=["kept", "later", "earlier", "ended"],
)
async def test_an_agents_restatement_and_the_end_of_a_protected_memory(
    monkeypatch: pytest.MonkeyPatch, end: datetime, sent: datetime | None, stored: Any
) -> None:
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)

    async def write(*, own: bool, **fields: Any) -> dict[str, Any]:
        monkeypatch.setattr(protection_gate, "_own_call", lambda: own)
        body = {"agent": "a", "memory_key": "refunds", "value": TEXT, "classify": False}
        await handle_memory_set(MemorySetInput(org="acme", namespace="team", **body, **fields))
        head = store.head(memory_key="refunds")
        assert head is not None
        return head

    held = await write(own=True, pinned=True, valid_to=end)
    if stored == "expire":
        with pytest.raises(p.MemoryProtectedError) as refused:
            await write(own=False, valid_to=sent)
        assert refused.value.extra["refused_action"] == "expire"
        assert store.head(memory_key="refunds") == held
        return
    row = await write(own=False, valid_to=sent)
    assert row["version"] > held["version"] and row["valid_to"] == stored
    assert served_now(row) and (row["pinned"], row["pinned_by"]) == (1, "")


@pytest.mark.usefixtures("guarded")
@pytest.mark.parametrize("by_id", [False, True], ids=["by_key", "by_id"])
@pytest.mark.parametrize(
    ("end", "sent", "refused"),
    [
        (LATER, {"valid_to": SOON}, True),
        (None, {"valid_to": LATER}, True),
        (SOON, {"valid_to": LATER}, False),
        (SOON, {"clear_valid_to": True}, False),
    ],
    ids=["earlier", "first-end", "later", "reopened"],
)
async def test_an_agents_update_and_the_end_of_a_protected_memory(
    monkeypatch: pytest.MonkeyPatch,
    by_id: bool,
    end: datetime | None,
    sent: dict[str, Any],
    refused: bool,
) -> None:
    """Fails when an agent's `memory.update` or `memory.update_by_id` ends a memory a
    person pinned sooner than it ends now, or is refused for ending it later."""
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)
    where = {"org": "acme", "namespace": "team"}
    monkeypatch.setattr(protection_gate, "_own_call", lambda: True)
    said = {"agent": "a", "memory_key": "refunds", "value": TEXT, "classify": False}
    await handle_memory_set(MemorySetInput(**where, **said, pinned=True, valid_to=end))
    held = store.head(memory_key="refunds")
    assert held is not None
    monkeypatch.setattr(protection_gate, "_own_call", lambda: False)

    async def revise() -> Any:
        if by_id:
            given = MemoryUpdateByIdInput(org="acme", memory_id=held["memory_id"], **sent)
            return await update.handle_memory_update_by_id(given)
        given = MemoryUpdateInput(**where, memory_key="refunds", **sent)
        return await update.handle_memory_update(given)

    if refused:
        with pytest.raises(p.MemoryProtectedError) as raised:
            await revise()
        assert raised.value.extra["refused_action"] == "expire"
        assert store.head(memory_key="refunds") == held
        return
    assert (await revise()).updated
    row = store.head(memory_key="refunds")
    assert row is not None
    assert row["version"] > held["version"] and row["valid_to"] == sent.get("valid_to")
    assert (row["pinned"], row["pinned_by"]) == (1, "")


@pytest.mark.usefixtures("guarded")
@pytest.mark.parametrize(
    ("own", "said", "stored", "told"),
    [
        (False, ["ci", "repo:web"], ["ci", "repo:shop"], ["repository_kept"]),
        (False, ["ci"], ["ci", "repo:shop"], []),
        (True, ["ci", "repo:web"], ["ci", "repo:web", "repo:shop"], []),
    ],
    ids=["agent-elsewhere", "agent-nowhere", "person-elsewhere"],
)
async def test_only_a_person_adds_a_repository_to_a_protected_memory(
    monkeypatch: pytest.MonkeyPatch, own: bool, said: list[str], stored: list[str], told: list[str]
) -> None:
    store = MemoryStore()
    wire_memory_store(monkeypatch, store)

    async def write(tags: list[str], **fields: Any) -> list[str]:
        body = {"agent": "a", "memory_key": "refunds", "value": TEXT, "classify": False}
        out = await handle_memory_set(
            MemorySetInput(org="acme", namespace="team", **body, tags=tags, **fields)
        )
        return [line.split(":")[0] for line in out.advisories]

    monkeypatch.setattr(protection_gate, "_own_call", lambda: True)
    await write(["repo:shop"], pinned=True)
    monkeypatch.setattr(protection_gate, "_own_call", lambda: own)
    assert await write(said) == told
    head = store.head(memory_key="refunds")
    assert head is not None and sorted(head["tags"]) == sorted(stored)


@pytest.mark.usefixtures("guarded")
@pytest.mark.parametrize("extracted", [False, True])
async def test_a_batch_leaves_a_protected_memory_in_its_repositories(
    monkeypatch: pytest.MonkeyPatch, extracted: bool
) -> None:
    """A repeat from another repository would be refused at the commit, and the batch with it."""
    held = PINNED | {
        "memory_type": "semantic",
        "value": f'"{TEXT}"',
        "content_sha256": sha256_value(TEXT),
        "tags": ["repo:shop"],
        "expires_at": SOON,
    }
    ch = StubCH([held | {"memory_key": key} for key in ("refunds", "returns")])
    no_delete_in_flight(monkeypatch)
    wire_stubs(monkeypatch, ch, BatchEmbedder(), [])
    monkeypatch.setattr(protection_gate, "_own_call", lambda: False)
    said = {"value": TEXT, "tags": ["repo:web"]}
    batch = MemoryBulkSetInput(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s",
        entries=[
            {"memory_key": "new", "value": OTHER, "tags": ["repo:web"]},
            said | {"memory_key": "refunds"},
            said | {"memory_key": "returns", "ttl_seconds": 9 * 86_400},  # writes a row
        ],
    )
    batch._states_scope = extracted
    out = await bulk_set.handle_memory_bulk_set(batch)
    assert [w.memory_key for w in out.written if not w.version] == ["refunds"]
    rows = {r["memory_key"]: r["tags"] for r in ch.rows_for("loom.memory")}
    assert rows == {"new": ["repo:web"], "returns": ["repo:shop"]}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_sql_twin_agrees(tmp_path: Path) -> None:
    held: list[dict[str, Any]] = [
        {},
        PINNED,
        PINNED | {"pinned_by": "agent"},
        PINNED | {"tombstoned_at": PAST},
        PINNED | {"expires_at": PAST},
        PINNED | {"expires_at": None},
        VERIFIED,
        AGENT_VERIFIED,
        AGENT_VERIFIED | PINNED,
        VERIFIED | {"verified_by": "process:bot"},
        VERIFIED | {"value": OTHER, "content_sha256": sha256_value(OTHER)},
        VERIFIED | {"expires_at": PAST},
    ]
    heads = {f"k{i:02d}": _head(memory_key=f"k{i:02d}", **h) for i, h in enumerate(held)}
    store = KeptCH(tmp_path, ddl("memory"))
    await store.insert("loom.memory", [_next(h) for h in heads.values()])
    for alias in ("", "m."):
        rows = await store.query_all(
            f"SELECT memory_key, {p.protected_sql(alias)} AS held FROM loom.memory AS m FINAL"
        )
        said = {r["memory_key"]: bool(r["held"]) for r in rows}
        assert said == {key: p.is_protected(head) for key, head in heads.items()}
    assert sum(said.values()) == 4
