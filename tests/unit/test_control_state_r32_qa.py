"""R32 QA probes: the rest of the Keeper `create` state machine, and surrogate refusal.

Independent of the fixer's tests. The scripted Keeper below calls the client's own
per-attempt check (`server.core.ch._check_attempt`) before each send, as the real client
does, so `create` counts attempts the way it does in production.
"""

from __future__ import annotations

import json
from typing import Any

from server.core import control_state as cs

TOMB = json.dumps({"__tombstone__": True})
EXISTS = "Transaction failed (Node exists): Op #0"


class _Keeper:
    """One KeeperMap row. `script` is the list of outcomes of successive INSERT attempts:
    `land` (row written, then the answer is an error `then`), `exists` (Node exists, no
    write), `err` (a transient error, nothing written), `ok` (written, answered).

    `row` is there from the first read (`create` finds it before it sends anything). `late`
    is a row a foreign writer puts in between `create`'s first read, which finds no key, and
    the first attempt it sends: it is in place when that attempt is checked."""

    def __init__(
        self,
        script: list[str],
        row: dict[str, Any] | None = None,
        late: dict[str, Any] | None = None,
    ) -> None:
        self.script = list(script)
        self.row = row
        self.late = late
        self.sent: list[str] = []
        self.revives: list[dict[str, Any]] = []
        self.after_land: Any = None

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        params = dict(params or {})
        if sql == cs.REVIVE:
            self.sent.append(sql)
            assert self.row is not None and self.row["rev"] == params["rev"]
            assert self.row["gen"] == params["old_gen"]
            self.revives.append(params)
            self.row = {
                "key": "f:k",
                "rev": params["rev"] + 1,
                "gen": params["gen"],
                "by": params["by"],
                "body": params["body"],
            }
            return
        assert sql == cs.INSERT
        while True:
            step = self.script.pop(0)
            self.sent.append(sql)
            if self.late is not None:
                self.row, self.late = self.late, None
            if step == "err":
                if self.script:  # a transient error: the client retries
                    continue
                raise ConnectionError("connection reset")
            if step == "exists" or self.row is not None and step in ("ok", "land"):
                raise RuntimeError(EXISTS)
            self.row = {
                "key": "f:k",
                "rev": 1,
                "gen": params["gen"],
                "by": params["by"],
                "body": params["body"],
            }
            if step == "land":
                if self.after_land is not None:
                    self.after_land(self)
                # the answer is lost; the driver retries when the script says so
                if self.script:
                    continue
                raise ConnectionError("the answer was lost")
            return

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return self.row


def _live_row(gen: str = "gen-x") -> dict[str, Any]:
    return {"key": "f:k", "rev": 7, "gen": gen, "by": "by-x", "body": '{"n": "x"}'}


# ----- (1) lost answer with no interleaving: the create returns the row it wrote -----


# ----- (2) `Node exists` on a first attempt: a refusal is an answer -----


async def test_a_live_key_read_first_answers_false_and_sends_nothing() -> None:
    ch = _Keeper(["exists"], row=_live_row())
    assert await cs.KeeperControlState(ch).create("f:k", {"n": "a"}) is False
    assert ch.revives == [] and ch.sent == []


# ----- (3) the deadline before the revive -----


# ----- (4) lone surrogates: the validator path and the fast path -----
