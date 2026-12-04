"""The key of a run row's `metadata` that only the server writes (`loom.agent_runs`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.tasks.domain.session_runs import is_session_run_id

# The MCP session run the run's reads are labelled with.
SESSION_RUN = "session_run"


def session_run_of(metadata: Mapping[str, Any]) -> str:
    """The session run a run row names: `metadata.session_run` when it has the form of
    a session run id, else ''.

    The form is not proof that this server wrote the value. A build that does not
    reserve the key stores what a client sends there, lets `run.complete` overwrite it,
    and drops the server's on a begin sent again. A read that serves another run's
    receipts by this value therefore gives the caller only what the caller may read
    itself: the value chooses which receipts, never whose."""
    value = metadata.get(SESSION_RUN)
    return value if isinstance(value, str) and is_session_run_id(value) else ""
