"""What every count of served reads over `loom.read_receipts` shares.

A receipt is written for every caller of a receipted op, a person looking at an item in
the dashboard included. A count of what an item was served to leaves those looks out
through these fragments, so every such count agrees on who read and which reads count.
"""

from __future__ import annotations

from typing import Any

from server.observability.consumer import INSPECTOR_CONSUMERS

# Who read, as one value: the user the read ran as, else the token's subject, compared
# in lower case.
READER = "lowerUTF8(if(user_id = '-', actor, user_id))"

# A read a served count takes: one made under no inspecting consumer. A row with no
# consumer counts: the request named none, or the row was stored without the column.
SERVED = "consumer NOT IN {inspectors:Array(String)}"


def served_params() -> dict[str, Any]:
    """The parameters `SERVED` binds: the inspecting consumers, from their one list."""
    return {"inspectors": list(INSPECTOR_CONSUMERS)}
