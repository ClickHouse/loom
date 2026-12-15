"""The registry an earlier build kept in loom.code_stores, loaded into the keys.

A build before this one wrote the control state as rows of loom.code_stores (a version per
row) and the step of a move, an unpin and a join as state rows of loom.code_index_state.
`load_earlier_registry` gives each repository of those rows a key, once: a repository that
already has one is left as it is, so the load repeats safely (every process runs it at boot
until a later migration drops the table) and never overwrites what a key has become. A
deployment that never ran the earlier build has no rows and the load reads nothing.

The steps in flight come with it: a move or an unpin whose switch was written is loaded as
`switched` against the key's first revision, which the fleet reports on its first read, and a
join mark as `joining`. A registry change made on a process that still runs the earlier build
after its repository was loaded is not seen (`PR-B-KNOWN-LIMITS`): a rollout is not the time
to add a branch.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from server.code.app.index.store_control.keeper import state
from server.code.domain.index import stores
from server.code.domain.index.remote import repo_key

logger = logging.getLogger("loom.code_index.store_legacy")

MOVE_KEY, UNPIN_KEY, JOIN_KEY = "store_move", "store_unpin", "store_join"


def _step(raw: str, kind: str) -> dict[str, Any] | None:
    """The toggle a state row of an earlier build records, None for no step."""
    try:
        d = json.loads(raw) if raw and raw.startswith("{") else {}
    except ValueError:
        return None
    if not isinstance(d, dict) or not d.get("phase"):
        return None
    phase = state.SWITCHED if d["phase"] == state.SWITCHED else state.COPY
    return {
        "kind": kind,
        "phase": phase,
        "store": str(d.get("store") or ""),
        "rev": 1 if phase == state.SWITCHED else None,
    }


def _body(
    org: str,
    head: dict[str, Any],
    members: list[dict[str, Any]],
    steps: dict[str, dict[tuple[str, str], str]],
) -> state.Body:
    store = str(head["namespace"])
    entry = {
        c: head.get(c)
        for c in (
            "store",
            "repository",
            "repo_key",
            "git_remote",
            "trunk_namespace",
            "id_seed",
            "profile_digest",
            "rho_admit",
            "rho_evict",
            "external",
            "pinned",
            "active",
        )
    }
    updated = head.get("updated_at")
    repository = {
        **entry,
        "namespace": store,
        "retiring": False,
        "updated_at": updated.isoformat() if updated else state.now(),
    }
    out: dict[str, dict[str, Any]] = {}
    for m in members:
        ns = str(m["namespace"])
        at = m.get("updated_at")
        toggle = _step(steps[MOVE_KEY].get((org, ns), ""), state.MOVE) or _step(
            steps[UNPIN_KEY].get((org, ns), ""), state.UNPIN
        )
        out[ns] = {
            "repository": store,
            "store": str(m.get("store") or ""),
            "pinned": int(bool(m.get("pinned"))),
            "external": bool(m.get("external")),
            "active": bool(m.get("active")),
            "updated_at": at.isoformat() if at else state.now(),
            "toggle": toggle,
            "joining": bool(steps[JOIN_KEY].get((org, ns))),
        }
    return state.new_body(org, repository, out)


async def load_earlier_registry(repo: Any) -> int:
    """Give every repository of loom.code_stores that has no key one; the number of keys
    made. A table that cannot be read (a deployment without it) loads nothing."""
    try:
        rows = await repo.earlier_registry_rows()
    except Exception as e:  # noqa: BLE001 — a table a later migration dropped, or none yet
        logger.info("code stores: no earlier registry to load: %s", type(e).__name__)
        return 0
    if not rows:
        return 0
    steps = await repo.state_values_for_keys([MOVE_KEY, UNPIN_KEY, JOIN_KEY])
    made = 0
    for head in (r for r in rows if r.get("row_kind") == stores.REPOSITORY_ROW):
        org, store = str(head["org"]), str(head["namespace"])
        identity = str(head.get("repo_key") or "") or repo_key(
            "", str(head.get("git_remote") or "")
        )
        if not identity:
            logger.warning("code stores: %s/%s names no repository; not loaded", org, store)
            continue
        members = [
            r
            for r in rows
            if r.get("row_kind") == stores.MEMBER_ROW
            and str(r["org"]) == org
            and str(r.get("repository") or "") == store
        ]
        if await repo.create_store_key(
            state.key_for(org, identity), _body(org, head, members, steps)
        ):
            made += 1
    if made:
        logger.info("code stores: %d repository(ies) loaded from the earlier registry", made)
    return made
