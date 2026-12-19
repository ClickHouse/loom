"""The upstream budget a source's calls draw from: its credential and its kind, and the
scopes its entry points open (docs/architecture/upstream-budgets.md).

A sync turn, a scheduled check or a push renewal opens `sync_scope`: it draws in the
`sync` class, at `LOOM_UPSTREAM_BUDGET_SYNC_WEIGHT` whatever its principal names, and
waits out a refusal of at most `SYNC_MAX_WAIT_S`. An op opens `live_scope`: it draws in
the `live` class as the caller and waits out each refusal of at most
`upstream_draw.LIVE_WAIT_S`; the op's deadline, where it has one, bounds the total wait,
and its probe bounds its own draws by its time bound (`source_probes`). A live search
leg draws on the same budget (`key_parts`) in the scope the live broker opens.
`knowledge.source.add` draws before the source exists, on `adding_scope`. Each source
draws from its own budgets, and the sources of one account connection from the
connection's: two sources holding copies of one credential have a budget each. No
source declares a rate: each method class runs at its client's documented rate, else
the unknown-limit rate, until a response reports the upstream's own.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager

from server.auth.single_user import acting_subject
from server.clients import upstream_draw
from server.knowledge.domain.sources import KnowledgeSource

SYNC_MAX_WAIT_S = 10.0  # not a setting: a sync turn waits out a refusal this long at most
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
    by default). It waits out each refusal for `upstream_draw.LIVE_WAIT_S` at most;
    `deadline` (time.monotonic()), when one is given, bounds the total wait."""
    credential, upstream = key_parts(src)
    with _live(src.org, credential, upstream, deadline=deadline, principal=principal) as s:
        yield s


@contextmanager
def adding_scope(
    org: str, namespace: str, name: str, kind: str, *, source_id: str, dry_run: bool
) -> Iterator[upstream_draw.DrawScope]:
    """The live scope of `knowledge.source.add`'s probes, which run before the source
    exists. An add draws on the budget of `source_id`, the id it gives the source, which
    its turns draw on, so what the probes spend holds its first turns back and a pause
    they learn stays with it. A dry run stores no source: it draws on the budgets of the
    namespace and name it checks, so the checks before an add, however many, leave one
    set of budgets behind rather than a set each."""
    if dry_run:
        named = json.dumps([namespace, name], separators=(",", ":")).encode()
        # A fixed width whatever the names' length, under a prefix no source's id takes.
        credential = f"checking:{hashlib.sha256(named).hexdigest()}"
    else:
        credential = upstream_draw.credential_ref(connection_id="", source_id=source_id)
    with _live(org, credential, kind, deadline=None, principal=None) as s:
        yield s


@contextmanager
def _live(
    org: str, credential: str, upstream: str, *, deadline: float | None, principal: str | None
) -> Iterator[upstream_draw.DrawScope]:
    with upstream_draw.scope(
        org,
        "live",
        credential_id=credential,
        upstream=upstream,
        principal=principal or acting_subject() or ANONYMOUS,
        deadline=deadline,
        max_wait_s=upstream_draw.LIVE_WAIT_S,
    ) as s:
        yield s
