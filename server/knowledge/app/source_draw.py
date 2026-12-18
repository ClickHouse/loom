"""The upstream budget a source's calls draw from: its credential and its kind, and the
scopes its entry points open (docs/architecture/upstream-budgets.md).

A sync turn, a scheduled check or a push renewal opens `sync_scope`: it draws in the
`sync` class, at `LOOM_UPSTREAM_BUDGET_SYNC_WEIGHT` whatever its principal names, and
waits out a refusal of at most `SYNC_MAX_WAIT_S`. An op's probe and a live read open
`live_scope`: it draws in the `live` class as the caller, until the read's deadline or
for at most `LIVE_WAIT_S`. Sources that hold one credential share its budgets. No source
declares a rate: each method class runs at its client's documented rate, else the
unknown-limit rate, until a response reports the upstream's own.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

from server.auth.single_user import acting_subject
from server.clients import upstream_draw
from server.knowledge.domain.sources import KnowledgeSource

SYNC_MAX_WAIT_S = 10.0  # not a setting: a sync turn waits out a refusal this long at most
LIVE_WAIT_S = 5.0  # not a setting: an op's probe waits this long for the budget at most
# Who a live call draws as when no token names its caller: a deployment that runs without
# authentication serves one caller.
ANONYMOUS = "anonymous"


def key_parts(src: KnowledgeSource) -> tuple[str, str]:
    """(credential id, upstream) of the budgets `src`'s calls draw from."""
    credential = upstream_draw.credential_ref(
        connection_id=src.connection_id, source_id=src.source_id
    )
    return credential, src.kind


@contextmanager
def sync_scope(
    src: KnowledgeSource, *, deadline: float, principal: str = "sync"
) -> Iterator[upstream_draw.DrawScope]:
    """The scope of a background turn on `src` that waits for the budget until
    `deadline` (time.monotonic())."""
    credential, upstream = key_parts(src)
    with upstream_draw.scope(
        src.org,
        "sync",
        credential_id=credential,
        upstream=upstream,
        principal=principal,
        deadline=deadline,
        max_wait_s=SYNC_MAX_WAIT_S,
    ) as s:
        yield s


@contextmanager
def live_scope(
    src: KnowledgeSource, *, deadline: float | None = None, principal: str | None = None
) -> Iterator[upstream_draw.DrawScope]:
    """The scope of a caller's read of `src`, drawn as `principal` (the caller's subject
    by default), waiting for the budget until `deadline`, else `LIVE_WAIT_S` from now."""
    credential, upstream = key_parts(src)
    with upstream_draw.scope(
        src.org,
        "live",
        credential_id=credential,
        upstream=upstream,
        principal=principal or acting_subject() or ANONYMOUS,
        deadline=time.monotonic() + LIVE_WAIT_S if deadline is None else deadline,
    ) as s:
        yield s
