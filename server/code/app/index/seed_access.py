"""Who reads a branch built from a base, against who reads the base.

The branch's rows are the base's, copied under the copier's authority to read the base;
once published they are live for every reader of the branch. So the copy is taken, and
resumed, only while every reader of the branch is a reader of the base: the same
classification, no wider an org-readable flag, no more open a join rule, and every
live grantee of the branch a grantee of the base. A platform administrator reads both;
a token that names the branch in its own claims is not listed by any store, and is the
known limit.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# How open a join rule is: a rule that admits no one, then one an admin decides, then one
# that admits a viewer at once.
_JOIN_RANK = {"closed": 0, "approval": 1, "open": 2}


@dataclass(frozen=True)
class Reach:
    """What decides who reads one namespace."""

    restricted: bool
    org_readable: bool
    join: int
    grantees: frozenset[str]


async def reach(cfg: Any) -> Reach:
    """The reach of the entry `cfg`: its configuration (`classification`, `org_readable`,
    through the gate's own `is_org_readable_code_namespace`), its directory row (the
    classification and join rule a maintainer set) and its live grants."""
    from server.auth.authz import is_org_readable_code_namespace
    from server.core.ch import get_client
    from server.core.grant_sql import LIVE_GRANT
    from server.identity.domain.join_policy import effective_join_policy

    ch = get_client()
    params = {"org": cfg.org, "ns": cfg.namespace}
    row = await ch.query_one(
        "SELECT classification, join_policy, visibility, requires_approval"
        " FROM loom.namespaces FINAL WHERE org = {org:String} AND namespace = {ns:String}",
        params=params,
    )
    grants = await ch.query_all(
        "SELECT DISTINCT lower(subject) AS subject FROM loom.namespace_grants FINAL"
        f" WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {LIVE_GRANT}",
        params=params,
    )
    # A namespace with no directory row is joined as its entry says: a public repository
    # at once, any other by approval (`repo_admin`).
    rule = effective_join_policy(row or {"join_policy": "open" if cfg.public else "approval"})
    restricted = cfg.classification == "restricted" or (row or {}).get("classification") == (
        "restricted"
    )
    return Reach(
        restricted=restricted,
        org_readable=await is_org_readable_code_namespace(cfg.org, cfg.namespace),
        join=_JOIN_RANK[rule],
        grantees=frozenset(str(g["subject"]) for g in grants),
    )


def wider(base: Reach, branch: Reach) -> str:
    """Why the branch has a reader the base has not; '' when it has none."""
    if base.restricted and not branch.restricted:
        return "it is restricted and the branch is not"
    if branch.org_readable and not base.org_readable:
        return "the branch is readable by its org and it is not"
    if branch.join > base.join:
        return "the branch is joined on a more open rule than it"
    if branch.grantees - base.grantees:
        return "the branch has readers it has not"
    return ""


async def access_refusal(base: Any, cfg: Any) -> str:
    """Why `base` may not seed `cfg` for who reads them; '' when it may."""
    return wider(await reach(base), await reach(cfg))
