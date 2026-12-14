"""Resolution inputs shared by every task in one dependency repair page."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from server.core.ttl_cache import TtlCache


@dataclass
class Inputs:
    text_paths: set[str] = field(default_factory=set)
    git_paths: set[str] = field(default_factory=set)
    membership: bool = False
    token: str = field(default_factory=lambda: uuid4().hex)
    live_paths: dict[tuple[str, str], set[str]] = field(default_factory=dict)


_INPUTS: ContextVar[Inputs | None] = ContextVar("rechunk_inputs", default=None)


@contextmanager
def capture() -> Iterator[Inputs]:
    inputs = Inputs()
    token = _INPUTS.set(inputs)
    try:
        yield inputs
    finally:
        _INPUTS.reset(token)
        inputs.live_paths.clear()


def capture_token() -> str:
    inputs = _INPUTS.get()
    return inputs.token if inputs is not None else ""


def record_text(path: str) -> None:
    if (inputs := _INPUTS.get()) is not None:
        inputs.text_paths.add(path)


def record_git_paths(paths: Iterable[str]) -> None:
    if (inputs := _INPUTS.get()) is not None:
        inputs.git_paths.update(paths)


def record_membership() -> None:
    if (inputs := _INPUTS.get()) is not None:
        inputs.membership = True


def live_paths_cache(
    fallback: TtlCache[tuple[str, str], set[str]],
) -> dict[tuple[str, str], set[str]] | TtlCache[tuple[str, str], set[str]]:
    inputs = _INPUTS.get()
    return inputs.live_paths if inputs is not None else fallback


class MembershipRepo:
    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._repo, name)
        if name not in {
            "live_path_set",
            "live_paths_present",
            "live_paths_under",
            "live_paths_named",
        } or not callable(method):
            return method

        async def read(*args: Any, **kwargs: Any) -> Any:
            record_membership()
            return await method(*args, **kwargs)

        return read
