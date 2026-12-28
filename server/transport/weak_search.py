"""What a weak code search says: where most of its places are, and what to try next.

A search answered at high risk still lists places, and an agent reads them one by one. When
most of them are in a few directories, naming those is the shorter way on.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Final

from server.code.domain.clients import listed

# The note names the fewest directories, at most `MAX_DIRS`, that hold `SHARE` of the places.
SHARE: Final = 0.6
MAX_DIRS: Final = 3  # not a setting: the length of a hint, which bounds no work
MIN_PLACES: Final = 3
# not a setting: the most path segments a named directory keeps; it bounds no work
MAX_DEPTH: Final = 3


def weak_search_note(
    payload: dict[str, Any], *, path_prefix: str = "", names_symbol: bool = False
) -> str:
    """The note on a `code.search` answer, "" unless its risk is high, it does not abstain
    and few directories hold most of its places. One the call's `path_prefix` is already in
    is not counted. `names_symbol`: whether the connection lists `loom_code_symbol`."""
    places = payload.get("results") or []
    if payload.get("retrieval_risk") != "high" or payload.get("abstain"):
        return ""
    if len(places) < MIN_PLACES:
        return ""
    dirs = _most_common_dirs([str(place.get("path") or "") for place in places], path_prefix)
    if not dirs:
        return ""
    symbol = " look a name up with `loom_code_symbol`," if names_symbol else ""
    return (
        "Weak match; it may be the wrong area. Most places are under "
        f"{listed([f'`{d}`' for d in dirs])}. Search again with `path_prefix` set to "
        f"{'it' if len(dirs) == 1 else 'one of them'},{symbol} or grep."
    )


def _most_common_dirs(paths: list[str], path_prefix: str) -> list[str]:
    """The most frequent directories of `paths` that narrow a search of `path_prefix`, ties
    by name, up to the one with which they hold `SHARE` of the paths; none where `MAX_DIRS`
    of them do not."""
    searched = f"{path_prefix.strip('/')}/"
    # The root is "", which every prefix starts with.
    counts = Counter(d for d in map(_directory, paths) if not searched.startswith(d))
    need, held, dirs = math.ceil(SHARE * len(paths)), 0, list[str]()
    for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:MAX_DIRS]:
        dirs.append(name)
        held += count
        if held >= need:
            return dirs
    return []


def _directory(path: str) -> str:
    segments = path.split("/")[:-1][:MAX_DEPTH]
    return "/".join(segments) + "/" if segments else ""
