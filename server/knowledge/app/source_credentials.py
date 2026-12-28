"""What the credential inventory lists of the knowledge plane beyond its sealed columns:
each sync-worker profile a source is assigned through, each read-service connection with
the sources that read through it, and every active source as a use, with its last
verification.

A profile and a read-service connection are kept in the operator's secret store, so they
are named by reference and never read. A source whose stored registration does not decode
is listed with an empty reference, never left out.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from server.core import pg
from server.knowledge.domain import source_worker_schedule as turns
from server.knowledge.domain.assigned_source import AssignedSourceRefused, assigned_config
from server.knowledge.domain.mcp_worker_source import WorkerSourceRefused, worker_config
from server.knowledge.domain.sources import KnowledgeSource, is_assigned, json_object, sync_of
from server.knowledge.store import pg_mcp_worker_enrollment as enrollment
from server.knowledge.store import sources as store


@dataclass(frozen=True, slots=True)
class SourceUse:
    """An active source as the use of a credential, with its last verification: a worker
    turn's own, or else the end of its last turn when that turn ended `ok`."""

    org: str
    namespace: str
    name: str
    kind: str
    credential_mode: str
    verified_at: datetime | None


@dataclass(frozen=True, slots=True)
class Profile:
    """The sync-worker profile a source is assigned through; `profile_digest` is '' when
    the source's registration does not decode."""

    worker_subject: str
    profile_digest: str


@dataclass(frozen=True, slots=True)
class Connection:
    """A read-service connection in the collection it serves: an active account's, made in
    that collection, or one a source's registration there names with no account row (a
    record the operator wrote, with no owner)."""

    org: str
    namespace: str
    connection_id: str
    worker_id: str
    generation: int
    owner: str
    uses: tuple[SourceUse, ...]


@dataclass(frozen=True, slots=True)
class SourceReferences:
    profiles: Mapping[tuple[str, str, str], Profile]  # (org, namespace, source)
    connections: Sequence[Connection]  # in (org, namespace, connection id) order
    uses_by_connection: Mapping[tuple[str, str], tuple[SourceUse, ...]]  # connected accounts
    uses_by_source: Mapping[tuple[str, str, str], SourceUse]


def _verified(src: KnowledgeSource, state: Mapping[str, str] | None) -> datetime | None:
    if state is None:
        return None
    detail = state.get("detail", "")
    if src.worker_history is not None:
        return turns.parsed_time(turns.turn_state(json_object(detail)).verified_at)
    shown = sync_of(detail)
    return turns.parsed_time(shown.get("last_synced_at")) if shown.get("status") == "ok" else None


def _profile(src: KnowledgeSource) -> Profile | None:
    """The profile an assigned source names; None for any other source."""
    if not is_assigned(src) or src.worker_history is None:
        return None
    try:
        return Profile(
            src.worker_subject, assigned_config(src.worker_history.config_json).profile_digest
        )
    except AssignedSourceRefused:
        return Profile(src.worker_subject, "")


async def references(
    org: str | None, *, named: Collection[tuple[str, str]] | None = None
) -> SourceReferences:
    """The references and uses of `org`'s active sources, or of every org's with None. With
    `named`, of those (namespace, name) sources alone, and no account is read: a
    connection's or an account's uses then hold only the named sources."""
    srcs = await store.active_sources_of(org, named=named)
    by_org: dict[str, list[KnowledgeSource]] = defaultdict(list)
    for src in srcs:
        by_org[src.org].append(src)
    states: dict[tuple[str, str, str], Mapping[str, str]] = {}
    for one, some in by_org.items():
        found = await store.read_states_of(one, {(s.namespace, s.name): s.source_id for s in some})
        states |= {(one, ns, name): state for (ns, name), state in found.items()}
    uses: dict[tuple[str, str, str], SourceUse] = {}
    profiles: dict[tuple[str, str, str], Profile] = {}
    # A worker source reads through the account of its own collection: (org, namespace,
    # connection) names one.
    by_connection: dict[tuple[str, str, str], list[SourceUse]] = defaultdict(list)
    by_account: dict[tuple[str, str], list[SourceUse]] = defaultdict(list)
    # The connections the worker sources' registrations name: (worker, generation).
    configured: dict[tuple[str, str, str], tuple[str, int]] = {}
    for src in srcs:
        key = (src.org, src.namespace, src.name)
        use = SourceUse(
            src.org,
            src.namespace,
            src.name,
            src.kind,
            src.credential_mode,
            _verified(src, states.get(key)),
        )
        uses[key] = use
        if (profile := _profile(src)) is not None:
            profiles[key] = profile
            continue
        if src.worker_history is not None:
            try:
                config = worker_config(src.worker_history.config_json)
            except WorkerSourceRefused:
                # A worker row whose registration does not decode: listed, by an empty
                # reference, as the source's own row.
                profiles[key] = Profile("", "")
                continue
            connection = (src.org, src.namespace, str(config.owner_connection_id))
            by_connection[connection].append(use)
            configured.setdefault(
                connection, (str(config.worker_id), int(config.owner_connection_generation))
            )
        elif src.credential_mode == "connected" and src.connection_id:
            by_account[(src.org, src.connection_id)].append(use)
    accounts = await enrollment.active_accounts(org) if pg.enabled() and named is None else []
    connections: dict[tuple[str, str, str], Connection] = {}
    for row in accounts:
        connection = (str(row["org"]), str(row["namespace"]), str(row["connection_id"]))
        connections[connection] = Connection(
            *connection,
            str(row["worker_id"]),
            int(str(row["generation"])),
            str(row["subject"]),
            tuple(by_connection.get(connection, ())),
        )
    for connection, (worker_id, generation) in configured.items():
        if connection not in connections:
            connections[connection] = Connection(
                *connection, worker_id, generation, "", tuple(by_connection[connection])
            )
    return SourceReferences(
        profiles=profiles,
        connections=[connections[k] for k in sorted(connections)],
        uses_by_connection={k: tuple(v) for k, v in by_account.items()},
        uses_by_source=uses,
    )
