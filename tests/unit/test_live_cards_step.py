# ruff: noqa: F811 — the `store` fixture is imported and named in signatures
"""A cards run: steps under the registration's own claim, each reading the head again and
writing at most CARDS_PER_STEP changed cards; the values read and each text screened once
per run; a card the knowledge plane refuses left for the next run while the others are
written; a card still owed to ClickHouse waited for without a step's slot; at most
CARDS_STEPS_AT_ONCE steps at once; a run that starts beside a change, in a task of its own
that carries no caller and no worker pass, after refreshing the namespace's catalogue
index; a re-check that stored a description of the tables the cards show otherwise, or
that ends a refusal, starting one, and the check worker's pass never building cards
itself.

A defect these fail on: a run that writes from a stale or removed head, writes again what
did not change, retires another writer's document, reads the values or screens a text
once per step, loops on cards a hold keeps, stops for good at a refused card or at a card
still owed to ClickHouse, writes such a card again, keeps its slot while it waits for one,
leaves the index stale when it fails, runs inside a pass a stop cuts, holds the
namespace's claim, lets a burst of changes step at once, starts at every re-check of a
table that takes inserts, or never starts for a registration refused at its add."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import current_auth
from server.core import background, leases
from server.core.errors import ChecksRequiredError, QuotaExceededError, SecretRefusedError
from server.core.secrets_at_rest import seal
from server.knowledge.app import screening, writes
from server.knowledge.domain.document_gate import HeldDocument
from server.knowledge.domain.sources import LIVE_CARDS_ACTOR
from server.knowledge.store.documents import StoredFields
from server.live.app import cards as live_cards
from server.live.app import registrations
from server.live.app import sources as handlers
from server.live.domain import cards as schema_cards
from server.live.domain import hop_grant
from server.live.domain.cards import ColumnValues
from server.live.domain.model import SourceRow
from server.live.store import remote_clickhouse
from server.live.store import specs as spec_store
from server.live.store.sources import CREDENTIAL_PURPOSE
from server.memory.app.provenance import writer_actor
from server.observability import audit
from server.workers import pass_context
from tests.fixtures.live.clickhouse import clickhouse_registration, source_row
from tests.unit.test_live_recheck import Told, _ready, told  # noqa: F401 — fixture reuse
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse

# The real retirement and value reads, which the world's fixture replaces.
_RETIRE = live_cards._retire
_READ_VALUES = live_cards.read_values
KEY = ("acme", "team", "events")
CLAIM = "live.cards/acme/team/events"
REMOVING = "live.cards.removing/acme/team/events"


def _row(tables: int = 20, **kw: Any) -> SourceRow:
    objects = [f"db.t{i:02d}" for i in range(tables)]
    described = [
        {"object": o, "comment": f"Table {o}.", "columns": [{"name": "id", "type": "UInt64"}]}
        for o in objects
    ]
    return source_row(
        clickhouse_registration(),
        **{"objects": objects, "objects_json": json.dumps(described), "check_state": "ready"} | kw,
    )


@dataclass
class World:
    """The registration a run reads, the cards stored under its prefix, and what the run
    did: claims taken, heads read, value reads, writes, retirements and publications."""

    row: SourceRow | None = field(default_factory=_row)
    stored: dict[str, StoredFields] = field(default_factory=dict)
    held: bool = True
    # Cards a legal hold keeps when the run retires them.
    holds: set[str] = field(default_factory=set)
    claims: list[tuple[str, float]] = field(default_factory=list)
    heads: list[bool] = field(default_factory=list)
    value_reads: int = 0
    writes: list[dict[str, Any]] = field(default_factory=list)
    retires: list[str] = field(default_factory=list)
    published: list[tuple[str, str]] = field(default_factory=list)
    # Cards whose write the knowledge plane refuses, and the error it raises.
    refusals: set[str] = field(default_factory=set)
    refusal: Exception = field(default_factory=lambda: SecretRefusedError(kinds=["api_key"]))
    # The answers of the next reads of whether a card write or retirement still waits on
    # its publication to ClickHouse; no once they run out.
    owed: list[bool] = field(default_factory=list)
    # The answers of the next reads of whether an applied remove waits for the claim; no
    # once they run out.
    removing: list[bool] = field(default_factory=list)
    # Shared lease-store holders (e.g. live.cards.resume/... -> source_id).
    lease_holders: dict[str, str] = field(default_factory=dict)

    def steps(self) -> int:
        return len(self.claims)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()

    @asynccontextmanager
    async def holding(name: str, *, ttl_s: float, wait_s: float = 0.0) -> AsyncIterator[bool]:
        w.claims.append((name, ttl_s))
        yield w.held

    async def row(org: str, ns: str, name: str, *, fresh: bool = False) -> SourceRow | None:
        w.heads.append(fresh)
        return w.row

    async def header(org: str, ns: str, name: str, digest: str) -> dict[str, Any]:
        return {"description": "Events.", "cards": {}}

    async def read_values(row: SourceRow) -> dict[str, dict[str, ColumnValues]]:
        w.value_reads += 1
        return {}

    async def stored(org: str, ns: str, prefix: str) -> dict[str, StoredFields]:
        return {u: c for u, c in w.stored.items() if u.startswith(prefix)}

    async def owed(org: str, ns: str, name: str) -> bool:
        return w.owed.pop(0) if w.owed else False

    async def any_live(names: list[str], **_: Any) -> str | None:
        assert names == [REMOVING]
        return REMOVING if w.removing and w.removing.pop(0) else None

    async def upsert(body: Any, **kw: Any) -> None:
        if body.source_uri in w.refusals:
            raise w.refusal
        w.writes.append(
            {
                "uri": body.source_uri,
                "actor": writer_actor(),
                "auth": current_auth(),
                "pass": pass_context.current(),
                "route": kw["review_route"],
                "class": body.source_class,
            }
        )
        # The title and description as the write's screen stores them, at the next revision.
        before = w.stored.get(body.source_uri)
        w.stored[body.source_uri] = StoredFields(
            body.source_uri,
            LIVE_CARDS_ACTOR,
            screening.masked(body.title),
            screening.masked(body.description),
            tuple(body.tags),
            json.dumps(body.metadata),
            (before.revision if before else 0) + 1,
        )

    async def retire(org: str, ns: str, uri: str, *, revision: int) -> live_cards.Retirement:
        assert revision == w.stored[uri].revision  # the revision the step read
        w.retires.append(uri)
        if uri in w.holds:
            return live_cards.Retirement(held=1)
        w.stored.pop(uri)
        return live_cards.Retirement(retired=1)

    async def take_lease(name: str, *, ttl_s: float, holder: str | None = None, **_: Any) -> Any:
        if name in w.lease_holders:
            return None
        w.lease_holders[name] = holder or "worker"
        return object()

    async def holder_row(name: str, *, ch: Any = None) -> leases.HolderRow | None:
        from server.core.datetimes import utc_now

        if (holder := w.lease_holders.get(name)) is None:
            return None
        return leases.HolderRow(holder=holder, acquired_at=utc_now(), stale=False)

    async def release_as(name: str, holder: str, *, ch: Any = None) -> None:
        if w.lease_holders.get(name) == holder:
            w.lease_holders.pop(name, None)

    monkeypatch.setattr(leases, "holding", holding)
    monkeypatch.setattr(leases, "any_live", any_live)
    monkeypatch.setattr(leases, "take", take_lease)
    monkeypatch.setattr(leases, "holder_row", holder_row)
    monkeypatch.setattr(leases, "release_as", release_as)
    monkeypatch.setattr(registrations, "row", row)
    monkeypatch.setattr(spec_store, "header", header)
    monkeypatch.setattr(live_cards, "read_values", read_values)
    monkeypatch.setattr(live_cards, "_stored", stored)
    monkeypatch.setattr(live_cards, "_owed", owed)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(live_cards, "_retire", retire)
    monkeypatch.setattr(live_cards, "publish", lambda *where: w.published.append(where))
    monkeypatch.setattr(live_cards, "_STEPS", asyncio.Semaphore(live_cards.CARDS_STEPS_AT_ONCE))
    yield w


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The waits of a run between its tries and steps, which return at once."""
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    monkeypatch.setattr(live_cards.asyncio, "sleep", sleep)
    return waits


async def test_twenty_cards_take_three_steps_with_the_values_read_once(world: World) -> None:
    assert await live_cards.run_cards(*KEY) is True
    assert world.steps() == 3 and world.value_reads == 1
    assert world.claims[0] == (CLAIM, leases.claim_ttl_s(live_cards.CARDS_STEP_S))
    assert world.heads == [True, True, True]
    assert len(world.writes) == 20 and len({w["uri"] for w in world.writes}) == 20
    assert {(w["actor"], w["route"], w["class"]) for w in world.writes} == {
        (LIVE_CARDS_ACTOR, "internal:live-schema-cards", "derived")
    }
    # Nothing changed since: one step writes nothing.
    world.claims.clear()
    assert await live_cards.run_cards(*KEY) is True
    assert world.steps() == 1 and len(world.writes) == 20
    # The catalogue index is the scheduled refresh's, never a step's.
    assert world.published == []


async def test_a_card_another_writer_or_an_earlier_build_changed_is_written_again(
    world: World,
) -> None:
    """Fails when a run keeps a card whose writer, text digest, title, description, tags
    or metadata differ from the card it builds. An earlier build lets any writer change a
    card's fields but its text, and the card then keeps the cards writer as its author;
    a held card kept over a remove names the source id it had."""
    await live_cards.run_cards(*KEY)
    edits: list[dict[str, Any]] = [
        {"actor": "human:dana@example.com"},
        {"title": "Mine"},
        {"description": "Mine."},
        {"tags": ("live-card",)},
        {"metadata": {"source_revision": "0" * 64}},
        {"metadata": {"live_source_id": "src-before"}},
    ]
    changed = [schema_cards.card_address("events", f"db.t{i:02d}") for i in range(len(edits))]
    for uri, edit in zip(changed, edits, strict=True):
        stored = world.stored[uri]
        if "metadata" in edit:
            edit = {"metadata": json.dumps(json.loads(stored.metadata) | edit["metadata"])}
        world.stored[uri] = stored._replace(**edit)
    world.writes.clear()
    await live_cards.run_cards(*KEY)
    assert sorted(w["uri"] for w in world.writes) == changed


async def test_a_card_whose_description_the_screen_changed_is_not_written_again(
    world: World,
) -> None:
    """Fails when a run compares a card's description as built with the one stored, which
    the screen masked and stripped of tag characters, and so writes the card again at every
    step and every run."""
    cloud = "AKIA" + "Q7" * 8  # a cloud key's shape
    described = [
        {
            "object": "db.t00",
            "comment": f"Requests keyed by {cloud}{chr(0xE0041)}.",
            "columns": [{"name": "id", "type": "UInt64"}],
        }
    ]
    world.row = _row(tables=1, objects_json=json.dumps(described))
    await live_cards.run_cards(*KEY)
    [card] = world.stored.values()
    assert card.description == "Requests keyed by [secret removed: cloud_key]."
    world.claims.clear()
    await live_cards.run_cards(*KEY)
    assert len(world.writes) == 1 and world.steps() == 1


async def test_a_run_screens_each_stored_cards_text_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every step screens again the title and description of each card it
    compares, so a first build runs the secret detector over the same texts at each of its
    steps, or when a step screens a card it writes anyway, as none is stored."""
    screened: list[str] = []
    masked_all = screening.masked_all

    async def counted(texts: list[str], allow: Any = ()) -> list[str]:
        screened.extend(texts)
        return await masked_all(texts, allow)

    monkeypatch.setattr(screening, "masked_all", counted)
    await live_cards.run_cards(*KEY)
    # Three steps: the first compares no stored card, the next two the 16 cards written
    # before them, each once.
    assert world.steps() == 3 and len(screened) == len(set(screened)) == 2 * 16
    screened.clear()
    await live_cards.run_cards(*KEY)
    assert len(screened) == len(set(screened)) == 2 * 20


async def test_a_table_left_out_retires_its_card_and_a_held_card_ends_the_run(
    world: World,
) -> None:
    await live_cards.run_cards(*KEY)
    world.row = _row(tables=8)
    gone = sorted(schema_cards.card_address("events", f"db.t{i:02d}") for i in range(8, 20))
    world.holds = set(gone)
    world.claims.clear()
    await live_cards.run_cards(*KEY)
    # Every retirement a hold refuses is tried once, in one step, and the run ends there.
    assert world.retires == gone and world.steps() == 1
    world.holds.clear()
    world.retires.clear()
    world.claims.clear()
    await live_cards.run_cards(*KEY)
    assert world.retires == gone[:8] + gone[8:] and world.steps() == 2


async def test_a_run_retires_only_the_cards_writers_documents(world: World) -> None:
    """Fails when a run deletes a document another writer put under the source's prefix,
    which only an applied remove asks for."""
    await live_cards.run_cards(*KEY)
    theirs = "live-card:events:db.notes"
    world.stored[theirs] = StoredFields(theirs, "human:dana@example.com", "", "", (), "{}")
    world.row = _row(tables=19)
    await live_cards.run_cards(*KEY)
    assert world.retires == [schema_cards.card_address("events", "db.t19")]
    assert theirs in world.stored


async def test_a_run_keeps_a_card_another_writer_stored_after_its_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that takes no cards claim, as one an upgrade still runs, writes a card's
    address between a step's read of the stored cards and its retirement. Fails when the
    retirement deletes that writer's document: a run deletes only the revision it read."""
    await live_cards.run_cards(*KEY)
    world.row = _row(tables=18)
    theirs, gone = (schema_cards.card_address("events", f"db.t{i}") for i in (18, 19))
    page = live_cards._stored  # the world's
    deletes: list[tuple[str, int | None]] = []
    audited: list[str] = []

    async def stored(org: str, ns: str, prefix: str) -> dict[str, StoredFields]:
        read = await page(org, ns, prefix)
        mine = world.stored[theirs]
        world.stored[theirs] = mine._replace(actor="human:dana@example.com", revision=2)
        return read

    async def delete(body: Any, **_: Any) -> Any:
        deletes.append((body.source_uri, body.expected_revision))
        expected = body.expected_revision
        if expected is not None and expected != world.stored[body.source_uri].revision:
            return SimpleNamespace(deleted=False, conflict=True)
        del world.stored[body.source_uri]
        return SimpleNamespace(deleted=True, conflict=False)

    async def emit(event: str, *, subject: Any, **_: Any) -> None:
        audited.append(subject["source_uri"])

    monkeypatch.setattr(live_cards, "_stored", stored)
    monkeypatch.setattr(live_cards, "_retire", _RETIRE)
    monkeypatch.setattr(writes, "handle_knowledge_delete", delete)
    monkeypatch.setattr(audit, "emit", emit)
    await live_cards.run_cards(*KEY)
    assert deletes == [(theirs, 1), (gone, 1)] and audited == [gone]
    assert world.stored[theirs].actor == "human:dana@example.com" and gone not in world.stored


async def test_a_refused_card_is_left_and_the_cards_after_it_are_written(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Every card of the first step but one is refused: the run tries each once, writes
    every other card, and the next run tries the refused ones again."""
    refused = {schema_cards.card_address("events", f"db.t{i:02d}") for i in range(7)}
    world.refusals = set(refused)
    assert await live_cards.run_cards(*KEY) is True
    assert len(world.writes) == 13 and refused.isdisjoint(w["uri"] for w in world.writes)
    assert world.steps() == 3
    assert caplog.text.count("not written: SecretRefusedError") == 7
    world.refusals.clear()
    world.claims.clear()
    await live_cards.run_cards(*KEY)
    assert len(world.writes) == 20 and world.steps() == 1


async def test_a_new_card_past_the_orgs_document_limit_is_left_and_revisions_go_on(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The org holds all the documents it may when a table is added: its new card is
    refused while a changed card of a stored one is still written. Fails when the quota
    refusal ends the run, so while the org stays at its limit no schema change reaches
    the source's stored cards."""
    await live_cards.run_cards(*KEY)
    world.writes.clear()
    world.row = _row(21, objects_json=_row(21).objects_json.replace("Table db.t19.", "Events."))
    new = schema_cards.card_address("events", "db.t20")
    world.refusals, world.refusal = {new}, QuotaExceededError("documents", 20, 20, 1, "now")
    assert await live_cards.run_cards(*KEY) is True
    assert [w["uri"] for w in world.writes] == [schema_cards.card_address("events", "db.t19")]
    assert "not written: QuotaExceededError" in caplog.text


async def test_a_card_a_required_suite_holds_is_left_and_the_cards_after_it_go_on(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """A required regression suite covers the first card's address when a schema change
    alters it and a later card and leaves a table out: the held card is left, the later
    one is written and the table's card retired. Fails when the suite's refusal ends the
    run, so until an admin records passing results no card after the held one changes."""
    await live_cards.run_cards(*KEY)
    world.writes.clear()
    changed = _row(19).objects_json.replace("Table db.t00.", "Sessions.")
    world.row = _row(19, objects_json=changed.replace("Table db.t18.", "Visits."))
    held = schema_cards.card_address("events", "db.t00")
    world.refusals = {held}
    world.refusal = ChecksRequiredError([HeldDocument(held, "cards", 1, "missing", 0, 0, 0, "")])
    assert await live_cards.run_cards(*KEY) is True
    assert [w["uri"] for w in world.writes] == [schema_cards.card_address("events", "db.t18")]
    assert world.retires == [schema_cards.card_address("events", "db.t19")]
    assert "not written: ChecksRequiredError" in caplog.text


async def test_a_card_waiting_on_its_publication_is_waited_for_and_the_run_goes_on(
    world: World, slept: list[float]
) -> None:
    """A card the first step wrote still waits on its publication to ClickHouse at the next
    two steps. Fails when such a step trusts a page of the stored cards, which misses the
    card, and writes it again; or when the run ends there, leaving the other cards to a
    change a stable source may never get."""
    world.owed = [False, True, True]
    assert await live_cards.run_cards(*KEY) is True
    assert len(world.writes) == 20 and len({w["uri"] for w in world.writes}) == 20
    assert slept == [live_cards.OWED_WAIT_S] * 2
    assert world.steps() == 5 and world.value_reads == 1


async def test_a_run_waiting_on_a_publication_holds_no_step_slot(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run keeps its slot while it waits for a card's publication, so two
    sources whose publication lags hold every slot of the process through their waits."""
    slot = asyncio.Semaphore(1)
    held_while_waiting: list[bool] = []

    async def sleep(s: float) -> None:
        held_while_waiting.append(slot.locked())

    monkeypatch.setattr(live_cards, "_STEPS", slot)
    monkeypatch.setattr(live_cards.asyncio, "sleep", sleep)
    world.owed = [True, True]
    assert await live_cards.run_cards(*KEY) is True
    assert held_while_waiting == [False, False] and len(world.writes) == 20


async def test_a_publication_that_outlasts_the_waits_ends_the_run(
    world: World, slept: list[float]
) -> None:
    world.owed = [True] * 10
    assert await live_cards.run_cards(*KEY) is True
    assert world.writes == [] and world.value_reads == 0
    assert slept == [live_cards.OWED_WAIT_S] * live_cards.OWED_WAITS
    assert world.steps() == live_cards.OWED_WAITS + 1
    world.owed.clear()
    world.claims.clear()
    await live_cards.run_cards(*KEY)
    assert len(world.writes) == 20 and world.steps() == 3


async def test_a_refresh_publishes_the_index_first_whatever_its_run_does(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an approval whose cards run fails leaves its operation lines out of the
    catalogue index, or when a run after a schema change, which no line shows, refreshes
    the index for nothing."""

    async def failing(row: SourceRow) -> Any:
        raise RuntimeError("the target is unreachable")

    monkeypatch.setattr(live_cards, "read_values", failing)
    await live_cards._refresh_soon(*KEY, catalogue=True)
    assert world.published == [("acme", "team")] and world.writes == []
    await live_cards._refresh_soon(*KEY, catalogue=False)
    assert world.published == [("acme", "team")]


@pytest.mark.parametrize(
    "row",
    [None, _row(deleted=1), _row(check_state="refused")],
    ids=["missing", "removed", "refused"],
)
async def test_a_missing_removed_or_refused_registration_is_left_as_it_is(
    world: World, row: SourceRow | None
) -> None:
    world.row = row
    assert await live_cards.run_cards(*KEY) is True
    assert world.writes == [] and world.value_reads == 0


async def test_the_cards_a_refusal_left_are_made_once_the_registration_passes(
    world: World,
) -> None:
    """A re-add that adds a table and drops another, refused at its checklist: its run
    leaves the cards as they were, and the run once a check passes writes the new table's
    card and retires the dropped one's."""
    await live_cards.run_cards(*KEY)
    world.writes.clear()
    refused = _row(21, objects=[f"db.t{i:02d}" for i in range(1, 21)], check_state="refused")
    world.row = refused
    await live_cards.run_cards(*KEY)
    assert world.writes == [] and world.retires == []
    world.row = _row(21, objects=refused.objects, check_state="ready")
    await live_cards.run_cards(*KEY)
    assert [w["uri"] for w in world.writes] == [schema_cards.card_address("events", "db.t20")]
    assert world.retires == [schema_cards.card_address("events", "db.t00")]


async def test_a_run_stops_at_its_step_bound(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_cards, "CARDS_PER_STEP", 1)
    monkeypatch.setattr(live_cards, "CARDS_RUN_STEPS", 2)
    await live_cards.run_cards(*KEY)
    assert world.steps() == 2 and len(world.writes) == 2 and world.value_reads == 1


async def test_a_claim_another_process_holds_is_tried_again_then_left(
    world: World, slept: list[float]
) -> None:
    world.held = False
    await live_cards._refresh_soon(*KEY, catalogue=True)
    assert world.steps() == live_cards.CARDS_LEASE_TRIES == 3
    # The waits are between the tries: none after the last.
    assert slept == [live_cards.CARDS_LEASE_WAIT_S] * 2 and world.writes == []
    assert world.published == [("acme", "team")]


@pytest.mark.parametrize("applied", [True, False], ids=["applied", "refused"])
async def test_a_run_lets_a_waiting_remove_go_first(
    world: World, monkeypatch: pytest.MonkeyPatch, applied: bool
) -> None:
    """An applied remove marks itself while it waits for the claim: the run lets go of
    the claim at its next step and is tried again later, when it reads the remove's
    tombstone, or goes on when the remove was refused. Fails when the run takes the
    claim again between its steps, so a remove sent during a run of many steps almost
    never gets it and answers 503 until the run ends."""

    async def remove_ends(s: float) -> None:
        if applied:
            world.row = _row(deleted=1)

    monkeypatch.setattr(live_cards.asyncio, "sleep", remove_ends)
    world.removing = [False, True]
    await live_cards._refresh_soon(*KEY, catalogue=False)
    assert world.steps() == (3 if applied else 4)
    assert len(world.writes) == (live_cards.CARDS_PER_STEP if applied else 20)


async def test_a_cut_cards_run_is_noted_and_never_raises(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    @asynccontextmanager
    async def cut(name: str, *, ttl_s: float, wait_s: float = 0.0) -> AsyncIterator[bool]:
        yield True
        raise leases.ClaimExpired(name)

    monkeypatch.setattr(leases, "holding", cut)
    await live_cards._refresh_soon(*KEY, catalogue=False)
    assert "the run failed: ClaimExpired" in caplog.text


async def test_a_run_scheduled_in_a_stopped_pass_still_writes(world: World) -> None:
    async def in_a_pass() -> None:
        ctx = pass_context.begin("live-source-check")
        ctx.stopped.set()
        live_cards.schedule_refresh(*KEY)

    await asyncio.create_task(in_a_pass())
    assert await background.drain_task_sets(timeout_s=5)
    assert len(world.writes) == 20
    assert {(w["pass"], w["auth"]) for w in world.writes} == {(None, None)}


async def test_cards_steps_bounded(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a burst of changes makes more than CARDS_STEPS_AT_ONCE steps, value reads
    among them, at once in a process."""
    running, most = 0, 0

    @asynccontextmanager
    async def holding(name: str, *, ttl_s: float, wait_s: float = 0.0) -> AsyncIterator[bool]:
        nonlocal running, most
        running += 1
        most = max(most, running)
        try:
            await asyncio.sleep(0.01)
            yield True
        finally:
            running -= 1

    monkeypatch.setattr(leases, "holding", holding)
    for i in range(5):
        live_cards.schedule_refresh("acme", "team", f"events{i}")
    assert await background.drain_task_sets(timeout_s=5)
    assert most == live_cards.CARDS_STEPS_AT_ONCE == 2


async def test_value_reads_end_at_their_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read that hangs past VALUES_S reads "the read did not finish", and the column
    whose read already answered keeps its values."""
    typed = json.dumps(
        [
            {
                "object": "db.events",
                "columns": [
                    {"name": "service", "type": "String"},
                    {"name": "region", "type": "String"},
                ],
            }
        ]
    )
    row = source_row(
        clickhouse_registration(),
        objects_json=typed,
        attested_objects=["db.events"],
        value_columns=["db.events.service", "db.events.region"],
    )

    @asynccontextmanager
    async def client_for(row: SourceRow, host: str) -> AsyncIterator[Any]:
        yield object()

    async def read(client: Any, sql: str, params: Any = None, **kw: Any) -> Any:
        if params["col"] == "service":
            await asyncio.sleep(30)
        return [{"v": "eu"}, {"v": "us"}]

    from server.live.app.engines import clickhouse as ch_engine

    monkeypatch.setattr(ch_engine, "client_for", client_for)
    monkeypatch.setattr(remote_clickhouse, "query", read)
    monkeypatch.setattr(live_cards, "VALUES_S", 0.05)
    values = await asyncio.wait_for(live_cards.read_values(row), timeout=5)
    assert values == {
        "db.events": {
            "service": ColumnValues(reason=schema_cards.NOT_FINISHED),
            "region": ColumnValues(("eu", "us"), sampled=True),
        }
    }


async def test_an_obo_sources_value_reads_are_never_handed_its_key(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a cards run hands its value reads an `obo` row's signing key, which the
    login would send upstream as a password: engine code reads the row without it."""
    from server.live.app.engines import clickhouse as ch_engine

    sealed = seal(CREDENTIAL_PURPOSE, hop_grant.new_key()[0])
    stored = _row(
        credential_mode="obo",
        credential_enc=sealed,
        attested_objects=["db.t00"],
        value_columns=["db.t00.id"],
    )
    world.row = stored
    handed: list[SourceRow] = []
    logins: list[str] = []

    async def read_values(row: SourceRow) -> dict[str, dict[str, ColumnValues]]:
        handed.append(row)
        return await _READ_VALUES(row)

    async def pin(row: SourceRow, host: str | None = None) -> registrations.Pinned:
        return registrations.Pinned(host or row.host, "203.0.113.7", "")

    async def client(target: Any, *, password: str, **_: Any) -> Any:
        logins.append(password)
        return object()

    monkeypatch.setattr(live_cards, "read_values", read_values)
    monkeypatch.setattr(registrations, "pin", pin)
    monkeypatch.setattr(remote_clickhouse, "client", client)
    monkeypatch.setattr(ch_engine, "_CLIENTS", ch_engine._Clients())
    assert await live_cards.run_cards(*KEY) is True
    assert [r.credential_enc for r in handed] == [""]
    # A row with no key opens no client, so nothing logs in, and the stored row keeps it.
    assert logins == []
    assert world.row is stored and stored.credential_enc == sealed


# ---- the re-check that starts a run


async def test_recheck_schedules_cards_on_schema_change(
    store: Store, told: Told, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims_at_schedule: list[set[str]] = []

    def schedule(*key: str) -> None:
        claims_at_schedule.append(set(store.held))
        store.refreshes.append(key)

    monkeypatch.setattr(live_cards, "schedule_refresh", schedule)
    _ready(store)
    await handlers.recheck(*KEY, notify=False)
    # The target described the tables again: one run, once the namespace's claim is free.
    assert store.refreshes == [KEY] and claims_at_schedule == [set()]
    await handlers.recheck(*KEY, notify=False)
    assert store.refreshes == [KEY]  # the same description
    store.target.grants.append("GRANT INSERT ON db.events TO reader")
    row = await handlers.recheck(*KEY, notify=False)
    assert row is not None and row["check_state"] == "refused"
    assert store.refreshes == [KEY]  # a failed check keeps the stored description


async def test_a_recheck_that_ends_a_refusal_schedules_cards(
    store: Store, told: Told, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a registration refused with the description of its tables stored, as an
    add, a rotate or an approval whose checklist refused stores it, gets no cards run when
    a re-check passes with that same description: the run of the refused write left it as
    it was."""

    def schedule(org: str, ns: str, name: str) -> None:
        store.refreshes.append((org, ns, name))

    monkeypatch.setattr(live_cards, "schedule_refresh", schedule)
    _ready(store)
    passed = await handlers.recheck(*KEY, notify=False)
    assert passed is not None
    store.refreshes.clear()
    store.seed(
        active_spec="d1",
        check_items=passed["check_items"],
        check_state="refused",
        objects_json=passed["objects_json"],
    )
    row = await handlers.recheck(*KEY, notify=False)
    assert row is not None and row["check_state"] == "ready"
    assert row["objects_json"] == passed["objects_json"] and store.refreshes == [KEY]
    await handlers.recheck(*KEY, notify=False)
    assert store.refreshes == [KEY]  # ready, and the same description


async def test_a_row_count_within_its_band_schedules_no_cards(store: Store, told: Told) -> None:
    """Fails when every insert into an attested table starts a cards run at its next
    re-check: the card shows the count's band, never the count."""
    _ready(store, attested_objects=["db.events"])
    await handlers.recheck(*KEY, notify=False)
    assert store.refreshes == [KEY]
    store.target.total_rows = 900
    row = await handlers.recheck(*KEY, notify=False)
    assert row is not None and json.loads(row["objects_json"])[0]["total_rows"] == 900
    assert store.refreshes == [KEY]  # still under 1 thousand
    store.target.total_rows = 5_000
    await handlers.recheck(*KEY, notify=False)
    assert store.refreshes == [KEY, KEY]  # 1 thousand to 1 million


async def test_owed_wait_follows_pg_delivery_idle_interval_and_marks_incomplete(
    world: World, slept: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When pg_delivery_idle_interval_seconds exceeds OWED_WAIT_S, owed waits follow it,
    and giving up records a shared resume mark in the lease store so any replica can
    resume it."""
    monkeypatch.setattr(live_cards.settings, "pg_delivery_idle_interval_seconds", 60)
    world.owed = [True] * (live_cards.OWED_WAITS + 1)
    assert world.row is not None

    assert await live_cards.run_cards(*KEY) is True
    assert slept == [60.0] * live_cards.OWED_WAITS
    assert await live_cards.needs_resume(*KEY, source_id=world.row.source_id) is True

    # Once owed clears, the resumed run finishes and clears the shared resume mark.
    world.owed.clear()
    assert await live_cards.run_cards(*KEY) is True
    assert await live_cards.needs_resume(*KEY, source_id=world.row.source_id) is False


async def test_recheck_resumes_incomplete_cards_run_across_workers(
    store: Store, told: Told, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source whose previous cards run stopped early on one worker (e.g. owed timeout)
    records its resume mark in the shared lease store, so a fresh worker running recheck
    with an unchanged schema still schedules a resume."""
    _ready(store)
    row = await handlers.recheck(*KEY, notify=False)
    assert row is not None
    store.refreshes.clear()

    # Without a shared resume mark, an unchanged recheck schedules nothing.
    await handlers.recheck(*KEY, notify=False)
    assert store.refreshes == []

    # Worker A hits OWED_WAITS during run_cards and writes the shared lease mark.
    await live_cards._mark_incomplete(*KEY, row["source_id"])
    assert live_cards._resume_mark(*KEY) in store.lease_holders

    # Worker B (no process-local state) runs an unchanged recheck and resumes the run.
    await handlers.recheck(*KEY, notify=False)
    assert store.refreshes == [KEY]


async def test_removal_after_owed_timeout_clears_incomplete_and_name_reuse_does_not_misfire(
    store: Store, told: Told, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removing a source after an owed-wait timeout clears its shared resume mark; and if
    a stale mark from a prior registration remains when the name is reused with a new
    source_id, recheck releases it instead of scheduling a spurious resume."""
    from server.live.api.models_sources import LiveSourceRemoveInput

    _ready(store)
    first = await handlers.recheck(*KEY, notify=False)
    assert first is not None
    first_id = first["source_id"]
    store.refreshes.clear()

    # Simulate the prior registration exhausting its owed waits.
    await live_cards._mark_incomplete(*KEY, first_id)
    assert await live_cards.needs_resume(*KEY, source_id=first_id) is True

    # Publication finishes and the source is removed via handle_remove (no run_cards).
    async def no_owed(org: str, ns: str, name: str) -> bool:
        return False

    async def no_retire(org: str, ns: str, name: str, *, requester: str) -> live_cards.Retirement:
        return live_cards.Retirement()

    monkeypatch.setattr(live_cards, "_owed", no_owed)
    monkeypatch.setattr(live_cards, "retire_registration", no_retire)
    out = await handlers.handle_remove(
        LiveSourceRemoveInput(org=KEY[0], namespace=KEY[1], name=KEY[2], apply=True)
    )
    assert out.removed is True
    assert live_cards._resume_mark(*KEY) not in store.lease_holders
    assert await live_cards.needs_resume(*KEY, source_id=first_id) is False

    # Even if a stale mark for the old source_id survived, reusing the same name with a
    # new source_id releases the stale mark on recheck without scheduling a resume.
    _ready(store, source_id="src-reused-name")
    reused = await handlers.recheck(*KEY, notify=False)
    assert reused is not None and reused["source_id"] == "src-reused-name"
    store.refreshes.clear()

    await live_cards._mark_incomplete(*KEY, first_id)
    await handlers.recheck(*KEY, notify=False)
    assert store.refreshes == []
    assert live_cards._resume_mark(*KEY) not in store.lease_holders
