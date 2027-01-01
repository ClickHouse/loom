"""reflection_distill picks a failed session beside a reflection some reader is not served
as it picks one beside none.

The pass runs in no request. Its pick of the failed sessions to contrast leaves out a
session that already has a reflection at its key (`reflection:contrast:<session>`). A row
there under another session of the same agent and user, such as one a client wrote under
no session, is a peer of the reflection the pass would write, not the row it rewrites. A
peer that carries a removal entry, or that a derived shadow holds, may not be served to
every reader of the namespace, while the reflection the pass writes, or does not write, is
what every reader reads. So a peer counts only when it carries no removal entry, or when it
is pinned: a pinned row at the key refuses the pass's write whatever it carries, and that
refusal names nothing of it. The row the pass would rewrite, the session's own in the
namespace itself, counts whatever removal entries it carries, as its write reads that key.
These cases run the pass's own statements on clickhouse-local.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import session_outcomes as so
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl, ddl_less_vector_codec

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
    *, session_id: str, namespace: str = NS, removed: str = "", label: int = 0, pinned: int = 0
) -> str:
    """A live reflection at the failed session's key, at `session_id`, in `namespace`, with
    `label` as its label set, `removed` as its one removal entry ('' for none) and `pinned`."""
    removals = f"['{removed}']" if removed else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, label_set_id, reach_removed, pinned, version) VALUES"
        f" ('{ORG}', '{namespace}', '{AGENT}', '{USER}', '{session_id}', '{KEY}',"
        f" 'reflection', '{{}}', {label}, {removals}, {pinned}, 1)"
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


# Peers of the reflection the pass writes that some reader of the namespace is not served.
_HIDDEN_PEERS = {
    "lapsed_removal_under_no_session": _reflection(session_id="-", removed=LAPSED),
    "lapsed_removal_under_another_session": _reflection(session_id=GOOD, removed=LAPSED),
    "in_the_derived_shadow": _reflection(session_id="-", namespace=f"{NS}~derived", label=7),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("peer", sorted(_HIDDEN_PEERS))
async def test_a_session_beside_a_reflection_some_reader_is_not_served_gets_its_reflection(
    monkeypatch: pytest.MonkeyPatch, peer: str
) -> None:
    """Two worlds: the failed session's key holds a peer reflection that some reader of the
    namespace is not served, and holds none. The pass writes the session its reflection in
    both, with the same counts, model calls and statements. Fails while the pick's anti-join
    counts every reflection at the key, whatever it carries: beside the peer the session is
    left out, and every reader then misses the reflection a peer they cannot read stopped."""
    hidden = await _pass(monkeypatch, _HIDDEN_PEERS[peer])
    missing = await _pass(monkeypatch)
    assert hidden == missing
    assert missing["written"] == [BAD] and missing["counts"] == (1, 1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        pytest.param(_reflection(session_id=BAD), id="own_identity_plain"),
        pytest.param(_reflection(session_id=BAD, removed=LAPSED), id="own_identity_removal"),
        pytest.param(_reflection(session_id="-"), id="plain_peer"),
        pytest.param(
            _reflection(session_id="-", removed=LAPSED, pinned=1), id="pinned_peer_with_removal"
        ),
    ],
)
async def test_a_session_whose_reflection_every_reader_reads_or_the_pass_would_rewrite_is_left_out(
    monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    """A plain peer, which every reader reads, still leaves the session out, with no model
    call. So does a reflection at the session's own identity in the namespace itself,
    whatever removal entries it carries: the pass's write would rewrite that row, and reads
    its key as a write made in a request does, so counting it as absent would rewrite it on
    every pass. So does a pinned peer whatever it carries: the pin refuses the pass's write
    (409 `PINNED_CONFLICT`, naming nothing of it), so picking the session would spend a
    model call and fail on every pass until the session left the lookback window."""
    left = await _pass(monkeypatch, row)
    del left["statements"]
    assert left == {"written": [], "counts": (0, 0, 0), "model_calls": 0}
