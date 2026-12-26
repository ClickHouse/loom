"""A subject's revocation holds in the org it names under ClickHouse alone, on a real
ClickHouse (LOOM_CH_HOST): two orgs each with an account `ida`, revoked in one; a cutoff in
one org; an org named before the DNS-label rule, and one spelt with other capitals than
another's; and a row from before revocations named their org, which holds in every org. The
Postgres authority's cases are in `test_revocations_oauth_state_pg.py`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from tests.integration import _revocation_in_one_org as in_one_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    if pg.enabled():
        pytest.skip("ClickHouse-only revocations; the Postgres authority's are its own file's")
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


async def test_a_subject_revoked_in_one_org_keeps_its_name_in_another(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await in_one_org.two_orgs_with_ida(in_one_org.forget(monkeypatch))


async def test_a_cutoff_holds_in_the_org_it_names(ch: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    await in_one_org.a_cutoff_in_one_org(in_one_org.forget(monkeypatch))


async def test_an_org_named_before_the_label_rule_keeps_its_revocation_to_itself(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await in_one_org.an_org_named_before_the_label_rule(in_one_org.forget(monkeypatch))


async def test_an_org_spelt_with_other_capitals_keeps_its_revocation_to_itself(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await in_one_org.an_org_spelt_with_other_capitals(in_one_org.forget(monkeypatch), ch)


async def test_a_row_from_before_the_upgrade_holds_in_every_org(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await in_one_org.a_row_from_before_the_upgrade(in_one_org.forget(monkeypatch))
