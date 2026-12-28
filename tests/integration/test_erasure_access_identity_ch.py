"""Erasure of who presented to an observed source, on the real schema: a user's erasure
deletes every version of the person's presenter rows, under any spelling of the person,
and leaves another person's; a namespace's erasure deletes every presenter row of the
sources registered in it, and leaves another namespace's. The same holds for what each
presenter's account listed, and for the presenter sets a mirror's copies name: a user's
erasure deletes every set that names them, a namespace's every set of it as a mirror. The
census of the scope then counts none.

A defect these fail on: a step or census keyed on `person` alone, which keeps a row
whose `user_id` is the only column naming the user, a step that matches one spelling's
case only, a delete that leaves the older version of a row a stop wrote over, a set kept
because the user is not its only member, and a census predicate the table refuses.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.core.ch import get_client  # noqa: E402
from server.core.ch_writes import committed_insert_settings  # noqa: E402
from server.erasure.app import saga_steps  # noqa: E402
from server.erasure.store import census  # noqa: E402
from server.knowledge.domain.observed import PresenterState  # noqa: E402
from server.knowledge.store import presenters  # noqa: E402
from tests.integration._in_process import run  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

TEAM, ELSEWHERE = "team", "elsewhere"
ADA, BOB = "ada@example.com", "bob@example.com"
# A handle no directory ties to ada, on a row whose `user_id` names her.
UNTIED = "ada.alt@example.com"
_STEP = "knowledge_source_presenters.delete"
_AT = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
_STEPS = {"user_id": saga_steps.USER_STEPS, "namespace": saga_steps.NAMESPACE_STEPS}


def _row(org: str, namespace: str, source_id: str, person: str, **over: Any) -> Any:
    fields: dict[str, Any] = {
        "connection_id": f"conn-{person.split('@')[0].lower()}",
        "consented_at": _AT,
        "notice_version": 1,
        "version": 1,
    }
    return presenters.presenter_row(org, namespace, source_id, person, **(fields | over))


def _presenters(ch: Any, org: str) -> set[tuple[str, str, str]]:
    found = ch.query(
        f"SELECT namespace, source_id, person FROM {presenters.TABLE} WHERE org = {{org:String}}",
        parameters={"org": org},
    ).result_rows
    return {(str(ns), str(src), str(person)) for ns, src, person in found}


@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
def test_an_erasure_leaves_no_presenter_row_in_its_scope(ch_client: Any, scope_type: str) -> None:
    org = unique_org("presenters-erase")
    wiki, notes, other = (f"src-{uuid.uuid4().hex[:8]}" for _ in range(3))
    rows = [
        # ada presents, then stops: two versions of one row
        _row(org, TEAM, wiki, ADA),
        _row(org, TEAM, wiki, ADA, state=PresenterState.STOPPED, version=2),
        # a row filed under another case of ada's handle
        _row(org, TEAM, notes, "Ada@Example.com"),
        _row(org, ELSEWHERE, other, ADA),
        _row(org, TEAM, wiki, BOB),
        _row(org, ELSEWHERE, other, BOB),
    ]
    # Only `user_id` names ada here: the step and the census must match it too.
    by_user_id = presenters._columns(_row(org, TEAM, notes, UNTIED)) | {"user_id": ADA}
    value = ADA if scope_type == "user_id" else TEAM
    step = _step(scope_type, _STEP)

    async def erase() -> int:
        await presenters.write(rows)
        await get_client().insert(
            presenters.TABLE, [by_user_id], settings=committed_insert_settings()
        )
        await step(org, value)
        return await _residue(org, scope_type, value, presenters.TABLE)

    assert run(erase) == 0
    kept = _presenters(ch_client, org)
    if scope_type == "user_id":
        assert kept == {(TEAM, wiki, BOB), (ELSEWHERE, other, BOB)}
    else:
        assert kept == {(ELSEWHERE, other, ADA), (ELSEWHERE, other, BOB)}


def _step(scope_type: str, name: str) -> Any:
    [step] = [fn for step_name, fn in _STEPS[scope_type] if step_name == name]
    return step


async def _residue(org: str, scope_type: str, value: str, table: str) -> int:
    spellings = await saga_steps.census_spellings(org, scope_type, value)
    residue = await census.table_residue(
        org, scope_type, value, spellings=spellings, contact_keys=[]
    )
    return residue[table]


@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
def test_an_erasure_leaves_no_listing_row_in_its_scope(ch_client: Any, scope_type: str) -> None:
    org = unique_org("listing-erase")
    wiki, other = (f"src-{uuid.uuid4().hex[:8]}" for _ in range(2))
    # Listed now: a row past the table's TTL could leave before the step runs.
    now = datetime.now(UTC)

    def listed(namespace: str, source_id: str, person: str, address: str) -> Any:
        return presenters.ListingRow(org, namespace, source_id, person, "p1", address, now, now)

    rows = [
        listed(TEAM, wiki, ADA, "https://example.com/a"),
        # a row filed under another case of ada's handle
        listed(TEAM, wiki, "Ada@Example.com", "https://example.com/b"),
        listed(ELSEWHERE, other, ADA, "https://example.com/c"),
        listed(TEAM, wiki, BOB, "https://example.com/a"),
        listed(ELSEWHERE, other, BOB, "https://example.com/c"),
    ]
    # Only `user_id` names ada here: the step and the census must match it too.
    untied = listed(TEAM, wiki, UNTIED, "https://example.com/d")
    by_user_id = presenters._listing_columns(untied) | {"user_id": ADA}
    value = ADA if scope_type == "user_id" else TEAM

    async def erase() -> int:
        await presenters.write_listing(rows)
        await get_client().insert(
            presenters.LISTING_TABLE, [by_user_id], settings=committed_insert_settings()
        )
        await _step(scope_type, "knowledge_presenter_listing.delete")(org, value)
        return await _residue(org, scope_type, value, presenters.LISTING_TABLE)

    assert run(erase) == 0
    found = ch_client.query(
        f"SELECT namespace, presenter, address FROM {presenters.LISTING_TABLE} "
        "WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    kept = {(str(ns), str(person), str(address)) for ns, person, address in found}
    if scope_type == "user_id":
        assert kept == {
            (TEAM, BOB, "https://example.com/a"),
            (ELSEWHERE, BOB, "https://example.com/c"),
        }
    else:
        assert kept == {
            (ELSEWHERE, ADA, "https://example.com/c"),
            (ELSEWHERE, BOB, "https://example.com/c"),
        }


@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
def test_an_erasure_leaves_no_presenter_set_in_its_scope(ch_client: Any, scope_type: str) -> None:
    org = unique_org("sets-erase")
    mirror, elsewhere = (f"acl-{uuid.uuid4().hex[:24]}" for _ in range(2))
    sets = {
        mirror: {
            "a" * 32: [ADA, BOB],
            # a set naming another case of ada's handle
            "b" * 32: ["Ada@Example.com"],
            "c" * 32: [BOB],
        },
        elsewhere: {"d" * 32: [ADA], "e" * 32: [BOB]},
    }
    value = ADA if scope_type == "user_id" else mirror

    async def erase() -> int:
        for name, of_mirror in sets.items():
            await presenters.write_sets(org, name, of_mirror, at=datetime.now(UTC))
        await _step(scope_type, "knowledge_presenter_sets.delete")(org, value)
        return await _residue(org, scope_type, value, presenters.SETS_TABLE)

    assert run(erase) == 0
    found = ch_client.query(
        f"SELECT mirror, set_id FROM {presenters.SETS_TABLE} WHERE org = {{org:String}}",
        parameters={"org": org},
    ).result_rows
    kept = {(str(m), str(set_id)) for m, set_id in found}
    if scope_type == "user_id":
        assert kept == {(mirror, "c" * 32), (elsewhere, "e" * 32)}
    else:
        assert kept == {(elsewhere, "d" * 32), (elsewhere, "e" * 32)}
