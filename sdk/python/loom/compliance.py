"""An org's evidence pack: `agent.compliance.plan(...)` answers the plan (the window as
the pack covers it, each file's size estimate, the role's fixed sentence), and
`agent.compliance.export(path, ...)` writes the pack the plan names to a file.

  plan = await agent.compliance.plan(since=datetime(2026, 1, 1, tzinfo=UTC),
                                     until=datetime(2026, 2, 1, tzinfo=UTC))
  await agent.compliance.export("evidence.zip", since=..., until=...)

`loom compliance verify <pack>` (or `loom.compliance_verify.verify_pack`) checks a pack
offline. Org admin of the org, or platform admin for any org.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, BinaryIO, Final

from loom.errors import LoomError

if TYPE_CHECKING:
    from loom.agent import Agent

PLAN_OP: Final = "/v1/compliance.export"
# Each read of the stream waits this long: a section's first rows can take that long.
STREAM_READ_TIMEOUT_S: Final = 300.0
# A pack ends in a zip's end-of-central-directory record: 22 bytes, no archive comment.
_END_RECORD: Final = 22
_END_SIGNATURE: Final = b"PK\x05\x06"


class PackIncomplete(LoomError):
    """The pack's stream ended before its last byte: the partial file was deleted."""

    code = "pack_incomplete"


def _private_file(path: str) -> BinaryIO:
    """`path` opened for writing, readable by its owner alone from its creation."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")


def _iso(at: datetime) -> str:
    return at.isoformat()


def _ends_whole(tail: bytes) -> bool:
    """Whether a pack's last bytes are its end-of-central-directory record, which only a
    stream that reached its end carries."""
    return (
        len(tail) == _END_RECORD
        and tail.startswith(_END_SIGNATURE)
        and tail[-2:] == b"\x00\x00"  # no archive comment follows
    )


class ComplianceClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    def _body(
        self,
        org: str | None,
        since: datetime,
        until: datetime,
        sections: Sequence[str] | None,
        read_rows: bool,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "org": org or self._agent.org,
            "since": _iso(since),
            "until": _iso(until),
        }
        if sections is not None:
            body["sections"] = list(sections)
        if read_rows:
            body["read_rows"] = True
        return body

    async def plan(
        self,
        *,
        org: str | None = None,
        since: datetime,
        until: datetime,
        sections: Sequence[str] | None = None,
        read_rows: bool = False,
    ) -> dict[str, Any]:
        """The plan of the org's pack (default: this agent's org) for [since, until):
        the window as covered (until clamped to now), each file's size estimate, the
        role's fixed sentence and the stream route with its body. Writes nothing."""
        return await self._agent.transport.post(
            PLAN_OP, self._body(org, since, until, sections, read_rows)
        )

    async def export(
        self,
        path: str | os.PathLike[str],
        *,
        org: str | None = None,
        since: datetime,
        until: datetime,
        sections: Sequence[str] | None = None,
        read_rows: bool = False,
    ) -> dict[str, Any]:
        """`plan()`, then the pack it names streamed into `<path>.partial`, renamed to
        `path` once the stream ended cleanly. A stream cut short raises PackIncomplete and
        deletes the partial file. Answers the plan with `path` and the `bytes` written."""
        plan = await self.plan(
            org=org, since=since, until=until, sections=sections, read_rows=read_rows
        )
        target = os.fspath(path)
        partial = target + ".partial"
        written = await self.write(plan, partial)
        os.replace(partial, target)
        return {**plan, "path": target, "bytes": written}

    async def write(self, plan: dict[str, Any], partial: str) -> int:
        """The pack `plan` names, streamed into `partial`; the bytes written. The file is
        deleted when the stream fails or ends before the pack's last byte; a local write
        that fails raises as itself."""
        stream = plan["stream"]
        written, tail = 0, b""
        try:
            with await asyncio.to_thread(_private_file, partial) as out:
                async with self._agent.transport.stream(
                    stream["path"], json=stream["body"], read_timeout_s=STREAM_READ_TIMEOUT_S
                ) as resp:
                    chunks = resp.aiter_bytes()
                    while True:
                        try:
                            chunk = await anext(chunks)
                        except StopAsyncIteration:
                            break
                        except LoomError:
                            raise
                        except Exception as e:
                            raise _incomplete(stream["path"], written) from e
                        out.write(chunk)
                        written += len(chunk)
                        tail = (tail + chunk[-_END_RECORD:])[-_END_RECORD:]
            if not _ends_whole(tail):
                # A body that ended cleanly but short, as a proxy may end a cut stream.
                raise _incomplete(stream["path"], written)
        except BaseException:
            try:
                os.remove(partial)
            except OSError:
                pass
            raise
        return written


def _incomplete(path: str, written: int) -> PackIncomplete:
    return PackIncomplete(
        f"{path}: the stream ended before the pack was whole ({written} bytes);"
        " the partial file was deleted"
    )
