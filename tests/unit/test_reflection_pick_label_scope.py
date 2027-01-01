"""reflection_distill picks a failed session beside a row some reader is not served as it
picks one beside none, and asks the proposal's fact guard before the model call.

The pass runs in no request. Its pick of the failed sessions to contrast leaves out a
session whose key (`reflection:contrast:<session>`) already holds:

- the session's own reflection in the namespace itself, whatever removal entries it
  carries: the pass's write would rewrite that row, and reads its key as a write made in a
  request does;
- a reflection of the same agent and user with no removal entry, which every reader of the
  namespace reads whatever lapses later;
- an accepted fact of any identity with no removal entry, which every reader reads and
  beside which the fact guard of the pass's write, a proposal, refuses it (409
  `KEY_HOLDS_FACT`).

For each session it picks, the pass then asks the fact guard itself
(`reads.key_holds_established_fact`), in the label scope the write is judged in, that of
no principal (`namespace_labels.unattended_loader`), before the pair's reads and the
model call. An accepted fact whose removal entry holds is read there, and the session is
skipped; one whose entry lapsed for some reader is not, and the session gets its
reflection, as a session beside any other row some reader is not served does: the
reflection the pass writes is served alike to every reader. These cases run the pass's own
statements and the guard's read on clickhouse-local, the guard inside the binding the
write takes.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope
from server.core.label_scope import Primitives, Removal
from server.memory.app import session_outcomes as so
from server.memory.store import reads
from server.settings import settings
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
# Removal entries of the namespace: one for `s`, whose rule lapsed, held by no principal, and
# one for `q`, whose rule holds, so every reader reads a row that carries it.
LAPSED, STANDING = "s#0:default_label", "q#0:default_label"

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


@pytest.fixture(autouse=True)
def labels(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org's removals: the namespace's rows may carry `LAPSED` and `STANDING`. Auth is
    on and no loader is installed, as in the workers child, so the scope of no principal
    (`namespace_labels.unattended_loader`) leaves out a row that carries `LAPSED`."""

    async def removals(org: str) -> namespace_labels._Removals:
        entries = tuple(Removal(NS, removed, 0, "default_label") for removed in ("s", "q"))
        return namespace_labels._Removals(entries)

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives(default_label={n: ("q",) for n in names if n not in ("q", "s")})

    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(settings, "auth_required", True)


def _row_at_key(
    *,
    session_id: str,
    status: str,
    key: str = KEY,
    namespace: str = NS,
    agent: str = AGENT,
    user_id: str = USER,
    memory_type: str = "reflection",
    removed: str = "",
    label: int = 0,
    pinned: int = 0,
) -> str:
    """A live row at `key` (the failed session's), of `memory_type`, at the identity
    `agent`, `user_id` and `session_id` in `namespace`, with `status`, `label` as its label
    set, `removed` as its one removal entry ('' for none) and `pinned`."""
    removals = f"['{removed}']" if removed else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, status, value, label_set_id, reach_removed, pinned, version) VALUES"
        f" ('{ORG}', '{namespace}', '{agent}', '{user_id}', '{session_id}', '{key}',"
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
    """What one contrast pass over the two sessions leaves beside the rows `rows`: the
    sessions it wrote a reflection for, its counts (candidates, written, unpaired, keys
    holding facts), its model calls and the statements it sent."""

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
        "counts": (
            result.contrast_candidates,
            result.reflections_written,
            result.unpaired,
            result.keys_holding_facts,
        ),
        "model_calls": llm.calls,
        "statements": [(sql, sorted(params)) for sql, params, _ in ch.answers],
    }


async def _guard(*rows: str) -> bool:
    """Whether the fact guard of the pass's write refuses it beside `rows`: its own read of
    an accepted fact at the key, in the scope the write is judged in
    (`session_outcomes.write_contrast_reflection`)."""
    ch: Any = LocalCH(*_SETUP, *rows)
    with label_scope.judged_as(namespace_labels.unattended_loader()):
        return await reads.key_holds_established_fact(ORG, NS, KEY, ch=ch)


# Rows at the key that some reader of the namespace is not served and that refuse no write.
_HIDDEN_PEERS = {
    "proposal_with_lapsed_removal_under_no_session": _row_at_key(
        session_id="-", status="proposed", removed=LAPSED
    ),
    "proposal_with_lapsed_removal_under_another_session": _row_at_key(
        session_id=GOOD, status="proposed", removed=LAPSED
    ),
    "pinned_proposal_with_lapsed_removal": _row_at_key(
        session_id="-", status="proposed", removed=LAPSED, pinned=1
    ),
    "accepted_peer_with_lapsed_removal": _row_at_key(
        session_id="-", status="active", removed=LAPSED
    ),
    "accepted_fact_of_another_identity_and_type_with_lapsed_removal": _row_at_key(
        session_id="-",
        status="conflicted",
        agent="other",
        user_id="-",
        memory_type="semantic",
        removed=LAPSED,
    ),
    # Passes on main too: the join matches the outcome's namespace, never a shadow.
    "in_the_derived_shadow": _row_at_key(
        session_id="-", status="active", namespace=f"{NS}~derived", label=7
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("peer", sorted(_HIDDEN_PEERS))
async def test_a_session_beside_a_row_some_reader_is_not_served_gets_its_reflection(
    monkeypatch: pytest.MonkeyPatch, peer: str
) -> None:
    """Two worlds: the failed session's key holds a row that some reader of the namespace is
    not served, which the write's fact guard, judged as no principal, does not read, and
    holds none. The pass writes the session its reflection in both, with the same counts,
    model calls and statements. The proposal cases fail while the pick counts every
    reflection at the key, whatever it carries, and the accepted cases while it counts an
    accepted fact whatever it carries: beside the row the session is left out, and every
    reader then misses the reflection a row they cannot read stopped. The shadow case pins
    the namespace match."""
    hidden = await _pass(monkeypatch, _HIDDEN_PEERS[peer])
    missing = await _pass(monkeypatch)
    assert hidden == missing
    assert missing["written"] == [BAD] and missing["counts"] == (1, 1, 0, 0)
    assert not await _guard(_HIDDEN_PEERS[peer])


# Rows at the key that leave the session out of the pick, with whether the write's fact
# guard refuses the write beside each.
_LEFT_OUT = {
    "own_proposal": (_row_at_key(session_id=BAD, status="proposed"), False),
    "own_proposal_with_removal": (
        _row_at_key(session_id=BAD, status="proposed", removed=LAPSED),
        False,
    ),
    "plain_proposal_of_another_session": (_row_at_key(session_id="-", status="proposed"), False),
    "accepted_under_another_agent": (
        _row_at_key(session_id="-", status="active", agent="other"),
        True,
    ),
    "accepted_under_another_user": (
        _row_at_key(session_id="-", status="conflicted", user_id="-"),
        True,
    ),
    "accepted_fact_of_another_type": (
        _row_at_key(session_id="-", status="duplicate", memory_type="semantic"),
        True,
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(_LEFT_OUT))
async def test_the_pick_leaves_out_a_session_whose_key_holds_its_own_reflection_or_a_row_every_reader_reads(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The pass leaves the session out, with no model call, beside the session's own
    reflection whatever removal entries it carries, beside a reflection of the same agent and
    user with no removal entry, and beside an accepted fact at the key of any agent, user,
    session or type with none. The write's fact guard refuses beside the last, so picking
    the session would spend a model call and meet a 409."""
    row, refused = _LEFT_OUT[case]
    left = await _pass(monkeypatch, row)
    del left["statements"]
    assert left == {"written": [], "counts": (0, 0, 0, 0), "model_calls": 0}
    assert await _guard(row) is refused


# Accepted facts at the key whose removal entry holds, so the scope of no principal reads
# them: the pick passes them, and the fact guard refuses beside each.
_STANDING_FACTS = {
    "accepted_peer_with_standing_removal": _row_at_key(
        session_id="-", status="active", removed=STANDING
    ),
    "pinned_accepted_peer_with_standing_removal": _row_at_key(
        session_id="-", status="active", removed=STANDING, pinned=1
    ),
    "accepted_fact_of_another_identity_and_type_with_standing_removal": _row_at_key(
        session_id="-",
        status="duplicate",
        agent="other",
        user_id="-",
        memory_type="semantic",
        removed=STANDING,
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("fact", sorted(_STANDING_FACTS))
async def test_a_session_whose_key_holds_a_fact_the_write_guard_reads_is_skipped_before_the_model_call(
    monkeypatch: pytest.MonkeyPatch, fact: str
) -> None:
    """The pick passes an accepted fact that carries a removal entry, but the pass asks the
    write's fact guard, judged as no principal, before the pair's reads: it reads a fact
    whose entry holds, so the session is skipped and counted, with no neighbour read and no
    model call. Fails while the pass sends such a session to the model, whose write the
    guard then refuses on every pass."""
    row = _STANDING_FACTS[fact]
    left = await _pass(monkeypatch, row)
    missing = await _pass(monkeypatch)
    assert await _guard(row)
    assert (left["written"], left["counts"], left["model_calls"]) == ([], (1, 0, 0, 1), 0)
    # The statements of the world with no fact, less the neighbour read.
    assert left["statements"] == missing["statements"][:-1]
    assert so._NEAREST_POSITIVE_SQL in missing["statements"][-1][0]


@pytest.mark.asyncio
async def test_an_accepted_fact_at_another_sessions_key_leaves_the_failed_session_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fact at `reflection:contrast:s-good`, which every reader reads, holds another
    session's key: the failed session is paired by its own key alone
    (`r.reflected = o.session_id`) and gets its reflection."""
    other = _row_at_key(session_id="-", status="active", key=f"{so.REFLECTION_KEY_PREFIX}{GOOD}")
    left = await _pass(monkeypatch, other)
    assert (left["written"], left["counts"], left["model_calls"]) == ([BAD], (1, 1, 0, 0), 1)
    assert not await _guard(other)
