"""The ledger run of the current request.

Two things are both called `run_id` on the wire and they are not the same:

- The identity field `run_id` on a memory op is a SCOPE. On a write it is the
  row's provenance (a cross-scope restatement is a `duplicate` row instead of
  a `merge`); on a read it is a FILTER — a search that carries `run_id` reads
  only that run's rows.
- The ledger wants to know which run a read *served*, without narrowing it.

This module carries the second meaning as a request-scoped ContextVar: the transport sets it
(MCP from the session's implicit run, HTTP from the `X-Loom-Run-Id` header the SDK's ambient
run sends) and the observability paths that read the input's `run_id` fall back to it —
`agent_events.run_id`, the exposure ledger and the search trace log. Nothing on the
retrieval path reads it, so a threaded read is exactly the unthreaded read plus a label.

An explicit `run_id` on the request still wins everywhere: a caller inside a
run scope keeps the scope semantics and the `next` nudge; the implicit run
never produces that nudge (the op it names is not on the default surface). The
exception is an op whose `run_id` names the run it reads (`RUN_ID_NAMES_RUN_READ`): its
receipts, and the claim step of an SDK connection, take the run bound to the request,
while its op ledger row names the run read.

An MCP call binds a second value: the id its session's reads are labelled with
(`set_session_run`), whether or not the call itself takes that label. An assistant call
binds none: its session has no run. `run.begin` never takes the label and opens a run
under its own id, so it records this value on the run's row, which ties the session's
reads to the run.

A third value is the run the `X-Loom-Run-Id` header claims (`set_claimed_run`), which an op
that takes its run from the header resolves (`server.tasks.app.run_resolve`). Over MCP it is
bound per POST and never from the assistant toolset, whose header is an answer id. A fourth
says that the call in flight named no run and was given that one (`set_claim_stamped`).
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Final

from server.core.naming import named

# 128 chars: the bound RunBeginInput applies too.
RUN_ID_MAX_CHARS = 128

ledger_run_var: ContextVar[str] = ContextVar("loom_ledger_run", default="")
session_run_var: ContextVar[str] = ContextVar("loom_session_run", default="")
claimed_run_var: ContextVar[str] = ContextVar("loom_claimed_run", default="")
claim_stamped_var: ContextVar[bool] = ContextVar("loom_claim_stamped", default=False)


def clean_run_id(value: object) -> str:
    """A run id as the ledger stores it: stripped, bounded, sentinel → ''."""
    raw = named(str(value or "").strip())
    return raw[:RUN_ID_MAX_CHARS] if raw else ""


def current_ledger_run() -> str:
    """The run the transport bound this request to ('' outside one)."""
    return ledger_run_var.get()


def set_ledger_run(run_id: object) -> Token[str]:
    """Bind the request's ledger run; reset with `reset_ledger_run(token)`."""
    return ledger_run_var.set(clean_run_id(run_id))


def reset_ledger_run(token: Token[str]) -> None:
    ledger_run_var.reset(token)


# Ops whose `run_id` names the run they read, never the run the call is made in: a read of
# run X from the dashboard or another session, or a pull request block rendered from X's
# decisions, is not X's own read. The receipt reader
# (`server.memory.app.read_receipts.receipt_reader`) and the MCP claim step
# (`mcp_call._held_claim`) treat that `run_id` as naming no run of the caller's.
RUN_ID_NAMES_RUN_READ: Final = frozenset({"run.get", "decision.pr_block"})


def ledger_run_for(explicit: object) -> str:
    """The run a ledger row should name: the request's own `run_id` when it
    carried one, else the transport-bound run, else ''."""
    return clean_run_id(explicit) or current_ledger_run()


def current_session_run() -> str:
    """The id the calling MCP session's reads are labelled with ('' over HTTP, in an
    assistant call, and in a session that has no run)."""
    return session_run_var.get()


def set_session_run(run_id: object) -> Token[str]:
    """Bind the id the call's MCP session labels its reads with."""
    return session_run_var.set(clean_run_id(run_id))


def claimed_run() -> str:
    """The run the request's `X-Loom-Run-Id` header claims ('' for none, and in an
    assistant call, whose header is an answer id). The run resolver and the MCP claim step
    (`mcp_call._held_claim`) accept it only for an active run the caller may act on.
    `mcp_call._stamp_claimed_run` stamps it unchecked on a report that names no run, and
    the op's handler answers not found for a run that is absent or out of the caller's
    reach."""
    return claimed_run_var.get()


def set_claimed_run(value: object) -> Token[str]:
    """Bind the run the request's header claims. A transport binds it per request (per
    POST over MCP, whose batch entries share the header), so a call's reset leaves it."""
    return claimed_run_var.set(clean_run_id(value))


def claim_stamped() -> bool:
    """Whether the MCP call in flight named no run and was given the claimed one: it
    reports on a run that whoever set its connection's header ends."""
    return claim_stamped_var.get()


def set_claim_stamped(stamped: bool) -> None:
    """Say whether the call was given the claimed run; each MCP call begins with False
    (`_common.begin_call`)."""
    claim_stamped_var.set(stamped)


__all__ = [
    "RUN_ID_MAX_CHARS",
    "RUN_ID_NAMES_RUN_READ",
    "claim_stamped",
    "claim_stamped_var",
    "claimed_run",
    "claimed_run_var",
    "clean_run_id",
    "current_ledger_run",
    "current_session_run",
    "ledger_run_for",
    "ledger_run_var",
    "reset_ledger_run",
    "session_run_var",
    "set_claim_stamped",
    "set_claimed_run",
    "set_ledger_run",
    "set_session_run",
]
