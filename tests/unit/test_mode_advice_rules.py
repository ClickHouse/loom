"""The mode advice rules: which signals give which move, how a move is cut to the lower of
the capability and terms ceilings, and that a move is given only when every signal it
reads was read and the admin could set its target."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from server.knowledge.api.models_contract import RungChoice
from server.knowledge.domain import mode_advice, modes
from server.knowledge.domain.mode_advice import DataSetMode, Move, Signals, Thresholds
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.source_contract import (
    Capabilities,
    DataSet,
    QualificationReport,
    Terms,
    Word,
    WordResult,
    capabilities_from,
)

DIGEST = "d" * 64
AT = datetime.fromtimestamp(1_800_000_000, UTC)
INDEX_WORDS: tuple[Word, ...] = ("listing", "list_changes", "removal_evidence", "live_ops")
ALLOWED, LIVE = Terms("allowed"), Rung("live")
T = Thresholds(
    promote_reads_per_day=50.0,
    latency_share=0.5,
    rate_limited_share=0.01,
    cache_repeat_share=0.3,
    demote_reads_per_week=1.0,
    demote_min_cost_usd=5.0,
)
BUSY_SLOW = Signals(live_calls_per_day=60.0, live_p95_share=0.6, rate_limited_share=0.0)
IDLE_COSTLY = Signals(reads_per_week=0.0, sync_cost_usd=6.0, window_covered=True)


def _caps(proven: Iterable[Word]) -> Capabilities:
    held = frozenset(proven)
    results = tuple(WordResult(w, "proven", "", "f") for w in held)
    return capabilities_from(
        held, QualificationReport(DIGEST, "offline", "v1", results, AT), DIGEST
    )


def _at(
    *,
    proven: Iterable[Word] = INDEX_WORDS,
    terms: Terms = ALLOWED,
    choice: Rung | None = LIVE,
    permissions_s: int = 3600,
    window: bool = False,
    permissioned: bool = False,
) -> DataSetMode:
    """The one data set `documents` of a source in a personal namespace, so no team
    credential adds a word, read at the admin's `choice`; a `permissioned` one's copies
    need `document_permissions`."""
    caps = _caps(proven)
    ds = DataSet("documents", frozenset(proven))
    flags = {"team_namespace": False, "permissioned": permissioned}
    return DataSetMode(
        data_set=ds,
        mode=modes.mode(caps, ds, terms, choice, **flags),
        caps=caps,
        permissions_s=permissions_s,
        window=window,
        **flags,
    )


# (case, data set, signals, (rule, to, reasons) or None)
CASES: list[tuple[str, DataSetMode, Signals, tuple[str, Rung, tuple[str, ...]] | None]] = [
    (
        "busy and slow live -> index",
        _at(),
        BUSY_SLOW,
        ("promote_index", Rung("index"), ("reads_high", "latency_over_share")),
    ),
    ("busy, latency unread", _at(), replace(BUSY_SLOW, live_p95_share=None), None),
    (
        "busy and rate limited -> index",
        _at(),
        replace(BUSY_SLOW, live_p95_share=0.1, rate_limited_share=0.05),
        ("promote_index", Rung("index"), ("reads_high", "rate_limited")),
    ),
    ("slow but quiet", _at(), replace(BUSY_SLOW, live_calls_per_day=10.0), None),
    (
        "bounded terms cut index to rolling(28)",
        _at(terms=Terms("bounded", 28)),
        BUSY_SLOW,
        (
            "promote_index",
            Rung("rolling", days=28),
            ("reads_high", "latency_over_share", "capped_by_terms"),
        ),
    ),
    ("terms forbid copies", _at(terms=Terms("forbidden")), BUSY_SLOW, None),
    (
        "capability ceiling live",
        _at(proven=("live_ops",), permissioned=True),
        replace(BUSY_SLOW, repeat_share=0.9),
        None,
    ),
    (
        "capability ceiling rolling -> its default window",
        _at(proven=("listing", "live_ops")),
        BUSY_SLOW,
        (
            "promote_index",
            Rung("rolling", days=28),
            ("reads_high", "latency_over_share", "capped_by_capability"),
        ),
    ),
    (
        "repeats -> cache for the permission lag",
        _at(),
        Signals(repeat_share=0.35),
        ("promote_cache", Rung("cache", ttl_s=3600), ("repeats",)),
    ),
    (
        "a cache longer than the wire's bound is cut to it",
        _at(permissions_s=200_000),
        Signals(repeat_share=0.35),
        ("promote_cache", Rung("cache", ttl_s=86_400), ("repeats",)),
    ),
    (
        "a permission lag under a minute takes no cache",
        _at(permissions_s=30),
        Signals(repeat_share=0.9),
        None,
    ),
    ("few repeats", _at(), Signals(repeat_share=0.1), None),
    (
        "an index cut to a cache is the repeat rule's to give",
        _at(proven=("live_ops",)),
        replace(BUSY_SLOW, repeat_share=0.5),
        ("promote_cache", Rung("cache", ttl_s=3600), ("repeats",)),
    ),
    ("a cache with no repeats", _at(proven=("live_ops",)), BUSY_SLOW, None),
    (
        "index seldom read at a cost -> live",
        _at(choice=None),
        IDLE_COSTLY,
        ("demote_live", Rung("live"), ("reads_low", "cost_high")),
    ),
    (
        "rolling seldom read at a cost -> live",
        _at(choice=Rung("rolling", days=14)),
        IDLE_COSTLY,
        ("demote_live", Rung("live"), ("reads_low", "cost_high")),
    ),
    ("window not covered", _at(choice=None), replace(IDLE_COSTLY, window_covered=False), None),
    ("cost unread", _at(choice=None), replace(IDLE_COSTLY, sync_cost_usd=None), None),
    ("reads unread", _at(choice=None), replace(IDLE_COSTLY, reads_per_week=None), None),
    ("cheap copies", _at(choice=None), replace(IDLE_COSTLY, sync_cost_usd=1.0), None),
    ("read copies", _at(choice=None), replace(IDLE_COSTLY, reads_per_week=3.0), None),
    (
        "live unproven: the target fails the admin's check",
        _at(proven=("listing", "list_changes", "removal_evidence"), choice=None),
        IDLE_COSTLY,
        None,
    ),
    ("a cache is not moved", _at(choice=Rung("cache", ttl_s=600)), BUSY_SLOW, None),
    (
        "a window source takes only a window",
        _at(choice=Rung("rolling", days=28), window=True),
        IDLE_COSTLY,
        None,
    ),
]


@pytest.mark.parametrize(("case", "at", "signals", "want"), CASES, ids=[c[0] for c in CASES])
def test_the_rules_give_the_move_their_signals_and_ceilings_allow(
    case: str,
    at: DataSetMode,
    signals: Signals,
    want: tuple[str, Rung, tuple[str, ...]] | None,
) -> None:
    move = mode_advice.advise(at, signals, T)
    if want is None:
        assert move is None, case
        return
    assert move is not None, case
    assert (move.rule, move.to, move.reasons) == want
    assert move.current == at.mode.computed and move.data_set == "documents"
    assert move.signals == signals.shown()


def test_every_target_the_rules_give_is_a_value_the_update_takes() -> None:
    for _, at, signals, want in CASES:
        if (move := mode_advice.advise(at, signals, T)) is not None:
            to = RungChoice.model_validate(mode_advice.rung_json(move.to)).rung()
            assert to == move.to == want[1] if want else False


def test_a_stored_move_holds_only_while_its_rung_and_target_stand() -> None:
    at = _at()
    move = mode_advice.advise(at, BUSY_SLOW, T)
    assert move is not None and mode_advice.holds(move, at)
    # The admin chose index meanwhile: the data set is no longer read at `live`.
    assert not mode_advice.holds(move, _at(choice=None))
    # The terms now bound copies: index is above the ceiling.
    assert not mode_advice.holds(move, _at(terms=Terms("bounded", 28)))


def test_a_generation_reads_back_as_written_and_an_unreadable_move_is_left_out() -> None:
    move = Move(
        "documents",
        Rung("live"),
        Rung("rolling", days=28),
        "promote_index",
        ("reads_high", "capped_by_terms"),
        {"live_calls_per_day": 60.0},
    )
    since = AT - timedelta(days=40)
    advice = mode_advice.Advice(30, (move,), read_at=AT, receipts_since=since)
    assert mode_advice.parse_advice(mode_advice.advice_json(advice)) == advice
    raw = (
        '{"window_days": 30, "moves": [{"data_set": "x"}, '
        + mode_advice.advice_json(advice).split("[", 1)[1]
    )
    assert mode_advice.parse_advice(raw) == advice
    assert mode_advice.parse_advice("not json") is None
    assert mode_advice.parse_advice('{"moves": []}') is None
    # Without its moves, a generation keeps when its figures were read and its receipts stamp.
    marker = mode_advice.Advice(30, read_at=AT, receipts_since=since)
    assert mode_advice.without(advice, ["documents"]) == marker
    assert mode_advice.parse_advice(mode_advice.advice_json(mode_advice.Advice(30))) == (
        mode_advice.Advice(30)
    )
