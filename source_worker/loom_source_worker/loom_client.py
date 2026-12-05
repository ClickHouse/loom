"""The four turn ops of a Loom server, as the sync engine calls them.

`ToolCallerLoom` reaches them through the server's generic op tool, so a worker beside
an account host needs no other route to Loom than the host's tool channel. Only a fixed
code leaves a failed op: no server text, argument or answer.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from .sync_types import ReaderError, ToolResult

_OPS = "knowledge.source.worker."
# The longest wait the client sits out; an answer that asks for more ends the turn.
MAX_RATE_WAIT_S = 60
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


class LoomError(Exception):
    """An op the server did not answer. `code` is the server's error code, `UNREADABLE`
    for an answer that is not the op's, or `UNAVAILABLE` for a channel that failed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ClaimLost(LoomError):
    """The turn is no longer the caller's: nothing more may be sent for it."""


class OpsUnavailable(LoomError):
    """The server does not serve the op."""


class RateLimited(LoomError):
    """The server asked the caller to wait, and asked again after one wait."""


_RAISED: dict[str, type[LoomError]] = {"CLAIM_LOST": ClaimLost, "UNKNOWN_OP": OpsUnavailable}
# The answers that ask the caller to wait `retry_after_s`: the op's rate class is
# spent, or the model gateway paces the embedding call of a put.
_WAIT = frozenset({"RATE_LIMITED", "MODEL_CALL_DEFERRED"})


class LoomOps(Protocol):
    """The turn ops. `stored`, `put` and `commit` take the op's arguments without `org`,
    which is the client's, and every method answers the op's output, which may leave
    out an empty string or list. A failed op raises `LoomError`."""

    @property
    def org(self) -> str: ...

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]: ...

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]: ...


class ToolCallerLoom:
    """`LoomOps` over a tool channel. `call_tool` sends `{"op": ..., "arguments": ...}`
    to the server's generic op tool and answers its result, whose structured content is
    the op's answer or the error's detail. The server answers a failure it names, such
    as `MODEL_CALL_DEFERRED`, as a JSON-RPC error and not as a result: `call_tool`
    answers a JSON-RPC error whose `data` has a `code` as an error result with that
    `data` as its structured content. It raises `ReaderError` for any other failure of
    the channel. `sleep` waits out an answer that asks the caller to wait, once an op."""

    def __init__(
        self,
        call_tool: Callable[[dict[str, Any]], Awaitable[ToolResult]],
        *,
        org: str,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._call_tool = call_tool
        self._org = org
        self._sleep = sleep

    @property
    def org(self) -> str:
        return self._org

    async def _call(self, op: str, arguments: dict[str, Any]) -> dict[str, Any]:
        request = {"op": _OPS + op, "arguments": {"org": self._org, **arguments}}
        waited = False
        while True:
            try:
                result = await self._call_tool(request)
            except ReaderError:
                raise LoomError("UNAVAILABLE") from None
            answer = result.structured
            if not isinstance(answer, dict):
                raise LoomError("UNREADABLE")
            if not result.is_error:
                return answer
            code, wait = answer.get("code"), answer.get("retry_after_s")
            if not isinstance(code, str) or not _CODE.fullmatch(code):
                raise LoomError("UNREADABLE")
            if code in _WAIT:
                if waited or type(wait) is not int or not 0 < wait <= MAX_RATE_WAIT_S:
                    raise RateLimited(code)
                waited = True
                await self._sleep(wait)
                continue
            raise _RAISED.get(code, LoomError)(code)

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]:
        return await self._call("claim", {"readers": readers, "profile_digests": digests})

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("stored", arguments)

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("put", arguments)

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("commit", arguments)
