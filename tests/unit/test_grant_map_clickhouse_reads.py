"""A grant-map miss under ClickHouse-only sends one statement: a subject of one spelling and
the public principal read their rows alone, a person reads its spellings as a subquery of
the same statement. The SQL runs on clickhouse-local in
tests/unit/test_aliases_verified_email_sql.py and tests/unit/test_gate_alias_grants.py, and
on a server in tests/integration/test_grant_cache_spellings.py."""

from __future__ import annotations

import pytest

from server.core import grant_cache, pg
from server.core.errors import BackendUnavailableError
from server.core.principals import EVERYONE, PUBLIC
from tests.unit._registry_seams import Seams, install

# The grant map's own read, not the suite's empty one.
pytestmark = pytest.mark.claim_cap

ORG = "acme"
# The text both forms of the read share.
_GRANTS_READ = "groupArray((namespace, rank, classes))"
# The aliases one read takes: 8 persons, 50 aliases each.
_PARAMS = {"org": ORG, "public": PUBLIC, "aliases": 8 * 50}


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    return install(monkeypatch)


@pytest.mark.parametrize(
    "subject", ["sa:ci@corp.example-0a1b2c", "agent:triage", "group:ops", EVERYONE, PUBLIC]
)
async def test_a_subject_of_one_spelling_reads_its_rows_alone(seams: Seams, subject: str) -> None:
    seams.answers = {
        _GRANTS_READ: [
            {
                "grants": [("team", 2, ["pii"])],
                "spellings": [subject],
                "held": [subject],
                "expires_at": None,
            }
        ]
    }
    found = await grant_cache._read(ORG, subject)
    assert found == grant_cache.GrantMap(
        ranks={"team": 2},
        spellings=frozenset({subject}),
        held=(subject,),
        classes={"team": frozenset({"pii"})},
    )
    assert seams.ch == [grant_cache._ONE_SPELLING_GRANTS]
    assert seams.registry_reads() == [] and "loom.person_aliases" not in seams.ch[0]
    assert seams.params == [{**_PARAMS, "sub": subject}]
    assert seams.sequential == [True]


async def test_a_person_reads_its_spellings_in_the_same_statement(seams: Seams) -> None:
    held = ["alice", "alice", "alice@example.com"]
    seams.answers = {
        _GRANTS_READ: [
            {
                "grants": [("team", 2, []), ("gone", 0, [])],
                "spellings": [*held, "old@example.com"],
                "held": held,
                "expires_at": None,
            }
        ]
    }
    found = await grant_cache._read(ORG, "alice")
    assert found == grant_cache.GrantMap(
        ranks={"team": 2, "gone": 0},
        spellings=frozenset({"alice", "alice@example.com", "old@example.com"}),
        held=tuple(held),
    )
    assert seams.ch == [grant_cache._PERSON_GRANTS]
    assert grant_cache._PERSON_GRANTS.count(grant_cache._SPELLINGS) == 1
    assert seams.params == [{**_PARAMS, "sub": "alice"}]
    assert seams.sequential == [True]


@pytest.mark.parametrize("subject", ["sa:ci@corp.example-0a1b2c", "alice"])
async def test_a_read_that_answers_no_row_refuses(seams: Seams, subject: str) -> None:
    """The statement always answers one row: none refuses, as a failed read does, rather
    than read as a subject with no grant, which would leave its claims uncapped."""
    with pytest.raises(BackendUnavailableError):
        await grant_cache._read(ORG, subject)
    assert len(seams.ch) == 1
