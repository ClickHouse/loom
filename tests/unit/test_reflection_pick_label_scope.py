"""reflection_distill picks a failed session beside a reflection some reader is not served
as it picks one beside none, and leaves out a session whose write the proposal's fact guard
refuses.

The pass runs in no request. Its pick of the failed sessions to contrast leaves out a
session whose key (`reflection:contrast:<session>`) already holds:

- the session's own reflection in the namespace itself, whatever removal entries it
  carries: the pass's write would rewrite that row, and reads its key as a write made in a
  request does;
- a reflection of the same agent and user with no removal entry, which every reader of the
  namespace reads whatever lapses later;
- an accepted fact of any identity, which the fact guard of the pass's write, a proposal,
  reads whatever it carries and refuses beside (409 `KEY_HOLDS_FACT`, naming nothing of
  it), so picking the session would spend a model call and fail on every pass.

Any other row at the key, such as a proposal of another session that carries a removal
entry, or a row in the derived shadow, may not be served to every reader of the namespace,
while the reflection the pass writes is served alike to every reader. So it does not stop
the pass. These cases run the pass's own statements, and the fact guard's read
(`reads.key_holds_established_fact`), on clickhouse-local.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import session_outcomes as so
from server.memory.store import reads
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    LocalCH,
    RecordedCH,
    ddl,
    ddl_less_vector_codec,
)

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG, NS, AGENT, USER = "acme", "team", "cc", "u"
BAD, GOOD = "s-bad", "s-good"
KEY = f"{so.REFLECTION_KEY_PREFIX}{BAD}"
# A removal entry whose rule lapsed for some readers of the namespace: no principal holds it.
LAPSED = "other#0:everyone"

_SETUP = (
    ddl("session_outcomes_by_user"),
    ddl_less_vector_codec("session_summaries"),
    ddl("memory"),
    "INSERT INTO loom.session_outcomes_by_user"
    " (org, namespace, agent, user_id, session_id, outcome, confidence, reason, source) VALUES"
    f" ('{ORG}', '{NS}', '{AGENT}', '{USER}', '{BAD}', 'negative', 0.9, 'gave up', '{so.JUDGED_SOURCE}'),"
    f" ('{ORG}', '{NS}', '{AGENT}', '{USER}', '{GOOD}', 'positive', 0.9, 'done', '{so.JUDGED_SOURCE}')",
    "INSERT INTO loom.session_summaries"
    " (org, namespace, agent, user_id, session_id, summary_text, summary_embedding,"
    " embedding_model, embedding_dim) VALUES"
    f" ('{ORG}', '{NS}', '{AGENT}', '{USER}', '{BAD}', 'Stopped before the tests ran.',"
    " [0.1, 0.2, 0.3], 'm', 3),"
    f" ('{ORG}', '{NS}', '{AGENT}', '{USER}', '{GOOD}', 'Ran the tests, then shipped.',"
    " [0.1, 0.2, 0.31], 'm', 3)",
)


def _reflection(
    *,
    session_id: str,
    status: str,
    namespace: str = NS,
    agent: str = AGENT,
    user_id: str = USER,
    memory_type: str = "reflection",
    removed: str = "",
    label: int = 0,
    pinned: int = 0,
) -> str:
    """A live row at the failed session's key, of `memory_type`, at the identity `agent`,
    `user_id` and `session_id` in `namespace`, with `status`, `label` as its label set,
    `removed` as its one removal entry ('' for none) and `pinned`."""
    removals = f"['{removed}']" if removed else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, status, value, label_set_id, reach_removed, pinned, version) VALUES"
        f" ('{ORG}', '{namespace}', '{agent}', '{user_id}', '{session_id}', '{KEY}',"
        f" '{memory_type}', '{status}', '{{}}', {label}, {removals}, {pinned}, 1)"
    )


class _LLM:
    """A model that answers every contrast with one lesson, and counts its calls."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, system: str, user: str, **_: Any) -> Any:
        self.calls += 1
        lessons = {"lessons": ["Run the tests before stopping."], "what_failed": "Stopped."}
        return SimpleNamespace(text=json.dumps(lessons))


async def _pass(monkeypatch: pytest.MonkeyPatch, *rows: str) -> dict[str, Any]:
    """What one contrast pass over the two sessions leaves beside the reflections `rows`:
    the sessions it wrote a reflection for, its counts, its model calls and the statements
    it sent."""

    async def proven(ch: Any, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return batch

    monkeypatch.setattr("server.memory.store.summary_sources.verified_summary_batch", proven)
    written: list[str] = []

    async def writer(**kw: Any) -> str:
        written.append(kw["neg_session"])
        return KEY

    ch, llm = RecordedCH(*_SETUP, *rows), _LLM()
    result = so.DistillResult()
    await so.distil_contrasts(ch, llm, so.DistillConfig(), result, writer=writer, refused=())
    return {
        "written": written,
        "counts": (result.contrast_candidates, result.reflections_written, result.unpaired),
        "model_calls": llm.calls,
        "statements": [(sql, sorted(params)) for sql, params, _ in ch.answers],
    }


async def _guard(*rows: str) -> bool:
    """Whether the fact guard of the pass's write refuses it beside `rows`: its own read,
    for a write with no caller, of an accepted fact at the key."""
    return await reads.key_holds_established_fact(ORG, NS, KEY, ch=LocalCH(*_SETUP, *rows))


# Rows at the key that some reader of the namespace is not served and that refuse no write.
_HIDDEN_PEERS = {
    "proposal_with_lapsed_removal_under_no_session": _reflection(
        session_id="-", status="proposed", removed=LAPSED
    ),
    "proposal_with_lapsed_removal_under_another_session": _reflection(
        session_id=GOOD, status="proposed", removed=LAPSED
    ),
    "pinned_proposal_with_lapsed_removal": _reflection(
        session_id="-", status="proposed", removed=LAPSED, pinned=1
    ),
    # Passes on main too: the join matches the outcome's namespace, never a shadow.
    "in_the_derived_shadow": _reflection(
        session_id="-", status="active", namespace=f"{NS}~derived", label=7
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("peer", sorted(_HIDDEN_PEERS))
async def test_a_session_beside_a_reflection_some_reader_is_not_served_gets_its_reflection(
    monkeypatch: pytest.MonkeyPatch, peer: str
) -> None:
    """Two worlds: the failed session's key holds a row that some reader of the namespace is
    not served and that the write's fact guard passes, and holds none. The pass writes the
    session its reflection in both, with the same counts, model calls and statements. The
    proposal cases fail while the pick counts every reflection at the key, whatever it
    carries: beside the row the session is left out, and every reader then misses the
    reflection a row they cannot read stopped. The shadow case pins the namespace match."""
    hidden = await _pass(monkeypatch, _HIDDEN_PEERS[peer])
    missing = await _pass(monkeypatch)
    assert hidden == missing
    assert missing["written"] == [BAD] and missing["counts"] == (1, 1, 0)
    assert not await _guard(_HIDDEN_PEERS[peer])


# Rows at the key that leave the session out, with whether the write's fact guard refuses
# the write beside each.
_LEFT_OUT = {
    "own_proposal": (_reflection(session_id=BAD, status="proposed"), False),
    "own_proposal_with_removal": (
        _reflection(session_id=BAD, status="proposed", removed=LAPSED),
        False,
    ),
    "plain_proposal_of_another_session": (_reflection(session_id="-", status="proposed"), False),
    "accepted_peer_with_removal": (
        _reflection(session_id="-", status="active", removed=LAPSED),
        True,
    ),
    "pinned_accepted_peer_with_removal": (
        _reflection(session_id="-", status="active", removed=LAPSED, pinned=1),
        True,
    ),
    "accepted_under_another_agent": (
        _reflection(session_id="-", status="active", agent="other"),
        True,
    ),
    "accepted_under_another_user": (
        _reflection(session_id="-", status="conflicted", user_id="-"),
        True,
    ),
    "accepted_fact_of_another_type": (
        _reflection(session_id="-", status="duplicate", memory_type="semantic"),
        True,
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_LEFT_OUT))
async def test_a_session_the_pass_would_rewrite_every_reader_reads_or_the_guard_refuses_is_left_out(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The pass leaves the session out, with no model call, beside the session's own
    reflection whatever removal entries it carries, beside a reflection of the same agent and
    user with no removal entry, and beside an accepted fact at the key of any agent, user,
    session or type, whatever it carries. The last is what the write's fact guard reads, so
    the pick and the guard agree on it: picking the session would spend a model call and
    meet a 409 on every pass until the session left the lookback window. The accepted cases
    but the pinned one fail while the pick counts only reflections of the session's agent
    and user with no removal entry, the session's own, or pinned ones."""
    row, refused = _LEFT_OUT[case]
    left = await _pass(monkeypatch, row)
    del left["statements"]
    assert left == {"written": [], "counts": (0, 0, 0), "model_calls": 0}
    assert await _guard(row) is refused
