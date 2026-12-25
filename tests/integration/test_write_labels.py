"""A write's label from the run records and label state in a real ClickHouse
(`server.memory.app.labels.label_for_write`): a run the writer may not cite is refused in
one body whatever the reason, a companion writer cites its bot's run and its write carries
the run's reads, a mirror refuses a write that stores no content, too many namespaces refuse
the write, and a run that read nothing declares content from outside Loom."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines, namespace_labels
from server.core import ch
from server.core.datetimes import naive_utc_now
from server.core.errors import DerivationUnknownError, DerivedFromMirrorError, LabelTooWideError
from server.memory.app import labels, run_reads
from server.memory.domain.labels import Claims, principal_of
from server.observability import run_context
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

X = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
Y = principal_of(Claims("sa:y", token_id="jti-y", is_service_account=True))
PERSON = principal_of(Claims("p1@example.com", token_id="jti-p", person="p1@example.com"))
# Read as storing no content: a content write's per-item outcome has its own cases
# (`tests/unit/test_per_item_write.py`).
EXPERIMENTAL = SimpleNamespace(
    name="knowledge.upsert", maturity="experimental", ingest=False, stores_content=False
)
MIRROR = "acl-0123456789abcdef01234567"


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
    run_reads._families.clear()
    yield connected
    run_reads._families.clear()
    await connected.disconnect()


async def _read(org: str, key: str, p: Any, *names: str) -> None:
    ident = run_reads.Ident(actor=p.subject)
    await run_reads.store.insert(
        [run_reads._row(org, key, "read", n, 0, "", p, ident) for n in names]
    )


async def _label(org: str, p: Any, *, run: str = "", names: tuple[str, ...] | None = None) -> Any:
    ctx = labels.WriteContext(org, "c", EXPERIMENTAL, None, p, "")
    return await labels.label_for_write(ctx, labels.Declared((), run, names))


async def test_a_run_the_writer_may_not_cite_has_one_answer(client: Any) -> None:
    org, other = unique_org("labels"), unique_org("labels")
    await run_reads.begin(other, "o0", X)
    await run_reads.begin(org, "y0", Y)
    old = run_reads._row(org, "run:x9", "begin", "", 0, "", X, run_reads.Ident(actor="sa:x"))
    old["first_read_at"] = naive_utc_now() - timedelta(days=31)
    await run_reads.store.insert([old])
    bodies = []
    for run in ("never-begun", "o0", "x9", "y0"):
        with pytest.raises(DerivationUnknownError) as e:
            await _label(org, X, run=run)
        bodies.append(e.value.to_detail())
    assert all(b == bodies[0] for b in bodies)
    assert bodies[0]["reason"] == "derivation_unknown" and bodies[0]["namespaces"] == []


async def test_a_companion_writer_cites_its_bots_run(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("labels")

    async def get(name: str, **_: Any) -> Any:
        return {"org": org, "companion_writer": "y"} if name == "x" else None

    monkeypatch.setattr(machines, "get", get)
    await run_reads.begin(org, "x0", X)
    await _read(org, "run:x0", X, "r1")
    assert (await run_reads.cited(org, "x0", Y)).entries == frozenset({"r1#0"})
    monkeypatch.setattr(namespace_labels, "label_writes_ready", _ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", _ready)
    got = await _label(org, Y, run="x0")
    assert (got.entries, got.names, got.derived_from_run) == (("r1#0",), ("r1",), "x0")


async def test_a_cited_own_run_that_read_nothing_is_external(client: Any) -> None:
    org = unique_org("labels")
    await run_reads.begin(org, "x0", X)
    got = await _label(org, X, run="x0")
    assert (got.declaration, got.entries, got.checked) == ("external", (), True)


async def test_a_mirror_read_refuses_a_write_that_stores_no_content(client: Any) -> None:
    org = unique_org("labels")
    await _read(org, "tok:jti-x::", X, "r1", MIRROR)
    with pytest.raises(DerivedFromMirrorError) as e:
        await _label(org, X)
    assert e.value.extra["namespaces"] == [MIRROR]


async def test_twenty_restricted_reads_are_too_wide(client: Any) -> None:
    org = unique_org("labels")
    names = [f"r{i:02}" for i in range(20)]
    await _read(org, "tok:jti-x::", X, *names)
    with pytest.raises(LabelTooWideError) as e:
        await _label(org, X)
    assert (e.value.extra["cause"], e.value.extra["namespaces"]) == ("width", names)


async def test_a_persons_reads_label_nothing(client: Any) -> None:
    org = unique_org("labels")
    await _read(org, "tok:jti-p::", PERSON, *(f"repo{i:02}" for i in range(20)))
    got = await _label(org, PERSON)
    assert got.checked and got.entries == ()
