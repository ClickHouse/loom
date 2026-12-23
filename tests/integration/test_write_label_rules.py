"""The writer rules of a write's label against a real ClickHouse
(`server.memory.app.labels.label_for_write`): a bot's token read that its run leaves out,
a person's run read where the target labels people's writes and refused while it lost
reads, a write for one person carrying that person's entry, a working namespace read in
place of itself, and a user erasure that finds the label sets naming that person."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines, namespace_labels
from server.core import ch
from server.core.errors import DerivationPendingError
from server.erasure.store import steps_labels
from server.memory.app import labels, run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.domain.run_reads import ServedEntry
from server.memory.store import label_sets
from server.observability import run_context
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

X = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
PERSON = principal_of(Claims("p1@example.com", token_id="jti-p", person="p1@example.com"))
EXPERIMENTAL = SimpleNamespace(name="knowledge.upsert", maturity="experimental")


async def _no_machine(name: str, **_: Any) -> None:
    return None


async def _ready() -> bool:
    return True


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(machines, "get", _no_machine)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", _ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", _ready)
    run_reads._families.clear()
    yield connected
    run_reads._families.clear()
    await connected.disconnect()


async def _read(org: str, key: str, p: Any, *names: str, audience: str = "") -> None:
    ident = run_reads.Ident(actor=p.subject)
    await run_reads.store.insert(
        [run_reads._row(org, key, "read", n, 0, audience, p, ident) for n in names]
    )


async def _label(org: str, p: Any, *, audience: str = "") -> Any:
    ctx = labels.WriteContext(org, "c", EXPERIMENTAL, None, p, audience)
    return await labels.label_for_write(ctx, labels.Declared())


async def test_a_token_read_the_run_leaves_out_is_named_apart(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("labels")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "x0")
    await run_reads.begin(org, "x0", X)
    await _read(org, "run:x0", X, "c")
    await _read(org, "tok:jti-x::", X, "r1")
    got = await _label(org, X)
    assert (got.entries, got.token_run_excluded) == ((), ("r1",))


async def test_a_persons_run_labels_their_write_where_the_target_asks(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("labels")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "p0")
    await run_reads.begin(org, "p0", PERSON)
    await _read(org, "run:p0", PERSON, "r1")
    assert (await _label(org, PERSON)).entries == ()
    await namespace_labels.put_settings(org, "c", set_by="admin", label_person_writes=True)
    assert (await _label(org, PERSON)).entries == ("r1#0",)
    await run_reads._mark_incomplete(org, PERSON, ["run:p0"], run_reads.Ident())
    with pytest.raises(DerivationPendingError):
        await _label(org, PERSON)


async def test_a_bots_write_for_one_person_carries_that_persons_entry(client: Any) -> None:
    org = unique_org("labels")
    await _read(org, "tok:jti-x::user:p1", X, "c", audience="user:p1")
    got = await _label(org, X, audience="user:p1")
    assert (got.entries, got.person) == (("user:p1/sa:x",), "p1")


async def test_a_working_namespace_passes_on_its_default_label(client: Any) -> None:
    org = unique_org("labels")
    await namespace_labels.put_settings(org, "w", working_for=("x",), default_label=("k",))
    assert await run_reads.entries_of(org, {"w"}, bot="x") == [ServedEntry("k", 0)]
    assert await run_reads.entries_of(org, {"w"}, bot="y") == [
        ServedEntry("k", 0),
        ServedEntry("w", 0),
    ]


async def test_a_user_erasure_finds_each_form_of_the_persons_entry(client: Any) -> None:
    org = unique_org("labels")
    for set_id, entries in (
        (1, ["user:p1"]),
        (2, ["r1#0", "user:p1/sa:x"]),
        (3, ["user:p10/sa:x"]),
        (4, ["r1#0"]),
    ):
        await label_sets.insert_set(org, "c~derived", set_id, entries, actor="sa:x")
    assert await steps_labels.delete_label_sets_by_user(org, "P1") == 2
    rows = await client.query_all(
        "SELECT label_set_id FROM loom.label_sets FINAL WHERE org = {org:String}"
        " ORDER BY label_set_id",
        {"org": org},
    )
    assert [r["label_set_id"] for r in rows] == [3, 4]
