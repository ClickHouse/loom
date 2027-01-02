"""`memory.suggestions` lists and counts a pending suggestion only while the caller can read
both its ends, by id, at the text it was made from, served or held where the caller sees
the held row; every other suggestion is neither named nor counted, and no cursor stands at
it or says it follows. A key the caller cannot read counts nothing. The answer names who
said the rows from the caller's side, which way a link runs, what its target is, and the
kind suggestions an evidence link needs accepted with it. A cursor reads on after the last
suggestion a page serves, names none, and reads back only in the read scope it was issued
to."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from loom.errors import from_response

from server.core import request_work
from server.core.ch import sequential_reads_var
from server.core.errors import ScopeTooLargeError, ValidationError, classified
from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_suggestions import MemorySuggestionsInput, MemorySuggestionsOutput
from server.memory.app import capture_review, link_suggestions, suggestions_ops
from server.memory.domain import link_suggestions as domain
from server.memory.domain.record_kinds import SET_ASIDE, STATUS
from server.memory.store import link_suggestions as store
from server.memory.store import reads
from server.memory.store.reads import _end_head
from server.memory.store.rows import EndHead, MemoryRow
from server.observability.budget_shape import budget_shape_var
from server.settings import settings

ORG, NS = "acme", "team"
AT = datetime(2026, 11, 20, 9, 0, 0)
ANA, BO = "human:ana@example.test", "human:bo@example.test"
# A key read answers at most this many suggestions per key asked, in all.
PER_KEY = store._PER_KEY


def head(mid: str, key: str, **over: Any) -> MemoryRow:
    """A live row of the namespace, read by id."""
    fields: dict[str, Any] = {
        "memory_id": mid,
        "org": ORG,
        "namespace": NS,
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "s-1",
        "memory_key": key,
        "memory_type": "semantic",
        "value": f"the text of {key}",
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": AT,
        "expires_at": None,
        "content_sha256": f"sha-{mid}",
        "actor": ANA,
    }
    return MemoryRow(**(fields | over))


def stored(
    memory: MemoryRow, target: MemoryRow | None = None, n: int = 0, **over: Any
) -> dict[str, Any]:
    """A pending suggestion as the store reads it, bound to its ends' revisions: a link to
    `target` going out of `memory`, else a kind suggestion for `memory`."""
    relation = over.pop("relation", "depends_on" if target is not None else "")
    from_key, to_key = (memory.memory_key, target.memory_key) if target else (memory.memory_key, "")
    from_key, to_key = over.pop("ends", (from_key, to_key))
    fp = (
        domain.fingerprint_link(ORG, NS, from_key, relation, to_key)
        if target is not None
        else domain.fingerprint_kind(ORG, NS, memory.memory_key, over.get("suggested_kind", ""))
    )
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        # As read, a FixedString is bytes.
        "fingerprint": fp.encode(),
        "id": domain.wire_id(fp),
        "type": "link" if target is not None else "kind",
        "state": "pending",
        "memory_key": memory.memory_key,
        "memory_id": memory.memory_id,
        "memory_sha256": memory.content_sha256,
        "agent": "claude-code",
        # As `pending_row` stores them: the ends' users.
        "user_id": memory.user_id,
        "session_id": "s-1",
        "suggested_kind": "",
        "suggested_status": "",
        "relation": relation,
        "from_key": from_key,
        "to_key": to_key,
        "target_key": target.memory_key if target else "",
        "target_memory_id": target.memory_id if target else "",
        "target_sha256": target.content_sha256 if target else "",
        "target_user_id": target.user_id if target else "-",
        "reason": "one rests on the other",
        "quote": "rests on the other" if target else "",
        "source_class": "derived",
        "said_by": "user",
        "owners": [ANA],
        "capture_id": "c-1",
        "workstream": "",
        "held": 0,
        "model": "m",
        "prompt_version": domain.PROMPT_VERSION,
        "first_seen_at": AT,
        "suggested_at": AT - timedelta(minutes=n),
        "expires_at": AT + domain.EXPIRY,
        "decided_by": "",
        "decided_at": None,
        "decision_code": "",
        "decision_note": "",
        "retain_until": AT + domain.EXPIRY + domain.PENDING_TAIL,
        "version": 1,
    }
    return row | over


@dataclass
class World:
    """The namespace a call reads: the stored suggestions newest first, the rows by id, the
    keys that hold a readable row, and every read made."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    heads: dict[str, MemoryRow] = field(default_factory=dict)
    readable: set[str] = field(default_factory=set)
    reads: list[tuple[str, Any]] = field(default_factory=list)

    def add(self, *rows: MemoryRow) -> None:
        self.heads |= {r.memory_id: r for r in rows}

    def _pending(self, include_held: bool) -> list[dict[str, Any]]:
        return [r for r in self.rows if include_held or not r["held"]]

    async def pending_page(self, org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        """As the store answers: the walk's columns alone, and for a `reader` only the
        suggestions whose ends are that user's rows."""
        self.reads.append(("page", kw))
        after, reader = kw["after"], kw.get("reader")
        rows = [
            r
            for r in self._pending(kw["include_held"])
            if (after is None or (r["suggested_at"], r["fingerprint"].decode()) < after)
            and (
                reader is None
                or (
                    r["user_id"] == reader
                    and (r["type"] == "kind" or r["target_user_id"] == reader)
                )
            )
        ]
        return [{c: r[c] for c in store.WALKED_COLS} for r in rows[: kw["scan"]]]

    async def by_fingerprints(
        self, org: str, namespace: str, fps: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        self.reads.append(("rows", list(fps)))
        return {r["fingerprint"].decode(): r for r in self.rows if r["fingerprint"].decode() in fps}

    async def pending_for_keys(
        self,
        org: str,
        namespace: str,
        keys: Sequence[str],
        *,
        now: datetime,
        kinds_only: bool = False,
    ) -> list[dict[str, Any]]:
        """As the store answers: every kind suggestion on `keys`, or the newest
        `PER_KEY` suggestions per key asked, in all."""
        if not keys:
            return []
        self.reads.append(("kinds" if kinds_only else "keys", list(keys)))
        rows = [r for r in self.rows if r["from_key"] in keys or r["to_key"] in keys]
        if kinds_only:
            return [r for r in rows if r["type"] == "kind"]
        return rows[: PER_KEY * len(keys)]

    async def heads_by_ids(
        self, org: str, namespace: str, ids: Sequence[str], *, strong: bool = False
    ) -> dict[str, MemoryRow]:
        self.reads.append(("heads", sorted(ids)))
        return {i: self.heads[i] for i in ids if i in self.heads}

    async def end_heads(
        self, org: str, namespace: str, ids: Sequence[str], *, strong: bool = False
    ) -> dict[str, EndHead]:
        """The same heads without their text, as the walk judges them."""
        self.reads.append(("ends", sorted(ids)))
        return {i: _end_head(self.heads[i]) for i in ids if i in self.heads}

    async def get_many_by_keys(self, identity: Any, keys: list[str], **kw: Any) -> list[MemoryRow]:
        self.reads.append(("keys_readable", keys))
        return [
            r for r in self.heads.values() if r.memory_key in keys and r.memory_key in self.readable
        ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """A server with sign-in, the caller Ana, in a namespace that is not hers."""
    w = World()
    for name in ("pending_page", "by_fingerprints", "pending_for_keys"):
        monkeypatch.setattr(store, name, getattr(w, name))
    monkeypatch.setattr(reads, "own_heads_by_ids", w.heads_by_ids)
    monkeypatch.setattr(reads, "own_end_heads", w.end_heads)
    monkeypatch.setattr(reads, "get_many_by_keys", w.get_many_by_keys)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(link_suggestions, "session_owner", lambda: ANA)
    held_seen(monkeypatch, ANA)
    return w


def held_seen(monkeypatch: pytest.MonkeyPatch, seen: str | None) -> None:
    async def visible_to(org: str, namespace: str) -> str | None:
        return seen

    monkeypatch.setattr(capture_review, "visible_to", visible_to)


def narrowed(monkeypatch: pytest.MonkeyPatch, user_id: str) -> None:
    scope = ReadFilters(scope="own_user", user_id=user_id, session_id=None)
    monkeypatch.setattr(link_suggestions, "request_scope", lambda: scope)


async def page(**kw: Any) -> MemorySuggestionsOutput:
    return await suggestions_ops.handle_memory_suggestions(
        MemorySuggestionsInput(org=ORG, namespace=NS, **kw)
    )


async def test_an_unreadable_end_is_neither_listed_nor_counted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = head("m-1", "auth/login", user_id="ana")
    theirs = head("m-2", "auth/tokens", user_id="bo")
    team = head("m-3", "auth/session")
    world.add(mine, theirs, team)
    world.rows = [stored(mine, theirs, 0), stored(mine, team, 1)]
    narrowed(monkeypatch, "ana")
    out = await page()
    assert (out.suggestions, out.total, out.next_cursor) == ([], 0, "")
    # Bo's row is never named, nor is the team row an own-user token cannot read.
    assert "auth/tokens" not in out.model_dump_json()
    narrowed(monkeypatch, "bo")
    out = await page()
    assert (out.suggestions, out.total) == ([], 0)


async def test_a_changed_or_deleted_end_is_neither_listed_nor_counted(world: World) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0, target_sha256="sha-before")]
    out = await page()
    assert (out.suggestions, out.total) == ([], 0)
    # A deleted end reads as absent, as an unreadable one does.
    world.rows = [stored(a, b, 0)]
    del world.heads["m-2"]
    out = await page()
    assert (out.suggestions, out.total) == ([], 0)


async def test_a_decision_retired_behind_its_successor_stays_listed(world: World) -> None:
    # A `supersedes` accept that failed after the older decision left behind the new one:
    # the suggestion stays listed, so the same accept can be sent again. Behind any other
    # decision the older end changed, and the suggestion is not listed.
    new = head("m-1", "decision:1111111111111111", memory_type="decision")
    old = head(
        "m-2",
        "decision:2222222222222222",
        memory_type="decision",
        status="superseded",
        superseded_by="m-1",
    )
    world.add(new, old)
    world.rows = [stored(new, old, 0, relation="supersedes")]
    out = await page()
    assert [(s.relation, s.target_key) for s in out.suggestions] == [("supersedes", old.memory_key)]
    world.add(old.model_copy(update={"superseded_by": "m-9"}))
    out = await page()
    assert (out.suggestions, out.total) == ([], 0)


async def test_key_filter_on_an_unreadable_key_counts_nothing(world: World) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0)]
    for count_only in (False, True):
        world.reads.clear()
        out = await page(memory_keys=["auth/tokens"], count_only=count_only)
        assert (out.suggestions, out.total, out.next_cursor) == ([], 0, "")
        # No count and no page is read for a key the caller cannot read.
        assert [name for name, _ in world.reads] == ["keys_readable"]
    world.readable = {"auth/tokens"}
    out = await page(memory_keys=["auth/tokens", "nothing/here"])
    assert [s.id for s in out.suggestions] == [world.rows[0]["id"]]
    (filters,) = [kw for name, kw in world.reads if name == "page"]
    assert filters["keys"] == ["auth/tokens"]


async def test_same_key_in_two_identities_reads_the_bound_row(world: World) -> None:
    a = head("m-1", "auth/login")
    bound = head("m-2", "auth/tokens", user_id="ana")
    other = head("m-3", "auth/tokens", user_id="bo", content_sha256="sha-other")
    world.add(a, bound, other)
    world.rows = [stored(a, bound, 0)]
    out = await page()
    assert [s.target_excerpt for s in out.suggestions] == ["the text of auth/tokens"]
    assert out.total == 1
    # The ends are read by id, never by key.
    assert ("heads", ["m-1", "m-2"]) in world.reads


async def test_refuted_and_set_aside_targets_are_served(world: World) -> None:
    a = head("m-1", "auth/login")
    refuted = head("m-2", "hyp:cache", memory_type="hypothesis", tags=[f"{STATUS}refuted", "topic"])
    aside = head("m-3", "req:sso", memory_type="requirement", tags=[f"{SET_ASIDE}priority"])
    world.add(a, refuted, aside)
    world.rows = [stored(a, refuted, 0, relation="supports"), stored(a, aside, 1)]
    out = await page()
    assert [(s.target_kind, s.target_status, s.target_set_aside) for s in out.suggestions] == [
        ("hypothesis", "refuted", ""),
        ("requirement", "", "priority"),
    ]


async def test_held_row_seen_only_by_who_sees_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = head("m-1", "auth/login", status="proposed", actor=BO)
    b = head("m-2", "auth/tokens")
    world.add(held, b)
    world.rows = [stored(held, b, 0, held=1)]
    # Ana does not see every held row: neither her page nor her count reads it.
    out = await page()
    assert (out.suggestions, out.total) == ([], 0)
    (filters,) = [kw for name, kw in world.reads if name == "page"]
    assert filters["include_held"] is False
    # Whoever sees every held row sees it, and reads its held state from the row: once
    # kept, it is live though the stored column still says held.
    held_seen(monkeypatch, None)
    assert [s.held for s in (await page()).suggestions] == [True]
    world.add(head("m-1", "auth/login", actor=BO))
    assert [s.held for s in (await page()).suggestions] == [False]
    # Ana lists it once the column is cleared.
    held_seen(monkeypatch, ANA)
    assert (await page()).suggestions == []
    world.rows = [stored(held, b, 0)]
    assert [s.held for s in (await page()).suggestions] == [False]
    # The chain read takes held rows too: a held row's suggestion is shown to whoever sees
    # that row, and to nobody else.
    world.add(held)
    world.rows = [stored(held, b, 0, held=1)]
    assert await link_suggestions.pending_for_keys(ORG, NS, ["auth/login"]) == []
    held_seen(monkeypatch, BO)
    shown = await link_suggestions.pending_for_keys(ORG, NS, ["auth/login"])
    assert [s.held for s in shown] == [True]


async def test_the_chain_read_notes_each_end_it_serves_with_its_label_columns(
    world: World,
) -> None:
    """A suggestion the chain read answers is drawn from its ends' text, so each end goes
    to the run's record with the label columns it was read with. Fails when an end is not
    noted, or is noted without them, which records the namespace's whole removal summary in
    place of the end's own removals. A suggestion whose end the caller cannot read notes
    nothing of its other end."""
    a = head("m-1", "auth/login", reach_removed=["e1#4:everyone"], label_set_id=0)
    b = head("m-2", "auth/tokens", reach_removed=["k#0:default_label"], label_set_id=0)
    c = head("m-3", "auth/session", reach_removed=["e2#1:everyone"], label_set_id=0)
    unread = head("m-4", "auth/hidden")
    world.add(a, b, c)
    world.rows = [stored(a, b, 0), stored(c, unread, 1)]
    with request_work.collect_served() as served:
        shown = await link_suggestions.pending_for_keys(ORG, NS, ["auth/login", "auth/session"])
    assert [(s.memory_key, s.target_key) for s in shown] == [("auth/login", "auth/tokens")]
    assert served.removals == {"e1#4", "k#0"}
    assert served.namespaces == {NS}
    assert served.fallback_targets == set() and served.fallback_shadows == set()


async def test_a_chain_read_that_fails_notes_none_of_its_ends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kind suggestions a listed link's ends lack are read after the ends; when that
    read fails, the chain read answers no suggestion. Fails when an end was noted before
    the answer was built, so the record keeps the removals of rows nothing served."""
    run = head("m-1", "bench/run-3", reach_removed=["e1#4:everyone"], label_set_id=0)
    claim = head("m-2", "cache/claim", reach_removed=["k#0:default_label"], label_set_id=0)
    world.add(run, claim)
    world.rows = [stored(run, claim, 0, relation="supports")]
    read = world.pending_for_keys

    async def kinds_fail(*a: Any, kinds_only: bool = False, **kw: Any) -> list[dict[str, Any]]:
        if kinds_only:
            raise RuntimeError("kind suggestions not read")
        return await read(*a, **kw)

    monkeypatch.setattr(store, "pending_for_keys", kinds_fail)
    with request_work.collect_served() as served, pytest.raises(RuntimeError):
        await link_suggestions.pending_for_keys(ORG, NS, ["bench/run-3"])
    assert served.removals == set() and served.namespaces == set()


async def test_high_row_has_no_excerpt(world: World) -> None:
    secret = head("m-1", "ops/keys", sensitivity="high")
    b = head("m-2", "auth/tokens", value={"text": "a value that is JSON"})
    world.add(secret, b)
    world.rows = [stored(secret, b, 0)]
    (s,) = (await page()).suggestions
    assert (s.memory_excerpt, s.target_excerpt) == ("", '{"text": "a value that is JSON"}')
    # The reason and quote may copy a `high` end's words, at either end; the hash an
    # accept sends back is still the stored suggestion's.
    assert (s.reason, s.quote) == ("", "")
    assert s.content_sha256 == domain.content_sha256(world.rows[0])
    world.rows = [stored(b, secret, 0)]
    (s,) = (await page()).suggestions
    assert (s.target_excerpt, s.reason, s.quote) == ("", "", "")
    (s,) = await link_suggestions.pending_for_keys(ORG, NS, ["ops/keys"])
    assert (s.target_excerpt, s.reason, s.quote) == ("", "", "")
    plain = head("m-4", "auth/session")
    world.add(plain)
    world.rows = [stored(b, plain, 0)]
    (s,) = (await page()).suggestions
    assert (s.reason, s.quote) == ("one rests on the other", "rests on the other")
    long = head("m-3", "notes/long", value="word " * 100)
    world.add(long)
    world.rows = [stored(long)]
    (s,) = (await page()).suggestions
    assert len(s.memory_excerpt) == domain.EXCERPT_CHARS and s.memory_excerpt.endswith("…")


async def test_a_suggestion_names_the_strictest_class_of_its_prompt_and_its_ends(
    world: World,
) -> None:
    """A suggestion's reason may draw on any row of its prompt and its excerpts are its
    ends' text, so it names the class of copied text when the prompt it was stored with,
    or either end, was copied; a suggestion stored with no class, by a build that kept
    none, and an end whose class is unknown read as copied too."""
    own, other = head("m-1", "auth/login"), head("m-2", "auth/tokens", source_class="asserted")
    copied = head("m-3", "auth/session", source_class="external")
    world.add(own.model_copy(update={"source_class": "extracted"}), other, copied)
    world.rows = [
        stored(own, other, 0),
        stored(own, copied, 1),
        stored(own, other, 2, relation="derived_from", source_class="imported"),
        stored(own, other, 3, relation="supersedes", source_class=""),
        stored(own, n=4, suggested_kind="decision"),
    ]
    out = await page()
    assert [(s.relation, s.source_class) for s in out.suggestions] == [
        ("depends_on", ""),
        ("depends_on", "external"),
        ("derived_from", "imported"),
        ("supersedes", "imported"),
        ("", ""),
    ]
    # An end of unknown class reads `imported`, which wins over a stored `external`.
    world.add(other.model_copy(update={"source_class": ""}))
    world.rows = [stored(own, other, 0), stored(own, other, 1, source_class="external")]
    assert [s.source_class for s in (await page()).suggestions] == ["imported", "imported"]


async def test_said_by_you_only_for_an_owner(world: World) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [
        stored(a, b, 0, said_by="user", owners=[BO, ANA]),
        stored(a, None, 1, suggested_kind="decision", said_by="user", owners=[BO]),
        stored(b, a, 2, said_by="assistant", owners=[ANA]),
    ]
    out = await page()
    assert [(s.said_by_person, s.said_by_you) for s in out.suggestions] == [
        ("ana@example.test", True),
        ("bo@example.test", False),
        ("", False),
    ]


async def test_said_by_person_is_the_callers_owner_first(world: World) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0, said_by="mixed", owners=["process:ci@example.test", ANA])]
    (s,) = (await page()).suggestions
    assert (s.said_by, s.said_by_person, s.said_by_you) == ("mixed", "ana@example.test", True)
    world.rows = [stored(a, b, 0, said_by="mixed", owners=["process:ci@example.test", BO])]
    (s,) = (await page()).suggestions
    assert (s.said_by_person, s.said_by_you) == ("ci@example.test", False)


async def test_direction_in_and_out(world: World) -> None:
    new, old = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(new, old)
    world.rows = [
        stored(new, old, 0),
        stored(new, old, 1, ends=("auth/tokens", "auth/login")),
        stored(new, None, 2, suggested_kind="requirement"),
    ]
    out = await page()
    assert [(s.direction, s.target_key) for s in out.suggestions] == [
        ("out", "auth/tokens"),
        ("in", "auth/tokens"),
        (None, ""),
    ]


async def test_needs_kind_names_the_pending_kind_ids(world: World) -> None:
    run = head("m-1", "bench/run-3")
    claim = head("m-2", "cache/claim")
    hypothesis = head("m-3", "hyp:warm", memory_type="hypothesis")
    world.add(run, claim, hypothesis)
    tests = stored(run, claim, 0, relation="tests")
    supports = stored(run, hypothesis, 1, relation="supports")
    as_experiment = stored(run, None, 2, suggested_kind="experiment", suggested_status="done")
    as_hypothesis = stored(claim, None, 3, suggested_kind="hypothesis", suggested_status="open")
    # A kind suggestion bound to another revision of the row is no use to the link.
    stale = stored(
        claim, None, 4, suggested_kind="hypothesis", memory_sha256="sha-before", id="0" * 16
    )
    world.rows = [tests, supports, as_experiment, as_hypothesis, stale]
    out = await page(limit=2)
    assert [s.needs_kind for s in out.suggestions] == [
        [as_experiment["id"], as_hypothesis["id"]],
        [],
    ]
    # One read of the kind suggestions, for the ends that lack a kind.
    assert ("kinds", ["bench/run-3", "cache/claim"]) in world.reads


async def test_needs_kind_reads_the_to_end_a_link_is_listed_under(world: World) -> None:
    # A new claim is the row a supports link from a stored run is listed under.
    claim, run = head("m-1", "cache/claim"), head("m-2", "bench/run-3")
    world.add(claim, run)
    supports = stored(claim, run, 0, relation="supports", ends=("bench/run-3", "cache/claim"))
    as_hypothesis = stored(claim, None, 1, suggested_kind="hypothesis", suggested_status="open")
    world.rows = [supports, as_hypothesis]
    s = (await page(limit=1)).suggestions[0]
    assert (s.direction, s.needs_kind) == ("in", [as_hypothesis["id"]])


async def test_needs_kind_survives_many_newer_links_on_the_key(world: World) -> None:
    """A busy hypothesis gathers links faster than its kind suggestion is refreshed; the
    kind read takes kind suggestions alone, so the newer links never push it out."""
    claim = head("m-1", "cache/claim")
    runs = [head(f"r-{n}", f"bench/run-{n}") for n in range(PER_KEY + 5)]
    world.add(claim, *runs)
    links = [stored(run, claim, n, relation="supports") for n, run in enumerate(runs)]
    as_hypothesis = stored(claim, None, len(runs), suggested_kind="hypothesis")
    world.rows = [*links, as_hypothesis]
    (s,) = (await page(limit=1)).suggestions
    assert s.needs_kind == [as_hypothesis["id"]]


async def test_chain_read_needs_kind_reads_kinds_beyond_its_keys(world: World) -> None:
    """The chain read's key read holds only suggestions naming the keys it asked for, the
    newest first: a kind suggestion on the other end, or one past newer links on the key,
    is read apart."""
    run, claim = head("m-1", "bench/run-3"), head("m-2", "cache/claim")
    world.add(run, claim)
    as_hypothesis = stored(claim, None, PER_KEY + 1, suggested_kind="hypothesis")
    world.rows = [stored(run, claim, 0, relation="supports"), as_hypothesis]
    (s,) = await link_suggestions.pending_for_keys(ORG, NS, ["bench/run-3"])
    assert s.needs_kind == [as_hypothesis["id"]]
    assert ("kinds", ["cache/claim"]) in world.reads
    runs = [head(f"r-{n}", f"bench/run-{n}") for n in range(PER_KEY)]
    world.add(*runs)
    world.rows = [
        *(stored(r, claim, n, relation="supports") for n, r in enumerate(runs)),
        as_hypothesis,
    ]
    shown = await link_suggestions.pending_for_keys(ORG, NS, ["cache/claim"])
    assert len(shown) == PER_KEY
    assert all(s.needs_kind == [as_hypothesis["id"]] for s in shown)


async def test_a_page_reads_on_past_the_suggestions_it_may_not_show(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(domain, "LIST_READ", 3)
    a = head("m-1", "auth/login")
    gone = [head(f"g-{n}", f"gone/{n}") for n in range(3)]
    live = [head(f"l-{n}", f"live/{n}") for n in range(2)]
    world.add(a, *live)
    world.rows = [stored(a, t, n) for n, t in enumerate([*gone, *live])]
    first = await page(limit=2)
    assert [s.target_key for s in first.suggestions] == ["live/0", "live/1"]
    assert (first.total, first.next_cursor) == (2, "")
    # Each read takes `LIST_READ` suggestions, and reads without their text the ends no
    # read before it read, once each; only the suggestions served are read whole, with
    # their ends.
    assert [kw["scan"] for name, kw in world.reads if name == "page"] == [3, 3]
    assert [ids for name, ids in world.reads if name == "ends"] == [
        ["g-0", "g-1", "g-2", "m-1"],
        ["l-0", "l-1"],
    ]
    assert [name for name, _ in world.reads if name in ("rows", "heads")] == ["rows", "heads"]
    assert ("heads", ["l-0", "l-1", "m-1"]) in world.reads
    # A full page reads on after its last suggestion.
    world.rows = [stored(a, t, n) for n, t in enumerate(live)]
    one = await page(limit=1)
    assert [s.target_key for s in one.suggestions] == ["live/0"]
    two = await page(limit=1, cursor=one.next_cursor)
    assert ([s.target_key for s in two.suggestions], two.next_cursor) == (["live/1"], "")


async def test_cursor_names_no_suggestion_and_reads_back_only_in_its_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(domain, "LIST_READ", 2)
    a = head("m-1", "auth/login")
    live = [head(f"l-{n}", f"live/{n}") for n in range(3)]
    world.add(a, *live)
    world.rows = [stored(a, t, n) for n, t in enumerate(live)]
    first = await page(limit=1)
    assert [s.target_key for s in first.suggestions] == ["live/0"]
    # The cursor holds neither the keys of the suggestion it reads on after nor its
    # fingerprint, which hashes them.
    opened = base64.urlsafe_b64decode(first.next_cursor).decode()
    assert "live/" not in opened
    assert not any(r["fingerprint"].decode() in opened for r in world.rows)
    rest = await page(cursor=first.next_cursor)
    assert [s.target_key for s in rest.suggestions] == ["live/1", "live/2"]
    narrowed(monkeypatch, "ana")
    with pytest.raises(ValidationError) as refused:
        await page(cursor=first.next_cursor)
    assert refused.value.extra == {"reason": "bad_cursor"}


@pytest.mark.parametrize("cursor", ["%%%", "bm90IGEgY3Vyc29y", "MjAyNi0xMS0yMFQwOTowMDowMHxhYmM="])
async def test_bad_cursor_is_422(world: World, cursor: str) -> None:
    with pytest.raises(ValidationError) as refused:
        await page(cursor=cursor)
    assert refused.value.status_code == 422
    assert refused.value.extra == {"reason": "bad_cursor"}


async def test_count_only_excludes_held_for_a_member(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0)]
    out = await page(count_only=True, mine=True, since=datetime(2026, 11, 1, tzinfo=UTC))
    assert (out.total, out.suggestions) == (1, [])
    # The count reads the suggestions and their ends without their text, and neither a
    # suggestion whole nor a kind suggestion a page names.
    assert [name for name, _ in world.reads] == ["page", "ends"]
    filters = world.reads[0][1]
    assert (filters["include_held"], filters["owner"], filters["since"]) == (
        False,
        ANA,
        datetime(2026, 11, 1),
    )
    # The count is held to the operation's base budget: a shape prices more work, never less.
    assert budget_shape_var.get() == ""
    # Whoever sees every held row counts the held rows' suggestions too.
    held_seen(monkeypatch, None)
    world.reads.clear()
    await page(count_only=True)
    assert world.reads[0][1]["include_held"] is True


@pytest.mark.parametrize("ask", [{}, {"count_only": True}])
async def test_a_fresh_read_is_sequential(
    world: World, monkeypatch: pytest.MonkeyPatch, ask: dict[str, Any]
) -> None:
    """Fails when `fresh` leaves the page or the count read plain, or a plain call reads
    sequentially: the dashboard's read after its own decision could come from a replica
    that has not seen it, and every other read would pay the Keeper round-trip."""
    seen: list[bool] = []

    def watched(name: str) -> None:
        read = getattr(store, name)

        async def run(*args: Any, **kw: Any) -> Any:
            seen.append(sequential_reads_var.get())
            return await read(*args, **kw)

        monkeypatch.setattr(store, name, run)

    watched("pending_page")
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0)]
    for fresh in (False, True):
        seen.clear()
        await page(**ask, fresh=fresh)
        assert seen and set(seen) == {fresh}


async def test_mine_without_sign_in_reads_all(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0, owners=[BO])]
    out = await page(mine=True)
    assert [s.said_by_you for s in out.suggestions] == [False]
    (filters,) = [kw for name, kw in world.reads if name == "page"]
    assert filters["owner"] is None


async def test_pending_for_keys_drops_what_the_caller_may_not_see(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = head("m-1", "auth/login", user_id="ana")
    theirs = head("m-2", "auth/tokens", user_id="bo")
    ours = head("m-3", "auth/session", user_id="ana")
    world.add(a, theirs, ours)
    world.rows = [stored(a, theirs, 0), stored(a, ours, 1)]
    narrowed(monkeypatch, "ana")
    shown = await link_suggestions.pending_for_keys(ORG, NS, ["auth/login"])
    assert [s.target_key for s in shown] == ["auth/session"]


@pytest.mark.parametrize("ask", [{}, {"count_only": True}, {"memory_keys": ["nowhere"]}])
async def test_every_answer_says_why_suggestions_are_paused(
    world: World, monkeypatch: pytest.MonkeyPatch, ask: dict[str, Any]
) -> None:
    """Fails when an answer, the count alone or a key nobody reads included, leaves out why
    the pass makes no suggestions."""

    async def paused(org: str, namespace: str) -> str | None:
        return "cost_cap"

    monkeypatch.setattr(link_suggestions, "paused_reason", paused)
    assert (await page(**ask)).paused_reason == "cost_cap"


def _unshown(world: World, n: int, why: str) -> MemoryRow:
    """An end a caller narrowed to Ana may not be shown, for `why`: another user's row, a row
    the caller's label scope leaves out (its head by id reads as absent, as a row stored in
    the derived shadow does), or a row another writer's capture holds for review."""
    if why == "label_hidden":
        return head(f"u-{n}", f"labelled/{n}", user_id="ana")
    end = (
        head(f"u-{n}", f"theirs/{n}", user_id="bo")
        if why == "other_user"
        else head(f"u-{n}", f"held/{n}", user_id="ana", status="proposed", actor=BO)
    )
    world.add(end)
    return end


@pytest.mark.parametrize("why", ["other_user", "label_hidden", "held_by_another"])
async def test_the_list_answers_as_when_the_suggestions_it_may_not_show_are_absent(
    world: World, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Fails when the count, a page's bounds or its cursor depends on a suggestion the
    caller may not be shown: `total` counting it, a count of them in the answer, or a
    cursor after the last suggestion served while only such suggestions follow, which
    tells that they exist. Paged one at a time across reads of two, the answers of the
    namespace with and without them are the same."""
    monkeypatch.setattr(domain, "LIST_READ", 2)
    narrowed(monkeypatch, "ana")
    mine = head("m-0", "auth/login", user_id="ana")
    shown = [head(f"s-{n}", f"shown/{n}", user_id="ana") for n in range(3)]
    world.add(mine, *shown)
    unshown = [_unshown(world, n, why) for n in range(5)]
    # Newest first, with unshown suggestions first, between and last.
    order = [unshown[0], shown[0], unshown[1], unshown[2], shown[1], unshown[3], shown[2]]
    order.append(unshown[4])
    rows = [stored(mine, end, n) for n, end in enumerate(order)]

    async def pages(listed: list[dict[str, Any]]) -> list[Any]:
        world.rows = listed
        answers, cursor = [], ""
        for _ in range(len(listed) + 1):
            out = await page(limit=1, cursor=cursor)
            rest = out.model_dump(exclude={"suggestions", "next_cursor"})
            answers.append(([s.target_key for s in out.suggestions], bool(out.next_cursor), rest))
            cursor = out.next_cursor
            if not cursor:
                return answers
        raise AssertionError("the list never ended")

    alone = await pages([r for r, end in zip(rows, order, strict=True) if end in shown])
    assert [keys for keys, _, _ in alone] == [["shown/0"], ["shown/1"], ["shown/2"]]
    assert [more for _, more, _ in alone] == [True, True, False]
    assert all(rest["total"] == 3 for _, _, rest in alone)
    assert await pages(rows) == alone
    for count_only in (False, True):
        out = await page(count_only=count_only)
        assert out.total == 3 and "hidden" not in out.model_dump()


async def test_a_list_read_past_its_scan_bound_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a list that reads its scan bound short of the list's end answers, as its
    count and whether more follow would stand on part of the list, or when the refusal is
    one a resend could change: a 503, which the SDK resends, running the longest walk the
    op makes again."""
    monkeypatch.setattr(domain, "LIST_READ", 2)
    monkeypatch.setattr(domain, "SCAN_MAX", 4)
    a = head("m-1", "auth/login")
    world.add(a)
    world.rows = [stored(a, head(f"g-{n}", f"gone/{n}"), n) for n in range(5)]
    for ask in ({}, {"count_only": True}):
        with pytest.raises(ScopeTooLargeError) as refused:
            await page(**ask)
        detail = classified(refused.value.to_detail(), refused.value.status_code)
        assert (refused.value.status_code, detail["code"]) == (422, "SCOPE_TOO_LARGE")
        assert (detail["field"], detail["ceiling"], detail["retryable"]) == ("since", 4, False)
        assert "Narrow it with since, workstream, memory_keys or mine." in detail["message"]
        # The SDK raises it as a refusal no resend changes.
        assert not from_response({"detail": detail}, 422).retryable
    # A list that ends inside the bound answers.
    world.rows = world.rows[:3]
    assert (await page()).total == 0


async def test_the_scan_bound_counts_only_the_suggestions_in_the_callers_read_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when whether a caller narrowed to a user is answered depends on the
    suggestions on other users' rows: the store's read keeps only those whose ends are
    the caller's user's rows, so the bound counts no other."""
    monkeypatch.setattr(domain, "LIST_READ", 2)
    monkeypatch.setattr(domain, "SCAN_MAX", 4)
    mine = head("m-0", "auth/login", user_id="ana")
    ours = head("m-1", "auth/session", user_id="ana")
    world.add(mine, ours)
    theirs = [head(f"b-{n}", f"theirs/{n}", user_id="bo") for n in range(5)]
    world.add(*theirs)
    world.rows = [
        *(stored(head(f"c-{n}", f"bo/{n}", user_id="bo"), t, n) for n, t in enumerate(theirs)),
        stored(mine, ours, 9),
    ]
    narrowed(monkeypatch, "ana")
    out = await page()
    assert ([s.target_key for s in out.suggestions], out.total) == (["auth/session"], 1)
    (filters,) = [kw for name, kw in world.reads if name == "page"]
    assert filters["reader"] == "ana"
    # The whole namespace's reader reads them all, and past the bound is refused.
    narrowed_off = ReadFilters(scope="namespace", user_id=None, session_id=None)
    monkeypatch.setattr(link_suggestions, "request_scope", lambda: narrowed_off)
    with pytest.raises(ScopeTooLargeError):
        await page()
