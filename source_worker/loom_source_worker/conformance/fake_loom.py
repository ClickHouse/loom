"""A Loom held in memory, which the conformance harness runs the sync engine against: it
serves one listed source, holds what the engine puts and records what each commit
carried, so a criterion can tell when the stored cursor moved and what was handled
before it."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from ..loom_client import DOCUMENT_TURNS, ClaimLost, LoomError, OpsUnavailable

# What the source's claim says the server supports: a put of any document is stored.
FEATURES: Final = ("access_lists", "put_dates")
# The observations a server retires a copy on.
_RETIRING: Final = frozenset({"gone", "absent"})


@dataclass(frozen=True, slots=True)
class Commit:
    """One commit: the cursor it stored, the documents put since the commit before,
    whether it ends its turn, and whether the turn's absence check ran to its end."""

    checkpoint: str
    put: tuple[str, ...]
    done: bool
    absence_checked: bool


@dataclass
class MemoryLoom:
    """`LoomOps` of one listed source, held in memory. Each claim answers one turn,
    `full` or changed-since, from the cursor the last commit stored; `stored` answers
    the held copies, `put` holds the copy, and a commit stores its cursor and retires
    the copies its `gone` and `absent` observations name. Each put of `fail_put` fails,
    as over a channel that is down, until it is cleared. It offers no identity turn, so
    a claim answers a document turn whatever kinds it asks for and no identity put is
    accepted. Its claims list no `put_batch`, which it answers as a build without the
    op does, and no `originals`, so it is sent no file."""

    turn_ends_in_s: int
    full: bool = True
    fail_put: str | None = None
    org: str = "qualification"
    checkpoint: str = ""
    held: dict[str, str] = field(default_factory=dict)  # document id -> revision
    commits: list[Commit] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)
    _put: list[str] = field(default_factory=list, init=False, repr=False)

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Sequence[str] = DOCUMENT_TURNS
    ) -> dict[str, Any]:
        source = {
            "namespace": "qualification",
            "name": "watermark",
            "source_id": "memory",
            "reader": readers[0] if readers else "",
            "profile_digest": digests[0] if digests else "",
            "ref": "",
            "generation": 1,
            "selection": "listed",
            "changed_since": True,
            "items": [],
            "full": self.full,
            "checkpoint": self.checkpoint,
        }
        return {
            "status": "claimed",
            "claim": "memory",
            "turn_ends_in_s": self.turn_ends_in_s,
            "server_features": list(FEATURES),
            "source": source,
        }

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        named = arguments.get("document_ids")
        ids = self.held if named is None else [one for one in named if one in self.held]
        items = [
            {
                "document_id": one,
                "revision": self.held[one],
                "searchable": True,
                "access_checked_at": "",
            }
            for one in ids
        ]
        return {"items": items, "next": ""}

    async def put(
        self, arguments: dict[str, Any], *, timeout_s: float | None = None
    ) -> dict[str, Any]:
        document_id = arguments["document_id"]
        if document_id == self.fail_put:
            raise LoomError("UNAVAILABLE")
        self.held[document_id] = arguments["revision"]
        self._put.append(document_id)
        return {"status": "stored"}

    async def put_identities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raise ClaimLost("CLAIM_LOST")

    async def put_batch(self, arguments: dict[str, Any], *, key: str) -> dict[str, Any]:
        raise OpsUnavailable("UNKNOWN_OP")

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        retired = [
            one["document_id"]
            for one in arguments.get("observations", ())
            if one["kind"] in _RETIRING and self.held.pop(one["document_id"], None) is not None
        ]
        self.retired += retired
        self.commits.append(
            Commit(
                checkpoint=arguments["checkpoint"],
                put=tuple(self._put),
                done=arguments.get("done", False),
                absence_checked=arguments.get("absence_checked", False),
            )
        )
        self._put.clear()
        self.checkpoint = arguments["checkpoint"]
        return {"status": "ok", "retired": len(retired)}

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def upload(
        self,
        *,
        namespace: str,
        source: str,
        claim: str,
        filename: str,
        content_type: str,
        sha256: str,
        size: int,
        chunks: AsyncIterator[bytes],
    ) -> dict[str, Any]:
        raise OpsUnavailable("NO_UPLOAD")
