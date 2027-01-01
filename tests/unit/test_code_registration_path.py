"""A fluent method can register state through two symbol-keyed methods."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.app.search import connectivity as graph
from server.code.app.search import script_bindings
from server.code.app.search.registration_path import _steps, place_registration
from server.code.app.search.related_methods import place_related
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.domain.deadline import Budget
from server.code.domain.extract.lang_typescript import parse_typescript
from server.code.domain.git_blob import blob_sha
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo
from server.observability import degradations
from tests.unit.code_search_world import chunk_row

_PATH = "audio/track.ts"
_HEAD = "c" * 40
_QUERY = "I use .mute(['voice']). How does it affect playback?"
_SOURCE = b"""const remember = Symbol();
const store = Symbol();
class Track {
  #mixer = mixer();
  options = {};
  mute(names) {
    this[remember](this.mute.bind(this), 'quietTracks', names);
    return this;
  }
  [remember](fn, key, names) { this[store](key, names); }
  [store](key, names) { this.options[key] = names; }
  play() { const quietTracks = this.options.quietTracks; this.#mixer.apply(quietTracks); }
}
"""


@pytest.fixture
def rows() -> dict[str, dict[str, Any]]:
    lines = _SOURCE.decode().splitlines(keepends=True)
    return {
        s.name: {
            **chunk_row(s.name, _PATH, s.qualified_name, s.start_line),
            "symbol_ids": [s.id],
            "content": "".join(lines[s.start_line - 1 : s.end_line]),
            "end_line": s.end_line,
        }
        for s in parse_typescript(_PATH, _SOURCE).symbols
        if s.kind == "function"
    }


@pytest.mark.parametrize(
    "delegate, expected",
    [
        ("this[store](key, names);", ["mute", "remember", "store"]),
        ("this.options[key] = names;", ["mute", "remember"]),
        ("this[store](key, names); this[remember]();", ["mute", "remember"]),
    ],
)
def test_follow_only_one_unambiguous_delegate(rows, delegate: str, expected: list[str]) -> None:
    source = _SOURCE.replace(b"this[store](key, names);", delegate.encode())
    ids = _steps(unit_from_chunk(rows["mute"]), source, "remember")
    assert ids == [rows[name]["symbol_ids"][0] for name in expected]


@pytest.mark.parametrize(
    "before, after",
    [
        ("mute(names)", "mute(names, remember)"),
        ("const remember", "let remember"),
        ("this.mute.bind", "this.play.bind"),
        ("this[remember]", "other[remember]"),
        ("return this;", "this[remember](); return this;"),
        ("this[remember]", "// this[remember]"),
        ("mute(names)", "[mute](names)"),
        ("mute(names)", "constructor() { this.mute = other; }\n  mute(names)"),
        ("mute(names)", "mute = other;\n  mute(names)"),
        ("return this;", "Track.prototype.mute = other; return this;"),
        ("return this;", "(this.mute) = other; return this;"),
        ("return this;", "delete this.mute; return this;"),
        ("return this;", "this['mute'] = other; return this;"),
    ],
)
def test_the_same_method_must_bind_itself_at_one_call_site(rows, before: str, after: str) -> None:
    source = _SOURCE.replace(before.encode(), after.encode())
    if after.startswith("[mute]"):
        source = b"const mute = Symbol();\n" + source
    assert _steps(unit_from_chunk(rows["mute"]), source, "remember") == []


def test_calls_and_option_reads_do_not_replace_the_method(rows) -> None:
    source = (
        _SOURCE
        + b"""
interface Options { mute?: string }
function play(track: Track, opt: Options) {
  if (opt.mute) track.mute(typeof opt.mute === 'string' ? opt.mute : '')
}
"""
    )
    assert _steps(unit_from_chunk(rows["mute"]), source, "remember") == [
        rows[name]["symbol_ids"][0] for name in ("mute", "remember", "store")
    ]


@pytest.fixture
async def search(rows, monkeypatch: pytest.MonkeyPatch):
    repo = Mock(spec_set=CodeRepo)
    repo.state_with_clock.return_value = ({"ns": {"git_head": {"value": _HEAD, "version": 1}}}, 1)
    repo.file_rows_for_paths.return_value = {
        _PATH: dict(
            indexed_commit=_HEAD,
            blob_sha=blob_sha(_SOURCE),
            index_error="",
            loc=len(_SOURCE.splitlines()),
        )
    }
    defs = [rows[name] for name in ("mute", "remember", "store")]
    repo.symbol_spans_by_ids.return_value = [
        dict(r, symbol_id=r["symbol_ids"][0], qualified_name=r["scope"], extent_commit=_HEAD)
        for r in defs
    ]
    repo.definition_chunks.return_value = defs
    repo.function_chunk_starts.return_value = {
        (_PATH, r["symbol_ids"][0], r["start_line"]): r["start_line"] for r in defs
    }
    repo.symbol_stats.return_value = {rows["store"]["symbol_ids"][0]: {"fan_in_nontest": 7}}
    monkeypatch.setattr(
        script_bindings, "verified_sources", AsyncMock(return_value={_PATH: _SOURCE})
    )
    # A busy parser thread should not turn a placement test into a timeout.
    monkeypatch.setattr(graph, "_HELPER_SECONDS", 30)

    st = _SearchState(
        CodeSearchResult(), {}, "m", None, False, "issue", "hybrid", True, True, fusion_signals=True
    )
    root = unit_from_chunk(rows["mute"], score=1.0)
    root.via = "both"
    other = unit_from_chunk(chunk_row("clip", "audio/clip.ts", "audio.clip::clip", 1), score=0.8)
    player = unit_from_chunk(rows["play"], score=0.6)
    mixer = CodeUnit(
        unit_id="mixer",
        path="audio/mixer.ts",
        symbol="audio.mixer::mixer",
        kind="function",
        start_line=1,
        end_line=1,
        score=0.4,
        body="function mixer() { const m = {}; m.apply = function(quietTracks) {}; return m; }",
    )
    ranked = await place_related(st, [root, other, player, mixer], _QUERY, [])
    assert st.body_group == ("mute", "mixer", "play")
    return repo, st, ranked


@pytest.mark.parametrize("existing", [False, True])
async def test_keep_the_three_main_hits_and_slot_scores(search, rows, existing: bool) -> None:
    repo, st, ranked = search
    if existing:
        hit = unit_from_chunk(rows["remember"], score=0.2)
        hit.via, hit.lexical_rank = "both", 6
        ranked.append(hit)
    original = [u.model_copy() for u in ranked]
    order = await place_registration(repo, "o", "ns", st, ranked, _QUERY)
    assert ranked == original
    assert order[:3] == original[:3]
    assert [u.unit_id for u in order[3:]] == ["remember", "store", "clip"]
    assert [u.score for u in order] == [1.0, 0.8, 0.6, 0.4] + [0.2 if existing else 0.4] * 2
    assert st.body_group == ("mute", "mixer", "play")
    assert st.work["called_helpers"] == 2
    assert order[4].via == "connectivity" and order[4].fan_in == 7
    if existing:
        assert order[3].via == "both" and order[3].lexical_rank == 6
        repo.symbol_stats.assert_awaited_once_with("o", "ns", [rows["store"]["symbol_ids"][0]])
    else:
        assert order[3].via == "connectivity"


@pytest.mark.parametrize("skip", ["group", "prior_walk", "wrong_method"])
async def test_ineligible_entries_do_not_open_the_index(search, skip: str) -> None:
    repo, st, ranked = search
    if skip == "group":
        st.body_group = st.body_group[:2]
    elif skip == "prior_walk":
        st.work["called_helpers_ms"] = 0
    else:
        ranked[0].body = ranked[0].body.replace("this.mute.bind", "this.play.bind")
    assert await place_registration(repo, "o", "ns", st, ranked, _QUERY) is ranked
    repo.state_with_clock.assert_not_awaited()


async def test_a_named_slot_must_stay_ahead_of_the_helpers(search) -> None:
    repo, st, ranked = search
    query = _QUERY.replace("playback", "clip playback")
    assert await place_registration(repo, "o", "ns", st, ranked, query) is ranked
    repo.symbol_stats.assert_not_awaited()
    assert "called_helpers" not in st.work


@pytest.mark.parametrize("failure", ["seed", "helper", "path", "blob", "unavailable", "deadline"])
async def test_an_incomplete_read_keeps_the_ranking_out_of_the_cache(
    search, rows, failure: str
) -> None:
    repo, st, ranked = search
    if failure == "seed":
        ranked[0].body = ranked[0].body.replace("names", "tracks")
    elif failure == "helper":
        rows["store"]["content"] = rows["store"]["content"].replace("options", "settings")
    elif failure == "path":
        repo.symbol_spans_by_ids.return_value[-1]["path"] = "audio/other.ts"
    elif failure == "blob":
        files = repo.file_rows_for_paths.return_value
        repo.file_rows_for_paths.side_effect = [
            files,
            {_PATH: dict(files[_PATH], blob_sha="d" * 40)},
        ]
    elif failure == "unavailable":
        repo.file_rows_for_paths.side_effect = ConnectionError()
    elif failure == "deadline":
        st.result.budget = Mock(spec=Budget)
        st.result.budget.left_ms.return_value = 0
    with degradations.scoped():
        assert await place_registration(repo, "o", "ns", st, ranked, _QUERY) is ranked
        assert not degradations.keepable()
    assert "called_helpers" not in st.work
    repo.symbol_stats.assert_not_awaited()
    if failure == "deadline":
        repo.state_with_clock.assert_not_awaited()
        st.result.budget.drop.assert_called_once_with("called helpers")


async def test_read_refusals_reach_the_caller(search) -> None:
    repo, st, ranked = search
    repo.file_rows_for_paths.side_effect = PermissionError()
    with pytest.raises(PermissionError):
        await place_registration(repo, "o", "ns", st, ranked, _QUERY)
