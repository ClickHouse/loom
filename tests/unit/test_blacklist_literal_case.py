"""A literal never-save pattern (`substring`) matches a value in any case, and a regex as
written, on every path that checks one: the write path's matcher (`memory.set`,
`memory.update`, `memory.bulk_set`, proposals, copies, extraction and the derived-text
stores all call `blacklist_guard.find_match`), an import's source refusals
(`match_value`), and the sweep, in its SQL and in the matcher it judges the authority's
heads with.

These tests fail when "User prefers" refuses "User prefers tabs" but stores "user prefers
tabs", when a regex is folded, or when the sweep finds other rows than a write refuses."""

from __future__ import annotations

import json

import pytest

from server.memory.app import blacklist_guard as guard
from server.memory.app import blacklist_sweep as sweep


def _pattern(pattern: str, pattern_type: str = "substring") -> guard.BlacklistPattern:
    return guard.BlacklistPattern(
        pattern_id="p1",
        org="o",
        namespace="team",
        pattern=pattern,
        pattern_type=pattern_type,
        scope="namespace",
        reason="",
        compiled=guard.compile_regex(pattern) if pattern_type == "regex" else None,
    )


# Values as a write stores them: their JSON text.
_CASES = ["User prefers tabs", "user prefers tabs", "USER PREFERS TABS", "Our user Prefers it"]


@pytest.mark.parametrize("value", _CASES)
def test_a_literal_pattern_refuses_the_value_in_any_case(value: str) -> None:
    assert guard.match_value([_pattern("User prefers")], json.dumps(value)) is not None


def test_a_literal_pattern_still_needs_its_text() -> None:
    assert guard.match_value([_pattern("User prefers")], json.dumps("user preferences")) is None


def test_a_regex_is_matched_as_written() -> None:
    regex = _pattern("User prefers", "regex")
    assert guard.match_value([regex], json.dumps("User prefers tabs")) is not None
    assert guard.match_value([regex], json.dumps("user prefers tabs")) is None
    folded = _pattern("(?i)User prefers", "regex")
    assert guard.match_value([folded], json.dumps("user prefers tabs")) is not None


@pytest.mark.asyncio
async def test_the_write_path_refuses_the_value_in_any_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`find_match`, the check every write path makes, over the cached patterns."""

    async def _loaded(*_: object) -> None:
        return None

    monkeypatch.setattr(guard, "_ensure_loaded", _loaded)
    monkeypatch.setattr(guard, "_cache", guard._by_org([_pattern("User prefers")]))
    for value in _CASES:
        hit = await guard.find_match(org="o", namespace="team", value=json.dumps(value))
        assert hit is not None and hit.pattern_id == "p1", value


@pytest.mark.asyncio
async def test_a_write_into_a_derived_shadow_meets_its_targets_patterns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a labelled write, stored under the target's derived shadow, is checked
    against the shadow's own name, which no pattern names: the value is stored."""
    from fastapi import HTTPException

    from server.core import naming

    async def _loaded(*_: object) -> None:
        return None

    async def _noted(_pattern_id: str, **_: str) -> None:
        return None

    monkeypatch.setattr(guard, "_ensure_loaded", _loaded)
    monkeypatch.setattr(guard, "note_hit", _noted)
    monkeypatch.setattr(guard, "_cache", guard._by_org([_pattern("User prefers")]))
    with pytest.raises(HTTPException) as refused:
        await guard.enforce_on_insert(
            org="o", namespace=naming.shadow_of("team"), value=json.dumps(_CASES[0])
        )
    assert refused.value.detail["pattern_id"] == "p1"


def test_the_sweep_matches_a_literal_in_any_case_and_a_regex_as_written() -> None:
    where, _ = sweep.sweep_where("substring", "namespace", "team")
    assert "positionCaseInsensitiveUTF8(value, {pat:String}) > 0" in where
    assert "position(value," not in where
    where_re, _ = sweep.sweep_where("regex", "namespace", "team")
    assert "match(value, {pat:String})" in where_re
    literal = sweep._matcher("User prefers", "substring")
    assert all(literal(json.dumps(v)) for v in _CASES)
    assert not literal(json.dumps("user preferences"))
    regex = sweep._matcher("User prefers", "regex")
    assert regex(json.dumps("User prefers tabs")) and not regex(json.dumps("user prefers tabs"))


# Each a pattern and a value it matches when case folds by Python's `lower`, as the write
# path folds it, and not when it folds per code point, as ClickHouse's
# `positionCaseInsensitiveUTF8` does: a final sigma, a titlecase digraph. Only a row whose
# stored text holds the character itself shows the difference: `memory.set` and
# `memory.bulk_set` store the `\u` escape, which neither matcher folds.
_FOLDED_APART = [("οδος", "ΟΔΟΣ"), ("ǆ", "ǅ")]


@pytest.mark.parametrize(("pattern", "value"), _FOLDED_APART)
def test_the_sweep_matcher_folds_case_as_the_write_path_does(pattern: str, value: str) -> None:
    """Fails when the matcher the sweep judges each head with folds case otherwise than the
    write path's check, on a row whose stored text holds the character unescaped. Under the
    Postgres authority it is the match itself, so the sweep tombstones the rows a write of
    the value is refused for, these included, which ClickHouse's match leaves out."""
    text = json.dumps(f"see {value}", ensure_ascii=False)  # stored unescaped
    assert guard.match_value([_pattern(pattern)], text) is not None
    assert sweep._matcher(pattern, "substring")(text)
