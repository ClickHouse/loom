"""A run's change summary and requirements as `loom.agent_runs` stores them: JSON text.

`summary` holds `{"done": str, "dropped": [str]}`, or '' when the run has none;
`requirements` holds `[{"id": str, "text": str}]`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# A summary's bounds: what the run did, and up to five things it set out to do and dropped.
DONE_CHARS = 800
DROPPED_CHARS = 200
DROPPED_ITEMS = 5


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def requirements_json(requirements: Iterable[Mapping[str, Any]]) -> str:
    """The stored form of `requirements`, each a `{id, text}` mapping."""
    return _dumps([{"id": r["id"], "text": r.get("text", "")} for r in requirements])


def summary_json(summary: Mapping[str, Any]) -> str:
    """The stored form of a `{done, dropped}` summary; '' for one that says nothing."""
    done, dropped = str(summary.get("done") or ""), list(summary.get("dropped") or [])
    return _dumps({"done": done, "dropped": dropped}) if done or dropped else ""


def brief_summary(done: Sequence[str], dropped: Sequence[str]) -> dict[str, Any]:
    """The summary a session brief gives a run: its done items joined with "; " and its
    dropped items, each cut to the summary's bounds."""
    return {
        "done": "; ".join(d for d in done if d)[:DONE_CHARS],
        "dropped": [d[:DROPPED_CHARS] for d in dropped if d][:DROPPED_ITEMS],
    }
