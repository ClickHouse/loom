"""The conflict resolver: its fold, its prompt and parse, the cluster read, what one
row's judgement does, and the pass around it. ClickHouse and the LLM are faked;
tests/integration/test_conflict_resolver_ch.py runs it against ClickHouse."""

from __future__ import annotations

import asyncio
import calendar
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.core.errors import PreconditionFailedError
from server.core.hashing import sha256_value
from server.memory.app import conflict_resolver as resolver
from server.memory.app import intent_marks
from server.memory.domain import conflict_resolution as cr
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import conflict_resolver as queue
from server.settings import Settings, settings
from tests.unit import clickhouse_local

# What decided a retirement, as `_act_on_verdicts` passes it.
_WHY = {
    "judge_verdict": "update",
    "judge_confidence": "0.99",
    "judge_model": "m",
    "judge_prompt_version": "v3",
}


@pytest.fixture(autouse=True)
def _key_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    # A pair is settled under the peer's key write lock (a Keeper lease, faked here). No
    # test here waits on a held key, and a short wait passes its deadline on a loaded
    # runner: the pair then reads busy and the row is left owed instead of acted on.
    from tests.unit.claims_fake import fake_key_locks

    fake_key_locks(monkeypatch, wait_s=10.0)


# --- the fold ------------------------------------------------------------------------


def _v(verdict: str, confidence: float, *, entity: bool = True, attribute: bool = True) -> Any:
    return cr.PeerVerdict("p", verdict, confidence, entity, attribute)


def _action(v: Any, policy: str = "newest_wins") -> str:
    return cr.action_for(v, policy=policy, retire_at=0.98, clear_at=0.90, flag_at=0.95)


@pytest.mark.parametrize("policy", ["newest_wins", "auto_reinforce"])
def test_an_update_retires_only_at_the_retire_confidence(policy: str) -> None:
    assert _action(_v("update", 0.99), policy) == cr.RETIRE
    assert _action(_v("update", 0.98), policy) == cr.RETIRE
    # Between the flag and the retire threshold an update goes to review, never to a
    # retirement; below the flag threshold it changes nothing.
    assert _action(_v("update", 0.97), policy) == cr.FLAG
    assert _action(_v("update", 0.95), policy) == cr.FLAG
    assert _action(_v("update", 0.92), policy) == cr.NOTHING


def test_an_update_under_manual_review_is_a_flag_at_any_confidence() -> None:
    assert _action(_v("update", 0.99), "manual_review") == cr.FLAG


def test_a_contradiction_flags_and_compatible_verdicts_clear() -> None:
    assert _action(_v("contradiction", 0.99)) == cr.FLAG
    for verdict in ("elaboration", "restatement", "related", "unrelated"):
        assert _action(_v(verdict, 0.93)) == cr.CLEAR, verdict


def test_below_the_clear_confidence_nothing_changes() -> None:
    for verdict in cr.VERDICTS:
        assert _action(_v(verdict, 0.89)) == cr.NOTHING, verdict


def test_an_update_about_another_entity_or_attribute_changes_nothing() -> None:
    # A change of value, yet not the same thing: the answer contradicts itself, and a
    # flag between the pair stays.
    assert _action(_v("update", 0.99, entity=False)) == cr.NOTHING
    assert _action(_v("contradiction", 0.99, attribute=False)) == cr.NOTHING
    assert _action(_v("update", 0.5, entity=False)) == cr.NOTHING


# --- the prompt and the parse ----------------------------------------------------------

_PEERS = [
    cr.Note("11111111-aaaa-4aaa-8aaa-111111111111", "office_city", "Office is in Paris", 0.83),
    cr.Note("22222222-bbbb-4bbb-8bbb-222222222222", "team_lead", "Lead is Ana", 0.71),
]


def test_an_update_from_another_session_of_an_agent_changes_nothing() -> None:
    # The anonymous user is one subject per agent, whose sessions are separate tasks: a
    # confident update across them is neither retired nor flagged.
    v = _v("update", 0.99)
    kw = {"policy": "auto_reinforce", "retire_at": 0.95, "clear_at": 0.90, "flag_at": 0.95}
    assert cr.action_for(v, **kw, cross_session=True) == cr.NOTHING
    assert cr.action_for(_v("contradiction", 0.99), **kw, cross_session=True) == cr.NOTHING
    assert cr.action_for(v, **kw) == cr.RETIRE
    assert cr.action_for(_v("related", 0.99), **kw, cross_session=True) == cr.CLEAR


def test_cross_session_is_another_session_of_a_subject_with_no_user() -> None:
    row = NS(user_id="-", agent="a", session_id="s1")
    assert resolver._cross_session(row, {"agent": "a", "session_id": "s2"})
    assert not resolver._cross_session(row, {"agent": "a", "session_id": "s1"})
    other = NS(user_id="u", agent="a", session_id="s1")
    assert not resolver._cross_session(other, {"agent": "a", "session_id": "s2"})
    # A user_id sent empty is stored as sent and is the anonymous user too.
    empty = NS(user_id="", agent="a", session_id="s1")
    assert resolver._cross_session(empty, {"agent": "a", "session_id": "s2"})
    # Whitespace is a user, as `_subject_params` reads it.
    blank = NS(user_id=" ", agent="a", session_id="s1")
    assert not resolver._cross_session(blank, {"agent": "a", "session_id": "s2"})
    # No session is '-' or sent empty: either spelling is the other.
    none = NS(user_id="-", agent="a", session_id="")
    assert not resolver._cross_session(none, {"agent": "a", "session_id": "-"})


@pytest.mark.parametrize(
    ("user_id", "users", "anon"),
    [("-", ["-", ""], 1), ("", ["-", ""], 1), (" ", [" "], 0), ("u1", ["u1"], 0)],
)
def test_the_cluster_subject_of_the_anonymous_user_takes_both_spellings(
    user_id: str, users: list[str], anon: int
) -> None:
    """The anonymous user's rows, '-' or sent empty, are one subject per agent; a named
    user's are that user's, whatever the agent."""
    assert queue._subject_params(user_id) == {"users": users, "anon": anon}


def test_each_note_shows_when_it_holds_and_its_session() -> None:
    row = _mem("m1", agent="a", session_id="s1", valid_at=None, value_text='"Office in Rome"')
    peers = [
        {
            "memory_id": "m2",
            "memory_key": "office_city",
            "value": '"Office in Paris"',
            "similarity": 0.8,
            "agent": "a",
            "session_id": "s2",
            "valid_at": None,
        },
        {
            "memory_id": "m3",
            "memory_key": "team",
            "value": '"Lead is Ana"',
            "similarity": 0.7,
            "agent": "b",
            "session_id": "s1",
            "valid_at": datetime(2026, 1, 2),
        },
    ]
    ns = 1_000_000_000
    holds = {"m1": 1_767_225_600 * ns, "m2": 1_767_139_200 * ns, "m3": 1_767_312_000 * ns}
    new, notes = resolver.notes_for(row, peers, holds)
    text = cr.user_prompt(new, notes)
    # The time a retirement orders the pair by, not the row's first write.
    assert text.startswith("NEW note (key office_city, written 2026-01-01 00:00):")
    assert (
        "(key office_city, cosine 0.80, written 2025-12-31 00:00, other session, same agent)"
        in text
    )
    # A writer-given fact date is shown as a date.
    assert "(key team, cosine 0.70, written 2026-01-02, other agent)" in text
    assert "same session" in cr.session_relation("a", "s1", "a", "s1")


def test_the_prompt_names_each_peer_by_a_short_id_with_its_key_and_cosine() -> None:
    text = cr.user_prompt(cr.Note("n", "office_city_now", "Office moved to Rome"), _PEERS)
    assert text.startswith(
        "NEW note (key office_city_now):\nOffice moved to Rome\n\nEXISTING notes:"
    )
    assert "[p1] (key office_city, cosine 0.83)\nOffice is in Paris" in text
    assert "[p2] (key team_lead, cosine 0.71)\nLead is Ana" in text
    assert _PEERS[0].memory_id not in text
    long = cr.Note("n", "k", "x" * 2000)
    assert "x" * 701 not in cr.user_prompt(long, [])
    assert cr.max_output_tokens(8) == 120 + 90 * 8


def _answer(*entries: dict[str, Any]) -> str:
    return json.dumps({"peers": list(entries)})


def _entry(peer_id: str, verdict: str = "update", confidence: Any = 0.97) -> dict[str, Any]:
    return {
        "peer_id": peer_id,
        "reason": "r",
        "same_entity": True,
        "same_attribute": True,
        "verdict": verdict,
        "confidence": confidence,
    }


@pytest.mark.parametrize(
    "spelled",
    ["p1", "[p1]", "P1", "office_city", "key office_city", _PEERS[0].memory_id],
)
def test_a_peer_id_is_accepted_in_every_spelling_a_model_uses(spelled: str) -> None:
    got = cr.parse_verdicts(_answer(_entry(spelled)), _PEERS)
    assert list(got) == [_PEERS[0].memory_id] and got[_PEERS[0].memory_id].verdict == "update"


def test_a_peer_given_two_different_verdicts_has_none() -> None:
    text = _answer(_entry("p1", "update", 0.97), _entry("p1", "unrelated", 0.97))
    assert cr.parse_verdicts(text, _PEERS) == {}
    same = _answer(_entry("p1", "update", 0.97), _entry("p1", "update", 0.5))
    assert cr.parse_verdicts(same, _PEERS)[_PEERS[0].memory_id].confidence == 0.97
    # The first entry malformed (a confidence past 1), the second another verdict: the
    # model still gave this peer two verdicts.
    torn = _answer(_entry("p1", "update", 1.5), _entry("p1", "unrelated", 0.99))
    assert cr.parse_verdicts(torn, _PEERS) == {}


def test_an_answer_followed_by_a_note_in_braces_still_parses() -> None:
    # A greedy match from the first brace to the last takes the note too and parses nothing.
    text = "Here is the result:\n" + _answer(_entry("p1")) + "\n(see {p1} above)"
    assert list(cr.parse_verdicts(text, _PEERS)) == [_PEERS[0].memory_id]
    assert cr.parse_verdicts("no json here", _PEERS) == {}


def test_an_explicit_key_is_never_read_as_a_short_id() -> None:
    peers = [cr.Note("m1", "p2", "City is Paris", 0.8), cr.Note("m2", "office", "Office", 0.7)]
    assert list(cr.parse_verdicts(_answer(_entry("key p2")), peers)) == ["m1"]
    assert list(cr.parse_verdicts(_answer(_entry("p2")), peers)) == ["m2"]


def test_a_key_two_peers_share_names_neither() -> None:
    peers = [cr.Note("m2", "office_city", "Paris"), cr.Note("m3", "office_city", "Lyon")]
    assert cr.parse_verdicts(_answer(_entry("office_city")), peers) == {}
    assert cr.parse_verdicts(_answer(_entry("key office_city")), peers) == {}
    assert list(cr.parse_verdicts(_answer(_entry("p2")), peers)) == ["m3"]
    assert list(cr.parse_verdicts(_answer(_entry("m3")), peers)) == ["m3"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no json here",
        '{"peers": "nope"}',
        _answer(_entry("p9")),  # names no peer
        _answer(_entry("p1", verdict="supersedes")),  # not a verdict
        _answer(_entry("p1", confidence="high")),
        _answer(_entry("p1", confidence=1.4)),
        _answer(_entry("p1", confidence=True)),
        # A 0.99 contradiction whose booleans are missing or not booleans: read as
        # False they would make it "different entities", which clears the flag.
        _answer({k: v for k, v in _entry("p1", "contradiction", 0.99).items() if "same" not in k}),
        _answer(_entry("p1", "contradiction", 0.99) | {"same_entity": "true"}),
        _answer(_entry("p1", "contradiction", 0.99) | {"same_attribute": None}),
        _answer(_entry("p1", "contradiction", 0.99) | {"same_entity": 1}),
        _answer(_entry("p1", verdict=["update"])),  # type: ignore[arg-type]
    ],
)
def test_malformed_output_yields_no_verdict(text: str) -> None:
    assert cr.parse_verdicts(text, _PEERS) == {}


def test_a_peer_the_answer_leaves_out_has_no_verdict_and_prose_is_ignored() -> None:
    text = "Here you go:\n" + _answer(_entry("p2", "related", 0.93)) + "\nthanks"
    got = cr.parse_verdicts(text, _PEERS)
    assert list(got) == [_PEERS[1].memory_id]
    # A peer named twice with one verdict keeps its first entry.
    twice = cr.parse_verdicts(_answer(_entry("p1", "related"), _entry("p1", "related")), _PEERS)
    assert twice[_PEERS[0].memory_id].verdict == "related"


# --- the cluster read --------------------------------------------------------------------


class _ClusterCH:
    def __init__(
        self,
        near: list[dict[str, Any]],
        rows: list[dict[str, Any]],
        flagged: list[dict[str, Any]] | None = None,
    ) -> None:
        self.near, self.rows, self.flagged, self.calls = near, rows, flagged or [], []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        if "arrayJoin(conflict_with)" in sql:
            return self.flagged
        return self.near if "cosineDistance" in sql else self.rows


def _q(**kw: Any) -> dict[str, Any]:
    base = {
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "user_id": "u",
        "session_id": "s1",
        "memory_key": "office_city",
        "memory_type": "semantic",
        "embedding_model": "text-embedding-3-large",
        "embedding": [0.1, 0.2],
        "version": 5,
        "content_sha256": "sha-new",
        "status": "active",
    }
    return base | kw


def _near(session: str, key: str, dist: float) -> dict[str, Any]:
    return {"agent": "a", "user_id": "u", "session_id": session, "memory_key": key, "dist": dist}


def _peer_row(mid: str, session: str, key: str, value: str) -> dict[str, Any]:
    return {
        "memory_id": mid,
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "user_id": "u",
        "session_id": session,
        "memory_key": key,
        "value": value,
        "version": 1,
        "redacted_at": None,
        "pinned": 0,
        "content_sha256": f"sha-{mid}",
        "status": "active",
        "conflict_with": [],
    }


async def test_two_sessions_that_share_a_key_each_get_their_own_row_and_vector() -> None:
    # s2 and s3 both hold `office_city`: the rows join to their vectors by the full
    # identity, so each peer carries its own value and its own cosine.
    ch = _ClusterCH(
        near=[_near("s3", "office_city", 0.10), _near("s2", "office_city", 0.30)],
        rows=[
            _peer_row("m2", "s2", "office_city", "Paris"),
            _peer_row("m3", "s3", "office_city", "Lyon"),
        ],
    )
    peers = (await queue.cluster_peers(_q(), floor=0.6, limit=8, ch=ch)).peers
    assert [(p["memory_id"], p["value"], round(p["similarity"], 2)) for p in peers] == [
        ("m3", "Lyon", 0.9),
        ("m2", "Paris", 0.7),
    ]
    _, params = ch.calls[-1]
    assert params["ids"] == [("a", "u", "s3", "office_city"), ("a", "u", "s2", "office_city")]


async def test_the_cluster_keeps_the_floor_the_cap_and_the_rows_flags() -> None:
    near = [_near(f"s{i}", f"k{i}", 0.05 * i) for i in range(1, 12)]  # cosine 0.95 .. 0.45
    rows = [_peer_row(f"m{i}", f"s{i}", f"k{i}", "v") for i in range(1, 12)]
    ch = _ClusterCH(near, rows)
    peers = (
        await queue.cluster_peers(_q(), floor=0.6, limit=3, prefer=frozenset({"m8"}), ch=ch)
    ).peers
    # m8 (cosine 0.60) is the row's flag: it takes a place first; below 0.60 never.
    assert [p["memory_id"] for p in peers] == ["m1", "m2", "m8"]
    sql, params = ch.calls[0]
    own = "NOT (agent = {a:String} AND user_id = {u:String} AND session_id = {s:String}"
    assert own + " AND memory_key = {k:String})" in " ".join(sql.split())
    assert "user_id IN {users:Array(String)} AND ({anon:UInt8} = 0 OR agent = {a:String})" in sql
    assert params["users"] == [str(_q()["user_id"])] and params["anon"] == 0
    assert params["org"] == "o" and params["ns"] == "ns" and params["lim"] == 12
    # The type, the embedding model and the expiry are applied before the vector LIMIT.
    assert "memory_type = {mt:String}" in sql and "expires_at > now()" in sql
    assert "embedding_model = {model:String}" in sql
    assert params["model"] == "text-embedding-3-large"
    assert "valid_to > now()" in sql
    rows_sql, _ = ch.calls[-1]
    assert "sensitivity != 'high'" in rows_sql and "memory_type = {mt:String}" in rows_sql


async def test_peers_are_read_in_the_rows_own_embedding_model_only() -> None:
    # Two models of one dimension: their cosine means nothing, so the vector reads (the
    # nearest rows, the flagged and same-key ones) keep to the queued vector's model.
    ch = _ClusterCH([_near("s2", "k2", 0.1)], [_peer_row("m2", "s2", "k2", "v")])
    await queue.cluster_peers(_q(embedding_model="gemini-embedding-001"), floor=0.6, limit=8, ch=ch)
    vector_reads = [(sql, p) for sql, p in ch.calls if "cosineDistance" in sql]
    assert len(vector_reads) == 2
    for sql, params in vector_reads:
        assert sql.count("embedding_model = {model:String}") >= 1
        assert params["model"] == "gemini-embedding-001"


async def test_a_flagged_peer_joins_the_cluster_whatever_the_cutoff() -> None:
    # m20 is outside the nearest vectors and below the floor, but the row is flagged with it.
    near = [_near("s1", "k1", 0.10)]
    rows = [_peer_row("m1", "s1", "k1", "v"), _peer_row("m20", "s20", "k20", "v")]
    ch = _ClusterCH(near, rows, flagged=[_near("s20", "k20", 0.50)])
    peers = (
        await queue.cluster_peers(_q(), floor=0.6, limit=3, prefer=frozenset({"m20"}), ch=ch)
    ).peers
    assert [p["memory_id"] for p in peers] == ["m1", "m20"]
    flagged_sql, params = ch.calls[1]
    # The flags are read from the row's head in ClickHouse, never sent.
    assert "arrayJoin(conflict_with)" in flagged_sql and "flagged" not in params


async def test_a_key_held_in_many_sessions_leaves_room_for_flags_and_near_peers() -> None:
    # office_city is held in 10 other sessions (cosine 0.5, below the floor); the row is
    # flagged with m20 (0.4) and owed for m30 at 0.9.
    same = [_near(f"s{i}", "office_city", 0.5) for i in range(10)]
    near = [_near("s30", "k30", 0.10)]
    rows = [_peer_row(f"m{i}", f"s{i}", "office_city", "v") for i in range(10)]
    rows += [_peer_row("m20", "s20", "k20", "v"), _peer_row("m30", "s30", "k30", "v")]
    ch = _ClusterCH(near, rows, flagged=[*same, _near("s20", "k20", 0.6)])
    peers = (
        await queue.cluster_peers(_q(), floor=0.6, limit=8, prefer=frozenset({"m20"}), ch=ch)
    ).peers
    ids = [p["memory_id"] for p in peers]
    assert "m20" in ids and "m30" in ids
    assert sum(p["memory_key"] == "office_city" for p in peers) == 4, "half the places"
    anchored_sql, params = ch.calls[1]
    assert "LIMIT {same_lim:UInt32}" in anchored_sql and params["same_lim"] == 4


async def test_undecided_peer_never_judged() -> None:
    # An idea nobody decided is no rule to contradict: an unflagged one never joins a
    # cluster, a flagged one does (its flag was set before and still owes a judgement).
    near = [_near("s2", "k2", 0.10), _near("s3", "k3", 0.20)]
    rows = [_peer_row("m2", "s2", "k2", "v"), _peer_row("m3", "s3", "k3", "v") | {"undecided": 1}]
    peers = (await queue.cluster_peers(_q(), floor=0.6, limit=8, ch=_ClusterCH(near, rows))).peers
    assert [p["memory_id"] for p in peers] == ["m2"]
    flagged = await queue.cluster_peers(
        _q(), floor=0.6, limit=8, prefer=frozenset({"m3"}), ch=_ClusterCH(near, rows)
    )
    assert [p["memory_id"] for p in flagged.peers] == ["m2", "m3"]


async def test_an_undecided_row_is_clustered_with_its_flags_alone() -> None:
    near = [_near("s2", "k2", 0.10), _near("s3", "office_city", 0.20)]
    rows = [_peer_row("m2", "s2", "k2", "v"), _peer_row("m3", "s3", "office_city", "v")]
    rows.append(_peer_row("m4", "s4", "k4", "v"))
    ch = _ClusterCH(near, rows, flagged=[_near("s4", "k4", 0.5)])
    cluster = await queue.cluster_peers(
        _q(), floor=0.6, limit=8, prefer=frozenset({"m4"}), only_flagged=True, ch=ch
    )
    assert [p["memory_id"] for p in cluster.peers] == ["m4"] and cluster.flags_left == set()


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_peer_rows_statement_reads_the_stage_from_the_table_columns() -> None:
    # The stage's hash term reads `memory.content_sha256`, the column, beside the item
    # aliased `content_sha256`: a person's attestation of the stored text still decides
    # the row, and one of another text does not.
    h, idea = "a" * 64, ["source:claude-code", "source_role:assistant"]
    values = ", ".join(
        f"('o', 'ns', 'a', 'u', 's{i}', 'k{i}', 'preference', 'v', {idea}, '{by}', '{sha}', '{h}',"
        f" '{i}{i}{i}{i}{i}{i}{i}{i}-1111-1111-1111-111111111111')"
        for i, by, sha in ((1, "", ""), (2, "human:alice", h), (3, "human:alice", "b" * 64))
    )
    insert = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, tags, verified_by, verified_sha256, content_sha256, memory_id)"
        f" VALUES {values}"
    )
    rows = clickhouse_local.run(
        [clickhouse_local.ddl("memory"), insert],
        queue._PEER_ROWS_SQL,
        {
            "org": "o",
            "ns": "ns",
            "mt": "preference",
            "users": ["u"],
            "anon": 0,
            "a": "a",
            "ids": [("a", "u", f"s{i}", f"k{i}") for i in (1, 2, 3)],
        },
    )
    got = {r["memory_key"]: bool(r["undecided"]) for r in rows}
    assert got == {"k1": True, "k2": False, "k3": True}


_EVENT_TRACE = "observe.extract:event:obs:1>obs:2"


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_event_distilled_from_a_run_is_never_a_peer_and_its_flag_is_found() -> None:
    # Two live rows a head flags: a claim (1) and a step record (2). The step record joins
    # no cluster, is not dead, and is the one live event the head flags.
    ids = [f"{i}{i}{i}{i}{i}{i}{i}{i}-1111-1111-1111-111111111111" for i in (0, 1, 2)]
    rows = [
        (0, "k0", f"['{ids[1]}', '{ids[2]}']", ""),
        (1, "k1", f"['{ids[0]}']", ""),
        (2, "k2", f"['{ids[0]}']", _EVENT_TRACE),
    ]
    values = ", ".join(
        f"('o', 'ns', 'a', 'u', 's{i}', '{k}', 'semantic', 'v', 'conflicted', {flags},"
        f" '{trace}', '{ids[i]}')"
        for i, k, flags, trace in rows
    )
    insert = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_type, value, status, conflict_with, source_trace, memory_id) VALUES {values}"
    )
    setup = [clickhouse_local.ddl("memory"), insert]
    peers = clickhouse_local.run(
        setup,
        queue._PEER_ROWS_SQL,
        {
            "org": "o",
            "ns": "ns",
            "mt": "semantic",
            "users": ["u"],
            "anon": 0,
            "a": "a",
            "ids": [("a", "u", f"s{i}", k) for i, k, _, _ in rows],
        },
    )
    assert sorted(r["memory_key"] for r in peers) == ["k0", "k1"]
    head = {"org": "o", "ns": "ns", "a": "a", "u": "u", "s": "s0", "k": "k0"}
    assert clickhouse_local.run(setup, queue._DEAD_FLAGS_SQL, head) == []
    events = clickhouse_local.run(setup, queue._EVENT_FLAGS_SQL, head)
    assert [r["id"] for r in events] == [ids[2]]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_judged_conflicted_event_is_read_again_once_and_a_judged_claim_is_not() -> None:
    # Of the rows with the resolver's judged mark, only the step record (the distiller's
    # tags and the class its trace implies) is read again, for its pairs to be released;
    # one stamped released is not, whatever it still holds. An older build's verdict time
    # on a conflicted row is read, as before.
    event = "['event', 'from_observation', 'tool:Bash']"
    values = ", ".join(
        f"('o', 'ns', '{k}', 2, {mark}, 'conflicted', {tags}, '{cls}')"
        for k, mark, tags, cls in (
            ("event:1", "toDateTime(2, 'UTC')", event, "observed"),
            ("event:2", "toDateTime(3, 'UTC')", event, "observed"),
            ("claim", "toDateTime(2, 'UTC')", "['event', 'from_observation']", "asserted"),
            ("hint:1", "toDateTime(2, 'UTC')", "['hint', 'from_observation']", "observed"),
            ("older", "toDateTime('2026-01-01 00:00:00', 'UTC')", "[]", "asserted"),
        )
    )
    # The columns the queue's predicate reads (the table's vector codec is gated
    # differently across clickhouse versions, and the predicate reads no vector).
    table = (
        "CREATE TABLE loom.memory_embeddings (org String, namespace String, memory_key String,"
        " embedding_dim UInt16, conflict_checked_at Nullable(DateTime('UTC')), status String,"
        " tags Array(String), source_class String, tombstoned_at Nullable(DateTime),"
        " scope String DEFAULT 'private') ENGINE = Memory"
    )
    insert = (
        "INSERT INTO loom.memory_embeddings (org, namespace, memory_key, embedding_dim,"
        f" conflict_checked_at, status, tags, source_class) VALUES {values}"
    )
    rows = clickhouse_local.run(
        [
            "CREATE DATABASE IF NOT EXISTS loom",
            table,
            clickhouse_local.ddl("namespaces"),
            clickhouse_local.ddl("erasure_requests"),
            insert,
        ],
        f"SELECT memory_key FROM loom.memory_embeddings WHERE {queue._UNJUDGED}",
        {"capped": []},
    )
    assert sorted(r["memory_key"] for r in rows) == ["event:1", "older"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_neither_queue_arm_reads_a_row_of_a_derived_shadow() -> None:
    # A shadow holds rows of several label sets: a row a labelled write left owed, or
    # flagged with no judgement, is read by neither arm, while its target's twin is.
    values = ", ".join(
        f"('o', '{ns}', '{k}', 2, {mark}, '{status}')"
        for ns in ("ns", "ns~derived")
        for k, mark, status in (
            ("owed", "toDateTime(1, 'UTC')", "active"),
            ("flagged", "NULL", "conflicted"),
        )
    )
    table = (
        "CREATE TABLE loom.memory_embeddings (org String, namespace String, memory_key String,"
        " embedding_dim UInt16, conflict_checked_at Nullable(DateTime('UTC')), status String,"
        " tags Array(String) DEFAULT [], source_class String DEFAULT '',"
        " tombstoned_at Nullable(DateTime), scope String DEFAULT 'private',"
        " created_at DateTime DEFAULT now()) ENGINE = Memory"
    )
    insert = (
        "INSERT INTO loom.memory_embeddings (org, namespace, memory_key, embedding_dim,"
        f" conflict_checked_at, status) VALUES {values}"
    )
    setup = [
        "CREATE DATABASE IF NOT EXISTS loom",
        table,
        clickhouse_local.ddl("namespaces"),
        clickhouse_local.ddl("erasure_requests"),
        insert,
    ]
    params = {"capped": [], "max_age": 30}
    for arm, key in ((queue._OWED, "owed"), (queue._UNJUDGED, "flagged")):
        sql = f"SELECT namespace, memory_key FROM loom.memory_embeddings WHERE {arm}"
        rows = clickhouse_local.run(setup, sql, params)
        assert [(r["namespace"], r["memory_key"]) for r in rows] == [("ns", key)]


# --- one row --------------------------------------------------------------------------------


def _mem(mid: str = "m1", **kw: Any) -> Any:
    base = dict(
        memory_id=mid,
        actor="",
        memory_key="office_city",
        memory_type="semantic",
        namespace="ns",
        agent="a",
        user_id="u",
        session_id="s1",
        status="active",
        superseded_by="",
        pinned=False,
        content_sha256="sha-new",
        conflict_with=[],
        value_text='"Office moved to Rome"',
        value="Office moved to Rome",
        run_id="-",
        valid_at=None,
        created_at=datetime(2026, 1, 2),
        updated_at=datetime(2026, 1, 2),
        tombstoned_at=None,
        expires_at=None,
        valid_to=None,
        sensitivity="",
        version=1,
        tags=[],
        source_trace="",
    )
    return NS(**(base | kw))


# When the judged row's value and its peer's were asserted (ns): a day apart, as the
# prompt shows them (to the minute).
_PEER_AT = 1_767_312_000_000_000_000  # 2026-01-02
_ROW_AT = _PEER_AT + 86_400 * 10**9  # 2026-01-03


@pytest.fixture
def row_env(monkeypatch: pytest.MonkeyPatch) -> NS:
    e = NS(
        mem=_mem(),
        exceptions={},
        heads={},
        flags_left=set(),
        peers=[_peer_row("m2", "s2", "office_city", '"Office is in Paris"') | {"similarity": 0.8}],
        answer=_answer(_entry("p1", "update", 0.99)),
        stamped=[],
        marks=[],
        events=set(),
        acted=[],
        audits=[],
        llm_calls=0,
        captured_settings={
            "captured_conflict_policy": "manual_review",
            "captured_conflict_confidence": 0.98,
        },
    )
    # The peer was stated a day before the judged row.
    day_before = datetime(2026, 1, 1)
    e.heads = {
        "m1": e.mem,
        "m2": _mem(
            "m2",
            session_id="s2",
            content_sha256="sha-m2",
            created_at=day_before,
            updated_at=day_before,
        ),
    }

    async def current(q: Any) -> Any:
        return e.mem

    async def cluster(q: Any, **kw: Any) -> Any:
        e.selected_type = q["memory_type"]
        e.cluster_kw = kw
        return queue.Cluster(e.peers, frozenset(e.flags_left))

    async def judge(new: Any, notes: list[Any]) -> dict[str, Any]:
        e.llm_calls += 1
        e.notes = notes
        return cr.parse_verdicts(e.answer, notes), "gpt-6.1-sol-2026-09-01"

    async def stamp(q: Any, **kw: Any) -> int:
        if e.erasing:  # as the store's stamp: nothing under erasure
            return 0
        e.stamped.append(q["memory_key"])
        e.marks.append(kw.get("mark", queue.JUDGED_MARK))
        return 1

    # When each row's value was first asserted (ns): the peer a moment before the row.
    e.asserted = {"m1": _ROW_AT, "m2": _PEER_AT}

    e.reads = 0
    e.undone_from_read = 1  # the read (1-based) from which the Undos are seen

    async def asserted(org: str, namespace: str, rows: Any, **kw: Any) -> Any:
        # An Undo restored now, after both statements, of the value its row holds.
        e.reads += 1
        undos = [
            queue.Undo(lo, w, str(e.heads[lo].content_sha256 or ""), time.time_ns())
            for lo, w in e.undone
            if e.reads >= e.undone_from_read
        ]
        return queue.Asserted({i: e.asserted[i] for i, _ in rows if i in e.asserted}, undos)

    async def head(org: str, namespace: str, mid: str, *, selected: Any = None) -> Any:
        return e.heads.get(mid)

    async def retire(org: str, namespace: str, row: Any, peer: Any, *, why: Any) -> Any:
        e.acted.append((cr.RETIRE, row.memory_id, peer.memory_id))
        e.why = why
        return resolver.Retired("f1", [], "a")

    def acts(action: str) -> Any:
        async def act(org: str, row: Any, peer: Any) -> bool:
            e.acted.append((action, row.memory_id, peer.memory_id))
            return True

        return act

    async def audit(org: str, namespace: str, row: Any, acted: list[Any], model: str) -> None:
        e.audits.append(acted)
        e.audit_model = model

    monkeypatch.setattr(resolver, "_current", current)

    async def namespace_write_row(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return e.captured_settings

    monkeypatch.setattr("server.memory.store.conflicts.namespace_write_row", namespace_write_row)

    async def allowed(
        org: str, namespace: str, memory_key: str, peer_key: str
    ) -> tuple[str, str] | None:
        assert namespace == "ns"
        return e.exceptions.get(peer_key)

    monkeypatch.setattr("server.memory.store.conflicts.allowed_pair", allowed)
    monkeypatch.setattr(queue, "cluster_peers", cluster)
    monkeypatch.setattr(resolver, "judge", judge)
    monkeypatch.setattr(queue, "stamp_judged", stamp)
    e.protected = set()

    async def protected(org: str, namespace: str, ids: list[str], **kw: Any) -> set[str]:
        return e.protected & set(ids)

    e.erasing = False

    async def under_erasure(org: str, **kw: Any) -> bool:
        return e.erasing

    e.dead: set[str] = set()

    async def dead_flags(org: str, namespace: str, identity: Any, **kw: Any) -> list[str]:
        return [str(x) for x in e.mem.conflict_with if str(x) in e.dead]

    e.unlinked: list[tuple[str, tuple[str, ...]]] = []

    async def unlink(org: str, row: Any, *ids: str) -> bool:
        e.unlinked.append((row.memory_id, ids))
        return True

    e.undone: set[tuple[str, str]] = set()  # (loser, winner) pairs a person undid

    async def event_flags(org: str, namespace: str, identity: Any, **kw: Any) -> list[str]:
        return [str(x) for x in e.mem.conflict_with if str(x) in e.events]

    monkeypatch.setattr(queue, "dead_flags", dead_flags)
    monkeypatch.setattr(queue, "event_flags", event_flags)
    monkeypatch.setattr(resolver, "_unlink", unlink)
    monkeypatch.setattr(queue, "asserted_versions", asserted)
    monkeypatch.setattr(queue, "protected_ids", protected)
    monkeypatch.setattr(queue, "under_erasure", under_erasure)
    monkeypatch.setattr(resolver, "_head", head)

    async def after_retire(org: str, namespace: str, done: Any) -> None:
        e.after_retire = done

    monkeypatch.setattr(resolver, "_retire", retire)
    monkeypatch.setattr(resolver, "_flag", acts(cr.FLAG))
    monkeypatch.setattr(resolver, "_clear", acts(cr.CLEAR))
    monkeypatch.setattr(resolver, "_after_retire", after_retire)
    monkeypatch.setattr(resolver, "_audit", audit)
    return e


async def _resolve(
    policy: str = "newest_wins",
    *,
    captured_policy: str = "manual_review",
    captured_confidence: float = 0.98,
    event_arm: bool = False,
) -> resolver.Counts:
    counts = resolver.Counts()
    await resolver.resolve_row(
        _q() | {"event_arm": event_arm},
        policy=policy,
        counts=counts,
        captured_policy=captured_policy,
        captured_confidence=captured_confidence,
    )
    return counts


_IDEA_TAGS = ["source:claude-code", "source_role:assistant"]


async def test_undecided_row_stamped_unjudged(row_env: NS) -> None:
    # Owed with no flag (an older build marked it): an undecided row disputes nothing, so
    # it is stamped judged with no cluster read and no model call.
    row_env.mem = _mem(memory_type="preference", tags=_IDEA_TAGS)
    await _resolve()
    assert row_env.stamped == ["office_city"] and row_env.llm_calls == 0
    assert not hasattr(row_env, "cluster_kw") and row_env.acted == []


async def test_flagged_undecided_pair_still_judged(row_env: NS) -> None:
    # A flag set before is judged, against the row's flagged peers alone.
    row_env.mem = _mem(memory_type="preference", tags=_IDEA_TAGS, conflict_with=["m2"])
    await _resolve()
    assert row_env.cluster_kw["only_flagged"] is True and row_env.llm_calls == 1
    assert row_env.stamped == ["office_city"]
    # A decided row's cluster reads every peer.
    row_env.mem, row_env.llm_calls = _mem(), 0
    await _resolve()
    assert row_env.cluster_kw["only_flagged"] is False and row_env.llm_calls == 1


@pytest.mark.parametrize("settled", [("m1",), ("m2",), ("m1", "m2")])
@pytest.mark.parametrize("verdict", ["update", "contradiction"])
async def test_an_allow_during_judgement_keeps_both_sessions_of_one_key(
    row_env: NS, monkeypatch: pytest.MonkeyPatch, settled: tuple[str, ...], verdict: str
) -> None:
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    row_env.peers[0]["version"] = row_env.heads["m2"].version = 100
    row_env.mem.version = 100
    for mid, other in [("m1", "m2"), ("m2", "m1")]:
        if mid in settled:
            row_env.heads[mid].status = "conflicted"
            row_env.heads[mid].conflict_with = [other]
    row_env.peers[0].update(
        status=row_env.heads["m2"].status, conflict_with=row_env.heads["m2"].conflict_with
    )
    judge = resolver.judge

    async def review(*args: Any, **kwargs: Any) -> Any:
        answer = await judge(*args, **kwargs)
        for mid in settled:
            row_env.heads[mid] = NS(
                **(vars(row_env.heads[mid]) | dict(version=101, status="active"))
            )
        return answer

    monkeypatch.setattr(resolver, "judge", review)
    counts = await _resolve()
    assert counts.judged == counts.skipped_changed == 1
    assert not row_env.acted
    assert row_env.stamped == ["office_city"]


@pytest.mark.parametrize("mid", ["m1", "m2"])
@pytest.mark.parametrize(
    "change",
    [{"tags": ["scope:session"]}, {"tags": ["decision:proposed"]}, {"memory_type": "episodic"}],
)
@pytest.mark.parametrize("verdict", ["update", "unrelated"])
async def test_a_revised_version_of_either_key_invalidates_the_comparison(
    row_env: NS, monkeypatch: pytest.MonkeyPatch, mid: str, change: dict[str, Any], verdict: str
) -> None:
    _pair_values(
        row_env,
        "The retry delay changed from 2ms to 1ms for billing.",
        "The retry delay is 2ms for billing.",
    )
    row_env.mem.memory_key = "current"
    row_env.peers[0]["memory_key"] = row_env.heads["m2"].memory_key = "previous"
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    judge = resolver.judge

    async def revise(*args: Any, **kwargs: Any) -> Any:
        result = await judge(*args, **kwargs)
        original = row_env.heads[mid]
        row_env.heads[mid] = NS(**(vars(original) | change | {"version": original.version + 1}))
        return result

    monkeypatch.setattr(resolver, "judge", revise)
    counts = await _resolve("newest_wins")
    assert counts.judged == counts.skipped_changed == 1
    assert not row_env.acted
    assert not row_env.stamped


@pytest.mark.parametrize(
    ("empty", "change"),
    [
        (False, {"tags": ["scope:session"]}),
        (False, {"tags": ["decision:proposed"]}),
        (False, {"memory_type": "episodic"}),
        (True, {"tags": []}),
        (True, {"tags": ["decision:proposed"]}),
        (True, {"memory_type": "episodic"}),
    ],
)
async def test_a_new_scope_needs_a_new_selection_of_peers(
    row_env: NS, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], empty: bool
) -> None:
    _pair_values(
        row_env,
        "The retry delay changed from 2ms to 1ms for billing.",
        "The retry delay is 2ms for billing.",
    )
    row_env.mem.memory_key = "current"
    row_env.peers[0]["memory_key"] = row_env.heads["m2"].memory_key = "previous"
    if empty:
        row_env.peers = []
        # A change can widen a search that found no session peers.
        row_env.mem.tags = ["scope:session"]
    cluster = queue.cluster_peers

    async def edit(*args: Any, **kwargs: Any) -> Any:
        matches = await cluster(*args, **kwargs)
        row_env.heads["m1"] = NS(**(vars(row_env.mem) | change | {"version": 2}))
        return matches

    monkeypatch.setattr(queue, "cluster_peers", edit)
    counts = await _resolve()
    assert not row_env.acted
    assert row_env.llm_calls == 0 and counts.skipped_changed == 1
    assert not row_env.stamped


async def test_a_retyped_row_selects_peers_of_its_current_type(row_env: NS) -> None:
    row_env.mem.memory_type = "episodic"
    row_env.peers = []
    await _resolve()
    assert row_env.selected_type == "episodic"
    assert row_env.stamped == ["office_city"]


@pytest.mark.parametrize("other", [False, True])
async def test_another_pass_respects_allowed_sessions_that_keep_their_links(
    row_env: NS, other: bool
) -> None:
    row_env.mem.conflict_with = ["m2"]
    row_env.heads["m2"].conflict_with = ["m1"]
    row_env.peers[0].update(status="active", conflict_with=["m1"])
    if other:
        # A separate comparison can leave one side flagged and owed a turn.
        row_env.mem.status = "conflicted"
        row_env.mem.conflict_with.append("m3")
        row_env.peers.append(
            _peer_row("m3", "s3", "other", '"Office is in Madrid"') | {"similarity": 0.7}
        )
        row_env.heads["m3"] = _mem(
            "m3", session_id="s3", memory_key="other", content_sha256="sha-m3"
        )
        row_env.asserted["m3"] = _PEER_AT
    await _resolve("newest_wins")
    assert row_env.acted == ([(cr.RETIRE, "m1", "m3")] if other else [])
    assert row_env.stamped == ["office_city"]


async def test_flags_cleared_before_selecting_peers_do_not_invalidate_the_selection(
    row_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m9"]
    row_env.dead = {"m9"}

    async def unlink(*args: Any) -> bool:
        head = NS(**(vars(row_env.mem) | dict(version=2, status="active", conflict_with=[])))
        row_env.heads["m1"] = row_env.mem = head
        return True

    monkeypatch.setattr(resolver, "_unlink", unlink)
    counts = await _resolve()
    assert counts.judged == counts.cleared == counts.retired == 1
    assert not row_env.cluster_kw["prefer"]


async def test_a_confident_update_under_newest_wins_retires_and_stamps(row_env: NS) -> None:
    counts = await _resolve()
    assert row_env.acted == [(cr.RETIRE, "m1", "m2")] and counts.retired == 1
    assert counts.judged == 1 and row_env.stamped == ["office_city"]
    assert row_env.audits[0][0]["action"] == cr.RETIRE
    assert row_env.notes[0].value == "Office is in Paris", "the prompt shows text, not JSON"
    assert row_env.audit_model == "gpt-6.1-sol-2026-09-01"


@pytest.mark.parametrize(
    ("winner", "peer", "policy", "expected"),
    [
        ("", "", "resolver_update", []),
        ("codex", "", "resolver_update", []),
        ("codex", "claude-code", "manual_review", []),
        ("codex", "claude-code", "resolver_update", [(cr.RETIRE, "m1", "m2")]),
    ],
)
async def test_below_general_floor_only_eligible_captured_heads_change(
    row_env: NS, winner: str, peer: str, policy: str, expected: list
) -> None:
    row_env.answer = _answer(_entry("p1", "update", 0.8))
    row_env.mem.capture_origin = winner
    row_env.heads["m2"].capture_origin = peer
    row_env.captured_settings = {
        "captured_conflict_policy": policy,
        "captured_conflict_confidence": 0.75,
    }
    await _resolve(captured_policy="resolver_update", captured_confidence=0.75)
    assert row_env.acted == expected
    assert bool(row_env.audits) == bool(expected)


@pytest.mark.parametrize(
    ("policy", "confidence", "captured", "peer_newer", "expected"),
    [
        # The general policy retires captured rows as it retires any other.
        ("newest_wins", 0.99, "manual_review", False, [(cr.RETIRE, "m1", "m2")]),
        # The captured policy retires below the general floor;
        ("manual_review", 0.8, "resolver_update", False, [(cr.RETIRE, "m1", "m2")]),
        # one the order refuses leaves the general action: none here,
        ("manual_review", 0.8, "resolver_update", True, []),
        # and a flag here.
        ("manual_review", 0.97, "resolver_update", True, [(cr.FLAG, "m1", "m2")]),
    ],
)
async def test_the_captured_policy_only_adds_retirements(
    row_env: NS, policy: str, confidence: float, captured: str, peer_newer: bool, expected: list
) -> None:
    row_env.answer = _answer(_entry("p1", "update", confidence))
    row_env.mem.capture_origin = "codex"
    row_env.heads["m2"].capture_origin = "claude-code"
    row_env.mem.session_id = row_env.heads["m2"].session_id = "s1"
    row_env.peers[0]["session_id"] = "s1"
    if peer_newer:
        row_env.asserted = {"m1": _PEER_AT, "m2": _ROW_AT}
    row_env.captured_settings = {
        "captured_conflict_policy": captured,
        "captured_conflict_confidence": 0.75,
    }
    await _resolve(policy, captured_policy=captured, captured_confidence=0.75)
    assert row_env.acted == expected


async def test_setting_changed_during_judge_is_rechecked_before_retirement(
    row_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_env.mem.capture_origin = "codex"
    row_env.heads["m2"].capture_origin = "claude-code"
    row_env.mem.session_id = row_env.heads["m2"].session_id = "s1"
    row_env.peers[0]["session_id"] = "s1"
    row_env.captured_settings = {
        "captured_conflict_policy": "resolver_update",
        "captured_conflict_confidence": 0.9,
    }
    original_judge = resolver.judge

    async def judge_then_owner_changes_settings(new: Any, notes: list[Any]) -> Any:
        result = await original_judge(new, notes)
        row_env.captured_settings = {
            "captured_conflict_policy": "manual_review",
            "captured_conflict_confidence": 0.98,
        }
        return result

    monkeypatch.setattr(resolver, "judge", judge_then_owner_changes_settings)
    await _resolve("manual_review", captured_policy="resolver_update", captured_confidence=0.9)
    assert row_env.acted == [(cr.FLAG, "m1", "m2")]


async def test_higher_confidence_floor_during_judge_blocks_retirement(
    row_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_env.mem.capture_origin = "codex"
    row_env.heads["m2"].capture_origin = "claude-code"
    row_env.mem.session_id = row_env.heads["m2"].session_id = "s1"
    row_env.peers[0]["session_id"] = "s1"
    row_env.captured_settings = {
        "captured_conflict_policy": "resolver_update",
        "captured_conflict_confidence": 0.99,
    }
    original_judge = resolver.judge

    async def judge_then_owner_raises_floor(new: Any, notes: list[Any]) -> Any:
        result = await original_judge(new, notes)
        row_env.captured_settings = {
            "captured_conflict_policy": "resolver_update",
            "captured_conflict_confidence": 1.0,
        }
        return result

    monkeypatch.setattr(resolver, "judge", judge_then_owner_raises_floor)
    await _resolve("manual_review", captured_policy="resolver_update", captured_confidence=0.9)
    assert row_env.acted == [(cr.FLAG, "m1", "m2")]


async def test_the_record_and_follow_run_after_the_keys_locks_are_released(
    row_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.store import key_write_lock as kl

    taken: list[str] = []

    async def after_retire(org: str, namespace: str, done: Any) -> None:
        # Both keys are free again: a revision of the peer does not wait for the graph.
        for session in ("s1", "s2"):
            async with kl.key_write_locks.hold("o", "ns", "a", "u", session, "office_city"):
                taken.append(session)

    monkeypatch.setattr(resolver, "_after_retire", after_retire)
    await _resolve()
    assert taken == ["s1", "s2"]


async def test_an_erasure_requested_during_the_call_leaves_everything_owed(row_env: NS) -> None:
    row_env.erasing = True
    counts = await _resolve()
    assert row_env.llm_calls == 1 and row_env.acted == [] and row_env.audits == []
    assert row_env.stamped == [], "the row stays owed; the queue leaves it out meanwhile"
    assert counts.retired == 0


async def test_the_stamp_writes_nothing_under_erasure() -> None:
    class CH:
        def __init__(self) -> None:
            self.sql: list[str] = []

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            self.sql.append(sql)
            return [{"n": 1}]

    ch = CH()
    assert await queue.stamp_judged(_q(), ch=ch) == 0
    assert len(ch.sql) == 1 and "erasure_requests" in ch.sql[0], "no vector read, no write"


@pytest.mark.parametrize(
    ("mark", "stamped"),
    [
        (queue.OWED_MARK, False),
        (datetime(1970, 1, 1), False),
        (None, True),
        (datetime(2026, 1, 1), True),
    ],
)
async def test_a_peers_stamp_keeps_a_mark_still_owed(monkeypatch, mark: Any, stamped: bool) -> None:
    async def rows(ch: Any, **kw: Any) -> list[dict[str, Any]]:
        return [{"scope": "private", "content_sha256": "sha-new", "conflict_checked_at": mark}]

    written: list[Any] = []

    async def reemit(rows: list[Any], overrides: Any, **kw: Any) -> int:
        written.extend(rows)
        return len(rows)

    async def no_erasure(org: str, **kw: Any) -> bool:
        return False

    monkeypatch.setattr(queue, "live_embedding_rows_for_key", rows)
    monkeypatch.setattr(queue, "reemit_rows", reemit)
    monkeypatch.setattr(queue, "under_erasure", no_erasure)
    assert await queue.stamp_judged(_q(), keep_owed=True, ch=object()) == int(stamped)
    assert await queue.stamp_judged(_q(), ch=object()) == 1, "its own turn stamps it"
    assert await queue.stamp_judged(_q(applies_when=["old cue"]), ch=object()) == 0


@pytest.mark.parametrize(
    ("first", "linked", "written"),
    [
        ("contradiction", "neither", True),
        ("contradiction", "both", False),
        ("contradiction", "target", True),
        ("related", "target", True),
        ("related", "peer", False),
        ("update", "target", True),
    ],
)
@pytest.mark.parametrize("another_review", [False, True])
@pytest.mark.parametrize("distinct", [False, True])
async def test_a_comparison_only_follows_its_own_changes_to_the_target(
    row_env: NS,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    linked: str,
    written: bool,
    another_review: bool,
    distinct: bool,
) -> None:
    # A human decision can keep the text unchanged on either key.
    if linked in ("both", "target"):
        row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    if linked in ("both", "peer"):
        row_env.heads["m2"].status, row_env.heads["m2"].conflict_with = "conflicted", ["m1"]
        row_env.peers[0].update(status="conflicted", conflict_with=["m1"])
    row_env.peers.append(
        _peer_row("m3", "s3", "office_city", '"Office is in Lyon"') | {"similarity": 0.7}
    )
    row_env.heads["m3"] = _mem("m3", session_id="s3", content_sha256="sha-m3")
    row_env.asserted["m3"] = _PEER_AT
    if distinct:
        for peer in row_env.peers:
            mid = peer["memory_id"]
            peer["memory_key"] = row_env.heads[mid].memory_key = f"office_city_{mid}"
    row_env.answer = _answer(_entry("p1", first, 1.0), _entry("p2", "contradiction", 1.0))
    settle = resolver._settle_pair

    async def compare(*args: Any, **kwargs: Any) -> Any:
        result = await settle(*args, **kwargs)
        if args[3]["memory_id"] == "m2":
            assert result and result["action"] in (cr.FLAG, cr.CLEAR, cr.RETIRE)
            version = 1 + int(written) + int(another_review)
            row_env.heads["m1"] = NS(**(vars(row_env.mem) | {"version": version}))
        return result

    monkeypatch.setattr(resolver, "_settle_pair", compare)
    counts = resolver.Counts()
    judged = await resolver.resolve_row(_q(), policy="newest_wins", counts=counts)
    assert judged == ({"m2"} if another_review else None)
    assert counts.skipped_changed == int(another_review)
    assert ((cr.FLAG, "m1", "m3") in row_env.acted) == (not another_review)
    assert [p["peer_id"] for p in row_env.audits[0]] == (["m2"] if another_review else ["m2", "m3"])


def _record_first_flag(row_env: NS, row: Any, peer: Any) -> bool:
    # The second comparison sees the version written by the first flag.
    row_env.heads[row.memory_id] = NS(
        **(
            vars(row)
            | dict(version=row.version + 1, status="conflicted", conflict_with=[peer.memory_id])
        )
    )
    row_env.acted.append((cr.FLAG, row.memory_id, peer.memory_id))
    return True


async def test_a_pair_that_fails_leaves_the_audit_row_of_the_pairs_done_before_it(
    row_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_env.peers.append(
        _peer_row("m3", "s3", "office_town", '"Office is in Lyon"') | {"similarity": 0.7}
    )
    row_env.heads["m3"] = _mem(
        "m3", session_id="s3", memory_key="office_town", content_sha256="sha-m3"
    )
    row_env.asserted["m3"] = _PEER_AT
    row_env.answer = _answer(
        _entry("p1", "contradiction", 0.95), _entry("p2", "contradiction", 0.95)
    )

    async def flag(org: str, row: Any, peer: Any) -> bool:
        if peer.memory_id == "m3":
            raise RuntimeError("ClickHouse went away")
        return _record_first_flag(row_env, row, peer)

    monkeypatch.setattr(resolver, "_flag", flag)
    with pytest.raises(RuntimeError):
        await _resolve()
    assert [p["peer_id"] for p in row_env.audits[0]] == ["m2"]


@pytest.mark.parametrize("unlinked", [True, False])
@pytest.mark.parametrize("changed", ["none", "hash", "restated", "one-way", "earlier"])
async def test_only_reciprocal_links_since_both_assertions_settle_sessions(
    changed: str, unlinked: bool
) -> None:
    async def history(sql: str, params: Any) -> list[dict[str, Any]]:
        if "memory_versions" not in sql:
            return []
        assert params["sessions"] == (["first", "second"] if unlinked else [])
        first = 1 if changed == "earlier" else 10
        second = [] if changed == "one-way" else ["first"]
        # Flagging increments each row's own version. The older row's
        # increment can be earlier than the first version of the other.
        start, mark = (50, 51) if unlinked else (2, 11)
        run = [
            (1, True, False),
            (2, not (changed == "earlier" and unlinked), False),
            (10, True, False),
            (20, changed != "hash", changed == "restated"),
            (30, True, False),
        ]
        return [
            dict(
                memory_id="first",
                run=run,
                kept_at=first,
                kept_ids=[] if unlinked else ["second"],
                flags=[(first, ["second"]), (1, ["second"])] if unlinked else [],
            ),
            dict(
                memory_id="second",
                run=[(start, True, False), (mark, True, False)],
                kept_at=mark,
                kept_ids=[] if unlinked else second,
                flags=[(mark, second)] if unlinked else [],
            ),
        ]

    ch: Any = NS(query_all=history)
    result = await queue.asserted_versions(
        "o",
        "ns",
        [("first", "a"), ("second", "b")],
        ch=ch,
        sessions=["first", "second"] if unlinked else [],
    )
    both = {("first", "second"), ("second", "first")}
    assert result.kept == (both if changed == "none" else set())


async def test_the_merge_checks_both_sessions_in_the_same_history_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One side of each comparison is outside the candidates. Only settled pairs count."""
    from uuid import UUID

    from server.core.ch_params import fits

    claims = {str(UUID(int=i)): "a" * 64 for i in range(1, 1901)}
    peers = {mid: str(UUID(int=i)) for i, mid in enumerate(claims, start=2000)}
    allowed = set(list(claims)[::3])
    checked = set()
    batches = 0

    async def query(sql: str, params: Any) -> list[dict[str, Any]]:
        assert fits(params["ids"])
        return [
            {"source_id": mid, "peer_id": peers[mid], "peer_hash": "b" * 64}
            for mid in params["ids"]
        ]

    async def compare(
        org: str, namespace: str, rows: list[tuple[str, str]], *, sessions: list[str], ch: Any
    ) -> queue.Asserted:
        nonlocal batches
        batches += 1
        assert fits(rows) and fits(sessions)
        values = dict(rows)
        assert set(values) == set(sessions)
        candidates = claims.keys() & values.keys()
        assert {peers[mid] for mid in candidates} == values.keys() - candidates
        assert all(
            values[mid] == claims[mid] and values[peers[mid]] == "b" * 64 for mid in candidates
        )
        checked.update(candidates)
        return queue.Asserted({}, [], frozenset((mid, peers[mid]) for mid in candidates & allowed))

    monkeypatch.setattr(queue, "asserted_versions", compare)
    ch: Any = NS(query_all=query)
    assert await queue.kept_session_ids("o", "n", claims, ch=ch) == allowed
    assert batches > 1 and checked == set(claims)


def test_a_value_its_writer_restated_after_a_retirement_is_asserted_then() -> None:
    """Versions (version, holds the hash, superseded): the row held the value at 10, was
    retired at 20, and holds it again at 30, written by an Undo or by its writer."""
    run = [(10, True, False), (20, True, True), (30, True, False)]
    assert queue._run_start(run, undo_versions=set()) == 30, "restated: a new statement"
    assert queue._run_start(run, undo_versions={30}) == 10, "the Undo's restore: still 10"
    assert queue._run_start(run, undo_versions={25}) == 30, "another Undo's version: restated"
    # A copy written while still retired (an attest of the retired row), then the Undo.
    still = [(1, True, False), (2, True, True), (3, True, True), (4, True, False)]
    assert queue._run_start(still, undo_versions={4}) == 1
    assert queue._run_start([(10, True, False), (15, True, False)], undo_versions=set()) == 10
    assert queue._run_start([(10, True, False), (15, False, False)], undo_versions=set()) is None


async def test_a_retirement_a_person_undid_is_not_made_again(row_env: NS) -> None:
    # m2 was retired behind m1 and restored: the same update leaves the pair alone,
    # neither retired again nor flagged.
    row_env.undone = {("m2", "m1")}
    counts = await _resolve()
    assert row_env.acted == [] and counts.retired == counts.flagged == 0
    assert counts.skipped_no_action == 1 and row_env.stamped == ["office_city"]
    assert row_env.llm_calls == 0, "a pair an Undo settled is not paid for"


async def test_an_undo_made_during_the_call_is_honoured_under_the_locks(row_env: NS) -> None:
    # The Undo lands after the read before the call: the re-read under the locks sees it.
    row_env.undone = {("m2", "m1")}
    row_env.undone_from_read = 2
    counts = await _resolve()
    assert row_env.llm_calls == 1 and row_env.acted == []
    assert counts.skipped_no_action == 1


async def test_a_failed_audit_read_after_a_failed_pair_raises_the_pairs_error(
    row_env: NS, monkeypatch
) -> None:
    # The erasure read before the audit fails too: the error raised is still the pair's.
    row_env.peers.append(
        _peer_row("m3", "s3", "office_town", '"Office is in Lyon"') | {"similarity": 0.7}
    )
    row_env.heads["m3"] = _mem(
        "m3", session_id="s3", memory_key="office_town", content_sha256="sha-m3"
    )
    row_env.asserted["m3"] = _PEER_AT
    row_env.answer = _answer(
        _entry("p1", "contradiction", 0.95), _entry("p2", "contradiction", 0.95)
    )
    failed = False

    async def flag(org: str, row: Any, peer: Any) -> bool:
        nonlocal failed
        if peer.memory_id == "m3":
            failed = True
            raise RuntimeError("ClickHouse went away")
        return _record_first_flag(row_env, row, peer)

    async def under_erasure(org: str, **kw: Any) -> bool:
        if failed:
            raise ConnectionError("erasure read failed")
        return False

    monkeypatch.setattr(resolver, "_flag", flag)
    monkeypatch.setattr(queue, "under_erasure", under_erasure)
    with pytest.raises(RuntimeError, match="ClickHouse went away"):
        await _resolve()


@pytest.mark.parametrize("peer_at", [_ROW_AT, _ROW_AT + 10**9])
async def test_an_update_whose_peer_was_not_asserted_first_is_flagged(
    row_env: NS, peer_at: int
) -> None:
    # Asserted at the same ns as the judged row, or later: no order, so no retire.
    row_env.asserted["m2"] = peer_at
    counts = await _resolve()
    assert row_env.acted == [(cr.FLAG, "m1", "m2")]
    assert counts.flagged == 1 and counts.retired == 0
    assert row_env.audits[0][0]["action"] == cr.FLAG


@pytest.mark.parametrize("policy", ["auto_reinforce", "newest_wins"])
async def test_a_sure_update_from_a_lower_standing_source_is_flagged_not_retired(
    row_env: NS, monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    # The judged row came from a tool result; the row it would retire was asserted.
    recorded: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        recorded.append((event_type, kw["subject"]))
        return "h"

    monkeypatch.setattr("server.observability.audit.emit", emit)
    row_env.mem.source_class = "external"
    row_env.heads["m2"].source_class = "asserted"
    counts = await _resolve(policy)
    assert row_env.acted == [(cr.FLAG, "m1", "m2")]
    assert (counts.retired, counts.flagged) == (0, 1)
    (pair,) = row_env.audits[0]
    assert (pair["peer_id"], pair["action"], pair["verdict"]) == ("m2", cr.FLAG, "update")
    assert pair["reason"] == "lower_standing_successor"
    ((event, subject),) = recorded
    assert event == "memory.auto_supersede_refused"
    assert (subject["reason"], subject["path"]) == ("lower_standing_successor", "conflict_resolver")
    assert subject["kept"] == [
        {
            "memory_id": "m2",
            "memory_key": "office_city",
            "agent": "a",
            "user_id": "u",
            "session_id": "s2",
            "successor": "m1",
            "successor_key": "office_city",
        }
    ]


@pytest.mark.parametrize(
    ("judged", "peer"), [("asserted", "external"), ("extracted", "extracted"), ("external", "")]
)
async def test_a_sure_update_of_equal_or_higher_standing_retires_as_before(
    row_env: NS, judged: str, peer: str
) -> None:
    row_env.mem.source_class = judged
    row_env.heads["m2"].source_class = peer
    counts = await _resolve()
    assert row_env.acted == [(cr.RETIRE, "m1", "m2")] and counts.retired == 1
    (pair,) = row_env.audits[0]
    assert pair["action"] == cr.RETIRE and "reason" not in pair


def _pair_values(row_env: NS, new: str, peer: str) -> None:
    row_env.mem.value, row_env.mem.value_text = new, json.dumps(new)
    row_env.peers[0]["value"] = json.dumps(peer)
    row_env.heads["m2"].value = peer
    row_env.heads["m2"].value_text = json.dumps(peer)


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("fact", "should_clear"),
    [
        ("The maximum retry count for the sync service is 40 attempts per batch.", False),
        (
            "The maximum retry count for the sync service changed from 12 to 40 attempts per batch. The new limit is 40 attempts.",
            False,
        ),
        ("The wait between retries for the sync service is 30 seconds per batch.", True),
        (
            "The maximum retry count for the shipping service changed from 20 to 40 attempts per batch.",
            True,
        ),
        (
            "The maximum retry count for the shipping service changed from 20 to 40 attempts per batch. The new limit is 40 attempts.",
            True,
        ),
        (
            "The maximum retry count for the sync service changed on server 1 from 12 to 40 attempts per batch.",
            True,
        ),
        (
            "The maximum retry count for the sync service is 12 attempts per batch. Each retry waits 30 seconds.",
            True,
        ),
    ],
)
async def test_a_model_cannot_clear_a_change_to_the_same_limit_as_an_elaboration(
    row_env: NS, fact: str, should_clear: bool, reverse: bool
) -> None:
    old = "The maximum retry count for the sync service is 12 attempts per batch."
    new, peer = (old, fact) if reverse else (fact, old)
    _pair_values(row_env, new, peer)
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "elaboration", 1.0))
    counts = await _resolve("manual_review")
    if should_clear:
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    else:
        assert not row_env.acted and counts.skipped_no_action == 1
        (entry,) = row_env.audits[0]
        assert entry["action"] == cr.NOTHING and entry["reason"] == "different_values"
        assert entry["memory_sha256"] and entry["peer_sha256"]
        assert fact not in json.dumps(entry)


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("old", "fact", "keeps_flag"),
    [
        (
            "The temperature at station 5 is -12 degrees. The sensor is active.",
            "The temperature at station 5 is 12 degrees. The sensor is active.",
            True,
        ),
        (
            "The release owner changed from Sam to Pat in London.",
            "The release owner changed from Sam to Kim in London.",
            True,
        ),
        (
            "The retry limit is 40. This applies to billing.",
            "The retry limit is 12. This applies to billing.",
            True,
        ),
        (
            "The retry limit is 40 attempts, up from 12 attempts for billing.",
            "The retry limit is 18 attempts, up from 12 attempts for billing.",
            True,
        ),
        (
            "The retry limit changed from 12 for the billing service to 40.",
            "The retry limit changed from 12 for the billing service to 60.",
            True,
        ),
        (
            "The retry limit is 40 instead of 12 for the billing service.",
            "The retry limit is 20 instead of 12 for the billing service.",
            True,
        ),
        (
            "The retry limit is 40. This applies to billing.",
            "The retry limit is 12. This applies to shipping.",
            False,
        ),
        (
            "The retry limit is 40 attempts, up from 12 attempts for billing.",
            "The retry limit is 18 attempts, up from 12 attempts for shipping.",
            False,
        ),
        (
            "The owner of the Atlas billing integration is Riley on the payments team.",
            "The owner of the Atlas billing integration changed from Riley to Morgan on the payments team.",
            True,
        ),
        (
            "The current lead of the Sol reporting team is Taylor.",
            "The current lead of the Sol reporting team is now Dana, who took over from Taylor.",
            True,
        ),
        (
            "The current office of the Atlas design team is now Rome. It moved from Paris.",
            "The current office of the Atlas design team is Paris.",
            True,
        ),
        (
            "The owner of the Atlas billing integration changed from Riley to Morgan on the payments team.",
            "The owner of the Atlas billing integration is Riley on the payments team.",
            True,
        ),
        (
            "The owner of the Atlas billing integration is Riley on the payments team again.",
            "The owner of the Atlas billing integration changed from Riley to Morgan on the payments team.",
            True,
        ),
        (
            "The endpoint for the billing API is /v1/objects.",
            "The endpoint for the billing API is /v2/objects.",
            True,
        ),
        (
            "The endpoint for the billing API is /v1/objects.",
            "The endpoint for the billing API is /v1/invoices.",
            True,
        ),
        (
            "The endpoint for the billing API is /v1/objects.",
            "The endpoint for the shipping API is /v2/objects.",
            False,
        ),
        (
            "The timeout is 12 seconds for the billing service.",
            "The timeout is 40 seconds for the billing service.",
            True,
        ),
        ("The timeout is 1.2 ms.", "The timeout is 12 ms.", True),
        ("The timeout is 1.2ms.", "The timeout is 12ms.", True),
        ("The timeout is 1.20 ms.", "The timeout is 1.2 ms.", False),
        ("The timeout is 1.2ms.", "The latency is 12ms.", False),
        (
            "The timeout is 1 ms. The retry delay is 1.2 ms.",
            "The timeout is 1.0ms. The retry delay is 12 ms.",
            True,
        ),
        (
            "The timeout is 1 ms. The retry delay is 12 ms.",
            "The timeout is 1.0ms. The retry delay is 12 seconds.",
            True,
        ),
        (
            "The timeout is 1 ms. The retry delay is 12 ms.",
            "The timeout is 1.0ms. The retry delay changed from 12 ms to 40 seconds.",
            True,
        ),
        (
            "The timeout is 1 ms. The retry rate is 12 ms per MB.",
            "The timeout is 1.0ms. The retry rate is 12 ms per Mb.",
            True,
        ),
        (
            "The timeout is 1 ms. The retry interval is 1.2 ms.",
            "The timeout is 1.0ms. The retry interval is 12 ms.",
            True,
        ),
        (
            "The timeout is 1 ms. The retry delay is 12 ms for billing.",
            "The timeout is 1.0ms. The retry delay is 12 seconds for shipping.",
            False,
        ),
        (
            "The timeout is 1 ms. The retry delay is 12 ms for billing.",
            "The timeout is 1.0ms. The retry delay changed from 12 ms to 40 seconds for shipping.",
            False,
        ),
        (
            "The timeout is 1 ms. The retry delay is 12 ms.",
            "The timeout is 1.0ms. The retry interval is 12 seconds.",
            False,
        ),
        (
            "The timeout is 1 ms. The retry delay is 12 ms.",
            "The timeout is 1.0ms. The retry delay is 12.0ms.",
            False,
        ),
        ("The retry interval is 1.2 ms.", "The retry interval is 12 ms.", True),
        (
            "The timeout is 1 ms. The retry delay is 1.2 ms for billing.",
            "The timeout is 1.0ms. The retry delay is 12 ms for shipping.",
            False,
        ),
        (
            "The timeout is 5.0ms on Monday.\nThe policy is on.",
            "The timeout is 5ms on Monday.\nThe policy is off.",
            True,
        ),
        (
            "The timeout is 5.0 ms on Monday.\nThe policy is on.",
            "The timeout is 5 ms on Monday.\nThe policy is off.",
            True,
        ),
        (
            "The timeout is 5.0 ms on Monday.\nThe policy is on.",
            "The timeout is 5 ms on Friday.\nThe policy is off.",
            False,
        ),
        (
            "The timeout is 5.0 ms. The new policy is on.",
            "The timeout is 5 ms. The old policy is off.",
            False,
        ),
        (
            "The retry limit is 12 for billing. Check the guide.",
            "The retry limit is 40 for billing. Check the guide.",
            True,
        ),
        (
            "The retry limit is 12 for billing. Check the guide.",
            "The retry limit is 40 for shipping. Check the guide.",
            False,
        ),
        (
            "The endpoint for the billing API is /v1/objects.",
            "The endpoint for the billing API is /v1/objects. Use it for invoices.",
            False,
        ),
    ],
)
async def test_an_unrelated_verdict_cannot_clear_changes_to_the_same_attribute(
    row_env: NS, old: str, fact: str, keeps_flag: bool, reverse: bool
) -> None:
    new, peer = (old, fact) if reverse else (fact, old)
    _pair_values(row_env, new, peer)
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    counts = await _resolve("manual_review")
    if keeps_flag:
        assert not row_env.acted and counts.skipped_no_action == 1
        assert row_env.audits[0][0]["reason"] == "different_values"
    else:
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("verdict", ["unrelated", "update"])
@pytest.mark.parametrize(
    "unit,qualifier",
    [
        ("ms", "in production"),
        (" ms", "in production"),
        ("ms", "on server 1"),
        ("ms", "at station 1"),
        ("ms", "in staging for billing"),
        (" s", "in production"),
        (" min", "in production"),
        (" %", "in production"),
        (" ms", "at station 1"),
        ("ms", "at sensor 2"),
        (" ms", "on server 1"),
        ("s", "during import"),
        ("s", "after startup"),
        ("s", "before shutdown"),
        ("ms", "until midnight"),
        ("ms", "with retries"),
    ],
)
@pytest.mark.parametrize(
    "change",
    [
        "changed from 12{unit} to 40{unit}",
        "was 12{unit}, now 40{unit}",
        "went from 12{unit} to 40{unit}",
        "used to be 12{unit}. It is now 40{unit}",
        "is 40{unit}, up from 12{unit}",
        "is 40{unit}, previously 12{unit}",
    ],
)
async def test_a_qualifier_after_the_new_reading_is_not_a_unit(
    row_env: NS, reverse: bool, linked: bool, verdict: str, unit: str, qualifier: str, change: str
) -> None:
    first = f"The retry delay is 40{unit} {qualifier}."
    second = f"The retry delay {change.format(unit=unit)} {qualifier}."
    _pair_values(row_env, *((first, second) if reverse else (second, first)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    counts = await _resolve("newest_wins")
    assert not counts.retired
    # In “40s, previously 12s before shutdown” the time can describe
    # the old delay alone. A review must settle which one it qualifies.
    if change.startswith("is ") and qualifier in {
        "during import",
        "after startup",
        "before shutdown",
        "until midnight",
    }:
        assert row_env.acted == ([(cr.FLAG, "m1", "m2")] if verdict == "update" else [])
        assert row_env.audits[0][0]["reason"] == "different_targets"
    else:
        assert row_env.acted == (
            [(cr.CLEAR, "m1", "m2")] if linked and verdict == "unrelated" else []
        )


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("The billing gate is on.", "The shipping gate is off."),
        ("The gate is on in production.", "The gate is off in staging."),
        ("Check the billing gate.", "Check the shipping gate."),
    ],
)
async def test_two_previous_amounts_do_not_authorize_retirement(
    row_env: NS, reverse: bool, first: str, second: str
) -> None:
    a = f"The retry delay changed from 3ms to 2ms. {first}"
    b = f"The retry delay changed from 4ms to 2ms. {second}"
    _pair_values(row_env, *((b, a) if reverse else (a, b)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "update", 1.0))
    counts = await _resolve("newest_wins")
    assert not counts.retired and not row_env.acted
    assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "intro", ["", "The timeout is 1 ms. ", "The timeout is 1 ms, down from 2 ms. "]
)
@pytest.mark.parametrize(
    "scope",
    [
        "at station 1.",
        "at station 1. The gate is open.",
        "at station 1 for billing.",
        "at station 1 for billing. It handles invoices.",
        "in production for billing.",
        "in production for billing. The gate is open.",
    ],
)
@pytest.mark.parametrize(
    ("peer", "current", "reason"),
    [
        ("40 ms", "40 ms", "same_current_value"),
        ("12 ms", "40 seconds", "different_values"),
        ("40 seconds", "40 seconds", "different_values"),
    ],
)
async def test_a_qualified_history_between_sentences_cannot_retire_the_peer(
    row_env: NS, reverse: bool, intro: str, scope: str, peer: str, current: str, reason: str
) -> None:
    first = f"{intro}The retry delay is {peer} {scope}"
    second = f"{intro}The retry delay is {current}, up from 12 ms {scope}"
    _pair_values(row_env, *((first, second) if reverse else (second, first)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "update", 1.0))
    counts = await _resolve("newest_wins")
    assert not counts.retired and not row_env.acted
    assert row_env.audits[0][0]["reason"] == reason


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("verdict", ["unrelated", "update"])
@pytest.mark.parametrize(
    ("prior", "current"),
    [("12ms", "40 seconds"), ("12MB", "40GB"), ("12MB/s", "40Mb/s"), ("12.5mg", "40 kg")],
)
@pytest.mark.parametrize("side", ["prior", "current"])
@pytest.mark.parametrize(
    "change",
    [
        "changed from {prior} to {current}",
        "was {prior}, now {current}",
        "is {current}, up from {prior}",
        "is {current} instead of {prior}",
    ],
)
@pytest.mark.parametrize("scope", ["for billing", "in production", "at station 1"])
async def test_a_change_of_unit_needs_review_before_replacing_either_measurement(
    row_env: NS,
    reverse: bool,
    linked: bool,
    verdict: str,
    prior: str,
    current: str,
    side: str,
    change: str,
    scope: str,
) -> None:
    first = f"The limit is {prior if side == 'prior' else current} {scope}."
    second = "The limit " + change.format(prior=prior, current=current) + f" {scope}."
    _pair_values(row_env, *((first, second) if reverse else (second, first)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    counts = await _resolve("newest_wins")
    assert not counts.retired
    assert row_env.acted == ([] if linked else [(cr.FLAG, "m1", "m2")])
    assert row_env.audits[0][0]["reason"] == "different_values"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("verdict", ["unrelated", "update"])
@pytest.mark.parametrize(
    "first,second",
    [
        (
            "The retry delay changed from 12 ms to 40 ms.",
            "The retry delay changed from 12 ms to 41 seconds.",
        ),
        ("The retry delay is 40 ms.", "The retry delay changed from 12 ms to 41 seconds."),
        (
            "The retry delay changed from 12 ms to 40 seconds.",
            "The retry delay changed from 12 ms to 41 minutes.",
        ),
        ("The retry delay was 12 ms, now 40 ms.", "The retry delay was 12 ms, now 41 seconds."),
        (
            "The retry delay is 40 ms, up from 12 ms.",
            "The retry delay is 41 seconds, up from 12 ms.",
        ),
        (
            "The retry delay changed from 12 ms to 40 ms for billing.",
            "The retry delay changed from 12 ms to 41 seconds for billing.",
        ),
        (
            "The retry delay for billing changed from 12 to 40 ms.",
            "The retry delay for billing changed from 12 to 60 seconds.",
        ),
        (
            "The timeout on server 1 changed from 12 to 40 ms.",
            "The timeout on server 1 changed from 12 to 60 seconds.",
        ),
        ("The retry delay went from 12 to 40 ms.", "The retry delay went from 12 to 60 seconds."),
        (
            "The retry delay for billing rose from 12 to 40 ms.",
            "The retry delay for billing rose from 12 to 60 seconds.",
        ),
        (
            "The request timeout moved from 12 to 40 ms.",
            "The request timeout moved from 12 to 60 seconds.",
        ),
        ("The transfer limit changed from 10 MB to 100 MB.", "The transfer limit is 100 GB."),
        (
            "The retry limit changed from 5 attempts/day to 12 attempts/day.",
            "The retry limit is 12 attempts/hour.",
        ),
        ("The timeout was 10 ms, now 20 ms.", "The timeout is 20 seconds."),
        ("The delay is 20ms, up from 10ms.", "The delay is 30s."),
        ("The transfer limit changed from 10 to 100 MB.", "The transfer limit is 100 GB."),
        (
            "The limit changed from 10 to 12. The latency is 12 ms.",
            "The limit is 12. The latency is 12 seconds.",
        ),
    ],
)
async def test_a_change_does_not_erase_different_current_units(
    row_env: NS, reverse: bool, linked: bool, verdict: str, first: str, second: str
) -> None:
    _pair_values(row_env, *((first, second) if reverse else (second, first)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    counts = await _resolve("newest_wins")
    assert not counts.retired
    assert row_env.acted == ([] if linked else [(cr.FLAG, "m1", "m2")])
    assert row_env.audits[0][0]["reason"] == "different_values"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("first,second", [("on", "off"), ("5 seconds", "7 seconds")])
async def test_a_dispute_after_the_service_name_survives_a_restatement(
    row_env: NS, reverse: bool, first: str, second: str, linked: bool
) -> None:
    prefix = ". This applies to billing.\nThe timer is "
    saved = "The retry limit is 40" + prefix + first + "."
    change = "The retry limit changed from 12 to 40" + prefix + second + "."
    _pair_values(row_env, *((change, saved) if reverse else (saved, change)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated" if linked else "contradiction", 1.0))
    await _resolve("manual_review")
    assert row_env.acted == ([] if linked else [(cr.FLAG, "m1", "m2")])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "verdict,policy", [("update", "newest_wins"), ("contradiction", "manual_review")]
)
@pytest.mark.parametrize(
    "first,second",
    [
        (
            "The retry limit is 40, up from 12 in Asia.",
            "The retry limit is 40, up from 12 in Europe.",
        ),
        ("The retry limit is 40 in Asia.", "The retry limit is 50 in Europe."),
        (
            "The timeout is 5ms on Monday.\nThe policy is on.",
            "The timeout is 5.0ms on Monday.\nThe policy is off.",
        ),
        (
            "The timeout is 5ms on Monday.\nThe transfer limit is 1MB.",
            "The timeout is 5.0ms on Monday.\nThe transfer limit is 1Mb.",
        ),
    ],
)
async def test_a_region_or_another_line_can_disagree_beside_a_matching_measurement(
    row_env: NS, reverse: bool, first: str, second: str, policy: str, verdict: str
) -> None:
    _pair_values(row_env, *((second, first) if reverse else (first, second)))
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    counts = await _resolve(policy)
    assert not counts.retired
    if policy == "manual_review":
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("left", "right", "reason"),
    [
        (
            "The delay for billing is 1 ms.",
            "The delay for billing is 1.0 ms.",
            "same_current_value",
        ),
        (
            "The timeout on server 1 is 1 ms.",
            "The timeout on server 1 is 1.0 ms.",
            "same_current_value",
        ),
        ("The request timeout is 1 ms.", "The request timeout is 1.0ms.", "same_current_value"),
        ("The request timeout is 1 ms.", "The request timeout is 1.0 ms.", "same_current_value"),
        ("The transfer limit is 12 MB.", "The transfer limit is 14 Mb.", "different_values"),
        ("The pump rate is 12 rpm.", "The pump rate is 14 gpm.", "different_values"),
        ("The request timeout is 12 ms.", "The request timeout is 12 s.", "different_values"),
        ("The service fee is 12%.", "The service fee is 12.", "different_values"),
        ("The power limit is 12 MW.", "The power limit is 14 mW.", "different_values"),
        ("The timeout is 01ms.", "The timeout is 1ms.", "same_current_value"),
        ("The pump rate is 12rpm.", "The pump rate is 14gpm.", "different_values"),
        ("The transfer limit is 12MB.", "The transfer limit is 14Mb.", "different_values"),
        ("The latency is 1ms per MB.", "The latency is 1.0ms per Mb.", "different_values"),
        (
            "The retry limit is 40 MB. Record daily.",
            "The retry limit changed from 15 Mb to 40 Mb. Record daily.",
            "different_values",
        ),
        (
            "The latency is 5 ms per 100 MB. Record daily.",
            "The latency is 6 ms per 100 Mb. Record daily.",
            "different_values",
        ),
        (
            "The retry limit is 15 MB.",
            "The retry limit changed from 15 Mb to 40 Mb.",
            "different_values",
        ),
        (
            "The service timeout is 15 seconds.",
            "The service interval is 30 seconds.",
            "different_targets",
        ),
        (
            "The power limit is 12 MW. Record daily.",
            "The power limit is 14 mW. Record daily.",
            "different_values",
        ),
        ("The latency is -5 s/MB.", "The latency is 5 s/Mb.", "different_values"),
        (
            "The temperature is 12 °C. Record daily.",
            "The temperature is 12 °F. Record daily.",
            "different_values",
        ),
        ("The latency is 1ms per MB.", "The latency is 1ms per Mb.", "different_values"),
        ("The latency is 1ms per 100 MB.", "The latency is 2ms per 100 Mb.", "different_values"),
        ("The latency is 1 ms per 100 MB.", "The latency is 2 ms per 100 Mb.", "different_values"),
        (
            "The latency is 1ms per 100 MB per box.",
            "The latency is 2ms per 100 Mb per box.",
            "different_values",
        ),
        (
            "The timeout is 5ms on Monday.\nThe policy is on.",
            "The timeout is 5.0ms on Monday.\nThe policy is off.",
            "different_targets",
        ),
        (
            "The timeout is 5 ms on Monday.\nThe policy is on.",
            "The timeout is 5.0 ms on Monday.\nThe policy is off.",
            "different_targets",
        ),
        ("The download speed is 12MB/s.", "The upload speed is 14MB/s.", "different_targets"),
        ("Flight 12A departs from London.", "Flight 12B departs from London.", "different_targets"),
        (
            "The temperature at station 12A is 15°C.",
            "The temperature at station 12B is 16°C.",
            "different_targets",
        ),
    ],
)
async def test_an_update_verdict_needs_a_comparable_compact_measurement(
    row_env: NS,
    reverse: bool,
    left: str,
    right: str,
    reason: str,
) -> None:
    _pair_values(row_env, *((left, right) if reverse else (right, left)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "update", 1.0))
    counts = await _resolve("newest_wins")
    assert not counts.retired and not row_env.acted
    assert row_env.audits[0][0]["reason"] == reason


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("verdict", ["unrelated", "update"])
@pytest.mark.parametrize(
    "left,right,disputed",
    [
        (
            "The retry delay changed from 12 ms to 40 seconds on server 1.",
            "The retry delay is 40 seconds on server 2.",
            False,
        ),
        (
            "The retry delay changed from 12 ms to 40 seconds on server 1.",
            "The retry delay is 40 seconds on server 1.",
            True,
        ),
        (
            "The retry delay changed from 12 ms to 40 seconds in production.",
            "The retry delay is 40 seconds in staging.",
            False,
        ),
        (
            "The retry delay changed from 12 ms to 40 seconds in production.",
            "The retry delay is 40 seconds in production.",
            True,
        ),
        (
            "The retry delay was 12ms, now 40 seconds in production.",
            "The retry delay changed from 12ms to 50 seconds in staging.",
            False,
        ),
        (
            "The retry delay was 12ms, now 40 seconds in production.",
            "The retry delay changed from 12ms to 50 seconds in production.",
            True,
        ),
        (
            "The retry delay is 2 ms for MB records.",
            "The retry delay changed from 1 s for MB records to 1 ms.",
            True,
        ),
        (
            "The retry delay is 2 ms for MB records.",
            "The retry delay changed from 1 s for billing to 1 ms.",
            False,
        ),
        (
            "The retry delay is 1 ms for MB records.",
            "The retry delay changed from 2 ms to 1 ms for Mb records.",
            True,
        ),
        (
            "The retry delay was 2ms, now 1ms for MB records.",
            "The retry delay was 3ms, now 4ms for Mb records.",
            True,
        ),
        (
            "The retry delay was 2 ms, now 1 ms. This applies to MB records.",
            "The retry delay was 3 ms, now 4 ms. This applies to Mb records.",
            True,
        ),
        (
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in MB.",
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in MB.",
            "The timeout is 1.0 ms. The delay is 5 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The timeout is 1 ms. The delay is 5 ms. Measure transfer sizes in MB.",
            "The timeout is 1.0 ms. The delay is 5.0 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The retry delay is 14 ms for version 2 in MB mode.",
            "The retry delay is 12 ms for version 2 in Mb mode.",
            True,
        ),
        (
            "The timeout is 1 ms. Measure transfer sizes in MB.",
            "The timeout is 1.0 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The timeout is 1 ms. Measure transfer sizes in MB.",
            "The timeout is 1 ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The retry delay is 12ms. Measure transfer sizes in MB.",
            "The retry delay is 14ms. Measure transfer sizes in Mb.",
            True,
        ),
        (
            "The retry delay is 12 ms for MB records.",
            "The retry delay is 14 ms for Mb records.",
            True,
        ),
        ("The upload payload is 12 MB.", "The download payload is 12 Mb.", False),
        ("The upload payload is 12 MB.", "The upload payload is 12 Mb.", True),
        (
            "The upload payload is 12MB in staging.",
            "The upload payload is 14Mb in production.",
            False,
        ),
        ("The upload payload is 12MB in staging.", "The upload payload is 14Mb in staging.", True),
    ],
)
async def test_a_unit_difference_only_flags_the_same_property_and_scope(
    row_env: NS, reverse: bool, linked: bool, verdict: str, left: str, right: str, disputed: bool
) -> None:
    _pair_values(row_env, *((left, right) if reverse else (right, left)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    counts = await _resolve("newest_wins")
    assert not counts.retired
    if disputed:
        assert row_env.acted == ([] if linked else [(cr.FLAG, "m1", "m2")])
    elif linked and verdict == "unrelated":
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    else:
        assert not row_env.acted


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("verdict", ["unrelated", "update"])
@pytest.mark.parametrize(
    "left,right",
    [
        (
            "The temperature is 3 degrees at station 1, global retry limit 2.",
            "The temperature is 3 degrees at station 2, global retry limit 4.",
        ),
        (
            "The current temperature is 4 at station 1 with 2 retries.",
            "The current temperature is 4 at station 2 with 4 retries.",
        ),
        (
            "The global retry limit is 12 and the temperature is 5 degrees at station 1.",
            "The global retry limit is 40 and the temperature is 5 degrees at station 2.",
        ),
        (
            "The temperature at station 1 is 5 degrees but the global retry limit is 12.",
            "The temperature at station 2 is 5 degrees but the global retry limit is 40.",
        ),
        (
            "The gate is off but the temperature is 5 degrees at station 1.",
            "The gate is on but the temperature is 5 degrees at station 2.",
        ),
    ],
)
async def test_a_location_does_not_settle_a_second_claim(
    row_env: NS, reverse: bool, verdict: str, left: str, right: str
) -> None:
    row_env.mem.conflict_with = ["m2"]
    _pair_values(row_env, *((left, right) if reverse else (right, left)))
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    counts = await _resolve("newest_wins")
    assert not counts.retired and not counts.cleared
    assert row_env.acted == ([(cr.FLAG, "m1", "m2")] if verdict == "update" else [])
    assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "other",
    ["The limit is 40 seconds for shipping.", "The delay is 40 seconds for billing."],
)
async def test_a_change_of_unit_leaves_other_properties_and_services_alone(
    row_env: NS, reverse: bool, other: str
) -> None:
    change = "The limit changed from 12ms to 40 seconds for billing."
    _pair_values(row_env, *((change, other) if reverse else (other, change)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("newest_wins")
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")]


@pytest.mark.parametrize(
    ("left", "right", "different"),
    [
        ("The request count is 20 requests.", "The delay is 5 seconds.", True),
        ("The request count is 20 requests.", "The delay is 5ms.", True),
        ("The timeout is 5 seconds.", "The number of workers is 12 workers.", True),
        (
            "The gate is off and the retry count is 3 attempts.",
            "The gate is on and the retry delay is 5 seconds.",
            False,
        ),
        (
            "The connection limit is 10 and the retry count is 3 attempts.",
            "The connection limit is 20 and the retry delay is 5 seconds.",
            False,
        ),
        ("The retry count is 12 attempts.", "The retry count is 3 attempts.", False),
        ("The retry delay is 12 seconds.", "The retry delay is 30 minutes.", False),
        ("The number of seconds is 12 seconds.", "The delay is 40 seconds.", False),
        (
            "The number of attempts is 12 attempts. The delay is 5 seconds.",
            "The delay is 30 seconds.",
            False,
        ),
        ("The retry count changed from 12 to 40 attempts.", "The timeout is 30 seconds.", False),
        ("The maximum number of retries is 2.", "The delay is 30 seconds.", False),
        ("The maximum wait is 3 attempts.", "The request count is 5 requests.", False),
    ],
)
def test_different_measures_require_two_distinct_properties_and_units(
    left: str, right: str, different: bool
) -> None:
    assert cr.different_measures(left, right) is different
    assert cr.different_measures(right, left) is different


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("low", [4, 40])
async def test_an_equivalent_reading_cannot_hide_inverted_bounds(
    row_env: NS, reverse: bool, linked: bool, low: int
) -> None:
    minimum = f"The timeout is 1 ms. The minimum delay is {low} ms."
    maximum = "The timeout is 1.0 ms. The maximum delay is 12 ms."
    _pair_values(row_env, *((minimum, maximum) if reverse else (maximum, minimum)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("newest_wins")
    if low > 12:
        assert row_env.acted == ([] if linked else [(cr.FLAG, "m1", "m2")])
        assert row_env.audits[0][0]["reason"] == "inverted_bounds"
    else:
        assert row_env.acted == ([(cr.CLEAR, "m1", "m2")] if linked else [])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("case", ["inverted", "allowed", "cross", "weak", "valid"])
async def test_only_unsettled_inverted_bounds_can_override_a_clear_verdict(
    row_env: NS, reverse: bool, case: str
) -> None:
    low = "4" if case == "valid" else "6"
    a = f"The minimum storage temperature is {low} degrees."
    b = "The maximum storage temperature is 5 degrees."
    if case == "cross":
        row_env.mem.user_id = row_env.heads["m2"].user_id = "-"
    row_env.mem.memory_key = "ranges/one"
    row_env.heads["m2"].memory_key = row_env.peers[0]["memory_key"] = "ranges/two"
    if case == "allowed":
        row_env.exceptions["ranges/two"] = ("", "")
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "unrelated", 0.92 if case == "weak" else 1.0))
    await _resolve("manual_review")
    if case == "inverted":
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]
        assert row_env.audits[0][0]["reason"] == "inverted_bounds"
    else:
        assert not row_env.acted


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("verdict", ["contradiction", "update", "unrelated"])
@pytest.mark.parametrize(
    "text",
    [
        "The temperature is 15 degrees at latitude {}45.",
        "The temperature at latitude {}45 is 12 degrees. The sensor is active.",
        "The temperature at station {}5 is 12 degrees. Check the guide.",
        "The temperature at station {}5 is 5 degrees, up from 4 degrees.",
        "Latitude is {}45, temperature is 15.",
        "The station ID is {}5, and the temperature is 14 degrees.",
        "Temperature: 14, station number: {}5",
        "The sensor identifier is {}5 and the pressure reads 1010.",
        "The temperature at latitude {}45 changed from 10 to 15 degrees.",
        '{{"latitude": {}45, "temperature": 15}}',
    ],
)
async def test_a_signed_latitude_changes_the_location_of_the_reading(
    row_env: NS, reverse: bool, verdict: str, text: str
) -> None:
    left = text.format("-" if text.startswith("{") else "−")
    right = text.format("").replace("changed from 10 to", "is")
    row_env.mem.conflict_with = ["m2"]
    _pair_values(row_env, *((left, right) if reverse else (right, left)))
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    if verdict == "unrelated":
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_locations"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("verdict", ["unrelated", "update", "contradiction"])
@pytest.mark.parametrize(
    ("left", "right"),
    [
        (
            "The temperature at latitude -45 is 15 degrees.",
            "The temperature at latitude 45 is now 15 degrees.",
        ),
        (
            "The temperature at latitude −45 is 15 degrees.",
            "The temperature at latitude 45 is 16 degrees.",
        ),
        (
            "The temperature at latitude -21.25 is -15 degrees.",
            "The temperature at latitude 21.25 is -16 degrees.",
        ),
        (
            "The temperature at station -45 changed from 9 to 10 degrees.",
            "The temperature at station 45 is 11 degrees.",
        ),
        ("Latitude: -45, temperature: 10", "Latitude: 45, temperature: 9"),
        (
            "The temperature reads 12 where longitude is 30.",
            "The temperature reads 14 where longitude is 32.",
        ),
        ('{"latitude": -45, "temperature": 15}', '{"latitude": 45, "temperature": 14}'),
        (
            '{"latitude": -45, "longitude": 5, "temperature": 15}',
            '{"temperature": 14, "longitude": -5, "latitude": -45}',
        ),
    ],
)
async def test_a_change_at_a_different_site_is_a_separate_reading(
    row_env: NS, reverse: bool, verdict: str, left: str, right: str
) -> None:
    row_env.mem.conflict_with = ["m2"]
    _pair_values(row_env, *((left, right) if reverse else (right, left)))
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    if verdict == "unrelated":
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_locations"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "subject", ["The meeting was", "Our meetings were", "The meeting used to be"]
)
@pytest.mark.parametrize("when", ["10:00", "09:00"])
async def test_an_earlier_meeting_time_does_not_name_a_second_site(
    row_env: NS, reverse: bool, subject: str, when: str
) -> None:
    changed = f"{subject} at 10:00 instead of 09:00 on Tuesday."
    note = f"{subject} at {when} on Tuesday."
    row_env.mem.conflict_with = ["m2"]
    _pair_values(row_env, *((note, changed) if reverse else (changed, note)))
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("newest_wins")
    if when == "10:00":
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_values"


@pytest.mark.parametrize(
    ("low", "high", "compatible"),
    [
        ("12ms", "14ms", True),
        ("12 ms", "14ms", True),
        ("14ms", "12 ms", False),
        ("12MB/s", "14MB/s", True),
        ("12MB", "14Mb", None),
        ("12 Degrees", "14 degrees", True),
        ("14 degrees", "12 Degrees", False),
        ("12 ms per MB", "14 ms per Mb", None),
        ("12rpm", "14gpm", None),
        ("2 per 100 clients", "3 per 1000 clients", None),
        ("2 per pool_2", "3 per pool_9", None),
        ("2 per 1,000 clients", "3 per 1000 Clients", True),
        ("2 per 100 MB", "3 per 100 Mb", None),
    ],
)
def test_compact_bounds_use_the_same_scale(low: str, high: str, compatible: bool | None) -> None:
    from server.memory.domain.conflicts import compatible_bounds

    a = f"The minimum limit is {low}."
    b = f"The maximum limit is {high}."
    assert compatible_bounds(a, b) is compatible
    assert compatible_bounds(b, a) is compatible


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("low", ["-5", "6"])
@pytest.mark.parametrize("predicate", ["is", "is now", "changed from 2 to"])
@pytest.mark.parametrize("verdict", ["update", "contradiction", "unrelated"])
@pytest.mark.parametrize("name", ["storage temperature", "Storage Temperature"])
async def test_compatible_bounds_do_not_conflict_and_inverted_bounds_need_review(
    row_env: NS, reverse: bool, low: str, verdict: str, predicate: str, name: str
) -> None:
    minimum = f"The minimum {name} {predicate} {low} degrees."
    maximum = "The maximum storage temperature is 5 degrees."
    row_env.mem.conflict_with = ["m2"]
    _pair_values(row_env, *((minimum, maximum) if reverse else (maximum, minimum)))
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    (entry,) = row_env.audits[0]
    if low == "6":
        assert entry["reason"] == "inverted_bounds"
        assert row_env.acted == ([] if verdict == "unrelated" else [(cr.FLAG, "m1", "m2")])
    else:
        if verdict != "unrelated":
            assert entry["reason"] == "compatible_bounds"
        assert row_env.acted == ([(cr.CLEAR, "m1", "m2")] if verdict == "unrelated" else [])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("verdict", "policy"),
    [("update", "newest_wins"), ("update", "manual_review"), ("contradiction", "manual_review")],
)
@pytest.mark.parametrize(
    ("old", "fact"),
    [
        (
            "The maximum retry count for the sync service is 12 attempts per batch.",
            "The wait between retries for the sync service is 30 seconds per batch.",
        ),
        (
            "The maximum retry count for the sync service is 12 attempts, up from 10.",
            "The maximum retry delay for the sync service is 30 seconds, up from 20.",
        ),
        (
            "The maximum retry count for the sync service changed from 10 to 12 attempts.",
            "The maximum retry delay for the sync service is now 30 seconds.",
        ),
    ],
)
async def test_a_count_and_a_duration_do_not_displace_each_other(
    row_env: NS,
    reverse: bool,
    verdict: str,
    policy: str,
    old: str,
    fact: str,
) -> None:
    new, peer = (old, fact) if reverse else (fact, old)
    _pair_values(row_env, new, peer)
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    counts = await _resolve(policy)
    assert not row_env.acted and counts.skipped_no_action == 1
    (entry,) = row_env.audits[0]
    assert entry["action"] == cr.NOTHING and entry["reason"] == "different_measures"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("first", "last"),
    [
        ("The release owner changed from Riley to Morgan.", "The release owner is Morgan."),
        ("The retry limit is 40, up from 12.", "The retry limit is 40."),
        ("The retry limit is 40. It was 12.", "The retry limit is 40."),
        (
            "The retry limit is now 40. It was 12.",
            "The retry limit is now 40. It was 20.",
        ),
        (
            "The timeout is 1 ms, down from 2 ms. The retry limit is now 40. It was 12.",
            "The timeout is 1 ms, down from 2 ms. The retry limit is now 40. It was 20.",
        ),
        (
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms in production. Reset the timer.",
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms, up from 12 ms in production. Reset the timer.",
        ),
        (
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms in production. Reset the timer.",
            "The timeout is 1 ms, down from 2 ms. The retry delay is 40 ms instead of 12 ms in production. Reset the timer.",
        ),
        (
            "The retry limit is 40 attempts per batch.",
            "The retry limit is 40 attempts per batch. It was 12 attempts per batch.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit is 40 attempts per batch for billing. It was 12 attempts per batch.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit is 40 attempts per batch for billing, up from 12 attempts per batch.",
        ),
        (
            "The retry limit is 40 requests per client each hour for billing.",
            "The retry limit is 40 requests per client each hour."
            " It was 12 requests per client each hour. This applies to billing.",
        ),
        (
            "The retry limit is 40 requests per client each hour for billing.",
            "The retry limit changed from 12 requests per client each hour for billing"
            " to 40 requests per client each hour for billing.",
        ),
        ("The retry limit was 12, now 40", "The retry limit is 40."),
        ("The lead is now Dana, who took over from Taylor.", "The lead is Dana."),
        ("The team lead is now Dana, previously Taylor.", "The team lead is Dana."),
        (
            "The lead for the reporting team is now Dana, previously Taylor.",
            "The lead for the reporting team is Dana.",
        ),
        (
            "The altitude went from 1000 ft to 1700 ft.",
            "The altitude went from 1100 ft to 1700 ft.",
        ),
        ("The route length went from 4 km to 8 km.", "The route length went from 5 km to 8 km."),
        (
            "The stopping distance moved from 2 km to 5 km.",
            "The stopping distance moved from 3 km to 5 km.",
        ),
        ("The gate is now open, previously closed.", "The gate is open."),
        ("The project lead is now Dana, formerly Lee.", "The project lead is Dana."),
        (
            "The altitude rose from 1200 ft to 1700 ft.",
            "The altitude rose from 1500 ft to 1700 ft.",
        ),
        ("The speed dropped from 1200 to 900.", "The speed dropped from 1500 to 900."),
        ("The temperature fell from 40 to 25.", "The temperature fell from 31 to 25."),
        ("The rent rose from 1000 to 1700.", "The rent rose from 1200 to 1700."),
        ("The delay is now 500 ms, previously 200 ms.", "The delay is 500 ms."),
        (
            "The meeting is at 10:00 on March 12.",
            "The meeting is at 10:00 on March 12 instead of 09:00.",
        ),
        (
            "The meeting is on March 18 at 09:00.",
            "The meeting is on March 18 at 09:00 instead of March 12.",
        ),
        (
            "The meeting is at 10:00 on Tuesday.",
            "The meeting is on Tuesday at 10:00 instead of 09:00.",
        ),
        (
            "The meeting is on Tuesday at 09:00.",
            "The meeting is at 09:00 on Tuesday instead of Monday.",
        ),
        (
            "The meeting is at 09:00 on March 18, 2025.",
            "The meeting is on March 18, 2025 at 09:00 instead of March 12, 2025.",
        ),
        (
            "The meeting is on March 12 at 10 am.",
            "The meeting is at 10 am on March 12 instead of 9 am.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is on Tuesday at 8 a.m. instead of Monday.",
        ),
        (
            "The meeting is at 8 a.m. on Tuesday.",
            "The meeting is on Tuesday at 8 a.m. instead of 7 a.m.",
        ),
        (
            "The meeting is at 9:00 p.m. on Tuesday.",
            "The meeting is on Tuesday at 9:00 p.m. instead of 8:00 p.m.",
        ),
        (
            "The delay is 2ms. The limit is 1/2 second.",
            "The delay is 2ms. The limit changed from 1/3 second to 1/2 second.",
        ),
        (
            "The delay is 2ms. The deadline is 3/12.",
            "The delay is 2ms. The deadline changed from 3/8 to 3/12.",
        ),
        (
            "The delay is 2ms. The deadline is 3/12.",
            "The delay is 2ms. The deadline is 3/12 instead of 3/8.",
        ),
        (
            "The delay is 2ms. The shutdown date is 3/12.",
            "The delay is 2ms. The shutdown date changed from 3/8 to 3/12.",
        ),
        (
            "The delay is 2ms. The shutdown date is 3/12.",
            "The delay is 2ms. The shutdown date is 3/12 instead of 3/8.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 A.M. on Tuesday instead of Monday.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 A.M. on Tuesday.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 a.m. on tuesday instead of Monday.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8AM on TUESDAY instead of MONDAY.",
        ),
        (
            "The limit changed from 20 to 40. The deadline is 3/12.",
            "The limit changed from 20 to 40. The deadline changed from 3/8 to 3/12.",
        ),
        (
            "The limit changed from 20 to 40. The deadline is 3/12.",
            "The limit changed from 20 to 40. The deadline is 3/12 instead of 3/8.",
        ),
        (
            "The delay is 2ms. The deadline is 2027-03-12.",
            "The delay is 2ms. The deadline is 2027-03-12 instead of 2027-03-11.",
        ),
        (
            "The deadline is 2027-03-12.",
            "The deadline is 2027-03-12 instead of 2027-03-11.",
        ),
        (
            "The limit changed from 20 to 40. The deadline is 3/12/2027.",
            "The limit changed from 20 to 40. The deadline changed from 3/8/2027 to 3/12/2027.",
        ),
        (
            "The meeting is on Tuesday at 10:00.",
            "The meeting is on Tuesday at 10:00 instead of 09:00.",
        ),
        (
            "The meeting is at 09:00 on Wednesday.",
            "The meeting is at 09:00 on Wednesday instead of Tuesday.",
        ),
        (
            "The meeting is at 09:00 on March 18, 2025.",
            "The meeting is at 09:00 on March 18, 2025 instead of March 12, 2025.",
        ),
        (
            "The meeting is on Friday at 10 am.",
            "The meeting is on Friday at 10 am instead of 9 am.",
        ),
        (
            "The meeting is on Wednesday, March 12 at 10:00.",
            "The meeting is on Wednesday, March 12 at 10:00 instead of 09:00.",
        ),
        (
            "The meeting is at 09:00 on 3/18/2025.",
            "The meeting is at 09:00 on 3/18/2025 instead of 3/12/2025.",
        ),
        (
            "The meeting is at 10:00 on 2025-04-12.",
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-12.",
        ),
        (
            "The meeting is at 10:00 on March 12.",
            "The meeting is now at 10:00 instead of 09:00 on March 12.",
        ),
        (
            "The meeting is at 10:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2025.",
        ),
        (
            "The meeting is at 10:00 on 12 March 2025.",
            "The meeting is now at 10:00 instead of 09:00 on 12 March 2025.",
        ),
        (
            "The limit is 1/3 second.",
            "The limit changed from 1/2 second to 1/3 second.",
        ),
        (
            "The limit is 4/5.",
            "The limit changed from 3/4 to 4/5.",
        ),
        (
            "The limit is -2/3s.",
            "The limit changed from -1/3s to -2/3s.",
        ),
        (
            "The retry limit is 40 for billing.",
            "The retry limit is 40 instead of 12 for billing.",
        ),
        ("The timeout is 200 ms.", "The timeout is 200 ms, up from 100 ms."),
        (
            "The retry limit is 40 for billing.",
            "The retry limit changed from 12 to 40. This applies to billing.",
        ),
        (
            "The retry limit is 40. This applies to billing.",
            "The retry limit changed from 12 to 40 for billing.",
        ),
        (
            "The retry limit is 40 for billing. Contact Pat.",
            "The retry limit changed from 12 to 40. This applies to billing. Contact Pat.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch to 40 attempts per batch."
            " This applies to billing.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit was 12 attempts per batch. It is now 40 attempts per batch for billing.",
        ),
        (
            "The retry limit is 40 attempts per batch. This applies to billing.",
            "The retry limit is 40 attempts per batch, up from 12 attempts per batch for billing.",
        ),
        (
            "The retry policy is off for billing.",
            "The retry policy was on. It is now off for billing.",
        ),
        (
            "The retry policy is disabled for billing.",
            "The retry policy was enabled for billing. It is now disabled for billing.",
        ),
        (
            "The retry policy is off for billing.",
            "The retry policy is off for billing. It was on for billing.",
        ),
        (
            "The retry limit is 40 attempts per batch for billing.",
            "The retry limit was 12 attempts per batch for billing, now 40 attempts per batch.",
        ),
        ("The retry policy is off for billing.", "The retry policy for billing was on, now off."),
        ("The retry policy for billing is off.", "The retry policy was on, now off for billing."),
        (
            "The retry policy for billing is currently off.",
            "The retry policy was on. It is now off for billing.",
        ),
        (
            "The retry policy is off. This applies to billing.",
            "The retry policy for billing was on, now off.",
        ),
        ("The current office is now Rome. It moved from Paris.", "The current office is Rome."),
        (
            "The temperature at station 1 is 5 degrees, up from 4 degrees.",
            "The temperature at station 1 is 5 degrees.",
        ),
        *[
            (template.format("is 2ms"), template.format("changed from 1ms to 2ms"))
            for template in [
                "The limit changed from 20 to 40. The delay {}. The gate is open.",
                "The delay {}. The limit changed from 20 to 40. The gate is open.",
                "The delay {}. The gate is open. The limit changed from 20 to 40.",
                "The gate is open. The delay {}. The limit changed from 20 to 40.",
            ]
        ],
        *[
            (f"The delay is 2ms. {tail}{left}", f"The delay {change}. {tail}{right}")
            for tail in [
                "The deadline changed from March 9 to March 12",
                "The retry count changed from 20 to 40",
                "The retry count changed from 20 to 40. The gate is open",
                "The response time changed from 5ms to 6ms",
            ]
            for change in ["is 2ms, up from 1ms", "changed from 1ms to 2ms"]
            for left, right in [(".", "."), (".", ""), ("", ".")]
        ],
    ],
)
async def test_a_restatement_of_the_current_claim_is_not_another_update(
    row_env: NS, reverse: bool, first: str, last: str
) -> None:
    new, peer = (last, first) if reverse else (first, last)
    _pair_values(row_env, new, peer)
    row_env.answer = _answer(_entry("p1", "update", 1.0))
    counts = await _resolve("newest_wins")
    assert not row_env.acted and counts.skipped_no_action == 1
    assert row_env.audits[0][0]["reason"] == "same_current_value"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("subject", "old", "current", "change"),
    [
        ("retry policy", "on", "off", "was on for billing, but is now off for billing"),
        ("retry policy", "on", "off", "is off for billing. It was on"),
        (
            "retry limit",
            "12 attempts per batch",
            "40 attempts per batch",
            "is 40 attempts per batch for billing. It was 12 attempts per batch for billing",
        ),
        ("retry policy", "on", "off", "was on for Billing, now off for billing"),
        ("retry policy", "on", "off", "was on for billing. It is now off for BILLING"),
        ("retry policy", "on", "off", "was on for Billing. It is now off"),
        ("retries", "on", "off", "were on for billing. They are now off for Billing"),
        (
            "retry limit",
            "12 attempts per batch",
            "40 attempts per batch",
            "changed from 12 attempts per batch for Billing to 40 attempts per batch for billing",
        ),
        (
            "retry limit",
            "12 attempts per batch",
            "40 attempts per batch",
            "changed from 12 attempts per batch to 40 attempts per batch for Billing",
        ),
        (
            "retry limit",
            "12 attempts per batch",
            "40 attempts per batch",
            "is 40 attempts per batch for BILLING. It was 12 attempts per batch for billing",
        ),
        (
            "retry limit",
            "12 attempts per batch",
            "40 attempts per batch",
            "changed from 12 attempts per batch to 40 attempts per batch. This applies to Billing",
        ),
        ("retry policy", "on", "off", "is off for billing instead of on"),
        (
            "retry limit",
            "12 attempts per batch",
            "40 attempts per batch",
            "is 40 attempts per batch for billing instead of 12 attempts per batch",
        ),
        ("retry policy", "on", "off", "was on for billing. Now it is off for billing"),
        ("retries", "on", "off", "were on for billing. They are now off for billing"),
        (
            "retry limit",
            "12 attempts per batch",
            "40 attempts per batch",
            "changed from 12 attempts per batch for billing to 40 attempts per batch",
        ),
        (
            "retry limit",
            "12 attempts per 1000 calls",
            "40 attempts per 1000 calls",
            "changed from 12 attempts per 1000 calls for billing to 40 attempts per 1000 calls."
            " This applies to billing",
        ),
    ],
)
@pytest.mark.parametrize("agrees", [True, False])
@pytest.mark.parametrize(
    "before, after",
    [
        ("", ""),
        ("", " Contact Pat."),
        ("Read the note. ", ""),
        ("Read the note. ", " Contact Pat."),
        ("", " Do not contact Pat."),
        ("", " Reset the counter before retrying."),
        ("", " Do not reset the counter before retrying."),
        ("", " Never reset the counters."),
        ("Never log an attempt. ", " Do not contact Pat."),
    ],
)
async def test_a_service_named_in_the_change_preserves_the_decision(
    row_env: NS,
    reverse: bool,
    subject: str,
    old: str,
    current: str,
    change: str,
    agrees: bool,
    before: str,
    after: str,
) -> None:
    verb = "are" if subject == "retries" else "is"
    first = f"{before}The {subject} {verb} {current if agrees else old} for billing.{after}"
    second = f"{before}The {subject} {change}.{after}"
    _pair_values(row_env, *((second, first) if reverse else (first, second)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "update" if agrees else "unrelated", 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted
    assert row_env.audits[0][0]["reason"] == (
        "same_current_value" if agrees else "different_values"
    )


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("verdict", ["update", "unrelated"])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The retry policy is on for billing.",
            "The retry policy was on for billing. It is now off for shipping.",
        ),
        (
            "In production for billing, the retry delay is 1ms. In production for shipping, the retry delay is 3ms.",
            "In production for billing, the retry delay is 2ms. In production for shipping, the retry delay is 3ms.",
        ),
        (
            "For billing in production, the retry delay is 1ms. For shipping in production, the retry delay is 3ms.",
            "For billing in production, the retry delay is 2ms. For shipping in production, the retry delay is 3ms.",
        ),
        (
            "For billing, the retry delay is 1ms in production. For shipping, the retry delay is 3ms in production.",
            "For billing, the retry delay is 2ms in production. For shipping, the retry delay is 3ms in production.",
        ),
        (
            "For billing, the retry delay is 1ms. For shipping, the retry delay is 3ms.",
            "For billing, the retry delay is 2ms. For shipping, the retry delay is 3ms.",
        ),
        (
            "On node 2 for billing, the retry delay is 1ms. For shipping on node 2, the retry delay is 3ms.",
            "On node 2 for billing, the retry delay is 2ms. For shipping on node 2, the retry delay is 3ms.",
        ),
        (
            "For billing, the retry delay was 4ms, now 1ms. The retry delay for shipping is 3ms.",
            "For billing, the retry delay was 4ms, now 2ms. The retry delay for shipping is 3ms.",
        ),
        (
            "At station 1 for billing, the retry delay changed from 4ms to 1ms. At station 1 for shipping, the retry delay is 3ms.",
            "At station 1 for billing, the retry delay changed from 4ms to 2ms. At station 1 for shipping, the retry delay is 3ms.",
        ),
        (
            "The retry delay in production for billing is 1ms. The retry delay in staging for billing is 3ms.",
            "The retry delay in production for billing is 2ms. The retry delay in staging for billing is 3ms.",
        ),
        (
            "The retry delay in production for billing changed from 4ms to 1ms. The retry delay in staging for billing is 3ms.",
            "The retry delay in production for billing changed from 4ms to 2ms. The retry delay in staging for billing is 3ms.",
        ),
        (
            "For billing in production, the retry delay is 1ms. For billing in staging, the retry delay is 3ms.",
            "For billing in production, the retry delay is 2ms. For billing in staging, the retry delay is 3ms.",
        ),
        (
            "In production for billing, the retry delay is 1ms. In staging for billing, the retry delay is 3ms.",
            "In production for billing, the retry delay is 2ms. In staging for billing, the retry delay is 3ms.",
        ),
        (
            "The retry delay on node 3 for the service is 1ms. The retry delay on node 4 for the service is 3ms.",
            "The retry delay on node 3 for the service is 2ms. The retry delay on node 4 for the service is 3ms.",
        ),
        (
            "The retry delay in prod.east for billing:api was 4ms, now 1ms. The retry delay in prod.west for billing:api is 3ms.",
            "The retry delay in prod.east for billing:api was 4ms, now 2ms. The retry delay in prod.west for billing:api is 3ms.",
        ),
        (
            "The retry delay is 1ms in production. This applies to billing. The retry policy is off in staging. It applies to billing.",
            "The retry delay is 2ms in production. This applies to billing. The retry policy is off in staging. It applies to billing.",
        ),
        (
            "The gate is off and the retry count is 3 attempts.",
            "The gate is on and the retry delay is 5 seconds.",
        ),
        (
            "The gate is off. The retry count is 3 attempts.",
            "The gate is on. The retry delay is 5 seconds.",
        ),
        (
            "The retry count is 3 attempts; the gate is off.",
            "The retry delay is 5 seconds; the gate is on.",
        ),
        (
            "The limit is 5, the retry count is 3 attempts.",
            "The limit is 10, the retry delay is 5 seconds.",
        ),
        (
            "The retry count is 3 attempts or the gate is off.",
            "The retry delay is 5 seconds or the gate is on.",
        ),
        (
            "The gate is off and the retry count is 3 attempts.",
            "The gate is on and the retry count is 5 attempts.",
        ),
        (
            "The gate is off. The delay is 3 ms.",
            "The gate is on. The delay is 5 attempts.",
        ),
        (
            "The gate is off. The retry count is 3 attempts.",
            "The gate is on.",
        ),
        (
            "The connection limit is 10 and the retry count is 3 attempts.",
            "The connection limit is 20 and the retry delay is 5 seconds.",
        ),
        (
            "The retry delay is 1ms in production. The retry delay is 3ms in staging.",
            "The retry delay is 2ms in production. The retry delay is 3ms in staging.",
        ),
        (
            "The retry delay changed from 4ms to 1ms at station 1. The retry delay is 3ms at station 2.",
            "The retry delay changed from 4ms to 2ms at station 1. The retry delay is 3ms at station 2.",
        ),
        (
            "The retry delay is 1ms on node 1. The retry policy is off on node 2.",
            "The retry delay is 2ms on node 1. The retry policy is off on node 2.",
        ),
        (
            "The retry delay in production is 1ms. The retry delay in staging is 3ms.",
            "The retry delay in production is 2ms. The retry delay in staging is 3ms.",
        ),
        (
            "The retry delay is 1ms in prod.east and the retry delay is 3ms in prod.west.",
            "The retry delay is 2ms in prod.east and the retry delay is 3ms in prod.west.",
        ),
        (
            "The retry delay in production changed from 4ms to 1ms. The retry delay in staging is 3ms.",
            "The retry delay in production changed from 4ms to 2ms. The retry delay in staging is 3ms.",
        ),
        (
            "In production, the retry delay is 1ms. In staging, the retry delay is 3ms.",
            "In production, the retry delay is 2ms. In staging, the retry delay is 3ms.",
        ),
        (
            "On node 1, the retry delay is 1ms. On node 2, the retry delay is 3ms.",
            "On node 1, the retry delay is 2ms. On node 2, the retry delay is 3ms.",
        ),
        (
            "The retry delay in prod.east changed from 4ms to 1ms. The retry delay in prod.west is 3ms.",
            "The retry delay in prod.east changed from 4ms to 2ms. The retry delay in prod.west is 3ms.",
        ),
        (
            "The timeout is 1 ms, down from 2 ms. The maximum retry count changed from 9 to 40 attempts per batch.",
            "The timeout is 1ms, down from 3ms. The maximum retry count changed from 12 to 40 attempts per batch. The new limit is 41 attempts.",
        ),
        (
            "The maximum retry count changed from 9 to 40 attempts per batch.",
            "The maximum retry count changed from 12 to 40 attempts per batch. The new limit is 41 attempts.",
        ),
        (
            "The maximum retry count changed from 9 to 40 attempts per batch.",
            "The maximum retry count changed from 12 to 40 attempts per batch. The new limit is 40 seconds.",
        ),
        (
            "The maximum retry count changed from 9 to 40 attempts per batch.",
            "The maximum retry count changed from 12 to 40 attempts per batch. The new limit is 40 attempts per user.",
        ),
        (
            "The maximum retry count changed from 9 to 40 attempts per batch.",
            "The maximum retry count changed from 12 to 40 attempts per batch. The new limit is 40 attempts for shipping.",
        ),
        (
            "The retry delay for billing is 1ms in production. The retry delay for billing is 3ms in staging.",
            "The retry delay for billing is 2ms in production. The retry delay for billing is 3ms in staging.",
        ),
        (
            "The retry delay for billing changed from 4ms to 1ms at station 1. The retry delay for billing is 3ms at station 2.",
            "The retry delay for billing changed from 4ms to 2ms at station 1. The retry delay for billing is 3ms at station 2.",
        ),
        (
            "The retry delay for billing is 1s, down from 4s on node 1. The retry delay for billing is 3s on node 2.",
            "The retry delay for billing is 2s, down from 4s on node 1. The retry delay for billing is 3s on node 2.",
        ),
        (
            "The retry delay for billing was 4 ms, now 1 ms in production. The retry delay for billing is 3 ms in staging.",
            "The retry delay for billing was 4 ms, now 2 ms in production. The retry delay for billing is 3 ms in staging.",
        ),
        (
            "The retry delay is 1ms in production for billing. The retry policy is off in staging for billing.",
            "The retry delay is 2ms in production for billing. The retry policy is off in staging for billing.",
        ),
        (
            "The retry delay is 1ms for billing in production. The retry policy is off in staging for billing.",
            "The retry delay is 2ms for billing in production. The retry policy is off in staging for billing.",
        ),
        (
            "The retry delay for billing is 1ms in production. The retry policy for billing is off in staging.",
            "The retry delay for billing is 2ms in production. The retry policy for billing is off in staging.",
        ),
        (
            "The retry delay is 1ms. This applies to billing. The retry policy is off. This applies to shipping.",
            "The retry delay is 2ms. This applies to billing. The retry policy is off. This applies to shipping.",
        ),
        (
            "The retry delay is 1ms in production for billing.api. The retry policy is off for billing.worker.",
            "The retry delay is 2ms in production for billing.api. The retry policy is off for billing.worker.",
        ),
        (
            "The retry delay is 1ms. It applies to billing.api. The retry policy is off. That applies to billing.worker.",
            "The retry delay is 2ms. It applies to billing.api. The retry policy is off. That applies to billing.worker.",
        ),
        (
            "The retry delay is 1ms in prod.east for billing/api. The retry policy is off for billing/worker.",
            "The retry delay is 2ms in prod.east for billing/api. The retry policy is off for billing/worker.",
        ),
        (
            "The retry delay is 1ms in production for billing. The retry policy is off for shipping.",
            "The retry delay is 2ms in production for billing. The retry policy is off for shipping.",
        ),
        (
            "The retry policy is on in production for billing.",
            "The retry policy was on in production for billing. It is now off in production for shipping.",
        ),
        (
            "The retry delay is 12 ms in production for billing. The retry policy is on in production for shipping.",
            "The retry delay is 40 ms, up from 12 ms in production for billing. The retry policy is on in production for shipping.",
        ),
        (
            "The retry policy is on for shipping.",
            "The retry policy was on for billing, but is now off for shipping.",
        ),
        (
            "The retry limit is 12 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch for billing to 40 attempts per batch for shipping.",
        ),
        (
            "The retry limit is 12 attempts per 1000 calls for shipping.",
            "The retry limit is 40 attempts per 1000 calls for shipping."
            " It was 12 attempts per 1000 calls for billing.",
        ),
        (
            "The retry policy is on for billing.",
            "The retry policy was on for billing. Now it is off. This applies to shipping.",
        ),
        (
            "For billing, the retry delay is 1ms in production instead of 4ms in staging.",
            "For billing, the retry delay is 2ms in production instead of 4ms in staging.",
        ),
        (
            "The retry delay is 1ms in production for billing, down from 2ms in production for shipping.",
            "The retry delay is 4ms in production for billing, down from 2ms in production for shipping.",
        ),
        (
            "The retry delay is 1ms in production for billing, down from 2ms for billing in staging.",
            "The retry delay is 4ms in production for billing, down from 2ms for billing in staging.",
        ),
        (
            "The retry delay is 2ms in production for billing.",
            "The retry delay in production for billing is 1ms, down from 4ms in staging.",
        ),
        (
            "The retry delay is 2ms in production for billing.",
            "The retry delay for billing in production is 1ms instead of 4ms in staging.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "The retry delay is 1ms in production, down from 2ms in production for billing. This applies to shipping.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "The retry delay for billing is 1ms in production. This applies to shipping.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "The retry delay for billing in staging is 1ms. This applies to billing in production.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "The retry delay for billing is 1ms, down from 2ms for shipping.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "The retry delay for billing is 1ms in production, down from 2ms for shipping.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "For billing, the retry delay is 1ms in production for shipping.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "The retry delay is 1ms in production for billing, down from 2ms for shipping.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "The retry delay changed from 2ms in production for billing to 1ms in staging for billing.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "The retry delay changed from 2ms in production for billing to 1ms in staging.",
        ),
        (
            "The retry delay is 4ms on node 1 for billing.",
            "The retry delay changed from 2ms on node 1 to 1ms on node 2 for billing.",
        ),
        (
            "The retry delay is 4ms in production for billing.",
            "The retry delay was 2ms in production for billing, now 1ms in production for shipping.",
        ),
        (
            "The retry delay is 1ms on node 2. It was 2ms on node 2 on March 12.",
            "The retry delay changed from 4ms on node 2 to 1ms on node 2 on March 12.",
        ),
        (
            "The retry delay was 2ms for March 12, now 1ms.",
            "The retry delay changed from 4ms to 1ms for March 12.",
        ),
        (
            "The retry delay changed from 2ms for Monday to 1ms.",
            "The retry delay changed from 4ms to 1ms for Monday.",
        ),
        (
            "The retry delay was 2ms for two weeks, now 1ms.",
            "The retry delay was 4ms, now 1ms for two weeks.",
        ),
        (
            "The retry delay was 2ms for 2 weeks, now 1ms.",
            "The retry delay changed from 4ms to 1ms for 2 weeks.",
        ),
        (
            "The retry delay is 1ms. It was 2ms for the 2-week interval.",
            "The retry delay changed from 4ms to 1ms for the 2-week interval.",
        ),
        (
            "The retry delay was 2ms for the 12th, now 1ms.",
            "The retry delay changed from 4ms to 1ms for the 12th.",
        ),
        (
            "The retry delay is 1ms. It was 2ms for the 3/12/2025 window.",
            "The retry delay changed from 4ms to 1ms for the 3/12/2025 window.",
        ),
        (
            "The retry delay is 1ms. It was 2ms for March 12.",
            "The retry delay changed from 4ms to 1ms for March 12.",
        ),
        (
            "The retry delay is 1ms, previously 2ms for two weeks.",
            "The retry delay was 4ms, now 1ms for two weeks.",
        ),
        (
            "The retry delay is 1ms, previously 2ms at 10 am.",
            "The retry delay changed from 4ms to 1ms at 10 am.",
        ),
        (
            "The retry delay is 1ms. It was 2ms on March 12.",
            "The retry delay changed on March 12 from 4ms to 1ms.",
        ),
        (
            "The timeout is 3ms. The retry delay is 1ms, previously 2ms until Monday.",
            "The timeout is 3ms. The retry delay was 4ms, now 1ms until Monday.",
        ),
        (
            "The retry policy is enabled. It was disabled on March 12.",
            "The retry policy is enabled on March 12.",
        ),
        ("The owner is Alice. It was Bob on March 12.", "The owner is Alice on March 12."),
    ],
)
async def test_a_change_naming_two_targets_needs_a_person(
    row_env: NS, reverse: bool, verdict: str, first: str, second: str
) -> None:
    from server.memory.domain.conflicts import same_content_words, updates_value

    a, b = (second, first) if reverse else (first, second)
    assert not same_content_words(a, b)
    assert not updates_value(a, b, old_key="rule", new_key="change")
    _pair_values(row_env, a, b)
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    assert row_env.acted == ([(cr.FLAG, "m1", "m2")] if verdict == "update" else [])
    assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("verdict", ["update", "contradiction"])
@pytest.mark.parametrize("site", ["", " in production"])
@pytest.mark.parametrize(
    ("intro", "prior"),
    [
        ("", ""),
        ("The timeout is 1 ms. ", "The timeout is 1ms. "),
        ("The timeout is 1 ms, down from 2 ms. ", "The timeout is 1ms, down from 3ms. "),
    ],
)
async def test_a_repeated_current_limit_cannot_trigger_a_flag_or_retirement(
    row_env: NS, reverse: bool, verdict: str, site: str, intro: str, prior: str
) -> None:
    first = f"{intro}The maximum retry count changed from 9 to 40.0 attempts per batch{site}."
    second = f"{prior}The maximum retry count changed from 12 to 40 attempts per batch{site}. The new limit is 40 attempts."
    _pair_values(row_env, *((second, first) if reverse else (first, second)))
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted
    assert row_env.audits[0][0]["reason"] == "same_current_value"


@pytest.mark.parametrize("site", ["in production", "on node 2", "at station 1"])
@pytest.mark.parametrize("delay", [1, 2])
@pytest.mark.parametrize(
    "current",
    [
        "changed from 4ms to 1ms {site}",
        "is 1ms {site}, down from 4ms",
        "is 1ms {site} instead of 4ms",
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
async def test_a_location_after_the_delay_keeps_the_service_in_scope(
    row_env: NS, site: str, delay: int, reverse: bool, current: str
) -> None:
    from server.memory.domain.conflicts import same_content_words

    prefix = f"The timeout is 1ms for billing {site}. For billing, the retry delay "
    a = prefix + current.format(site=site) + "."
    b = prefix + f"is {delay}ms {site}."
    if reverse:
        a, b = b, a
    assert same_content_words(a, b) is (delay == 1)
    _pair_values(row_env, a, b)
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    counts = await _resolve("newest_wins")
    assert not counts.retired
    assert counts.cleared == (1 if delay == 1 else 0)


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("agrees", [True, False])
@pytest.mark.parametrize(
    "history",
    [
        "is 40 attempts per batch, up from {}",
        "was {}, now 40 attempts per batch",
        "was {} attempts per batch, but is now 40 attempts per batch",
        "changed from {} to 40 attempts per batch",
        "is 40 attempts per batch, previously {}",
        "was {}. It is now 40 attempts per batch",
        "is 40 attempts per batch. It was {} attempts per batch",
    ],
)
async def test_a_limit_after_another_change_keeps_its_summary(
    row_env: NS, reverse: bool, agrees: bool, history: str
) -> None:
    from server.memory.domain.conflicts import same_content_words, several_changes

    def note(delay: int, count: int) -> str:
        return (
            f"The timeout is 1ms, down from {delay}ms. "
            f"The maximum retry count {history.format(count)}."
        )

    a = note(2, 12)
    b = note(3, 9) + f" The new limit is {40 if agrees else 41} attempts."
    if reverse:
        a, b = b, a
    assert same_content_words(a, b) is agrees
    assert several_changes(a, b) is not agrees
    _pair_values(row_env, a, b)
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "update" if agrees else "unrelated", 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted
    assert row_env.audits[0][0]["reason"] == (
        "same_current_value" if agrees else "different_targets"
    )


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("amount", [1, 2, 4])
@pytest.mark.parametrize("site", ["in production", "at station 1", "on node 2"])
@pytest.mark.parametrize(
    ("earlier", "changed"),
    [
        (
            "For billing, the retry delay is {n}ms {site}.",
            "For billing, the retry delay is 1ms {site} instead of 2ms {site}.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay is 1ms {site}, down from 2ms for billing {site}.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay is 1ms {site}, down from 2ms {site} for billing. This applies to billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay for billing is 1ms {site}, down from 2ms {site}. This applies to billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay is 1ms for billing {site}. It was 2ms {site}. It applies to billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "For billing, the retry delay is 1ms {site}, down from 2ms {site}. It applies to billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "For billing {site}, the retry delay is 1ms. This applies to billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay is 1ms {site} for billing. That applies to billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay is 1ms {site} for billing, down from 2ms for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay for billing is 1ms {site}, down from 2ms for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay for billing is 1ms {site} for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay for billing changed from 2ms to 1ms for billing {site}.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay changed from 2ms {site} for billing to 1ms {site} for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay was 2ms {site} for billing, now 1ms {site} for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay was 2ms {site} for billing. It is now 1ms {site} for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay changed from 2ms {site} for billing to 1ms for billing {site}.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay changed from 2ms {site} for billing to 1ms for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay was 2ms for billing, now 1ms {site} for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay is 1ms for billing, down from 2ms {site} for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay is 1ms. It was 2ms {site} for billing. This applies to billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay changed from 2ms {site} to 1ms {site} for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay was 2ms {site}, now 1ms for billing {site}.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay changed from 2ms {site} to 1ms {site}. This applies to billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay changed from 2ms {site} for billing to 1ms {site}.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay was 2ms {site} for billing, now 1ms {site}. This applies to billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay was 2ms for billing {site}, now 1ms {site}.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay was 2ms for billing {site}, now 1ms {site} for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay is 1ms {site} instead of 2ms {site} for billing.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "The retry delay is 1ms {site} for billing, down from 2ms for billing {site}.",
        ),
        (
            "The retry delay is {n}ms {site} for billing.",
            "For billing {site}, the retry delay is 1ms. It was 2ms {site} for billing.",
        ),
        (
            "For billing, the retry delay is {n}ms {site}.",
            "The retry delay for billing {site} is 1ms instead of 2ms {site}.",
        ),
        (
            "For billing, the retry delay is {n}ms {site}.",
            "The retry delay {site} is 1ms for billing instead of 2ms {site}.",
        ),
        (
            "For billing, the retry delay is {n}ms {site}.",
            "The retry delay is 1ms {site}. It was 2ms {site}. It applies to billing.",
        ),
        (
            "The retry delay is {n}ms for billing {site}.",
            "For billing, the retry delay is 1ms {site}, down from 2ms {site}.",
        ),
        (
            "The retry delay is {n}ms for billing {site}.",
            "The retry delay changed from 2ms to 1ms {site}. This applies to billing.",
        ),
        (
            "The retry delay {site} for billing is {n}ms.",
            "The retry delay for billing is 1ms {site}, down from 2ms.",
        ),
        (
            "For billing {site}, the retry delay is {n}ms.",
            "The retry delay is 1ms {site} instead of 2ms. It applies to billing.",
        ),
        (
            "The timeout is 1ms for billing {site}. The retry delay is {n}ms {site}. It applies to billing.",
            "The timeout is 1ms for billing {site}. The retry delay is 1ms {site}, down from 2ms. It applies to billing.",
        ),
    ],
)
async def test_a_measurement_keeps_its_service_and_site_across_clauses(
    row_env: NS, reverse: bool, amount: int, site: str, earlier: str, changed: str
) -> None:
    await _check_one_reading(
        row_env, reverse, amount, earlier.format(n=amount, site=site), changed.format(site=site)
    )


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("amount", [1, 2, 4])
@pytest.mark.parametrize(
    "changed",
    [
        "The retry delay for billing is 1ms, down from 2ms for billing.",
        "The retry delay for billing is 1ms. It was 2ms for billing.",
        "The retry delay for billing was 2ms, now 1ms for billing.",
        "The retry delay for billing changed from 2ms to 1ms for billing.",
    ],
)
async def test_a_service_on_both_readings_names_one_target(
    row_env: NS, reverse: bool, amount: int, changed: str
) -> None:
    await _check_one_reading(
        row_env, reverse, amount, f"The retry delay is {amount}ms for billing.", changed
    )


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("amount", [1, 2])
@pytest.mark.parametrize(
    "site",
    [
        "in production",
        "in production for billing",
        "for billing in production",
        "at station 1",
        "on node 2",
        "for billing",
    ],
)
@pytest.mark.parametrize("day", ["March 12", "March 12, 2025", "2025-03-12"])
async def test_a_date_on_a_repeated_site_qualifies_the_current_amount(
    row_env: NS, reverse: bool, amount: int, site: str, day: str
) -> None:
    await _check_one_reading(
        row_env,
        reverse,
        amount,
        f"The retry delay is {amount}ms {site} on {day}.",
        f"The retry delay changed from 2ms {site} to 1ms {site} on {day}.",
    )


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "day",
    [
        "2025-03-12",
        "March 12 2025",
        "12 March 2025",
        "March 12th, 2025",
        "3/12/2025",
        "03/12",
        "March 12th",
        "12th March 2025",
        "12th of March",
        "Mar. 12, 2025",
        "2025/03/12",
        "12-03-2025",
        "2025.03.12",
        "12.03.2025",
        "Wednesday",
        "Wed",
        "Wed, Mar. 12th, 2025",
        "Weds 12th",
        "the 3rd",
        "2025-3-12",
        "Wednesday, March 12, 2025",
        "the 12th",
        "March 2025",
    ],
)
@pytest.mark.parametrize("service", ["billing", "shipping"])
@pytest.mark.parametrize("site", ["", " in production"])
async def test_a_date_on_a_service_does_not_change_its_name(
    row_env: NS, reverse: bool, day: str, service: str, site: str
) -> None:
    target = f"for billing{site}"
    change = f"The retry delay changed from 2ms {target} to 1ms {target} on March 12, 2025."
    peer = f"The retry delay is 2ms for {service}{site} on {day}."
    _pair_values(row_env, *((change, peer) if reverse else (peer, change)))
    row_env.answer = _answer(_entry("p1", "contradiction", 1.0))
    await _resolve("manual_review")
    if service == "billing":
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("day", ["Monday", "March 12", "March 12, 2025", "Mar. 12", "3/12/2025"])
@pytest.mark.parametrize("service", ["billing", "shipping"])
async def test_a_count_after_a_date_starts_a_new_statement(
    row_env: NS, day: str, service: str
) -> None:
    a = f"The retry delay is 1ms for billing on {day}. 2 retries remain."
    b = f"The retry delay is 2ms for {service} on {day}."
    _pair_values(row_env, a, b)
    row_env.answer = _answer(_entry("p1", "contradiction", 1.0))
    await _resolve("manual_review")
    if service == "billing":
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("verdict", ["contradiction", "unrelated", "update"])
@pytest.mark.parametrize(
    ("left", "right"),
    [
        (" for billing. The retry limit is 20.", " for shipping. The retry limit is 30."),
        (" for billing. The release was approved.", " for shipping. The release was rejected."),
        (
            " for billing on Mar. 12 at 8 am. The retry limit is 20.",
            " for shipping on 12.03.2025 at 08:00. The retry limit is 30.",
        ),
        (" for billing. The gate is on.", " for shipping. The gate is off."),
        (" for billing. It is safe to deploy.", " for shipping. It is unsafe to deploy."),
        (
            ". This applies to billing. The retry limit is 20.",
            ". This applies to shipping. The retry limit is 30.",
        ),
    ],
)
async def test_a_later_dispute_survives_a_different_service_on_the_first_value(
    row_env: NS, reverse: bool, verdict: str, left: str, right: str
) -> None:
    a, b = ("The retry delay is 1ms" + suffix for suffix in (left, right))
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    assert row_env.acted == ([] if verdict == "unrelated" else [(cr.FLAG, "m1", "m2")])
    assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("gap", [". ", ", and ", "; ", " but ", " and "])
@pytest.mark.parametrize("second", ["billing", "shipping"])
async def test_a_service_on_the_delay_does_not_qualify_a_later_limit(
    row_env: NS, reverse: bool, gap: str, second: str
) -> None:
    a = f"The retry delay is 1ms for billing{gap}the retry limit is 20."
    b = f"The retry delay is 1ms for {second}{gap}the retry limit is 30."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "contradiction", 1.0))
    await _resolve("manual_review")
    assert row_env.acted == [(cr.FLAG, "m1", "m2")]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("gap", [". ", " and ", "; "])
@pytest.mark.parametrize("explicit", [False, True])
async def test_a_later_limit_can_agree_or_name_two_different_services(
    row_env: NS, reverse: bool, gap: str, explicit: bool
) -> None:
    a = f"The retry delay is 1ms for billing{gap}the retry limit is 20"
    b = f"The retry delay is 1ms for shipping{gap}the retry limit is 20"
    a += " for billing." if explicit else "."
    b += " for shipping." if explicit else "!"
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("newest_wins")
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize(
    "subject", ["Retry window", "A retry window", "Our retry window", "The new retry window"]
)
@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("for billing", "for shipping"),
        ("on node 1", "on node 2"),
        ("in production", "in staging"),
        ("at station 1", "at station 2"),
        ("for billing at 08:00 east 1", "for billing at 08:00 west 1"),
        ("for billing at 8 a.m. East Station", "for billing at 8 a.m. West Station"),
        ("for billing at 8 a.m. in production", "for billing at 8 a.m. in staging"),
        ("for billing at 8 a.m. north wing", "for billing at 8 a.m. south wing"),
        ("for billing at 8 a.m. at station 1", "for billing at 8 a.m. at station 2"),
        ("for billing at 08:00 east", "for billing at 08:00 west"),
        ("for billing at 8 pm CAT 1", "for billing at 8 pm WAT 1"),
        ("for billing at 08:00 east-1", "for billing at 08:00 west-1"),
        ("for billing at 8 a.m. east.edge", "for billing at 8 a.m. west.edge"),
        ("for billing at 08:00 east/db", "for billing at 08:00 west/db"),
        ("for billing at 08:00 test", "for billing at 08:00 cost"),
    ],
)
async def test_different_services_block_retirement_when_the_subject_changes(
    row_env: NS, reverse: bool, before: bool, subject: str, one: str, two: str
) -> None:
    if before:
        a = f"The retry window {one} is 12 seconds."
        b = f"{subject} {two} is 40 seconds."
    else:
        a = f"The retry window is 12 seconds {one}."
        b = f"{subject} is 40 seconds {two}."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "update", 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted
    assert row_env.audits[0][0]["reason"] in {"different_locations", "different_targets"}


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("zone", "one", "two"),
    [
        ("GMT", "east 1", "west 1"),
        ("UTC", "east 1", "west 1"),
        ("PST", "east wing", "west wing"),
        ("Asia/Kolkata", "station 1", "station 2"),
    ],
)
@pytest.mark.parametrize("verdict", ["update", "contradiction", "unrelated"])
async def test_a_zone_before_the_site_keeps_different_readings_apart(
    row_env: NS, reverse: bool, zone: str, one: str, two: str, verdict: str
) -> None:
    a = f"For billing at 8 a.m. {zone} {one}, the retry delay changed from 2ms to 1ms."
    b = f"For billing at 8 a.m. {zone} {two}, the retry delay is 2ms."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    if verdict == "unrelated":
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins" if verdict == "update" else "manual_review")
    assert row_env.acted == ([(cr.CLEAR, "m1", "m2")] if verdict == "unrelated" else [])


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("clock", ["8 a.m.", "8 A.M.", "8 a. m.", "8:30 a. m.", "8 p.m.", "08:00"])
async def test_the_resolver_keeps_the_service_after_a_leading_time(
    row_env: NS, clock: str, reverse: bool
) -> None:
    a = f"For billing at {clock} east 1, the retry window is 12 seconds."
    b = f"For billing at {clock} west 1, our retry window is 40 seconds."
    previous, current = (a, b) if reverse else (b, a)
    _pair_values(row_env, current, previous)
    row_env.answer = _answer(_entry("p1", "update", 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "clock", ["", "8 a.m.", "8 p.m.", "08:00.", "8 a. m.", "8 a.m. UTC.", "08:00Z."]
)
@pytest.mark.parametrize("verdict", ["contradiction", "unrelated"])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("The retry limit is 15 attempts.", "The retry limit is 5 attempts."),
        ("Deployment accepted.", "Deployment cancelled."),
        ("East deployment accepted.", "East deployment cancelled."),
        ("East is enabled.", "East is disabled."),
        ("East passed.", "East failed."),
        ("The retry limit is 20.", "The retry limit is 30."),
        ("Limit is 20.", "Limit is 30."),
        ("West deployment failed.", "West deployment succeeded."),
        ("EST is enabled.", "EST is disabled."),
        ("In production the rollout was approved.", "In production the rollout was rejected."),
        ("On Tuesday deployment was accepted.", "On Tuesday deployment was cancelled."),
        ("For new users, sign-in is mandatory.", "For new users, sign-in is forbidden."),
        ("At the office access is required.", "At the office access is forbidden."),
        ("UTC timestamps are mandatory.", "UTC timestamps are forbidden."),
        ("UTC timestamps must be kept.", "UTC timestamps must be removed."),
        ("On Monday the maintenance window starts.", "On Tuesday the maintenance window starts."),
        ("On Tuesday deployment was approved.", "On Friday deployment was approved."),
        ("On May 6, we stop retries.", "On May 10, we stop retries."),
        ("On Mar. 12, 2026, the policy changes.", "On Mar. 15, 2026, the policy changes."),
        ("On Saturday access is mandatory.", "On Sunday access is mandatory."),
        ("At 08:00 the maintenance window starts.", "At 10:00 the maintenance window starts."),
        ("At 8 a.m. the servers restart.", "At 9 a.m. the servers restart."),
        ("At 8 a. m. UTC we start maintenance.", "At 9 a. m. UTC we start maintenance."),
        ("On Tuesday, the service is down.", "On Thursday, the service is down."),
        ("At 8:30, the service is down.", "At 9:30, the service is down."),
        ("UTC timestamps must be kept, per policy.", "UTC timestamps must be removed, per policy."),
        ("The maintenance window starts at 08:00.", "The maintenance window starts at 10:00."),
        (
            "The maintenance window for operations starts on Monday.",
            "The maintenance window for operations starts on Friday.",
        ),
        ("The backup is at 8 a.m. UTC.", "The backup is at 9 a.m. UTC."),
        (
            "Registration for contractors closes at 8 AM.",
            "Registration for contractors closes at 10 AM.",
        ),
        ("The meeting is for Finance on Monday.", "The meeting is for Finance on Thursday."),
        (
            "The deadline for filing is on March 1, 2026.",
            "The deadline for filing is on May 1, 2026.",
        ),
        (
            "UTC timestamps must be kept, per policy 7.",
            "UTC timestamps must be removed, per policy 7.",
        ),
        (
            "The maintenance window for operations is at 08:00.",
            "The maintenance window for operations is at 10:00.",
        ),
        ("In production limit is 2.", "In production limit is 4."),
        ("UTC records require approval.", "UTC records require deletion."),
        ("UTC timestamps expire.", "UTC timestamps persist."),
        ("GMT logging enabled.", "GMT logging disabled."),
        ("UTC dates start on Monday.", "UTC dates start on Friday."),
        ("In production deployment succeeded.", "In production deployment failed."),
        ("At the office visitors must register.", "At the office visitors must leave."),
    ],
)
async def test_a_clock_can_end_the_sentence_before_a_separate_dispute(
    row_env: NS, clock: str, verdict: str, reverse: bool, first: str, second: str
) -> None:
    end = f" at {clock}" if clock else "."
    a = f"The retry delay is 2ms for billing{end} {first}"
    b = f"The retry delay is 2ms for shipping{end} {second}"
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    if verdict == "unrelated":
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("manual_review")
    assert row_env.acted == ([] if verdict == "unrelated" else [(cr.FLAG, "m1", "m2")])


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("verdict", ["unrelated", "update"])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("On Tuesday all transactions stop.", "On Thursday all transactions stop."),
        ("On Tuesday at 8 AM all transactions stop.", "On Friday at 8 AM all transactions stop."),
        ("On Tuesday at 08:00, we stop.", "On Tuesday at 17:00, we stop."),
        ("On Tuesday at 8 AM we stop.", "On Friday at 5 PM we stop."),
        ("All transactions stop on Tuesday.", "All transactions stop on Friday."),
        ("All transactions stop at 08:00.", "All transactions stop at 10:00."),
        ("Maintenance starts on Mar. 12 at 8 AM.", "Maintenance starts on Mar. 15 at 8 AM."),
        ("At 8 AM on Tuesday we stop.", "At 8 AM on Friday we stop."),
        ("We stop at 8 a.m. on Tuesday.", "We stop at 8 a.m. on Thursday."),
        ("On Tuesday at 8 a.m. the service stops.", "On Friday at 8 a.m. the service stops."),
        ("Maintenance starts at 08:00 on Tuesday.", "Maintenance starts at 08:00 on Friday."),
        ("We stop on Tuesday at 8 AM.", "We stop on Friday at 08:00."),
        ("We stop on Tuesday. Tickets stay open.", "We stop on Friday. Tickets stay open."),
        ("We stop on Tuesday at 8 AM.", "We stop on Tuesday at 9 AM."),
        ("On Mar. 12, we stop at 8 AM.", "On Mar. 12, we stop at 9 AM."),
        ("On Mar. 12, the policy changes.", "On Mar. 15, the policy changes."),
        ("At 8 AM we start maintenance.", "At 10 AM we start maintenance."),
    ],
)
@pytest.mark.parametrize(
    ("first_clock", "second_clock"),
    [("", ""), (" at 8 a.m", " at 08:00"), (" at 8 a.m. UTC", " at 08:00Z")],
)
async def test_a_shared_reading_cannot_decide_when_the_next_event_starts(
    row_env: NS,
    reverse: bool,
    verdict: str,
    before: str,
    after: str,
    first_clock: str,
    second_clock: str,
) -> None:
    a = f"The retry delay is 2ms for billing{first_clock}. {before}"
    b = f"The retry delay is 2ms for billing{second_clock}. {after}"
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    if verdict == "unrelated":
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    assert row_env.acted == ([] if verdict == "unrelated" else [(cr.FLAG, "m1", "m2")])


@pytest.mark.parametrize("service", ["A", "API"])
@pytest.mark.parametrize("join", [" and ", ", and ", ", but ", "; "])
@pytest.mark.parametrize("reverse", [False, True])
async def test_a_service_before_a_conjunction_keeps_its_last_letter(
    row_env: NS, service: str, reverse: bool, join: str
) -> None:
    a = f"The limit changed from 20 to 40 at 8 a.m. for {service}{join}on Tuesday we stop."
    b = f"The limit is 40 at 08:00 for {service}{join}on Tuesday we stop."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("newest_wins")
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")]


@pytest.mark.parametrize("reverse", [False, True])
async def test_a_restated_deadline_can_clear_an_old_link(row_env: NS, reverse: bool) -> None:
    a = "The delay is 2ms. The deadline is 3/12."
    b = "The delay is 2ms. The deadline changed from 3/8 to 3/12."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("newest_wins")
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("verdict", ["contradiction", "update", "unrelated"])
@pytest.mark.parametrize("current", ["3/12", "3/18"])
async def test_a_shared_change_stays_intact_when_the_deadline_quotes_an_old_date(
    row_env: NS, reverse: bool, verdict: str, current: str
) -> None:
    intro = "The limit changed from 20 to 40."
    a = f"{intro} The deadline is 3/12."
    b = f"{intro} The deadline changed from 3/8 to {current}."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    if verdict == "unrelated":
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    if current == "3/12":
        assert row_env.acted == ([(cr.CLEAR, "m1", "m2")] if verdict == "unrelated" else [])
    else:
        assert row_env.acted == ([] if verdict == "unrelated" else [(cr.FLAG, "m1", "m2")])


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("verdict", ["contradiction", "update"])
@pytest.mark.parametrize("current", ["2ms", "3ms"])
@pytest.mark.parametrize(
    "tail",
    [
        "The limit changed from 20 to 40. The gate is open.",
        "The deadline changed from March 9 to March 12.",
        "The retry count changed from 20 to 40.",
        "The retry count changed from 20 to 40. The gate is open.",
    ],
)
async def test_a_shared_middle_change_preserves_the_first_reading(
    row_env: NS, reverse: bool, verdict: str, current: str, tail: str
) -> None:
    a = f"The delay is 2ms. {tail}"
    b = f"The delay changed from 1ms to {current}. {tail}"
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    if current == "2ms":
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "same_current_value"
    elif verdict == "update":
        assert row_env.acted == [(cr.RETIRE, "m1", "m2")]
    else:
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]


def test_a_fraction_is_not_the_date_of_a_separate_event() -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    claims = [json.dumps(f"The delay is 2ms. The limit is 1/{d} second.") for d in (2, 3)]
    assert intra_batch_supersessions(claims, ["one", "two"]) == [(0, 1)]


def test_a_clock_in_a_qualifier_does_not_start_an_event() -> None:
    from server.memory.domain.conflicts import _scheduled_event

    event = "On Tuesday we stop."
    direct = f"The delay is 2ms for billing. {event}"
    qualified = f"The delay is 2ms at 08:00 for billing. {event}"
    assert _scheduled_event(direct) is not None
    assert _scheduled_event(qualified) == _scheduled_event(direct)
    dotted = f"The delay is 2ms for billing at 8 a.m. in production. {event}"
    assert _scheduled_event(dotted) == _scheduled_event(direct)
    single = f"The delay is 2ms at 8 a.m. for A and {event}"
    assert _scheduled_event(single) == _scheduled_event(direct)
    assert _scheduled_event("The delay is 2ms. The limit is 1/2 second.") is None
    assert _scheduled_event("The delay is 2ms. We stop by 3/12.") is not None
    next_clock = "At 9 a.m. UTC we stop."
    assert _scheduled_event(f"The delay is 2ms at 8 a.m. {next_clock}") == _scheduled_event(
        f"The delay is 2ms. {next_clock}"
    )
    next_day = "On Mar. 12, 2026, the policy changes."
    assert _scheduled_event(f"The delay is 2ms at 8 a.m. {next_day}") == _scheduled_event(
        f"The delay is 2ms. {next_day}"
    )


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("verdict", ["update", "unrelated", "contradiction"])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        *[
            (
                f"The limit changed from 20 to 40. The next review is due {start}.",
                f"The limit changed from 20 to 40. The next review is due {end}.",
            )
            for start, end in [
                ("on March 12", "on March 18"),
                ("March 12", "March 18"),
                ("by March 12", "by March 18"),
                ("by 12:00", "by 18:00"),
                ("8 a.m.", "6 p.m."),
                ("by 3/12", "by 3/18"),
                ("2027-03-12", "2027-03-18"),
                ("tomorrow", "today"),
            ]
        ],
        (
            "The delay is 2ms. The shutdown date is 3/12.",
            "The delay is 2ms. The shutdown date is 3/18.",
        ),
        (
            "The delay is 2ms for billing. The shutdown date is 3/12.",
            "The delay is 2 ms for billing. The shutdown date is 3/18.",
        ),
        (
            "The delay is 2ms. The deadline changed from 3/8 to 3/12.",
            "The delay is 2ms. The deadline changed from 3/8 to 3/18.",
        ),
        (
            "The delay is 2ms. Date: 3/12.",
            "The delay is 2ms. Date: 3/18.",
        ),
        (
            "The delay is 2ms. The deadline is 3/12.",
            "The delay is 2ms. The deadline changed from 3/8 to 3/18.",
        ),
        (
            "The delay is 2ms. The shutdown date is 3/12.",
            "The delay is 2ms. The shutdown date changed from 3/8 to 3/18.",
        ),
        (
            "The limit changed from 20 to 40. The shutdown date is 3/12.",
            "The limit changed from 20 to 40. The shutdown date changed from 3/8 to 3/18.",
        ),
        (
            "The delay is 2ms. The deadline is 2027-03-11.",
            "The delay is 2ms. The deadline is 2027-03-12 instead of 2027-03-11.",
        ),
        (
            "The limit changed from 20 to 40. The deadline is 3/12/2027.",
            "The limit changed from 20 to 40. The deadline changed from 3/8/2027 to 3/18/2027.",
        ),
        *[
            (f"{claim}{gap}on Tuesday we stop.", f"{claim}{gap}on Friday we stop.")
            for claim in ["The limit changed from 20 to 40", "The retry delay is 2ms for billing"]
            for gap in ["; ", " and ", ", but "]
        ],
        (
            "The retry delay changed from 1ms to 2ms for billing. On Tuesday we stop.",
            "The retry delay changed from 1ms to 2ms for billing. On Friday we stop.",
        ),
        (
            "The retry delay is currently 2ms for billing. On Tuesday we stop.",
            "The retry delay is currently 2ms for billing. On Friday we stop.",
        ),
        (
            "The retry delay changed from 1ms to 2ms for billing. On Tuesday we stop.",
            "The retry delay is 2ms for billing. On Friday we stop.",
        ),
        (
            "The retry delay was 3ms for billing. It is now 2ms. On Tuesday we stop.",
            "The retry delay is 2ms for billing. On Friday we stop.",
        ),
        (
            "The retry delay is +2ms for billing. On Tuesday we stop.",
            "The retry delay is +2ms for billing. On Friday we stop.",
        ),
        (
            "The retry delay is 2ms for billing. In production the maintenance window starts on Tuesday.",
            "The retry delay is 2ms for billing. In production the maintenance window starts on Friday.",
        ),
        (
            "The retry delay is 2ms for billing. In production transactions stop at 08:00.",
            "The retry delay is 2ms for billing. In production transactions stop at 09:00.",
        ),
        (
            "The retry delay is 2ms for billing at 8 a.m. in production. On Tuesday we stop.",
            "The retry delay is 2ms for billing at 08:00 in production. On Friday we stop.",
        ),
        (
            "The retry delay is 2 ms for billing. On Tuesday we stop.",
            "The retry delay is 2ms for billing. On Friday we stop.",
        ),
        (
            "The limit changed from 20 to 40.",
            "The limit changed from 20 to 40. On Tuesday we stop.",
        ),
        (
            "The retry delay is 40ms until midnight.",
            "The retry delay used to be 12ms. It is now 40ms until midnight. On Tuesday we stop.",
        ),
        (
            "The retry delay is 2ms for billing.",
            "The retry delay changed from 1ms to 2ms for billing. On Tuesday we stop.",
        ),
        (
            "The delay is 2ms at 08:00 for billing.",
            "The delay is 2ms at 08:00 for billing. On Tuesday we stop.",
        ),
        (
            "The delay is 2ms at 08:00 for billing. On Tuesday we stop.",
            "The delay is 2ms at 08:00 for billing. On Friday we stop.",
        ),
    ],
)
async def test_a_new_schedule_after_a_shared_amount_stays_for_review(
    row_env: NS, first: str, second: str, reverse: bool, verdict: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    a, b = (second, first) if reverse else (first, second)
    _pair_values(row_env, a, b)
    if verdict == "unrelated":
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    assert row_env.acted == ([] if verdict == "unrelated" else [(cr.FLAG, "m1", "m2")])
    assert not intra_batch_supersessions([json.dumps(a), json.dumps(b)], ["reports/a", "reports/b"])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("verdict", ["update", "contradiction"])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("On Tuesday the limit is 1ms.", "On Tuesday the limit is 1 ms."),
        ("On Tuesday the limit is 40 ms.", "On Tuesday the limit is 40.0 ms."),
        (
            "On Tuesday we stop at 8 a.m. Tickets stay open.",
            "On Tuesday we stop at 08:00. Tickets stay open.",
        ),
        ("At 8 AM, the batch starts.", "At 08:00, the batch starts."),
    ],
)
async def test_a_spelling_change_after_the_shared_reading_changes_no_schedule(
    row_env: NS, reverse: bool, verdict: str, before: str, after: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions, several_changes

    intro = "The retry delay is 2ms for billing. "
    a, b = (intro + after, intro + before) if reverse else (intro + before, intro + after)
    _pair_values(row_env, a, b)
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted
    assert not several_changes(a, b)
    assert not intra_batch_supersessions([json.dumps(a), json.dumps(b)], ["reports/a", "reports/b"])


@pytest.mark.parametrize("intro", ["The policy is active.", "The account limit is 5."])
@pytest.mark.parametrize("reverse", [True, False])
async def test_a_shared_intro_does_not_merge_different_service_schedules(
    row_env: NS, intro: str, reverse: bool
) -> None:
    a = f"{intro} The retry delay is 1ms for billing on Monday at 8am."
    b = f"{intro} The retry delay is 2ms for shipping on Monday at 8 am."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "contradiction", 1.0))
    await _resolve("manual_review")
    assert not row_env.acted


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("8 AM", "08:00"),
        ("8 a.m.", "08:00"),
        ("8 AM UTC", "08:00Z"),
        ("8 AM +0530", "8:00+05:30"),
    ],
)
def test_an_equivalent_clock_on_the_next_event_preserves_the_shared_reading(
    before: str, after: str
) -> None:
    from server.memory.domain.conflicts import several_changes

    a = f"The retry delay is 2ms for billing. At {before}, the batch starts."
    b = f"The retry delay is 2ms for billing. At {after}, the batch starts."
    assert not several_changes(a, b)
    a = f"The retry delay is 2ms for billing at 8 a.m. At {before} the batch starts."
    b = f"The retry delay is 2ms for billing at 08:00. At {after} the batch starts."
    assert not several_changes(a, b)
    assert not several_changes(b, a)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("service", ["", " for billing"])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("On Tuesday at 8 AM all transactions stop.", "On Friday at 8 AM all transactions stop."),
        ("On Tuesday at 08:00, we stop.", "On Tuesday at 17:00, we stop."),
        ("All transactions stop on Tuesday.", "All transactions stop on Friday."),
        ("At 8 AM on Tuesday we stop.", "At 8 AM on Friday we stop."),
        ("We stop at 8 a.m. on Tuesday.", "We stop at 8 a.m. on Thursday."),
        ("We stop on Tuesday at 8 AM.", "We stop on Tuesday at 9 AM."),
        ("On Tuesday we stop.", "We stop on Thursday."),
        ("We stop at 08:00 Tuesday.", "We stop at 08:00 Friday."),
        ("All transactions stop on Tuesday.", "All transactions continue on Tuesday."),
        ("On Tuesday at 8 AM we stop.", "On Friday at 8 AM, we stop."),
        ("We stop Tuesday at 8 am.", "We stop Friday at 8 am."),
        ("We stop on 2026-01-02.", "We stop on 2026-01-03."),
    ],
)
def test_an_import_keeps_the_disputed_event_after_a_shared_reading(
    reverse: bool, service: str, before: str, after: str
) -> None:
    from server.memory.domain.conflicts import intra_batch_supersessions

    events = [after, before] if reverse else [before, after]
    values = [json.dumps(f"The retry delay is 2ms{service}. {part}") for part in events]
    assert not intra_batch_supersessions(values, ["reports/a", "reports/b"])


@pytest.mark.parametrize("day", ["Friday", "Saturday"])
def test_a_shared_limit_cannot_retire_the_date_of_the_next_event(day: str) -> None:
    from server.memory.domain.conflicts import updates_value

    a = "The retry delay is 2ms for billing. On Tuesday all transactions stop."
    b = f"The retry delay is 2ms for billing. On {day} all transactions stop."
    assert not updates_value(a, b, old_key="reports/a", new_key="reports/b")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("clock", ["8 a.m.", "8 a. m. UTC", "8 a.m. UTC", "8 am UTC", "08:00Z"])
async def test_a_clock_before_the_value_is_part_of_the_same_service(
    row_env: NS, reverse: bool, clock: str
) -> None:
    a = f"The retry delay for billing at {clock} is 2ms."
    b = f"The retry delay for billing at {clock} is 1ms."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("manual_review")
    assert not row_env.acted


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("clock", ["8 a.m.", "08:00", "8 a. m.", "8 a.m. UTC", "08:00Z"])
@pytest.mark.parametrize("site", ["wing", "floor", "terminal"])
async def test_a_site_after_a_clock_keeps_both_directions(
    row_env: NS, reverse: bool, clock: str, site: str
) -> None:
    a = f"The retry delay is 2ms for billing at {clock} north {site}."
    b = f"The retry delay is 1ms for billing at {clock} south {site}."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "update", 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted


@pytest.mark.parametrize("reverse", [False, True])
async def test_a_rollout_decision_is_independent_of_a_measurement_site(
    row_env: NS, reverse: bool
) -> None:
    a = "The rollout was approved and the retry delay is 1ms in production."
    b = "The rollout was rejected and the retry delay is 1ms in staging."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "contradiction", 1.0))
    await _resolve("manual_review")
    assert row_env.acted == [(cr.FLAG, "m1", "m2")]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("decision", ["passed", "failed"])
@pytest.mark.parametrize(
    ("template", "reason"),
    [
        (
            "The rollout {decision} and the retry delay is {n}ms at station {n}.",
            "different_locations",
        ),
        (
            "The handoff changed from pending to {decision} and the retry delay is {n}ms at station {n}.",
            "different_locations",
        ),
        (
            "The rollout {decision} (the retry delay is {n}ms at station {n}).",
            "different_locations",
        ),
        (
            "The rollout {decision} — the retry delay is {n}ms at station {n}.",
            "different_locations",
        ),
        (
            "The retry delay is {n}ms at station {n} (the rollout {decision}).",
            "different_locations",
        ),
        ("The rollout {decision} and the retry delay is {n}ms for {service}.", "different_targets"),
        ("The rollout {decision}, the retry delay is {n}ms for {service}.", "different_targets"),
        (
            "The retry delay is {n}ms for {service}, but the rollout {decision}.",
            "different_targets",
        ),
        ("The rollout {decision} and the retry delay is 1ms for {service}.", "different_targets"),
        ("The rollout {decision} — the retry delay is {n}ms for {service}.", "different_targets"),
        ("The rollout {decision} (the retry delay is {n}ms for {service}).", "different_targets"),
        ("The retry delay is {n}ms for {service} (the rollout {decision}).", "different_targets"),
        ("The retry delay is {n}ms for {service} — the rollout {decision}.", "different_targets"),
        (
            "The retry delay is {n}ms for {service} because the rollout {decision}.",
            "different_targets",
        ),
        (
            "The retry delay is {n}ms for {service} after the rollout {decision}.",
            "different_targets",
        ),
        (
            "The rollout {decision} when the retry delay is {n}ms for {service}.",
            "different_targets",
        ),
        (
            "The rollout {decision} because the retry delay is {n}ms for {service}.",
            "different_targets",
        ),
        ("The rollout {decision} — the retry delay is {n}ms on node {n}.", "different_targets"),
        ("The rollout {decision} when the retry delay is {n}ms on node {n}.", "different_targets"),
        (
            "The rollout {decision} because the retry delay is {n}ms on node {n}.",
            "different_targets",
        ),
    ],
)
async def test_an_independent_decision_must_agree_before_dismissing_different_sites(
    row_env: NS, reverse: bool, decision: str, template: str, reason: str
) -> None:
    a = template.format(decision="passed", n=1, service="billing")
    b = template.format(decision=decision, n=2, service="shipping")
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "contradiction", 1.0))
    await _resolve("manual_review")
    if decision == "passed":
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == reason
    else:
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("on Monday at 8am", "on Monday at 8 am"),
        ("at 8:00 AM", "at 08:00"),
        ("at 8 am on March 12", "on 3/12 at 8:00am"),
        ("at 08:00 UTC", "at 8 am UTC"),
        ("on Monday at 8am UTC", "on Monday at 08:00Z"),
        ("at 8 am", "at 08:00:00+00:00"),
        ("at 8 am PDT", "at 8am America/Los_Angeles"),
        ("at 8 a.m.", "at 08:00"),
        ("at 8am pst", "at 8:00 AM PST"),
        ("at 8 a.m. PDT", "at 08:00-0700"),
        ("at 8:00 p.m. America/Los_Angeles", "at 20:00 PST"),
        ("at 8 AM UTC +05:30", "at 08:00+0530"),
        ("at 8 AM GMT - 7", "at 08:00-0700"),
        ("at 8 AM SGT", "at 08:00+0800"),
        ("at 8 AM SAST", "at 08:00+02:00"),
        ("at 8 AM chst", "at 08:00+1000"),
        ("at 8 AM WEST", "at 08:00+0100"),
        ("at 8 AM CHADT", "at 08:00+1345"),
        ("at 8 AM CAT", "at 08:00+0200"),
        ("at 8 AM WITA", "at 08:00+0800"),
        ("at 8am ET", "at 08:00 EST"),
        ("at 8 AM PT", "at 08:00 PST"),
        ("at 8 a.m. in production", "at 08:00 in production"),
        ("at 8 p.m. SAST at the office", "at the office"),
        ("at 8 a.m. UTC in production", "in production"),
        ("at 8 a.m. at the office", "at the office"),
        ("at 08:00 at station 1", "at station 1"),
        ("at 8 AM AT", "at 8 a.m. AST"),
        ("at 8 AM AT at station 1", "at 08:00 AST at station 1"),
        ("at 8 a.m. on node 1", "at 08:00 on node 1"),
        ("on 12.03.2025", "on March 12, 2025"),
        ("on Mar. 12. 3 retries remain", "on March 12, 2025. 3 retries remain"),
        ("at 8am UTC+05:30", "at 08:00+0530"),
        ("at 8 am in production", "in production at 08:00"),
    ],
)
@pytest.mark.parametrize("service", ["billing", "shipping"])
@pytest.mark.parametrize(
    "link", [" for ", ". This applies to ", ". It applies to ", ". That applies to "]
)
@pytest.mark.parametrize("reading", ["is 1ms", "changed from 2ms to 1ms"])
async def test_a_clock_on_a_service_does_not_change_its_name(
    row_env: NS, reverse: bool, left: str, right: str, service: str, link: str, reading: str
) -> None:
    a = f"The retry delay {reading}{link}billing {left}."
    b = f"The retry delay is 2ms{link}{service} {right}."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "contradiction", 1.0))
    await _resolve("manual_review")
    if service == "billing":
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("link", [" for ", ". This applies to "])
@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("billing at 8 am UTC", "billing at 08:00Z", True),
        ("billing at 8:00 a.m. GMT", "billing at 08:00:00+00:00", True),
        ("billing at 8 PM", "billing at 20:00", True),
        ("billing at 12:05 pm PST", "billing at 12:05 PST", True),
        ("billing at 12 AM UTC+05:30", "billing at 00:00+0530", True),
        ("billing at 8am UTC at station 1", "billing at 08:00Z at station 1", True),
        ("billing at 8am UTC at station 1", "billing at 08:00Z at station 2", False),
        ("billing at 8 a.m. east 1", "billing at 8 a.m. west 1", False),
        ("billing at 8:30 p.m. east 1", "billing at 20:30 east 1", True),
        ("billing at 8 am UTC east 1", "billing at 08:00Z east 1", True),
        ("billing at 8 a.m. north 1", "billing at 08:00 north 1", True),
        ("billing at 8 a.m. north wing", "billing at 08:00 north wing", True),
        ("billing at 8 a.m. PST north wing", "billing at 08:00 PST north wing", True),
        ("billing at 8 a. m. east 1", "billing at 08:00 west 1", False),
        ("billing at 8 am UTC east 1", "billing at 08:00Z east 2", False),
        ("billing at 8 am UTC", "shipping at 08:00Z", False),
        ("billing at 8 pm UTC", "billing at 08:00Z", False),
        ("billing at 8 am UTC", "billing at 08:00-07:00", False),
        ("billing at 8 am", "billing at 08:00Z", False),
        ("billing at 8:00 am", "billing at 08:00:01", False),
    ],
)
async def test_only_the_same_service_and_clock_keep_a_measurement_dispute(
    row_env: NS, linked: bool, reverse: bool, link: str, left: str, right: str, same: bool
) -> None:
    a = f"The retry delay changed from 2ms to 1ms{link}{left}."
    b = f"The retry delay is 2ms{link}{right}."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("manual_review")
    if same == linked:
        assert not row_env.acted
    else:
        assert row_env.acted == [(cr.FLAG if same else cr.CLEAR, "m1", "m2")]


@pytest.mark.parametrize("other", ["in staging", "on node 2", "in production for billing"])
def test_a_date_on_the_new_reading_keeps_distinct_sites(other: str) -> None:
    from server.memory.domain.conflicts import multiple_targets

    first = "in production for shipping" if "billing" in other else "in production"
    assert multiple_targets(f"The retry delay changed from 2ms {first} to 1ms {other} on March 12.")


def test_a_date_on_a_repeated_site_stays_with_the_claim() -> None:
    from server.memory.domain.conflicts import current_claims, same_content_words

    changed = "The retry delay changed from 2ms in production to 1ms in production on March 12."
    peer = "The retry delay is 1ms in production on March 13."
    assert "March 12" in current_claims(changed, peer)[0]
    assert not same_content_words(changed, peer)


async def _check_one_reading(
    row_env: NS, reverse: bool, amount: int, first: str, second: str
) -> None:
    from server.memory.domain.conflicts import same_content_words

    agrees = amount == 1
    assert same_content_words(first, second) is agrees
    _pair_values(row_env, *((second, first) if reverse else (first, second)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "update" if agrees else "unrelated", 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted
    assert row_env.audits[0][0]["reason"] == (
        "same_current_value" if agrees else "different_values"
    )


@pytest.mark.parametrize("policy", ["manual_review", "newest_wins"])
@pytest.mark.parametrize("binding", ["unchanged", "other", "any", "incomplete"])
async def test_a_queued_update_checks_the_exception_after_rereading_both_notes(
    row_env: NS, policy: str, binding: str
) -> None:
    from server.core.hashing import sha256_value_json

    row_env.mem.memory_key = "new_key"
    row_env.heads["m2"].memory_key = "old_key"
    row_env.peers[0]["memory_key"] = "old_key"
    _pair_values(row_env, "The office is in Rome.", "The office is in Paris.")
    h = sha256_value_json(row_env.mem.value_text)
    other = sha256_value_json(row_env.heads["m2"].value_text)
    row_env.exceptions["old_key"] = {
        "unchanged": (h, other),
        "any": ("", ""),
        "other": (h, h),
        "incomplete": (h, ""),
    }[binding]
    await _resolve(policy)
    if binding in ("any", "unchanged"):
        assert not row_env.acted
    else:
        assert row_env.acted == [(cr.FLAG if policy == "manual_review" else cr.RETIRE, "m1", "m2")]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize(
    ("left", "right", "opposed"),
    [
        (
            "The request was approved. Now it is public.",
            "The request was denied. Now it is public.",
            True,
        ),
        (
            "The product was approved for import. It is now available.",
            "The product was denied import. It is now available.",
            True,
        ),
        (
            "The queue was enabled. It is now open to everyone.",
            "The queue was disabled. It is now open to everyone.",
            True,
        ),
        (
            "The reports were accepted. They are now ready.",
            "The reports were declined. They are now ready.",
            True,
        ),
        ("The queue was enabled. It is now disabled.", "The queue is disabled.", False),
        ("The retry policy is on for billing.", "The retry policy is off for billing.", True),
        ("The retry policy is on for billing.", "The retry policy is off for billing", True),
        (
            "The retry policy for billing is on in production.",
            "The retry policy is off for billing in production.",
            True,
        ),
        (
            "The retry policy for billing is currently on in production.",
            "The retry policy is off in production for billing.",
            True,
        ),
        (
            "The retry policy for billing is now on in production.",
            "The retry policy is off in production. This applies to billing.",
            True,
        ),
        (
            "The retry policy is on for billing in production.",
            "The retry policy is off. This applies to billing in production.",
            True,
        ),
        ("The retry policy is on for billing.", "The retry policy for billing is now off.", True),
        (
            "The retry policy for billing is on.",
            "The Retry Policy is currently off for billing.",
            True,
        ),
        ("The retry policy is on for billing.", "The Retry Policy for billing is off.", True),
        (
            "The retry policy for billing is now on.",
            "The retry policy is off. This applies to billing.",
            True,
        ),
        ("The retry policy is on for billing.", "The retry policy is now off for billing.", True),
        (
            "The retry policy is on for billing.",
            "The Retry Policy for billing was on, now off.",
            True,
        ),
        ("The retry policy is on for billing.", "The retry policy for billing is off", True),
        ("The retry policy is on for billing.", "The retry policy for shipping is off", False),
        ("The request was approved.", "The request was denied", True),
        ("The request was approved?", "The request was denied", False),
        ("The retry policy is on for billing.", "The retry policy is off for shipping", False),
        (
            "The timeout is 1ms. The retry policy is on for billing",
            "The timeout is 1ms. The retry policy is off. This applies to billing.",
            True,
        ),
        (
            "The retry policy is on for billing.",
            "The retry policy was on. It is now off for billing.",
            True,
        ),
        (
            "The retry policy is enabled for billing.",
            "The retry policy was enabled for billing. It is now disabled for billing.",
            True,
        ),
        (
            "The retry policy is on for billing.",
            "The retry policy is off. This applies to billing.",
            True,
        ),
        (
            "The retry policy is enabled for billing.",
            "The retry policy is off. This applies to billing.",
            True,
        ),
        (
            "The timeout is 1ms. The retry policy is on for billing.",
            "The timeout is 1ms. The retry policy is off. This applies to billing.",
            True,
        ),
        (
            "The timeout is 1.0 ms. The retry policy is enabled for billing.",
            "The timeout is 1ms. The retry policy is off. This applies to billing.",
            True,
        ),
        (
            "The timeout is 1.0 ms. The retry policy is on for billing.",
            "The timeout is 1ms. The retry policy is off. This applies to shipping.",
            False,
        ),
        (
            "The timeout is 1ms. The retry policy is on for billing.",
            "The timeout is 1ms. The retry policy is off. This applies to shipping.",
            False,
        ),
        (
            "The retry policy is on for billing.",
            "The retry policy is off. This applies to shipping.",
            False,
        ),
        (
            "The retry policy is on for billing.",
            "The retry policy is off for shipping.",
            False,
        ),
        (
            "The retry policy is on for billing.",
            "The billing window is off for billing.",
            False,
        ),
        (
            "The report was approved. It is now ready.",
            "The import was denied. It is now ready.",
            False,
        ),
        ("The request was approved for export.", "The request was denied import.", False),
        ("The request was approved yesterday.", "The request was denied today.", False),
        ("The request was approved.", "The request was accepted.", False),
    ],
)
async def test_matching_decisions_survive_a_missed_subject_or_a_second_read(
    row_env: NS, reverse: bool, linked: bool, left: str, right: str, opposed: bool
) -> None:
    _pair_values(row_env, *((left, right) if reverse else (right, left)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    entry = _entry("p1", "unrelated" if linked else "contradiction", 1.0)
    row_env.answer = _answer({**entry, "same_entity": False, "same_attribute": False})
    await _resolve()
    if opposed:
        assert row_env.acted == ([] if linked else [(cr.FLAG, "m1", "m2")])
        (audit,) = row_env.audits[0]
        assert audit["reason"] == "different_values" and audit["same_entity"] is False
    elif not linked:
        assert not row_env.acted
    else:
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("prefix", ["", "The timeout is 1ms. "])
@pytest.mark.parametrize(
    "billing",
    [
        "The retry policy for billing is on.",
        "The retry policy for billing is currently on.",
        "The retry policy is on for billing.",
    ],
)
async def test_a_shared_environment_keeps_both_services(
    row_env: NS, reverse: bool, prefix: str, billing: str
) -> None:
    scope = " This applies to production."
    left = prefix + billing + scope
    right = prefix + "The retry policy for shipping is off." + scope
    _pair_values(row_env, *((right, left) if reverse else (left, right)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "update", 1.0))
    await _resolve("newest_wins")
    assert all(action != cr.RETIRE for action, *_ in row_env.acted)
    assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("prefix", ["", "The timeout is 1ms. "])
@pytest.mark.parametrize(
    "billing",
    [
        "The retry policy is on for billing.",
        "The retry policy is on. This applies to billing.",
        "The retry policy for billing is on.",
    ],
)
async def test_a_service_before_the_verb_cannot_replace_another_service(
    row_env: NS, reverse: bool, prefix: str, billing: str
) -> None:
    other = "The retry policy for shipping is off."
    left, right = prefix + billing, prefix + other
    _pair_values(row_env, *((right, left) if reverse else (left, right)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "update", 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted
    assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("same_service", [False, True])
@pytest.mark.parametrize("verdict", ["unrelated", "update"])
@pytest.mark.parametrize(
    ("first", "second", "conversion"),
    [
        (
            "The retry delay is 12 ms for billing.",
            "The retry delay for billing changed from 12 ms to 40 seconds.",
            True,
        ),
        (
            "The retry delay for billing is 12 ms.",
            "The retry delay changed from 12 ms to 40 seconds for billing.",
            True,
        ),
        (
            "The retry delay changed from 12 ms to 50 ms for billing.",
            "The retry delay for billing changed from 12 ms to 40 seconds.",
            True,
        ),
        (
            "The retry delay for billing was 12 ms, now 40 seconds.",
            "The retry delay is 12 ms for billing.",
            True,
        ),
        (
            "The retry delay for billing is 40 seconds, up from 12 ms.",
            "The retry delay is 12 ms for billing.",
            True,
        ),
        (
            "The retry policy for billing is on in production.",
            "The retry policy is off for billing in production.",
            False,
        ),
        (
            "The retry policy for billing is currently on in production.",
            "The retry policy is off in production for billing.",
            False,
        ),
        (
            "The retry policy for billing is now on in production.",
            "The retry policy is off in production. This applies to billing.",
            False,
        ),
        (
            "The retry policy is on for billing in production.",
            "The retry policy is off. This applies to billing in production.",
            False,
        ),
    ],
)
async def test_the_service_stays_with_the_state_or_conversion(
    row_env: NS,
    reverse: bool,
    same_service: bool,
    verdict: str,
    first: str,
    second: str,
    conversion: bool,
) -> None:
    if not same_service:
        second = second.replace("billing", "shipping")
    _pair_values(row_env, *((second, first) if reverse else (first, second)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    if same_service and verdict == "update" and not conversion:
        # A confirmed update can replace the state of the same service.
        assert row_env.acted == [(cr.RETIRE, "m1", "m2")]
    elif same_service:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_values"
    elif verdict == "unrelated":
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("mode", ["cross", "weak", "update", "keys", "condition"])
async def test_opposite_decisions_still_need_an_in_scope_confident_contradiction(
    row_env: NS, mode: str
) -> None:
    _pair_values(
        row_env,
        "The request was approved. Now it is public.",
        "The request was denied. Now it is public.",
    )
    if mode == "condition":
        _pair_values(
            row_env,
            "If the request was approved, record it.",
            "If the request was denied, record it.",
        )
    if mode == "cross":
        row_env.mem.user_id = row_env.heads["m2"].user_id = "-"
    if mode == "keys":
        row_env.mem.memory_key = "approved"
        row_env.heads["m2"].memory_key = row_env.peers[0]["memory_key"] = "denied"
    entry = _entry(
        "p1", "update" if mode == "update" else "contradiction", 0.9 if mode == "weak" else 1.0
    )
    row_env.answer = _answer({**entry, "same_entity": False, "same_attribute": False})
    await _resolve()
    assert not row_env.acted


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "mode", ["same", "cross", "unsure", "different", "update", "entity", "keys", "measures"]
)
async def test_a_disputed_property_needs_a_shared_subject_and_different_values(
    row_env: NS, mode: str, reverse: bool
) -> None:
    a = "The report is ready. It was approved."
    b = "The report is ready. It was rejected."
    if mode == "different":
        b = "The report is ready. It was submitted on time."
    if mode == "measures":
        a = "The maximum retry count for batch import is 12 attempts."
        b = "The wait between retries for batch import is 30 seconds."
    if mode == "cross":
        row_env.mem.user_id = row_env.heads["m2"].user_id = "-"
    if mode == "keys":
        row_env.mem.memory_key = "approved" if reverse else "rejected"
        row_env.heads["m2"].memory_key = row_env.peers[0]["memory_key"] = (
            "rejected" if reverse else "approved"
        )
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    v = _entry(
        "p1", "update" if mode == "update" else "contradiction", 0.9 if mode == "unsure" else 1.0
    )
    row_env.answer = _answer({**v, "same_entity": mode != "entity", "same_attribute": False})
    await _resolve("newest_wins")
    if mode == "same":
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]
        (audit,) = row_env.audits[0]
        assert audit["reason"] == "different_values" and audit["same_attribute"] is False
    else:
        assert not row_env.acted


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("a", "b", "clear"),
    [
        ("The temperature is -5 degrees.", "The temperature is 5 degrees.", False),
        ("The temperature is 5 degrees.", "The temperature is −5 degrees.", False),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 is -5 degrees.",
            False,
        ),
        (
            "The temperature at station 5 is −5 degrees.",
            "The temperature at station 5 is 5 degrees.",
            False,
        ),
        (
            "The temperature at station 5 is -5 degrees.",
            "The temperature at station 5 is −5 degrees.",
            True,
        ),
        ("The temperature is 0.5 degrees.", "The temperature is -0.5 degrees.", False),
        ("The temperature is -5 degrees.", "The temperature is −5 degrees.", True),
        ("The minimum is -5 degrees.", "The maximum is 5 degrees.", True),
        ("The trip started on 2026-01-05.", "The trip ended on 2026-01-06.", True),
    ],
)
async def test_a_sign_can_be_the_only_difference_in_a_dispute(
    row_env: NS, reverse: bool, a: str, b: str, clear: bool
) -> None:
    row_env.mem.conflict_with = ["m2"]
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("manual_review")
    if clear:
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_values"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("The lead is Riley", "The lead changed from Riley to Morgan"),
        ("The lead is Taylor.", "The lead is now Dana, who took over from Taylor."),
        ("The lead is Riley.", "The lead is Morgan, previously Riley."),
        ("The alarm is at 09:00.", "The alarm moved from 09:00 to 10:00."),
        ("The temperature is -5 degrees.", "The temperature changed from -5 to 5 degrees."),
        ("The temperature is 5 degrees.", "The temperature changed from 5 to −5 degrees."),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to -5 degrees.",
        ),
        (
            "The temperature at station 5 is -5 degrees.",
            "The temperature at station 5 changed from −5 to 5 degrees.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to −5 degrees.",
        ),
        ("The temperature is −0.5 degrees.", "The temperature changed from -0.5 to 0.5 degrees."),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40 on March 12."),
        (
            "The retry limit for server 12 is 12.",
            "The retry limit for server 12 changed from 12 to 40.",
        ),
        (
            "The temperature at station 5 is 5 degrees.",
            "The temperature at station 5 changed from 5 to 15 degrees.",
        ),
        (
            "The maintainer for project Robin is Robin.",
            "The maintainer for project Robin changed from Robin to Pat.",
        ),
        (
            "The retry limit is 12.",
            "The retry limit changed from 12 to 40. Another service has a limit of 12.",
        ),
        (
            "The lead is Sam.",
            "The lead changed from Sam to Kim. Another team works with Sam.",
        ),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40 on 2025-04-12."),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40 on March 12, 2025."),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40 on 12 March 2025."),
        ("The retry limit is 12.", "The retry limit is 40. It was 12."),
        ("The timeout is 1.2 ms.", "The timeout changed from 1.2 ms to 12 ms."),
        ("The timeout is 1.2ms.", "The timeout changed from 1.2ms to 12ms."),
        ("The rate is 12.", "The rate changed from 12 to 1.2."),
        ("The rate is 1.23.", "The rate changed from 1.23 to 12.3."),
        (
            "The timeout is 1 ms. The retry delay is 12 ms.",
            "The timeout is 1.0ms. The retry delay changed from 12 ms to 40 ms.",
        ),
        (
            "The limit is 5.0. The timeout is 1 ms. The retry delay is 1.2 ms.",
            "The limit is 5. The timeout is 1.0ms. The retry delay changed from 1.2 ms to 12 ms.",
        ),
        (
            "The limit is 1/2 second.",
            "The limit changed from 1/2 second to 1/3 second.",
        ),
        (
            "The limit is 3/4.",
            "The limit changed from 3/4 to 4/5.",
        ),
        (
            "The limit is -1/3s.",
            "The limit changed from -1/3s to -2/3s.",
        ),
        (
            "The retry limit is 12 attempts per batch.",
            "The retry limit is 40 attempts per batch. It was 12 attempts per batch.",
        ),
        (
            "The retry limit is 12 requests per client each hour.",
            "The retry limit is 40 requests per client each hour. It was 12 requests per client each hour.",
        ),
        (
            "The retry limit is 12 per user per project per day.",
            "The retry limit changed from 12 to 40 per user per project per day.",
        ),
        (
            "The timeout is 12 seconds.",
            "The timeout is 40 seconds. It changed from 12 seconds.",
        ),
        ("The release owner is Sam.", "We switched the release owner from Sam to Pat."),
        ("The meeting is at 12:30.", "The meeting changed from 12:30 to 12:45."),
        (
            "The meeting is March 12, 2025 at 09:00.",
            "The meeting changed from March 12, 2025 to March 18, 2025 at 09:00.",
        ),
        (
            "The retry limit is 12 for billing.",
            "The retry limit is 40 instead of 12 for billing.",
        ),
        (
            "The retry limit is 12 attempts per batch for billing.",
            "The retry limit changed from 12 attempts per batch for billing"
            " to 40 attempts per batch for billing.",
        ),
        (
            "The retry limit is 12 for Billing.",
            "The retry limit is 40 instead of 12 for billing.",
        ),
        (
            "The meeting is March 12 at 09:00.",
            "The meeting changed from March 12 to March 18 at 09:00.",
        ),
        (
            "The meeting is at 09:00 on March 12.",
            "The meeting is at 10:00 on March 12 instead of 09:00.",
        ),
        (
            "The meeting is on March 12 at 09:00.",
            "The meeting is on March 18 at 09:00 instead of March 12.",
        ),
        (
            "The meeting is on Tuesday at 09:00.",
            "The meeting is on Tuesday at 10:00 instead of 09:00.",
        ),
        (
            "The meeting is at 09:00 on Tuesday.",
            "The meeting is at 09:00 on Wednesday instead of Tuesday.",
        ),
        (
            "The meeting is on Tuesday at 09:00.",
            "The meeting is at 09:00 on Wednesday instead of Tuesday.",
        ),
        (
            "The meeting is at 09:00 on March 12, 2025.",
            "The meeting is at 09:00 on March 18, 2025 instead of March 12, 2025.",
        ),
        (
            "The meeting is on March 12, 2025 at 09:00.",
            "The meeting is at 09:00 on March 18, 2025 instead of March 12, 2025.",
        ),
        (
            "The meeting is at 9 am on Friday.",
            "The meeting is on Friday at 10 am instead of 9 am.",
        ),
        (
            "The meeting is on Wednesday, March 12 at 09:00.",
            "The meeting is on Wednesday, March 12 at 10:00 instead of 09:00.",
        ),
        (
            "The meeting is at 09:00 on 3/12/2025.",
            "The meeting is at 09:00 on 3/18/2025 instead of 3/12/2025.",
        ),
        (
            "The meeting is on March 12 at 09:00.",
            "The meeting is on March 12 at 10:00 instead of 09:00.",
        ),
        (
            "The meeting is at 09:00 on March 12.",
            "The meeting is at 09:00 on March 18 instead of March 12.",
        ),
        (
            "The meeting is at 09:00 on March 12.",
            "The meeting changed from March 12 to March 18 at 09:00.",
        ),
        (
            "The meeting is March 12 at 09:00.",
            "The meeting is now at 10:00 instead of 09:00 on March 12.",
        ),
        (
            "The deadline is 2025-04-12 at 10:30.",
            "The deadline changed from 2025-04-12 to 2025-04-18 at 10:30.",
        ),
        (
            "The meeting is at 09:00 on 2025-04-12.",
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-12.",
        ),
        (
            "The meeting is at 09:00 on March 12.",
            "The meeting is now at 10:00 instead of 09:00 on March 12.",
        ),
        (
            "The meeting is at 09:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2025.",
        ),
        (
            "The meeting is at 09:00 on 12 March 2025.",
            "The meeting is now at 10:00 instead of 09:00 on 12 March 2025.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is on Tuesday at 9 a.m. instead of 8 a.m.",
        ),
        (
            "The meeting is at 8 a.m. on Tuesday.",
            "The meeting is at 8 a.m. on Wednesday instead of Tuesday.",
        ),
        (
            "The meeting is at 8 a.m. on Tuesday.",
            "The meeting is at 9 a.m. instead of 8 a.m. on Tuesday.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is on Wednesday at 8 a.m. instead of Tuesday.",
        ),
        (
            "The meeting is at 8:00 p.m. on Tuesday.",
            "The meeting is on Tuesday at 9:00 p.m. instead of 8:00 p.m.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 P.M. on tuesday instead of 8 A.M.",
        ),
        (
            "The meeting is on Tuesday at 8 a.m.",
            "The meeting is at 8 A.M. on Friday instead of TUESDAY.",
        ),
        (
            "The deadline is 2027-03-11.",
            "The deadline is 2027-03-12 instead of 2027-03-11.",
        ),
    ],
)
async def test_a_quoted_change_still_needs_a_decision(
    row_env: NS, reverse: bool, linked: bool, a: str, b: str
) -> None:
    row_env.mem.memory_key = "lead/one"
    row_env.heads["m2"].memory_key = row_env.peers[0]["memory_key"] = "lead/two"
    if linked:
        row_env.mem.conflict_with = ["m2"]
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("newest_wins")
    assert row_env.acted == ([] if linked else [(cr.FLAG, "m1", "m2")])
    assert row_env.audits[0][0]["reason"] == "different_values"


@pytest.mark.parametrize("verdict", ["contradiction", "update"])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    ("previous", "change", "disputed"),
    [
        (
            "The meeting is at 09:00 on 2025-04-12.",
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-12.",
            True,
        ),
        (
            "The meeting is March 12 at 09:00.",
            "The meeting changed from March 12 to March 18 at 09:00.",
            True,
        ),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40.", True),
        (
            "The meeting is at 09:00 on Tuesday.",
            "The meeting is now at 10:00 instead of 09:00 on Tuesday.",
            True,
        ),
        (
            "The meeting is at 09:00 on 2025-04-18.",
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-12.",
            False,
        ),
        (
            "The meeting is at 09:00 on 12 March 2025.",
            "The meeting is now at 10:00 instead of 09:00 on 12 March 2025.",
            True,
        ),
        (
            "The meeting is at 09:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2026.",
            False,
        ),
        (
            "The interview is at 09:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2025.",
            False,
        ),
        (
            "The retry limit is 12 for billing.",
            "The retry limit is 40 instead of 12 for shipping.",
            False,
        ),
        ("The retry limit is 12.", "The retry limit changed from 18 to 40.", False),
        ("The timeout is 1.2ms.", "The timeout changed from 1.3ms to 12ms.", False),
        ("The timeout is 1.2 ms.", "The latency changed from 1.2 ms to 12 ms.", False),
        ("The timeout is 1.2 ms.", "The timeout changed from 1.2 ms to 1.20 ms.", False),
        (
            "The timeout is 1 ms. The retry delay is 12 ms for billing.",
            "The timeout is 1.0ms. The retry delay changed from 12 ms to 40 ms for shipping.",
            False,
        ),
        (
            "The timeout is 1 ms on Monday. The retry delay is 12 ms.",
            "The timeout is 1.0ms on Friday. The retry delay changed from 12 ms to 40 ms.",
            False,
        ),
        ("The retry limit is 40.", "The retry limit changed from 12 to 40.", False),
    ],
)
async def test_a_quoted_change_can_only_flag_when_the_judge_missed_the_subject(
    row_env: NS, reverse: bool, verdict: str, previous: str, change: str, disputed: bool
) -> None:
    _pair_values(row_env, *((previous, change) if reverse else (change, previous)))
    row_env.mem.capture_origin = row_env.heads["m2"].capture_origin = "codex"
    row_env.captured_settings["captured_conflict_policy"] = "resolver_update"
    row_env.answer = _answer(
        {**_entry("p1", verdict, 1.0), "same_entity": False, "same_attribute": False}
    )
    await _resolve("newest_wins", captured_policy="resolver_update")
    if disputed:
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]
        (entry,) = row_env.audits[0]
        assert entry["reason"] == "different_values" and entry["verdict"] == verdict
        assert entry["same_entity"] is False and entry["same_attribute"] is False
    else:
        assert not row_env.acted


@pytest.mark.parametrize(
    "verdict, policy", [("update", "newest_wins"), ("contradiction", "manual_review")]
)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The retry limit is 40 instead of 12 for billing.",
            "The retry limit is 40 instead of 12 for shipping.",
        ),
        (
            "The retry limit changed from 12 for billing to 40.",
            "The retry limit changed from 12 for shipping to 40.",
        ),
        (
            "The release owner was Sam For Billing, is now Pat.",
            "The release owner was Sam For Shipping, is now Pat.",
        ),
        (
            "The timeout is 12, down from 20 for uploads.",
            "The timeout is 12, down from 20 for downloads.",
        ),
        (
            "The retry limit is 12. This applies to billing.",
            "The retry limit changed from 12 to 40. This applies to shipping.",
        ),
        (
            "Read the note. The retry policy is on for billing. Contact Pat.",
            "Read the note. The retry policy changed from on to off for shipping. Contact Pat.",
        ),
        (
            "Read the note. The retry limit is 12 attempts per batch for billing.",
            "Read the note. The retry limit changed from 12 attempts per batch to 40 attempts per batch."
            " This applies to shipping.",
        ),
        (
            "The retry limit changed from 20 to 12. This applies to billing.",
            "The retry limit changed from 16 to 40. This applies to shipping.",
        ),
    ],
)
async def test_a_verdict_cannot_replace_the_limit_of_another_service(
    row_env: NS, verdict: str, policy: str, reverse: bool, first: str, second: str
) -> None:
    from server.memory.domain.conflicts import current_claims

    left, right = current_claims(first, second)
    assert left != right
    _pair_values(row_env, *((second, first) if reverse else (first, second)))
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    counts = await _resolve(policy)
    assert not row_env.acted and counts.skipped_no_action == 1
    (entry,) = row_env.audits[0]
    assert entry["action"] == cr.NOTHING and entry["reason"] == "different_targets"


@pytest.mark.parametrize(
    "verdict, policy", [("update", "newest_wins"), ("contradiction", "manual_review")]
)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("The report is ready. It was approved.", "The report is ready. It was rejected."),
        ("Our flight went from London to Paris.", "Our flight went from Berlin to Paris."),
        (
            "The maintenance window went from 8 to 10 pm.",
            "The maintenance window went from 9 to 10 pm.",
        ),
        ("The outage went from 8 to 10:30.", "The outage went from 9 to 10:30."),
        (
            "The trip went from 8 December to 26 December.",
            "The trip went from 9 December to 26 December.",
        ),
        ("The outage went from 8 Sep to 30 Sep.", "The outage went from 9 Sep to 30 Sep."),
        ("The road closure went from 5 km to 8 km.", "The road closure went from 4 km to 8 km."),
        (
            "The mountain trail rose from 1200 ft to 1700 ft.",
            "The mountain trail rose from 1500 ft to 1700 ft.",
        ),
        ("The road dropped from 1200 ft to 900 ft.", "The road dropped from 1500 ft to 900 ft."),
        ("The river fell from 1500 m to 700 m.", "The river fell from 1300 m to 700 m."),
        ("The path rose from 8 to 16 metres.", "The path rose from 11 to 16 metres."),
        ("Repairs moved from 4 mi to 10 mi.", "Repairs moved from 6 mi to 10 mi."),
        (
            "The alert went from 12 seconds to 30 seconds.",
            "The alert went from 18 seconds to 30 seconds.",
        ),
        ("The outage went from 210 ms to 450 ms.", "The outage went from 250 ms to 450 ms."),
        (
            "The retry limit changed from 12 to 40, then returned to its original value.",
            "The retry limit changed from 18 to 40, then returned to its original value.",
        ),
        (
            "The cap changed from 12 to 40 before returning to its old value.",
            "The cap changed from 18 to 40 before returning to its old value.",
        ),
        (
            "The retry limit changed from 12 to 40 but was reset to its prior value.",
            "The retry limit changed from 18 to 40 but was reset to its prior value.",
        ),
        ("The report is ready, previously approved.", "The report is ready, previously rejected."),
        ("The report is ready, formerly approved.", "The report is ready, formerly rejected."),
        ("The gate is open, previously accepted.", "The gate is open, previously refused."),
        (
            "The order number is 25, previously 15 days.",
            "The order number is 25, previously 20 days.",
        ),
        (
            "The policy is now public, previously allowed.",
            "The policy is now public, previously blocked.",
        ),
        (
            "The train moved from 14 Street to 34 Street.",
            "The train moved from 23 Street to 34 Street.",
        ),
        ("The workshop went from 1000 to 1700.", "The workshop went from 1100 to 1700."),
        (
            "The outage went from 1000 HKT to 1200 HKT.",
            "The outage went from 1100 HKT to 1200 HKT.",
        ),
        ("The project went from 1999 to 2024.", "The project went from 2000 to 2024."),
        ("The conference went from 1300 to 1600.", "The conference went from 1430 to 1600."),
        ("Maintenance went from 1300 to 1600.", "Maintenance went from 1330 to 1600."),
        ("The handover went from 2100 to 600.", "The handover went from 2200 to 600."),
        (
            "The exhibition went from 1100 BRT to 1440 BRT.",
            "The exhibition went from 1200 BRT to 1440 BRT.",
        ),
        ("The exhibition went from 1897 to 1901.", "The exhibition went from 1898 to 1901."),
        ("The reign went from 1567 to 1582.", "The reign went from 1568 to 1582."),
        (
            "The train went from 14 Street to 34 Street.",
            "The train went from 23 Street to 34 Street.",
        ),
        (
            "The traveler went from 125 Street to 181 Street.",
            "The traveler went from 145 Street to 181 Street.",
        ),
        ("The driver went from 35 Road to 50 Road.", "The driver went from 45 Road to 50 Road."),
        (
            "The maintenance window went from 0800 UTC to 1100 UTC.",
            "The maintenance window went from 0900 UTC to 1100 UTC.",
        ),
        ("The shift went from 2100 GMT to 0600 GMT.", "The shift went from 2200 GMT to 0600 GMT."),
        ("The event went from 8 CET to 10 CET.", "The event went from 9 CET to 10 CET."),
        (
            "The maintenance window went from 0800 to 1100.",
            "The maintenance window went from 0900 to 1100.",
        ),
        ("The outage went from 830 to 2400.", "The outage went from 930 to 2400."),
        (
            "The outage went from 0830 hours to 2300 hours.",
            "The outage went from 0930 hours to 2300 hours.",
        ),
        ("The trip went from 8 April to 22 April.", "The trip went from 9 April to 22 April."),
        ("The shift went from 830 PDT to 1730 PDT.", "The shift went from 930 PDT to 1730 PDT."),
        ("The tour went from 8 Sept to 26 Sept.", "The tour went from 9 Sept to 26 Sept."),
        (
            "The backup window went from 0830Z to 1100Z.",
            "The backup window went from 0930Z to 1100Z.",
        ),
        (
            "The train is now on time. It moved from Rome.",
            "The train is now on time. It moved from Berlin.",
        ),
        (
            "The service is now back online. It moved from Paris.",
            "The service is now back online. It moved from Madrid.",
        ),
        ("The train moved from Seoul to Busan.", "The train moved from Daegu to Busan."),
        ("The report was rejected. Now send it.", "The report was approved. Now send it."),
        ("The report was approved. It is now ready.", "The report was rejected. It is now ready."),
        (
            "The reports were accepted. They are now ready.",
            "The reports were declined. They are now ready.",
        ),
        (
            "The request was approved. Now it is public.",
            "The request was denied. Now it is public.",
        ),
        (
            "The report was approved, but is now ready.",
            "The report was rejected, but is now ready.",
        ),
        (
            "The gate was open. It is now locked for inspection.",
            "The gate was closed. It is now locked for inspection.",
        ),
        ("The transfer was $50. It is now 6 pm.", "The transfer was $80. It is now 6 pm."),
        (
            "The queue was enabled. It is now open to everyone.",
            "The queue was disabled. It is now open to everyone.",
        ),
        ("The report was rejected, now send it.", "The report was approved, now send it."),
        ("The server was online. Now open a ticket.", "The server was offline. Now open a ticket."),
        (
            "The batch limit was 40. Now 7 jobs are pending.",
            "The batch limit was 20. Now 7 jobs are pending.",
        ),
        (
            "The queue was enabled, now open the panel.",
            "The queue was disabled, now open the panel.",
        ),
        (
            "The status was off. Now on-call staff can read it.",
            "The status was on. Now on-call staff can read it.",
        ),
        (
            "The outage went from 09:00 to 10:00.",
            "The outage went from 08:00 to 10:00.",
        ),
        ("The check went from 9 am to 2 pm.", "The check went from 7 am to 2 pm."),
        (
            "The train arrived in Paris. It moved from Rome.",
            "The train arrived in Paris. It moved from Madrid.",
        ),
        (
            "The invoice for order 123 arrived. It was $40.",
            "The invoice for order 123 arrived. It was $60.",
        ),
        (
            "The price is $123. It was 40%.",
            "The price is $123. It was 60%.",
        ),
        (
            "The retry limit changed from 12 to 40, but then reverted.",
            "The retry limit changed from 18 to 40, but then reverted.",
        ),
        (
            "The retry limit changed from 12 to 40, then rolled back.",
            "The retry limit changed from 18 to 40, then rolled back.",
        ),
        (
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-12.",
            "The meeting is now at 10:00 instead of 09:00 on 2025-04-18.",
        ),
        (
            "The meeting changed from 09:00 on Friday to 10:00.",
            "The meeting changed from 09:00 on Tuesday to 10:00.",
        ),
        (
            "The retry limit changed from 12 yesterday to 40.",
            "The retry limit changed from 12 today to 40.",
        ),
        (
            "The release owner changed from Sam in London to Pat.",
            "The release owner changed from Sam in Paris to Pat.",
        ),
        (
            "The release owner changed from Sam IN London to Pat.",
            "The release owner changed from Sam IN Paris to Pat.",
        ),
        (
            "The office is now in Rome. It moved from Paris In June.",
            "The office is now in Rome. It moved from Paris In July.",
        ),
        (
            "The meeting is now at 10:00 instead of 09:00 on March 12.",
            "The meeting is now at 10:00 instead of 09:00 on March 18.",
        ),
        (
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2026.",
        ),
        (
            "The alarm is at 10:00 instead of 09:00 tomorrow.",
            "The alarm is at 10:00 instead of 09:00 today.",
        ),
        (
            "The office is now in Rome. It moved from Paris in June.",
            "The office is now in Rome. It moved from Paris in July.",
        ),
        (
            "The guide is enabled instead of disabled for writer.",
            "The guide is enabled instead of disabled for reader.",
        ),
        (
            "Use the backup instead of the primary overnight.",
            "Use the backup instead of the primary today.",
        ),
        (
            "The meeting changed from noon to 09:00 on March 12.",
            "The meeting changed from noon to 09:00 on March 18.",
        ),
        (
            "The deadline changed from Monday to midnight on March 12.",
            "The deadline changed from Monday to midnight on March 18.",
        ),
        (
            "The alarm changed from 8 am to 9 am on 2025-04-12.",
            "The alarm changed from 8 am to 9 am on 2025-04-18.",
        ),
        (
            "The train is now in transit. It moved from Rome.",
            "The train is now in transit. It moved from London.",
        ),
        (
            "The train is now in Berlin. It moved from Rome.",
            "The train is now in Berlin. It moved from London.",
        ),
        ("The driver went from 9 to 7 Card Street.", "The driver went from 3 to 7 Card Street."),
        (
            "The rate changed from 12 to 40, then back.",
            "The rate changed from 17 to 40, then back.",
        ),
        (
            "The responses were accepted. Now we can ship.",
            "The responses were refused. Now we can ship.",
        ),
    ],
)
async def test_an_independent_predicate_is_not_an_old_value(
    row_env: NS, verdict: str, policy: str, reverse: bool, first: str, second: str
) -> None:
    _pair_values(row_env, *((second, first) if reverse else (first, second)))
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve(policy)
    assert row_env.acted == [(cr.FLAG if policy == "manual_review" else cr.RETIRE, "m1", "m2")]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize(
    ("one", "two"),
    [
        (
            "The retry limit is 40 instead of 12 for the billing service.",
            "The retry limit is 40 instead of 12 for the shipping service.",
        ),
        (
            "The retry limit changed from 12 for the billing service to 40.",
            "The retry limit changed from 12 for the shipping service to 40.",
        ),
        (
            "The retry limit is 40 attempts, up from 12 attempts for billing.",
            "The retry limit is 40 attempts, up from 12 attempts for shipping.",
        ),
        (
            "The release owner changed from Sam to Pat in London.",
            "The release owner changed from Sam to Pat in Berlin.",
        ),
        (
            "The retry limit is 40. This applies to billing.",
            "The retry limit is 40. This applies to shipping.",
        ),
        (
            "The retry limit changed from 20 to 12. This applies to billing.",
            "The retry limit changed from 16 to 40. This applies to shipping.",
        ),
        (
            "The retry limit changed from 20 to 12 for billing.",
            "The retry limit changed from 16 to 40. This applies to shipping.",
        ),
        (
            "The release owner was Sam in New York, is now Pat.",
            "The release owner was Sam in New Jersey, is now Pat.",
        ),
        (
            "The maximum retry count for the billing service is 12.",
            "The maximum retry count for the shipping service changed from 20 to 40.",
        ),
        (
            "The maximum retry count is 12.",
            "The maximum retry count changed on server 1 from 12 to 40.",
        ),
        (
            "The maximum retry count for the billing service is 12.",
            "The maximum retry count for the shipping service changed from 12 to 40.",
        ),
        (
            "The retry limit is 12 for billing.",
            "The retry limit is 40 instead of 12 for shipping.",
        ),
        (
            "The retry limit is 40 instead of 12 for billing.",
            "The retry limit is 40 instead of 12 for shipping.",
        ),
        (
            "The retry limit changed from 12 for billing to 40.",
            "The retry limit changed from 12 for shipping to 40.",
        ),
        (
            "The timeout is 20 seconds for the billing service.",
            "The timeout changed from 20 to 40 seconds for the shipping service.",
        ),
        (
            "The retry limit is 40, up from 12 in Asia.",
            "The retry limit is 40, up from 12 in Europe.",
        ),
        (
            "The meeting is now at 10:00 instead of 09:00 on March 4.",
            "The meeting is now at 10:00 instead of 09:00 on March 6.",
        ),
        (
            "The meeting is at 09:00 on March 12, 2025.",
            "The meeting is now at 10:00 instead of 09:00 on March 12, 2026.",
        ),
        (
            "The meeting is at 09:00 on Friday.",
            "The meeting is now at 10:00 instead of 09:00 on Monday.",
        ),
        (
            "The release owner changed from Sam in London to Pat.",
            "The release owner changed from Sam in Berlin to Pat.",
        ),
        (
            "The release owner was Sam For Billing, is now Pat.",
            "The release owner was Sam For Shipping, is now Pat.",
        ),
    ],
)
async def test_a_change_to_one_service_leaves_another_alone(
    row_env: NS, reverse: bool, linked: bool, one: str, two: str
) -> None:
    _pair_values(row_env, *((one, two) if reverse else (two, one)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve()
    assert row_env.acted == ([(cr.CLEAR, "m1", "m2")] if linked else [])


@pytest.mark.parametrize("inline", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("verdict", ["update", "unrelated"])
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "The retry limit is 12 attempts per batch.",
            "The retry limit changed from 12 to 40 attempts per batch.",
        ),
        ("The retry limit is 12 on Monday.", "The retry limit changed from 12 to 40 on Monday."),
        ("The retry limit is 12 per user per day.", "The retry limit is 40 per user per day."),
        ("The retry policy is enabled.", "The retry policy is disabled."),
        ("The retry policy is enabled.", "The retry policy is enabled."),
        ("The retry policy is enabled.", "The retry policy was enabled. It is now disabled."),
        ("The retry policy is on.", "The retry policy is off. It was on."),
        ("The retry limit is 12 attempts per batch.", "The retry limit is 12 attempts per batch."),
        ("The retry limit is 12 per day.", "The retry limit is 12 per day."),
        (
            "The retry limit is 12 requests per client each hour.",
            "The retry limit is 12 requests per client each hour.",
        ),
        ("The retry limit is 12. It was 20.", "The retry limit is 40. It was 12."),
    ],
)
async def test_an_explicit_service_survives_the_measurement(
    row_env: NS, reverse: bool, linked: bool, verdict: str, first: str, second: str, inline: bool
) -> None:
    a = first.replace(".", " for billing.", 1) if inline else first + " This applies to billing."
    b = second.replace(".", " for shipping.", 1) if inline else second + " It applies to shipping."
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    if linked and verdict == "unrelated":
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    else:
        assert not row_env.acted
        assert row_env.audits[0][0]["reason"] == "different_targets"


@pytest.mark.parametrize("ending", [". This applies to billing.", " for billing."])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("verdict", ["update", "unrelated"])
@pytest.mark.parametrize(
    ("one", "two", "reason"),
    [
        (
            "The minimum order size is 12 items.",
            "The maximum order size is 10 items.",
            "inverted_bounds",
        ),
        (
            "The minimum retry rate is 40 per day.",
            "The maximum retry rate is 12 per day.",
            "inverted_bounds",
        ),
        (
            "The minimum retry rate is 40 events per 1000.",
            "The maximum retry rate is 12 events per 1000.",
            "inverted_bounds",
        ),
        (
            "The minimum retry rate is 40 events per 1000.",
            "The maximum retry rate is 12 events per 1000. It was 40 events per 1000.",
            "inverted_bounds",
        ),
        (
            "The minimum retry rate is 8 rows per tenant_id.",
            "The maximum retry rate is 12 rows per tenant_id. It was 8 rows per tenant_id.",
            "compatible_bounds",
        ),
        (
            "The minimum retry count is 4.",
            "The maximum retry count is 12.",
            "compatible_bounds",
        ),
        (
            "The minimum error rate is 2%.",
            "The maximum error rate is 1%.",
            "inverted_bounds",
        ),
        (
            "The minimum retry rate is 8 requests per client each hour.",
            "The maximum retry rate is 12 requests per client each hour.",
            "compatible_bounds",
        ),
        (
            "The minimum order size is 10 items.",
            "The maximum order size is 12 items.",
            "compatible_bounds",
        ),
        (
            "The maximum retry count is 12 attempts.",
            "The maximum retry delay is 30 seconds.",
            "different_measures",
        ),
        (
            "The maximum retry count is 12 attempts per 1000 calls.",
            "The maximum retry delay is 30 seconds.",
            "different_measures",
        ),
        (
            "The maximum retry count is 12 attempts per 1,000 calls per hour.",
            "The maximum retry delay is 30 seconds per client.",
            "different_measures",
        ),
        (
            "The minimum retry rate is 40 events per 1000 calls.",
            "The maximum retry rate is 12 events per 1,000 calls.",
            "inverted_bounds",
        ),
        (
            "The minimum retry rate is 4 events per 1000 calls.",
            "The maximum retry rate is 12 events per 1,000 calls.",
            "compatible_bounds",
        ),
    ],
)
async def test_the_same_service_preserves_bounds_and_measures(
    row_env: NS, reverse: bool, verdict: str, one: str, two: str, reason: str, ending: str
) -> None:
    a = one.removesuffix(".") + ending
    b = two.removesuffix(".") + ending
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", verdict, 1.0))
    await _resolve("newest_wins")
    if reason != "inverted_bounds" and verdict == "unrelated":
        assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    else:
        assert row_env.audits[0][0]["reason"] == reason
        flag = verdict == "update" and reason == "inverted_bounds"
        assert row_env.acted == ([(cr.FLAG, "m1", "m2")] if flag else [])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("ending", [" for billing.", ". This applies to billing."])
@pytest.mark.parametrize(
    ("unit", "change"),
    [
        ("per day", "is 40"),
        ("events per 1000", "changed from 12 events per 1000 to 40"),
        ("requests per 1000 clients", "changed from 12 requests per 1000 clients to 40"),
        ("records per tenant_id", "was 12 records per tenant_id, now 40"),
        ("events per 12", "is 40"),
        ("per user per day", "is 40"),
        ("attempts per batch", "is 40"),
        ("requests per client each hour", "is 40"),
        ("requests per client each hour", "changed from 12 to 40"),
        ("attempts per batch", "changed from 12 attempts per batch to 40"),
        ("requests per client each hour", "changed from 12 requests per client each hour to 40"),
        ("per client per day", "changed from 12 per client per day to 40"),
        ("attempts per batch", "was 12 attempts per batch, now 40"),
        ("attempts per batch", "was 12 attempts per batch. It is now 40"),
    ],
)
async def test_linked_rates_for_the_same_service_stay_in_review(
    row_env: NS, reverse: bool, ending: str, unit: str, change: str
) -> None:
    first = f"The retry limit is 12 {unit} for billing."
    second = f"The retry limit {change} {unit}{ending}"
    _pair_values(row_env, *((first, second) if reverse else (second, first)))
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("newest_wins")
    assert not row_env.acted
    assert row_env.audits[0][0]["reason"] == "different_values"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("service", ["billing", "shipping"])
@pytest.mark.parametrize(
    ("previous", "change"),
    [
        ("The retry limit is 12.", "The retry limit is 40. It was 12."),
        (
            "The retry limit is 12 attempts per batch.",
            "The retry limit is 40 attempts per batch. It was 12 attempts per batch.",
        ),
        (
            "The retry limit is 12 requests per client each hour.",
            "The retry limit is 40 requests per client each hour. It was 12 requests per client each hour.",
        ),
        (
            "The retry limit is 12 per user per project per day.",
            "The retry limit changed from 12 to 40 per user per project per day.",
        ),
        (
            "The timeout is 12 seconds.",
            "The timeout is 40 seconds. It changed from 12 seconds.",
        ),
        (
            "The retry limit is 12 attempts per batch.",
            "The retry limit changed from 12 to 40 attempts per batch.",
        ),
        ("The retry limit is 12.", "The retry limit changed from 12 to 40."),
        ("The retry limit is 12.", "The retry limit was 12, now 40."),
        ("The retry limit is 12.", "The retry limit is 40, up from 12."),
        ("The timeout is 12.", "The timeout was 12, now 40ms."),
        ("The timeout is 12.", "The timeout was 12, now 40 seconds."),
        ("The retry limit is 12.", "The retry limit is 40 instead of 12."),
        ("The timeout is 12 seconds.", "The timeout changed from 12 to 40 seconds."),
        (
            "The retry limit is 12 attempts per batch.",
            "The retry limit changed from 12 attempts per batch to 40 attempts per batch.",
        ),
        ("The release owner is Sam.", "The release owner changed from Sam to Pat."),
    ],
)
async def test_a_change_only_replaces_the_value_in_its_service(
    row_env: NS,
    reverse: bool,
    linked: bool,
    service: str,
    previous: str,
    change: str,
) -> None:
    first = previous + " This applies to billing."
    second = change + f" This applies to {service}."
    _pair_values(row_env, *((first, second) if reverse else (second, first)))
    if linked:
        row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("newest_wins")
    if service == "billing":
        assert row_env.acted == ([] if linked else [(cr.FLAG, "m1", "m2")])
        assert row_env.audits[0][0]["reason"] == "different_values"
    else:
        assert row_env.acted == ([(cr.CLEAR, "m1", "m2")] if linked else [])


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "tail",
    [
        ", then returned to its original value.",
        " before returning to its old value.",
        " but was reset to its prior value.",
        ", then rolled back.",
        ", then rolled back to its original value.",
        ", then switched back to the initial value.",
        ", then went back to its old value.",
        ", then moved back to the previous value.",
        ", then rolled back to the original limit.",
        ", then returned to the original setting.",
    ],
)
@pytest.mark.parametrize("case", ["same", "other", "distinct", "explicit", "disputed"])
async def test_only_a_return_to_different_starting_values_keeps_the_pair_open(
    row_env: NS, reverse: bool, tail: str, case: str
) -> None:
    if case == "explicit":
        tail = ", then rolled back to 35."
    a = "The retry limit changed from 12 to 40" + tail
    b = a.replace("12", "18") if case != "same" else a
    if case == "other":
        b = b.replace("retry", "request")
    if reverse:
        a, b = b, a
    if case == "distinct":
        row_env.mem.memory_key = "limit/18" if reverse else "limit/12"
        key = "limit/12" if reverse else "limit/18"
        row_env.heads["m2"].memory_key = row_env.peers[0]["memory_key"] = key
    _pair_values(row_env, a, b)
    row_env.mem.conflict_with = ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 1.0))
    await _resolve("manual_review")
    assert row_env.acted == ([] if case == "disputed" else [(cr.CLEAR, "m1", "m2")])


@pytest.mark.parametrize(
    "mode", ["quote", "cross", "allowed", "ordinary", "weak", "other", "renamed"]
)
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("verdict", ["unrelated", "update", "contradiction"])
async def test_a_named_handoff_needs_review_even_if_the_judge_misses_the_subject(
    row_env: NS, mode: str, reverse: bool, verdict: str
) -> None:
    a = "The current lead of the reporting team is Taylor."
    b = "The current lead of the reporting team is now Dana, who took over from Taylor."
    if mode == "ordinary":
        b = "The current lead of the reporting team is Dana."
    if mode == "other":
        b = "The current lead of the data team is now Dana, who took over from Taylor."
    if mode == "renamed":
        b = "The current lead of the reporting team is now Dana, who took over from Chris."
    if mode == "cross":
        row_env.mem.user_id = row_env.heads["m2"].user_id = "-"
    row_env.mem.memory_key = "lead/one"
    row_env.heads["m2"].memory_key = row_env.peers[0]["memory_key"] = "lead/two"
    if mode == "allowed":
        row_env.exceptions["lead/two"] = ("", "")
    _pair_values(row_env, *((a, b) if reverse else (b, a)))
    entry = _entry("p1", verdict, 0.92 if mode == "weak" else 1.0)
    if verdict != "unrelated":
        entry["same_entity"] = False
    row_env.answer = _answer(entry)
    await _resolve("manual_review")
    if mode == "quote":
        assert row_env.acted == [(cr.FLAG, "m1", "m2")]
        assert row_env.audits[0][0]["reason"] == "different_values"
    else:
        assert not row_env.acted


@pytest.mark.parametrize(
    ("answer", "policy", "want"),
    [
        (_entry("p1", "update", 0.96), "newest_wins", cr.FLAG),
        (_entry("p1", "update", 0.99), "auto_reinforce", cr.RETIRE),
        (_entry("p1", "update", 0.95), "auto_reinforce", cr.FLAG),
        (_entry("p1", "update", 0.99), "manual_review", cr.FLAG),
        (_entry("p1", "contradiction", 0.95), "newest_wins", cr.FLAG),
        (_entry("p1", "elaboration", 0.95), "newest_wins", cr.CLEAR),
    ],
)
async def test_each_verdict_branch_acts_on_the_pair(
    row_env: NS, answer: dict[str, Any], policy: str, want: str
) -> None:
    row_env.answer = _answer(answer)
    if want == cr.CLEAR:  # a clear needs a flag between the pair
        row_env.mem.conflict_with = ["m2"]
    await _resolve(policy)
    assert row_env.acted == [(want, "m1", "m2")]


@pytest.mark.parametrize(
    "answer",
    [
        _answer(_entry("p1", "update", 0.85)),
        _answer({**_entry("p1", "update", 0.99), "same_entity": False}),
    ],
)
async def test_an_unsure_or_self_contradicting_answer_changes_nothing_but_stamps(
    row_env: NS, answer: str
) -> None:
    row_env.answer = answer
    counts = await _resolve()
    assert row_env.acted == [] and row_env.audits == []
    assert row_env.stamped == ["office_city"], "judged once: the row leaves the queue"
    assert counts.skipped_no_action == 1


def _open_pair(e: NS, *, user_id: str = "u") -> None:
    e.mem.status = e.heads["m2"].status = "conflicted"
    e.mem.user_id = e.heads["m2"].user_id = user_id
    e.mem.conflict_with = ["m2"]
    e.heads["m2"].conflict_with = ["m1"]
    e.peers[0].update(status="conflicted", user_id=user_id, conflict_with=["m1"])


@pytest.mark.parametrize(
    ("entry", "user_id", "reason"),
    [
        (_entry("p1", "update", 0.94), "u", "low_confidence"),
        (_entry("p1", "contradiction", 0.93), "u", "low_confidence"),
        (_entry("p1", "unrelated", 0.89), "-", "low_confidence"),
        (_entry("p1", "update", 0.99), "-", "different_sessions"),
        (_entry("p1", "contradiction", 1.0), "-", "different_sessions"),
        ({**_entry("p1"), "same_entity": False}, "u", "different_fact"),
        ({**_entry("p1"), "same_attribute": False}, "u", "different_fact"),
    ],
)
async def test_a_comparison_can_explain_an_open_pair_without_settling_it(
    row_env: NS, entry: dict[str, Any], user_id: str, reason: str
) -> None:
    _open_pair(row_env, user_id=user_id)
    row_env.answer = _answer({**entry, "reason": "private explanation"})
    counts = await _resolve()
    assert row_env.llm_calls == 1 and row_env.acted == []
    assert row_env.stamped == ["office_city"] and counts.skipped_no_action == 1
    assert row_env.audits == [
        [
            {
                "peer_id": "m2",
                "action": cr.NOTHING,
                "reason": reason,
                "memory_sha256": "sha-new",
                "peer_sha256": "sha-m2",
                **{k: entry[k] for k in ("verdict", "confidence", "same_entity", "same_attribute")},
            }
        ]
    ]


@pytest.mark.parametrize("change", ["hash", "pinned", "sensitive", "unlinked", "erasing", "policy"])
async def test_a_review_explanation_needs_both_current_unprotected_flags(
    row_env: NS, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    _open_pair(row_env)
    judge = resolver.judge
    row_env.answer = _answer(_entry("p1", "update", 0.85))

    async def changed(*args: Any, **kwargs: Any) -> Any:
        result = await judge(*args, **kwargs)
        peer = row_env.heads["m2"]
        if change == "erasing":
            row_env.erasing = True
        elif change == "pinned":
            peer.pinned = True
        elif change == "sensitive":
            peer.sensitivity = "high"
        elif change == "unlinked":
            peer.conflict_with = []
            peer.version += 1
        elif change == "policy":
            row_env.captured_settings["default_conflict_policy"] = "append_only"
        else:
            peer.content_sha256 = "other text"
        return result

    monkeypatch.setattr(resolver, "judge", changed)
    await _resolve()
    assert row_env.llm_calls == 1 and row_env.audits == row_env.acted == []


async def test_a_missing_answer_never_counts_as_a_comparison(row_env: NS) -> None:
    _open_pair(row_env)
    row_env.answer = _answer()
    await _resolve()
    assert row_env.llm_calls == 1 and row_env.audits == row_env.acted == row_env.stamped == []


async def test_recording_a_skip_cannot_adopt_a_lower_captured_threshold(row_env: NS) -> None:
    _open_pair(row_env)
    row_env.answer = _answer(_entry("p1", "update", 0.8))
    row_env.mem.capture_origin = "codex"
    row_env.heads["m2"].capture_origin = "claude-code"
    row_env.captured_settings = {
        "captured_conflict_policy": "resolver_update",
        "captured_conflict_confidence": 0.75,
    }
    await _resolve(captured_policy="resolver_update", captured_confidence=0.98)
    assert row_env.acted == []
    assert row_env.audits[0][0]["reason"] == "low_confidence"


@pytest.mark.parametrize("case", ["ordinary", "mixed", "disabled", "order", "eligible"])
async def test_an_open_pair_below_the_general_threshold_checks_capture_first(
    row_env: NS, case: str
) -> None:
    _open_pair(row_env)
    row_env.answer = _answer(_entry("p1", "update", 0.8))
    row_env.mem.capture_origin = "" if case == "ordinary" else "codex"
    row_env.heads["m2"].capture_origin = "" if case in ("ordinary", "mixed") else "claude-code"
    row_env.captured_settings = {
        "captured_conflict_policy": "manual_review" if case == "disabled" else "resolver_update",
        "captured_conflict_confidence": 0.75,
    }
    if case == "order":
        row_env.asserted = {"m1": _PEER_AT, "m2": _ROW_AT}
    counts = await _resolve(captured_policy="resolver_update", captured_confidence=0.75)
    assert row_env.llm_calls == 1
    pair = row_env.audits[0][0]
    if case == "eligible":
        assert counts.retired == 1
        assert pair["action"] == cr.RETIRE and pair["applied_policy"] == "captured_resolver_update"
    else:
        assert counts.skipped_no_action == 1 and row_env.acted == []
        assert pair["action"] == cr.NOTHING and pair["reason"] == "low_confidence"
        assert "applied_policy" not in pair


@pytest.mark.parametrize("bad", [_answer(), "not json", ""])
async def test_the_judge_asks_once_more_after_an_answer_with_nothing_usable(
    monkeypatch, bad: str
) -> None:
    import server.llm.client as llm_client

    answers = [bad, _answer(_entry("p1")), bad, bad]

    class LLM:
        async def complete(self, *a: Any, **k: Any) -> Any:
            return NS(text=answers.pop(0), model="m")

    monkeypatch.setattr(llm_client, "get_llm_client_without_fallback", lambda m, **kw: LLM())
    verdicts, _ = await resolver.judge(cr.Note("n", "k", "v"), _PEERS)
    assert list(verdicts) == [_PEERS[0].memory_id]
    with pytest.raises(resolver.Unanswered):
        await resolver.judge(cr.Note("n", "k", "v"), _PEERS)


async def test_a_failed_call_leaves_the_row_owed(row_env: NS, monkeypatch) -> None:
    async def boom(new: Any, notes: list[Any]) -> Any:
        raise RuntimeError("provider down")

    monkeypatch.setattr(resolver, "judge", boom)
    with pytest.raises(RuntimeError):
        await _resolve()
    assert row_env.stamped == [] and row_env.acted == []


async def test_a_pinned_row_or_peer_is_never_touched(row_env: NS) -> None:
    row_env.heads["m2"].pinned = True
    counts = await _resolve()
    assert row_env.acted == [] and counts.skipped_pinned == 1
    row_env.mem.pinned = True
    row_env.llm_calls, counts = 0, await _resolve()
    assert row_env.llm_calls == 0 and counts.skipped_pinned == 1


async def test_recall_cues_changed_before_peer_selection(row_env: NS) -> None:
    row_env.mem.version = 6
    row_env.mem.applies_when = ["billing"]
    counts = await _resolve()
    assert counts.skipped_changed == 1 and not hasattr(row_env, "cluster_kw")
    assert row_env.stamped == []


async def test_recall_cues_changed_during_peer_selection(row_env: NS, monkeypatch) -> None:
    async def cluster(*args, **kwargs):
        row_env.heads["m1"] = _mem(version=row_env.mem.version, applies_when=["billing"])
        return queue.Cluster([], frozenset())

    monkeypatch.setattr(queue, "cluster_peers", cluster)
    counts = await _resolve()
    assert counts.skipped_changed == 1 and row_env.stamped == []


def test_recall_cues_distinguish_stamps_and_retries() -> None:
    from server.memory.workers import conflict_resolver as worker

    queued = _q(applies_when=["billing"])
    key = resolver._queue_key("o", _mem(applies_when=["billing"]))
    rewritten = _q(version=6, applies_when=["inventory"])
    assert queue._same_write(queued, key)
    assert not queue._same_write(rewritten, key)
    assert worker._attempt_key(queued) != worker._attempt_key(rewritten)
    assert queue._same_write(_q(applies_when=[]), _q())


async def test_a_row_changed_since_it_was_queued_or_judged_is_skipped(row_env: NS) -> None:
    # Revised after the queue read: unstamped, its new write carries its own mark.
    row_env.mem.content_sha256 = "sha-revised"
    counts = await _resolve()
    assert counts.skipped_changed == 1 and row_env.stamped == [] and row_env.llm_calls == 0
    # The peer revised while the call ran: the pair is left alone.
    row_env.mem.content_sha256 = "sha-new"
    row_env.heads["m2"].content_sha256 = "sha-m2-revised"
    counts = await _resolve()
    assert counts.skipped_changed == 1 and row_env.acted == []


async def test_a_key_held_past_the_locks_wait_leaves_the_row_owed(
    row_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The holder may fail its own if_match or change only metadata: no new mark brings
    # the pair back, so the row is judged again. The call was paid: it counts as an
    # attempt (JudgedThenFailed), so a key held on every pass ends the row's attempts.
    from contextlib import asynccontextmanager

    from server.core.errors import PreconditionFailedError

    @asynccontextmanager
    async def busy(*a: Any) -> Any:
        raise PreconditionFailedError("busy")
        yield

    monkeypatch.setattr(resolver, "_pair_locks", busy)
    with pytest.raises(resolver.JudgedThenFailed):
        await _resolve()
    assert row_env.llm_calls == 1 and row_env.acted == [] and row_env.stamped == []


async def test_a_row_gone_or_under_append_only_is_stamped_without_a_call(row_env: NS) -> None:
    row_env.mem.status = "superseded"
    await _resolve()
    row_env.mem.status = "active"
    await _resolve(policy="append_only")
    assert row_env.llm_calls == 0 and row_env.stamped == ["office_city", "office_city"]


async def test_a_definition_is_stamped_without_a_call_however_it_was_queued(row_env: NS) -> None:
    # Owed by the delivery repair, or flagged `conflicted` by an older build: the resolver
    # never judges a definition, so it neither flags nor retires one. A dead flag is still
    # released, as for any row.
    row_env.mem.memory_type = "definition"
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2", "m9"]
    row_env.dead = {"m9"}
    await _resolve()
    assert row_env.unlinked == [("m1", ("m9",))]
    assert row_env.llm_calls == 0 and row_env.acted == [] and row_env.stamped == ["office_city"]


async def test_a_distilled_event_releases_both_sides_of_its_flags_without_a_model_call(
    row_env: NS,
) -> None:
    # Flagged before step records disputed nothing, or judged and left flagged: no judgement
    # settles the pair, so the event's turn clears both rows' flags.
    row_env.mem.source_trace = _EVENT_TRACE
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    row_env.heads["m2"].status, row_env.heads["m2"].conflict_with = "conflicted", ["m1"]
    counts = await _resolve()
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")] and counts.cleared == 1
    assert row_env.audits == [[{"peer_id": "m2", "action": cr.CLEAR, "reason": "disputes_nothing"}]]
    assert row_env.llm_calls == 0 and not hasattr(row_env, "cluster_kw")
    assert row_env.marks == [queue.RELEASED_MARK] and counts.retired == 0


@pytest.mark.parametrize("case", ["pinned", "append_only", "high_peer"])
async def test_an_event_is_released_whatever_holds_it_and_stamped_out_of_the_recheck(
    row_env: NS, case: str
) -> None:
    # A release is no judgement: a namespace's policy and a peer's label do not stop it,
    # and the stamp ends the row's turn in the recheck (a pinned row keeps its own flags,
    # in `_unlink`, and stays for a person).
    row_env.mem.source_trace = _EVENT_TRACE
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    row_env.mem.pinned = case == "pinned"
    row_env.heads["m2"].sensitivity = "high" if case == "high_peer" else ""
    await _resolve("append_only" if case == "append_only" else "newest_wins")
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")] and row_env.llm_calls == 0
    assert row_env.marks == [queue.RELEASED_MARK]


async def test_a_claims_flag_against_an_event_is_released_on_both_sides_on_its_turn(
    row_env: NS,
) -> None:
    # A claim written close to an event already released flags the pair; the claim's turn
    # clears both sides, then judges what is left as before.
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    row_env.heads["m2"] = _mem(
        "m2", session_id="s2", source_trace=_EVENT_TRACE, status="conflicted", conflict_with=["m1"]
    )
    row_env.events, row_env.peers = {"m2"}, []
    counts = await _resolve()
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")] and counts.cleared == 1
    assert row_env.audits == [[{"peer_id": "m2", "action": cr.CLEAR, "reason": "disputes_nothing"}]]
    assert row_env.llm_calls == 0 and row_env.marks == [queue.JUDGED_MARK]


async def test_a_flag_whose_event_was_rewritten_as_a_claim_is_not_released(
    row_env: NS,
) -> None:
    # Read as an event's flag, then the key was written as a claim under the same id: the
    # re-read under the locks leaves the pair to be judged.
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    row_env.heads["m2"] = _mem("m2", session_id="s2", status="conflicted", conflict_with=["m1"])
    row_env.events, row_env.peers = {"m2"}, []
    counts = await _resolve()
    assert row_env.acted == [] and row_env.audits == [] and counts.cleared == 0


async def test_a_busy_key_on_a_later_pair_still_audits_the_pairs_released(
    row_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_env.mem.source_trace = _EVENT_TRACE
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2", "m3"]
    row_env.heads["m3"] = _mem("m3", session_id="s3", status="conflicted", conflict_with=["m1"])

    @asynccontextmanager
    async def locks(org: str, namespace: str, row: Any, peer: Any) -> AsyncIterator[None]:
        if peer.memory_id == "m3":
            raise PreconditionFailedError("key busy")
        yield

    monkeypatch.setattr(resolver, "_pair_locks", locks)
    counts = await _resolve()
    assert row_env.audits == [[{"peer_id": "m2", "action": cr.CLEAR, "reason": "disputes_nothing"}]]
    assert counts.skipped_changed == 1 and row_env.stamped == []  # read again next pass


async def test_an_event_rewritten_between_its_pairs_still_audits_the_pairs_released(
    row_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The distiller rewrites the event after its first pair is cleared: the second pair is
    # left, and the first clear's audit names the head it was written under.
    import copy

    row_env.mem.source_trace = _EVENT_TRACE
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2", "m3"]
    row_env.heads["m3"] = _mem("m3", session_id="s3", status="conflicted", conflict_with=["m1"])
    clear, audited = resolver._clear, []

    async def clear_then_rewrite(org: str, row: Any, peer: Any) -> bool:
        done = await clear(org, row, peer)
        rewritten = copy.copy(row_env.heads["m1"])
        rewritten.content_sha256 = "sha-redistilled"
        row_env.heads["m1"] = rewritten
        return done

    async def audit(org: str, namespace: str, row: Any, acted: list[Any], model: str) -> None:
        audited.append((row.content_sha256, acted))

    monkeypatch.setattr(resolver, "_clear", clear_then_rewrite)
    monkeypatch.setattr(resolver, "_audit", audit)
    await _resolve()
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    entry = {"peer_id": "m2", "action": cr.CLEAR, "reason": "disputes_nothing"}
    assert audited == [(row_env.mem.content_sha256, [entry])]


async def test_a_row_the_event_arm_read_that_is_no_event_is_never_judged_again(
    row_env: NS,
) -> None:
    # Its vector row carries the distiller's tags and its memory row's trace is another:
    # stamped out of the recheck, with no model call, instead of judged on every pass.
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    await _resolve(event_arm=True)
    assert row_env.llm_calls == 0 and row_env.acted == []
    assert row_env.marks == [queue.RELEASED_MARK]


async def test_an_event_keeps_its_flags_under_an_erasure_and_when_its_text_changed(
    row_env: NS,
) -> None:
    row_env.mem.source_trace = _EVENT_TRACE
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    row_env.erasing = True
    await _resolve()
    assert row_env.acted == [] and row_env.audits == []
    row_env.erasing = False
    # The head now holds another text than the queue row was read with.
    row_env.heads["m1"] = _mem(
        source_trace=_EVENT_TRACE, content_sha256="sha-other", conflict_with=["m2"]
    )
    await _resolve()
    assert row_env.acted == [] and row_env.llm_calls == 0


@pytest.mark.parametrize("kind", ["requirement", "hypothesis", "experiment"])
async def test_a_queued_kind_row_is_stamped_without_a_model_call(row_env: NS, kind: str) -> None:
    # Judged against no row under another key, as a definition is: the resolver neither
    # flags nor retires one, and an LLM update never changes a hypothesis's evidence.
    row_env.mem.memory_type = kind
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    await _resolve()
    assert row_env.llm_calls == 0 and row_env.acted == [] and row_env.stamped == ["office_city"]


async def test_a_row_rewritten_as_a_definition_before_its_prompt_costs_no_call(
    row_env: NS,
) -> None:
    # The value, and so the hash, kept: the re-read before the prompt sees the type.
    import copy

    rewritten = copy.copy(row_env.heads["m1"])
    rewritten.memory_type = "definition"
    row_env.heads["m1"] = rewritten
    await _resolve()
    assert row_env.llm_calls == 0 and row_env.acted == [] and row_env.stamped == ["office_city"]


async def test_a_pair_whose_peer_became_a_definition_is_not_acted_on(row_env: NS) -> None:
    # Rewritten while the model judged: the re-read under the key locks refuses the pair.
    import copy

    rewritten = copy.copy(row_env.heads["m2"])
    rewritten.memory_type = "definition"
    row_env.heads["m2"] = rewritten
    counts = await _resolve()
    assert row_env.llm_calls == 1 and row_env.acted == [] and counts.skipped_changed == 1


@pytest.mark.parametrize("field", ["expires_at", "valid_to"])
async def test_an_expired_or_ended_queued_row_is_stamped_without_a_call(
    row_env: NS, field: str
) -> None:
    setattr(row_env.mem, field, datetime(2020, 1, 1))
    await _resolve()
    assert row_env.llm_calls == 0 and row_env.stamped == ["office_city"]


@pytest.mark.parametrize("who", ["m1", "m2"])
async def test_a_pair_is_not_acted_on_once_either_row_has_expired(row_env: NS, who: str) -> None:
    # Judged while live; expired by the time the pair is re-read: neither row moves.
    import copy

    expired = copy.copy(row_env.heads[who])
    expired.expires_at = datetime(2020, 1, 1)
    row_env.heads[who] = expired
    counts = await _resolve()
    assert row_env.acted == [] and counts.retired == 0
    if who == "m1":
        # The judged row is re-read right before its prompt: no call at all.
        assert row_env.llm_calls == 0 and row_env.stamped == ["office_city"]
    else:
        assert row_env.llm_calls == 1 and counts.skipped_changed == 1


async def test_a_row_or_peer_labelled_high_before_the_prompt_is_never_sent(row_env: NS) -> None:
    import copy

    row_env.protected = {"m2"}
    counts = await _resolve()
    assert row_env.llm_calls == 0 and counts.judged == 0, "the only peer is protected"
    row_env.protected = set()
    high = copy.copy(row_env.mem)
    high.sensitivity = "high"
    row_env.heads["m1"] = high
    await _resolve()
    assert row_env.llm_calls == 0 and row_env.acted == []


async def test_a_peer_the_authority_no_longer_serves_is_never_sent(
    row_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Under Postgres ClickHouse's copy of a peer can trail a delete, a rewrite, a status
    # or a label: the peer goes to the model only while its head is the version read.
    from server.core import pg
    from server.memory.store import pg_memory

    key = ("o", "ns", "a", "u", "s2", "office_city")
    heads: dict[Any, Any] = {}

    async def _heads(keys: list[Any], **_k: Any) -> dict[Any, Any]:
        return {k: heads[k] for k in keys if k in heads}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", _heads)
    counts = await _resolve()
    assert row_env.llm_calls == 0 and counts.judged == 0, "the only peer is gone"
    assert row_env.stamped == ["office_city"], "an unflagged peer leaves nothing owed"
    heads[key] = {"version": 2, "redacted_at": None}
    await _resolve()
    assert row_env.llm_calls == 0, "a version since the read is not what was read"
    heads[key] = {"version": 1, "redacted_at": None}
    await _resolve()
    assert row_env.llm_calls == 1 and row_env.notes[0].value == "Office is in Paris"


@pytest.mark.parametrize(
    ("flags", "beside_a_served_peer", "held"),
    [
        pytest.param([], True, False, id="behind-unflagged-other-served"),
        pytest.param(["m2"], True, False, id="behind-unflagged-other-flagged"),
        pytest.param(["m3"], True, True, id="behind-flagged-other-served"),
        pytest.param(["m3"], False, True, id="behind-flagged-other-behind"),
    ],
)
async def test_a_peer_behind_its_delivery_holds_the_row_back_only_when_flagged(
    row_env: NS,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    beside_a_served_peer: bool,
    held: bool,
) -> None:
    # m3 is behind. Unflagged, it is left out and the row is judged against the rest; flagged,
    # the row waits with no call, whatever else the cluster holds: judging the other peers
    # now would be paid again once ClickHouse holds m3's change.
    from server.core import pg
    from server.memory.store import pg_memory

    row_env.peers.append(
        _peer_row("m3", "s3", "office_city", '"Office is in Lyon"') | {"similarity": 0.7}
    )
    row_env.heads["m3"] = _mem("m3", session_id="s3", content_sha256="sha-m3")
    served = {"s2"} if beside_a_served_peer else set()

    async def _heads(keys: list[Any], **_k: Any) -> dict[Any, Any]:
        return {k: {"version": 1, "redacted_at": None} for k in keys if k[4] in served}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", _heads)
    row_env.mem.conflict_with = flags
    counts = resolver.Counts()
    if held:
        with pytest.raises(resolver.PeerBehind):
            await resolver.resolve_row(_q(), policy="newest_wins", counts=counts)
        assert row_env.llm_calls == 0 and row_env.stamped == [] and counts.judged == 0
    else:
        assert await resolver.resolve_row(_q(), policy="newest_wins", counts=counts) is None
        assert [n.memory_id for n in row_env.notes] == ["m2"] and counts.judged == 1
        assert row_env.stamped == ["office_city"]


async def test_a_cancellation_while_acting_lets_the_act_and_its_audit_finish(
    row_env: NS, monkeypatch
) -> None:
    acting = asyncio.Event()

    async def slow_retire(org: str, namespace: str, row: Any, peer: Any, **kw: Any) -> Any:
        acting.set()
        await asyncio.sleep(0.05)
        row_env.acted.append((cr.RETIRE, row.memory_id, peer.memory_id))
        return resolver.Retired("f1", [], "a")

    monkeypatch.setattr(resolver, "_retire", slow_retire)
    task = asyncio.ensure_future(
        resolver.resolve_row(_q(), policy="newest_wins", counts=resolver.Counts())
    )
    await acting.wait()  # cancelled while it acts, however slow the judge before it
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Done by the time the cancellation returns: the next pass never overlaps it.
    assert row_env.acted == [(cr.RETIRE, "m1", "m2")]
    assert row_env.audits and row_env.audits[0][0]["action"] == cr.RETIRE
    assert row_env.stamped == [], "cut short before its stamp: judged again next pass"


async def test_a_cancellation_while_releasing_lets_the_pair_and_its_audit_finish(
    row_env: NS, monkeypatch
) -> None:
    # Cancelled inside the first pair's clear: that pair ends, with its audit row; the next
    # pair is not started and the event is not stamped, so its next turn goes on.
    row_env.mem.source_trace = _EVENT_TRACE
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2", "m3"]
    row_env.heads["m3"] = _mem("m3", session_id="s3", status="conflicted", conflict_with=["m1"])
    clearing = asyncio.Event()

    async def slow_clear(org: str, row: Any, peer: Any) -> bool:
        clearing.set()
        await asyncio.sleep(0.05)
        row_env.acted.append((cr.CLEAR, row.memory_id, peer.memory_id))
        return True

    monkeypatch.setattr(resolver, "_clear", slow_clear)
    task = asyncio.ensure_future(
        resolver.resolve_row(_q(), policy="newest_wins", counts=resolver.Counts())
    )
    await clearing.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")]
    assert row_env.audits == [[{"peer_id": "m2", "action": cr.CLEAR, "reason": "disputes_nothing"}]]
    assert row_env.stamped == []


async def test_the_recheck_clears_a_false_flag_and_judges_the_flagged_peer(row_env: NS) -> None:
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    row_env.answer = _answer(_entry("p1", "unrelated", 0.98))
    counts = await _resolve()
    assert row_env.cluster_kw["prefer"] == frozenset({"m2"})
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")] and counts.cleared == 1


async def test_a_flagged_peer_the_answer_leaves_out_keeps_the_row_owed(row_env: NS) -> None:
    # The answer judges nothing about m2, the peer the row is flagged against: stamped,
    # that flag would never be judged again.
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2"]
    row_env.answer = _answer()
    await _resolve()
    assert row_env.stamped == []


async def test_a_row_flagged_against_more_peers_than_places_stays_owed(
    row_env: NS, monkeypatch
) -> None:
    """Flagged against 3 rows with 2 places: the judged two act, the third waits."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_conflict_resolver_max_peers", 2)
    row_env.peers = [
        _peer_row(f"m{i}", f"s{i}", "office_city", f'"v{i}"') | {"similarity": 0.8} for i in (2, 3)
    ]
    for i in (2, 3):
        row_env.heads[f"m{i}"] = _mem(f"m{i}", session_id=f"s{i}", content_sha256=f"sha-m{i}")
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2", "m3", "m4", "m9"]
    row_env.flags_left = {"m4"}  # joinable, past the places (m9 never joins: no wait for it)
    row_env.answer = _answer(_entry("p1", "related", 0.95), _entry("p2", "related", 0.95))

    async def clear(org: str, row: Any, peer: Any) -> bool:
        # The next comparison sees the version written by this clear.
        rest = [mid for mid in row.conflict_with if mid != peer.memory_id]
        row_env.mem = row_env.heads["m1"] = NS(
            **(vars(row) | {"conflict_with": rest, "version": row.version + 1})
        )
        return True

    monkeypatch.setattr(resolver, "_clear", clear)
    judged = await resolver.resolve_row(_q(), policy="newest_wins", counts=resolver.Counts())
    assert judged == {"m2", "m3"} and row_env.stamped == []
    assert row_env.mem.conflict_with == ["m4", "m9"]
    row_env.flags_left = set()
    row_env.peers = [_peer_row("m4", "s4", "office_city", '"v4"') | {"similarity": 0.8}]
    row_env.heads["m4"] = _mem("m4", session_id="s4", content_sha256="sha-m4")
    row_env.answer = _answer(_entry("p1", "related", 0.95))
    judged = await resolver.resolve_row(_q(), policy="newest_wins", counts=resolver.Counts())
    assert judged is None and row_env.stamped == ["office_city"], "only m9 left: stamped"
    assert row_env.mem.conflict_with == ["m9"]


async def test_flagged_peers_not_judged_before_take_the_places_first() -> None:
    """Three flagged peers, two places: once m1 and m2 were judged, m3 gets a place."""
    flagged = [_near(f"s{i}", f"k{i}", 0.1 * i) for i in (1, 2, 3)]
    rows = [_peer_row(f"m{i}", f"s{i}", f"k{i}", "v") for i in (1, 2, 3)]
    prefer = frozenset({"m1", "m2", "m3"})
    first = await queue.cluster_peers(
        _q(), floor=0.6, limit=2, prefer=prefer, ch=_ClusterCH([], rows, flagged=flagged)
    )
    assert {p["memory_id"] for p in first.peers} == {"m1", "m2"} and first.flags_left == {"m3"}
    again = await queue.cluster_peers(
        _q(),
        floor=0.6,
        limit=2,
        prefer=prefer,
        shown=frozenset({"m1", "m2"}),
        ch=_ClusterCH([], rows, flagged=flagged),
    )
    assert "m3" in {p["memory_id"] for p in again.peers}


async def test_an_unflagged_peer_left_out_still_lets_the_row_be_stamped(row_env: NS) -> None:
    row_env.answer = _answer()
    await _resolve()
    assert row_env.stamped == ["office_city"]


async def test_a_flag_against_a_row_no_longer_live_is_cleared_with_its_audit(
    row_env: NS,
) -> None:
    # m9 was retired since it flagged the row: it never joins a cluster, so only this
    # release clears it. The live flag (m2) is judged as before.
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m2", "m9"]
    row_env.dead = {"m9"}
    row_env.answer = _answer(_entry("p1", "unrelated", 0.98))
    counts = await _resolve()
    assert row_env.unlinked == [("m1", ("m9",))]
    assert row_env.audits[0] == [{"peer_id": "m9", "action": cr.CLEAR, "reason": "peer_not_live"}]
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")] and counts.cleared == 2
    assert row_env.stamped == ["office_city"]


@pytest.mark.parametrize("case", ["target", "same_key", "flags", "undecided"])
async def test_an_ambiguous_peer_is_excluded_before_ranking(case: str) -> None:
    key = "office_city" if case == "same_key" else "first"
    rows = [_peer_row("m2", "s2", "valid", "Paris")]
    near = [_near("s2", "valid", 0.3), _near("s3", key, 0.1)]
    if case == "target":
        rows.append(_peer_row("m1", "s3", key, "London"))
    else:
        near.append(_near("s4", "other", 0.2))
        rows.append(_peer_row("m3", "s3", key, "London"))
        rows.append(_peer_row("m3", "s4", "other", "Rome") | {"undecided": case == "undecided"})
    flagged = frozenset({"m2", "m3"}) if case == "flags" else frozenset()
    cluster = await queue.cluster_peers(
        _q(memory_id="m1"), floor=0.6, limit=2, prefer=flagged, ch=_ClusterCH(near, rows)
    )
    assert [p["memory_id"] for p in cluster.peers] == ["m2"]
    assert not cluster.flags_left


async def test_a_restored_copy_cannot_replace_the_queued_row_before_the_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _mem()
    copy = _mem(session_id="other", version=2)

    async def get_by_id(memory_id: str, **kw: Any) -> Any:
        return row if kw.get("at_key") == queue.key_identity(row) else copy

    async def protected(*args: Any) -> set[str]:
        return set()

    monkeypatch.setattr(resolver.memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(queue, "protected_ids", protected)
    fresh, _ = await resolver._still_unprotected("o", row, [])
    assert fresh is row


async def test_a_row_whose_flags_are_all_dead_is_released_and_never_left_conflicted(
    row_env: NS,
) -> None:
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m8", "m9"]
    row_env.dead = {"m8", "m9"}
    row_env.peers = []
    counts = await _resolve()
    assert row_env.unlinked == [("m1", ("m8", "m9"))] and counts.cleared == 2
    assert row_env.llm_calls == 0 and row_env.stamped == ["office_city"]


async def test_dead_flags_stay_on_a_pinned_row_and_under_an_erasure(row_env: NS) -> None:
    row_env.mem.status, row_env.mem.conflict_with = "conflicted", ["m9"]
    row_env.dead = {"m9"}
    row_env.peers = []
    row_env.heads["m1"].pinned = True
    await _resolve()
    assert row_env.unlinked == []
    row_env.heads["m1"].pinned = False
    row_env.erasing = True
    await _resolve()
    assert row_env.unlinked == [] and row_env.audits == []


async def test_a_clear_with_no_flag_between_the_pair_does_nothing(row_env: NS) -> None:
    row_env.answer = _answer(_entry("p1", "related", 0.99))
    counts = await _resolve()
    assert row_env.acted == [] and counts.cleared == 0 and row_env.stamped == ["office_city"]


# --- acting twice is a no-op ------------------------------------------------------------------


async def test_a_flag_already_raised_is_not_written_again(monkeypatch) -> None:
    from server.memory.app import conflicts

    called: list[Any] = []

    async def mark(**kw: Any) -> str:
        called.append(kw)
        return "conflict"

    stamped: list[dict[str, Any]] = []

    stamp_kw: list[dict[str, Any]] = []

    async def stamp(q: Any, **kw: Any) -> int:
        stamped.append(dict(q))
        stamp_kw.append(kw)
        return 1

    monkeypatch.setattr(conflicts, "mark_peers_conflicted", mark)
    monkeypatch.setattr(queue, "stamp_judged", stamp)
    a = _mem("m1", status="conflicted", conflict_with=["m2"])
    b = _mem("m2", org="o", status="conflicted", conflict_with=["m1"], session_id="s3")
    # Confirmed, not written: the peer keeps its own mark; the pair goes in the audit row.
    assert await resolver._flag("o", a, b) is True and called == []
    assert stamped == []
    peer = _mem("m2", org="o", session_id="s2", content_sha256="sha-m2", version=7)
    assert await resolver._flag("o", _mem("m1"), peer) is True
    assert called[0]["expected_sha256"] == "sha-new", "only the judged write is flagged"
    # The peer's side of the pair is judged too: its flag is not re-checked reversed.
    assert [(q["session_id"], q["content_sha256"], q["version"]) for q in stamped] == [
        ("s2", "sha-m2", 7)
    ]
    assert stamp_kw == [{"keep_owed": True}], "unless the peer is owed its own turn"


async def test_unlinking_a_pair_leaves_other_flags_and_reactivates_a_row_left_with_none(
    monkeypatch,
) -> None:
    import server.memory.store as memory_repo

    stored = {
        "m1": _mem("m1", status="conflicted", conflict_with=["m2", "m9"], version=4),
        "m2": _mem("m2", status="conflicted", conflict_with=["m1"], version=7),
    }
    written: list[dict[str, Any]] = []
    mirrored: list[Any] = []

    async def write(org, ids, update, *, skip=None, on_written=None, **kw):
        rows = []
        for mid in ids:
            r = stored[mid]
            if skip is not None and skip(r):
                continue
            rows.append({"memory_id": mid, "status": r.status, **update(r)})
        written.extend(rows)
        on_written(rows)
        return len(rows)

    async def mirror(rows, **kw):
        mirrored.extend(r["memory_id"] for r in rows)

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", write)
    monkeypatch.setattr(memory_repo, "mirror_status_to_embeddings", mirror)
    # The same id and hash under a different lock cannot lose its flag.
    original = _mem("m1", agent="other", status="conflicted", conflict_with=["m2"])
    assert not await resolver._unlink("o", original, "m2")
    assert written == []

    assert await resolver._clear("o", stored["m1"], stored["m2"]) is True
    by_id = {w["memory_id"]: w for w in written}
    assert by_id["m1"]["conflict_with"] == ["m9"] and by_id["m1"]["status"] == "conflicted"
    assert by_id["m2"]["conflict_with"] == [] and by_id["m2"]["status"] == "active"
    assert by_id["m1"]["version"] == 5, "a revision after the read stays newest"
    assert mirrored == ["m2"], "the search row learns the row is active again"
    # Again: nothing is flagged between them any more, so nothing is written.
    stored["m1"].conflict_with, stored["m2"].conflict_with = ["m9"], []
    written.clear()
    assert await resolver._clear("o", stored["m1"], stored["m2"]) is False and written == []


@pytest.mark.parametrize(
    ("change", "cleared"),
    [
        ({"content_sha256": sha256_value({"limit": 5})}, True),
        ({"value_text": REDACTED_VALUE, "value_json": "{}"}, True),
        (
            {
                "value_text": '{"limit": 6}',
                "value_json": '{"limit": 6}',
                "content_sha256": sha256_value({"limit": 6}),
            },
            False,
        ),
    ],
    ids=["verified", "redacted", "revised"],
)
async def test_a_clear_lands_on_the_row_it_read_verified_or_redacted_since(
    monkeypatch, change: dict[str, Any], cleared: bool
) -> None:
    """A clear reads no text, so a redacted row's flag goes too; the flags of a revision
    are its own write's."""
    import server.memory.store as memory_repo

    flagged = {"status": "conflicted", "conflict_with": ["m2"], "version": 4}
    value = {"value_text": '{"limit": 5.0}', "value_json": '{"limit": 5}'}
    read = _mem("m1", content_sha256=sha256_value({"limit": 5.0}), **flagged, **value)
    head = NS(**(vars(read) | {"version": 5} | change))

    async def write(_org, _ids, update, *, skip, on_written, **_kw):
        rows = [] if skip(head) else [{"status": head.status, **update(head)}]
        on_written(rows)
        return len(rows)

    async def mirror(*_a, **_kw):
        return 0

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", write)
    monkeypatch.setattr(memory_repo, "mirror_status_to_embeddings", mirror)
    assert await resolver._unlink("o", read, "m2") is cleared


async def test_a_link_to_a_peer_that_is_gone_leaves_a_redacted_head_with_its_redaction(
    monkeypatch,
) -> None:
    """The write takes nothing from the row's content, so a redacted head is not left out.
    It names the links, the status and the version alone, and the version written carries
    the head's redaction."""
    import server.memory.store as memory_repo

    redaction = {
        "value": json.loads(REDACTED_VALUE),
        "value_text": REDACTED_VALUE,
        "value_json": "{}",
        "redacted_at": datetime(2026, 1, 3),
        "redaction_reason": "requested",
    }
    head = _mem("m1", status="conflicted", conflict_with=["m2"], version=4, **redaction)
    sent: list[tuple[Any, ...]] = []
    written: list[dict[str, Any]] = []
    versions: list[dict[str, Any]] = []
    mirrored: list[dict[str, Any]] = []

    async def write(org, ids, update, *, skip, on_written, **kw):
        sent.append((org, ids, kw))
        named = [] if skip(head) else [update(head)]
        rows = [{"memory_id": head.memory_id, **cols} for cols in named]
        # The row the store writes for each: the head's columns under the update's.
        versions.extend(memory_repo.build_memory_version_row(head, **cols) for cols in named)
        written.extend(rows)
        on_written(rows)
        return len(rows)

    async def mirror(rows, **kw):
        mirrored.extend(rows)
        assert kw == {"judged": True}

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", write)
    monkeypatch.setattr(memory_repo, "mirror_status_to_embeddings", mirror)
    assert await resolver._unlink("o", head, "m2") is True
    row = {"memory_id": "m1", "conflict_with": [], "version": 5, "status": "active"}
    assert written == [row]
    assert sent == [
        ("o", ["m1"], {"namespace": "ns", "guard_versions": None, "strong": True, "judged": True})
    ]
    assert mirrored == [row], "the status mirror is asked for the head made active again"
    cols = ("value", "value_json", "redacted_at", "redaction_reason")
    kept = (REDACTED_VALUE, "{}", datetime(2026, 1, 3), "requested")
    assert [tuple(v[c] for c in cols) for v in versions] == [kept]
    assert [(v["version"], v["conflict_with"], v["status"]) for v in versions] == [
        (5, [], "active")
    ]


@pytest.fixture
def retire_env(monkeypatch: pytest.MonkeyPatch) -> NS:
    from server.memory.app import auto_resolution, conflicts, intent_marks, projection_failures

    e = NS(seen={}, records=[], followed=[], log=[], follow_ok=True, retires=True, record_ok=True)
    # The table's one batcher, empty and with no flusher of an earlier test's loop.
    monkeypatch.setattr(intent_marks, "_pending", {})
    monkeypatch.setattr(intent_marks, "_flusher", None)

    async def refines(**kw: Any) -> int:
        e.log.append("supersede")
        e.seen.update(kw)
        if not e.retires:
            return 0
        loser = kw["refined_peers"][0]
        kw["record_into"].setdefault(kw["reason"], []).append(
            {"memory_id": loser.memory_id, "superseded_by": kw["new_memory_id"]}
        )
        return 1

    async def record(**kw: Any) -> bool:
        e.records.append(kw)
        return e.record_ok

    async def follow(scope, pairs, op):
        e.followed.extend(pairs)
        return [] if e.follow_ok else pairs

    async def intent(**kw: Any) -> str:
        e.intent_payload = kw["payload"]
        e.log.append(("intent", kw["projection"], kw["payload"]["pairs"]))
        return f"f{sum(1 for x in e.log if x[0] == 'intent')}"

    async def resolved(*, org: str, failure_ids: list[str], **kw: Any) -> int:
        e.log.append(("resolved", failure_ids))
        return 1

    async def no_erasure(org: str, **kw: Any) -> bool:
        return False

    e.heads = {}  # the loser's head, read when nothing was tracked

    async def head(org: str, namespace: str, mid: str, *, selected: Any = None) -> Any:
        return e.heads.get(mid)

    monkeypatch.setattr(resolver, "_head", head)
    monkeypatch.setattr(queue, "under_erasure", no_erasure)
    monkeypatch.setattr(conflicts, "apply_refines", refines)
    monkeypatch.setattr(auto_resolution, "record_auto_supersessions", record)
    monkeypatch.setattr(auto_resolution, "follow_pairs", follow)
    monkeypatch.setattr(projection_failures, "record_projection_failure", intent)
    monkeypatch.setattr(projection_failures, "mark_projection_failures_resolved", resolved)
    return e


@pytest.mark.parametrize(("retires", "follow_ok"), [(True, True), (True, False), (False, True)])
async def test_the_follow_is_owed_before_the_supersede_and_settled_after_it(
    retire_env: NS, retires: bool, follow_ok: bool
) -> None:
    retire_env.retires, retire_env.follow_ok = retires, follow_ok
    late = _mem("m1", content_sha256="sha-late")
    current = _mem("m2", session_id="s2", content_sha256="sha-cur")
    retire_env.heads["m1"] = late  # not retired: still live as judged
    done = await resolver._retire("o", "ns", current, late, why=_WHY)
    assert (done is not None) is retires
    if done is not None:
        assert done.retired and all(e.items() >= _WHY.items() for e in done.retired)
        await resolver._after_retire("o", "ns", done)
    await intent_marks.drain()  # the batched mark
    assert retire_env.log[0] == ("intent", "triples_follow_owed", [["m1", "m2"]])
    assert retire_env.log[1] == "supersede"
    # A follow that failed stays owed to the repair; nothing retired, nothing owed.
    assert (("resolved", ["f1"]) in retire_env.log) is (follow_ok or not retires)


async def test_retirements_intents_are_resolved_in_one_batched_mark(retire_env: NS) -> None:
    for loser, winner in (("m1", "m2"), ("m3", "m4"), ("m5", "m6")):
        late = _mem(loser, content_sha256=f"sha-{loser}")
        current = _mem(winner, session_id="s2", content_sha256=f"sha-{winner}")
        await resolver._after_retire(
            "o", "ns", await resolver._retire("o", "ns", current, late, why=_WHY)
        )
    assert not [x for x in retire_env.log if x[0] == "resolved"], "none before the flush"
    await intent_marks.drain()
    resolved = [x for x in retire_env.log if x[0] == "resolved"]
    assert resolved == [("resolved", ["f1", "f2", "f3"])]


async def test_a_record_that_failed_leaves_the_intent_with_its_entry(retire_env: NS) -> None:
    retire_env.record_ok = False
    late = _mem("m1", content_sha256="sha-late")
    current = _mem("m2", session_id="s2", content_sha256="sha-cur", memory_key="office_town")
    await resolver._after_retire(
        "o", "ns", await resolver._retire("o", "ns", current, late, why=_WHY)
    )
    assert ("resolved", ["f1"]) not in retire_env.log, "the repair writes the record"
    assert retire_env.intent_payload["reason"] == "conflict_resolver"
    (entry,) = retire_env.intent_payload["retired"]
    assert (entry["memory_id"], entry["superseded_by"], entry["superseded_by_key"]) == (
        "m1",
        "m2",
        "office_town",
    )


async def test_a_retirement_behind_the_newer_row_of_the_pair(retire_env: NS) -> None:
    seen, records, followed = retire_env.seen, retire_env.records, retire_env.followed
    # The peer, an older statement, retires behind the judged row.
    late = _mem("m1", valid_at=datetime(2024, 1, 1), content_sha256="sha-late")
    current = _mem("m2", session_id="s2", content_sha256="sha-cur")
    await resolver._after_retire(
        "o", "ns", await resolver._retire("o", "ns", current, late, why=_WHY)
    )
    assert seen["new_memory_id"] == "m2" and seen["expected_sha256"] == "sha-cur"
    assert [p.memory_id for p in seen["refined_peers"]] == ["m1"]
    assert seen["expected_version"] == current.version
    assert seen["skip_peer"](NS(content_sha256="sha-late", version=late.version)) is False
    assert seen["skip_peer"](NS(content_sha256="other", version=late.version)) is True
    assert seen["skip_peer"](NS(content_sha256="sha-late", version=late.version + 1)) is True
    assert records[0]["reason"] == "conflict_resolver"
    assert records[0]["retired"][0]["label"] == "update"
    assert followed == [("m1", "m2")]


async def test_the_order_is_finer_than_the_second_and_ignores_metadata_writes(
    monkeypatch,
) -> None:
    # Both written in one second; the peer's value 5 ms earlier. A later touch of the
    # peer moved its version and updated_at, not when its value was first asserted.
    second = datetime(2026, 1, 2)
    row = _mem("m1", version=1_767_312_000_010_000_000, created_at=second, updated_at=second)
    touched = datetime(2026, 1, 3)
    peer = _mem("m2", version=1_767_398_400_000_000_001, created_at=second, updated_at=touched)

    async def asserted(org: str, namespace: str, rows: Any, **kw: Any) -> Any:
        return queue.Asserted(
            {"m1": 1_767_312_000_010_000_000, "m2": 1_767_312_000_005_000_000}, []
        )

    monkeypatch.setattr(queue, "asserted_versions", asserted)
    order = (await resolver._assertion_order("o", "ns", [row, peer])).when
    assert order["m2"] < order["m1"]
    # An explicit valid_at earlier than the assertion moves the row back.
    peer.valid_at = datetime(2020, 1, 1)
    row.valid_at = datetime(2019, 1, 1)
    order = (await resolver._assertion_order("o", "ns", [row, peer])).when
    assert order["m1"] < order["m2"]


async def test_the_order_reads_valid_time_in_utc_caps_it_at_the_assertion_and_falls_back(
    monkeypatch,
) -> None:
    from datetime import timedelta, timezone

    ns = 1_000_000_000
    asserted_at = {"m1": 1_800_000_000 * ns}

    async def asserted(org: str, namespace: str, rows: Any, **kw: Any) -> Any:
        return queue.Asserted(dict(asserted_at), [])

    monkeypatch.setattr(queue, "asserted_versions", asserted)
    # 01:00 at -07:00 is 08:00 UTC.
    row = _mem("m1", valid_at=datetime(2023, 5, 30, 1, 0, tzinfo=timezone(timedelta(hours=-7))))
    order = (await resolver._assertion_order("o", "ns", [row])).when
    assert order["m1"][0] == calendar.timegm(datetime(2023, 5, 30, 8, 0).utctimetuple()) * ns
    # A valid time after the assertion (a fact dated ahead) holds from the assertion.
    row.valid_at = datetime(2030, 1, 1)
    assert (await resolver._assertion_order("o", "ns", [row])).when["m1"] == (
        asserted_at["m1"],
    ) * 2
    # A row the history does not hold: its current version.
    other = _mem("m9", version=42)
    assert (await resolver._assertion_order("o", "ns", [other])).when["m9"] == (42, 42)


async def test_a_row_with_a_newer_flagged_peer_is_judged_as_itself(row_env: NS) -> None:
    # The flagged peer is the newer statement: the row is NEW all the same, and only its
    # own mark is stamped (the peer comes to its own turn from its own mark).
    row_env.mem.conflict_with = ["m2"]
    row_env.asserted = {"m1": _PEER_AT, "m2": _ROW_AT}
    await _resolve()
    assert row_env.notes[0].memory_id == "m2" and row_env.stamped == ["office_city"]
    assert row_env.acted == [(cr.FLAG, "m1", "m2")], "an update not stated later flags"


# --- the pass ---------------------------------------------------------------------------------


@pytest.fixture
def pass_env(monkeypatch: pytest.MonkeyPatch) -> NS:
    from server.memory.workers import conflict_resolver as worker
    from server.observability import budget

    e = NS(
        owed=[],
        recheck=[],
        resolved=[],
        over=set(),
        raise_for={},
        slow=0.0,
        stamped=[],
        policy_rows={},
        captured_options=[],
    )
    e.left_owed = set()
    monkeypatch.setattr(worker, "_state", worker._State())
    e.in_flight = e.most_in_flight = 0
    e.recheck_reads = e.queue_reads = 0
    e.missing = None
    monkeypatch.setattr(worker, "_state", worker._State())
    monkeypatch.setattr(resolver, "model_missing", lambda: e.missing)
    # Each pass reads the switch, which the unit suite's fake LLM resolves off.
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", True)

    def _ns(r: dict[str, Any]) -> tuple[str, str]:
        return (r["org"], r["namespace"])

    async def namespaces(**kw: Any) -> list[tuple[str, str]]:
        e.queue_reads += 1
        return sorted({_ns(r) for r in e.owed + e.recheck})

    e.seeds = []

    async def owed(*, limit: int, capped: Any = (), **kw: Any) -> list[dict[str, Any]]:
        e.capped = list(capped)
        e.seeds.append(("owed", kw.get("seed")))
        return [r for r in e.owed if _ns(r) not in capped][:limit]

    async def recheck(*, limit: int, capped: Any = (), **kw: Any) -> list[dict[str, Any]]:
        e.recheck_reads += 1
        e.seeds.append(("recheck", kw.get("seed")))
        return [r for r in e.recheck if _ns(r) not in capped][:limit]

    e.cap_reads = []

    async def over_all(pairs, **kw):
        e.cap_reads.append(kw)
        return {p: p in e.over for p in pairs}

    async def over(org, namespace, **kw):
        e.cap_reads.append(kw)
        return (org, namespace) in e.over

    async def resolve(
        q,
        *,
        policy,
        counts,
        shown=frozenset(),
        captured_policy="manual_review",
        captured_confidence=0.98,
    ):
        e.in_flight += 1
        e.most_in_flight = max(e.most_in_flight, e.in_flight)
        await asyncio.sleep(e.slow)
        e.in_flight -= 1
        if q["memory_key"] in e.raise_for:
            raise e.raise_for[q["memory_key"]]
        e.resolved.append((q["org"], q["namespace"], q["memory_key"], policy))
        e.captured_options.append((captured_policy, captured_confidence))
        counts.judged += 1
        return frozenset({"m2"}) if q["memory_key"] in e.left_owed else None

    async def stamp(q, **kw):
        e.stamped.append(q["memory_key"])

    async def policy(org, namespace, ch=None):
        return "newest_wins"

    async def namespace_row(org, namespace, *, ch=None):
        return {
            "default_conflict_policy": "newest_wins",
            "captured_conflict_policy": "manual_review",
            "captured_conflict_confidence": 0.98,
            **e.policy_rows.get((org, namespace), {}),
        }

    monkeypatch.setattr(queue, "owed_rows", owed)
    monkeypatch.setattr(queue, "unjudged_conflicted_rows", recheck)
    monkeypatch.setattr(queue, "queued_namespaces", namespaces)
    monkeypatch.setattr(queue, "stamp_judged", stamp)
    monkeypatch.setattr(budget, "namespaces_over_cap", over_all)
    monkeypatch.setattr(budget, "namespace_over_cap", over)
    monkeypatch.setattr(resolver, "resolve_row", resolve)
    monkeypatch.setattr("server.memory.app.conflicts.namespace_conflict_policy", policy)
    monkeypatch.setattr("server.memory.store.conflicts.namespace_write_row", namespace_row)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    e.run = worker.run_pass
    return e


async def test_a_pass_reads_the_captured_conflict_policy_for_each_namespace(
    pass_env: NS,
) -> None:
    pass_env.owed = [_q(memory_key="captured")]
    pass_env.policy_rows[("o", "ns")] = {
        "captured_conflict_policy": "resolver_update",
        "captured_conflict_confidence": 0.93,
    }

    await pass_env.run()

    assert pass_env.captured_options == [("resolver_update", 0.93)]


async def test_a_pass_handles_each_tenant_on_its_own_and_each_row_once(pass_env: NS) -> None:
    pass_env.owed = [
        _q(org="o1", namespace="a", memory_key="k1"),
        _q(org="o2", namespace="a", memory_key="k2"),
    ]
    # Already flagged and also owed: judged once.
    pass_env.recheck = [_q(org="o1", namespace="a", memory_key="k1"), _q(org="o1", memory_key="k3")]
    out = await pass_env.run()
    assert sorted(pass_env.resolved) == [
        ("o1", "a", "k1", "newest_wins"),
        ("o1", "ns", "k3", "newest_wins"),
        ("o2", "a", "k2", "newest_wins"),
    ]
    assert out["judged"] == 3


async def test_the_same_refusal_row_after_row_stops_the_pass_and_leaves_the_rest_owed(
    pass_env: NS, monkeypatch
) -> None:
    """A request the provider refuses for every row (a bad model id, a prompt it rejects):
    three in a row stop the pass, and none of them is stamped, so the backlog is judged
    once the request is fixed. One slot, so the rows run in order."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_conflict_resolver_concurrency", 1)
    keys = [f"k{i}" for i in range(6)]
    pass_env.owed = [_q(memory_key=k) for k in keys]
    pass_env.raise_for = {k: resolver.Unjudgeable("400 Bad Request") for k in keys}
    out = await pass_env.run()
    assert pass_env.stamped == [], "the request was at fault: every row stays owed"
    assert out["errored"] == 3


async def test_a_row_stamped_after_an_attempt_left_it_owed_forgets_the_attempt(
    pass_env: NS,
) -> None:
    """Left owed once, then judged and stamped: its attempt count goes, so the leader's
    table holds only rows still owed."""
    from server.memory.workers import conflict_resolver as worker

    row = _q(memory_key="k1")
    pass_env.owed = [row]
    pass_env.left_owed = {"k1"}
    await pass_env.run()
    assert worker._attempt_key(row) in worker._state.attempts
    pass_env.left_owed = set()
    await pass_env.run()
    assert worker._state.attempts == {}


async def test_an_answer_whose_action_failed_breaks_a_refusal_streak(
    pass_env: NS, monkeypatch
) -> None:
    """Two refusals, then a row the judge answered whose write failed, then a refusal:
    the answer ends the streak, so the namespace is not stopped and its refused rows
    are stamped. One slot, so the rows run in order."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_conflict_resolver_concurrency", 1)

    async def resolve(
        q: Any, *, policy: str, counts: Any, shown: Any = frozenset(), **_capture: Any
    ) -> None:
        if q["memory_key"] == "answered":
            counts.judged += 1
            raise resolver.JudgedThenFailed("RuntimeError: insert failed")
        raise resolver.Unjudgeable("400 Bad Request")

    monkeypatch.setattr(resolver, "resolve_row", resolve)
    keys = ["first", "second", "answered", "third"]
    pass_env.owed = [_q(memory_key=k) for k in keys]
    await pass_env.run()
    assert sorted(pass_env.stamped) == ["first", "second", "third"]


async def test_another_namespaces_answer_breaks_no_refusal_streak(
    pass_env: NS, monkeypatch
) -> None:
    """Rows of two namespaces judged at once: one refused row after row, with a row
    between that calls no judge, while the other's row is answered. The answer is the
    other namespace's alone, so the streak runs on and stops the refused namespace,
    whose rows stay owed instead of being stamped."""
    order = {k: asyncio.Event() for k in ("answered", "quiet")}

    async def resolve(
        q: Any, *, policy: str, counts: Any, shown: Any = frozenset(), **_capture: Any
    ) -> None:
        key = q["memory_key"]
        if key == "b-answered":
            counts.judged += 1
            order["answered"].set()
        elif key == "a-quiet":  # no peers: stamped without a call
            await order["answered"].wait()
            order["quiet"].set()
        else:
            if key == "a-last":
                await order["quiet"].wait()
            raise resolver.Unjudgeable("400 Bad Request")

    monkeypatch.setattr(resolver, "resolve_row", resolve)
    pass_env.owed = [
        _q(namespace="a", memory_key=k) for k in ("a-first", "a-second", "a-quiet", "a-last")
    ]
    pass_env.owed.append(_q(namespace="b", memory_key="b-answered"))
    out = await pass_env.run()
    assert out["judged"] == 1 and out["errored"] == 3
    assert pass_env.stamped == [], "the refusals stopped namespace a: its rows stay owed"


async def test_a_row_judged_and_left_owed_is_stamped_on_its_third_attempt(
    pass_env: NS,
) -> None:
    """Every pass pays for it again (a flagged peer the answer leaves out): the third
    attempt stamps it, errored, so it stops costing calls and holding a place."""
    import httpx

    pass_env.owed = [_q(memory_key="k1"), _q(memory_key="k2")]
    pass_env.left_owed = {"k1"}
    req = httpx.Request("POST", "https://llm.example/v1")
    pass_env.raise_for = {
        "k2": httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req))
    }
    outs = [await pass_env.run() for _ in range(3)]
    assert pass_env.stamped == ["k1"], "a transient failure pays nothing and is not counted"
    assert [o["errored"] for o in outs] == [1, 1, 2]


async def test_answers_cut_for_every_row_stop_the_pass_whatever_their_cap(
    pass_env: NS, monkeypatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_conflict_resolver_concurrency", 1)
    keys = [f"k{i}" for i in range(5)]
    pass_env.owed = [_q(memory_key=k) for k in keys]
    caps = [600, 900, 1200, 600, 900]
    pass_env.raise_for = {
        k: resolver.Unanswered(f"nothing usable in two answers (output cap {c} tokens)")
        for k, c in zip(keys, caps, strict=True)
    }
    out = await pass_env.run()
    assert out["errored"] == 3 and pass_env.stamped == []


async def test_an_answered_failure_keeps_the_peers_judged_before(monkeypatch) -> None:
    from server.memory.workers import conflict_resolver as worker

    monkeypatch.setattr(worker, "_state", worker._State())
    monkeypatch.setattr(queue, "stamp_judged", lambda q, **kw: asyncio.sleep(0))
    row = _q(memory_key="k1")
    await worker._out_of_attempts(row, frozenset({"m2"}))
    await worker._out_of_attempts(row)  # a failure after the answer: no peers of its own
    assert worker._state.attempts[worker._attempt_key(row)] == (2, frozenset({"m2"}))


async def test_only_a_failure_after_the_answer_counts_as_an_attempt(pass_env: NS) -> None:
    """A ClickHouse error before the call paid for nothing: the row stays owed however
    often it fails. One after the judge answered was paid: the third stamps it."""
    pass_env.owed = [_q(memory_key="before"), _q(memory_key="after")]
    pass_env.raise_for = {
        "before": RuntimeError("Code: 202. TOO_MANY_SIMULTANEOUS_QUERIES"),
        "after": resolver.JudgedThenFailed("RuntimeError: insert failed"),
    }
    for _ in range(4):
        await pass_env.run()
    assert pass_env.stamped == ["after"]


async def test_a_judged_row_between_refusals_keeps_the_pass_going(pass_env: NS) -> None:
    keys = ["k0", "k1", "ok", "k2", "k3"]
    pass_env.owed = [_q(memory_key=k) for k in keys]
    pass_env.raise_for = {k: resolver.Unjudgeable("400 Bad Request") for k in keys if k != "ok"}
    out = await pass_env.run()
    assert sorted(pass_env.stamped) == ["k0", "k1", "k2", "k3"] and out["judged"] == 1


async def test_each_pass_draws_a_new_namespace_order_for_both_reads(
    pass_env: NS, monkeypatch
) -> None:
    from server.memory.workers import conflict_resolver as worker

    draws = iter([11, 22])
    monkeypatch.setattr(worker.random, "getrandbits", lambda n: next(draws))
    pass_env.owed = [_q(memory_key="k1")]
    await pass_env.run()
    monkeypatch.setattr(worker._state, "recheck_after", 0.0)
    await pass_env.run()
    assert pass_env.seeds == [("owed", 11), ("recheck", 11), ("owed", 22), ("recheck", 22)]


async def test_the_resolver_reads_its_own_spend_against_its_share_of_the_cap(
    pass_env: NS,
) -> None:
    """The rest of a namespace's daily cap stays for the requests (memory.ask)."""
    pass_env.owed = [_q(memory_key="k1")]
    await pass_env.run()
    own = {"operation": "worker.conflict_resolver", "share": 0.25, "fail_open": False}
    assert pass_env.cap_reads == [own, own], "the pass's read and the read before the call"


async def test_a_namespace_over_its_cap_is_left_out_of_the_read(pass_env: NS) -> None:
    pass_env.owed = [_q(org="o1", memory_key="k1"), _q(org="o2", memory_key="k2")]
    pass_env.over = {("o2", "ns")}
    out = await pass_env.run()
    assert pass_env.capped == [("o2", "ns")]
    assert [k for _, _, k, _ in pass_env.resolved] == ["k1"]
    assert out["capped_namespaces"] == 1 and out["skipped_budget"] == 0


async def test_a_refused_request_is_stamped_and_a_transient_failure_stays_owed(
    pass_env: NS,
) -> None:
    pass_env.owed = [_q(memory_key="k1"), _q(memory_key="k2"), _q(memory_key="k3")]
    pass_env.owed.append(_q(memory_key="k4"))
    pass_env.raise_for = {
        "k1": resolver.Unjudgeable("400 Bad Request"),
        "k2": RuntimeError("503 Service Unavailable"),
        "k4": resolver.Unanswered("cut twice"),
    }
    out = await pass_env.run()
    assert sorted(pass_env.stamped) == ["k1", "k4"], "a refusal or a cut answer holds no place"
    assert [k for _, _, k, _ in pass_env.resolved] == ["k3"]
    assert out["errored"] == 3


async def test_a_failed_cap_read_stays_inside_its_row(pass_env: NS, monkeypatch) -> None:
    from server.observability import budget

    async def over(org: str, namespace: str, **kw: Any) -> bool:
        if org == "o1":
            raise RuntimeError("ClickHouse timed out")
        return False

    monkeypatch.setattr(budget, "namespace_over_cap", over)
    pass_env.owed = [_q(org="o1", memory_key="k1"), _q(org="o2", memory_key="k2")]
    out = await pass_env.run()
    assert [k for _, _, k, _ in pass_env.resolved] == ["k2"] and out["errored"] == 1


async def test_a_burst_ending_on_an_empty_read_is_not_idle(
    pass_env: NS, monkeypatch, caplog
) -> None:
    from server.workers import pass_context

    idle: list[bool] = []
    monkeypatch.setattr(pass_context, "mark_idle", lambda: idle.append(True))
    monkeypatch.setattr(settings, "memory_conflict_resolver_batch", 1)
    pass_env.owed = [_q(memory_key="k1")]
    real = queue.owed_rows

    async def once(**kw: Any) -> list[dict[str, Any]]:
        rows = await real(**kw)
        pass_env.owed = []  # judged: the next read of the burst finds nothing
        return rows

    monkeypatch.setattr(queue, "owed_rows", once)
    with caplog.at_level("INFO"):
        out = await pass_env.run()
    assert out["judged"] == 1 and idle == []
    assert any("judged=1" in r.message for r in caplog.records)


async def test_a_failed_stamp_stays_inside_its_row(pass_env: NS, monkeypatch) -> None:
    async def stamp(q: Any, **kw: Any) -> int:
        raise RuntimeError("ClickHouse blip")

    monkeypatch.setattr(queue, "stamp_judged", stamp)
    pass_env.owed = [_q(memory_key="k1"), _q(memory_key="k2")]
    pass_env.raise_for = {"k1": resolver.Unjudgeable("400 Bad Request")}
    pass_env.slow = 0.05
    out = await pass_env.run()
    assert [k for _, _, k, _ in pass_env.resolved] == ["k2"], "resolved before the pass ended"
    assert out["errored"] == 1


async def test_a_failure_that_escapes_a_row_ends_the_pass_with_no_row_running(
    pass_env: NS, monkeypatch
) -> None:
    import server.workers.cost_event as cost_event

    running: set[str] = set()

    async def resolve(q, *, policy, counts, shown=frozenset(), **_capture):
        running.add(q["memory_key"])
        try:
            await asyncio.sleep(0 if q["memory_key"] == "k1" else 0.2)
        finally:
            running.discard(q["memory_key"])

    def emit(**kw: Any) -> None:
        if not running:
            return
        raise RuntimeError("the cost event failed")

    monkeypatch.setattr(resolver, "resolve_row", resolve)
    monkeypatch.setattr(cost_event, "emit_worker_cost_event_for", emit)
    pass_env.owed = [_q(memory_key="k1"), _q(memory_key="k2")]
    with pytest.raises(ExceptionGroup):
        await pass_env.run()
    assert running == set(), "the other row was cancelled and awaited"


async def test_a_lease_outage_stops_the_pass_with_the_rows_owed(
    pass_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.leases import LeaseUnavailable

    monkeypatch.setattr(settings, "memory_conflict_resolver_concurrency", 1)
    pass_env.owed = [_q(memory_key="k1"), _q(memory_key="k2"), _q(memory_key="k3")]
    pass_env.raise_for = {"k1": LeaseUnavailable("keeper down", operation="memory_key_lock")}
    out = await pass_env.run()
    assert pass_env.resolved == [] and pass_env.stamped == [], "no further call, rows owed"
    assert out["errored"] == 0


async def test_an_unknown_model_warns_once_and_stops_the_pass(
    pass_env: NS, caplog, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "memory_conflict_resolver_concurrency", 1)
    pass_env.owed = [_q(memory_key="k1"), _q(memory_key="k2"), _q(memory_key="k3")]
    pass_env.raise_for = {"k1": resolver.ModelUnavailable("404 model_not_found")}
    with caplog.at_level("WARNING"):
        out = await pass_env.run()
    assert pass_env.resolved == [] and out["errored"] == 0
    assert sum("unavailable" in r.message for r in caplog.records) == 1


async def test_none_taking_effect_mid_pass_leaves_the_rows_owed_with_no_error_or_pause(
    pass_env: NS, monkeypatch
) -> None:
    """A configuration that sets LOOM_LLM_PROVIDER=none applied during the first row's
    judgement refuses its client: that row and the rows after it stay owed, with no error,
    attempt, stamp or pause, and no further row is taken."""
    from server.llm import client as llm_client
    from server.memory.workers import conflict_resolver as worker

    monkeypatch.setattr(settings, "memory_conflict_resolver_concurrency", 1)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "gpt-6-luna")
    pass_env.owed = [_q(memory_key="k1"), _q(memory_key="k2"), _q(memory_key="k3")]
    resolve = resolver.resolve_row
    taken: list[str] = []

    async def none_during_the_first(q, **kw):
        taken.append(q["memory_key"])
        if q["memory_key"] == "k1":
            monkeypatch.setattr(settings, "llm_provider", "none")
            monkeypatch.setattr(settings, "llm_model", "")
            llm_client.reset()
            # the row's judgement, as resolve_row makes it: its refusal must reach the
            # pass as LLMDisabledError, not as a model failure that pauses the worker
            await resolver.judge(cr.Note("m1", q["memory_key"], "v"), [])
        return await resolve(q, **kw)

    monkeypatch.setattr(resolver, "resolve_row", none_during_the_first)
    out = await pass_env.run()
    assert taken == ["k1"] and pass_env.resolved == [] and pass_env.stamped == []
    assert out["errored"] == 0
    assert worker._state.attempts == {} and worker._state.paused_until == 0.0


async def test_with_no_key_a_pass_reads_nothing_and_warns_once(pass_env: NS, caplog) -> None:
    pass_env.owed = [_q(memory_key="k1")]
    pass_env.missing = "no key for gpt-6.1-sol"
    with caplog.at_level("INFO"):
        await pass_env.run()
        await pass_env.run()
        assert pass_env.queue_reads == 0 and pass_env.resolved == []
        assert sum("unavailable" in r.message for r in caplog.records) == 1
        pass_env.missing = None
        await pass_env.run()
    assert [k for _, _, k, _ in pass_env.resolved] == ["k1"]
    assert sum("available again" in r.message for r in caplog.records) == 1


async def test_the_key_coming_back_is_noted_with_nothing_queued(pass_env: NS, caplog) -> None:
    # No key; the key is set while nothing is queued; then the provider refuses it.
    pass_env.missing = "no key for gpt-6.1-sol"
    with caplog.at_level("INFO"):
        await pass_env.run()
        pass_env.missing = None
        await pass_env.run()
        pass_env.owed = [_q(memory_key="k1")]
        pass_env.raise_for = {"k1": resolver.ModelUnavailable("401 invalid key")}
        await pass_env.run()
    assert sum("unavailable" in r.message for r in caplog.records) == 2
    assert sum("available again" in r.message for r in caplog.records) == 1


async def test_a_pass_judges_its_rows_at_the_configured_concurrency(
    pass_env: NS, monkeypatch
) -> None:
    pass_env.owed = [_q(memory_key=f"k{i}") for i in range(12)]
    pass_env.slow = 0.05
    for limit in (8, 3):
        monkeypatch.setattr(settings, "memory_conflict_resolver_concurrency", limit)
        pass_env.resolved, pass_env.most_in_flight = [], 0
        out = await pass_env.run()
        assert pass_env.most_in_flight == limit and out["judged"] == 12


async def test_the_cost_cap_is_read_before_every_call(pass_env: NS, monkeypatch) -> None:
    # The namespace crosses its cap after the first judgement: the rest wait.
    from server.observability import budget

    monkeypatch.setattr(settings, "memory_conflict_resolver_concurrency", 1)

    async def over(org, namespace, **kw):
        return len(pass_env.resolved) >= 1

    monkeypatch.setattr(budget, "namespace_over_cap", over)
    pass_env.owed = [_q(memory_key="k1"), _q(memory_key="k2"), _q(memory_key="k3")]
    out = await pass_env.run()
    assert [k for _, _, k, _ in pass_env.resolved] == ["k1"]
    assert out["skipped_budget"] == 2


async def test_the_judge_maps_a_404_to_model_unavailable(monkeypatch) -> None:
    import httpx

    import server.llm.client as llm_client

    class Missing:
        async def complete(self, *a: Any, **k: Any) -> Any:
            req = httpx.Request("POST", "https://llm.example/v1")
            raise httpx.HTTPStatusError(
                "404 model_not_found", request=req, response=httpx.Response(404, request=req)
            )

    monkeypatch.setattr(llm_client, "get_llm_client_without_fallback", lambda m, **kw: Missing())
    with pytest.raises(resolver.ModelUnavailable):
        await resolver.judge(cr.Note("n", "k", "v"), _PEERS)


@pytest.mark.parametrize(
    ("status", "raised"),
    [
        (401, resolver.ModelUnavailable),
        (403, resolver.ModelUnavailable),
        (400, resolver.Unjudgeable),
        (422, resolver.Unjudgeable),
        (501, "transient"),
        (503, "down"),
    ],
)
async def test_the_judge_tells_a_refusal_from_a_transient_failure(
    monkeypatch, status: int, raised: Any
) -> None:
    import httpx

    import server.llm.client as llm_client
    from server.clients._retry import unavailable_after_retries
    from server.core.errors import ProviderUnavailableError

    class Failing:
        async def complete(self, *a: Any, **k: Any) -> Any:
            req = httpx.Request("POST", "https://llm.example/v1")
            # As a provider client raises it: a retried status once its tries are spent.
            with unavailable_after_retries("openai", "gpt-6.1-sol"):
                raise httpx.HTTPStatusError(
                    f"{status} error", request=req, response=httpx.Response(status, request=req)
                )

    monkeypatch.setattr(llm_client, "get_llm_client_without_fallback", lambda m, **kw: Failing())
    outcomes = {"transient": httpx.HTTPStatusError, "down": ProviderUnavailableError}
    want = outcomes.get(raised, raised)
    with pytest.raises(want) as caught:
        await resolver.judge(cr.Note("n", "k", "v"), _PEERS)
    assert type(caught.value) is want


async def test_the_judge_sends_the_schema_and_the_model(monkeypatch) -> None:
    import server.llm.client as llm_client

    seen: dict[str, Any] = {}

    class LLM:
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            seen.update(system=system, user=user, **kw)
            text = _answer(_entry("p1", "related", 0.9), _entry("p2", "related", 0.9))
            return NS(text=text, model="gpt-6.1-sol-2026-09-01")

    models: list[str] = []
    monkeypatch.setattr(
        llm_client,
        "get_llm_client_without_fallback",
        lambda m, **kw: models.append((m, kw["reasoning_effort"])) or LLM(),
    )
    got, answered = await resolver.judge(cr.Note("n", "k", "v"), _PEERS)
    assert models == [(settings.conflict_resolver_model, "low")] == [("gpt-6.1-sol", "low")]
    assert seen["system"] == cr.SYSTEM_PROMPT and seen["response_format"] == cr.RESPONSE_FORMAT
    assert seen["max_tokens"] == 120 + 90 * 2
    assert list(got) == [_PEERS[0].memory_id, _PEERS[1].memory_id]
    assert answered == "gpt-6.1-sol-2026-09-01", "the audit names the model that answered"


async def test_an_answer_that_leaves_a_peer_out_is_asked_again_with_room(monkeypatch) -> None:
    import server.llm.client as llm_client

    answers = [
        _answer(_entry("p2", "related", 0.9)),
        _answer(_entry("p1", "update", 0.97), _entry("p2", "related", 0.9)),
    ]
    caps: list[int] = []

    class LLM:
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            caps.append(kw["max_tokens"])
            return NS(text=answers[len(caps) - 1], model="m")

    monkeypatch.setattr(llm_client, "get_llm_client_without_fallback", lambda m, **kw: LLM())
    got, _ = await resolver.judge(cr.Note("n", "k", "v"), _PEERS)
    assert caps == [300, 600] and set(got) == {p.memory_id for p in _PEERS}


@pytest.mark.parametrize("later", ["http", "refused", "deferred", "disabled", "unread"])
@pytest.mark.parametrize("usable", [False, True])
async def test_a_reask_that_fails_keeps_the_first_usable_answer(
    monkeypatch, later: str, usable: bool
) -> None:
    import httpx

    import server.llm.client as llm_client
    from server.core.errors import ModelCallDeferred, ModelCallRefused
    from server.llm import customer

    req = httpx.Request("POST", "https://llm.example/v1")
    errors = {
        "http": httpx.HTTPStatusError(
            "503", request=req, response=httpx.Response(503, request=req)
        ),
        "refused": ModelCallRefused("budget", hold_s=600),
        "deferred": ModelCallDeferred("wait", hold_s=120),
        "disabled": customer.ModelCallsDisabled("disabled"),
        "unread": customer.SwitchUnread("unread"),
    }
    error = errors[later]
    calls = 0

    class LLM:
        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise error
            text = _answer(_entry("p1", "update", 0.97)) if usable else _answer()
            return NS(text=text, model="m")

    monkeypatch.setattr(llm_client, "get_llm_client_without_fallback", lambda m, **kw: LLM())
    if usable and later in {"http", "refused", "deferred"}:
        got, model = await resolver.judge(cr.Note("n", "k", "v"), _PEERS)
        assert list(got) == [_PEERS[0].memory_id] and model == "m"
    else:
        with pytest.raises(type(error)):
            await resolver.judge(cr.Note("n", "k", "v"), _PEERS)
    assert calls == 2


def test_the_resolver_client_never_falls_back_to_another_model(monkeypatch) -> None:
    import server.llm.client as llm_client
    from server.llm.fallback import FallbackLLMClient

    monkeypatch.setattr(settings, "llm_fallback_model", "gpt-6-luna")
    monkeypatch.setattr(settings, "llm_provider", "fake")
    llm_client.reset()
    try:
        assert isinstance(llm_client.get_llm_client_for_model("gpt-6.1-sol"), FallbackLLMClient)
        plain = llm_client.get_llm_client_without_fallback("gpt-6.1-sol")
        assert not isinstance(plain, FallbackLLMClient)
    finally:
        llm_client.reset()


# --- the switch and the write-time mark --------------------------------------------------------


def test_unset_the_resolver_follows_its_models_provider(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    # A stack pinned to the fake provider stays free, whatever keys the shell holds.
    assert Settings(_env_file=None, llm_provider="fake").memory_conflict_resolver_enabled is False
    fake_judge = Settings(_env_file=None, llm_provider="openai", conflict_resolver_model="fake-j")
    assert fake_judge.memory_conflict_resolver_enabled is False
    assert Settings(_env_file=None, llm_provider="openai").memory_conflict_resolver_enabled is True
    # Without the key it stays on: writes are marked and wait for it.
    monkeypatch.delenv("OPENAI_API_KEY")
    assert Settings(_env_file=None, llm_provider="openai").memory_conflict_resolver_enabled is True
    off = Settings(_env_file=None, llm_provider="openai", memory_conflict_resolver_enabled=False)
    assert off.memory_conflict_resolver_enabled is False


def test_a_resolver_without_its_key_warns_once_at_boot(monkeypatch, caplog) -> None:
    import server.llm.client as llm_client
    import server.settings as settings_mod

    def warnings(provider: str, *keys: str) -> list[str]:
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        for key in keys:
            monkeypatch.setenv(key, "k")
        loaded = Settings(_env_file=None, llm_provider=provider)
        monkeypatch.setattr(settings_mod, "settings", loaded)
        caplog.clear()
        with caplog.at_level("INFO"):
            llm_client.log_job_problems()
        return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]

    [line] = warnings("anthropic", "ANTHROPIC_API_KEY")
    assert "LOOM_CONFLICT_RESOLVER_MODEL" in line
    # The rankings that only order results are said below a warning.
    assert {r.levelname for r in caplog.records} == {"WARNING", "INFO"}
    assert warnings("anthropic", "ANTHROPIC_API_KEY", "OPENAI_API_KEY") == []
    # Without the main model's key that comes first (`llm_key_missing`).
    assert warnings("openai") == []
    assert caplog.records == []


async def test_the_judge_refuses_the_fake_stand_in_for_a_missing_key(monkeypatch) -> None:
    import server.llm.client as llm_client
    from server.llm.fake import FakeLLMClient

    monkeypatch.setattr(
        llm_client, "get_llm_client_without_fallback", lambda m, **kw: FakeLLMClient(model=m)
    )
    with pytest.raises(resolver.ModelUnavailable):
        await resolver.judge(cr.Note("n", "k", "v"), _PEERS)
    on = Settings(_env_file=None, llm_provider="fake", memory_conflict_resolver_enabled=True)
    assert on.memory_conflict_resolver_enabled is True


def test_a_write_is_marked_only_when_the_check_asks_and_the_resolver_is_on(monkeypatch) -> None:
    from server.memory.app.conflicts import resolver_mark
    from server.memory.domain.conflicts import ConflictResult

    asks = ConflictResult(verdict="clear", peers=[], review=True)
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", True)
    assert resolver_mark(asks) == queue.OWED_MARK
    assert resolver_mark(ConflictResult(verdict="clear", peers=[])) is None
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", False)
    assert resolver_mark(asks) is None


async def test_a_peer_below_the_threshold_marks_the_write_but_never_flags_it(monkeypatch) -> None:
    from server.memory.app import conflicts as cf
    from tests.unit.test_conflict_check import _row, _RowsCH

    ch = _RowsCH([_row("p", "old", "Office is in Paris", dist=0.30)])  # cosine 0.70
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", True)
    res = await cf.check_on_commit(
        write_scope=EVERYWHERE_KEY,
        new_user_id="-",
        org="o",
        namespace="n",
        agent="ag",
        memory_type="semantic",
        memory_key="new",
        new_value="Office moved to Rome",
        new_embedding=[0.1, 0.2],
        candidate_rows=list(ch.rows),
        resolved_threshold=0.85,
        resolved_duplicate_threshold=0.97,
        resolved_policy="auto_reinforce",
        allowlisted_keys={},
    )
    assert res.verdict == "clear" and res.peers == [] and res.review is True
    monkeypatch.setattr(settings, "memory_conflict_resolver_min_similarity", 0.60)
    assert cf._peer_query_distance(0.85) == pytest.approx(0.40)
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", False)
    assert cf._peer_query_distance(0.85) == pytest.approx(0.15)


def test_the_marks_are_never_the_older_builds_pending_mark() -> None:
    # An older build reads only the epoch itself as its own pending judge.
    assert int(queue.OWED_MARK.timestamp()) == 1 and int(queue.JUDGED_MARK.timestamp()) == 2


async def test_a_bulk_row_whose_key_another_session_holds_is_owed(monkeypatch) -> None:
    from server.memory.app import bulk_set
    from server.memory.app.bulk_rows import _BulkWriteState

    class CH:
        def __init__(self) -> None:
            self.sql: list[str] = []

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            self.sql.append(sql)
            return [{"memory_key": "office_city"}]

    current = {"policy": "auto_reinforce"}

    async def policy(org: str, namespace: str, ch: Any = None) -> str:
        return current["policy"]

    monkeypatch.setattr("server.memory.app.conflicts.namespace_conflict_policy", policy)
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    monkeypatch.setattr(
        "server.memory.app.conflicts._writer_scope", lambda user_id: WHOLE_NAMESPACE
    )
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", True)
    state = _BulkWriteState()
    ident = {"agent": "a", "user_id": "u", "session_id": "s1"}
    state.memory_rows = [{**ident, "memory_key": k, "memory_id": k} for k in ("office_city", "pet")]
    state.embedding_rows = [
        {**ident, "memory_key": k, "conflict_checked_at": None} for k in ("office_city", "pet")
    ]
    ch = CH()
    await bulk_set._bulk_mark_same_key(ch, NS(org="o", namespace="ns"), state)
    assert [e["conflict_checked_at"] for e in state.embedding_rows] == [queue.OWED_MARK, None]
    own = "NOT (agent = {own_agent:String} AND session_id IN {own_sessions:Array(String)})"
    assert own in " ".join(ch.sql[0].split())
    # Under newest_wins the insert retires the older row itself: nothing is read.
    current["policy"], ch.sql = "newest_wins", []
    await bulk_set._bulk_mark_same_key(ch, NS(org="o", namespace="ns"), state)
    assert ch.sql == []
    # The anonymous user's other sessions are other tasks: nothing is read or owed.
    current["policy"] = "auto_reinforce"
    for row in state.embedding_rows:
        row["conflict_checked_at"] = None
    for row in state.memory_rows:
        row["user_id"] = "-"
    await bulk_set._bulk_mark_same_key(ch, NS(org="o", namespace="ns"), state)
    assert ch.sql == [] and [e["conflict_checked_at"] for e in state.embedding_rows] == [None, None]
    # A definition's key is its identity: another session's row of it is not judged.
    for row in (*state.memory_rows, *state.embedding_rows):
        row.update(user_id="u", memory_type="definition")
    await bulk_set._bulk_mark_same_key(ch, NS(org="o", namespace="ns"), state)
    assert ch.sql == [] and [e["conflict_checked_at"] for e in state.embedding_rows] == [None, None]


def test_a_later_close_sibling_of_its_type_is_marked() -> None:
    paris, rome, car = [1.0, 0.0, 0.0], [0.8, 0.6, 0.0], [0.0, 0.0, 1.0]
    kinds = ["semantic", "semantic", "semantic"]
    assert cr.later_close_siblings([paris, rome, car], kinds, 0.60) == {1}
    assert cr.later_close_siblings([rome, paris], kinds[:2], 0.60) == {1}, "the later one"
    assert cr.later_close_siblings([paris, rome], ["semantic", "preference"], 0.60) == set()
    assert cr.later_close_siblings([paris, [], rome], kinds, 0.85) == set()
    assert cr.later_close_siblings([paris, rome], ["definition", "definition"], 0.60) == set()


async def test_a_bulk_update_inside_the_batch_is_owed_under_every_policy_but_append_only(
    monkeypatch,
) -> None:
    from server.memory.app import bulk_set
    from server.memory.app.bulk_rows import _BulkWriteState

    class CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return []

    current = {"policy": "newest_wins"}

    async def policy(org: str, namespace: str, ch: Any = None) -> str:
        return current["policy"]

    monkeypatch.setattr("server.memory.app.conflicts.namespace_conflict_policy", policy)
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    monkeypatch.setattr(
        "server.memory.app.conflicts._writer_scope", lambda user_id: WHOLE_NAMESPACE
    )
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", True)
    for name, want in (("newest_wins", 1), ("auto_reinforce", 1), ("append_only", None)):
        current["policy"] = name
        state = _BulkWriteState()
        ident = {"agent": "a", "user_id": "u", "session_id": "s1", "memory_type": "semantic"}
        state.memory_rows = [{**ident, "memory_key": k} for k in ("office", "office_now")]
        state.embedding_rows = [
            {**ident, "memory_key": "office", "embedding": [1.0, 0.0], "conflict_checked_at": None},
            {**ident, "memory_key": "office_now", "embedding": [0.8, 0.6]}
            | {"conflict_checked_at": None},
        ]
        await bulk_set._bulk_mark_same_key(CH(), NS(org="o", namespace="ns"), state)
        marks = [r["conflict_checked_at"] for r in state.embedding_rows]
        assert marks == [None, queue.OWED_MARK if want else None], name


def test_the_defaults_are_the_benched_operating_point() -> None:
    # gpt-6.1-sol at low effort: update precision 0.99 or more at >= 0.98 on held-out pairs
    # (below it, the wrong retirements sat at 0.96), clear precision 0.96-0.98 at >= 0.90;
    # a 0.60 floor flagged nothing it should not, and 0.70 missed updates at cosine 0.696.
    defaults = {n: f.default for n, f in Settings.model_fields.items()}
    assert defaults["conflict_resolver_model"] == "gpt-6.1-sol"
    assert defaults["memory_conflict_resolver_min_similarity"] == 0.60
    assert defaults["memory_conflict_resolver_max_peers"] == 8
    assert defaults["memory_conflict_resolver_retire_confidence"] == 0.98
    assert defaults["memory_conflict_resolver_clear_confidence"] == 0.90
    # On a drained chat-memory run, flags at 0.90-0.95 were right 11 times in 26.
    assert defaults["memory_conflict_resolver_flag_confidence"] == 0.95
    # 48 rows a pass, 8 at once at ~5 s a call, then 10 s: ~70 rows a minute.
    assert defaults["memory_conflict_resolver_batch"] == 40
    assert defaults["memory_conflict_resolver_recheck_batch"] == 8
    assert defaults["memory_conflict_resolver_concurrency"] == 8
    assert defaults["memory_conflict_resolver_interval_seconds"] == 10.0


def test_the_queue_knows_an_abandoned_erasure_as_the_ledger_writes_it() -> None:
    from server.erasure.store.ledger import ABANDONED_REASON_PREFIX

    assert queue.ERASURE_ABANDONED_PREFIX == ABANDONED_REASON_PREFIX


@pytest.mark.parametrize(("owed", "reads"), [(3, 2), (1, 1)])
async def test_a_full_batch_takes_the_next_one_at_once_and_a_short_one_ends_the_pass(
    pass_env: NS, monkeypatch: pytest.MonkeyPatch, owed: int, reads: int
) -> None:
    monkeypatch.setattr(settings, "memory_conflict_resolver_batch", 2)
    pass_env.owed = [_q(memory_key=f"k{i}") for i in range(owed)]
    read: list[int] = []

    async def unjudged(*, limit: int, capped: Any = (), **kw: Any) -> list[dict[str, Any]]:
        done = {k for _, _, k, _ in pass_env.resolved}
        rows = [r for r in pass_env.owed if r["memory_key"] not in done][:limit]
        read.append(len(rows))
        return rows

    monkeypatch.setattr(queue, "owed_rows", unjudged)
    out = await pass_env.run()
    assert len(read) == reads and out["judged"] == owed


async def test_the_recheck_waits_once_it_comes_back_short(
    pass_env: NS, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A full batch: read again next pass. Short: not again for memory_conflict_resolver_recheck_idle_seconds.
    monkeypatch.setattr(settings, "memory_conflict_resolver_recheck_batch", 2)
    pass_env.recheck = [_q(memory_key=f"k{i}") for i in range(3)]
    await pass_env.run()
    pass_env.recheck = pass_env.recheck[2:]
    await pass_env.run()
    await pass_env.run()
    assert pass_env.recheck_reads == 2


# --- the claims each pinned on its own ---------------------------------------------------


def test_the_thresholds_themselves_change_the_pair() -> None:
    """At exactly 0.90 a compatible verdict clears; at exactly 0.95 a contradiction flags."""
    assert _action(_v("restatement", 0.90)) == cr.CLEAR
    assert _action(_v("contradiction", 0.95)) == cr.FLAG
    assert _action(_v("contradiction", 0.9499)) == cr.NOTHING


async def test_at_most_half_the_places_go_to_rows_of_the_key_in_other_sessions() -> None:
    """Six other sessions hold the key, all below the floor: four of them join."""
    sessions = [f"s{i}" for i in range(2, 8)]
    same_key = [_near(s, "office_city", 0.5) for s in sessions]
    rows = [_peer_row(f"m{s}", s, "office_city", "v") for s in sessions]
    ch = _ClusterCH([], rows, flagged=same_key)  # the anchored read: flagged and same-key
    peers = (await queue.cluster_peers(_q(), floor=0.6, limit=8, ch=ch)).peers
    assert len(peers) == 4
    anchored = [p for sql, p in ch.calls if "same_lim" in (p or {})]
    assert anchored and anchored[0]["same_lim"] == 4


@pytest.mark.parametrize(
    "predicate",
    [
        "org = {org:String}",
        "namespace = {ns:String}",
        "user_id IN {users:Array(String)} AND ({anon:UInt8} = 0 OR agent = {a:String})",
    ],
)
def test_every_cluster_read_keeps_to_the_tenant_and_the_subject(predicate: str) -> None:
    """Each filter on its own: a vector read or the rows' read without one of them would
    put another tenant's or another user's text in the prompt."""
    for sql in (queue._LIVE_VECTORS, queue._PEER_ROWS_SQL):
        assert predicate in sql, (predicate, sql)


async def test_a_full_batch_past_the_burst_window_ends_the_pass(pass_env: NS, monkeypatch) -> None:
    from server.memory.workers import conflict_resolver as worker
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_conflict_resolver_batch", 2)
    monkeypatch.setattr(worker.settings, "memory_conflict_resolver_burst_seconds", 0.0)
    pass_env.owed = [_q(memory_key=f"k{i}") for i in range(10)]  # every read comes back full
    await pass_env.run()
    assert [s for s in pass_env.seeds if s[0] == "owed"].__len__() == 1


async def test_a_pass_tags_its_queries_as_the_resolver(pass_env: NS, monkeypatch) -> None:
    from server.memory.workers import conflict_resolver as worker

    tags: list[str] = []
    monkeypatch.setattr(worker, "set_query_tag", tags.append)
    await pass_env.run()
    assert tags == ["worker.conflict_resolver"]


def test_a_resolver_burst_ends_within_half_the_pass_deadline() -> None:
    from pydantic import ValidationError

    from server.settings.catalog import MemorySettings

    with pytest.raises(ValidationError, match="BURST_SECONDS must be at most half"):
        MemorySettings(memory_conflict_resolver_max_pass_seconds=200.0)
    # 300 s, the default, is exactly half of a 600 s deadline.
    MemorySettings(
        memory_conflict_resolver_burst_seconds=300.0,
        memory_conflict_resolver_max_pass_seconds=600.0,
    )


def test_the_resolver_interval_is_at_least_a_second() -> None:
    from pydantic import ValidationError

    from server.settings.catalog import MemorySettings

    with pytest.raises(ValidationError, match="memory_conflict_resolver_interval_seconds"):
        MemorySettings(memory_conflict_resolver_interval_seconds=0.5)
    assert MemorySettings().memory_conflict_resolver_interval_seconds == 10.0


def test_an_update_between_two_facts_of_one_day_goes_to_review() -> None:
    sure = _v("update", 0.99)
    kw = {"policy": "newest_wins", "retire_at": 0.98, "clear_at": 0.90, "flag_at": 0.95}
    assert cr.action_for(sure, **kw, same_written=True) == cr.FLAG
    assert cr.action_for(sure, **kw) == cr.RETIRE


@pytest.mark.parametrize(("peer_day", "want"), [("2026-01-03", cr.FLAG), ("2026-01-02", cr.RETIRE)])
async def test_an_update_retires_only_a_fact_dated_an_earlier_day(
    row_env: NS, peer_day: str, want: str
) -> None:
    # Both writers gave the fact's date: the prompt shows the day alone. The same day has
    # no order between the two, so the update is flagged; the day before retires.
    row_env.mem.valid_at = datetime(2026, 1, 3)
    row_env.peers[0]["valid_at"] = datetime.fromisoformat(peer_day)
    row_env.asserted = {"m1": _ROW_AT + 10**9, "m2": _ROW_AT if want == cr.FLAG else _PEER_AT}
    await _resolve()
    assert row_env.acted == [(want, "m1", "m2")]


async def test_a_date_corrected_during_the_call_onto_the_same_day_flags(row_env: NS) -> None:
    # The prompt showed the peer a day earlier; by the re-read under the locks its writer
    # had dated it the judged row's day: the update goes to review.
    row_env.mem.valid_at = datetime(2026, 1, 3)
    row_env.peers[0]["valid_at"] = datetime(2026, 1, 2)
    row_env.heads["m2"].valid_at = datetime(2026, 1, 3)
    row_env.asserted = {"m1": _ROW_AT + 10**9, "m2": _ROW_AT}
    await _resolve()
    assert row_env.acted == [(cr.FLAG, "m1", "m2")]


def test_same_fact_day_needs_both_dates() -> None:
    day = cr.Note("a", "k", "v", written="2026-01-03", dated=True)
    assert cr.same_fact_day(day, cr.Note("b", "k", "v", written="2026-01-03", dated=True))
    assert not cr.same_fact_day(day, cr.Note("b", "k", "v", written="2026-01-03"))
    assert not cr.same_fact_day(day, cr.Note("b", "k", "v", written="2026-01-02", dated=True))


@pytest.mark.parametrize("verdict", ["update", "contradiction"])
def test_a_flag_takes_the_flag_confidence(verdict: str) -> None:
    # Below it an update or a contradiction changes nothing; at it, the pair is flagged.
    assert _action(_v(verdict, 0.94)) == cr.NOTHING
    assert _action(_v(verdict, 0.95), "manual_review") == cr.FLAG


def test_a_compatible_verdict_still_clears_at_the_clear_confidence() -> None:
    assert _action(_v("related", 0.90)) == cr.CLEAR
    assert _action(_v("related", 0.89)) == cr.NOTHING


async def test_another_anonymous_session_still_flagged_is_judged_and_cleared(row_env: NS) -> None:
    row_env.mem = _mem(user_id="-", conflict_with=["m2"])
    row_env.heads["m1"] = row_env.mem
    row_env.peers = [{**row_env.peers[0], "user_id": "-"}]
    row_env.answer = _answer(_entry("p1", "related", 0.99))
    counts = await _resolve(policy="auto_reinforce")
    assert row_env.llm_calls == 1 and counts.cleared == 1
    assert row_env.acted == [(cr.CLEAR, "m1", "m2")]


async def test_the_audit_row_names_the_prompt_version(monkeypatch) -> None:
    from server.observability import audit

    emitted: list[dict[str, Any]] = []

    async def emit(event: str, **kw: Any) -> None:
        emitted.append(kw["subject"])

    monkeypatch.setattr(audit, "emit", emit)
    await resolver._audit("o", "ns", _mem(), [{"action": cr.FLAG}], "gpt-6.1")
    assert emitted[0]["prompt_version"] == cr.PROMPT_VERSION == "v3"


async def test_another_anonymous_session_still_flagging_the_row_is_judged(row_env: NS) -> None:
    """The row's own flags went with a revision, but the peer still flags it: the pair
    is judged and the peer's stale flag cleared."""
    row_env.mem = _mem(user_id="-", conflict_with=[])
    row_env.heads["m1"] = row_env.mem
    row_env.heads["m2"].conflict_with = ["m1"]
    row_env.heads["m2"].status = "conflicted"
    peer = {**row_env.peers[0], "user_id": "-", "conflict_with": ["m1"], "status": "conflicted"}
    row_env.peers = [peer]
    row_env.answer = _answer(_entry("p1", "related", 0.99))
    counts = await _resolve(policy="auto_reinforce")
    assert row_env.llm_calls == 1 and counts.cleared == 1


async def test_a_row_held_back_by_a_peer_behind_is_held_with_no_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from server.memory.workers import conflict_resolver as w
    from server.workers import holds

    async def behind(*a: Any, **k: Any) -> Any:
        raise resolver.PeerBehind()

    async def over_cap(*a: Any, **k: Any) -> bool:
        return False

    async def flush() -> None:
        return None

    monkeypatch.setattr(resolver, "resolve_row", behind)
    monkeypatch.setattr("server.observability.budget.namespace_over_cap", over_cap)
    monkeypatch.setattr(
        "server.observability.events.get_emitter", lambda: SimpleNamespace(flush_now=flush)
    )
    monkeypatch.setattr("server.workers.cost_event.emit_worker_cost_event_for", lambda **k: None)
    monkeypatch.setattr(w, "_state", w._State())
    monkeypatch.setattr(w, "_HELD", holds.Held())
    lease = 45
    monkeypatch.setattr(w.settings, "pg_delivery_lease_seconds", lease)
    row = {"org": "o", "namespace": "ns", "agent": "a", "user_id": "u", "session_id": "s1"}
    row |= {"memory_key": "office_city", "content_sha256": "sha"}
    earlier = {w._attempt_key(row): (1, frozenset({"m2"}))}
    w._state.attempts.update(earlier)
    p = w._Pass()
    await w._resolve_one(p, row, "newest_wins")
    assert p.counts.skipped_behind == 1 and p.counts.errored == 0 and p.errors == []
    assert w._state.attempts == earlier, "no attempt spent, the peers shown before kept"
    assert w._HELD.current() == frozenset({w._identity(row)})
    assert holds.UNREAD_HOLD_S < w._HELD.left(w._identity(row)) <= lease, "held for a lease"
