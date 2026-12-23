"""The op calls the ClickHouse recovery and restore drill cases make on a server they start:
`post` sends one, and `ok` reads an answer that must be a 200."""

from __future__ import annotations

from typing import Any

import httpx

_OP_S = 120.0


def post(url: str, bearer: str, op: str, body: dict[str, Any]) -> httpx.Response:
    """`POST /v1/<op>` with `body`, as the holder of `bearer`."""
    with httpx.Client(base_url=url, timeout=_OP_S) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"})


def ok(r: httpx.Response) -> dict[str, Any]:
    """The answer's body; fails unless its status is 200."""
    assert r.status_code == 200, r.text[:300]
    return dict(r.json())
