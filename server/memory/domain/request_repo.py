"""The repository and the coding-agent client a request comes from.

The coding-agent plugins send ``X-Loom-Repo: repo:<10 hex>``, the tag of the checkout's
repository (`server.code.domain.index.remote.repo_tag`), and ``X-Loom-Client``,
``claude-code`` or ``codex``. The transport publishes both on per-request ContextVars, as
it does the code scope (`server.code.domain.scope`); the serving paths read them to leave
out the memories that repository's instruction files already carry for that client
(`server.memory.app.instruction_hide`). A missing or malformed header reads as "", and
then nothing is left out. A search whose hits are not served to the agent runs under
`without_request_repo`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

_REPO = re.compile(r"^repo:([0-9a-f]{10})$")
_CLIENTS = frozenset({"claude-code", "codex"})

# Two ContextVars, so a reader of the repository alone never sees the client.
_REQUEST_REPO: ContextVar[str] = ContextVar("loom_request_repo", default="")
_REQUEST_CLIENT: ContextVar[str] = ContextVar("loom_request_client", default="")


def parse_request_repo(value: object) -> str:
    """``repo:<10 hex>`` → the 10 hex digits; "" for anything else."""
    match = _REPO.match(str(value or "").strip())
    return match.group(1) if match else ""


def set_request_repo(value: object) -> Token[str]:
    """Publish the request's repository (parsed; "" when absent or malformed)."""
    return _REQUEST_REPO.set(parse_request_repo(value))


def current_request_repo() -> str:
    """The 10 hex digits of the request's repository; "" when it named none."""
    return _REQUEST_REPO.get()


@contextmanager
def without_request_repo() -> Iterator[None]:
    """Run the block as a request that names no repository, so nothing is left out: for a
    search that picks the rows a write acts on, or the evidence Loom's own model reads,
    which never saw the instruction file."""
    token = _REQUEST_REPO.set("")
    try:
        yield
    finally:
        _REQUEST_REPO.reset(token)


def parse_request_client(value: object) -> str:
    """``claude-code`` or ``codex`` (any letter case); "" for anything else."""
    client = str(value or "").strip().lower()
    return client if client in _CLIENTS else ""


def set_request_client(value: object) -> Token[str]:
    """Publish the request's client (parsed; "" when absent or unknown)."""
    return _REQUEST_CLIENT.set(parse_request_client(value))


def current_request_client() -> str:
    """``claude-code``, ``codex``, or "" when the request named neither."""
    return _REQUEST_CLIENT.get()
