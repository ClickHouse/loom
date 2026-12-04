"""The ids of MCP sessions' implicit runs, which the transport makes and
`run.begin` never hands out (`server/transport/mcp_runs.py`), and the key a run row
names its session's run under."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

_SESSION_RUN_ID = re.compile(r"mcp-[0-9a-f]{40}")
# The key of a run row's `metadata` (`loom.agent_runs`) that only the server writes: the
# run of the MCP session the run was opened in, which labels that session's reads.
SESSION_RUN = "session_run"


def session_run_id(org: str, subject: str, session_id: str) -> str:
    """The implicit run of a token's MCP session: the same for every call and web
    process of the session, and one no other token can make by sending the same
    session id."""
    seed = json.dumps([org, subject, session_id])
    return "mcp-" + hashlib.sha256(seed.encode()).hexdigest()[:40]


def is_session_run_id(run_id: str) -> bool:
    return _SESSION_RUN_ID.fullmatch(run_id) is not None


def session_run_of(metadata: Mapping[str, Any]) -> str:
    """The session run a run row names: `metadata.session_run` when it has the form of
    a session run id, else ''.

    The form is not proof that this server wrote the value. A build that does not
    reserve the key stores what a client sends there, lets `run.complete` overwrite it,
    and drops the server's on a begin sent again. An op that serves a run's receipts by
    this value must therefore scope them to what its caller may read itself: the value
    chooses which receipts, never whose. No op serves receipts by it."""
    value = metadata.get(SESSION_RUN)
    return value if isinstance(value, str) and is_session_run_id(value) else ""


def ledger_subject(subject: str) -> str:
    """A token subject as `agent_events.subject` records it ("" with no auth)."""
    return "" if subject == "-" else subject
