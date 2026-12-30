"""A bot's write that declares nothing after reading nothing is refused on the stable ops
that label what they store, in this process over HTTP on a server that requires a token
(`test_write_label_rules.served`).

Under every bot credential kind, `memory.set` is refused 422 `derivation_required`,
counted with outcome `refused` and noted on the call's ledger row with the writer rule and
kind, with nothing stored in the target or its shadow, and the same write declaring
`labels: []` is stored in the target; each such entry of `memory.bulk_set` and
`knowledge.bulk_add` is refused alone. An agent's webhook payload declared `labels: []` is
listed to the target's admin under External content. A bot's write after a read is stored
labelled, a personal agent's write follows the person rules and is refused naming
`label_person_writes` where the target sets it, and `ops.capabilities` answers each such
op at contract 2. A write into another org's namespace answers its authorization refusal,
never a label refusal, and a run store that cannot be read refuses the write 503
`derivation_pending`. The cases read the stored rows from ClickHouse, so they skip under
the Postgres authority.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core.principals import BOT_CREDENTIALS
from server.memory.app import labels, run_reads
from server.observability import events
from server.operations.registry import ALL_OPERATIONS
from tests.integration.label_world import assert_derivation_required
from tests.integration.test_write_label_rules import (  # noqa: F401 — fixture reuse
    NS,
    World,
    X,
    _read,
    served,
    world,
)

pytestmark = pytest.mark.asyncio

AGENT = "a"
R1 = "r1"
SHADOW = f"{NS}~derived"
LABEL_CONTRACT_OPS = sorted(
    op.name for op in ALL_OPERATIONS if op.stores_content and op.maturity == "stable"
)


class _Counter:
    """The `loom.write.derivation_missing` instrument: each add's attributes."""

    def __init__(self) -> None:
        self.added: list[dict[str, str]] = []

    def add(self, n: int, attributes: dict[str, str]) -> None:
        self.added += [attributes] * n


def _bot(w: World, kind: str) -> tuple[str, str]:
    """A fresh writer token of `kind` in `notes`, whose token run has read nothing, and its
    subject."""
    from server.auth.jwt import mint_token

    subject = f"sa:{kind}-{uuid.uuid4().hex[:6]}"
    token = mint_token(subject, w.org, [NS], ["writer"], ttl_seconds=600, credential_kind=kind)
    return token, subject


def _set(key: str, **declared: Any) -> dict[str, Any]:
    return {"namespace": NS, "agent": AGENT, "memory_key": key, "value": f"{key} text.", **declared}


async def _namespaces(w: World, key: str) -> list[str]:
    return sorted(str(r["namespace"]) for r in await w.rows("loom.memory", "memory_key", key))


async def _refused_writer(w: World, subject: str) -> tuple[str, str]:
    """The writer rule and kind on the ledger row of `subject`'s refused `memory.set`."""
    await events.get_emitter().flush_now()
    sql = (
        "SELECT args['writer_rule'] AS rule, args['writer_kind'] AS kind FROM loom.agent_events"
        " WHERE org = {org:String} AND subject = {s:String} AND operation = 'memory.set'"
        " AND NOT success SETTINGS select_sequential_consistency = 1"
    )
    for _ in range(50):
        row = await w.store.query_one(sql, {"org": w.org, "s": subject})
        if row:
            return str(row["rule"]), str(row["kind"])
        await asyncio.sleep(0.2)
    raise AssertionError(f"no ledger row of {subject}'s refused memory.set")


@pytest.mark.parametrize("kind", BOT_CREDENTIALS)
async def test_an_undeclared_set_that_read_nothing_is_refused_and_counted(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    w = world
    counter = _Counter()
    monkeypatch.setattr(labels.metrics, "_write_derivation_missing", counter)
    (token, subject), key = _bot(w, kind), f"undeclared-{kind}"
    assert_derivation_required(await w.op(token, "memory.set", _set(key)))
    assert counter.added == [{"op": "memory.set", "outcome": "refused"}]
    assert await _refused_writer(w, subject) == ("bot", kind)
    assert await _namespaces(w, key) == []
    # Content from outside Loom, declared: stored in the target, its label checked.
    wrote = await w.ok(token, "memory.set", _set(key, labels=[]))
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [])
    assert "label_unchecked_reason" not in wrote
    assert await _namespaces(w, key) == [NS]
    audited = await w.audited(key)
    assert (audited["writer_rule"], audited["writer_kind"]) == ("bot", kind)
    assert audited["declaration"] == "external"
    assert len(counter.added) == 1


async def test_an_agents_webhook_payload_declared_external_is_listed_as_such(
    world: World,  # noqa: F811
) -> None:
    from server.auth.jwt import mint_token

    w = world
    token, subject = _bot(w, "agent")
    payload = _set("webhook-payload", value='{"event": "deploy", "status": "ok"}', labels=[])
    wrote = await w.ok(token, "memory.set", payload)
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [])
    assert await _namespaces(w, "webhook-payload") == [NS]
    admin = mint_token(
        "admin@example.com", w.org, [NS], ["admin"], ttl_seconds=600, is_service_account=False
    )
    listed = await w.ok(
        admin, "governance.labelled_list", {"namespace": NS, "view": "external_content"}
    )
    groups = [g for g in listed["external"] if g["writer"].endswith(subject)]
    assert [g["writes"] for g in groups] == [1], listed


async def test_a_set_after_a_read_is_stored_labelled_from_it(
    world: World,  # noqa: F811
) -> None:
    w = world
    await run_reads.begin(w.org, "refusal-read", X)
    await _read(w.org, "run:refusal-read", X, R1)
    run = {"X-Loom-Run-Id": "refusal-read"}
    wrote = await w.ok(w.x, "memory.set", _set("read-first"), **run)
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [R1])
    assert await _namespaces(w, "read-first") == [SHADOW]


async def test_a_proposal_after_a_restricted_read_stays_out_of_the_queue(
    world: World,  # noqa: F811
) -> None:
    """The bot read a source that only some readers of the target may open."""
    w = world
    await run_reads.begin(w.org, "source-read", X)
    await _read(w.org, "run:source-read", X, R1)
    for dry_run in (True, False):
        response = await w.op(
            w.x,
            "memory.set",
            _set("restricted", proposed=True, dry_run=dry_run),
            **{"X-Loom-Run-Id": "source-read"},
        )
        assert response.status_code == 403, response.text[:400]
        detail = response.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("AUTH_INSUFFICIENT", "review_required")
        message = detail["message"]
        assert "reviewers" in message and "source references" in message
        assert "Keep the draft private" in message
        assert R1 not in message and "without proposed" not in message
        assert await _namespaces(w, "restricted") == []


async def test_a_personal_agents_undeclared_set_follows_the_person_rules(
    world: World,  # noqa: F811
) -> None:
    from server.auth.jwt import mint_token

    w = world
    agent = mint_token(
        "sa:p1-helper", w.org, [NS], ["writer"], ttl_seconds=600, credential_kind="personal_agent"
    )
    wrote = await w.ok(agent, "memory.set", _set("personal"))
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [])
    assert (await w.audited("personal"))["writer_rule"] == "person"


async def test_a_personal_agents_undeclared_set_is_refused_where_persons_writes_are_labelled(
    world: World,  # noqa: F811
) -> None:
    from server.auth.jwt import mint_token

    w = world
    person_writes = namespace_labels.NamespaceLabelFacts(label_person_writes=True)
    await namespace_labels.put_settings(w.org, NS, person_writes, set_by="admin")
    agent = mint_token(
        "sa:p1-helper", w.org, [NS], ["writer"], ttl_seconds=600, credential_kind="personal_agent"
    )
    r = await w.op(agent, "memory.set", _set("personal-labelled"))
    assert r.status_code == 422, r.text[:400]
    detail = r.json()["detail"]
    assert (detail["reason"], detail["setting"]) == ("derivation_required", "label_person_writes")
    assert await _namespaces(w, "personal-labelled") == []


async def test_each_undeclared_bulk_entry_is_refused_alone(
    world: World,  # noqa: F811
) -> None:
    w = world
    token, _ = _bot(w, "service_account")
    entries = [
        {"memory_key": "bulk-declared", "value": "From outside.", "labels": []},
        {"memory_key": "bulk-bare", "value": "From nowhere."},
    ]
    reply = await w.ok(
        token, "memory.bulk_set", {"namespace": NS, "agent": AGENT, "entries": entries}
    )
    got = [(r["memory_key"], r["version"] > 0, r["conflict_verdict"]) for r in reply["written"]]
    # The stored entry is checked against the rows close to it and finds none: `clear`.
    assert got == [("bulk-declared", True, "clear"), ("bulk-bare", False, "derivation_required")]
    assert all("label_unchecked_reason" not in r for r in reply["written"]), reply
    assert await _namespaces(w, "bulk-declared") == [NS]
    assert await _namespaces(w, "bulk-bare") == []

    # The reply above told the bot what `notes` holds close to its stored entry, a read its
    # token run records: a bot that read nothing sends the documents.
    token, _ = _bot(w, "service_account")
    documents = [
        {
            "source_uri": "notes/declared.md",
            "content": "# Declared\n\nFrom outside.\n",
            "labels": [],
        },
        {"source_uri": "notes/bare.md", "content": "# Bare\n\nFrom nowhere.\n"},
    ]
    added = await w.ok(token, "knowledge.bulk_add", {"namespace": NS, "entries": documents})
    declared, bare = added["outcomes"]
    assert (declared["written"], declared["label_checked"]) == (True, True), added
    assert (bare["written"], bare["outcome"], bare["refused"]["reason"]) == (
        False,
        "refused",
        "derivation_required",
    ), added
    assert await w.rows("loom.documents", "source_uri", "notes/bare.md") == []


async def test_each_stable_op_that_labels_what_it_stores_answers_contract_2(
    world: World,  # noqa: F811
) -> None:
    """A client reads the contract to know whether a replica refuses such a write: a
    replica a release behind answers contract 1 and stores it unlabelled."""
    w = world
    contracts: dict[str, int] = {}
    cursor: str | None = None
    while True:
        page = await w.ok(w.x, "ops.capabilities", {} if cursor is None else {"cursor": cursor})
        contracts |= {op["name"]: op["contract"] for op in page["ops"]}
        if (cursor := page["next_cursor"]) is None:
            break
    assert "memory.set" in LABEL_CONTRACT_OPS
    assert {n: contracts[n] for n in LABEL_CONTRACT_OPS} == dict.fromkeys(LABEL_CONTRACT_OPS, 2)


async def test_a_write_into_another_orgs_namespace_answers_no_label_refusal(
    world: World,  # noqa: F811
    mint_test_token: Any,
) -> None:
    w = world
    outsider = mint_test_token(org=f"{w.org}-other", namespaces=[NS], roles=["writer"])
    r = await w.op(outsider, "memory.set", _set("elsewhere"))
    assert r.status_code in (403, 404), r.text[:400]
    assert "derivation_required" not in r.text
    assert await _namespaces(w, "elsewhere") == []


async def test_an_unreadable_run_store_refuses_the_write_as_pending(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world

    async def unreadable(*_: Any, **__: Any) -> Any:
        raise run_reads.RunReadsUnavailable("down")

    monkeypatch.setattr(run_reads, "label_reads", unreadable)
    token, _ = _bot(w, "service_account")
    r = await w.op(token, "memory.set", _set("pending"))
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "derivation_pending"), r.text
    assert await _namespaces(w, "pending") == []
