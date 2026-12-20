"""The two scopes in which diagnostics are not public, for unit tests.

    @pytest.mark.parametrize("kind", NOT_PUBLIC)
    def test_x(kind: str) -> None:
        with not_public(kind):
            ...

`public_diagnostics()` is false under private work (`private_work`) and while the HTTP
owner of a request a mirror leg marked is bound, outside private work. `not_public` runs
its block in either: for the second, the mark is set under one request bag and the block
runs under a later bag of the same owner, as a request's next leg would.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from server.core import request_work
from server.core.diagnostics import private_work

NOT_PUBLIC = ("private_work", "mirror_marked_owner")


@contextmanager
def not_public(kind: str) -> Iterator[None]:
    """Run the block under private work (`private_work`) or under a mirror-marked HTTP
    owner outside it (`mirror_marked_owner`)."""
    if kind == "private_work":
        with private_work():
            yield
        return
    if kind != "mirror_marked_owner":
        raise ValueError(f"not a scope of non-public diagnostics: {kind!r}")
    with request_work.http_owner({"type": "http"}):
        with request_work.bind(request_work.RequestWork()):
            assert request_work.mark_mirrored()
        with request_work.bind(request_work.RequestWork()):
            yield
