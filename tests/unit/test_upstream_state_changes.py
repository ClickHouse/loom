"""Upstream notes for a refuted or set-aside upstream (`server.memory.domain.upstream`): when
an upstream's state raises a note on the rows resting on it, what the note names, and what
settles it. Each case judges one edge as a read does (`app.upstream._row_notes`): the claim
changes against `reference_time`, the state changes against `state_reference`, both moved by
the dependent's own state run."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from server.memory.domain.upstream import (
    EPOCH,
    Cause,
    Change,
    ChangeKind,
    Edge,
    KeepArgs,
    Note,
    SameClaims,
    Version,
    changes,
    content_run,
    event_times,
    first_declared,
    keep_args,
    parse_cause,
    reference_time,
    state_changes,
    state_reference,
    state_run_start,
)

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
NOW = T0 + timedelta(days=30)
HYP = "hyp:ledger-latency"
DEP = "decisions/ledger"
# The dependent's writer, and another person.
DANA, ELI = "dana", "eli"


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def edge(minutes: float = 0, *, author: str = ELI, declared: float | None = 0) -> Edge:
    """The `depends_on` edge from the dependent to the hypothesis, written `minutes` after
    T0, by `author`, declared `declared` minutes after T0 (None: by no build)."""
    return Edge(
        DEP,
        HYP,
        "depends_on",
        at(minutes).replace(microsecond=0),
        author=author,
        declared=None if declared is None else at(declared),
    )


def version(key: str, mid: str, minutes: float, sha: str, **kw: Any) -> Version:
    stamp = at(minutes)
    fields: dict[str, Any] = {
        "memory_key": key,
        "memory_id": mid,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "version": int(stamp.timestamp() * 1e9),
        "stamped_at": stamp,
        "content_sha256": sha,
        "actor": f"human:{DANA}",
    }
    return Version(**(fields | kw))


def hyp(minutes: float, state: str = "", cause: str = "", sha: str = "h1", **kw: Any) -> Version:
    """A version of the hypothesis, in `state` with `cause` (`record_kinds.cause_value`)."""
    kw.setdefault("actor", f"human:{ELI}")
    return version(
        HYP, "up", minutes, sha, memory_type="hypothesis", state=state, state_cause=cause, **kw
    )


def dep(minutes: float, sha: str = "d1", state: str = "", cause: str = "", **kw: Any) -> Version:
    """A version of the dependent decision, written by its writer unless `actor` says."""
    return version(
        DEP, "dep", minutes, sha, memory_type="decision", state=state, state_cause=cause, **kw
    )


def refuted(minutes: float, by: str = "exp:latency-run") -> Version:
    return hyp(minutes, "refuted", by, actor=f"human:{ELI}")


def states_of(*versions: Version) -> list[Version]:
    states, _ = event_times(versions)
    return states


def judge(e: Edge, dependent: list[Version], upstream: list[Version]) -> list[Change]:
    """The changes a read of the dependent lists on `e`: claim changes, then state changes,
    each against the reference time the dependent's own state run moves."""
    own = states_of(*dependent)
    run = content_run(own, SameClaims(), dependent=True)
    assert run is not None
    start = state_run_start(own)
    own_start = start.stamped_at if start else EPOCH
    rows = {"up": states_of(*upstream)}
    found = changes(e, reference_time(e, run, own_start), rows, SameClaims(), NOW)
    assert found is not None
    return found + state_changes(e, rows, state_reference(e, run, own_start), NOW)


def kinds(found: list[Change]) -> list[tuple[str, datetime]]:
    return [(c.kind, c.changed_at) for c in found]


# --- what a state change names ---------------------------------------------------------


def test_a_refuted_upstream_raises_a_refuted_change_naming_the_experiment() -> None:
    found = judge(edge(), [dep(-10)], [hyp(-20), refuted(30)])
    assert kinds(found) == [("refuted", at(30))]
    [change] = found
    assert change.cause == Cause("experiment", experiment_key="exp:latency-run")
    assert change.changed_by == f"human:{ELI}" and change.then is None
    # The state's reference time is its own: the claim's is the edge's write.
    assert change.since is not None and change.since < at(30)


def test_a_writer_refutation_names_the_writer() -> None:
    [change] = judge(edge(), [dep(-10)], [hyp(-20), refuted(30, by="writer")])
    assert change.cause == Cause("writer")


def test_a_set_aside_upstream_raises_a_set_aside_change_with_reason_and_note() -> None:
    aside = hyp(30, "set_aside", "constraint\nthe ledger moved to the new cluster")
    [change] = judge(edge(), [dep(-10)], [hyp(-20), aside])
    assert (change.kind, change.changed_at) == ("set_aside", at(30))
    assert change.cause == Cause(
        "set_aside", reason="constraint", note="the ledger moved to the new cluster"
    )


def test_parse_cause_reads_each_state() -> None:
    assert parse_cause("refuted", "exp:a") == Cause("experiment", experiment_key="exp:a")
    assert parse_cause("refuted", "writer") == Cause("writer")
    # A refuted row with no `kind-status-by:` tag was refuted by its writer, as its label says.
    assert parse_cause("refuted", "") == Cause("writer")
    assert parse_cause("set_aside", "premise\n") == Cause("set_aside", reason="premise")
    assert parse_cause("", "") is None


# --- the order of edge and state --------------------------------------------------------


def test_another_persons_edge_to_an_already_refuted_upstream_raises_a_note() -> None:
    # Eli links Dana's decision to a hypothesis refuted ten minutes before.
    found = judge(edge(40, declared=40), [dep(-10)], [hyp(-20), refuted(30)])
    assert kinds(found) == [("refuted", at(30))]


def test_the_dependents_own_writer_linking_to_a_refuted_upstream_raises_none() -> None:
    found = judge(edge(40, author=DANA, declared=40), [dep(-10)], [hyp(-20), refuted(30)])
    assert found == []
    # A refutation after the writer's own edge still raises it.
    found = judge(edge(40, author=DANA, declared=40), [dep(-10)], [hyp(-20), refuted(50)])
    assert kinds(found) == [("refuted", at(50))]


def test_a_claim_written_after_another_persons_edge_counts_from_then() -> None:
    # Dana wrote the decision's current text after Eli's edge and after the refutation.
    found = judge(edge(5, declared=5), [dep(-10), dep(40, "d2")], [hyp(-20), refuted(30)])
    assert found == []


def test_an_edge_without_a_declaration_follows_todays_rule() -> None:
    # Written by a build with no declaration: a state run before its write raises nothing.
    assert judge(edge(40, declared=None), [dep(-10)], [hyp(-20), refuted(30)]) == []
    found = judge(edge(40, declared=None), [dep(-10)], [hyp(-20), refuted(50)])
    assert kinds(found) == [("refuted", at(50))]
    assert first_declared(edge(40, declared=None)) is None


# --- settling -------------------------------------------------------------------------


def test_still_holds_settles_a_state_note() -> None:
    # The re-affirm writes the edge again at 45, keeping its declaration at 0.
    reaffirmed = edge(45, declared=0)
    assert first_declared(reaffirmed) is None
    assert judge(reaffirmed, [dep(-10)], [hyp(-20), refuted(30)]) == []


def test_still_true_settles_a_state_note_under_mains_verify() -> None:
    # memory.verify stores a human's attestation of the current hash on a new version.
    verified = dep(45, verified_by=f"human:{DANA}", verified_at=at(45), verified_sha256="d1")
    upstream = [hyp(-20), refuted(30)]
    assert kinds(judge(edge(), [dep(-10)], upstream)) == [("refuted", at(30))]
    assert judge(edge(), [dep(-10), verified], upstream) == []


def test_edit_settles_a_state_note() -> None:
    assert judge(edge(), [dep(-10), dep(45, "d2")], [hyp(-20), refuted(30)]) == []


def test_setting_the_dependent_aside_settles_its_claim_and_state_notes() -> None:
    upstream = [hyp(-20), hyp(10, sha="h2"), hyp(30, "refuted", "exp:latency-run", sha="h2")]
    assert kinds(judge(edge(), [dep(-10)], upstream)) == [
        ("revised", at(10)),
        ("refuted", at(30)),
    ]
    aside = dep(45, state="set_aside", cause="premise\nhyp:ledger-latency")
    assert judge(edge(), [dep(-10), aside], upstream) == []


def test_the_dependents_own_refutation_settles_its_notes_from_then_on() -> None:
    def resting(minutes: float, state: str = "", cause: str = "") -> Version:
        """A version of a hypothesis resting on the upstream, in `state`."""
        return version(
            DEP, "dep", minutes, "d1", memory_type="hypothesis", state=state, state_cause=cause
        )

    upstream = [hyp(-20), hyp(10, sha="h2")]
    assert kinds(judge(edge(), [resting(-10)], upstream)) == [("revised", at(10))]
    # An experiment refutes the resting hypothesis at 45, which starts its own state run.
    own = [resting(-10), resting(45, "refuted", "exp:latency-run")]
    assert judge(edge(), own, upstream) == []
    # A change after the refutation is noted.
    assert kinds(judge(edge(), own, [*upstream, hyp(60, sha="h3")])) == [("revised", at(60))]


def test_restoring_the_dependent_brings_its_notes_back() -> None:
    upstream = [hyp(-20), refuted(30)]
    aside = dep(45, state="set_aside", cause="premise\nhyp:ledger-latency")
    found = judge(edge(), [dep(-10), aside, dep(60)], upstream)
    assert kinds(found) == [("refuted", at(30))]


def test_a_return_to_open_clears_the_note() -> None:
    assert judge(edge(), [dep(-10)], [hyp(-20), refuted(30), hyp(40)]) == []


def test_a_restore_of_the_upstream_clears_the_note() -> None:
    aside = hyp(30, "set_aside", "scope\n")
    assert judge(edge(), [dep(-10)], [hyp(-20), aside, hyp(40)]) == []


def test_a_tag_only_edit_that_keeps_the_state_raises_nothing() -> None:
    # A later version of the refuted hypothesis keeps its state: the run started at 30, which
    # the re-affirm at 35 settled.
    upstream = [hyp(-20), refuted(30), refuted(50)]
    assert judge(edge(35, declared=0), [dep(-10)], upstream) == []


def test_a_settled_state_note_is_raised_again_by_a_new_run() -> None:
    upstream = [hyp(-20), refuted(30), hyp(40), refuted(50)]
    assert kinds(judge(edge(35, declared=0), [dep(-10)], upstream)) == [("refuted", at(50))]


def test_a_redaction_of_an_older_version_raises_no_settled_state_note_again() -> None:
    # Revised at 10, refuted at 30, re-affirmed at 45; memory.redact then stamps the first
    # version's redacted_at at 90 in place, which moves every later event time.
    upstream = [
        hyp(-20, redacted_at=at(90)),
        hyp(10, sha="h2"),
        hyp(30, "refuted", "exp:latency-run", sha="h2"),
    ]
    assert judge(edge(45, declared=0), [dep(-10)], upstream) == []


def test_rows_of_no_kind_have_no_state_run() -> None:
    plain = [version(HYP, "up", -20, "h1"), version(HYP, "up", 30, "h1")]
    assert state_run_start(states_of(*plain)) is None
    assert state_changes(edge(), {"up": states_of(*plain)}, EPOCH, NOW) == []


def test_a_cut_row_whose_run_reaches_its_oldest_version_raises_nothing() -> None:
    rows = {"up": states_of(refuted(30), refuted(40))}
    assert state_changes(edge(), rows, EPOCH, NOW, cut={"up"}) == []
    rows = {"up": states_of(hyp(20), refuted(30))}
    assert kinds(state_changes(edge(), rows, EPOCH, NOW, cut={"up"})) == [("refuted", at(30))]


def test_a_deleted_refuted_upstream_raises_retired_not_refuted() -> None:
    gone = hyp(40, "refuted", "exp:latency-run", tombstoned_at=at(40))
    found = judge(edge(35, declared=0), [dep(-10)], [hyp(-20), refuted(30), gone])
    assert kinds(found) == [("retired", at(40))]


def test_keep_args_answers_for_the_new_kinds() -> None:
    e = edge()
    states: tuple[ChangeKind, ...] = ("refuted", "set_aside")
    for kind in states:
        note = Note(dep(-10), e, at(0), (Change(e, hyp(30), kind, at(30), None, None),))
        assert keep_args("team", note) == KeepArgs("team", DEP, HYP, "depends_on", None)
