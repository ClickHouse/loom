"""Erasures another domain starts.

A domain that retires namespaces (a removed repository index, throwaway bench
namespaces, a removed person's own namespaces) calls these instead of building an
`erasure.request` input itself. The namespace-list ones run the same `namespace_list`
saga the op runs, with its checkpoints, fail-closed backend steps and residue census;
they differ only in whether the caller waits for the saga to finish. `erase_user` runs
the op's `user_id` erasure to its end.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from server.erasure.api.erasure import ErasureRequestInput, ErasureRequestOutput


def _namespace_list_request(
    org: str,
    namespaces: Sequence[str],
    *,
    requester: str,
    external: bool,
) -> ErasureRequestInput:
    return ErasureRequestInput(
        org=org,
        scope_type="namespace_list",
        scope_value=json.dumps({"namespaces": list(namespaces), "external": external}),
        requester=requester,
        external=external,
    )


async def erase_namespaces(
    org: str,
    namespaces: Sequence[str],
    *,
    requester: str,
    external: bool,
) -> ErasureRequestOutput:
    """Run a namespace-list erasure to its end and return the terminal request
    (status, erasure_id, residue), exactly as `erasure.request` does."""
    from server.erasure.app import handlers

    return await handlers.handle_erasure_request(
        _namespace_list_request(org, namespaces, requester=requester, external=external)
    )


async def erase_namespaces_detached(
    org: str,
    namespaces: Sequence[str],
    *,
    requester: str,
    external: bool,
) -> str:
    """Start a namespace-list erasure in the background and return its
    erasure_id; erasure_recovery resumes it if the process dies."""
    from server.erasure.app import hold_waits, saga

    request = _namespace_list_request(org, namespaces, requester=requester, external=external)
    await hold_waits.require_holds_rollout(org, request.scope_type, request.scope_value)
    return await saga.run_erasure_detached(request)


async def erase_user(org: str, user_id: str, *, requester: str) -> ErasureRequestOutput:
    """Run a `user_id` erasure to its end and return the terminal request, exactly as
    `erasure.request` does."""
    from server.erasure.app import handlers

    return await handlers.handle_erasure_request(
        ErasureRequestInput(org=org, scope_type="user_id", scope_value=user_id, requester=requester)
    )
