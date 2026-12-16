"""A server address as a text shows it.

A message, a repr, a printed line and a printed command that name a server show its
address through `server_shown`: without any `user:password@`, query or fragment, where
a credential can ride. `sendable` is the check a transport makes of its base address.

The module imports no other module of the package, so the transport, the sign-in and
the command line read the one rule.
"""

from __future__ import annotations

import re

import httpx

# What a text holds in place of a server address that cannot be shown. No client takes
# it as an address, so a printed command that holds it sends no request until the reader
# writes the server's address, without `user:password@`, in its place.
SERVER_PLACEHOLDER = "<server-url>"

# Where a credential can ride in a server address: before an `@`, in a query, in a
# fragment.
_CREDENTIAL_MARKS = "@?#"


def sendable(url: str) -> bool:
    """Whether `url` parses as an http(s) URL with a host."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.host)


def server_shown(server: str) -> str:
    """A server address as a text names it, and as a printed command repeats it after
    `--server`: without `user:password@`, query or fragment. Its path is repeated as
    given: a deployment under a prefix needs it. An address that holds none of `@`, `?`
    and `#` is repeated as given.

    `SERVER_PLACEHOLDER` for an address that still holds `@` once its
    `user:password@` is cut, where what stands before the `@` cannot be told from a
    path, and for a value that is no `http` or `https` address with a host and holds
    `@`, `?` or `#`."""
    if not any(mark in server for mark in _CREDENTIAL_MARKS):
        return server
    if not sendable(server):
        return SERVER_PLACEHOLDER
    shown = str(httpx.URL(server).copy_with(userinfo=b"")) if "@" in server else server
    if "@" in shown:
        return SERVER_PLACEHOLDER
    return re.split("[?#]", shown, maxsplit=1)[0]
