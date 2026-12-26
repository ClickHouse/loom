"""What a benchmark needs to read the marks on notes that name something a replaced decision was
about (`names_replaced`): the server's list of the replacements, and its words for one."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from typing import Any, Final

# In every sentence of the server's about such a note, before the note's own text.
MARK: Final = re.compile(r"`[.;] a decision about ", re.IGNORECASE)
LIST_WAIT_S: Final = 90.0  # a server that failed to list the replacements tries again after 60


def wait_listed(post: Callable[[str, dict[str, Any]], Any], scope: Mapping[str, str]) -> bool:
    """Wait until the server has listed the decisions replaced in the namespace; False from one
    that makes no marks. Ask once every row is written: a list can be a minute old, and the first
    read starts it."""
    asked = {**scope, "kinds": ["names_replaced"], "count_only": True}
    deadline = time.monotonic() + LIST_WAIT_S
    while not (answer := post("namespace.worklist", asked))["unknown_kinds"]:
        # A list that could not be read is no kind of the answer.
        if [kind["capped"] for kind in answer["kinds"]] == [False]:
            return True
        if time.monotonic() > deadline:
            raise TimeoutError(f"the replaced decisions are not listed after {LIST_WAIT_S:.0f} s")
        time.sleep(1)
    return False
