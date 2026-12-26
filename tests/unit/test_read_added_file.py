"""`loom.erasure.read_added_file`: the identifier search's file, the `knowledge.grep` and
`memory.list` answers `loom call` printed, concatenated, read as `added_rows` pages: the
documents of each namespace, then memory ids in pages with no namespace, a key seen twice
kept once, every other field ignored. The dashboard's parser reads the same fixture,
tests/fixtures/added_rows_search.json, to the same pages and words.

A defect these fail on: a pretty-printed answer refused, a duplicate sent twice, a page
past 500 keys, a memory id sent with a namespace the answer never named, words other
than the dashboard's for a file that is no search's, a file saved with a byte order mark
refused, a character JSON does not count as whitespace skipped between answers, `NaN` or
`Infinity` read, which the dashboard's JSON refuses, or a key that is no string read as
another or skipped, where the dashboard would read it as its text."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from loom import erasure

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "added_rows_search.json").read_text())


def test_the_search_file_reads_as_the_fixtures_pages(tmp_path: Path) -> None:
    path = tmp_path / "rows.json"
    path.write_text(FIXTURE["file"], encoding="utf-8")
    assert erasure.read_added_file(path) == FIXTURE["pages"]


def test_a_leading_byte_order_mark_is_dropped_as_the_dashboard_drops_it(tmp_path: Path) -> None:
    path = tmp_path / "rows.json"
    path.write_text(FIXTURE["bom_file"]["file"], encoding="utf-8")
    assert erasure.read_added_file(path) == FIXTURE["bom_file"]["pages"]


@pytest.mark.parametrize("case", FIXTURE["errors"], ids=lambda c: c["words"][:24])
def test_a_file_that_is_no_search_answer_gives_the_dashboards_words(
    case: dict[str, str],
) -> None:
    with pytest.raises(ValueError) as e:
        erasure.parse_added_text(case["file"])
    assert str(e.value) == case["words"]


def test_a_page_holds_at_most_500_keys_of_a_kind() -> None:
    lines = [{"namespace": "eng", "source_uri": f"drive://d/{i}"} for i in range(501)]
    entries = [{"memory_id": f"{i:08d}-0000-4000-8000-000000000000"} for i in range(501)]
    text = json.dumps({"lines": lines}) + json.dumps({"entries": entries})
    pages = erasure.parse_added_text(text)
    assert [len(p.get("documents") or p.get("memories")) for p in pages] == [500, 1, 500, 1]
    assert [p.get("namespace") for p in pages] == ["eng", "eng", None, None]
