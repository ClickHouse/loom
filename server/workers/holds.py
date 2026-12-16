"""Work a background job set aside until its hold ends.

A job whose call for one identity is held (`customer.GROUP_HOLDS`: the inference
gateway refused it or asked it to wait, or what names the identity could not be
read) leaves that work and goes on with other work. It keeps the work's key here
until the hold ends, so its next selections skip the work instead of picking it
again, ahead of other identities' work, only to be held again. The conflict resolver
also sets aside a row whose flagged peer is behind its delivery, for
`LOOM_PG_DELIVERY_LEASE_SECONDS`.

The embedding recovery workers tell a provider that is down from texts it cannot answer
by counting the calls it leaves unanswered (`Outage`).
"""

from __future__ import annotations

import time
import weakref
from collections.abc import Hashable, Iterable
from typing import Any

from server.core.errors import ModelCallRefused, ProviderUnavailableError

# How long work is left when what names its identity could not be read, its org was
# switched off since the job picked it, or the embedding provider did not answer after
# its retries: the next pass may well find it readable, or the provider back.
# not a setting: none of these says when it ends, and asking again costs one read or call
UNREAD_HOLD_S = 30.0
# Calls of one text in a row the provider left unanswered, with no answer between, that
# say it is down, as the conflict resolver stops after SAME_REFUSAL_STOP outage rows. A
# batch does not count toward it: one text in it can draw a 5xx or a timeout every time,
# and the texts sent alone then tell that text apart.
OUTAGE_STOP = 3  # not a setting: trades a few calls of an outage pass, nothing a deployment sizes
_MAX = 10_000  # not a setting: bounds memory; work dropped from it is only tried again

# Every registry, for the test suite to empty between tests.
_every: weakref.WeakSet[Any] = weakref.WeakSet()


def hold_seconds(e: BaseException) -> float:
    """How long work held by `e` is left: a gateway's refusal or wait says (its
    cooldown or Retry-After, 0 for none); any other hold, UNREAD_HOLD_S."""
    return e.hold_s if isinstance(e, ModelCallRefused) else UNREAD_HOLD_S


class Held[K: Hashable]:
    """Keys of held work, each until its hold ends (time.monotonic)."""

    def __init__(self) -> None:
        self._until: dict[K, float] = {}
        _every.add(self)

    def hold(self, keys: Iterable[K], seconds: float) -> None:
        """Leave `keys` for `seconds`; 0 or less leaves nothing."""
        if seconds <= 0:
            return
        until = time.monotonic() + seconds
        for key in keys:
            if key not in self._until and len(self._until) >= _MAX:
                self._prune()
                if len(self._until) >= _MAX:
                    self._until.clear()
            self._until[key] = max(until, self._until.get(key, 0.0))

    def current(self) -> frozenset[K]:
        """The keys still held."""
        self._prune()
        return frozenset(self._until)

    def left(self, key: K) -> float:
        """Seconds left of `key`'s hold; 0 when it is not held."""
        return max(0.0, self._until.get(key, 0.0) - time.monotonic())

    def _prune(self) -> None:
        now = time.monotonic()
        for key in [k for k, until in self._until.items() if until <= now]:
            del self._until[key]


class Outage:
    """The calls of one text a pass sent that the provider did not answer after the
    client's own retries (`ProviderUnavailableError`), in a row. At `OUTAGE_STOP` the
    provider is down, not the texts; before that each such text waits on its own, with
    no attempt spent. Any call the provider answers starts the count over."""

    def __init__(self) -> None:
        self.run = 0
        # The run when the calls that count toward the stop began (`restart`).
        self.since = 0
        # The failure the last unanswered call ended on, for the pass's failed leg.
        self.error: ProviderUnavailableError | None = None

    @property
    def down(self) -> bool:
        return self.run - self.since >= OUTAGE_STOP

    @property
    def down_again(self) -> bool:
        """Down once more after a `restart`, with no answer since: the calls that followed
        it went unanswered too, wherever the count of each of them started."""
        return self.down and self.since > 0

    def answered(self) -> None:
        self.run = self.since = 0

    def restart(self) -> None:
        """Counts toward the stop from here, keeping the run: the calls that follow, of
        another org, say for themselves whether they go unanswered too."""
        self.since = self.run

    def unanswered(self, e: ProviderUnavailableError) -> bool:
        """Counts a call of one text that `e` ended; True once the provider is down."""
        self.run += 1
        self.error = e
        return self.down


def _reset_for_tests() -> None:
    for held in list(_every):
        held._until.clear()
