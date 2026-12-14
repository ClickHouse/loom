"""A `repair_done` row's detail: the paths a repair covered, with the clock it finished at."""

from __future__ import annotations

import json

from server.code.domain.index.state import REPAIR_COVER_MAX, repair_cover, repair_cover_detail


def test_a_detail_names_each_path_with_the_clock_of_the_newest_repair_that_named_it() -> None:
    first = repair_cover_detail("", ["src/a.py", "src/b.py"], 10)
    both = repair_cover_detail(first, ["src/b.py", "src/c.py"], 20)
    assert repair_cover(both) == {"src/a.py": 10, "src/b.py": 20, "src/c.py": 20}


def test_a_detail_without_paths_or_unparsable_covers_nothing() -> None:
    for detail in ("", "not json", "{}", json.dumps({"runs": "x"}), json.dumps({"runs": [[1]]})):
        assert repair_cover(detail) == {}
    assert repair_cover(repair_cover_detail("not json", ["src/a.py"], 5)) == {"src/a.py": 5}


def test_a_detail_is_bounded_and_drops_the_oldest_paths_first() -> None:
    older = [f"a/{i:04d}.py" for i in range(REPAIR_COVER_MAX - 1)]
    detail = repair_cover_detail("", older, 1)
    detail = repair_cover_detail(detail, ["b/1.py", "b/2.py", "b/3.py"], 2)
    cover = repair_cover(detail)
    assert len(cover) == REPAIR_COVER_MAX
    assert "a/0000.py" not in cover and "a/0001.py" not in cover
    assert {"b/1.py", "b/2.py", "b/3.py"} <= set(cover)
    huge = repair_cover_detail("", [f"c/{i:05d}.py" for i in range(REPAIR_COVER_MAX + 50)], 3)
    assert len(repair_cover(huge)) == REPAIR_COVER_MAX
