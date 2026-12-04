"""The keys of a run row's `metadata` that the server gives a meaning
(`loom.agent_runs`). Every other key is the client's, stored as sent."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.tasks.domain.session_runs import is_session_run_id

# The MCP session run the run's reads are labelled with. Only the server writes it.
SESSION_RUN = "session_run"
# The repeatable case the run is an attempt at. The client writes it.
CASE_ID = "case_id"
# not a setting: stored rows are read by this rule, so a change re-reads every stored case
CASE_ID_MAX_CHARS = 128


def session_run_of(metadata: Mapping[str, Any]) -> str:
    """The session run a run row names: `metadata.session_run` when it has the form of
    a session run id, else ''. A build that does not reserve the key stores what a client
    sends there, so a value of any other form names no session."""
    value = metadata.get(SESSION_RUN)
    return value if isinstance(value, str) and is_session_run_id(value) else ""


def case_id_of(metadata: Mapping[str, Any]) -> str:
    """A run's case: `metadata.case_id` when it is a string of 1 to 128 characters, else
    '' (no case). A reader applies this rule to the stored row, so a row written without
    `checked_case_id` reads the same."""
    value = metadata.get(CASE_ID)
    return value if isinstance(value, str) and 1 <= len(value) <= CASE_ID_MAX_CHARS else ""


def checked_case_id(metadata: dict[str, Any]) -> dict[str, Any]:
    """`metadata` as given. Raises for a `case_id` that `case_id_of` reads as no case, so
    the caller learns at the write and not from a comparison that leaves the run out."""
    if CASE_ID in metadata and not case_id_of(metadata):
        raise ValueError(
            f"metadata.{CASE_ID} must be a string of 1 to {CASE_ID_MAX_CHARS} characters"
        )
    return metadata
