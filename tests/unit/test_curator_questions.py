"""The question walk of an `assist` pass: the order its steps run in and the code each
ends a question with, what stops the walk for every question, the key a drafted answer
would be stored under, and what the pass row and `curator.status` hold of the walk.

A tick runs over the worker test's world (a run ledger kept in a list, the registry,
the lease and the clock answered by the test). The gap build, the eligibility check,
the claims, the stored fact and the search are answered by the test, and each read is
logged in the order it was made.
"""

from __future__ import annotations

import hashlib
import json
import re
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import gap_drafts
from server.knowledge.app.gap_drafts import BuiltGap
from server.knowledge.domain.gaps import gap_id
from server.memory.app import curator_gates as gates
from server.memory.app import curator_opinions, curator_questions, curator_status
from server.memory.domain import curator as codes
from server.memory.domain import curator_prompts as prompts
from server.memory.workers import curator as worker
from server.settings import settings
from server.tasks.app import run
from server.tasks.domain.session_runs import PASS_AGENT
from server.workers import pass_context
from tests.unit import test_curator_worker as _worker_tests
from tests.unit.switch_state import switch_off, switch_stale

# The walk itself: the worker test's world answers it with no walk.
_WALK = curator_questions.walk
# The eligibility check itself: the `asked` fixture answers it by gap id.
_ELIGIBILITY = gap_drafts.eligibility

world = _worker_tests.world
ORG, NOW, DAY, COUNTS = (
    _worker_tests.ORG,
    _worker_tests.NOW,
    _worker_tests.DAY,
    _worker_tests.COUNTS,
)
NS = "team"
# The steps a question's reads belong to, in the order the walk makes them.
STEPS = ("eligibility", "definition", "draft", "stored", "other_wording", "search")
# The codes that end the walk: every question of a pass is counted under the one.
_ENDS_THE_WALK = ("gaps_off", "capture_off")


def _gap(n: int, *samples: str) -> BuiltGap:
    """The gap of a question nobody else in these tests asks."""
    head = f"QUESTION-MARK-{n} how do we deploy"
    return BuiltGap(gap_id(ORG, NS, head), head, samples)


def _passage(text: str) -> SimpleNamespace:
    return SimpleNamespace(context="Runbook", content=text)


class _Questions:
    """What the walk reads besides the worker's world, set by the test."""

    def __init__(self, world: Any) -> None:
        self.world = world
        self.gaps: list[BuiltGap] = []
        # The epoch second the latest gap build was written at.
        self.built_s = NOW - 3600
        # The capture level, or what its read raises.
        self.capture: str | Exception = "query"
        # Whether a source of the namespace is mirrored, or what the read raises.
        self.mirrored: bool | Exception = False
        self.shared: bool | Exception = True
        self.over_cap = False
        # gap id -> the code `gap_drafts.eligibility` answers, or what it raises.
        self.ineligible: dict[str, str | Exception] = {}
        # (source kind, resource id) of each review candidate.
        self.claims: set[tuple[str, str]] = set()
        # The keys a fact is stored under, deleted or not.
        self.stored: set[str] = set()
        # head -> the passages the shared search answers, or what it raises.
        self.passages: dict[str, list[Any] | Exception] = {}
        # In order: (step, the gap id, key or head it read).
        self.reads: list[tuple[str, str]] = []
        # Whether each eligibility check counted marked askers alone, in order.
        self.marked_only: list[bool] = []
        self.cost_events: list[dict[str, Any]] = []
        self.failures: list[tuple[str, str]] = []
        # Called before each question's first read with its gap id.
        self.before: Any = lambda gap: None

    def steps(self) -> list[str]:
        """The steps that read, in order, each once."""
        return list(dict.fromkeys(step for step, _ in self.reads))

    async def tick(self) -> dict[str, Any]:
        """One tick a cadence later than the last, and the row of its pass."""
        self.world.clock.advance(DAY + 1)
        assert (await worker.run_pass())["passes"] == 1
        return self.world.ledger.passes(NS)[-1]


@pytest.fixture
def asked(world: Any, monkeypatch: pytest.MonkeyPatch) -> _Questions:
    q = _Questions(world)
    world.modes = {NS: "assist"}
    switch_off()

    async def run_step(org: str, namespace: str, began: float) -> Any:
        return curator_opinions.ModelWork()

    async def most_asked(org: str, namespace: str, limit: int) -> tuple[int, list[BuiltGap]]:
        assert (org, namespace, limit) == (ORG, NS, 20)
        return (q.built_s, q.gaps[:limit])

    async def eligibility(
        org: str, namespace: str, gap: str, since_s: int, minimum: int, *, marked_only: bool = False
    ) -> tuple[str, list[str]]:
        # No erasure since the build, and the asker floor as the deployment sets it.
        assert (org, namespace, since_s, minimum) == (ORG, NS, q.built_s, 3)
        q.before(gap)
        q.reads.append(("eligibility", gap))
        q.marked_only.append(marked_only)
        code = q.ineligible.get(gap, "")
        if isinstance(code, Exception):
            raise code
        return code, ([] if code else ["a question"])

    async def already_claimed(org: str, namespace: str, kind: str, resource_id: str) -> bool:
        assert (org, namespace) == (ORG, NS)
        mine = {gap.gap_id for gap in q.gaps}
        step = (
            "definition"
            if kind == "knowledge_gap"
            else "draft"
            if resource_id in mine
            else "other_wording"
        )
        q.reads.append((step, resource_id))
        return (kind, resource_id) in q.claims

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        # The identity a promotion writes its fact under, read where the last write is,
        # a deleted fact included.
        assert (identity.org, identity.namespace, identity.agent) == (ORG, NS, PASS_AGENT)
        assert (identity.user_id, identity.session_id) == ("-", "-")
        assert kw == {
            "scope": curator_questions.WHOLE_NAMESPACE,
            "fresh": True,
            "strong": True,
            "include_tombstoned": True,
        }
        q.reads.append(("stored", key))
        return object() if key in q.stored else None

    async def shared_passages(org: str, namespace: str, query: str, top_k: int) -> list[Any]:
        assert (org, namespace, top_k) == (ORG, NS, 4)
        # The search is a call made for the org, under the namespace it reads.
        billed = curator_questions.customer._attribution.get()
        assert billed is not None and (billed.org, billed.namespace) == (ORG, NS)
        q.reads.append(("search", query))
        found = q.passages.get(query, [])
        if isinstance(found, Exception):
            raise found
        return found

    async def level_uncached(org: str, namespace: str) -> str:
        if isinstance(q.capture, Exception):
            raise q.capture
        return q.capture

    async def mirrored(org: str, namespace: str) -> bool:
        if isinstance(q.mirrored, Exception):
            raise q.mirrored
        return q.mirrored

    async def has_shared_document(org: str, namespace: str) -> bool:
        if isinstance(q.shared, Exception):
            raise q.shared
        return q.shared

    async def namespace_over_cap(org: str, namespace: str, **kw: Any) -> bool:
        return q.over_cap

    monkeypatch.setattr(curator_questions, "walk", _WALK)
    monkeypatch.setattr(curator_questions, "time", world.clock)
    monkeypatch.setattr(curator_opinions, "run_step", run_step)
    monkeypatch.setattr(gap_drafts, "most_asked", most_asked)
    monkeypatch.setattr(gap_drafts, "eligibility", eligibility)
    monkeypatch.setattr(curator_questions.definition_drafts, "already_claimed", already_claimed)
    monkeypatch.setattr(curator_questions.memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(curator_questions.knowledge_search, "shared_passages", shared_passages)
    monkeypatch.setattr(gates.capture_consent, "level_uncached", level_uncached)
    monkeypatch.setattr(gates.source_access, "has_active_mirrored_sources", mirrored)
    monkeypatch.setattr(gates.document_reads, "has_shared_document", has_shared_document)
    monkeypatch.setattr(gates, "namespace_over_cap", namespace_over_cap)
    monkeypatch.setattr(
        curator_questions, "emit_worker_cost_event_for", lambda **kw: q.cost_events.append(kw)
    )
    monkeypatch.setattr(
        pass_context, "note_failure", lambda e, what="": q.failures.append((what, str(e)))
    )
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(settings, "knowledge_gaps_min_askers", 3)
    monkeypatch.setattr(settings, "curator_cap_share", 0.25)
    return q


def _questions(row: dict[str, Any]) -> dict[str, Any]:
    return row["metadata"]["questions"]


def _codes(row: dict[str, Any]) -> list[str]:
    """The code of each question the row holds, most asked first."""
    return list(_questions(row)["by_hash"].values())


# ---------------------------------------------------------------- the order of the steps

# Each code with the step whose read ends the question under it, and how the test makes
# that step end it. Every later step would end the question too, were it reached.
_ENDS: dict[str, tuple[str, Any]] = {
    "gap_ineligible": (
        "eligibility",
        lambda q, g: q.ineligible.update({g.gap_id: gap_drafts.INELIGIBLE}),
    ),
    "older_misses": (
        "eligibility",
        lambda q, g: q.ineligible.update({g.gap_id: gap_drafts.OLDER_MISSES}),
    ),
    "erasure": ("eligibility", lambda q, g: q.ineligible.update({g.gap_id: gap_drafts.ERASURE})),
    "definition_draft_exists": (
        "definition",
        lambda q, g: q.claims.add(("knowledge_gap", g.gap_id)),
    ),
    "already_drafted": ("draft", lambda q, g: q.claims.add(("curator_draft", g.gap_id))),
    "drafted_other_wording": (
        "other_wording",
        lambda q, g: q.claims.add(("curator_draft", gap_id(ORG, NS, g.samples[1]))),
    ),
    "no_evidence": ("search", lambda q, g: q.passages.update({g.head: []})),
    "sensitive_passage": (
        "search",
        lambda q, g: q.passages.update({g.head: [_passage("the deploy password=hunter2xyzzy42")]}),
    ),
    "draftable": ("search", lambda q, g: None),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", list(_ENDS))
async def test_the_steps_run_in_order_and_the_first_to_end_wins(
    asked: _Questions, code: str
) -> None:
    """A step that ran after an earlier one ended the question would read what the
    question no longer needs, and the search would embed a question nobody may draft
    for; a wrong code would tell the admin to fix the wrong thing."""
    gap = _gap(1, "how do we ship", "deploy steps")
    asked.gaps = [gap]
    asked.passages = {gap.head: [_passage("Deploys go out on Tuesdays.")]}
    step, end = _ENDS[code]
    # Every step after the one under test would end the question as well.
    later = [c for c, (s, _) in _ENDS.items() if STEPS.index(s) > STEPS.index(step)]
    for other in later:
        if other != "draftable":
            _ENDS[other][1](asked, gap)
    end(asked, gap)

    row = await asked.tick()
    assert _codes(row) == [code]
    assert _questions(row)["counts"] == {"draftable": int(code == "draftable"), code: 1}
    # The reads stop at the step that ended the question, and come in the walk's order.
    assert asked.steps() == list(STEPS[: STEPS.index(step) + 1])
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")


@pytest.mark.asyncio
async def test_a_fact_under_the_draft_key_counts_as_drafted(asked: _Questions) -> None:
    """An accepted draft whose candidate was erased leaves the fact as the only record:
    without this read the question would be drafted a second time."""
    first, second = _gap(1, "how do we ship"), _gap(2)
    asked.gaps = [first, second]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    asked.stored = {curator_questions.draft_key(first.gap_id)}
    row = await asked.tick()
    assert _codes(row) == ["already_drafted", "draftable"]
    assert _questions(row)["counts"] == {"draftable": 1, "already_drafted": 1}
    # The first question ended at the stored fact: no other wording was read, no search.
    assert [step for step, _ in asked.reads[:4]] == ["eligibility", "definition", "draft", "stored"]
    assert [head for step, head in asked.reads if step == "search"] == [second.head]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "stop"),
    [
        ("gaps_off", lambda q, mp: mp.setattr(settings, "knowledge_gaps_enabled", False)),
        ("capture_off", lambda q, mp: setattr(q, "capture", "off")),
    ],
)
async def test_gaps_off_and_no_query_text_stop_the_walk(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch, code: str, stop: Any
) -> None:
    """Gaps off and a namespace that keeps no query text decide every question at
    once: a search made there would embed a question nobody may keep, or text the
    namespace refused."""
    asked.gaps = [_gap(n) for n in (1, 2, 3)]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    stop(asked, monkeypatch)
    row = await asked.tick()
    assert _codes(row) == [code] * 3
    assert _questions(row)["counts"] == {"draftable": 0, code: 3}
    # No question was read: no eligibility check, no claim, no fact and no search.
    assert asked.reads == []
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")


def _counted(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch, misses: dict[str, list[tuple[str, bool]]]
) -> None:
    """Decide step 1 with the eligibility check itself, over `misses`: by question,
    each miss as (its asker, whether it carries the rule mark). The store's two reads
    answer what their statements answer: the gap's row, and per question that reaches
    the floor its distinct askers and those of them with a marked miss."""

    async def validity(org: str, namespace: str, since_s: int, minimum: int) -> str:
        return ""

    async def gap_for_draft(org: str, namespace: str, gap: str) -> dict[str, Any]:
        asked.reads.append(("eligibility", gap))
        found = next(g for g in asked.gaps if g.gap_id == gap)
        return {"head": found.head, "samples": list(found.samples)}

    async def draft_queries(
        org: str, namespace: str, queries: list[str], min_askers: int
    ) -> list[tuple[str, int, int]]:
        assert (org, namespace, min_askers) == (ORG, NS, 3)
        counted = []
        for query in sorted(set(queries)):
            rows = misses.get(query, [])
            askers = {asker for asker, _ in rows}
            if len(askers) >= min_askers:
                counted.append((query, len(askers), len({a for a, marked in rows if marked})))
        return counted

    monkeypatch.setattr(gap_drafts, "eligibility", _ELIGIBILITY)
    monkeypatch.setattr(gap_drafts, "validity", validity)
    monkeypatch.setattr(gap_drafts.repo, "gap_for_draft", gap_for_draft)
    monkeypatch.setattr(gap_drafts.repo, "draft_queries", draft_queries)


def _misses(marked: int, unmarked: int) -> list[tuple[str, bool]]:
    """The misses of `marked` people whose search was recorded under the rule and of
    `unmarked` other people whose search was not."""
    return [(f"m{n}", True) for n in range(marked)] + [(f"u{n}", False) for n in range(unmarked)]


@pytest.mark.asyncio
async def test_marked_askers_decide_the_floor_in_a_mirrored_namespace(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a namespace with a mirrored source an unmarked miss may depend on what a
    mirror held for its asker: counted towards the floor it would draft from a
    question too few people are known to have asked without one, and held against the
    floor it would keep a question three marked askers support from its draft."""
    enough, short = _gap(1), _gap(2)
    asked.gaps = [enough, short]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    asked.mirrored = True
    _counted(asked, monkeypatch, {enough.head: _misses(3, 1), short.head: _misses(2, 1)})
    row = await asked.tick()
    assert _codes(row) == ["draftable", "older_misses"]
    assert _questions(row)["counts"] == {"draftable": 1, "older_misses": 1}
    # The question that waits ended at step 1: no claim was read and no search made.
    assert [step for step, read in asked.reads if read in (short.gap_id, short.head)] == [
        "eligibility"
    ]
    assert [head for step, head in asked.reads if step == "search"] == [enough.head]


@pytest.mark.asyncio
async def test_a_namespace_without_a_mirrored_source_counts_every_asker(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace with no mirrored source has no miss that depends on a mirror: were
    its unmarked misses left out, it would lose every question asked before the mark
    was written."""
    mixed, unmarked, short = _gap(1), _gap(2), _gap(3)
    asked.gaps = [mixed, unmarked, short]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    _counted(
        asked,
        monkeypatch,
        {mixed.head: _misses(2, 1), unmarked.head: _misses(0, 3), short.head: _misses(2, 0)},
    )
    row = await asked.tick()
    assert _codes(row) == ["draftable", "draftable", "gap_ineligible"]


@pytest.mark.asyncio
async def test_the_walk_no_longer_stops_for_a_mirrored_source(asked: _Questions) -> None:
    """A walk that stopped for a mirrored source would draft nothing for the namespace
    with the most documents; one that went on counting every asker there would count
    misses that depend on a mirror."""
    asked.gaps = [_gap(n) for n in (1, 2, 3)]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    asked.mirrored = True
    row = await asked.tick()
    assert _codes(row) == ["draftable"] * 3
    # Every question was read through to its search, each counted by marked askers.
    assert asked.steps() == ["eligibility", "definition", "draft", "stored", "search"]
    assert asked.marked_only == [True] * 3
    assert "mirrored_source" not in codes.QUESTION_TITLES
    # Without a mirrored source the walk counts as `knowledge.gaps.draft` does.
    asked.mirrored, asked.marked_only = False, []
    row = await asked.tick()
    assert (_codes(row), asked.marked_only) == (["draftable"] * 3, [False] * 3)


@pytest.mark.asyncio
async def test_a_mirror_read_that_fails_counts_marked_askers_only(
    asked: _Questions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registration that cannot be read may be a mirrored source: counted as none,
    the walk would count misses that depend on a mirror. A marked miss is safe to
    count in any namespace, so the walk goes on with those alone."""
    marked, unmarked = _gap(1), _gap(2)
    asked.gaps = [marked, unmarked]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    asked.mirrored = ConnectionError("no answer")
    _counted(asked, monkeypatch, {marked.head: _misses(3, 0), unmarked.head: _misses(0, 3)})
    row = await asked.tick()
    assert _codes(row) == ["draftable", "older_misses"]
    assert asked.failures == [("mirrored_source", "no answer")]
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")


@pytest.mark.asyncio
async def test_a_check_that_cannot_be_read_is_not_met(asked: _Questions) -> None:
    """A consent or an eligibility rule that could not be read and counted as met
    would let the walk search for a question it may not keep."""
    gap = _gap(1)
    asked.gaps = [gap]
    asked.passages = {gap.head: [_passage("Deploys go out on Tuesdays.")]}
    unread = ConnectionError("no answer")
    asked.capture = unread
    row = await asked.tick()
    assert (_codes(row), asked.reads) == (["capture_off"], [])
    asked.capture = "query"
    # The eligibility check raises for a consent it cannot read: the question ends there.
    asked.ineligible = {gap.gap_id: unread}
    row = await asked.tick()
    assert (_codes(row), asked.steps()) == (["gap_ineligible"], ["eligibility"])
    asked.ineligible, asked.reads = {}, []
    # A namespace whose shared documents cannot be read has none: no search is made.
    asked.shared = unread
    row = await asked.tick()
    assert _codes(row) == ["no_evidence"] and "search" not in asked.steps()
    assert [what for what, _ in asked.failures] == ["prerequisite", "eligibility", "prerequisite"]


@pytest.mark.asyncio
async def test_a_namespace_without_a_shared_document_makes_no_search(asked: _Questions) -> None:
    """The entry `shared_documents` of the setup list is this read: every question a
    search would decide has no evidence, and none is embedded."""
    asked.gaps = [_gap(1), _gap(2)]
    asked.shared = False
    row = await asked.tick()
    assert _codes(row) == ["no_evidence", "no_evidence"]
    assert "search" not in asked.steps() and asked.cost_events == []


@pytest.mark.asyncio
async def test_no_walk_without_the_orgs_model_calls_or_the_curators_share(
    asked: _Questions,
) -> None:
    """The search embeds the question: made for an org that switched its model calls
    off, or past the curator's share of the cap, it would send and spend what the
    switch and the cap forbid."""
    gap = _gap(1)
    asked.gaps = [gap]
    asked.passages = {gap.head: [_passage("Deploys go out on Tuesdays.")]}
    for close in (lambda: switch_off(ORG), switch_stale, lambda: setattr(asked, "over_cap", True)):
        switch_off()
        asked.over_cap = False
        close()
        row = await asked.tick()
        assert "questions" not in row["metadata"] and asked.reads == []
        assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
        assert row["metadata"]["counts"] == COUNTS
    # What stops every question is said whatever the switch and the cap are.
    asked.capture = "off"
    row = await asked.tick()
    assert _codes(row) == ["capture_off"]
    asked.capture, asked.over_cap = "query", False
    switch_off()
    row = await asked.tick()
    assert _codes(row) == ["draftable"]
    # The search's spend is the namespace's, under the curator's operation.
    (event,) = asked.cost_events
    assert {k: v for k, v in event.items() if k != "started"} == {
        "org": ORG,
        "namespace": NS,
        "operation": "worker.curator",
        "agent": PASS_AGENT,
    }


# ---------------------------------------------------------------- the draft key


def test_the_draft_key_is_keyed_and_stable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gap's id is a hash of its question: a key that held it, or an unkeyed hash of
    it, would let any reader of a key test a guessed question against it."""
    first, second = _gap(1).gap_id, _gap(2).gap_id
    key = curator_questions.draft_key(first)
    assert re.fullmatch(r"curator/gap/[0-9a-f]{12}", key)
    assert key == curator_questions.draft_key(first)
    assert key != curator_questions.draft_key(second)
    digits = key.removeprefix("curator/gap/")
    assert digits not in first and first[:12] != digits
    assert digits != hashlib.sha256(first.encode()).hexdigest()[:12]
    # The pass row's hash of the question is keyed under another label: it is no key.
    row_hash = curator_questions.question_hash(first)
    assert re.fullmatch(r"[0-9a-f]{12}", row_hash) and row_hash != digits
    assert row_hash not in first
    # Both follow the deployment's secret.
    monkeypatch.setattr(settings, "jwt_secret", settings.jwt_secret + "-another")
    assert curator_questions.draft_key(first) != key
    assert curator_questions.question_hash(first) != row_hash


# ---------------------------------------------------------------- the pass row


@pytest.mark.asyncio
async def test_no_question_text_reaches_the_pass_row(asked: _Questions) -> None:
    """Every viewer of the namespace reads the row, and it outlives the questions: a
    head, a sample, a passage, a gap's id or a draft key in it would show a question to
    people `knowledge.gaps.list` refuses, and keep it after its erasure."""
    asked.gaps = [_gap(n, f"SAMPLE-MARK-{n} shipping") for n in range(1, 31)]
    asked.passages = {g.head: [_passage(f"PASSAGE-MARK on {g.head}")] for g in asked.gaps}
    # The longest code, twenty times.
    longest = max(codes.QUESTION_TITLES, key=len)
    assert longest == "definition_draft_exists"
    asked.claims = {("knowledge_gap", g.gap_id) for g in asked.gaps}
    row = await asked.tick()
    stored = _questions(row)
    assert len(stored["by_hash"]) == codes.QUESTIONS_A_PASS == 20
    assert stored["counts"] == {"draftable": 0, longest: 20}
    assert set(stored) == {"counts", "by_hash"}
    assert list(stored["by_hash"]) == [
        curator_questions.question_hash(g.gap_id) for g in asked.gaps[:20]
    ]
    assert all(re.fullmatch(r"[0-9a-f]{12}", prefix) for prefix in stored["by_hash"])
    text = json.dumps(row["metadata"])
    assert "MARK" not in text and "curator/gap" not in text
    for gap in asked.gaps:
        assert gap.gap_id not in text
        assert curator_questions.draft_key(gap.gap_id).removeprefix("curator/gap/") not in text
    # Each code a question ends under adds a count, so the largest the walk stores is a
    # mix: one question under each of some codes, and the longest code for the rest.
    # A code alone adds a count of its length and shortens one entry of `by_hash` by
    # what it lacks of the longest, so the largest mix of each size takes the longest
    # codes. The draft step keeps a material hash beside each question it decided.
    alone = sorted(
        (c for c in codes.QUESTION_TITLES if c not in (longest, *_ENDS_THE_WALK)),
        key=len,
        reverse=True,
    )
    mixes = [
        curator_questions.Walk(
            decided=[
                (f"{n:012x}", code)
                for n, code in enumerate(
                    [*alone[:size], *[longest] * (codes.QUESTIONS_A_PASS - size)]
                )
            ],
            shown={f"{n:012x}": "f" * 12 for n in range(codes.QUESTIONS_A_PASS)},
        ).metadata()
        for size in range(min(len(alone), codes.QUESTIONS_A_PASS) + 1)
    ]
    mixed = max(mixes, key=lambda questions: len(run._dumps(questions)))
    assert len(mixed["questions"]["counts"]) > 2
    assert 2200 > len(run._dumps(mixed)) > len(run._dumps({"questions": stored}))
    # With the largest model step beside it, the row stays under its bound.
    opinion = {
        "memory_id": "00000000-0000-0000-0000-000000000001",
        "hash_prefix": "0" * 16,
        "verdict": max(prompts.VERDICT_TITLES, key=len),
        "reason": max(prompts.REASON_TITLES, key=len),
        "guide_revision": 2**31,
    }
    largest = {
        **row["metadata"],
        **mixed,
        "unavailable": dict.fromkeys(codes.SECTIONS, "no_usage_labels"),
        "opinions": [opinion] * codes.OPINIONS_A_PASS,
    }
    assert len(run._dumps(largest)) < codes.PASS_METADATA_MAX


@pytest.mark.asyncio
async def test_a_namespace_with_no_gap_counts_zero_and_a_findings_pass_does_not_walk(
    asked: _Questions,
) -> None:
    """`draftable: 0` says the pass looked and found none; a row without the key says
    it did not look. Read alike, a namespace nobody asks in would wait for a draft."""
    row = await asked.tick()
    assert _questions(row) == {"counts": {"draftable": 0}, "by_hash": {}}
    asked.gaps = [_gap(1)]
    asked.world.modes = {NS: "findings"}
    row = await asked.tick()
    assert set(row["metadata"]) == {
        "mode",
        "outcome",
        "counts",
        "unavailable",
        "duration_ms",
        "findings_stored",
    }
    assert asked.reads == []


@pytest.mark.asyncio
async def test_the_time_bound_and_a_changed_mode_end_the_walk(asked: _Questions) -> None:
    """A walk that went on past the pass's time bound would outlive its lease, and one
    that went on after the mode was turned off would read a namespace that withdrew."""
    asked.gaps = [_gap(n) for n in (1, 2, 3)]
    asked.passages = {g.head: [_passage("Deploys go out on Tuesdays.")] for g in asked.gaps}
    second = asked.gaps[1].gap_id
    asked.before = lambda gap: gap == second and asked.world.clock.advance(codes.PASS_SECONDS)
    row = await asked.tick()
    assert (_codes(row), row["metadata"]["outcome"]) == (["draftable"] * 2, "time_bound")
    assert row["status"] == "completed" and row["metadata"]["counts"] == COUNTS

    asked.before = lambda gap: gap == second and asked.world.modes.update({NS: "findings"})
    row = await asked.tick()
    assert (_codes(row), row["metadata"]["outcome"]) == (["draftable"] * 2, "mode_changed")


@pytest.mark.asyncio
async def test_a_walk_that_fails_keeps_the_pass_and_counts_no_question(
    asked: _Questions,
) -> None:
    """The counts and the opinions are done when the walk starts: a search that raised
    and failed the pass would lose them, and a question counted before the failure
    would read as the whole walk."""
    asked.gaps = [_gap(1), _gap(2)]
    asked.passages = {
        asked.gaps[0].head: [_passage("Deploys go out on Tuesdays.")],
        asked.gaps[1].head: RuntimeError("the embedder is down"),
    }
    row = await asked.tick()
    assert (row["status"], row["metadata"]["outcome"]) == ("completed", "ok")
    assert row["metadata"]["counts"] == COUNTS and "questions" not in row["metadata"]
    assert asked.failures == [("questions", "the embedder is down")]
    # The failed search's spend, if any, is still recorded.
    assert len(asked.cost_events) == 2


@pytest.mark.asyncio
async def test_an_erasure_during_the_pass_stores_no_question(asked: _Questions) -> None:
    """A question's hash kept after an erasure that reached the namespace during the
    pass would name a question the erasure deleted."""
    asked.gaps = [_gap(1)]
    asked.passages = {asked.gaps[0].head: [_passage("Deploys go out on Tuesdays.")]}
    asked.world.erasing = {NS}
    row = await asked.tick()
    assert row["metadata"]["outcome"] == "erasure" and "questions" not in row["metadata"]


# ---------------------------------------------------------------- what the status serves


def test_status_serves_the_counts_with_their_titles() -> None:
    """A surface prints the title it is sent: a count without one, or under a code the
    walk does not answer, would be printed as a bare word nobody can act on."""
    walked = curator_questions.Walk(
        decided=[("a" * 12, "no_evidence"), ("b" * 12, "draftable"), ("c" * 12, "no_evidence")]
    )
    row = {
        "run_id": "cur-1800000000",
        "started_at": run.UNIX_EPOCH,
        "status": "completed",
        "metadata": run._dumps({"mode": "assist", "outcome": "ok", **walked.metadata()}),
    }
    served = curator_status._last_pass(row).model_dump()["questions"]
    assert served == [
        {"code": "draftable", "title": "A shared document could answer it", "count": 1},
        {"code": "no_evidence", "title": "No shared document answers it", "count": 2},
    ]
    # A row without the walk, one from a build before it, and counts of another shape.
    for metadata in (
        {"mode": "findings"},
        {"questions": "none"},
        {"questions": {"counts": {"draftable": True, "later_code": 3, "erasure": "2"}}},
    ):
        row["metadata"] = run._dumps(metadata)
        assert curator_status._last_pass(row).questions == []
    # Every code the walk answers has its words, each its own.
    answered = {v for k, v in vars(codes).items() if k.startswith("QUESTION_") and type(v) is str}
    assert answered == set(codes.QUESTION_TITLES)
    assert len(set(codes.QUESTION_TITLES.values())) == len(codes.QUESTION_TITLES)
    assert (gap_drafts.INELIGIBLE, gap_drafts.ERASURE) == ("gap_ineligible", "erasure")
    assert gap_drafts.OLDER_MISSES == codes.QUESTION_OLDER_MISSES == "older_misses"
