"""The service diagram: a repository group's members and the contract edges between
them (`cross_repo.contract_edges`), each the sites in one member that call a route,
use an IDL type or import a package another member provides.

It spans namespaces, so the handler keeps it in `SERVICE_CACHE`, never the per-commit
cache, and authorizes the group before every lookup.
"""

from __future__ import annotations

from server.code.app import groups
from server.code.app.cross_repo import contract_edges
from server.code.app.spans import code_span, span_attrs
from server.code.domain.contracts import MAX_EDGE_KEYS
from server.code.domain.diagram import DiagramGraph, service_graph
from server.code.domain.index.graph_stamp import graph_stamp
from server.code.store.index import CodeRepo
from server.core.errors import ValidationError
from server.observability import degradations

# The (consumer, provider, contract kind, key) rows of the edge read. An edge sums the
# sites of its keys, so the read takes a row for each provider key the fold reads; a key
# that several members use can pass the bound, and the reply notes the read as capped.
EDGE_ROWS = MAX_EDGE_KEYS


async def group_members(org: str, group: str, ns: str) -> list[str]:
    """The group's indexed members once the caller reads every one (`groups.authorize`,
    which refuses otherwise), `ns` among them. Authorization runs first, so a caller
    never learns the members of a group it cannot use."""
    members = await groups.authorize(org, group, op="code.diagram")
    if ns not in members:
        raise ValidationError(
            f"code.diagram: namespace {ns!r} is not a member of repository group "
            f"{group!r}; pass namespace set to a member"
        )
    return members


async def member_stamps(repo: CodeRepo, org: str, members: list[str]) -> dict[str, tuple[str, str]]:
    """Each member's indexed head and graph stamp, from one state read."""
    states = await repo.all_state_many([(org, m) for m in members])
    stamps: dict[str, tuple[str, str]] = {}
    for m in members:
        state = states.get((org, m), {})
        head = str((state.get("git_head") or {}).get("value") or "")
        stamps[m] = (head, graph_stamp(state))
    return stamps


def members_as_of(stamps: dict[str, tuple[str, str]]) -> str:
    """The reply's `as_of`: each member's indexed head, `<namespace>@<12 hex>`."""
    return ", ".join(f"{m}@{head[:12] or 'unindexed'}" for m, (head, _) in sorted(stamps.items()))


async def build_service(
    org: str, members: list[str], *, group: str, lead: str, max_nodes: int, max_edges: int
) -> DiagramGraph:
    """The service diagram of `group` from one contract-edge read over `members`."""
    with code_span("diagram.service.edges", group_members=len(members)) as sp:
        edges = await contract_edges(org, members, limit=EDGE_ROWS)
        span_attrs(sp, edges=len(edges))
    if len(edges) >= EDGE_ROWS:
        degradations.partial("code_index", "contract_edges_capped")
    return service_graph(
        edges, members, group=group, lead=lead, max_nodes=max_nodes, max_edges=max_edges
    )
