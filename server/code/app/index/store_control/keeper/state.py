"""A store's control state as one key holds it (no I/O).

`body` of a store's key (`code_store/` in loom.control_state) is the whole of one
repository's control state:

    {"org": ..., "repository": {<the registry entry>}, "members": {<namespace>: {<member>}}}

The repository's entry and each member carry the columns the contract's rows have
(`rows.REGISTRY_COLUMNS`), with `updated_at` as an ISO string, and what a change in flight
leaves for the next call to find:

- the repository: `retiring`, set when its last member is forgotten and cleared when its
  content is gone and it is made inactive;
- a member: `toggle`, `{"kind": "move" | "unpin", "phase": "copy" | "switched", "store": ...,
  "rev": ...}` (`rev` is the key's revision of the switch, which the fleet reports before
  the step that drops what only the old mapping reads), and `joining`, set while the sweep
  turns a member into a store reader.

`flatten` reads a key as the contract's rows, `version` being the key's revision: the rows of
a key are one read, so a mapping and the toggle state beside it never disagree.
"""

from __future__ import annotations

import copy
import hashlib
from datetime import datetime
from typing import Any

from server.code.domain.index import stores
from server.code.store.index.store_control import STORE_KEY_PREFIX, StoreKey
from server.core.datetimes import naive_utc_now

Body = dict[str, Any]

MOVE, UNPIN = "move", "unpin"
COPY, SWITCHED = "copy", "switched"


def key_for(org: str, repo_key: str) -> str:
    """The key of a repository's store: its identity, so two creations meet on one key."""
    return f"{STORE_KEY_PREFIX}{org}:{hashlib.sha256(repo_key.encode()).hexdigest()[:32]}"


def now() -> str:
    return naive_utc_now().isoformat()


def new_body(org: str, repository: dict[str, Any], members: dict[str, dict[str, Any]]) -> Body:
    return {"org": org, "repository": repository, "members": members}


def edited(body: Body) -> Body:
    """A copy of `body` to change: the one a decision hands back."""
    return copy.deepcopy(body)


def same_entry(
    a: dict[str, Any] | None, b: dict[str, Any] | None, *, ignore: tuple[str, ...] = ()
) -> bool:
    """Whether two entries hold the same decided values: `updated_at` is the clock of the
    write that made the entry, not part of what the write decided; `ignore` names fields a
    re-decision may ask again (a policy callback's answer)."""
    if a is None or b is None:
        return False
    skip = {"updated_at", *ignore}
    return {k: v for k, v in a.items() if k not in skip} == {
        k: v for k, v in b.items() if k not in skip
    }


def live_members(body: Body) -> list[str]:
    return sorted(ns for ns, m in body["members"].items() if m.get("active"))


def toggle_of(body: Body, ns: str) -> dict[str, Any] | None:
    m = body["members"].get(ns)
    t = m.get("toggle") if m else None
    return dict(t) if t else None


def store_of_head(org: str, head: dict[str, Any]) -> stores.Store:
    """The repository entry as the snapshot's `Store`."""
    return stores.Store(
        org=org,
        store=str(head["namespace"]),
        repo_key=str(head.get("repo_key") or ""),
        git_remote=str(head.get("git_remote") or ""),
        trunk_namespace=str(head.get("trunk_namespace") or ""),
        id_seed=str(head.get("id_seed") or ""),
        profile_digest=str(head.get("profile_digest") or ""),
        rho_admit=float(head.get("rho_admit") or 0),
        rho_evict=float(head.get("rho_evict") or 0),
    )


def _dt(value: Any) -> Any:
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


def flatten(sk: StoreKey) -> list[dict[str, Any]]:
    """The rows of one key: the repository's, then each member's, every one at the key's
    revision."""
    body, org = sk.body, str(sk.body["org"])
    h = dict(body["repository"])
    out = [
        {
            **h,
            "org": org,
            "row_kind": stores.REPOSITORY_ROW,
            "version": sk.rev,
            "key": sk.key,
            "updated_at": _dt(h.get("updated_at")),
        }
    ]
    for ns, m in sorted(body["members"].items()):
        out.append(
            {
                **m,
                "org": org,
                "namespace": ns,
                "row_kind": stores.MEMBER_ROW,
                "version": sk.rev,
                "key": sk.key,
                "updated_at": _dt(m.get("updated_at")),
            }
        )
    return out


def member_entry(
    store_name: str, *, store: str = "", pinned: bool = False, external: bool = False
) -> dict[str, Any]:
    """A new member's entry."""
    return {
        "repository": store_name,
        "store": store,
        "pinned": int(pinned),
        "external": bool(external),
        "active": True,
        "updated_at": now(),
        "toggle": None,
        "joining": False,
    }
