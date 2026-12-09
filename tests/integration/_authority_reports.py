"""The six reports of a namespace, as the Postgres authority's failover tests read them.

`REPORTS` names each report with the arguments it is called with, `CLOCK_FIELDS` the
fields of its answer that hold a clock reading, `OWN_CALLS` the one that counts the
test's own calls, and `answered` reads a report until it answers 200, waiting out the
two refusals an authority that is behind or away answers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from tests.integration._resources import past_rate_limit

REPORTS: dict[str, dict[str, Any]] = {
    "namespace.audit": {"sample_limit": 5},
    "namespace.validate": {},
    "namespace.worklist": {},
    "namespace.inventory": {},
    "namespace.tune": {},
    "curator.status": {},
}
# Per report, the top-level fields that hold the time of the call. Two answers over
# unchanged rows are equal without them; any other field that differs is a defect.
CLOCK_FIELDS: dict[str, tuple[str, ...]] = {
    "namespace.audit": ("computed_at",),
    "namespace.validate": ("checked_at",),
    "namespace.worklist": ("computed_at",),
    "namespace.inventory": ("computed_at",),
    "namespace.tune": ("computed_at",),
    "curator.status": (),
}
# The one field that counts the calls the event ledger holds for the namespace, among
# them the `curator.status` calls a test of the six reports makes itself.
OWN_CALLS: dict[str, tuple[str, str]] = {"namespace.audit": ("summary", "ledger_calls")}
# The refusals of an authority that is behind or does not answer: sent again.
RETRYABLE = frozenset({"POSTGRES_UNAVAILABLE", "PROJECTION_BEHIND"})
# How long a report may keep refusing before the test fails.
ANSWER_WITHIN_S = 30.0

Call = Callable[[str, dict[str, Any]], Awaitable[httpx.Response]]


def timeless(op: str, answer: dict[str, Any]) -> dict[str, Any]:
    """`answer` without the clock fields of `op` and its count of the ledger's calls,
    each of which it must hold."""
    missing = [f for f in CLOCK_FIELDS[op] if f not in answer]
    assert not missing, (op, missing)
    out = {k: v for k, v in answer.items() if k not in CLOCK_FIELDS[op]}
    if op in OWN_CALLS:
        section, counter = OWN_CALLS[op]
        assert counter in out[section], (op, section, counter)
        out[section] = {k: v for k, v in out[section].items() if k != counter}
    return out


def differing(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """The top-level fields two answers differ in, each with both values."""
    return {k: (a.get(k), b.get(k)) for k in sorted(a.keys() | b.keys()) if a.get(k) != b.get(k)}


def refusal(r: httpx.Response) -> str:
    """The code of a 503 that is sent again; fails on any other status or code."""
    detail = r.json().get("detail") if r.status_code == 503 else None
    code = detail.get("code") if isinstance(detail, dict) else None
    assert code in RETRYABLE, (r.status_code, r.text[:500])
    return str(code)


async def answered(call: Call, op: str, namespace: str) -> dict[str, Any]:
    """The 200 answer of the report `op` for `namespace`: a retryable 503 is sent again
    for up to `ANSWER_WITHIN_S`, and any other status fails naming the op."""
    body = {"namespace": namespace, **REPORTS[op]}
    loop = asyncio.get_running_loop()
    end = loop.time() + ANSWER_WITHIN_S
    while True:
        r = await past_rate_limit(lambda: call(op, body))
        if r.status_code == 200:
            return dict(r.json())
        assert r.status_code == 503, (op, r.status_code, r.text[:500])
        code = refusal(r)
        assert loop.time() < end, f"{op} still answers {code} after {ANSWER_WITHIN_S:.0f} s"
        await asyncio.sleep(0.2)
