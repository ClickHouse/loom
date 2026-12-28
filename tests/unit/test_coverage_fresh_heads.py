"""Coverage is judged against this call's heads, not the cache's."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from server.code.api.models_status import (
    CodeCompilerTier,
    CodeIndexStatusOutput,
    CodeTierHealth,
)
from server.code.app.index_status import _fresh_heads
from server.code.domain.index.tier_health import recovered, state_key

AT = datetime(2026, 9, 25, 17, 0, tzinfo=UTC)


def _cached() -> CodeIndexStatusOutput:
    st = CodeIndexStatusOutput.model_construct(
        git_head="5d00ecff",
        clone_head="5d00ecff",
        compiler_tiers=[
            CodeCompilerTier(
                producer="scip-clang",
                tool="scip-clang",
                label="C++",
                watermark_key="scip_commit",
                commit="old0",
                lag=3,
            )
        ],
    )
    return st


def test_a_stale_cached_status_takes_the_fresh_state_rows() -> None:
    cached = _cached()
    st = cached.model_copy()
    state = {
        "git_head": {"value": "585f97e8", "updated_at": "2026-09-25 17:15:27"},
        "clone_head": {"value": b"5e65b017\x00"},
        "scip_commit": {"value": "5e65b017", "updated_at": "2026-09-25 17:32:00"},
    }
    _fresh_heads(st, state, "clang", ("clang",))
    assert (st.git_head, st.clone_head) == ("585f97e8", "5e65b017")
    assert st.compiler_tiers[0].commit == "5e65b017"
    assert st.compiler_tiers[0].updated_at == "2026-09-25 17:32:00"
    # the cached lag counted from old0, not from the watermark the card now shows
    assert st.compiler_tiers[0].lag == -1
    # the cached row itself is untouched (model_copy is shallow)
    assert cached.git_head == "5d00ecff" and cached.compiler_tiers[0].commit == "old0"


def test_an_empty_state_read_keeps_the_cached_heads() -> None:
    st = _cached().model_copy()
    st.tier_health = [CodeTierHealth(tier="clang", lag_commits=3)]
    _fresh_heads(st, {}, "clang", ("clang",))
    assert st.git_head == "5d00ecff" and st.compiler_tiers[0].commit == "old0"
    assert [t.lag_commits for t in st.tier_health] == [3]


def test_a_cached_card_of_a_tier_the_entry_stopped_running_goes() -> None:
    """Go's card is cached from before its last go.mod went: this call's tiers decide."""
    st = _cached().model_copy()
    go = st.compiler_tiers[0].model_copy(
        update={"producer": "go", "label": "Go", "watermark_key": "scip_commit_go"}
    )
    st.compiler_tiers = [*st.compiler_tiers, go]
    state = {"scip_commit": {"value": "old0"}, "scip_commit_go": {"value": "0ld60"}}
    _fresh_heads(st, state, "clang", ("clang",))
    assert [(t.producer, t.commit, t.lag) for t in st.compiler_tiers] == [("clang", "old0", 3)]


def test_the_primary_fields_follow_the_fresh_tiers() -> None:
    """An entry naming no producer was cached with Go as its primary; its tree now calls for
    Python only, so the answer names Python as the primary throughout."""
    st = CodeIndexStatusOutput.model_construct(
        git_head="5d00ecff",
        clone_head="5d00ecff",
        scip_producer="go",
        scip_commit="a" * 8,
        scip_lag=2,
        compiler_tiers=[
            CodeCompilerTier(
                producer="go",
                tool="scip-go",
                label="Go",
                watermark_key="scip_commit_go",
                commit="a" * 8,
                lag=2,
                primary=True,
            )
        ],
    )
    state = {"scip_commit_go": {"value": "a" * 8}, "scip_commit_py": {"value": "b" * 8}}
    _fresh_heads(st, state, "", ("python",))
    assert [(t.producer, t.primary) for t in st.compiler_tiers] == [("python", True)]
    assert (st.scip_producer, st.scip_commit, st.scip_lag) == ("python", "b" * 8, -1)


def test_the_python_watermark_by_name_follows_the_state_too() -> None:
    st = _cached().model_copy(update={"scip_commit_py": "0ldpy", "scip_py_lag": 4})
    _fresh_heads(
        st,
        {"scip_commit": {"value": "old0"}, "scip_commit_py": {"value": "0ldpy"}},
        "clang",
        ("clang",),
    )
    assert (st.scip_commit_py, st.scip_py_lag) == ("0ldpy", 4)
    _fresh_heads(
        st,
        {"scip_commit": {"value": "old0"}, "scip_commit_py": {"value": "n3wpy"}},
        "clang",
        ("clang",),
    )
    assert (st.scip_commit_py, st.scip_py_lag) == ("n3wpy", -1)


@pytest.mark.parametrize(
    ("head", "clone", "mark", "lags", "health"),
    [
        ("5d00ecff", "5d00ecff", "old0", (0, 0, 0, 0), (0, 0, 0)),
        ("5d00ecff", "5e65b017", "old0", (-1, -1, -1, -1), (-1, -1, -1)),
        ("585f97e8", "5d00ecff", "old0", (-1, 0, 0, 0), (-1, 0, 0)),
        ("5d00ecff", "5d00ecff", "n3w0", (0, -1, -1, 0), (0, -1, 0)),
    ],
    ids=["nothing-moved", "tip-moved", "head-moved", "watermark-moved"],
)
def test_a_lag_stays_only_while_its_watermark_and_the_clone_tip_are_the_ones_it_counted(
    head: str,
    clone: str,
    mark: str,
    lags: tuple[int, int, int, int],
    health: tuple[int, int, int],
) -> None:
    """The cache counted lag 0 from each watermark to the tip 5d00ecff: the fast tier's,
    the C++ card's (the primary) and Python's by name. A tip that moved drops every lag; a
    watermark that moved drops its own. The health rows say the same, Python's too, which
    has no card here."""
    st = _cached().model_copy(
        update={"fast_tier_lag": 0, "scip_commit_py": "0ldpy", "scip_py_lag": 0}
    )
    st.compiler_tiers = [st.compiler_tiers[0].model_copy(update={"lag": 0})]
    tiers = ("ingest", "clang", "python")
    cached = [CodeTierHealth(tier=tier, lag_commits=0) for tier in tiers]
    st.tier_health = cached
    state = {
        "git_head": {"value": head},
        "clone_head": {"value": clone},
        "scip_commit": {"value": mark},
        "scip_commit_py": {"value": "0ldpy"},
        **{state_key(tier): {"value": recovered(tier, AT).to_json()} for tier in tiers},
    }
    _fresh_heads(st, state, "clang", ("clang",))
    assert (st.git_head, st.clone_head) == (head, clone)
    assert (st.fast_tier_lag, st.compiler_tiers[0].lag, st.scip_lag, st.scip_py_lag) == lags
    assert tuple({t.tier: t.lag_commits for t in st.tier_health}[tier] for tier in tiers) == health
    assert [t.lag_commits for t in cached] == [0, 0, 0]  # the cached rows are untouched


def test_the_health_rows_are_of_the_tiers_and_outcomes_in_the_state() -> None:
    """Cached: C++ failing, and Go from before its last go.mod went. The state read now has
    C++ recovered and no Go record."""
    st = _cached().model_copy()
    st.tier_health = [
        CodeTierHealth(tier="clang", state="failing", kind="harness", lag_commits=3),
        CodeTierHealth(tier="go", lag_commits=3),
    ]
    state = {
        "scip_commit": {"value": "old0"},
        state_key("clang"): {"value": recovered("clang", AT).to_json()},
    }
    _fresh_heads(st, state, "clang", ("clang",))
    assert [(t.tier, t.state, t.lag_commits) for t in st.tier_health] == [("clang", "ok", 3)]
