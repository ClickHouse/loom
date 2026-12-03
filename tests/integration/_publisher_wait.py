"""How long an op that waits out the publishers of what it removes (`pg.wait_out`) can
wait before it answers, for a test client's timeout."""

from __future__ import annotations

from server.core import pg
from server.settings import settings


def publisher_wait_s() -> float:
    """A whole lease and the insert bound after it, read from this process's settings,
    which CI gives the server too: 110 s with the defaults."""
    lease_s = max(settings.pg_request_lease_seconds, settings.pg_delivery_lease_seconds)
    return lease_s + pg.insert_bound_s()
