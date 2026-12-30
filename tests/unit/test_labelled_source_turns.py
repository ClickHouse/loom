"""A turn a capture stores apart, in the namespace's derived shadow, opens only through a
hit on a memory stored under that name that the caller's labels admit: in the deep pass of
`memory.ask` (`deep_evidence.fetch_raw_evidence`) and in search's source passages
(`payload._source_passages`). Every statement runs on clickhouse-local."""

from __future__ import annotations

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope, RequestedRow
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.deep_evidence import fetch_raw_evidence
from server.memory.app.search import payload
from server.memory.app.search.named_memories import memory_name
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, RecordedCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS = "ns"
SHADOW = "ns~derived"
ALICE = "human:alice@x.io"
# The label set of alice's labelled row, which the caller reads, and the one of another
# capture, which it does not.
READ, UNREAD = 7, 8

HOME = "00000000-0000-0000-0000-0000000000a1"
HOME_LABELLED = "00000000-0000-0000-0000-0000000000a2"
PLAIN = "00000000-0000-0000-0000-0000000000b1"
SECRET = "00000000-0000-0000-0000-0000000000c1"
RELABELLED = "00000000-0000-0000-0000-0000000000d1"
TURN_HOME = "00000000-0000-0000-0000-0000000000e1"
TURN_LABELLED = "00000000-0000-0000-0000-0000000000e2"
TURN_APART = "00000000-0000-0000-0000-0000000000e3"
TURN_KEPT = "00000000-0000-0000-0000-0000000000e4"
TURN_RESTATED = "00000000-0000-0000-0000-0000000000e5"


def _memory(
    namespace: str,
    user: str,
    key: str,
    memory_id: str,
    label: int = 0,
    *,
    version: int = 1,
    tombstoned: bool = False,
) -> str:
    """One version of a memory row, written by `user`'s person."""
    tomb = "'2024-10-02 08:00:00'" if tombstoned else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, source_class, content_sha256, actor,"
        " label_set_id, tombstoned_at) VALUES"
        f" ('o', '{namespace}', 'a', '{user}', '-', '{key}', 'semantic', 'v', {version},"
        f" '{memory_id}', 'extracted', '{'b' * 64}', 'human:{user}@x.io', {label}, {tomb})"
    )


def _link(namespace: str, key: str, memory_id: str, evidence_id: str) -> str:
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end) VALUES"
        f" ('o', '{namespace}', '{key}', '{memory_id}', '{evidence_id}', 'extracted_from',"
        " 0, 10)"
    )


def _turn(namespace: str, evidence_id: str, content: str) -> str:
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, role, content,"
        " content_sha256, observed_at, source_class) VALUES"
        f" ('{evidence_id}', 'o', '{namespace}', 'a', 'user', '{content}', '',"
        " '2024-10-01 08:00:00', 'extracted')"
    )


def _world() -> RecordedCH:
    """Alice's row of `home` in the namespace and her labelled row of it in the shadow,
    each linked to its own turn, and Bob's row of `plain` in the namespace. Another capture
    stored carol's labelled row and its turn in the shadow under a label set the caller
    does not read, and Bob's fact of that capture links the turn from the namespace. Each
    statement run on it is kept."""
    return RecordedCH(
        ddl("memory"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        _memory(NS, "alice", "home", HOME),
        _memory(SHADOW, "alice", "home", HOME_LABELLED, READ),
        _memory(NS, "bob", "plain", PLAIN),
        _memory(SHADOW, "carol", "secret", SECRET, UNREAD),
        _link(NS, "home", HOME, TURN_HOME),
        _link(SHADOW, "home", HOME_LABELLED, TURN_LABELLED),
        _link(NS, "plain", PLAIN, TURN_APART),
        _link(SHADOW, "secret", SECRET, TURN_APART),
        _turn(NS, TURN_HOME, "the namespace turn"),
        _turn(SHADOW, TURN_LABELLED, "the labelled turn"),
        _turn(SHADOW, TURN_APART, "the turn stored apart"),
    )


# An open publication request of alice's labelled row naming the caller, which a read of
# the live heads lets in (`label_scope.REQUESTED_TABLES`).
REQUEST = RequestedRow(HOME_LABELLED, READ, "b" * 64, NS)

# The caller's labels: a set of the shadow read on any row, the same beside the request,
# read on the rows the caller wrote alone, read on the rows another writer wrote alone, and
# no set of it.
SCOPES = {
    "reading": lambda t: LabelScope(targets=t, shadows={SHADOW: (READ,)}),
    "requested": lambda t: LabelScope(
        targets=t, shadows={SHADOW: (READ,)}, requested={SHADOW: (REQUEST,)}
    ),
    "own": lambda t: LabelScope(targets=t, own_only={SHADOW: frozenset({READ})}, own_actor=ALICE),
    "others": lambda t: LabelScope(
        targets=t, own_only={SHADOW: frozenset({READ})}, own_actor="human:dave@x.io"
    ),
    "none": lambda t: LabelScope(targets=t),
}


def _labels(monkeypatch: pytest.MonkeyPatch, form: str) -> None:
    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return SCOPES[form](targets)

    monkeypatch.setattr(label_scope, "_loader", loader)


def _hit(key: str, user: str, stored: str = NS) -> _MemorySearchHit:
    """A hit on `user`'s row of `key` stored under `stored`, which the reply names by the
    namespace searched."""
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )
    hit._row_identity = ("a", user, "-")
    if stored != NS:
        hit._row_namespace = stored
    return hit


async def _deep(ch: LocalCH, *hits: _MemorySearchHit) -> list[tuple[tuple[str, ...], str]]:
    """The turns the deep pass opens for `hits`. The pass opens none when a statement
    fails, so each case also holds that it noted no degradation."""
    with degradations.scoped():
        turns = await fetch_raw_evidence(
            search_input=MemorySearchInput(org="o", namespace=NS, query="q"),
            hits=hits,
            max_chars_per_memory=1000,
            max_chars_total=5000,
            held_out=True,
            ch=ch,
        )
        assert degradations.current() == []
    return sorted((t.memory_keys, t.content) for t in turns)


async def _passages(
    monkeypatch: pytest.MonkeyPatch, ch: LocalCH, *hits: _MemorySearchHit
) -> dict[str, str]:
    """The passage each hit is served, by its key and the name it is stored under."""
    monkeypatch.setattr(payload, "get_client", lambda: ch)
    asked = MemorySearchInput(org="o", namespace=NS, query="q", bodies="source")
    found = await payload._source_passages(list(hits), asked)
    named = {memory_name(h, NS): f"{memory_name(h, NS)[0]}/{h.memory_key}" for h in hits}
    return {named[name]: p.text for name, p in found.items() if name in named}


@pytest.mark.parametrize("form", ["reading", "requested", "own"])
async def test_a_labelled_hit_opens_its_own_turn(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """A labelled row the caller reads, whether its labels read the set on any row or on
    the rows the caller wrote alone, as the search legs serve it, opens the turn its
    capture stored beside it in the shadow, in the deep pass and as its source passage.
    Fails under `own` when the label condition is rendered for no table, which tells no
    row the caller wrote from another's, so the shadow is not read. Fails under
    `requested` when the reads render the version an open publication request lets in,
    which no search serves: the read groups a memory's versions before it tests the
    condition, so it cannot name that version, and the statement fails."""
    _labels(monkeypatch, form)
    labelled = _hit("home", "alice", SHADOW)
    assert await _deep(_world(), labelled) == [(("home",), "the labelled turn")]
    assert await _passages(monkeypatch, _world(), labelled) == {
        f"{SHADOW}/home": "the labelled turn"
    }


@pytest.mark.parametrize("form", ["others", "none"])
async def test_a_labelled_hit_the_caller_does_not_read_opens_nothing(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """No search serves such a hit: a set read on another writer's rows alone, or no set
    of the shadow. Neither path opens its turn, nor the turn of the namespace's row of the
    same key. The deep pass reads no name the caller's labels read no row of: under `none`
    it runs no statement, and under `others` only the links read, which the condition
    leaves empty. Fails when the pass reads a name its label condition leaves out."""
    _labels(monkeypatch, form)
    labelled = _hit("home", "alice", SHADOW)
    ch = _world()
    assert await _deep(ch, labelled) == []
    assert len(ch.answers) == (0 if form == "none" else 1)
    assert await _passages(monkeypatch, _world(), labelled) == {}


async def test_a_namespace_fact_opens_no_turn_stored_apart_beside_a_labelled_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bob's fact links a turn another capture stored in the shadow under a label set the
    caller does not read. Beside a labelled hit the caller reads, neither path opens that
    turn for Bob's fact: each hit's links are joined to the turns stored under its own
    name. Fails for the source passages when their turns are read under every name of the
    page and matched to the links by id alone."""
    _labels(monkeypatch, "reading")
    hits = _hit("plain", "bob"), _hit("home", "alice", SHADOW)
    assert await _deep(_world(), *hits) == [(("home",), "the labelled turn")]
    assert await _passages(monkeypatch, _world(), *hits) == {f"{SHADOW}/home": "the labelled turn"}


async def test_a_namespace_hit_opens_no_turn_of_the_labelled_row_of_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alice's namespace row and her labelled row share an identity and a key, and the
    caller reads both: a hit on the namespace row opens that row's turn alone."""
    _labels(monkeypatch, "reading")
    home = _hit("home", "alice")
    assert await _deep(_world(), home) == [(("home",), "the namespace turn")]
    assert await _passages(monkeypatch, _world(), home) == {f"{NS}/home": "the namespace turn"}


async def test_a_turn_two_hits_link_opens_only_under_the_name_it_is_stored_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bob's fact of the namespace and alice's labelled row, both on the page, link the
    same turn, which their capture stored in the shadow. It opens under alice's labelled
    row alone: a turn is matched to a link by the name it is stored in as well as by its
    id. Fails when the turns read for the page are matched to the links by id alone."""
    _labels(monkeypatch, "reading")
    ch = LocalCH(
        ddl("memory"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        _memory(SHADOW, "alice", "home", HOME_LABELLED, READ),
        _memory(NS, "bob", "plain", PLAIN),
        _link(SHADOW, "home", HOME_LABELLED, TURN_APART),
        _link(NS, "plain", PLAIN, TURN_APART),
        _turn(SHADOW, TURN_APART, "the turn stored apart"),
    )
    hits = _hit("plain", "bob"), _hit("home", "alice", SHADOW)
    assert await _deep(ch, *hits) == [(("home",), "the turn stored apart")]
    assert await _passages(monkeypatch, ch, *hits) == {f"{SHADOW}/home": "the turn stored apart"}


def _relabelled() -> LocalCH:
    """Alice's fact of `home`, captured unlabelled with its link and its turn in the
    namespace, then revised under a label: its next version is stored in the shadow under
    the same memory id, and its namespace version is tombstoned. Nothing moves the link or
    the turn. Bob's row of `home` in the namespace, linked to a turn of its own, stands
    beside it."""
    return LocalCH(
        ddl("memory"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        _memory(NS, "alice", "home", RELABELLED),
        _memory(NS, "alice", "home", RELABELLED, version=2, tombstoned=True),
        _memory(SHADOW, "alice", "home", RELABELLED, READ, version=3),
        _memory(NS, "bob", "home", HOME),
        _link(NS, "home", RELABELLED, TURN_KEPT),
        _link(NS, "home", HOME, TURN_HOME),
        _turn(NS, TURN_KEPT, "the turn kept in the namespace"),
        _turn(NS, TURN_HOME, "the namespace turn"),
    )


@pytest.mark.parametrize("form", ["reading", "requested", "own", "others", "none"])
async def test_a_memory_revised_under_a_label_opens_the_turns_it_kept_in_the_namespace(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """A memory id is one logical row across a target and its shadow, so the head a
    labelled revision stored in the shadow opens the turns its earlier version linked in
    the namespace, for a reader of the head's set, in the deep pass and as its source
    passage, and for no other reader. Bob's row of the same key opens nothing for it: the
    namespace's links are followed by the memory id the head holds. Fails when a shadow
    hit's links are read under the shadow alone."""
    _labels(monkeypatch, form)
    labelled = _hit("home", "alice", SHADOW)
    reads = form in ("reading", "requested", "own")
    kept = "the turn kept in the namespace"
    assert await _deep(_relabelled(), labelled) == ([(("home",), kept)] if reads else [])
    passages = await _passages(monkeypatch, _relabelled(), labelled)
    assert passages == ({f"{SHADOW}/home": kept} if reads else {})


def _restated() -> LocalCH:
    """Alice's labelled fact of `home`, restated by a capture no per-item read attributes:
    the capture stores the fact and its link in the shadow, beside the key's live labelled
    version, and its turn in the namespace. Bob's fact of `plain` in the namespace links a
    turn another capture stored in the shadow."""
    return LocalCH(
        ddl("memory"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        _memory(SHADOW, "alice", "home", HOME_LABELLED, READ),
        _memory(NS, "bob", "plain", PLAIN),
        _link(SHADOW, "home", HOME_LABELLED, TURN_RESTATED),
        _link(NS, "plain", PLAIN, TURN_APART),
        _turn(NS, TURN_RESTATED, "the restating turn"),
        _turn(SHADOW, TURN_APART, "the turn stored apart"),
    )


@pytest.mark.parametrize("form", ["reading", "requested", "own", "others", "none"])
async def test_a_link_stored_in_the_shadow_opens_its_turn_in_the_namespace(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """A link stored in the shadow joins its turn in the shadow or, failing that, in the
    namespace, so the labelled hit opens the restating turn for a reader of its set, in
    the deep pass and as its source passage, and for no other reader. A link of the
    namespace joins only a turn of the namespace: Bob's fact opens nothing. Fails when a
    shadow link joins only a turn stored in the shadow."""
    _labels(monkeypatch, form)
    hits = _hit("plain", "bob"), _hit("home", "alice", SHADOW)
    reads = form in ("reading", "requested", "own")
    said = "the restating turn"
    assert await _deep(_restated(), *hits) == ([(("home",), said)] if reads else [])
    passages = await _passages(monkeypatch, _restated(), *hits)
    assert passages == ({f"{SHADOW}/home": said} if reads else {})
