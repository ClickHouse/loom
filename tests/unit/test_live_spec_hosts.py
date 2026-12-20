# ruff: noqa: F811 — the `store`, `ch` and `golden` fixtures are imported and named in signatures
"""What setting a live source's spec answers about the outbound hosts its approval adds,
and what an approval lists: `live.source.set_spec` answers the source's hosts the outbound
host check does not list for its org's live calls, and once `live.source.approve` commits,
the approving process lists them for that org's live calls alone."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.core import hosts
from server.core.errors import LoomServerError
from server.live.app import registrations
from server.live.app import sources as handlers
from server.live.domain.model import SourceRow
from server.settings import settings
from tests.unit import _hosts
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse
from tests.unit.test_live_spec_ops import (  # noqa: F401 — fixture reuse
    _PASSED,
    DIGEST,
    Golden,
    SpecCH,
    _approve,
    _next,
    _set,
    ch,
    golden,
)

# The vetting itself, which the `store` fixture replaces with one that admits every host.
_VET = registrations.vet
_ADDRESS = "93.184.216.34"


@pytest.fixture(autouse=True)
def report(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Report mode with one suffix entry listed, no approved host read yet, and no
    refusal observer."""
    monkeypatch.setattr(hosts, "_observers", [])
    monkeypatch.setattr(hosts, "_registered", {})
    _mode(monkeypatch, "report", ".acme.example")
    yield
    hosts._allow_cache.clear()


def _mode(monkeypatch: pytest.MonkeyPatch, mode: str, allowlist: str) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", mode)
    monkeypatch.setattr(settings, "outbound_hosts_allowlist", allowlist)
    hosts._allow_cache.clear()


async def test_set_spec_answers_the_hosts_the_allowlist_does_not_list(
    store: Store, ch: SpecCH
) -> None:
    store.seed(
        check_items=_PASSED, replica_hosts=["db3.example.com", "db2.acme.example", "127.0.0.1"]
    )
    out = await handlers.handle_set_spec(_set())
    assert out.state == "pending"
    assert out.hosts_added == ["db.example.com", "db3.example.com"]


async def test_an_approval_lists_its_hosts_for_its_orgs_live_calls_on_this_process(
    store: Store, ch: SpecCH, golden: Golden, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed(check_items=_PASSED, replica_hosts=["db2.example.com"])
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    # Enforce, with neither host on the operator's list: the approval lists them.
    _mode(monkeypatch, "enforce", "api.example.com")
    monkeypatch.setattr(registrations, "vet", _VET)
    _hosts.resolves(monkeypatch, lambda host: [_ADDRESS])
    row = SourceRow.of(store.rows[-1])
    pinned = await registrations.pin(row)
    assert (pinned.host, pinned.address, pinned.refusal) == ("db.example.com", _ADDRESS, "")
    assert await registrations.vet("acme", "db2.example.com") == ("", _ADDRESS)
    # Another org's live call and a call that is no live source's are refused.
    refusal, _ = await registrations.vet("globex", "db.example.com")
    assert refusal.startswith("db.example.com is not on the outbound host allowlist")
    assert "loom settings set outbound_hosts_allowlist" in refusal
    assert await hosts.vet_host("db.example.com") == (
        "db.example.com is not on the outbound host allowlist (outbound_hosts_mode=enforce)",
        "",
    )
    # The approved spec sent again adds no host.
    again = await handlers.handle_set_spec(_set())
    assert (again.state, again.hosts_added) == ("unchanged", [])


async def test_a_moved_source_answers_its_new_host_until_approved_there(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    _next(store, host="db4.example.com", check_items=_PASSED, check_state="pending")
    out = await handlers.handle_set_spec(_set())
    assert (out.state, out.hosts_added) == ("pending", ["db4.example.com"])
    await handlers.handle_approve(_approve())
    assert (await handlers.handle_set_spec(_set())).hosts_added == []


async def test_a_refused_approval_lists_no_host(store: Store, ch: SpecCH, golden: Golden) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    golden.codes["event"] = 60
    with pytest.raises(LoomServerError):
        await handlers.handle_approve(_approve())
    assert hosts._registered == {}
    assert (await handlers.handle_set_spec(_set())).hosts_added == ["db.example.com"]
    assert store.rows[-1]["pending_spec"] == DIGEST
