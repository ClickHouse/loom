"""The engines a registration may name, each one adapter: the one engine registry.

An adapter says what its engine accepts on an add (its credential modes, the fields it
needs and the ones it refuses, the defaults a field left unset takes), whether it seals a
secret, how it keeps its own options and which checklist proves a candidate. The add and
rotate handlers name no engine: they read the adapter.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from server.live.api.models_sources import LiveSourceAddInput
from server.live.app import checklist
from server.live.app.checklist import Candidate
from server.live.domain.checks import CheckResult

# (candidate, secret, *, principal) -> (results, the target's version, objects JSON)
Checklist = Callable[..., Awaitable[tuple[list[CheckResult], str, str]]]


def _no_options(_: LiveSourceAddInput) -> str:
    return "{}"


def _no_option_fields(_: str) -> Mapping[str, Any]:
    return {}


@dataclass(frozen=True, slots=True)
class EngineAdapter:
    engine: str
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
    ),
}


def adapter(engine: str) -> EngineAdapter | None:
    return ENGINES.get(engine)
