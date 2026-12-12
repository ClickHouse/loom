"""Fakes for the out-of-date reads (`server.memory.app.event_ref_reads`).

`marked_head` builds a memory head with exactly the keys `heads_by_identity` returns
(`server.memory.store.code_links._HEADS`), which `marked_memories` publishes to its
callers: `test_event_ref_reads.py::test_marked_head_keys` holds the two to each other, so
a stubbed head cannot carry a key the real statement lacks. `repo_entry` is a configured
repository of org `o`, and `marked` an out-of-date memory as `marked_memories` gives it."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from server.code.domain.index.repos import RepoConfig
from server.memory.app.event_ref_reads import Marked
from server.memory.domain.event_refs import EventFlag

# The keys of a `heads_by_identity` row, in its SELECT order. The memory id is `mid`.
MARKED_HEAD_KEYS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "actor",
    "mid",
    "value",
    "tags",
    "files",
    "sha",
    "status",
    "tombstoned_at",
    "pinned",
    "lock_mode",
    "lock_until",
    "verified_by",
    "verified_sha256",
    "verified_at",
    "sensitivity",
    "updated_at",
    "memory_type",
    "valid_to",
    "invalid_at",
    "temporal_anchor",
)


def marked_head(
    text: str = "Auth refactor in progress, waiting on PR #12.", **fields: Any
) -> dict[str, Any]:
    """A served memory head holding `text`, with `fields` over it; a field the real
    statement does not return is refused."""
    if unknown := fields.keys() - set(MARKED_HEAD_KEYS):
        raise TypeError(f"heads_by_identity returns no {', '.join(sorted(unknown))}")
    head: dict[str, Any] = {
        "org": "o",
        "namespace": "personal",
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "project/status/auth",
        "actor": "human:ana",
        "mid": "00000000-0000-0000-0000-000000000001",
        "value": json.dumps(text),
        "tags": [],
        "files": [],
        "sha": hashlib.sha256(text.encode()).hexdigest(),
        "status": "active",
        "tombstoned_at": None,
        "pinned": False,
        "lock_mode": "",
        "lock_until": None,
        "verified_by": "",
        "verified_sha256": "",
        "verified_at": None,
        "sensitivity": "",
        "updated_at": datetime(2026, 12, 1, 9, 0),
        "memory_type": "semantic",
        "valid_to": None,
        "invalid_at": None,
        "temporal_anchor": None,
    }
    return head | fields


def repo_entry(remote: str, namespace: str, repo: str, **fields: Any) -> RepoConfig:
    """A repository of org `o` configured in the registry, indexed into `namespace`."""
    return RepoConfig(
        org="o",
        namespace=namespace,
        repo=repo,
        git_dir=f"/tmp/{namespace}.git",
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="token",
        source="registry",
        **fields,
    )


def marked(n: int) -> Marked:
    """Out-of-date memory `n`: PR #n merged after it was written."""
    head = marked_head(
        f"Auth refactor waiting on PR #{n}.",
        memory_key=f"project/status/{n}",
        mid=f"00000000-0000-0000-0000-{n:012d}",
    )
    flag = EventFlag(
        ref=f"#{n}",
        kind="pr",
        state="merged",
        at=datetime(2026, 12, 5, 9, 0, tzinfo=UTC),
        title="Auth refactor",
        cue="waiting",
    )
    return Marked({}, head, flag)
