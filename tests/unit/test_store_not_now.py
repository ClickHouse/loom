"""`pg.STORE_NOT_NOW`, the one tuple for a store that cannot answer now, and the tuples
that add to it: each place that spelled it out still catches what it caught before."""

from __future__ import annotations

import pytest

from server.cli import sql_access
from server.code.app.index import paths_apply
from server.core import leases, pg
from server.core.errors import (
    BackendTimeoutError,
    BackendUnavailableError,
    EmbedTimeoutError,
    HoldsUnreadableError,
    OverloadedError,
    ProviderUnavailableError,
)
from server.embedding.embedder import EmbedderExtraMissing, EmbedderKeyMissing
from server.knowledge.app import ingest_run
from server.knowledge.app.extractors import ExtractorUnavailable
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.workers import observe_extract

_STORE = (
    BackendUnavailableError,
    BackendTimeoutError,
    OverloadedError,
    pg.PostgresUnavailableError,
)

# Each tuple and what its place caught when it spelled the store errors out. auth.jit,
# code.workers.scip_apply and knowledge.app.media (with its callers in ingest_run and
# transcribe) catch `pg.STORE_NOT_NOW` itself.
_CAUGHT_BEFORE = {
    "pg.STORE_NOT_NOW": (pg.STORE_NOT_NOW, _STORE),
    "paths_apply._CLEARS": (paths_apply._CLEARS, (*_STORE, leases.LeaseLost)),
    "observe_extract._NOT_THE_SESSIONS": (
        observe_extract._NOT_THE_SESSIONS,
        (*_STORE, AdmissionContendedError),
    ),
    "ingest_run._TRANSIENT": (
        ingest_run._TRANSIENT,
        (
            *_STORE,
            EmbedTimeoutError,
            ProviderUnavailableError,
            EmbedderKeyMissing,
            EmbedderExtraMissing,
            ExtractorUnavailable,
            HoldsUnreadableError,
        ),
    ),
}


@pytest.mark.parametrize(
    ("site", "member"),
    [(site, member) for site, (_, members) in _CAUGHT_BEFORE.items() for member in members],
)
def test_each_tuple_catches_what_its_place_caught_before(
    site: str, member: type[BaseException]
) -> None:
    caught, _ = _CAUGHT_BEFORE[site]
    try:
        raise member.__new__(member)
    except caught as e:
        assert type(e) is member


@pytest.mark.parametrize("site", list(_CAUGHT_BEFORE))
def test_each_tuple_catches_nothing_its_place_let_through(site: str) -> None:
    caught, members = _CAUGHT_BEFORE[site]
    assert set(caught) == set(members)


@pytest.mark.parametrize(
    "error",
    [
        BackendUnavailableError("ClickHouse away"),
        BackendTimeoutError("past its deadline"),
        OverloadedError("pool busy"),
        pg.PgPoolBusyError("pool busy"),
        pg.PostgresUnavailableError("Postgres away"),
        pg.PostgresRefusedError(ValueError("bad row")),
    ],
)
def test_sql_access_reports_a_store_that_cannot_answer_or_refused_on_one_line(
    capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    assert sql_access._failed(error) == sql_access.FAILED
    assert capsys.readouterr().err.count("\n") == 1
