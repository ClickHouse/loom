"""The engines a registration may name, each one adapter: the one engine registry.

An adapter says what its engine accepts on an add (its credential modes, the fields it
needs and the ones it refuses, the defaults a field left unset takes), whether it seals a
secret, how it keeps its own options, which checklist proves a candidate, and how it
parses a spec and proves its operations with their golden parameters, which runners run
an approved operation and an ad hoc statement, and the dialect the ad hoc guard reads a
statement in. The handlers name no engine: they read the adapter.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from server.live.api.models_sources import LiveSourceAddInput
from server.live.app import checklist
from server.live.app.checklist import Candidate
from server.live.app.engines import clickhouse, postgres
from server.live.domain import spec
from server.live.domain.checks import CheckResult
from server.live.domain.model import Runner, Spec
from server.live.domain.spec import SpecRefusal
from server.live.domain.sqltext import Dialect

# (candidate, secret, *, principal) -> (results, the target's version, objects JSON)
Checklist = Callable[..., Awaitable[tuple[list[CheckResult], str, str]]]
# (raw, *, namespace, source_name, limits, now, cluster_reads) -> the spec or its refusals
SpecParser = Callable[..., Spec | list[SpecRefusal]]
# (row, spec, *, deadline, principal) -> the golden check's result, which vets every host
# of the row first: an approval lists them all for the org's live calls
SpecCheck = Callable[..., Awaitable[CheckResult]]


def _no_options(_: LiveSourceAddInput) -> str:
    return "{}"


def _no_option_fields(_: str) -> Mapping[str, Any]:
    return {}


@dataclass(frozen=True, slots=True)
class EngineAdapter:
    engine: str
    # The credential modes it takes. An `obo` source's sealed credential is the key its
    # grants are signed with, which the add makes: the handlers seal no secret for it,
    # and its checklist, golden check, cards value reads and runner read its row without
    # the key (`registrations.engine_row`), whatever `needs_secret` answers.
    modes: frozenset[str]
    # The add fields the engine needs, and those it refuses when sent.
    required: frozenset[str]
    refused: frozenset[str]
    needs_secret: Callable[[Candidate], bool]
    # Every check before the golden one.
    checklist: Checklist
    # The value an add field still unset after a re-add's merge takes (a first add that
    # left it out, or a sent null), before `required` is checked; never a refused field.
    defaults: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    # The engine's own options as stored (`engine_json`), and back: the add fields an
    # `engine_json` holds, which a re-add that leaves them out keeps.
    options: Callable[[LiveSourceAddInput], str] = _no_options
    option_fields_of: Callable[[str], Mapping[str, Any]] = _no_option_fields
    # An engine whose credential mode follows from its options; None: the input's.
    mode_of: Callable[[LiveSourceAddInput], str] | None = None
    # How a spec of the engine is parsed, and its golden check; None: the engine serves
    # no spec.
    parse_spec: SpecParser | None = None
    check_spec: SpecCheck | None = None
    # What runs one approved operation of a leg; None: the engine runs none.
    runner: Runner | None = None
    # What runs one ad hoc statement that a reader wrote; None: the engine runs none.
    sql_runner: Runner | None = None
    # How the ad hoc guard reads a statement's text (`sqltext`).
    dialect: Dialect = "clickhouse"
    # Whether the database is where the login connects, so a re-add that changes it moves
    # the source, as another host does: its approval waits for the golden check there.
    # Postgres's decides which tables a connection sees; ClickHouse's only names the
    # default for an unqualified table.
    database_moves: bool = False


def _always(_: Candidate) -> bool:
    return True


ENGINES: dict[str, EngineAdapter] = {
    "clickhouse": EngineAdapter(
        "clickhouse",
        modes=frozenset({"service"}),
        required=frozenset({"host", "login", "objects"}),
        refused=frozenset(),
        needs_secret=_always,
        checklist=checklist.run_full,
        defaults=MappingProxyType({"port": 8443, "database": "default"}),
        parse_spec=spec.parse_spec,
        check_spec=checklist.check_spec,
        runner=clickhouse.run_operation,
        sql_runner=clickhouse.run_sql_leg,
    ),
    "postgres": EngineAdapter(
        "postgres",
        modes=frozenset({"service"}),
        required=frozenset({"host", "database", "login", "objects"}),
        # ClickHouse's estimate, value index and cancel facts, which no Postgres path reads.
        refused=frozenset(
            {
                "cluster_reads",
                "required_filters",
                "value_columns",
                "attested_objects",
                "replica_hosts",
            }
        ),
        needs_secret=_always,
        checklist=postgres.check,
        defaults=MappingProxyType({"port": 5432}),
        parse_spec=postgres.parse_spec,
        check_spec=postgres.check_spec,
        runner=postgres.run,
        sql_runner=postgres.run,
        dialect="postgres",
        database_moves=True,
    ),
}


def adapter(engine: str) -> EngineAdapter | None:
    return ENGINES.get(engine)


def dialect_of(engine: str) -> Dialect:
    """The dialect `engine`'s statements are read in: ClickHouse's for an engine this build
    does not serve, whose text is read only for a refusal's suggestions."""
    a = adapter(engine)
    return a.dialect if a is not None else "clickhouse"
