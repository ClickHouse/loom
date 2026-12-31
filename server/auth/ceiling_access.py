"""What a trusted caller may learn of its own ceiling before it answers for someone: for
each namespace its token's roles name and it may read, whether the namespace is open and
whether a person or a group holds a grant there.

`open`: `everyone` holds a grant on the namespace or on a collection above it, or the
public principal holds one on the namespace itself (a public grant opens only the
collection it names, `server.auth.sharing`). `granted`: a live grant to anyone but
`everyone`, the public principal, a service account (`sa:`) or an agent (`agent:`) is
held there or on a collection above: a namespace whose only grants are bots' has no
person who could pass a check that asks for one.

A restricted namespace admits a reader only on a live direct grant to its own subject
(`authz._check_restricted`): one the gate does not admit the caller to read is left out,
so the caller learns nothing of its grants, and one it does is never `open`. Its
`granted` counts persons' direct grants alone, since only a collection sits in a tree or
takes a grant to a group, and a collection is gated by its grants, never as restricted.

`/v1/whoami` answers it only to a trusted caller that asks (`?ceiling_access=true`), about
namespaces the caller already holds roles on. It names no grantee, and nothing of the
subject the caller acts for. `open` comes from the cached grant maps; `granted` needs a
read across every grantee, which no cache holds, so it is one statement on each call.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from server.auth import authz, sharing
from server.auth.directory import directory
from server.auth.jwt import AuthUnavailable
from server.core import ch_params, grant_cache, pg
from server.core.grant_sql import LIVE_GRANT
from server.core.principals import AGENT, EVERYONE, PUBLIC, SERVICE_ACCOUNT
from server.operations.base import Role

if TYPE_CHECKING:
    from collections.abc import Sequence

    from server.auth.jwt import AuthInfo

# The most namespaces one answer describes, in name order.
MAX_NAMESPACES: Final = 100  # not a setting: a chat app's answer set is far smaller


@dataclass(frozen=True)
class CeilingAccess:
    namespace: str
    # Granted to everyone, there or on a collection above, or to the public principal there.
    open: bool
    # A live grant to a person or a group, there or on a collection above.
    granted: bool


async def ceiling_access(auth: AuthInfo) -> list[CeilingAccess]:
    """Each namespace of `auth`'s namespace roles (`*` aside, at most `MAX_NAMESPACES` in
    name order) with its `open` and `granted`, less the restricted ones the restricted gate
    does not admit `auth` to read. A read that fails raises."""
    namespaces = sorted({ns for ns, _ in auth.ns_roles if ns != "*"})[:MAX_NAMESPACES]
    if not namespaces or auth.org in ("", "*"):
        return []
    restricted = await _restricted_admitted(auth, namespaces)
    namespaces = [ns for ns in namespaces if restricted.get(ns, True)]
    if not namespaces:
        return []
    collections = await sharing.tree(auth.org)
    lineages = {ns: collections.lineage(ns) for ns in namespaces}
    everyone = await grant_cache.grant_map(auth.org, EVERYONE)
    public = await grant_cache.grant_map(auth.org, PUBLIC)
    lineage_names = sorted({n for lineage in lineages.values() for n in lineage})
    granted = await namespaces_granted_to_people_or_groups(auth.org, lineage_names)
    return [
        CeilingAccess(
            namespace=ns,
            # The restricted gate admits no one through everyone or the public principal.
            open=ns not in restricted
            and (any(everyone.rank(n) for n in lineage) or bool(public.rank(ns))),
            granted=not granted.isdisjoint(lineage),
        )
        for ns, lineage in lineages.items()
    ]


async def _restricted_admitted(auth: AuthInfo, namespaces: Sequence[str]) -> dict[str, bool]:
    """The restricted ones of `namespaces`, each with whether the restricted gate admits
    `auth` to read it. A collection is none: its grants alone gate it, whatever the
    directory says (`authz.check_authorized`). A classification or grant that cannot be
    read raises."""
    org = auth.org
    classified = directory().restricted_code_namespaces(org) | await directory().restricted_set(org)
    admitted: dict[str, bool] = {}
    for ns in namespaces:
        if ns not in classified or sharing.is_collection(ns):
            continue
        verdict = await authz.restricted_verdict(auth, Role.VIEWER, org, ns)
        if verdict is None:
            raise AuthUnavailable("a restricted namespace's grant cannot be read")
        admitted[ns] = verdict
    return admitted


# Everyone and the public principal are counted by `open`, never as a person.
_NOT_PERSONS: Final = [EVERYONE, PUBLIC]
_CH_GRANTED = """
SELECT DISTINCT namespace
FROM loom.namespace_grants FINAL
WHERE org = {{org:String}} AND {names}
  AND lower(subject) NOT IN {{not_persons:Array(String)}}
  AND NOT startsWith(lower(subject), {{sa:String}})
  AND NOT startsWith(lower(subject), {{agent:String}})
  AND {live}
LIMIT {{n:UInt32}}
"""
_PG_GRANTED = f"""
SELECT DISTINCT namespace FROM loom.namespace_grants
WHERE org = $1 AND namespace = ANY($2::text[]) AND {LIVE_GRANT}
  AND lower(subject) <> ALL($3::text[])
  AND NOT starts_with(lower(subject), $4) AND NOT starts_with(lower(subject), $5)
"""


async def namespaces_granted_to_people_or_groups(
    org: str, namespaces: Sequence[str]
) -> frozenset[str]:
    """Those of `namespaces` that hold a live grant to a person or a group: one statement,
    on the grants' authority, with the query condition cache off in ClickHouse, since its
    answer tells a caller whether anyone could pass a grant check there."""
    if pg.enabled():
        rows = await pg.fetch_rows(
            _PG_GRANTED, org, list(namespaces), _NOT_PERSONS, SERVICE_ACCOUNT, AGENT
        )
    else:
        from server.core.ch import decision_settings, get_client, query_tag

        names, bound = ch_params.one_of("namespace", namespaces, "names")
        with query_tag("auth.ceiling_access"):
            rows = await get_client().query_all(
                _CH_GRANTED.format(names=names, live=LIVE_GRANT),
                params={
                    "org": org,
                    **bound,
                    "not_persons": _NOT_PERSONS,
                    "sa": SERVICE_ACCOUNT,
                    "agent": AGENT,
                    "n": len(namespaces),
                },
                settings=decision_settings(),
            )
    return frozenset(str(r["namespace"]) for r in rows)
